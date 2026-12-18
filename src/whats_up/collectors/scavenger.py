"""Scavenger & ghflow burndown collector across fleet hosts."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..condense import compute_cursor, format_condensed_context
from ..config import Settings
from ..models import AttentionState, SessionRecord, SourceStatus, parse_iso_dt, utc_now_iso
from . import CollectionResult

_PROBE_SCRIPT_PATH = Path(__file__).with_name("scavenger_probe.py")


def build_sessions_from_scavenger(
    payload: dict[str, Any],
    *,
    host_label: str,
    now: datetime | None = None,
) -> list[SessionRecord]:
    ref_now = now or datetime.now(timezone.utc)
    sessions: list[SessionRecord] = []

    for c_info in payload.get("containers", []):
        cname = c_info.get("container", "scavenger")
        run_state = c_info.get("run_state") or {}
        opencode_running = bool(c_info.get("opencode_running"))
        c_sessions = c_info.get("sessions", [])

        # If a ghflow burndown run_state exists with summary counts, enrich context
        run_summary = ""
        if run_state:
            cur_issue = run_state.get("current_issue") or run_state.get("issue") or ""
            cur_step = run_state.get("current_step") or run_state.get("step") or ""
            counts = run_state.get("counts") or {}
            run_summary = f"ghflow burndown (issue={cur_issue}, step={cur_step}, counts={counts})"

        for idx, ses in enumerate(c_sessions):
            sid = ses["session_id"]
            last_act = ses.get("updated_at") or utc_now_iso()
            act_dt = parse_iso_dt(last_act)
            age_sec = (ref_now - act_dt).total_seconds() if act_dt else 999999.0

            # Most recently updated session in a running opencode container is working
            if opencode_running and idx == 0 and age_sec < 1800:
                att_state = AttentionState.WORKING
            elif age_sec < 3600:
                att_state = AttentionState.IDLE
            else:
                att_state = AttentionState.CLOSED

            cwd = ses.get("cwd", "")
            project = Path(cwd).name if cwd else cname
            title = ses.get("title") or sid

            turns = [(r, t) for r, t in ses.get("recent_turns", [])]
            condensed = format_condensed_context(
                first_prompt=ses.get("first_prompt", ""),
                recent_turns=turns,
                meta_lines=[
                    f"Host: {host_label} (container {cname})",
                    "Harness: opencode (scavenger)",
                    f"CWD: {cwd}" if cwd else "",
                    run_summary,
                ],
            )
            cursor = compute_cursor(
                [str(ses.get("mtime_ns", "")), str(ses.get("size", "")), att_state.value, run_summary]
            )

            sessions.append(
                SessionRecord(
                    session_key=f"{host_label}:opencode:{cname}:{sid}",
                    source_name=f"scavenger:{host_label}",
                    host=host_label,
                    harness="opencode",
                    native_id=sid,
                    title=title,
                    project=project,
                    cwd=cwd,
                    attention_state=att_state,
                    last_activity_at=last_act,
                    source_cursor=cursor,
                    condensed_context=condensed,
                    raw_meta={
                        "container": cname,
                        "opencode_running": opencode_running,
                        "run_state": run_state,
                    },
                )
            )

    return sessions


def _resolve_scavenger_hosts(settings: Settings) -> list[tuple[str, str]]:
    """Return [(display_name, ssh_alias), ...].

    Supports ``WHATSUP_SCAVENGER_HOSTS`` entries formatted as either ``host``
    or ``display_name=user@host``.
    """
    if settings.scavenger_hosts:
        parsed: list[tuple[str, str]] = []
        for item in settings.scavenger_hosts:
            if "=" in item:
                name, alias = item.split("=", 1)
                parsed.append((name.strip(), alias.strip()))
            else:
                parsed.append((item.strip(), item.strip()))
        return parsed

    fleet_path = Path(settings.scavenger_fleet_file).expanduser()
    if fleet_path.is_file():
        try:
            data = json.loads(fleet_path.read_text(encoding="utf-8"))
            hosts = []
            for h in data.get("hosts", []):
                name = h.get("name")
                alias = h.get("ssh_alias") or name
                if name and alias:
                    hosts.append((name, alias))
            if hosts:
                return hosts
        except Exception:
            pass
    return []


async def collect_scavenger_host(
    host_name: str, ssh_alias: str, settings: Settings
) -> CollectionResult:
    source_name = f"scavenger:{host_name}"
    now_iso = utc_now_iso()
    probe_source = _PROBE_SCRIPT_PATH.read_bytes()
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=4",
        ssh_alias,
        f"python3 - --max-age-hours {settings.recency_hours}",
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
                source_name=source_name,
                status="degraded",
                last_attempt_at=now_iso,
                error_message="SSH timed out (host may be asleep)",
            ),
            sessions=[],
            mark_missing_closed=False,
        )
    except Exception as exc:
        return CollectionResult(
            status=SourceStatus(
                source_name=source_name,
                status="degraded",
                last_attempt_at=now_iso,
                error_message=str(exc),
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        return CollectionResult(
            status=SourceStatus(
                source_name=source_name,
                status="degraded",
                last_attempt_at=now_iso,
                error_message=err_text or f"ssh exited {proc.returncode}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return CollectionResult(
            status=SourceStatus(
                source_name=source_name,
                status="error",
                last_attempt_at=now_iso,
                error_message=f"Invalid scavenger probe JSON: {exc}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    sessions = build_sessions_from_scavenger(payload, host_label=host_name)
    return CollectionResult(
        status=SourceStatus(
            source_name=source_name,
            status="ok",
            last_attempt_at=now_iso,
            last_ok_at=now_iso,
            session_count=len(sessions),
        ),
        sessions=sessions,
        mark_missing_closed=True,
    )


async def collect_all_scavenger(settings: Settings) -> list[CollectionResult]:
    if not settings.scavenger_enabled:
        return []
    hosts = _resolve_scavenger_hosts(settings)
    if not hosts:
        return []
    tasks = [collect_scavenger_host(name, alias, settings) for name, alias in hosts]
    return list(await asyncio.gather(*tasks))
