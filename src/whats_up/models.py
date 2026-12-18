"""Normalized data models for tracked agent sessions and host collector health."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class AttentionState(str, Enum):
    NEEDS_YOU = "needs_you"
    YOUR_TURN = "your_turn"
    WORKING = "working"
    IDLE = "idle"
    CLOSED = "closed"

    @property
    def sort_rank(self) -> int:
        return {
            AttentionState.NEEDS_YOU: 0,
            AttentionState.YOUR_TURN: 1,
            AttentionState.WORKING: 2,
            AttentionState.IDLE: 4,
            AttentionState.CLOSED: 5,
        }[self]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class BlockingPrompt:
    kind: str  # "question" | "permission" | "unknown"
    question: str
    options: list[str] = field(default_factory=list)
    fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> BlockingPrompt | None:
        if not data:
            return None
        return cls(
            kind=str(data.get("kind", "unknown")),
            question=str(data.get("question", "")),
            options=[str(o) for o in data.get("options", [])],
            fingerprint=str(data.get("fingerprint", "")),
        )


@dataclass
class SessionRecap:
    title: str = ""
    intent: str = ""
    progress: str = ""
    next_steps: str = ""
    updated_at: str = ""
    source_cursor: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> SessionRecap:
        if not data:
            return cls()
        return cls(
            title=str(data.get("title", "")),
            intent=str(data.get("intent", "")),
            progress=str(data.get("progress", "")),
            next_steps=str(data.get("next_steps", "")),
            updated_at=str(data.get("updated_at", "")),
            source_cursor=str(data.get("source_cursor", "")),
        )


@dataclass
class SessionRecord:
    session_key: str
    source_name: str
    host: str
    harness: str
    native_id: str
    title: str
    attention_state: AttentionState
    last_activity_at: str
    project: str = ""
    cwd: str = ""
    branch: str = ""
    pane_id: int | None = None
    pane_label: str = ""
    blocking_prompt: BlockingPrompt | None = None
    source_cursor: str = ""
    condensed_context: str = ""
    recap: SessionRecap = field(default_factory=SessionRecap)
    acknowledged_at: str | None = None
    first_seen_at: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)

    @property
    def is_at_rest(self) -> bool:
        """True when user acknowledged this turn and no newer activity arrived."""
        if self.attention_state == AttentionState.NEEDS_YOU:
            return False
        if not self.acknowledged_at:
            return False
        ack_dt = parse_iso_dt(self.acknowledged_at)
        act_dt = parse_iso_dt(self.last_activity_at)
        if not ack_dt:
            return False
        if not act_dt:
            return True
        return ack_dt >= act_dt

    @property
    def effective_rank(self) -> int:
        if self.is_at_rest and self.attention_state in (
            AttentionState.YOUR_TURN,
            AttentionState.IDLE,
        ):
            return 3  # between WORKING (2) and IDLE (4)
        return self.attention_state.sort_rank

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "source_name": self.source_name,
            "host": self.host,
            "harness": self.harness,
            "native_id": self.native_id,
            "title": self.recap.title or self.title,
            "raw_title": self.title,
            "project": self.project,
            "cwd": self.cwd,
            "branch": self.branch,
            "pane_id": self.pane_id,
            "pane_label": self.pane_label,
            "attention_state": self.attention_state.value,
            "at_rest": self.is_at_rest,
            "blocking_prompt": self.blocking_prompt.to_dict()
            if self.blocking_prompt
            else None,
            "last_activity_at": self.last_activity_at,
            "acknowledged_at": self.acknowledged_at,
            "first_seen_at": self.first_seen_at,
            "url": self.raw_meta.get("session_url", ""),
            "recap": self.recap.to_dict(),
            "meta": self.raw_meta,
        }


@dataclass
class SourceStatus:
    source_name: str
    status: str  # "ok" | "degraded" | "error"
    last_attempt_at: str
    last_ok_at: str | None = None
    error_message: str = ""
    session_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
