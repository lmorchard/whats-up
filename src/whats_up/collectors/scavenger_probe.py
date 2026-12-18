#!/usr/bin/env python3
"""Read-only probe for scavenger container OpenCode & ghflow burndown sessions.

Standard-library only, Python 3.9+ compatible. Runs on a scavenger host
(e.g. mandelbrot3, underberg) via `ssh <host> python3 -`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def run_cmd(cmd: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def detect_engine() -> Optional[str]:
    for name in ("podman", "docker"):
        if shutil.which(name):
            return name
    return None


def list_containers(engine: str) -> List[Dict[str, Any]]:
    rc, out, _ = run_cmd([engine, "ps", "--format", "json"], timeout=8.0)
    if rc != 0 or not out.strip():
        return []
    text = out.strip()
    rows: List[Dict[str, Any]] = []
    if text.startswith("["):
        try:
            rows = json.loads(text)
        except Exception:
            rows = []
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue

    matched = []
    for r in rows:
        names = r.get("Names") or r.get("Name") or ""
        if isinstance(names, list):
            name = str(names[0]) if names else ""
        else:
            name = str(names)
        labels = r.get("Labels") or {}
        is_scav = (
            name.startswith("scavenger-")
            or name.startswith("ghflow")
            or (isinstance(labels, dict) and labels.get("scavenger.managed") == "true")
            or (isinstance(labels, str) and "scavenger.managed=true" in labels)
        )
        if is_scav and name:
            matched.append({"name": name, "image": str(r.get("Image", "")), "state": str(r.get("State", "running"))})
    return matched


_CONTAINER_INNER_SCRIPT = r"""
import glob, json, os, sqlite3, subprocess, time
from datetime import datetime, timezone
from pathlib import Path

cutoff = time.time() - float(__MAX_AGE_SEC__)
out = {"opencode_running": False, "run_state": None, "sessions": []}

try:
    ps = subprocess.run(["ps", "-eo", "comm=,args="], capture_output=True, text=True, timeout=3)
    for line in ps.stdout.splitlines():
        if "opencode" in line:
            out["opencode_running"] = True
            break
except Exception:
    pass

# Look for ghflow burndown latest.json in /workspace
for cand in sorted(glob.glob("/workspace/run-state*/latest.json") + glob.glob("/workspace/*/latest.json"), reverse=True):
    try:
        out["run_state"] = json.loads(Path(cand).read_text(encoding="utf-8"))
        out["run_state_path"] = cand
        break
    except Exception:
        pass

db_cands = [
    Path.home() / ".local" / "share" / "opencode" / "opencode.db",
    Path("/root/.local/share/opencode/opencode.db"),
] + [Path(p) for p in glob.glob("/home/*/.local/share/opencode/opencode.db")]

for db_path in db_cands:
    if not db_path.is_file():
        continue
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        cutoff_ms = int(cutoff * 1000)
        rows = conn.execute(
            "SELECT * FROM session WHERE time_updated >= ? ORDER BY time_updated DESC LIMIT 15",
            (cutoff_ms,),
        ).fetchall()
        for ses in rows:
            proj = conn.execute("SELECT worktree FROM project WHERE id = ?", (ses["project_id"],)).fetchone()
            cwd = proj["worktree"] if proj else ""
            msgs = conn.execute(
                "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created",
                (ses["id"],),
            ).fetchall()
            turns = []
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
                texts = [json.loads(p["data"]).get("text", "") for p in parts if json.loads(p["data"]).get("type") == "text"]
                joined = "\n".join(t for t in texts if t).strip()
                if joined:
                    if role == "user" and not first_prompt:
                        first_prompt = joined[:1200]
                    turns.append([role, joined])
            out["sessions"].append({
                "session_id": ses["id"],
                "title": ses["title"] or ses["slug"] or ses["id"],
                "cwd": cwd,
                "updated_at": datetime.fromtimestamp(ses["time_updated"] / 1000.0, tz=timezone.utc).isoformat(),
                "mtime_ns": int(ses["time_updated"] * 1000000),
                "size": len(msgs),
                "first_prompt": first_prompt,
                "recent_turns": turns[-10:],
                "last_role": turns[-1][0] if turns else "",
            })
        conn.close()
        break
    except Exception:
        continue

print(json.dumps(out))
"""


def inspect_container(engine: str, cname: str, max_age_hours: float) -> Dict[str, Any]:
    script = _CONTAINER_INNER_SCRIPT.replace("__MAX_AGE_SEC__", str(max_age_hours * 3600.0))
    rc, out, err = run_cmd([engine, "exec", cname, "python3", "-c", script], timeout=10.0)
    if rc != 0:
        return {"container": cname, "error": err.strip() or f"exec exited {rc}", "sessions": []}
    try:
        data = json.loads(out)
        data["container"] = cname
        return data
    except Exception as exc:
        return {"container": cname, "error": str(exc), "sessions": []}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age-hours", type=float, default=24.0)
    args = parser.parse_args()

    engine = detect_engine()
    if not engine:
        print(json.dumps({"available": False, "error": "neither podman nor docker found", "containers": []}))
        return 0

    containers = list_containers(engine)
    inspected = [inspect_container(engine, c["name"], args.max_age_hours) for c in containers]

    print(
        json.dumps(
            {
                "host": os.uname().nodename,
                "engine": engine,
                "available": True,
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "containers": inspected,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
