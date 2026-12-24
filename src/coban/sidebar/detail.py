"""Scrollable detail view for reading and answering an owner ask."""

from __future__ import annotations

from collections.abc import Callable

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Markdown, RadioButton, RadioSet, Static

from coban.core.asks.models import AskOption, OwnerAsk
from coban.core.errors import UserInputError
from coban.sidebar.data import ASK_STYLE, STYLE_CYAN, STYLE_DIM, STYLE_GREEN, STYLE_YELLOW, format_age

AnswerCallback = Callable[[str, list[str], str | None], OwnerAsk]


def format_option_label(option: AskOption) -> str:
    """Format an ask option label with symbols for standard choices."""
    key = option.label.casefold()
    if key == "yes":
        base = "✓ Yes"
    elif key == "no":
        base = "✗ No"
    elif key == "done":
        base = "✓ Done"
    else:
        base = option.label
    return f"{base} ★" if option.recommended else base


class AskDetailScreen(ModalScreen[OwnerAsk | None]):
    """Full-pane modal showing an ask's Markdown body, choices, note field and back button."""

    AUTO_FOCUS = "#ask-scroll"

    BINDINGS = [
        Binding("escape", "go_back", "Back", show=False),
    ]

    DEFAULT_CSS = """
    AskDetailScreen {
        background: $surface;
        padding: 0 1;
    }

    #ask-detail-root {
        width: 100%;
        height: 100%;
    }

    #ask-detail-header {
        height: auto;
        padding-bottom: 1;
        border-bottom: solid $panel;
    }

    #ask-scroll {
        height: 1fr;
        padding: 0;
        scrollbar-size: 1 1;
    }

    #ask-markdown {
        margin: 0;
        padding: 0;
    }

    .ask-question-heading {
        margin-top: 1;
        text-style: bold;
    }

    .ask-option-desc {
        color: $text-muted;
        padding-left: 2;
    }

    .ask-radio {
        height: auto;
        margin: 0 0 1 0;
    }

    #ask-answered-banner {
        margin-top: 1;
        padding: 0 1;
        border-left: thick $success;
    }

    #ask-actions {
        height: auto;
        padding-top: 1;
        border-top: solid $panel;
    }

    #ask-note {
        margin-bottom: 1;
    }

    .ask-button-row {
        height: auto;
        width: 100%;
    }

    .ask-option-btn {
        width: 100%;
        min-width: 0;
        height: 1;
        border: none;
        margin-bottom: 1;
    }

    #ask-footer-row {
        height: 1;
        margin-top: 0;
    }

    #ask-chat {
        width: 1fr;
        min-width: 0;
        height: 1;
        border: none;
    }

    #ask-back {
        width: auto;
        min-width: 8;
        height: 1;
        border: none;
        margin-left: 1;
    }
    """

    def __init__(self, ask: OwnerAsk, on_answer: AnswerCallback) -> None:
        """Bind the screen to one ask and the callback that records answers."""
        super().__init__()
        self._ask = ask
        self._on_answer = on_answer
        self._option_by_button: dict[str, str] = {}
        self._question_options: dict[int, list[str]] = {}

    def _header_text(self) -> Text:
        icon, colour = ASK_STYLE.get(self._ask.kind, ("ask", STYLE_YELLOW))
        out = Text()
        out.append(icon, style=f"bold {colour}")
        out.append(f" {self._ask.id}", style="bold")
        if self._ask.project:
            out.append(" · ", style=STYLE_DIM)
            out.append(self._ask.project, style=STYLE_CYAN)
        age = format_age(self._ask.created_at)
        if age:
            out.append(f" · {age}", style=STYLE_DIM)
        out.append(f"\n{self._ask.headline}", style="bold")
        return out

    def _answered_text(self) -> Text:
        answer = (
            " / ".join(self._ask.answer)
            if isinstance(self._ask.answer, list)
            else str(self._ask.answer or "")
        )
        out = Text("✓ Answered — waiting on Çoban", style=f"bold {STYLE_GREEN}")
        if answer:
            out.append(f"\nAnswer: {answer}")
        if self._ask.note:
            out.append(f"\nNote: {self._ask.note}", style=STYLE_DIM)
        return out

    def _is_single_choice(self) -> bool:
        return len(self._ask.questions) == 1 and bool(self._ask.questions[0].options)

    def compose(self) -> ComposeResult:
        """Build the header, scrollable Markdown body, choices, note input and back control."""
        with Vertical(id="ask-detail-root"):
            yield Static(self._header_text(), id="ask-detail-header")
            with VerticalScroll(id="ask-scroll"):
                yield Markdown(self._ask.text, id="ask-markdown")
                if self._ask.status == "answered":
                    yield Static(self._answered_text(), id="ask-answered-banner")
                elif self._is_single_choice():
                    question = self._ask.questions[0]
                    if question.text.strip() != self._ask.text.strip():
                        yield Static(question.text, classes="ask-question-heading")
                    for option in question.options or []:
                        if option.description:
                            yield Static(
                                f"{option.display_label}: {option.description}",
                                classes="ask-option-desc",
                            )
                elif self._ask.status == "open":
                    for index, question in enumerate(self._ask.questions):
                        if len(self._ask.questions) > 1 or question.text.strip() != self._ask.text.strip():
                            yield Static(f"{index + 1}. {question.text}", classes="ask-question-heading")
                        if question.options:
                            labels = [opt.label for opt in question.options]
                            self._question_options[index] = labels
                            with RadioSet(id=f"ask-q-{index}", classes="ask-radio"):
                                for opt in question.options:
                                    label = opt.display_label + (f" — {opt.description}" if opt.description else "")
                                    yield RadioButton(label, value=opt.recommended)
                        else:
                            yield Input(
                                placeholder="Your answer…",
                                id=f"ask-answer-{index}",
                                compact=True,
                            )

            with Vertical(id="ask-actions"):
                if self._ask.status == "open":
                    yield Input(placeholder="Optional note…", id="ask-note", compact=True)
                    if self._is_single_choice():
                        for index, option in enumerate(self._ask.questions[0].options or []):
                            button_id = f"ask-opt-{index}"
                            self._option_by_button[button_id] = option.label
                            variant = "success" if option.label.casefold() in ("yes", "done") else (
                                "error" if option.label.casefold() == "no" else "primary"
                            )
                            yield Button(
                                format_option_label(option),
                                id=button_id,
                                variant=variant,
                                compact=True,
                                classes="ask-option-btn",
                            )
                    else:
                        yield Button(
                            "✓ Send answer",
                            id="ask-submit",
                            variant="success",
                            compact=True,
                            classes="ask-option-btn",
                        )
                    with Horizontal(id="ask-footer-row"):
                        yield Button("💬 Chat", id="ask-chat", variant="default", compact=True)
                        yield Button("← Back", id="ask-back", variant="default", compact=True)
                else:
                    yield Button("← Back", id="ask-back", variant="default", compact=True)

    def _note_value(self) -> str | None:
        inputs = self.query("#ask-note")
        if not inputs:
            return None
        value = inputs.first(Input).value.strip()
        return value or None

    def _submit(self, answers: list[str]) -> None:
        try:
            answered = self._on_answer(self._ask.id, answers, self._note_value())
        except UserInputError as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(answered)

    def _collect_grouped_answers(self) -> list[str] | None:
        answers: list[str] = []
        for index, question in enumerate(self._ask.questions):
            if question.options:
                radio = self.query_one(f"#ask-q-{index}", RadioSet)
                selected = radio.pressed_index
                if selected < 0:
                    self.notify(f"Select an option for question {index + 1}.", severity="warning")
                    return None
                answers.append(self._question_options[index][selected])
            else:
                text = self.query_one(f"#ask-answer-{index}", Input).value.strip()
                if not text:
                    self.notify(f"Enter an answer for question {index + 1}.", severity="warning")
                    return None
                answers.append(text)
        return answers

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle option selection, Chat, grouped Submit and Back buttons."""
        button_id = event.button.id or ""
        if button_id == "ask-back":
            self.action_go_back()
            return
        if button_id == "ask-chat":
            self._submit(["Chat"])
            return
        if button_id == "ask-submit":
            answers = self._collect_grouped_answers()
            if answers is not None:
                self._submit(answers)
            return
        if button_id in self._option_by_button:
            self._submit([self._option_by_button[button_id]])

    def action_go_back(self) -> None:
        """Return to the main sidebar without answering."""
        self.dismiss(None)
