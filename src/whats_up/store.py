"""SQLite persistence for sessions, incremental recaps, acknowledgements, and source health."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import (
    AttentionState,
    BlockingPrompt,
    SessionRecap,
    SessionRecord,
    SourceStatus,
    parse_iso_dt,
    utc_now_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_key TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    host TEXT NOT NULL,
    harness TEXT NOT NULL,
    native_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    pane_id INTEGER,
    pane_label TEXT NOT NULL DEFAULT '',
    attention_state TEXT NOT NULL,
    blocking_prompt_json TEXT,
    last_activity_at TEXT NOT NULL,
    source_cursor TEXT NOT NULL DEFAULT '',
    condensed_context TEXT NOT NULL DEFAULT '',
    recap_json TEXT NOT NULL DEFAULT '{}',
    acknowledged_at TEXT,
    first_seen_at TEXT NOT NULL,
    raw_meta_json TEXT NOT NULL DEFAULT '{}',
    present_in_last_poll INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source_name);
CREATE INDEX IF NOT EXISTS idx_sessions_activity ON sessions(last_activity_at);

CREATE TABLE IF NOT EXISTS source_statuses (
    source_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    last_attempt_at TEXT NOT NULL,
    last_ok_at TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    session_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS answer_ledger (
    ask_key TEXT PRIMARY KEY,
    result_json TEXT NOT NULL,
    recorded_at REAL NOT NULL
);
"""


class WhatsUpStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_session(self, row: sqlite3.Row) -> SessionRecord:
        blocking = (
            BlockingPrompt.from_dict(json.loads(row["blocking_prompt_json"]))
            if row["blocking_prompt_json"]
            else None
        )
        recap = SessionRecap.from_dict(json.loads(row["recap_json"] or "{}"))
        raw_meta = json.loads(row["raw_meta_json"] or "{}")
        return SessionRecord(
            session_key=row["session_key"],
            source_name=row["source_name"],
            host=row["host"],
            harness=row["harness"],
            native_id=row["native_id"],
            title=row["title"],
            project=row["project"],
            cwd=row["cwd"],
            branch=row["branch"],
            pane_id=row["pane_id"],
            pane_label=row["pane_label"],
            attention_state=AttentionState(row["attention_state"]),
            blocking_prompt=blocking,
            last_activity_at=row["last_activity_at"],
            source_cursor=row["source_cursor"],
            condensed_context=row["condensed_context"],
            recap=recap,
            acknowledged_at=row["acknowledged_at"],
            first_seen_at=row["first_seen_at"],
            raw_meta=raw_meta,
        )

    def upsert_sessions(
        self, source_name: str, sessions: list[SessionRecord], *, mark_missing_closed: bool = True
    ) -> list[SessionRecord]:
        """Persist a fresh poll snapshot for `source_name`.

        Preserves existing cached `recap` and `acknowledged_at` across polls,
        clearing `acknowledged_at` automatically when `last_activity_at` advances
        past it. Sessions previously seen from this source that disappear from
        a live poll can be marked `closed` while keeping their cached recap until
        they age out of the recency window.
        """
        now_iso = utc_now_iso()
        seen_keys = {s.session_key for s in sessions}

        with self._lock:
            existing_rows = self._conn.execute(
                "SELECT * FROM sessions WHERE source_name = ?", (source_name,)
            ).fetchall()
            existing_by_key = {r["session_key"]: r for r in existing_rows}

            for s in sessions:
                prev = existing_by_key.get(s.session_key)
                first_seen = prev["first_seen_at"] if prev else (s.first_seen_at or now_iso)

                # Preserve cached recap unless caller already attached a newer one
                recap_json = json.dumps(s.recap.to_dict())
                if prev and not s.recap.source_cursor and prev["recap_json"]:
                    recap_json = prev["recap_json"]

                # Preserve acknowledgement unless new activity occurred after it
                ack_at = prev["acknowledged_at"] if prev else s.acknowledged_at
                if ack_at:
                    ack_dt = parse_iso_dt(ack_at)
                    act_dt = parse_iso_dt(s.last_activity_at)
                    if ack_dt and act_dt and act_dt > ack_dt:
                        ack_at = None

                self._conn.execute(
                    """
                    INSERT INTO sessions (
                        session_key, source_name, host, harness, native_id,
                        title, project, cwd, branch, pane_id, pane_label,
                        attention_state, blocking_prompt_json, last_activity_at,
                        source_cursor, condensed_context, recap_json,
                        acknowledged_at, first_seen_at, raw_meta_json, present_in_last_poll
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(session_key) DO UPDATE SET
                        source_name = excluded.source_name,
                        host = excluded.host,
                        harness = excluded.harness,
                        native_id = excluded.native_id,
                        title = excluded.title,
                        project = excluded.project,
                        cwd = excluded.cwd,
                        branch = excluded.branch,
                        pane_id = excluded.pane_id,
                        pane_label = excluded.pane_label,
                        attention_state = excluded.attention_state,
                        blocking_prompt_json = excluded.blocking_prompt_json,
                        last_activity_at = excluded.last_activity_at,
                        source_cursor = excluded.source_cursor,
                        condensed_context = excluded.condensed_context,
                        recap_json = excluded.recap_json,
                        acknowledged_at = excluded.acknowledged_at,
                        raw_meta_json = excluded.raw_meta_json,
                        present_in_last_poll = 1
                    """,
                    (
                        s.session_key,
                        s.source_name,
                        s.host,
                        s.harness,
                        s.native_id,
                        s.title,
                        s.project,
                        s.cwd,
                        s.branch,
                        s.pane_id,
                        s.pane_label,
                        s.attention_state.value,
                        json.dumps(s.blocking_prompt.to_dict())
                        if s.blocking_prompt
                        else None,
                        s.last_activity_at,
                        s.source_cursor,
                        s.condensed_context,
                        recap_json,
                        ack_at,
                        first_seen,
                        json.dumps(s.raw_meta),
                    ),
                )

            if mark_missing_closed:
                for key, prev in existing_by_key.items():
                    if key not in seen_keys and prev["attention_state"] != AttentionState.CLOSED.value:
                        self._conn.execute(
                            """
                            UPDATE sessions
                            SET attention_state = ?, blocking_prompt_json = NULL, present_in_last_poll = 0
                            WHERE session_key = ?
                            """,
                            (AttentionState.CLOSED.value, key),
                        )

            # Drop stale closed standalone duplicates when a live pane claims the same native_id
            for s in sessions:
                if s.native_id and not s.native_id.startswith("pane-"):
                    self._conn.execute(
                        """
                        DELETE FROM sessions
                        WHERE source_name = ? AND native_id = ? AND session_key != ? AND attention_state = ?
                        """,
                        (source_name, s.native_id, s.session_key, AttentionState.CLOSED.value),
                    )

            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM sessions WHERE source_name = ?", (source_name,)
            ).fetchall()
            return [self._row_to_session(r) for r in updated]

    def get_session(self, session_key: str) -> SessionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_key = ?", (session_key,)
            ).fetchone()
            return self._row_to_session(row) if row else None

    def sessions_needing_recap(self) -> list[SessionRecord]:
        """Return sessions whose source_cursor changed since their last recap."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE condensed_context != ''"
            ).fetchall()
        need: list[SessionRecord] = []
        for row in rows:
            s = self._row_to_session(row)
            if s.source_cursor and s.recap.source_cursor != s.source_cursor:
                need.append(s)
        return need

    def save_recap(self, session_key: str, recap: SessionRecap) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET recap_json = ? WHERE session_key = ?",
                (json.dumps(recap.to_dict()), session_key),
            )
            self._conn.commit()

    def set_acknowledged(self, session_key: str, acknowledged: bool) -> SessionRecord | None:
        value = utc_now_iso() if acknowledged else None
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET acknowledged_at = ? WHERE session_key = ?",
                (value, session_key),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_key = ?", (session_key,)
            ).fetchone()
            return self._row_to_session(row) if row else None

    def list_board(
        self,
        *,
        recency_hours: float = 24.0,
        host: str | None = None,
        state: str | None = None,
        project: str | None = None,
        now: datetime | None = None,
    ) -> list[SessionRecord]:
        ref_now = now or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(hours=recency_hours) if recency_hours > 0 else None

        with self._lock:
            rows = self._conn.execute("SELECT * FROM sessions").fetchall()

        results: list[SessionRecord] = []
        for row in rows:
            s = self._row_to_session(row)
            if host and s.host != host:
                continue
            if state and s.attention_state.value != state:
                continue
            if project and s.project != project:
                continue

            # Live working or needs_you sessions always remain visible even if
            # an activity timestamp is missing/old; others respect recency cutoff.
            if cutoff and s.attention_state not in (
                AttentionState.NEEDS_YOU,
                AttentionState.WORKING,
            ):
                act_dt = parse_iso_dt(s.last_activity_at)
                if act_dt and act_dt < cutoff:
                    continue

            results.append(s)

        results.sort(
            key=lambda s: (
                s.effective_rank,
                -(parse_iso_dt(s.last_activity_at).timestamp() if parse_iso_dt(s.last_activity_at) else 0.0),
                s.session_key,
            )
        )
        return results

    def update_source_status(self, status: SourceStatus) -> None:
        with self._lock:
            prev = self._conn.execute(
                "SELECT last_ok_at FROM source_statuses WHERE source_name = ?",
                (status.source_name,),
            ).fetchone()
            last_ok = status.last_ok_at or (prev["last_ok_at"] if prev else None)
            self._conn.execute(
                """
                INSERT INTO source_statuses (
                    source_name, status, last_attempt_at, last_ok_at, error_message, session_count
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_name) DO UPDATE SET
                    status = excluded.status,
                    last_attempt_at = excluded.last_attempt_at,
                    last_ok_at = excluded.last_ok_at,
                    error_message = excluded.error_message,
                    session_count = excluded.session_count
                """,
                (
                    status.source_name,
                    status.status,
                    status.last_attempt_at,
                    last_ok,
                    status.error_message,
                    status.session_count,
                ),
            )
            self._conn.commit()

    def list_source_statuses(self) -> list[SourceStatus]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM source_statuses ORDER BY source_name"
            ).fetchall()
        return [
            SourceStatus(
                source_name=r["source_name"],
                status=r["status"],
                last_attempt_at=r["last_attempt_at"],
                last_ok_at=r["last_ok_at"],
                error_message=r["error_message"],
                session_count=r["session_count"],
            )
            for r in rows
        ]

    def prune_closed(self, older_than_hours: float = 168.0, *, now: datetime | None = None) -> int:
        ref_now = now or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(hours=older_than_hours)
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_key, last_activity_at FROM sessions WHERE attention_state = ?",
                (AttentionState.CLOSED.value,),
            ).fetchall()
            to_delete = [
                r["session_key"]
                for r in rows
                if (dt := parse_iso_dt(r["last_activity_at"])) and dt < cutoff
            ]
            if to_delete:
                self._conn.executemany(
                    "DELETE FROM sessions WHERE session_key = ?",
                    [(k,) for k in to_delete],
                )
                self._conn.commit()
            return len(to_delete)

    def get_ledger_entry(
        self, ask_key: str, *, retain_seconds: float = 24 * 3600
    ) -> dict | None:
        import time

        cutoff = time.time() - retain_seconds
        with self._lock:
            self._conn.execute("DELETE FROM answer_ledger WHERE recorded_at < ?", (cutoff,))
            row = self._conn.execute(
                "SELECT result_json FROM answer_ledger WHERE ask_key = ?", (ask_key,)
            ).fetchone()
            self._conn.commit()
            return json.loads(row["result_json"]) if row else None

    def record_ledger_entry(
        self, ask_key: str, result: dict, *, retain_seconds: float = 24 * 3600
    ) -> dict:
        import time

        now = time.time()
        cutoff = now - retain_seconds
        with self._lock:
            self._conn.execute("DELETE FROM answer_ledger WHERE recorded_at < ?", (cutoff,))
            existing = self._conn.execute(
                "SELECT result_json FROM answer_ledger WHERE ask_key = ?", (ask_key,)
            ).fetchone()
            if existing:
                self._conn.commit()
                return json.loads(existing["result_json"])
            self._conn.execute(
                "INSERT INTO answer_ledger (ask_key, result_json, recorded_at) VALUES (?, ?, ?)",
                (ask_key, json.dumps(result), now),
            )
            self._conn.commit()
            return dict(result)
