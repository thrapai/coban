"""Stage the last visible exchange when the owner requests a handoff."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

HANDOFF_PROMPT = "🧹 Handoff before restarting:"
_LEGACY_HANDOFF_PROMPT = "🧹 Handoff before /clear:"
_AUTOMATED_PROMPTS = (
    HANDOFF_PROMPT,
    _LEGACY_HANDOFF_PROMPT,
    "Quote .cache/handoff-exchange.txt verbatim first.",
    "Resume from memory/session-handoff.md",
    "Resume from session-handoff memory",
    "Bubi has pending inbox items.",
)
_INTERRUPT_MARKERS = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
INJECTED_TEXT = (
    "<system-reminder>", "<local-command-", "<command-", "<hook-", "<task-notification>",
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
    return [text for text in blocks if text.strip() and not text.lstrip().startswith(INJECTED_TEXT)]


def last_exchange(transcript: Path) -> tuple[str, str] | None:
    """Return the latest owner message with its last visible reply, if available."""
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
            texts = _text_blocks(message.get("content"))
            if not texts:
                continue
            if entry.get("type") == "user":
                texts = [text for text in texts if text.strip() not in _INTERRUPT_MARKERS]
                if not texts:
                    continue
                in_owner_turn = not texts[0].startswith(_AUTOMATED_PROMPTS)
                if in_owner_turn:
                    owner = "\n".join(texts)
                    reply = []
                    reply_id = None
            elif entry.get("type") == "assistant" and in_owner_turn and message.get("model") != "<synthetic>":
                message_id = message.get("id")
                # Claude Code can log text blocks from one reply on separate lines.
                if not message_id or message_id != reply_id:
                    reply = []
                reply.extend(texts)
                reply_id = message_id
    return (owner, "\n".join(reply)) if owner else None


def _atomic_write(directory: Path, name: str, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            temporary.replace(directory / name)
        finally:
            temporary.unlink(missing_ok=True)


def stage_exchange(cache: Path, payload: dict[str, object], *, automatic: bool = False) -> bool:
    """Stage the transcript path and latest exchange when a handoff starts."""
    prompt, transcript = payload.get("prompt"), payload.get("transcript_path")
    if (
        not (automatic or isinstance(prompt, str) and prompt.startswith((HANDOFF_PROMPT, _LEGACY_HANDOFF_PROMPT)))
        or not (cache / "handoff-ready.asked").is_file()
        or not isinstance(transcript, str) or not transcript
    ):
        return False
    _atomic_write(cache, "handoff-transcript", f"{transcript}\n")
    exchange = last_exchange(Path(transcript))
    if exchange is None:
        return True
    owner, reply = exchange
    content = f"Owner\n\n{owner}\n"
    if reply:
        content += f"\nÇoban\n\n{reply}\n"
    _atomic_write(cache, "handoff-exchange.pending", content)
    return True
