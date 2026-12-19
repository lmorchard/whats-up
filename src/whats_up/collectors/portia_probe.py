#!/usr/bin/env python3
"""Remote/local read-only probe for Portia coding agents and wideboi panes.

Standard-library only, Python 3.9+ compatible. Designed to be executed on portia
via `ssh portia python3 -` with arguments, printing a single JSON payload to stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WRAPPER_RE = re.compile(
    r"<(local-command-caveat|system-reminder|command-name|command-message|command-args"
    r"|task-notification|local-command-stdout)>.*?</\1>",
    re.DOTALL,
)


def strip_wrappers(text: str) -> str:
    return WRAPPER_RE.sub("", text).strip()


def run_cmd(
    cmd: List[str], timeout: float = 10.0, env: Optional[Dict[str, str]] = None
) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def discover_wideboi_socks() -> List[str]:
    """Find candidate wideboi unix sockets across macOS TMPDIR and /tmp."""
    import glob

    patterns = []
    tmpdir = os.environ.get("TMPDIR", "")
    if tmpdir:
        patterns.append(os.path.join(tmpdir.rstrip("/"), "wideboi-*", "*.sock"))
    patterns.extend(
        [
            "/var/folders/*/*/T/wideboi-*/*.sock",
            "/tmp/wideboi-*/*.sock",
        ]
    )
    found: List[Tuple[float, str]] = []
    seen = set()
    for pat in patterns:
        for path in glob.glob(pat):
            if path in seen:
                continue
            seen.add(path)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0.0
            found.append((mtime, path))
    found.sort(reverse=True)
    return [p for _, p in found]


def find_wideboi(explicit: str = "") -> Optional[str]:
    candidates = [
        explicit,
        os.environ.get("WIDEBOI_BIN", ""),
        shutil.which("wideboi") or "",
        str(Path.home() / "devel" / "mine" / "wideboi" / "bin" / "wideboi"),
        str(Path.home() / ".local" / "bin" / "wideboi"),
        "/opt/homebrew/bin/wideboi",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _parse_wideboi_toml(path: Path) -> Dict[str, Any]:
    """Minimal stdlib reader for top-level keys in .wideboi.toml (Python 3.9+)."""
    if not path.is_file():
        return {}
    out: Dict[str, Any] = {}
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("["):
                break  # Stop at first section table ([[startup]], etc.)
            if "=" not in line:
                continue
            key, val = [x.strip() for x in line.split("=", 1)]
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                out[key] = val[1:-1]
            elif val.lower() == "true":
                out[key] = True
            elif val.lower() == "false":
                out[key] = False
    except Exception:
        return {}
    return out


def discover_wideboi_web(
    wideboi_bin: Optional[str],
    active_sock: Optional[str],
    server_args: str = "",
    server_cwd: str = "",
) -> Dict[str, Any]:
    """Discover wideboi web port, TLS flag, and auth token from config/log/args."""
    cfg: Dict[str, Any] = {}
    candidates = [
        Path.home() / ".wideboi.toml",
        Path(server_cwd) / ".wideboi.toml" if server_cwd else None,
        Path(wideboi_bin).resolve().parent.parent / ".wideboi.toml" if wideboi_bin else None,
    ]
    for cand in candidates:
        if cand and cand.is_file():
            cfg = _parse_wideboi_toml(cand)
            if cfg:
                break

    port: Optional[int] = None
    tls: bool = bool(cfg.get("tls", True)) and not bool(cfg.get("disable_tls", False))
    token: str = str(cfg.get("websocket_token", "") or "")

    ws_addr = str(cfg.get("websocket", "") or "")
    if ":" in ws_addr:
        try:
            port = int(ws_addr.rsplit(":", 1)[1])
        except ValueError:
            pass

    # Active server log next to socket is authoritative for live port & tls
    if active_sock:
        log_path = Path(active_sock).with_suffix(".server.log")
        if log_path.is_file():
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
                for line in tail:
                    m_addr = re.search(r"\baddr=\S*:(\d+)\b", line)
                    if m_addr:
                        port = int(m_addr.group(1))
                    m_tls = re.search(r"\btls=(true|false)\b", line)
                    if m_tls:
                        tls = m_tls.group(1) == "true"
            except Exception:
                pass

    # CLI flags on live server process override config
    if server_args:
        m_ws = re.search(r"--websocket(?:=|\s+)\S*:(\d+)", server_args)
        if m_ws:
            port = int(m_ws.group(1))
        m_tok = re.search(r"--websocket-token(?:=|\s+)(\S+)", server_args)
        if m_tok:
            token = m_tok.group(1)

    if port is None:
        return {}
    return {"port": port, "tls": tls, "token": token}


def probe_wideboi(wideboi_bin: Optional[str], session: str = "") -> Dict[str, Any]:
    if not wideboi_bin:
        return {"available": False, "error": "wideboi binary not found", "panes": []}

    base = [wideboi_bin]
    if session:
        base += ["-L", session]

    cmd_env: Optional[Dict[str, str]] = None
    active_sock: Optional[str] = None
    rc, out, err = run_cmd(base + ["status"], timeout=10.0)
    if rc == 0:
        sock_name = f"{session or 'default'}.sock"
        for s in discover_wideboi_socks():
            if os.path.basename(s) == sock_name:
                active_sock = s
                break
    elif not session:
        for sock in discover_wideboi_socks():
            cand_env = {**os.environ, "WIDEBOI_SOCK": sock}
            cand_rc, cand_out, cand_err = run_cmd(base + ["status"], timeout=10.0, env=cand_env)
            if cand_rc == 0:
                rc, out, err, cmd_env, active_sock = cand_rc, cand_out, cand_err, cand_env, sock
                break

    if rc != 0:
        return {
            "available": False,
            "error": err.strip() or f"wideboi status exited {rc}",
            "panes": [],
        }

    panes: List[Dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        pane_id = int(parts[0])
        width = int(parts[1])
        height = int(parts[2])
        status = parts[3]
        rest = parts[4:]
        # Last token is CWD (or "-")
        cwd = ""
        if rest and (rest[-1] == "-" or rest[-1].startswith("/") or rest[-1].startswith("~")):
            raw_cwd = rest[-1]
            cwd = "" if raw_cwd == "-" else os.path.expanduser(raw_cwd)
            title = " ".join(rest[:-1]).strip()
        else:
            title = " ".join(rest).strip()

        _, dump_out, _ = run_cmd(
            base + ["dump-pane", str(pane_id), "--ansi", "-n", "30"],
            timeout=5.0,
            env=cmd_env,
        )
        panes.append(
            {
                "pane": pane_id,
                "width": width,
                "height": height,
                "status": status,
                "title": title,
                "cwd": cwd,
                "lines": dump_out.splitlines(),
            }
        )

    # Grab wideboi server args/cwd if running
    server_args = ""
    server_cwd = ""
    ps_rc, ps_out, _ = run_cmd(["ps", "-axo", "pid=,args="], timeout=4.0)
    if ps_rc == 0:
        for line in ps_out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit() and "wideboi" in parts[1] and "server" in parts[1]:
                server_args = parts[1]
                _, lsof_out, _ = run_cmd(["lsof", "-a", "-p", parts[0], "-d", "cwd", "-Fn"], timeout=3.0)
                for l in lsof_out.splitlines():
                    if l.startswith("n"):
                        server_cwd = l[1:]
                        break
                break

    web_info = discover_wideboi_web(wideboi_bin, active_sock, server_args, server_cwd)
    return {"available": True, "error": "", "panes": panes, "web": web_info}


def probe_processes() -> List[Dict[str, Any]]:
    rc, out, _ = run_cmd(["ps", "-axo", "pid=,ppid=,tty=,comm=,args="], timeout=5.0)
    if rc != 0:
        return []

    procs: List[Dict[str, Any]] = []
    wideboi_pids = set()
    all_rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        ppid = int(parts[1])
        tty = parts[2]
        comm = Path(parts[3]).name
        args = parts[4] if len(parts) > 4 else comm
        exe = Path(args.split()[0]).name if args else comm
        all_rows.append((pid, ppid, tty, exe, args))
        if ("wideboi" in exe or "wideboi" in comm) and "server" in args:
            wideboi_pids.add(pid)

    interesting = {"claude", "codex", "omp", "opencode", "btop", "htop", "top"}
    parent_map = {pid: ppid for pid, ppid, _, _, _ in all_rows}

    def under_wideboi(pid: int) -> bool:
        cur = pid
        for _ in range(8):
            ppid = parent_map.get(cur, 0)
            if ppid in wideboi_pids:
                return True
            if ppid <= 1 or ppid == cur:
                break
            cur = ppid
        return False

    target_pids = []
    for pid, ppid, tty, comm, args in all_rows:
        is_agent = comm in interesting or ("ghflow" in args and "python" in comm)
        if is_agent and tty not in ("??", "?"):
            target_pids.append(pid)

    cwds_by_pid: Dict[int, str] = {}
    session_files_by_pid: Dict[int, str] = {}
    if target_pids:
        rc_lsof, lsof_out, _ = run_cmd(
            ["lsof", "-a", "-p", ",".join(str(p) for p in target_pids), "-Fn"],
            timeout=5.0,
        )
        if rc_lsof == 0:
            cur_pid = None
            cur_fd = ""
            for line in lsof_out.splitlines():
                if line.startswith("p") and line[1:].isdigit():
                    cur_pid = int(line[1:])
                    cur_fd = ""
                elif line.startswith("f"):
                    cur_fd = line[1:]
                elif line.startswith("n") and cur_pid is not None:
                    path_val = line[1:]
                    if cur_fd == "cwd":
                        cwds_by_pid[cur_pid] = path_val
                    elif path_val.endswith(".jsonl") and (
                        "/.omp/agent/sessions/" in path_val
                        or "/.claude/projects/" in path_val
                        or "/.codex/sessions/" in path_val
                    ):
                        session_files_by_pid[cur_pid] = path_val

    for pid, ppid, tty, comm, args in all_rows:
        if pid not in target_pids:
            continue
        kind = comm
        if "ghflow" in args and comm not in interesting:
            kind = "ghflow"
        procs.append(
            {
                "pid": pid,
                "ppid": ppid,
                "tty": tty,
                "comm": kind,
                "cwd": cwds_by_pid.get(pid, ""),
                "session_file": session_files_by_pid.get(pid, ""),
                "under_wideboi": under_wideboi(pid),
                "args": args[:200],
            }
        )
    return procs


def probe_claude_live_sessions() -> List[Dict[str, Any]]:
    sess_dir = Path.home() / ".claude" / "sessions"
    if not sess_dir.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for path in sess_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid = int(data.get("pid", 0))
            if pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except OSError:
                continue
            items.append(data)
        except Exception:
            continue
    return items


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return strip_wrappers(content)
    if isinstance(content, list):
        texts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ]
        return strip_wrappers("\n".join(texts))
    return ""


def _parse_jsonl_head_tail(path: Path, harness: str) -> Dict[str, Any]:
    """Read head (intent/meta) + tail (recent turns) without loading huge transcripts."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        head_bytes = fh.read(48 * 1024)
        tail_offset = max(0, size - 256 * 1024)
        fh.seek(tail_offset)
        tail_bytes = fh.read()

    def decode_lines(raw: bytes, drop_first: bool = False) -> List[Dict[str, Any]]:
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if drop_first and lines:
            lines = lines[1:]
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                continue
        return out

    head_objs = decode_lines(head_bytes, drop_first=False)
    tail_objs = decode_lines(tail_bytes, drop_first=(tail_offset > 0))

    meta: Dict[str, Any] = {
        "session_id": "",
        "cwd": "",
        "branch": "",
        "title": "",
        "first_prompt": "",
        "recent_turns": [],
        "last_role": "",
        "last_timestamp": "",
    }

    def ingest_record(obj: Dict[str, Any], is_head: bool) -> None:
        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts:
            meta["last_timestamp"] = ts

        if harness == "claude-code":
            if obj.get("sessionId") and not meta["session_id"]:
                meta["session_id"] = str(obj["sessionId"])
            if obj.get("cwd") and not meta["cwd"]:
                meta["cwd"] = str(obj["cwd"])
            if obj.get("gitBranch") and not meta["branch"]:
                meta["branch"] = str(obj["gitBranch"])
            if obj.get("type") == "ai-title" and obj.get("aiTitle"):
                meta["title"] = str(obj["aiTitle"])
            if obj.get("isSidechain") is True or obj.get("isMeta") is True:
                return
            rtype = obj.get("type")
            if rtype in ("user", "assistant"):
                text = _extract_claude_text(obj.get("message", {}).get("content"))
                if text:
                    if is_head and rtype == "user" and not meta["first_prompt"]:
                        meta["first_prompt"] = text[:1200]
                    if not is_head:
                        meta["recent_turns"].append((rtype, text))
                        meta["last_role"] = rtype

        elif harness == "codex":
            rtype = obj.get("type")
            payload = obj.get("payload") or {}
            if rtype == "session_meta":
                if payload.get("session_id"):
                    meta["session_id"] = str(payload["session_id"])
                if payload.get("cwd"):
                    meta["cwd"] = str(payload["cwd"])
                git_info = payload.get("git") or {}
                if git_info.get("branch"):
                    meta["branch"] = str(git_info["branch"])
            elif rtype == "response_item":
                role = payload.get("role")
                if role in ("user", "assistant"):
                    texts = [
                        c.get("text", "")
                        for c in payload.get("content", [])
                        if isinstance(c, dict)
                        and c.get("type") in ("input_text", "output_text")
                        and c.get("text")
                    ]
                    text = strip_wrappers("\n".join(texts))
                    if text:
                        if is_head and role == "user" and not meta["first_prompt"]:
                            meta["first_prompt"] = text[:1200]
                        if not is_head:
                            meta["recent_turns"].append((role, text))
                            meta["last_role"] = role

        elif harness == "oh-my-pi":
            rtype = obj.get("type")
            if rtype == "session":
                if obj.get("id"):
                    meta["session_id"] = str(obj["id"])
                if obj.get("cwd"):
                    meta["cwd"] = str(obj["cwd"])
                if obj.get("title"):
                    meta["title"] = str(obj["title"])
            elif rtype == "title_change" and obj.get("title"):
                meta["title"] = str(obj["title"])
            elif rtype == "custom_message" and obj.get("customType") == "skill-prompt":
                typed = (obj.get("details") or {}).get("prompt") or ""
                if typed:
                    if is_head and not meta["first_prompt"]:
                        meta["first_prompt"] = str(typed)[:1200]
                    if not is_head:
                        meta["recent_turns"].append(("user", str(typed)))
                        meta["last_role"] = "user"
            elif rtype == "message" and isinstance(obj.get("message"), dict):
                msg = obj["message"]
                role = msg.get("role")
                if role in ("user", "assistant"):
                    texts = [
                        b.get("text", "")
                        for b in (msg.get("content") or [])
                        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                    ]
                    text = strip_wrappers("\n".join(texts))
                    if text:
                        if is_head and role == "user" and not meta["first_prompt"]:
                            meta["first_prompt"] = text[:1200]
                        if not is_head:
                            meta["recent_turns"].append((role, text))
                            meta["last_role"] = role

    for obj in head_objs:
        ingest_record(obj, is_head=True)
    for obj in tail_objs:
        ingest_record(obj, is_head=False)

    if not meta["session_id"]:
        meta["session_id"] = path.stem
    meta["recent_turns"] = meta["recent_turns"][-12:]
    return meta


def probe_transcripts(
    max_age_hours: float, extra_session_files: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    cutoff = time.time() - (max_age_hours * 3600.0)
    results: List[Dict[str, Any]] = []
    seen_paths: set = set()

    def add_jsonl(path: Path, harness: str, *, force: bool = False) -> None:
        resolved = str(path)
        if resolved in seen_paths:
            return
        try:
            st = path.stat()
        except OSError:
            return
        if not force and st.st_mtime < cutoff:
            return
        try:
            parsed = _parse_jsonl_head_tail(path, harness)
        except Exception:
            return
        seen_paths.add(resolved)
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
        results.append(
            {
                "harness": harness,
                "path": resolved,
                "mtime_ns": getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)),
                "size": st.st_size,
                "last_activity_at": parsed.get("last_timestamp") or mtime_iso,
                "mtime_iso": mtime_iso,
                **parsed,
            }
        )

    # First ensure any transcript held open by a live process is always included,
    # even if its mtime is older than max_age_hours.
    for sf in extra_session_files or []:
        if not sf:
            continue
        p = Path(sf)
        if "/.omp/agent/sessions/" in sf:
            add_jsonl(p, "oh-my-pi", force=True)
        elif "/.claude/projects/" in sf:
            add_jsonl(p, "claude-code", force=True)
        elif "/.codex/sessions/" in sf:
            add_jsonl(p, "codex", force=True)

    claude_root = Path.home() / ".claude" / "projects"
    if claude_root.is_dir():
        for p in claude_root.glob("*/*.jsonl"):
            if "subagents" not in p.parts and UUID_RE.match(p.stem):
                add_jsonl(p, "claude-code")

    codex_root = Path.home() / ".codex" / "sessions"
    if codex_root.is_dir():
        for p in codex_root.glob("*/*/*/*.jsonl"):
            add_jsonl(p, "codex")

    omp_root = Path.home() / ".omp" / "agent" / "sessions"
    if omp_root.is_dir():
        for p in omp_root.glob("*/*.jsonl"):
            add_jsonl(p, "oh-my-pi")

    opencode_db = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    if opencode_db.is_file():
        try:
            conn = sqlite3.connect(f"file:{opencode_db}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            cutoff_ms = int(cutoff * 1000)
            sessions = conn.execute(
                "SELECT * FROM session WHERE time_updated >= ? ORDER BY time_updated DESC LIMIT 30",
                (cutoff_ms,),
            ).fetchall()
            for ses in sessions:
                proj = conn.execute(
                    "SELECT worktree FROM project WHERE id = ?", (ses["project_id"],)
                ).fetchone()
                cwd = proj["worktree"] if proj else ""
                msgs = conn.execute(
                    "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created",
                    (ses["id"],),
                ).fetchall()
                turns: List[Tuple[str, str]] = []
                first_prompt = ""
                for msg in msgs:
                    mdata = json.loads(msg["data"])
                    role = mdata.get("role")
                    if role not in ("user", "assistant"):
                        continue
                    parts = conn.execute(
                        "SELECT data FROM part WHERE message_id = ? ORDER BY time_created",
                        (msg["id"],),
                    ).fetchall()
                    texts = []
                    for part in parts:
                        pdata = json.loads(part["data"])
                        if pdata.get("type") == "text" and pdata.get("text"):
                            texts.append(pdata["text"])
                    joined = strip_wrappers("\n".join(texts))
                    if joined:
                        if role == "user" and not first_prompt:
                            first_prompt = joined[:1200]
                        turns.append((role, joined))
                updated_iso = datetime.fromtimestamp(
                    ses["time_updated"] / 1000.0, tz=timezone.utc
                ).isoformat()
                results.append(
                    {
                        "harness": "opencode",
                        "path": str(opencode_db),
                        "session_id": ses["id"],
                        "cwd": cwd,
                        "branch": "",
                        "title": ses["title"] or ses["slug"] or ses["id"],
                        "first_prompt": first_prompt,
                        "recent_turns": turns[-12:],
                        "last_role": turns[-1][0] if turns else "",
                        "last_timestamp": updated_iso,
                        "mtime_iso": updated_iso,
                        "last_activity_at": updated_iso,
                        "mtime_ns": int(ses["time_updated"] * 1_000_000),
                        "size": len(msgs),
                    }
                )
            conn.close()
        except Exception:
            pass

    return results


def probe_git_info(cwds: List[str]) -> Dict[str, Dict[str, Any]]:
    info: Dict[str, Dict[str, Any]] = {}
    for cwd in sorted(set(c for c in cwds if c and os.path.isdir(c))):
        rc_b, branch_out, _ = run_cmd(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"], timeout=2.5
        )
        if rc_b != 0:
            continue
        rc_s, status_out, _ = run_cmd(
            ["git", "-C", cwd, "status", "--porcelain"], timeout=2.5
        )
        dirty = len(status_out.splitlines()) if rc_s == 0 else 0
        rc_l, log_out, _ = run_cmd(
            ["git", "-C", cwd, "log", "-1", "--oneline"], timeout=2.5
        )
        info[cwd] = {
            "branch": branch_out.strip(),
            "dirty_files": dirty,
            "last_commit": log_out.strip() if rc_l == 0 else "",
        }
    return info


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age-hours", type=float, default=24.0)
    parser.add_argument("--wideboi-bin", default="")
    parser.add_argument("--wideboi-session", default="")
    args = parser.parse_args()

    wb_bin = find_wideboi(args.wideboi_bin)
    wideboi = probe_wideboi(wb_bin, args.wideboi_session)
    procs = probe_processes()
    claude_live = probe_claude_live_sessions()
    open_session_files = [p.get("session_file", "") for p in procs if p.get("session_file")]
    transcripts = probe_transcripts(args.max_age_hours, extra_session_files=open_session_files)

    cwds = (
        [p.get("cwd", "") for p in wideboi.get("panes", [])]
        + [p.get("cwd", "") for p in procs]
        + [c.get("cwd", "") for c in claude_live]
        + [t.get("cwd", "") for t in transcripts]
    )
    git_info = probe_git_info(cwds)

    payload = {
        "host": os.uname().nodename,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "wideboi": wideboi,
        "processes": procs,
        "claude_live": claude_live,
        "transcripts": transcripts,
        "git": git_info,
    }
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
