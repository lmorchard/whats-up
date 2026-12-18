"""Source collectors for portia, decafclaw, and scavenger hosts."""

from __future__ import annotations

from dataclasses import dataclass

from ..models import SessionRecord, SourceStatus


@dataclass
class CollectionResult:
    status: SourceStatus
    sessions: list[SessionRecord]
    mark_missing_closed: bool = True
