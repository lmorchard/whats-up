"""Transcript condensation and cursor hashing for incremental LLM recaps.

Drops noisy tool payloads and harness wrapper XML while keeping user prompts,
closing assistant prose, branch/file hints, and any live screen tail.
"""

from __future__ import annotations

import hashlib
import re
from typing import Iterable

_WRAPPER_RE = re.compile(
    r"<(local-command-caveat|system-reminder|command-name|command-message|command-args"
    r"|task-notification|local-command-stdout|preempt_tool_hint|preempt_skill_hint"
    r"|working_memory|context_status)>"
    r".*?</\1>",
    re.DOTALL,
)


def strip_wrappers(text: str) -> str:
    return _WRAPPER_RE.sub("", text).strip()


def compute_cursor(parts: Iterable[str]) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", errors="replace"))
        h.update(b"\n---\n")
    return h.hexdigest()[:20]


def format_condensed_context(
    *,
    first_prompt: str = "",
    recent_turns: list[tuple[str, str]] | None = None,
    screen_tail: str = "",
    meta_lines: list[str] | None = None,
    max_chars: int = 7500,
) -> str:
    """Assemble a bounded, signal-rich context string for the recap LLM."""
    chunks: list[str] = []

    if meta_lines:
        chunks.append("Metadata:\n" + "\n".join(f"- {m}" for m in meta_lines if m))

    if first_prompt:
        fp = strip_wrappers(first_prompt)[:1200]
        if fp:
            chunks.append(f"Initial user request:\n{fp}")

    if recent_turns:
        turn_lines: list[str] = []
        for role, text in recent_turns[-12:]:
            cleaned = strip_wrappers(text)
            if not cleaned:
                continue
            limit = 700 if role == "user" else 650
            if len(cleaned) > limit:
                cleaned = cleaned[:limit] + "… [truncated]"
            turn_lines.append(f"[{role}] {cleaned}")
        if turn_lines:
            chunks.append("Recent conversation:\n" + "\n\n".join(turn_lines))

    if screen_tail:
        st = screen_tail.strip()
        if len(st) > 1200:
            st = st[-1200:]
        if st:
            chunks.append(f"Latest terminal tail:\n{st}")

    combined = "\n\n".join(chunks)
    if len(combined) > max_chars:
        combined = combined[:max_chars] + "\n… [truncated]"
    return combined
