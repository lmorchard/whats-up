"""Tests for DecafClaw and Scavenger session builders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from whats_up.collectors.decafclaw import build_sessions_from_decafclaw
from whats_up.collectors.scavenger import build_sessions_from_scavenger
from whats_up.models import AttentionState


def test_decafclaw_pending_ask_maps_to_needs_you() -> None:
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    payload = {
        "available": True,
        "conversations": [
            {
                "conv_id": "web-lmorchard-1111",
                "user_id": "lmorchard",
                "title": "Dashboard Spec",
                "updated_at": (now - timedelta(minutes=5)).isoformat(),
                "last_timestamp": (now - timedelta(minutes=5)).isoformat(),
                "last_role": "assistant",
                "pending_tools": ["ask_user_multiple_choice"],
                "first_prompt": "Let's design a dashboard",
                "recent_turns": [["user", "Let's design a dashboard"]],
                "mtime_ns": 10,
                "size": 500,
            },
            {
                "conv_id": "web-lmorchard-2222",
                "user_id": "lmorchard",
                "title": "Old chat",
                "updated_at": (now - timedelta(hours=8)).isoformat(),
                "last_timestamp": (now - timedelta(hours=8)).isoformat(),
                "last_role": "assistant",
                "pending_tools": [],
                "first_prompt": "Look up DNS",
                "recent_turns": [["assistant", "Done."]],
                "mtime_ns": 11,
                "size": 300,
            },
        ],
    }

    sessions = build_sessions_from_decafclaw(payload, now=now)
    assert len(sessions) == 2
    assert sessions[0].attention_state == AttentionState.NEEDS_YOU
    assert sessions[0].blocking_prompt is not None
    assert sessions[1].attention_state == AttentionState.IDLE


def test_scavenger_burndown_builder() -> None:
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    payload = {
        "containers": [
            {
                "container": "scavenger-env-ghflow-1",
                "opencode_running": True,
                "run_state": {
                    "current_issue": "#2319",
                    "current_step": "implement-issue",
                    "counts": {"open": 5, "done": 3},
                },
                "sessions": [
                    {
                        "session_id": "ses_abc",
                        "title": "Implement #2319",
                        "cwd": "/workspace/decafclaw",
                        "updated_at": (now - timedelta(minutes=3)).isoformat(),
                        "mtime_ns": 999,
                        "size": 12,
                        "first_prompt": "Implement thinking level control",
                        "recent_turns": [["user", "Implement thinking level control"]],
                    }
                ],
            }
        ]
    }
    sessions = build_sessions_from_scavenger(payload, host_label="mandelbrot3", now=now)
    assert len(sessions) == 1
    assert sessions[0].attention_state == AttentionState.WORKING
    assert sessions[0].host == "mandelbrot3"
    assert "#2319" in sessions[0].condensed_context


def test_resolve_scavenger_hosts_supports_display_alias() -> None:
    from whats_up.collectors.scavenger import _resolve_scavenger_hosts
    from whats_up.config import Settings

    cfg = Settings(scavenger_hosts=["mandelbrot3=scavenger@mandelbrot3", "underberg"])
    assert _resolve_scavenger_hosts(cfg) == [
        ("mandelbrot3", "scavenger@mandelbrot3"),
        ("underberg", "underberg"),
    ]
