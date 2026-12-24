"""Store owner asks and import the old workspace ask file once."""

import json
import time
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from coban.core.asks.models import HEADLINE_LIMIT, QUESTIONS, AskKind, AskOption, AskQuestion, AskStatus, OwnerAsk
from coban.core.errors import UserInputError
from coban.store import Rec, Store

_NEXT_ID = "owner_asks.next_id"


class _LegacyAsk(BaseModel):
    id: str
    kind: AskKind
    project: str | None = None
    text: str
    created: float = Field(default_factory=time.time)


class _LegacyAsks(BaseModel):
    next: int = Field(default=1, ge=1)
    asks: list[_LegacyAsk] = Field(default_factory=list)
    parked: list[_LegacyAsk] = Field(default_factory=list)


def ask_number(ask_id: str) -> int:
    """Accept an A-prefixed or numeric ask ID."""
    try:
        number = int(ask_id.strip().upper().removeprefix("A-"))
        if 0 < number < 2**63:
            return number
    except ValueError:
        pass
    raise UserInputError(f"invalid owner ask ID {ask_id!r}. Use A-<number>.")


def _record(row: Rec) -> OwnerAsk:
    return OwnerAsk.model_validate(dict(
        row, id=f"A-{row.id}", questions=QUESTIONS.validate_json(row.questions),
        answer=json.loads(row.answer) if row.answer is not None else None,
    ))


def get(store: Store, number: int) -> OwnerAsk:
    """Read an ask by its numeric ID."""
    row = store.one("SELECT * FROM owner_asks WHERE id=?", number)
    if row is None:
        raise UserInputError(f"no owner ask A-{number}")
    return _record(row)


def list_asks(store: Store, all_: bool) -> list[OwnerAsk]:
    """Read asks in their original ID order."""
    rows = store.q("SELECT * FROM owner_asks ORDER BY id") if all_ else store.q(
        "SELECT * FROM owner_asks WHERE status='open' ORDER BY id"
    )
    return [_record(row) for row in rows]


def _insert(
    store: Store, number: int, kind: AskKind, project: str | None, headline: str, text: str,
    questions: list[AskQuestion], status: AskStatus, created_at: float,
) -> None:
    store.x(
        "INSERT INTO owner_asks (id, kind, project, headline, text, questions, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)", number, kind, project, headline, text,
        QUESTIONS.dump_json(questions, round_trip=True).decode(), status, created_at, created_at,
    )


def add(
    store: Store, kind: AskKind, project: str | None, headline: str, text: str, questions: list[AskQuestion],
) -> OwnerAsk:
    """Allocate the next ask ID inside the caller's transaction."""
    number = int(store.get(_NEXT_ID, "1"))
    _insert(store, number, kind, project, headline, text, questions, "open", time.time())
    store.put(_NEXT_ID, str(number + 1))
    return get(store, number)


def save_answer(store: Store, number: int, answer: str | list[str], note: str | None) -> OwnerAsk:
    """Save an answer inside the caller's inbox transaction."""
    now = time.time()
    store.x(
        "UPDATE owner_asks SET status='answered', answer=?, note=?, answered_at=?, updated_at=? WHERE id=?",
        json.dumps(answer), note, now, now, number,
    )
    return get(store, number)


def set_status(store: Store, number: int, status: AskStatus) -> None:
    """Change an ask's status while retaining its history."""
    store.x("UPDATE owner_asks SET status=?, updated_at=? WHERE id=?", status, time.time(), number)


def import_legacy(store: Store, path: Path, default_options: dict[AskKind, list[AskOption]]) -> None:
    """Import open and parked asks and preserve numbers already spent by closed asks."""
    if store.get(_NEXT_ID) is not None:
        return
    with store.tx():
        if store.get(_NEXT_ID) is not None:
            return
        try:
            legacy = _LegacyAsks.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            legacy = _LegacyAsks()
        except (OSError, ValidationError) as exc:
            raise UserInputError(f"cannot import owner asks from {path}: check the legacy JSON file") from exc

        next_number = legacy.next
        groups: tuple[tuple[AskStatus, list[_LegacyAsk]], ...] = (("open", legacy.asks), ("parked", legacy.parked))
        for status, asks in groups:
            for ask in asks:
                number = ask_number(ask.id)
                headline = " ".join(ask.text.split())
                if len(headline) > HEADLINE_LIMIT:
                    headline = headline[:HEADLINE_LIMIT - 1].rstrip() + "…"
                # Legacy decisions did not indicate whether they were yes/no questions.
                options = [] if ask.kind == "decide" else default_options[ask.kind]
                questions = [AskQuestion(text=ask.text, options=options)]
                _insert(store, number, ask.kind, ask.project, headline or "Owner question",
                        ask.text, questions, status, ask.created)
                next_number = max(next_number, number + 1)
        store.put(_NEXT_ID, str(next_number))
