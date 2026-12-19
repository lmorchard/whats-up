"""Tests for ANSI classification, non-agent filtering, and Portia session correlation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from whats_up.ansi import classify_pane, is_agent_pane
from whats_up.collectors.portia import build_sessions_from_probe
from whats_up.models import AttentionState


def test_non_agent_panes_are_filtered_out() -> None:
    assert is_agent_pane(title="btop", wideboi_status="working", lines=["CPU 12%"]) is False
    assert (
        is_agent_pane(
            title="lmorchard@Portia:~/devel/mine/gh-project-workflow",
            wideboi_status="idle",
            lines=["% "],
        )
        is False
    )
    assert (
        is_agent_pane(
            title="ghflow watch",
            wideboi_status="working",
            lines=["Polling board lmorchard/6"],
            matched_process="ghflow",
        )
        is False
    )
    assert (
        is_agent_pane(
            title="~/.agents/skills/ghflow/bin/ghflow-runner watch",
            wideboi_status="working",
            lines=["Watching queue"],
        )
        is False
    )
    assert (
        is_agent_pane(
            title="π ⠋ 🗂️ TRIA: Triage ghflow GitHub issues",
            wideboi_status="working",
            lines=["\x1b[38;2;131;246;104m⠏ 1m\x1b[39m > DeepSeek V4.1 Flash"],
        )
        is True
    )


def test_ghost_text_is_not_flagged_as_needs_you() -> None:
    lines = [
        "✻ Cooked for 45s · done 10:24 AM",
        "────────────────────────",
        "❯\u00a0\x1b[2mremove the merged worktrees\x1b[m",
        "────────────────────────",
        "  ⏵⏵ auto mode on (shift+tab to cycle)",
    ]
    res = classify_pane(wideboi_status="done", lines=lines)
    assert res.attention_state == AttentionState.YOUR_TURN
    assert res.blocking_prompt is None
    assert res.reason == "ghost_suggestion"


def test_ask_panel_is_flagged_as_needs_you_with_fingerprint() -> None:
    lines = [
        "┌─ Ask ──────────────────────┐",
        "│ Which deployment target?   │",
        "│ ❯ ◉ 1. myriad-docker       │",
        "│   ○ 2. decafclaw           │",
        "│ Submit                     │",
        "└────────────────────────────┘",
    ]
    res = classify_pane(wideboi_status="needs_input", lines=lines)
    assert res.attention_state == AttentionState.NEEDS_YOU
    assert res.blocking_prompt is not None
    assert res.blocking_prompt.kind == "question"
    assert "Which deployment target?" in res.blocking_prompt.question
    assert len(res.blocking_prompt.options) == 2
    assert len(res.blocking_prompt.fingerprint) == 16


def test_permission_prompt_is_flagged_as_needs_you() -> None:
    lines = [
        "Bash command",
        "  rm -rf build/",
        "Do you want to proceed?",
        "❯ 1. Yes",
        "  2. Yes, allow for this session",
        "  3. No",
        "Esc to cancel",
    ]
    res = classify_pane(wideboi_status="needs_input", lines=lines)
    assert res.attention_state == AttentionState.NEEDS_YOU
    assert res.blocking_prompt is not None
    assert res.blocking_prompt.kind == "permission"
    assert len(res.blocking_prompt.options) == 3


def test_omp_spinner_is_working() -> None:
    lines = [
        " \x1b[48;2;15;18;22m \x1b[38;2;131;246;104m⠏ 1m\x1b[39m > DeepSeek V4.1 Flash > 📁 ~/devel/mine/gh-project-workflow",
        "\x1b[38;2;131;246;104m╰─ \x1b[m",
    ]
    res = classify_pane(wideboi_status="working", lines=lines)
    assert res.attention_state == AttentionState.WORKING


def test_build_sessions_merges_wideboi_and_standalone_without_duplication() -> None:
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(minutes=10)).isoformat()
    payload = {
        "collected_at": now.isoformat(),
        "wideboi": {
            "available": True,
            "panes": [
                {
                    "pane": 2,
                    "status": "working",
                    "title": "btop",
                    "cwd": "",
                    "lines": ["Mem: 20G/64G"],
                },
                {
                    "pane": 28,
                    "status": "working",
                    "title": "π ⠋ TRIA: Triage ghflow",
                    "cwd": "",
                    "lines": [" ⠏ 1m > DeepSeek > 📁 ~/devel/mine/gh-project-workflow"],
                },
                {
                    "pane": 30,
                    "status": "done",
                    "title": "✳ Hosted Ichabod browsers",
                    "cwd": "",
                    "lines": [
                        "✻ Cooked for 45s · done 10:24 AM",
                        "❯\u00a0\x1b[2mremove the merged worktrees\x1b[m",
                    ],
                },
            ],
        },
        "processes": [
            {
                "pid": 53037,
                "comm": "claude",
                "cwd": "/Users/lmorchard/devel/ichabod-evals",
                "under_wideboi": True,
            },
            {
                "pid": 68267,
                "comm": "omp",
                "cwd": "/Users/lmorchard/devel/standalone-repo",
                "under_wideboi": False,
            },
        ],
        "claude_live": [
            {
                "pid": 53037,
                "sessionId": "uuid-claude-30",
                "cwd": "/Users/lmorchard/devel/ichabod-evals",
                "name": "Hosted Ichabod browsers",
                "status": "idle",
            }
        ],
        "transcripts": [
            {
                "harness": "claude-code",
                "path": "/Users/lmorchard/.claude/projects/ichabod/uuid-claude-30.jsonl",
                "session_id": "uuid-claude-30",
                "cwd": "/Users/lmorchard/devel/ichabod-evals",
                "title": "Hosted Ichabod browsers",
                "first_prompt": "Check hosted browsers",
                "recent_turns": [["user", "Check hosted browsers"], ["assistant", "Done."]],
                "last_role": "assistant",
                "last_activity_at": recent_iso,
                "mtime_ns": 100,
                "size": 200,
            },
            {
                "harness": "oh-my-pi",
                "path": "/Users/lmorchard/.omp/agent/sessions/standalone/s2.jsonl",
                "session_id": "uuid-omp-standalone",
                "cwd": "/Users/lmorchard/devel/standalone-repo",
                "title": "Standalone refactor",
                "first_prompt": "Refactor parser",
                "recent_turns": [["user", "Refactor parser"]],
                "last_role": "user",
                "last_activity_at": recent_iso,
                "mtime_ns": 300,
                "size": 400,
            },
        ],
        "git": {
            "/Users/lmorchard/devel/ichabod-evals": {"branch": "main", "dirty_files": 2},
        },
    }

    sessions = build_sessions_from_probe(payload, now=now)
    # btop excluded; pane 30 merged with uuid-claude-30 (no duplicate!)
    assert len(sessions) == 3
    by_key = {s.session_key: s for s in sessions}
    assert "portia:oh-my-pi:pane-28" in by_key
    assert by_key["portia:oh-my-pi:pane-28"].attention_state == AttentionState.WORKING
    assert by_key["portia:claude-code:pane-30"].attention_state == AttentionState.YOUR_TURN
    assert by_key["portia:claude-code:pane-30"].branch == "main"
    assert by_key["portia:oh-my-pi:uuid-omp-standalone"].attention_state == AttentionState.WORKING


def test_two_omp_panes_same_cwd_keep_distinct_transcripts() -> None:
    now = datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(minutes=2)).isoformat()
    old_iso = (now - timedelta(days=4)).isoformat()
    payload = {
        "collected_at": now.isoformat(),
        "wideboi": {
            "available": True,
            "panes": [
                {
                    "pane": 28,
                    "status": "working",
                    "title": "π ⠋ TRIA: Triage ghflow",
                    "cwd": "",
                    "lines": [" ⠋ 1m > DeepSeek > 📁 ~/devel/mine/gh-project-workflow"],
                },
                {
                    "pane": 43,
                    "status": "done",
                    "title": "π > MULTI: Multi-repo support",
                    "cwd": "",
                    "lines": [" 📁 ~/devel/mine/gh-project-workflow"],
                },
                {
                    "pane": 6,
                    "status": "idle",
                    "title": "fx4a-dashboard",
                    "cwd": "",
                    "lines": [
                        'Session renamed to "DEMO: demo video"',
                        " 📁 ~/ichabod-local/demo",
                    ],
                },
            ],
        },
        "processes": [
            {
                "pid": 101,
                "comm": "omp",
                "cwd": "/Users/lmorchard/devel/mine/gh-project-workflow",
                "session_file": "/sessions/tria.jsonl",
                "under_wideboi": True,
            },
            {
                "pid": 102,
                "comm": "omp",
                "cwd": "/Users/lmorchard/devel/mine/gh-project-workflow",
                "session_file": "/sessions/multi.jsonl",
                "under_wideboi": True,
            },
            {
                "pid": 103,
                "comm": "omp",
                "cwd": "/Users/lmorchard/ichabod-local/demo",
                "session_file": "/sessions/demo.jsonl",
                "under_wideboi": True,
            },
        ],
        "claude_live": [],
        "transcripts": [
            {
                "harness": "oh-my-pi",
                "path": "/sessions/tria.jsonl",
                "session_id": "ses-tria",
                "cwd": "/Users/lmorchard/devel/mine/gh-project-workflow",
                "title": "TRIA: Triage ghflow",
                "first_prompt": "Triage issues",
                "recent_turns": [["assistant", "Triaged 3 issues"]],
                "last_role": "assistant",
                "last_activity_at": recent_iso,
                "mtime_ns": 10,
                "size": 100,
            },
            {
                "harness": "oh-my-pi",
                "path": "/sessions/multi.jsonl",
                "session_id": "ses-multi",
                "cwd": "/Users/lmorchard/devel/mine/gh-project-workflow",
                "title": "MULTI: Multi-repo support",
                "first_prompt": "Support multi-repo",
                "recent_turns": [["assistant", "Opened PR #605"]],
                "last_role": "assistant",
                "last_activity_at": recent_iso,
                "mtime_ns": 20,
                "size": 200,
            },
            {
                "harness": "oh-my-pi",
                "path": "/sessions/demo.jsonl",
                "session_id": "ses-demo",
                "cwd": "/Users/lmorchard/ichabod-local/demo",
                "title": "DEMO: demo video",
                "first_prompt": "Record demo take",
                "recent_turns": [["assistant", "Ready to record"]],
                "last_role": "assistant",
                "last_activity_at": old_iso,
                "mtime_ns": 30,
                "size": 300,
            },
        ],
        "git": {},
    }

    sessions = build_sessions_from_probe(payload, now=now)
    by_key = {s.session_key: s for s in sessions}
    assert by_key["portia:oh-my-pi:pane-28"].native_id == "ses-tria"
    assert by_key["portia:oh-my-pi:pane-43"].native_id == "ses-multi"
    assert by_key["portia:oh-my-pi:pane-6"].native_id == "ses-demo"
    assert "Ready to record" in by_key["portia:oh-my-pi:pane-6"].condensed_context
