"""Tests for FastAPI endpoints and incremental RecapEngine caching."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from whats_up.app import create_app
from whats_up.config import Settings
from whats_up.models import AttentionState, SessionRecord, SourceStatus
from whats_up.store import WhatsUpStore
from whats_up.summarizer import RecapEngine


async def test_incremental_llm_recap_caches_by_cursor(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "Fix OOM guard",
                                    "intent": "Stop daemon OOMs on large suites.",
                                    "progress": "Added cgroup wrapper and tests.",
                                    "next_steps": "Run suite on scavenger.",
                                }
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        cfg = Settings(
            db_path=tmp_path / "test.db",
            llm_enabled=True,
            llm_base_url="http://mock-otari/api/v1",
        )
        store = WhatsUpStore(cfg.db_path)
        engine = RecapEngine(cfg, client=client)

        ses = SessionRecord(
            session_key="portia:claude-code:1",
            source_name="portia",
            host="portia",
            harness="claude-code",
            native_id="1",
            title="OOM fix",
            attention_state=AttentionState.YOUR_TURN,
            last_activity_at=datetime.now(timezone.utc).isoformat(),
            source_cursor="cursor-v1",
            condensed_context="Initial user request:\nFix OOM guard",
        )
        store.upsert_sessions("portia", [ses])

        n1 = await engine.refresh_pending(store)
        assert n1 == 1
        assert calls == 1

        # Second pass with unchanged cursor must incur 0 LLM calls
        n2 = await engine.refresh_pending(store)
        assert n2 == 0
        assert calls == 1
        assert store.get_session("portia:claude-code:1").recap.intent == "Stop daemon OOMs on large suites."
        store.close()


def test_board_api_ack_and_degraded_sources(tmp_path: Path) -> None:
    cfg = Settings(db_path=tmp_path / "api.db", llm_enabled=False)
    store = WhatsUpStore(cfg.db_path)
    store.upsert_sessions(
        "portia",
        [
            SessionRecord(
                session_key="portia:claude-code:p1",
                source_name="portia",
                host="portia",
                harness="claude-code",
                native_id="p1",
                title="Test session",
                project="decafclaw",
                attention_state=AttentionState.YOUR_TURN,
                last_activity_at=datetime.now(timezone.utc).isoformat(),
                source_cursor="c1",
                condensed_context="Initial user request:\nWrite tests",
            )
        ],
    )
    store.update_source_status(
        SourceStatus(
            source_name="decafclaw",
            status="error",
            last_attempt_at=datetime.now(timezone.utc).isoformat(),
            error_message="connection refused",
        )
    )

    app = create_app(cfg, store=store, start_poller=False)
    with TestClient(app) as client:
        html_resp = client.get("/")
        assert html_resp.status_code == 200
        assert "What's Up" in html_resp.text
        assert "view-rows" in html_resp.text
        assert "viewToggle" in html_resp.text
        assert "whats_up_snoozed" in html_resp.text
        assert "snooze-btn" in html_resp.text

        board = client.get("/api/board").json()
        assert len(board["sessions"]) == 1
        assert board["sources"][0]["status"] == "error"

        ack_resp = client.post(
            "/api/sessions/portia:claude-code:p1/ack",
            json={"acknowledged": True},
        )
        assert ack_resp.status_code == 200
        assert ack_resp.json()["at_rest"] is True

        health = client.get("/api/health").json()
        assert health["status"] == "degraded"
    store.close()
