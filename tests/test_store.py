"""Tests for SQLite store, priority ordering, recency cutoff, and at-rest acks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from whats_up.models import (
    AttentionState,
    BlockingPrompt,
    SessionRecap,
    SessionRecord,
    SourceStatus,
)
from whats_up.store import WhatsUpStore


def _make_session(
    key: str,
    state: AttentionState,
    hours_ago: float = 0.5,
    *,
    host: str = "portia",
    project: str = "decafclaw",
    cursor: str = "c1",
) -> SessionRecord:
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(hours=hours_ago)).isoformat()
    return SessionRecord(
        session_key=key,
        source_name=host,
        host=host,
        harness="claude-code",
        native_id=key,
        title=f"Session {key}",
        project=project,
        attention_state=state,
        last_activity_at=ts,
        source_cursor=cursor,
        condensed_context=f"User asked about {key}",
        blocking_prompt=BlockingPrompt(
            kind="question",
            question="Proceed?",
            options=["1. Yes", "2. No"],
            fingerprint="abcd1234",
        )
        if state == AttentionState.NEEDS_YOU
        else None,
    )


def test_board_ordering_and_recency_cutoff(tmp_path: Path) -> None:
    store = WhatsUpStore(tmp_path / "test.db")
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)

    store.upsert_sessions(
        "portia",
        [
            _make_session("idle-old", AttentionState.IDLE, hours_ago=30),
            _make_session("idle-recent", AttentionState.IDLE, hours_ago=2),
            _make_session("working-1", AttentionState.WORKING, hours_ago=0.1),
            _make_session("turn-1", AttentionState.YOUR_TURN, hours_ago=1),
            _make_session("ask-1", AttentionState.NEEDS_YOU, hours_ago=3),
            # Working sessions remain visible even with an older timestamp
            _make_session("working-long", AttentionState.WORKING, hours_ago=36),
        ],
    )

    board = store.list_board(recency_hours=24, now=now)
    keys = [s.session_key for s in board]
    assert keys == ["ask-1", "turn-1", "working-1", "working-long", "idle-recent"]


def test_ack_clears_when_new_activity_arrives(tmp_path: Path) -> None:
    store = WhatsUpStore(tmp_path / "test.db")
    s1 = _make_session("s1", AttentionState.YOUR_TURN, hours_ago=1)
    store.upsert_sessions("portia", [s1])

    acked = store.set_acknowledged("s1", True)
    assert acked is not None
    assert acked.is_at_rest is True

    # Polling the same timestamp preserves acknowledgement
    store.upsert_sessions("portia", [s1])
    assert store.get_session("s1").is_at_rest is True

    # New activity after acknowledged_at clears acknowledgement automatically
    s1_newer = _make_session("s1", AttentionState.YOUR_TURN, hours_ago=-1)
    s1_newer.last_activity_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    store.upsert_sessions("portia", [s1_newer])
    assert store.get_session("s1").is_at_rest is False


def test_recap_cache_tracks_source_cursor(tmp_path: Path) -> None:
    store = WhatsUpStore(tmp_path / "test.db")
    s1 = _make_session("s1", AttentionState.WORKING, cursor="hash-1")
    store.upsert_sessions("portia", [s1])

    assert [s.session_key for s in store.sessions_needing_recap()] == ["s1"]

    store.save_recap(
        "s1",
        SessionRecap(
            title="Fix bug",
            intent="Investigate timeout",
            progress="Found root cause",
            next_steps="Add test",
            source_cursor="hash-1",
        ),
    )
    assert store.sessions_needing_recap() == []

    # Same cursor preserves cached recap
    store.upsert_sessions("portia", [_make_session("s1", AttentionState.YOUR_TURN, cursor="hash-1")])
    loaded = store.get_session("s1")
    assert loaded.recap.intent == "Investigate timeout"
    assert store.sessions_needing_recap() == []

    # New cursor triggers re-summarization while keeping previous recap until replaced
    store.upsert_sessions("portia", [_make_session("s1", AttentionState.YOUR_TURN, cursor="hash-2")])
    assert [s.session_key for s in store.sessions_needing_recap()] == ["s1"]
    assert store.get_session("s1").recap.intent == "Investigate timeout"


def test_missing_sessions_marked_closed_and_source_status(tmp_path: Path) -> None:
    store = WhatsUpStore(tmp_path / "test.db")
    store.upsert_sessions("portia", [_make_session("s1", AttentionState.WORKING)])
    store.upsert_sessions("portia", [])
    assert store.get_session("s1").attention_state == AttentionState.CLOSED

    store.update_source_status(
        SourceStatus(
            source_name="portia",
            status="ok",
            last_attempt_at="2026-12-18T18:00:00+00:00",
            last_ok_at="2026-12-18T18:00:00+00:00",
            session_count=1,
        )
    )
    store.update_source_status(
        SourceStatus(
            source_name="portia",
            status="error",
            last_attempt_at="2026-12-18T18:05:00+00:00",
            error_message="ssh timeout",
        )
    )
    statuses = store.list_source_statuses()
    assert len(statuses) == 1
    assert statuses[0].status == "error"
    assert statuses[0].last_ok_at == "2026-12-18T18:00:00+00:00"
    assert statuses[0].error_message == "ssh timeout"
