"""Portia collector — merges wideboi pane triage, live processes, and transcripts."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..ansi import classify_pane, is_agent_pane, strip_sgr
from ..condense import compute_cursor, format_condensed_context
from ..config import Settings
from ..models import AttentionState, SessionRecord, SourceStatus, parse_iso_dt, utc_now_iso
from . import CollectionResult

_PROBE_SCRIPT_PATH = Path(__file__).with_name("portia_probe.py")

_HARNESS_PROCESS_MAP = {
    "claude": "claude-code",
    "codex": "codex",
    "omp": "oh-my-pi",
    "opencode": "opencode",
}


def _short_project(cwd: str) -> str:
    if not cwd:
        return ""
    clean = cwd
    if "/.worktrees/" in clean:
        clean = clean.split("/.worktrees/")[0]
    if "/.claude/worktrees/" in clean:
        clean = clean.split("/.claude/worktrees/")[0]
    return Path(clean).name or clean


def _normalize_title_match(text: str) -> str:
    # Strip spinner/status glyphs (all braille spinner frames) for comparing titles
    cleaned = re.sub(r"^[π✳◐◑◒◓⠀-⣿>\s]+", "", text or "")
    return cleaned.strip().lower()


def _infer_harness_from_pane(title: str, lines: list[str], matched_proc: dict[str, Any] | None) -> str:
    if matched_proc and matched_proc.get("comm") in _HARNESS_PROCESS_MAP:
        return _HARNESS_PROCESS_MAP[matched_proc["comm"]]
    if title.lstrip().startswith("π"):
        return "oh-my-pi"
    tail = "\n".join(strip_sgr(l) for l in lines[-15:])
    if "DeepSeek" in tail or "⤵" in tail:
        return "oh-my-pi"
    if "OpenAI Codex" in tail:
        return "codex"
    if "opencode" in tail.lower():
        return "opencode"
    return "claude-code"


def _extract_cwd_from_lines(lines: list[str]) -> str:
    for line in lines[-6:]:
        clean = strip_sgr(line)
        m = re.search(r"📁\s+(~?/[^\s>]+)", clean)
        if m:
            return m.group(1)
    return ""


def _pick_transcript_for_pane(
    *,
    harness: str,
    cwd: str,
    title: str,
    claude_live_entry: dict[str, Any] | None,
    matched_proc: dict[str, Any] | None,
    transcripts: list[dict[str, Any]],
    used_keys: set[str],
) -> dict[str, Any] | None:
    def unused(t: dict[str, Any]) -> bool:
        return f"{t['harness']}:{t['session_id']}" not in used_keys

    if matched_proc and matched_proc.get("session_file"):
        for t in transcripts:
            if t.get("path") == matched_proc["session_file"] and unused(t):
                return t

    if claude_live_entry:
        sid = claude_live_entry.get("sessionId")
        for t in transcripts:
            if t.get("session_id") == sid and unused(t):
                return t

    norm_title = _normalize_title_match(title)
    candidates = [t for t in transcripts if unused(t)]

    # Prefer same harness + exact/substring title match
    if norm_title:
        for t in candidates:
            t_title = _normalize_title_match(t.get("title", ""))
            if t.get("harness") == harness and t_title and (
                t_title == norm_title or norm_title in t_title or t_title in norm_title
            ):
                return t

    # Next prefer same harness + CWD match (most recent)
    if cwd:
        norm_cwd = cwd.rstrip("/")
        cwd_matches = [
            t
            for t in candidates
            if t.get("harness") == harness
            and (t.get("cwd", "").rstrip("/") == norm_cwd or t.get("cwd", "").endswith(norm_cwd.lstrip("~")))
        ]
        if cwd_matches:
            cwd_matches.sort(key=lambda x: x.get("last_activity_at", ""), reverse=True)
            return cwd_matches[0]

    return None


def _build_wideboi_pane_url(
    pane_id: int,
    web_info: dict[str, Any],
    *,
    wideboi_url: str = "",
    wideboi_host: str = "portia",
) -> str:
    token = str(web_info.get("token") or "")
    params: list[tuple[str, str]] = [("pane", str(pane_id))]
    if token:
        params.append(("token", token))

    if wideboi_url:
        base = wideboi_url.rstrip("/")
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}{urlencode(params)}"

    port = web_info.get("port")
    if not port:
        return ""
    scheme = "https" if web_info.get("tls", True) else "http"
    host = wideboi_host or "portia"
    return f"{scheme}://{host}:{int(port)}/?{urlencode(params)}"


def build_sessions_from_probe(
    payload: dict[str, Any],
    *,
    host_label: str = "portia",
    wideboi_url: str = "",
    wideboi_host: str = "portia",
    idle_after_minutes: int = 240,
    now: datetime | None = None,
) -> list[SessionRecord]:
    """Convert raw portia_probe JSON into normalized SessionRecords."""
    ref_now = now or datetime.now(timezone.utc)
    wideboi = payload.get("wideboi", {})
    panes = wideboi.get("panes", [])
    procs = payload.get("processes", [])
    claude_live = payload.get("claude_live", [])
    transcripts = payload.get("transcripts", [])
    git_map = payload.get("git", {})

    claude_by_pid = {int(c["pid"]): c for c in claude_live if c.get("pid")}
    claude_by_name = {
        _normalize_title_match(c.get("name", "")): c
        for c in claude_live
        if c.get("name")
    }

    sessions: list[SessionRecord] = []
    used_transcript_keys: set[str] = set()
    used_pids: set[int] = set()

    # 1. Process wideboi panes, filtering out non-agents (btop, ghflow, shells)
    for pane in panes:
        pane_id = int(pane["pane"])
        title = pane.get("title", "")
        wb_status = pane.get("status", "idle")
        lines = pane.get("lines", [])
        pane_cwd = pane.get("cwd", "") or _extract_cwd_from_lines(lines)

        # Match live Claude session or wideboi-child process
        claude_entry = claude_by_name.get(_normalize_title_match(title))
        matched_proc = None
        if claude_entry:
            pid = int(claude_entry["pid"])
            matched_proc = next((p for p in procs if p["pid"] == pid), None)
            if not pane_cwd:
                pane_cwd = claude_entry.get("cwd", "")
        # Also look up live transcript by normalized title / screen-renamed title
        # before falling back to CWD so two agents in the same repo don't swap transcripts.
        screen_title = ""
        for line in lines[-6:]:
            clean = strip_sgr(line)
            m = re.search(r'Session renamed to "([^"]+)"', clean)
            if m:
                screen_title = m.group(1)

        if not matched_proc:
            # Try matching open session file via transcript title first
            for candidate_title in (title, screen_title):
                nt = _normalize_title_match(candidate_title)
                if not nt:
                    continue
                t_by_title = next(
                    (
                        t
                        for t in transcripts
                        if f"{t['harness']}:{t['session_id']}" not in used_transcript_keys
                        and _normalize_title_match(t.get("title", "")) == nt
                    ),
                    None,
                )
                if t_by_title:
                    matched_proc = next(
                        (
                            p
                            for p in procs
                            if p["pid"] not in used_pids
                            and p.get("session_file") == t_by_title.get("path")
                        ),
                        None,
                    )
                    if matched_proc:
                        break

        if not matched_proc and pane_cwd:
            norm_cwd = pane_cwd.rstrip("/")
            for p in procs:
                if (
                    p.get("under_wideboi")
                    and p["pid"] not in used_pids
                    and p.get("cwd", "").rstrip("/").endswith(norm_cwd.lstrip("~"))
                ):
                    matched_proc = p
                    break

        matched_comm = matched_proc.get("comm", "") if matched_proc else ""
        if not is_agent_pane(
            title=title,
            wideboi_status=wb_status,
            lines=lines,
            matched_process=matched_comm,
        ):
            continue

        if matched_proc:
            used_pids.add(matched_proc["pid"])
            if not pane_cwd and matched_proc.get("cwd"):
                pane_cwd = matched_proc["cwd"]

        harness = _infer_harness_from_pane(title, lines, matched_proc)
        t_match = _pick_transcript_for_pane(
            harness=harness,
            cwd=pane_cwd,
            title=screen_title or title,
            claude_live_entry=claude_entry,
            matched_proc=matched_proc,
            transcripts=transcripts,
            used_keys=used_transcript_keys,
        )
        if t_match:
            used_transcript_keys.add(f"{t_match['harness']}:{t_match['session_id']}")
            if not pane_cwd:
                pane_cwd = t_match.get("cwd", "")

        proc_status = claude_entry.get("status", "") if claude_entry else ""
        cls = classify_pane(
            wideboi_status=wb_status,
            lines=lines,
            process_status=proc_status,
        )

        # Resolve last activity timestamp
        last_act = (
            (t_match.get("last_activity_at") if t_match else "")
            or payload.get("collected_at")
            or utc_now_iso()
        )
        act_dt = parse_iso_dt(last_act)
        att_state = cls.attention_state
        if (
            att_state == AttentionState.YOUR_TURN
            and act_dt
            and (ref_now - act_dt).total_seconds() > idle_after_minutes * 60
        ):
            att_state = AttentionState.IDLE

        git_info = git_map.get(pane_cwd, {})
        branch = git_info.get("branch") or (t_match.get("branch", "") if t_match else "")
        clean_title = (
            (t_match.get("title") if t_match else "")
            or (claude_entry.get("name") if claude_entry else "")
            or _normalize_title_match(title)
            or f"Pane {pane_id}"
        )
        # Preserve original readable casing if normalized matched title was used
        if not (t_match and t_match.get("title")) and not (claude_entry and claude_entry.get("name")):
            clean_title = re.sub(r"^[π✳◐◑◒◓⠀-⣿>\s]+", "", title).strip() or f"Pane {pane_id}"

        screen_tail = "\n".join(strip_sgr(l).rstrip() for l in lines[-12:] if strip_sgr(l).strip())
        meta_lines = [
            f"Host: {host_label}",
            f"Harness: {harness}",
            f"Wideboi pane: #{pane_id} ({title.strip()})",
            f"CWD: {pane_cwd}" if pane_cwd else "",
            f"Git branch: {branch} (dirty: {git_info.get('dirty_files', 0)})" if branch else "",
            f"Last commit: {git_info.get('last_commit')}" if git_info.get("last_commit") else "",
        ]
        condensed = format_condensed_context(
            first_prompt=t_match.get("first_prompt", "") if t_match else "",
            recent_turns=t_match.get("recent_turns", []) if t_match else [],
            screen_tail=screen_tail,
            meta_lines=meta_lines,
        )
        cursor_parts = [
            str(t_match.get("mtime_ns", "")) if t_match else "",
            str(t_match.get("size", "")) if t_match else "",
            att_state.value,
            cls.blocking_prompt.fingerprint if cls.blocking_prompt else "",
            screen_tail[-400:] if att_state != AttentionState.WORKING else "",
        ]
        native_id = (t_match.get("session_id") if t_match else "") or f"pane-{pane_id}"

        web_info = wideboi.get("web") or {}
        session_url = _build_wideboi_pane_url(
            pane_id,
            web_info,
            wideboi_url=wideboi_url,
            wideboi_host=wideboi_host or host_label,
        )

        sessions.append(
            SessionRecord(
                session_key=f"{host_label}:{harness}:pane-{pane_id}",
                source_name=host_label,
                host=host_label,
                harness=harness,
                native_id=native_id,
                title=clean_title,
                project=_short_project(pane_cwd),
                cwd=pane_cwd,
                branch=branch,
                pane_id=pane_id,
                pane_label=title.strip(),
                attention_state=att_state,
                blocking_prompt=cls.blocking_prompt,
                last_activity_at=last_act,
                source_cursor=compute_cursor(cursor_parts),
                condensed_context=condensed,
                raw_meta={
                    "in_wideboi": True,
                    "wideboi_status": wb_status,
                    "classification_reason": cls.reason,
                    "dirty_files": git_info.get("dirty_files", 0),
                    "last_commit": git_info.get("last_commit", ""),
                    "suggestion_text": cls.suggestion_text,
                    "session_url": session_url,
                },
            )
        )

    # 2. Standalone live processes outside wideboi + recent transcript sessions
    live_by_cwd: dict[str, dict[str, Any]] = {}
    for p in procs:
        if p["pid"] in used_pids or p["comm"] not in _HARNESS_PROCESS_MAP:
            continue
        if not p.get("under_wideboi") and p.get("cwd"):
            live_by_cwd[p["cwd"].rstrip("/")] = p

    for t in transcripts:
        t_key = f"{t['harness']}:{t['session_id']}"
        if t_key in used_transcript_keys:
            continue
        cwd = t.get("cwd", "")
        harness = t["harness"]

        matched_live = live_by_cwd.get(cwd.rstrip("/"))
        claude_match = next(
            (c for c in claude_by_pid.values() if c.get("sessionId") == t["session_id"]),
            None,
        )
        is_live = bool(matched_live or claude_match)

        last_role = t.get("last_role", "")
        last_act = t.get("last_activity_at") or t.get("mtime_iso") or utc_now_iso()
        act_dt = parse_iso_dt(last_act)

        if not is_live:
            att_state = AttentionState.CLOSED
        elif (claude_match and claude_match.get("status") == "busy") or last_role == "user":
            att_state = AttentionState.WORKING
        elif act_dt and (ref_now - act_dt).total_seconds() > idle_after_minutes * 60:
            att_state = AttentionState.IDLE
        else:
            att_state = AttentionState.YOUR_TURN

        git_info = git_map.get(cwd, {})
        branch = git_info.get("branch") or t.get("branch", "")
        title = t.get("title") or _short_project(cwd) or t["session_id"][:8]

        condensed = format_condensed_context(
            first_prompt=t.get("first_prompt", ""),
            recent_turns=t.get("recent_turns", []),
            meta_lines=[
                f"Host: {host_label}",
                f"Harness: {harness} (standalone CLI)" if is_live else f"Harness: {harness} (recent)",
                f"CWD: {cwd}" if cwd else "",
                f"Git branch: {branch} (dirty: {git_info.get('dirty_files', 0)})" if branch else "",
            ],
        )
        cursor = compute_cursor(
            [str(t.get("mtime_ns", "")), str(t.get("size", "")), att_state.value]
        )

        sessions.append(
            SessionRecord(
                session_key=f"{host_label}:{harness}:{t['session_id']}",
                source_name=host_label,
                host=host_label,
                harness=harness,
                native_id=t["session_id"],
                title=title,
                project=_short_project(cwd),
                cwd=cwd,
                branch=branch,
                attention_state=att_state,
                last_activity_at=last_act,
                source_cursor=cursor,
                condensed_context=condensed,
                raw_meta={
                    "in_wideboi": False,
                    "live_process": is_live,
                    "dirty_files": git_info.get("dirty_files", 0),
                    "last_commit": git_info.get("last_commit", ""),
                },
            )
        )

    return sessions


async def collect_portia(settings: Settings) -> CollectionResult:
    now_iso = utc_now_iso()
    if not settings.portia_enabled:
        return CollectionResult(
            status=SourceStatus(
                source_name="portia",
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
        "--max-age-hours",
        str(settings.recency_hours),
    ]
    if settings.portia_wideboi_bin:
        remote_args += ["--wideboi-bin", settings.portia_wideboi_bin]
    if settings.portia_wideboi_session:
        remote_args += ["--wideboi-session", settings.portia_wideboi_session]

    if settings.portia_ssh_host in ("", "local", "localhost"):
        cmd = remote_args
    else:
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            settings.portia_ssh_host,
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
                source_name="portia",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"SSH probe timed out after {settings.ssh_timeout_sec}s",
            ),
            sessions=[],
            mark_missing_closed=False,
        )
    except Exception as exc:
        return CollectionResult(
            status=SourceStatus(
                source_name="portia",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"Probe failed: {exc}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        return CollectionResult(
            status=SourceStatus(
                source_name="portia",
                status="error",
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
                source_name="portia",
                status="error",
                last_attempt_at=now_iso,
                error_message=f"Invalid probe JSON: {exc}",
            ),
            sessions=[],
            mark_missing_closed=False,
        )

    wb_info = payload.get("wideboi", {})
    sessions = build_sessions_from_probe(
        payload,
        host_label="portia",
        wideboi_url=settings.portia_wideboi_url,
        wideboi_host=settings.portia_wideboi_host,
    )
    degraded_msg = ""
    status_val = "ok"
    if not wb_info.get("available"):
        status_val = "degraded"
        degraded_msg = f"wideboi unavailable: {wb_info.get('error', 'unknown')}"

    return CollectionResult(
        status=SourceStatus(
            source_name="portia",
            status=status_val,
            last_attempt_at=now_iso,
            last_ok_at=now_iso,
            error_message=degraded_msg,
            session_count=len(sessions),
        ),
        sessions=sessions,
        mark_missing_closed=True,
    )
