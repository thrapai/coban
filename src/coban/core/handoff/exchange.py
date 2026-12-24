"""Read and format visible exchanges from Claude transcripts."""

import json
from pathlib import Path

HANDOFF_PROMPT = "🧹 Handoff before restarting:"
_LEGACY_HANDOFF_PROMPT = "🧹 Handoff before /clear:"
_TASK_NOTIFICATION = "<task-notification>"
_AUTOMATED_PROMPTS = (
    HANDOFF_PROMPT,
    _LEGACY_HANDOFF_PROMPT,
    "Quote .cache/handoff-exchange.txt verbatim first.",
    "Resume from memory/session-handoff.md",
    "Resume from session-handoff memory",
    "Bubi has pending inbox items.",
    _TASK_NOTIFICATION,
)
_INTERRUPT_MARKERS = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
INJECTED_TEXT = (
    "<system-reminder>", "<local-command-", "<command-", "<hook-", _TASK_NOTIFICATION,
    "<bash-input>", "<bash-stdout>", "<bash-stderr>",
)


def _text_blocks(content: object) -> list[str]:
    if isinstance(content, str):
        blocks = [content]
    elif isinstance(content, list):
        blocks = [
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
    else:
        return []
    return [text for text in blocks if text.strip()]


def read_exchange(transcript: Path, *, owner_prompt: str | None = None) -> str:
    """Format the last manual exchange or the visible replies in a threshold-triggered turn."""
    if owner_prompt is not None and owner_prompt.lstrip().startswith(_AUTOMATED_PROMPTS):
        owner_prompt = None
    owner = ""
    reply: list[str] = []
    reply_id = None
    in_owner_turn = False
    with transcript.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if (
                not isinstance(entry, dict)
                or entry.get("isMeta")
                or entry.get("isCompactSummary")
                or entry.get("isSidechain")
                or not isinstance(message := entry.get("message"), dict)
            ):
                continue
            role = entry.get("type")
            texts = _text_blocks(message.get("content"))
            if role == "user" and any(text.lstrip().startswith(_TASK_NOTIFICATION) for text in texts):
                # The inbox wait completion can start a turn of its own.
                in_owner_turn = False
            texts = [text for text in texts if not text.lstrip().startswith(INJECTED_TEXT)]
            if not texts:
                continue
            if role == "user":
                texts = [text for text in texts if text.strip() not in _INTERRUPT_MARKERS]
                if not texts:
                    continue
                owner_text = "\n".join(texts)
                in_owner_turn = not owner_text.lstrip().startswith(_AUTOMATED_PROMPTS) and (
                    owner_prompt is None or owner_text.strip() == owner_prompt.strip()
                )
                if in_owner_turn:
                    owner = owner_text
                    reply = []
                    reply_id = None
            elif role == "assistant" and in_owner_turn and message.get("model") != "<synthetic>":
                message_id = message.get("id")
                # Claude Code can log text blocks from one reply on separate lines.
                if owner_prompt is None and (not message_id or message_id != reply_id):
                    reply = []
                reply.extend(texts)
                reply_id = message_id
    if not owner:
        return ""
    content = f"Owner\n\n{owner}\n"
    if reply:
        content += "\nÇoban\n\n" + "\n".join(reply) + "\n"
    return content
