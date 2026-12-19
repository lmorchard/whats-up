"""Fail-closed quick-answer executor for wideboi panes.

Implements the wideboi-babysitting invariants:
1. Verify live pane prompt fingerprint before sending keystrokes.
2. First-answer-wins SQLite ledger (only records successful applications).
3. Verify after acting that the blocking prompt disappeared.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from typing import Any, Awaitable, Callable

from .ansi import classify_pane
from .config import Settings
from .models import BlockingPrompt
from .store import WhatsUpStore

_REMOTE_HELPER = r"""
import glob, json, os, shutil, subprocess, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
explicit = req.get("bin", "")
cands = [
    explicit,
    os.environ.get("WIDEBOI_BIN", ""),
    shutil.which("wideboi") or "",
    str(Path.home() / "devel" / "mine" / "wideboi" / "bin" / "wideboi"),
    str(Path.home() / ".local" / "bin" / "wideboi"),
    "/opt/homebrew/bin/wideboi",
]
wb = next((c for c in cands if c and os.path.isfile(c) and os.access(c, os.X_OK)), None)
if not wb:
    print(json.dumps({"ok": False, "error": "wideboi binary not found"}))
    raise SystemExit(0)

base = [wb]
if req.get("session"):
    base += ["-L", req["session"]]

def pick_env():
    p = subprocess.run(base + ["status"], capture_output=True, text=True, timeout=8)
    if p.returncode == 0 or req.get("session"):
        return None
    pats = []
    td = os.environ.get("TMPDIR", "")
    if td:
        pats.append(os.path.join(td.rstrip("/"), "wideboi-*", "*.sock"))
    pats.extend(["/var/folders/*/*/T/wideboi-*/*.sock", "/tmp/wideboi-*/*.sock"])
    socks = []
    for pat in pats:
        socks.extend(glob.glob(pat))
    for sock in sorted(set(socks), key=lambda s: os.path.getmtime(s), reverse=True):
        env = {**os.environ, "WIDEBOI_SOCK": sock}
        p2 = subprocess.run(base + ["status"], capture_output=True, text=True, timeout=8, env=env)
        if p2.returncode == 0:
            return env
    return None

cmd_env = pick_env()
pane = str(req["pane"])
if req["op"] == "dump":
    p = subprocess.run(base + ["dump-pane", pane, "--ansi", "-n", "30"], capture_output=True, text=True, timeout=10, env=cmd_env)
    if p.returncode != 0:
        print(json.dumps({"ok": False, "error": p.stderr.strip() or f"dump-pane exited {p.returncode}"}))
    else:
        print(json.dumps({"ok": True, "lines": p.stdout.splitlines()}))
elif req["op"] == "send":
    for step in req.get("sends", []):
        cmd = base + ["send", pane, step["text"]]
        if step.get("enter"):
            cmd.append("--enter")
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=cmd_env)
        if p.returncode != 0:
            print(json.dumps({"ok": False, "error": p.stderr.strip() or f"send exited {p.returncode}"}))
            raise SystemExit(0)
    print(json.dumps({"ok": True}))
"""

PaneRpc = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def ssh_pane_rpc(settings: Settings, req: dict[str, Any]) -> dict[str, Any]:
    remote_cmd = f"python3 -c {shlex.quote(_REMOTE_HELPER)}"
    if settings.portia_ssh_host in ("", "local", "localhost"):
        cmd = ["python3", "-c", _REMOTE_HELPER]
    else:
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            settings.portia_ssh_host,
            remote_cmd,
        ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(
        proc.communicate(input=json.dumps(req).encode("utf-8")),
        timeout=settings.ssh_timeout_sec,
    )
    if proc.returncode != 0:
        return {"ok": False, "error": stderr.decode("utf-8", errors="replace").strip() or f"ssh exited {proc.returncode}"}
    try:
        return json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"invalid helper JSON: {exc}"}


def _validate_sends(kind: str, value: str, prompt: BlockingPrompt) -> tuple[bool, list[dict[str, Any]], str]:
    if kind == "option":
        if not prompt.options:
            return False, [], "No selectable options on this prompt"
        try:
            idx = int(value.strip())
        except ValueError:
            return False, [], "Option value must be a 1-based integer"
        if idx < 1 or idx > len(prompt.options):
            return False, [], f"Option {idx} out of range (1..{len(prompt.options)})"
        return True, [{"text": str(idx), "enter": True}], ""

    if kind == "text":
        cleaned = value.strip()
        if not cleaned:
            return False, [], "Reply text must not be empty"
        return True, [{"text": cleaned, "enter": True}], ""

    if kind == "dismiss":
        return True, [{"text": "\x1b", "enter": False}], ""

    if kind == "suggestion":
        return True, [{"text": "\t", "enter": False}, {"text": "", "enter": True}], ""

    return False, [], f"Unsupported reply kind {kind!r}"


async def execute_wideboi_reply(
    *,
    settings: Settings,
    store: WhatsUpStore,
    pane_id: int,
    expected_fingerprint: str,
    kind: str,
    value: str = "",
    settle_sec: float = 1.5,
    rpc: PaneRpc | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify, send keystrokes, observe disappearance, and record in AnswerLedger."""
    if not expected_fingerprint.strip():
        return 422, {"applied": False, "error": "expected_fingerprint is required"}

    ask_key = f"portia:{pane_id}:{expected_fingerprint}"
    prior = store.get_ledger_entry(ask_key)
    if prior is not None:
        return 200, {**prior, "duplicate": True, "pane": pane_id}

    call_rpc = rpc or (lambda r: ssh_pane_rpc(settings, r))
    base_req = {
        "bin": settings.portia_wideboi_bin,
        "session": settings.portia_wideboi_session,
        "pane": pane_id,
    }

    before_res = await call_rpc({**base_req, "op": "dump"})
    if not before_res.get("ok"):
        return 502, {"applied": False, "error": before_res.get("error", "failed to dump pane")}

    before_cls = classify_pane(wideboi_status="needs_input", lines=before_res.get("lines", []))
    current_prompt = before_cls.blocking_prompt
    if current_prompt is None or current_prompt.fingerprint != expected_fingerprint:
        return 409, {
            "applied": False,
            "refused": True,
            "reason": "gone" if current_prompt is None else "changed",
            "pane": pane_id,
            "current_prompt": current_prompt.to_dict() if current_prompt else None,
        }

    valid, sends, err_msg = _validate_sends(kind, value, current_prompt)
    if not valid:
        return 422, {"applied": False, "error": err_msg, "pane": pane_id}

    send_res = await call_rpc({**base_req, "op": "send", "sends": sends})
    if not send_res.get("ok"):
        return 502, {"applied": False, "error": send_res.get("error", "wideboi send failed")}

    if settle_sec > 0:
        await asyncio.sleep(settle_sec)

    after_res = await call_rpc({**base_req, "op": "dump"})
    if not after_res.get("ok"):
        return 502, {"applied": False, "error": after_res.get("error", "post-send dump failed")}

    after_cls = classify_pane(wideboi_status="idle", lines=after_res.get("lines", []))
    still_asking = (
        after_cls.blocking_prompt is not None
        and after_cls.blocking_prompt.fingerprint == expected_fingerprint
    )
    applied = not still_asking

    result = {
        "applied": applied,
        "duplicate": False,
        "pane": pane_id,
        "kind": kind,
        "value": value,
        "after_state": after_cls.attention_state.value,
        "after_prompt": after_cls.blocking_prompt.to_dict() if after_cls.blocking_prompt else None,
    }

    if applied:
        store.record_ledger_entry(ask_key, result)
        return 200, result

    return 200, result
