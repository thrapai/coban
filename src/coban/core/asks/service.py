"""Own ask creation, lifecycle and the delivery of owner answers."""

from typing import Any

from pydantic import ValidationError

from coban.core.asks import crud
from coban.core.asks.models import (
    CHAT_LABEL,
    HEADLINE_LIMIT,
    QUESTIONS,
    AskKind,
    AskOption,
    AskQuestion,
    AskStatus,
    OwnerAsk,
)
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.inbox.service import InboxService

_YES_NO = [AskOption(label="Yes"), AskOption(label="No")]
_DEFAULT_OPTIONS: dict[AskKind, list[AskOption]] = {
    "decide": _YES_NO, "test": [AskOption(label="Done")], "approve": _YES_NO, "merge": _YES_NO,
}
_CHAT_LABELS = {"chat", "chat about it", CHAT_LABEL.casefold()}


def _import_legacy(ctx: Ctx) -> None:
    crud.import_legacy(ctx.store, ctx.ws.root / ".cache/owner-asks.json", _DEFAULT_OPTIONS)


def _choices(
    kind: AskKind, text: str, options: list[dict[str, Any]] | None, recommended: str | None,
    questions: list[dict[str, Any]] | None,
) -> list[AskQuestion]:
    if questions is not None and options is not None:
        raise UserInputError("put options inside each question when grouping questions")
    try:
        choices = QUESTIONS.validate_python([{"text": text, "options": options}] if questions is None else questions)
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_input=False)[0]
        raise UserInputError(f"invalid owner ask question or option: {error['msg']}") from exc
    if not 1 <= len(choices) <= 4:
        raise UserInputError("an owner ask must have one to four questions")
    if not text.strip() or any(not question.text.strip() for question in choices):
        raise UserInputError("owner ask question text is required")

    for question in choices:
        if question.options is None:
            question.options = _DEFAULT_OPTIONS[kind]
        labels = {option.label.casefold() for option in question.options}
        if labels & _CHAT_LABELS:
            raise UserInputError(f"{CHAT_LABEL} is reserved for the implicit Chat answer")
        if len(labels) != len(question.options):
            raise UserInputError("option labels must be unique within each question")
    all_options = [option for question in choices for option in question.options or []]
    selected = None
    if recommended is not None:
        matches = [option for option in all_options if option.label.casefold() == recommended.strip().casefold()]
        if len(matches) != 1:
            raise UserInputError("the recommended label must match exactly one option")
        selected = matches[0]
    for question in choices:
        if sum(option.recommended or option is selected for option in question.options or []) > 1:
            raise UserInputError("an owner ask question can have at most one recommended option")
        question.options = sorted(
            (option.model_copy(update={"recommended": True}) if option is selected else option
             for option in question.options or []),
            key=lambda option: not option.recommended,
        )
    return choices


def _answer(ask: OwnerAsk, answers: list[str]) -> str | list[str]:
    if len(answers) == 1 and answers[0].strip().casefold() in _CHAT_LABELS:
        return "Chat"
    if len(answers) != len(ask.questions):
        raise UserInputError(f"{ask.id} needs {len(ask.questions)} answers in question order, or Chat")
    selected = []
    for question, answer in zip(ask.questions, answers, strict=True):
        if not answer.strip():
            raise UserInputError("an owner answer cannot be blank")
        if question.options:
            answer_key = answer.strip().casefold()
            match = next((option.label for option in question.options if option.label.casefold() == answer_key), None)
            if match is None:
                allowed = ", ".join(option.label for option in question.options)
                raise UserInputError(f"choose an option for question {len(selected) + 1}: {allowed}, or Chat")
            answer = match
        selected.append(answer)
    return selected[0] if len(selected) == 1 else selected


def _change_status(ctx: Ctx, ids: list[str], target: AskStatus, source: AskStatus | None = None) -> int:
    _import_legacy(ctx)
    with ctx.store.tx():
        changed = 0
        for number in dict.fromkeys(map(crud.ask_number, ids)):
            current = crud.get(ctx.store, number).status
            if current != target and (source is None or current == source):
                crud.set_status(ctx.store, number, target)
                changed += 1
        return changed


class AskService:
    """Manage a workspace's requests for the owner."""

    @staticmethod
    def add(
        ctx: Ctx, kind: str, headline: str, text: str, *, project: str | None = None,
        options: list[dict[str, Any]] | None = None, recommended: str | None = None,
        questions: list[dict[str, Any]] | None = None,
    ) -> OwnerAsk:
        """Record one question or a group of related questions for the owner."""
        if kind not in _DEFAULT_OPTIONS:
            raise UserInputError("owner ask kind must be decide, test, approve or merge")
        if len(headline.splitlines()) != 1 or not 1 <= len(headline.strip()) <= HEADLINE_LIMIT:
            raise UserInputError(f"owner ask headline must be one line of 1–{HEADLINE_LIMIT} characters")
        choices = _choices(kind, text, options, recommended, questions)
        _import_legacy(ctx)
        with ctx.store.tx():
            return crud.add(ctx.store, kind, project, headline.strip(), text, choices)

    @staticmethod
    def list_asks(ctx: Ctx, all_: bool = False) -> list[OwnerAsk]:
        """List open asks by default, optionally including all history."""
        _import_legacy(ctx)
        return crud.list_asks(ctx.store, all_)

    @staticmethod
    def answer(ctx: Ctx, ask_id: str, answers: list[str], note: str | None = None) -> OwnerAsk:
        """Record an owner answer and queue it for Çoban in one transaction."""
        _import_legacy(ctx)
        number = crud.ask_number(ask_id)
        with ctx.store.tx():
            ask = crud.get(ctx.store, number)
            if ask.status not in ("open", "parked"):
                raise UserInputError(f"owner ask {ask.id} is {ask.status}")
            answer = _answer(ask, answers)
            answered = crud.save_answer(ctx.store, number, answer, note)
            if answer == "Chat":
                body = f"🙋 Owner wants to talk about {ask.id}: {ask.headline}"
            else:
                details = " / ".join(f"{i}. {label}" for i, label in enumerate(answer, 1)) if isinstance(
                    answer, list
                ) else answer
                body = f"🙋 Owner answered {ask.id} ({ask.headline}): {details}"
            InboxService.add_inbox(ctx.store, InboxService.OWNER_ANSWER, body + (f" — {note}" if note else ""))
        InboxService.flush(ctx)
        return answered

    @staticmethod
    def done(ctx: Ctx, ids: list[str]) -> int:
        """Close asks after Çoban acts on them."""
        return _change_status(ctx, ids, "closed")

    @staticmethod
    def park(ctx: Ctx, ids: list[str], parked: bool = True) -> int:
        """Set open asks aside or bring parked asks back."""
        return _change_status(ctx, ids, "parked", "open") if parked else _change_status(ctx, ids, "open", "parked")
