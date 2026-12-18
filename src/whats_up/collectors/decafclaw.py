"""DecafClaw web conversation collector."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..condense import compute_cursor, format_condensed_context
from ..config import Settings
from ..models import AttentionState, BlockingPrompt, SessionRecord, SourceStatus, parse_iso_dt, utc_now_iso
from . import CollectionResult

_PROBE_SCRIPT_PATH = Path(__file__).with_name("decafclaw_probe.py")

_WAITING_TOOLS = {
    "ask_user_text",
    "ask_user_multiple_choice",
    "send_ask",
    "project_update_spec",
    "project_update_plan",
}


def build_sessions_from_decafclaw(
    payload: dict[str, Any],
    *,
    host_label: str = "decafclaw",
    public_url: str = "",
    idle_after_minutes: int = 240,
    now: datetime | None = None,
) -> list[SessionRecord]:
    ref_now = now or datetime.now(timezone.utc)
    sessions: list[SessionRecord] = []

    for conv in payload.get("conversations", []):
        conv_id = conv["conv_id"]
        title = conv.get("title") or conv_id
        pending_tools: list[str] = conv.get("pending_tools") or []
        last_role = conv.get("last_role", "")
        last_act = conv.get("last_timestamp") or conv.get("updated_at") or utc_now_iso()
        act_dt = parse_iso_dt(last_act)
        age_sec = (ref_now - act_dt).total_seconds() if act_dt else 999999.0

        blocking_prompt: BlockingPrompt | None = None
        if any(t in _WAITING_TOOLS for t in pending_tools):
            att_state = AttentionState.NEEDS_YOU
            tool_list = ", ".join(t for t in pending_tools if t in _WAITING_TOOLS)
            blocking_prompt = BlockingPrompt(
                kind="question",
                question=f"Waiting on user response ({tool_list})",
                options=[],
                fingerprint=compute_cursor([conv_id, tool_list]),
            )
        elif pending_tools or (last_role in ("user", "tool") and age_sec < 180):
            att_state = AttentionState.WORKING
        elif age_sec > idle_after_minutes * 60:
            att_state = AttentionState.IDLE
        else:
            att_state = AttentionState.YOUR_TURN

        turns = [(r, t) for r, t in conv.get("recent_turns", [])]
        profile = conv.get("agent_profile", "")
        meta_lines = [
            f"Host: {host_label}",
            f"Harness: decafclaw",
            f"Conversation: {conv_id}",
            f"Profile: {profile}" if profile else "",
            f"Pending tools: {', '.join(pending_tools)}" if pending_tools else "",
        ]
        condensed = format_condensed_context(
            first_prompt=conv.get("first_prompt", ""),
            recent_turns=turns,
            meta_lines=meta_lines,
        )
        cursor = compute_cursor(
            [
                str(conv.get("mtime_ns", "")),
                str(conv.get("size", "")),
                att_state.value,
                title,
            ]
        )

        base_url = public_url.rstrip("/")
        session_url = f"{base_url}/?conv={conv_id}" if base_url else ""

        sessions.append(
            SessionRecord(
                session_key=f"{host_label}:decafclaw:{conv_id}",
                source_name="decafclaw",
                host=host_label,
                harness="decafclaw",
                native_id=conv_id,
                title=title,
                project="DecafClaw" if not profile else f"DecafClaw ({profile})",
                attention_state=att_state,
                blocking_prompt=blocking_prompt,
                last_activity_at=last_act,
                source_cursor=cursor,
                condensed_context=condensed,
                raw_meta={
                    "conv_id": conv_id,
                    "user_id": conv.get("user_id", ""),
                    "agent_profile": profile,
                    "pending_tools": pending_tools,
                    "session_url": session_url,
                },
            )
        )

    return sessions


async def collect_decafclaw(settings: Settings) -> CollectionResult:
    now_iso = utc_now_iso()
    if not settings.decafclaw_enabled:
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="ok",
                last_attempt_at=now_iso,
                last_ok_at=now_iso,
                error_message="disabled",
                session_count=0,
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    probe_source = _PROBE_SCRIPT_PATH.read_bytes()
    remote_args = [
        "python3",
        "-",
        "--data-dir",
        settings.decafclaw_data_dir,
        "--max-age-hours",
        str(settings.recency_hours),
    ]
    if settings.decafclaw_user:
        remote_args += ["--user", settings.decafclaw_user]

    if settings.decafclaw_ssh_host in ("", "local", "localhost"):
        cmd = remote_args
    else:
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            settings.decafclaw_ssh_host,
            " ".join(remote_args),
        ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=probe_source),
            timeout=settings.ssh_timeout_sec,
        )
    except asyncio.TimeoutError:
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"DecafClaw probe timed out after {settings.ssh_timeout_sec}s",
            ),
            sessions=[],
            mark_missing_closed=False,
        )
    except Exception as exc:
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"DecafClaw probe failed: {exc}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="error",
                last_attempt_at=now_iso,
                error_message=err_text or f"probe exited {proc.returncode}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"Invalid DecafClaw probe JSON: {exc}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    if not payload.get("available"):
        return CollectionResult(
            status=SourceStatus(
                source_name="decafclaw",
                status="error",
                last_attempt_at=now_iso,
                error_message=payload.get("error", "unavailable"),
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    sessions = build_sessions_from_decafclaw(
        payload, public_url=settings.decafclaw_public_url
    )
    return CollectionResult(
        status=SourceStatus(
            source_name="decafclaw",
            status="ok",
            last_attempt_at=now_iso,
            last_ok_at=now_iso,
            session_count=len(sessions),
        ),
        sessions=sessions,
        mark_missing_closed=True,
    )
