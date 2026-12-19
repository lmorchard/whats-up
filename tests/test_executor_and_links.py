"""Tests for deep-links, normalized prompt fingerprints, fail-closed replies, and ledger."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from whats_up.ansi import prompt_fingerprint
from whats_up.app import create_app
from whats_up.collectors.decafclaw import build_sessions_from_decafclaw
from whats_up.collectors.portia import build_sessions_from_probe
from whats_up.config import Settings
from whats_up.executor import execute_wideboi_reply
from whats_up.models import AttentionState, BlockingPrompt, SessionRecord
from whats_up.store import WhatsUpStore


def test_fingerprint_ignores_volatile_timers_and_spinners() -> None:
    fp1 = prompt_fingerprint("⠋ Merge PR #390? (1m 12s · 42%)", ["1. Yes", "2. No"])
    fp2 = prompt_fingerprint("⠹ Merge PR #390? (2m 05s · 43%)", ["1. Yes", "2. No"])
    fp3 = prompt_fingerprint("Merge PR #391?", ["1. Yes", "2. No"])
    assert fp1 == fp2
    assert fp1 != fp3


def test_deep_links_for_decafclaw_and_portia_wideboi() -> None:
    now = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    decaf = build_sessions_from_decafclaw(
        {
            "available": True,
            "conversations": [
                {
                    "conv_id": "web-lmorchard-abc123",
                    "title": "Test",
                    "updated_at": now.isoformat(),
                    "last_role": "assistant",
                    "pending_tools": [],
                }
            ],
        },
        public_url="https://decafclaw.bun-velociraptor.ts.net/",
        now=now,
    )
    assert decaf[0].to_api_dict()["url"] == "https://decafclaw.bun-velociraptor.ts.net/?conv=web-lmorchard-abc123"

    portia = build_sessions_from_probe(
        {
            "collected_at": now.isoformat(),
            "wideboi": {
                "available": True,
                "web": {"port": 8099, "tls": True, "token": "foobarbaz"},
                "panes": [
                    {
                        "pane": 28,
                        "status": "working",
                        "title": "π ⠋ TRIA: Triage",
                        "cwd": "",
                        "lines": [" ⠋ 1m > DeepSeek"],
                    }
                ],
            },
            "processes": [],
            "claude_live": [],
            "transcripts": [],
            "git": {},
        },
        now=now,
    )
    assert portia[0].to_api_dict()["url"] == "https://portia:8099/?pane=28&token=foobarbaz"


def test_discover_wideboi_web_reads_toml_and_server_log(tmp_path: Path) -> None:
    from whats_up.collectors.portia_probe import discover_wideboi_web

    repo = tmp_path / "wideboi"
    (repo / "bin").mkdir(parents=True)
    wb_bin = repo / "bin" / "wideboi"
    wb_bin.write_text("#!/bin/sh\n")
    (repo / ".wideboi.toml").write_text(
        'session = "wideboi"\nwebsocket = "0.0.0.0:8099"\nwebsocket_token = "secret123"\n'
    )
    sock = tmp_path / "wideboi.sock"
    sock.write_text("")
    (tmp_path / "wideboi.server.log").write_text(
        'time=2026-12-18T22:52:32Z level=INFO msg="websocket server listening" addr=[::]:8099 token=***REDACTED*** tls=true\n'
    )
    web = discover_wideboi_web(str(wb_bin), str(sock), "", str(repo))
    assert web == {"port": 8099, "tls": True, "token": "secret123"}


async def test_reply_refuses_stale_fingerprint_without_sending(tmp_path: Path) -> None:
    cfg = Settings(db_path=tmp_path / "reply.db")
    store = WhatsUpStore(cfg.db_path)
    sent_calls: list[dict] = []

    async def fake_rpc(req: dict) -> dict:
        if req["op"] == "dump":
            return {
                "ok": True,
                "lines": [
                    "┌─ Ask ──────────────┐",
                    "│ Merge #391 instead? │",
                    "│ ❯ ◉ 1. Yes          │",
                    "│   ○ 2. No           │",
                    "│ Submit              │",
                    "└─────────────────────┘",
                ],
            }
        sent_calls.append(req)
        return {"ok": True}

    status, res = await execute_wideboi_reply(
        settings=cfg,
        store=store,
        pane_id=28,
        expected_fingerprint="stale00000000000",
        kind="option",
        value="1",
        settle_sec=0,
        rpc=fake_rpc,
    )
    assert status == 409
    assert res["refused"] is True
    assert res["reason"] == "changed"
    assert sent_calls == []
    store.close()


async def test_reply_applies_and_replays_first_answer_wins(tmp_path: Path) -> None:
    cfg = Settings(db_path=tmp_path / "reply2.db")
    store = WhatsUpStore(cfg.db_path)

    ask_lines = [
        "┌─ Ask ──────────────┐",
        "│ Deploy to myriad?  │",
        "│ ❯ ◉ 1. Yes         │",
        "│   ○ 2. No          │",
        "│ Submit             │",
        "└────────────────────┘",
    ]
    fp = prompt_fingerprint("Deploy to myriad?", ["❯ ◉ 1. Yes", "○ 2. No"])

    phase = {"sent": False, "rpc_calls": []}

    async def fake_rpc(req: dict) -> dict:
        phase["rpc_calls"].append(req["op"])
        if req["op"] == "dump":
            if not phase["sent"]:
                return {"ok": True, "lines": ask_lines}
            return {"ok": True, "lines": [" ⠋ 1s > DeepSeek"]}
        phase["sent"] = True
        return {"ok": True}

    s1, r1 = await execute_wideboi_reply(
        settings=cfg,
        store=store,
        pane_id=28,
        expected_fingerprint=fp,
        kind="option",
        value="1",
        settle_sec=0,
        rpc=fake_rpc,
    )
    assert s1 == 200
    assert r1["applied"] is True
    assert r1["duplicate"] is False

    # Retry with same (pane, fingerprint) replays ledger without touching terminal
    before_count = len(phase["rpc_calls"])
    s2, r2 = await execute_wideboi_reply(
        settings=cfg,
        store=store,
        pane_id=28,
        expected_fingerprint=fp,
        kind="option",
        value="1",
        settle_sec=0,
        rpc=fake_rpc,
    )
    assert s2 == 200
    assert r2["applied"] is True
    assert r2["duplicate"] is True
    assert len(phase["rpc_calls"]) == before_count
    store.close()


def test_reply_api_rejects_non_wideboi_session(tmp_path: Path) -> None:
    cfg = Settings(db_path=tmp_path / "api_reply.db", llm_enabled=False)
    store = WhatsUpStore(cfg.db_path)
    store.upsert_sessions(
        "decafclaw",
        [
            SessionRecord(
                session_key="decafclaw:decafclaw:web-1",
                source_name="decafclaw",
                host="decafclaw",
                harness="decafclaw",
                native_id="web-1",
                title="Web chat",
                attention_state=AttentionState.NEEDS_YOU,
                last_activity_at=datetime.now(timezone.utc).isoformat(),
                blocking_prompt=BlockingPrompt(
                    kind="question", question="Choose?", fingerprint="abcd1234"
                ),
            )
        ],
    )
    app = create_app(cfg, store=store, start_poller=False)
    with TestClient(app) as client:
        resp = client.post(
            "/api/sessions/decafclaw:decafclaw:web-1/reply",
            json={"expected_fingerprint": "abcd1234", "kind": "option", "value": "1"},
        )
        assert resp.status_code == 501
    store.close()
