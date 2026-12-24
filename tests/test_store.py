"""Prove persistence compatibility, transaction boundaries and task notifications."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from coban.core.context import Ctx
from coban.core.errors import StateError as DomainStateError
from coban.core.errors import UserInputError
from coban.core.tasks.service import TaskService
from coban.store import SCHEMA, StateError, Store
from tests.conftest import write_agent


def test_migrate_existing_v2_database(tmp_path: Path) -> None:
    path = tmp_path / "v2.db"
    with sqlite3.connect(path) as db:
        for script in SCHEMA[:2]:
            db.executescript(script)
        db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO tasks (project, title, created_at, updated_at) "
                   "VALUES ('api', 'Existing task', 1, 1)")
    store = Store(path)
    assert store.one("PRAGMA user_version").user_version == len(SCHEMA)
    task = TaskService.task(store, 1)
    assert task.title == "Existing task"
    assert task.effort is None and task.review_effort is None
    assert task.then_note is None
    assert task.runtime is None
    TaskService.update_task(store, 1, effort="high", review_effort="low", runtime="codex")
    store.db.close()
    reopened = Store(path)
    assert (TaskService.task(reopened, 1).effort,
            TaskService.task(reopened, 1).review_effort) == ("high", "low")
    assert TaskService.task(reopened, 1).runtime == "codex"
    reopened.db.close()


def test_migrate_v10_to_v11_adds_profile_columns(tmp_path: Path) -> None:
    path = tmp_path / "v10.db"
    with sqlite3.connect(path) as db:
        for script in SCHEMA[:10]:
            db.executescript(script)
        db.execute("PRAGMA user_version=10")
        db.execute(
            "INSERT INTO tasks (project, title, runtime, review_runtime, created_at, updated_at) "
            "VALUES ('api', 'Legacy task', 'codex', 'claude', 1, 1)"
        )
        db.execute(
            "INSERT INTO runs (name, task_id, agent, role, runtime, started_at, last_activity_at) "
            "VALUES ('dev-1', 1, 'dev', 'worker', 'codex', 1, 1)"
        )
        db.execute(
            "INSERT INTO usage (run_key, model, day, runtime, agent, role, task_id, project, "
            "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens) "
            "VALUES ('run:1', 'gpt-6', '2026-12-09', 'codex', 'dev', 'worker', 1, 'api', 10, 5, 0, 0)"
        )
    store = Store(path)
    assert store.one("PRAGMA user_version").user_version == len(SCHEMA)
    task = TaskService.task(store, 1)
    assert (task.runtime, task.review_runtime, task.profile, task.review_profile) == (
        "codex", "claude", None, None,
    )
    run = store.one("SELECT * FROM runs WHERE id=1")
    usage = store.one("SELECT * FROM usage WHERE run_key='run:1'")
    assert run is not None and run.profile is None
    assert usage is not None and usage.profile is None
    TaskService.update_task(store, 1, profile="neon", review_profile="opus")
    store.x("UPDATE runs SET profile=? WHERE id=1", "neon")
    store.x("UPDATE usage SET profile=? WHERE run_key='run:1'", "neon")
    store.db.close()

    reopened = Store(path)
    reloaded_task = TaskService.task(reopened, 1)
    assert (reloaded_task.profile, reloaded_task.review_profile) == ("neon", "opus")
    assert reopened.one("SELECT profile FROM runs WHERE id=1").profile == "neon"
    assert reopened.one("SELECT profile FROM usage WHERE run_key='run:1'").profile == "neon"
    reopened.db.close()


def test_concurrent_store_opens_migrate_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make both Store connections reach their first migration lock before either writes."""
    path = tmp_path / "v5.db"
    connect = sqlite3.connect
    with closing(connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        for script in SCHEMA[:5]:
            db.executescript(script)
        db.execute("PRAGMA user_version=5")
    ready = Barrier(2, timeout=5)

    def connect_store(path: Path, *, timeout: float, isolation_level: str | None) -> sqlite3.Connection:
        db = connect(path, timeout=timeout, isolation_level=isolation_level)

        def wait_at_first_write_lock(statement: str) -> None:
            if statement == "BEGIN IMMEDIATE":
                db.set_trace_callback(None)
                ready.wait()

        db.set_trace_callback(wait_at_first_write_lock)
        return db

    def open_store() -> int:
        with closing(Store(path).db) as db:
            return db.execute("PRAGMA user_version").fetchone()["user_version"]

    monkeypatch.setattr(sqlite3, "connect", connect_store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        opens = [pool.submit(open_store) for _ in range(2)]
        assert [opened.result() for opened in opens] == [len(SCHEMA)] * 2
    assert not ready.broken


def test_ready_respects_dependencies(ctx: Ctx) -> None:
    a = TaskService.add_task(ctx.store, "api", "A")
    b = TaskService.add_task(ctx.store, "api", "B", depends_on=[a.id])
    assert [t.id for t in TaskService.ready_tasks(ctx.store)] == [a.id]
    TaskService.set_status(ctx.store, a.id, "merged", force=True)
    assert [t.id for t in TaskService.ready_tasks(ctx.store)] == [b.id]


def test_transitions(ctx: Ctx) -> None:
    write_agent(ctx.ws.root, "dev", "true")
    t = TaskService.create(ctx, "api", "Do it", agent="dev")
    with pytest.raises(StateError):
        TaskService.set_status(ctx.store, t.id, "merged")
    TaskService.set_status(ctx.store, t.id, "todo")
    TaskService.set_status(ctx.store, t.id, "running")
    TaskService.set_status(ctx.store, t.id, "in_review")
    assert TaskService.task(ctx.store, t.id).status == "in_review"


def test_state_errors_are_shared_user_input_errors(tmp_path: Path) -> None:
    assert StateError is DomainStateError
    assert issubclass(UserInputError, ValueError)
    store = Store(tmp_path / "state.db")
    with pytest.raises(UserInputError, match="^no task T-999$") as caught:
        TaskService.task(store, 999)
    assert type(caught.value) is StateError
    store.db.close()


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_transaction_rolls_back_on_failure(tmp_path: Path, error: type[BaseException]) -> None:
    store = Store(tmp_path / "state.db")
    store.put("existing", "kept")
    with pytest.raises(error), store.tx():
        store.put("existing", "changed")
        store.put("new", "discarded")
        raise error("abort")
    assert not store.db.in_transaction
    assert store.get("existing") == "kept"
    assert store.get("new") is None
    store.db.close()


def test_nested_transactions_share_the_outer_commit(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    with sqlite3.connect(tmp_path / "state.db") as observer:
        with store.tx():
            store.put("outer", "kept")
            with store.tx():
                store.put("inner", "kept")
            with pytest.raises(ValueError), store.tx():
                store.put("caught", "also kept")
                raise ValueError("handled by outer transaction")
            assert store.db.in_transaction
            assert observer.execute("SELECT * FROM kv").fetchall() == []
        assert dict(observer.execute("SELECT * FROM kv")) == {
            "outer": "kept", "inner": "kept", "caught": "also kept",
        }
    store.db.close()


def test_outer_rollback_discards_nested_writes(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    with pytest.raises(ValueError), store.tx():
        store.put("outer", "discarded")
        with store.tx():
            store.put("inner", "discarded")
        raise ValueError("abort outer transaction")
    assert store.q("SELECT * FROM kv") == []
    store.db.close()


def test_write_transaction_uses_wal_and_locks_immediately(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    assert store.one("PRAGMA journal_mode").journal_mode == "wal"
    assert store.one("PRAGMA foreign_keys").foreign_keys == 1
    with sqlite3.connect(tmp_path / "state.db", timeout=0) as other:
        with store.tx(), pytest.raises(sqlite3.OperationalError, match="database is locked"):
            other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    store.db.close()


def test_task_callbacks_keep_their_transaction_timing(tmp_path: Path) -> None:
    notifications: list[tuple[int, bool, str, list[str]]] = []

    def task_changed(task_id: int) -> None:
        notifications.append((task_id, store.db.in_transaction,
                              TaskService.task(store, task_id).status,
                              [event.kind for event in store.events(task_id=task_id)]))

    store = Store(tmp_path / "state.db", on_task_change=task_changed)
    task = TaskService.add_task(store, "api", "A")
    TaskService.update_task(store, task.id, title="B")
    TaskService.set_status(store, task.id, "running")
    with pytest.raises(ValueError), store.tx():
        TaskService.update_task(store, task.id, title="discarded")
        raise ValueError("abort after notification")
    assert notifications == [
        (task.id, False, "todo", ["task.created"]),
        (task.id, False, "todo", ["task.created"]),
        (task.id, True, "running", ["task.created"]),
        (task.id, True, "running", ["task.status", "task.created"]),
    ]
    assert TaskService.task(store, task.id).title == "B"
    notifications.clear()
    with pytest.raises(StateError, match="dependency T-999 does not exist"):
        TaskService.add_task(store, "api", "invalid", depends_on=[999])
    assert notifications == []
    assert len(TaskService.tasks(store)) == 1
    store.db.close()


def test_callback_failure_keeps_existing_commit_boundaries(tmp_path: Path) -> None:
    def task_changed(task_id: int) -> None:
        raise RuntimeError(f"cannot notify for {task_id}")

    store = Store(tmp_path / "state.db", on_task_change=task_changed)
    with pytest.raises(RuntimeError, match="cannot notify for 1"):
        TaskService.add_task(store, "api", "already committed")
    assert TaskService.task(store, 1).title == "already committed"
    with pytest.raises(RuntimeError, match="cannot notify for 1"):
        TaskService.set_status(store, 1, "running")
    assert TaskService.task(store, 1).status == "todo"
    assert [event.kind for event in store.events()] == ["task.created"]
    store.db.close()
