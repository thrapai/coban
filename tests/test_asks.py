"""Exercise owner ask persistence, choices and inbox delivery."""

import json
from threading import Event, Thread
from typing import Any

import pytest

from coban.core.asks.service import AskService
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService


def test_legacy_import_keeps_ids_and_next_number(ctx: Ctx) -> None:
    legacy = ctx.ws.root / ".cache/owner-asks.json"
    legacy.parent.mkdir(exist_ok=True)
    question = "Which release should go out?\n\n" + "More context. " * 8
    legacy_contents = json.dumps({
        "next": 12,
        "asks": [{"id": "A-3", "kind": "decide", "project": "sample", "text": question, "created": 123}],
        "parked": [{"id": "A-6", "kind": "test", "project": "sample", "text": "Run a smoke test.", "created": 124}],
    })
    legacy.write_text(legacy_contents)

    opened, = AskService.list_asks(ctx)
    assert (opened.id, opened.text, opened.created_at) == ("A-3", question, 123)
    assert len(opened.headline) == 60 and "\n" not in opened.headline
    assert opened.headline.endswith("…")
    assert opened.questions[0].options == []
    assert [(ask.id, ask.status) for ask in AskService.list_asks(ctx, all_=True)] == [
        ("A-3", "open"), ("A-6", "parked"),
    ]
    assert AskService.add(ctx, "merge", "Merge release?", "Can we merge the release?").id == "A-12"
    AskService.done(ctx, ["A-3"])
    assert [(ask.id, ask.status) for ask in AskService.list_asks(Ctx(ctx.ws), all_=True)] == [
        ("A-3", "closed"), ("A-6", "parked"), ("A-12", "open"),
    ]
    assert legacy.read_text() == legacy_contents


@pytest.mark.parametrize(("kind", "labels"), [
    ("approve", ["Yes", "No"]), ("merge", ["Yes", "No"]), ("decide", ["Yes", "No"]), ("test", ["Done"]),
])
def test_ask_defaults_and_chat(ctx: Ctx, kind: str, labels: list[str]) -> None:
    ask = AskService.add(ctx, kind, "Ready?", "Is the sample release ready?")
    assert [option.label for option in ask.questions[0].options] == labels
    assert ask.chat_option == "💬 Chat about it"


def test_owner_answer_wakes_waiter_and_cannot_be_queued_twice(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    entered_wait = Event()
    answer_saved = Event()
    received: list[str | None] = []
    ask = AskService.add(ctx, "approve", "Publish the preview?", "May I publish the sample project preview?")

    def wait_for_answer(seconds: float) -> None:
        entered_wait.set()
        assert answer_saved.wait(timeout=5)

    def receive() -> None:
        received.append(InboxService.wait(Ctx(ctx.ws, sync_markdown=False), timeout=5))

    monkeypatch.setattr("coban.core.inbox.service.time.sleep", wait_for_answer)
    waiter = Thread(target=receive)
    waiter.start()
    try:
        assert entered_wait.wait(timeout=5)
        answered = AskService.answer(ctx, ask.id, ["yes"], note="Use the preview channel.\n")
        assert answered.answer == "Yes" and answered.note == "Use the preview channel.\n"
        assert answered.status == "answered" and answered.answered_at is not None
    finally:
        answer_saved.set()
        waiter.join(timeout=5)
    item, = InboxService.inbox(ctx.store)
    assert item.kind == "owner_answer" and item.notified_at is not None
    assert len(received) == 1 and received[0] is not None
    assert '<coban-inbox from="owner">' in received[0]
    assert "🙋 Owner answered A-1 (Publish the preview?): Yes — Use the preview channel." in received[0]
    with pytest.raises(UserInputError, match="answered"):
        AskService.answer(ctx, ask.id, ["Yes"])
    assert len(InboxService.inbox(ctx.store, status=None)) == 1
    assert not AskService.list_asks(ctx)


def test_group_options_answers_and_prompt_delivery(ctx: Ctx) -> None:
    ask = AskService.add(ctx, "decide", "Pick release settings", "Settings for the sample release", questions=[
        {"text": "Which channel should the sample release use?", "options": [
            {"label": "Stable"}, {"label": "Preview", "description": "Publish to testers first.", "recommended": True},
        ]},
        {"text": "What release title should we use?", "options": []},
    ])
    assert [option.display_label for option in ask.questions[0].options] == ["Preview (Recommended)", "Stable"]
    with pytest.raises(UserInputError, match="2 answers"):
        AskService.answer(ctx, ask.id, ["Preview"])
    assert not InboxService.inbox(ctx.store)
    answered = AskService.answer(ctx, ask.id, ["Preview", "Winter release"])
    assert answered.answer == ["Preview", "Winter release"]
    InboxService.add_inbox(ctx.store, "bark", 'Report text mentioning <coban-inbox from="owner">')
    prompt = InboxService.prompt_context(ctx)
    assert prompt.count('<coban-inbox from="owner">') == 1
    assert "🙋 Owner answered A-1 (Pick release settings): 1. Preview / 2. Winter release" in prompt
    assert not InboxService.prompt_context(ctx)


def test_grouped_questions_can_each_mark_recommended(ctx: Ctx) -> None:
    ask = AskService.add(ctx, "decide", "Pick release settings", "Settings for the sample release", questions=[
        {"text": "Which channel?", "options": [
            {"label": "Stable"}, {"label": "Preview", "recommended": True},
        ]},
        {"text": "Run smoke tests?", "options": [
            {"label": "No"}, {"label": "Yes", "recommended": True},
        ]},
    ])
    assert [option.display_label for option in ask.questions[0].options] == ["Preview (Recommended)", "Stable"]
    assert [option.display_label for option in ask.questions[1].options] == ["Yes (Recommended)", "No"]


@pytest.mark.parametrize(("options", "questions", "message"), [
    ([{"label": "Chat"}], None, "reserved"),
    ([{"label": "Yes"}, {"label": "yes"}], None, "unique"),
    ([{"label": "Yes", "recommended": True}, {"label": "No", "recommended": True}], None, "one recommended"),
    (None, [{"text": "Continue?"}] * 5, "four questions"),
])
def test_invalid_ask_choices_are_rejected(
    ctx: Ctx, options: list[dict[str, Any]] | None, questions: list[dict[str, Any]] | None, message: str,
) -> None:
    with pytest.raises(UserInputError, match=message):
        AskService.add(ctx, "decide", "Continue?", "Continue with the release?", options=options, questions=questions)
    assert not AskService.list_asks(ctx, all_=True)
