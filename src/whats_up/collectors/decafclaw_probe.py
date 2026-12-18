#!/usr/bin/env python3
"""Read-only probe for DecafClaw web conversations and archives.

Standard-library only. Runs locally or over `ssh decafclaw python3 -`.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _parse_archive_head_tail(path: Path) -> Dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        head_bytes = fh.read(32 * 1024)
        tail_offset = max(0, size - 192 * 1024)
        fh.seek(tail_offset)
        tail_bytes = fh.read()

    def decode(raw: bytes, drop_first: bool) -> List[Dict[str, Any]]:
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

    head_objs = decode(head_bytes, False)
    tail_objs = decode(tail_bytes, tail_offset > 0)

    first_prompt = ""
    for obj in head_objs:
        if obj.get("role") == "user" and isinstance(obj.get("content"), str):
            text = obj["content"].strip()
            if text:
                first_prompt = text[:1200]
                break

    recent_turns: List[List[str]] = []
    last_role = ""
    last_ts = ""
    pending_tool_names: List[str] = []
    pending_ids: Dict[str, str] = {}

    for obj in tail_objs:
        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts:
            last_ts = ts
        role = obj.get("role", "")
        if role not in ("user", "assistant", "tool"):
            continue

        if role == "assistant":
            tool_calls = obj.get("tool_calls") or []
            for tc in tool_calls:
                if isinstance(tc, dict):
                    tc_id = str(tc.get("id", ""))
                    fn = (tc.get("function") or {}).get("name", "")
                    if tc_id and fn:
                        pending_ids[tc_id] = fn
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                recent_turns.append(["assistant", content.strip()])
            last_role = "assistant"
        elif role == "tool":
            tc_id = str(obj.get("tool_call_id", ""))
            pending_ids.pop(tc_id, None)
            last_role = "tool"
        elif role == "user":
            pending_ids.clear()
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                recent_turns.append(["user", content.strip()])
            last_role = "user"

    pending_tool_names = list(pending_ids.values())
    return {
        "first_prompt": first_prompt,
        "recent_turns": recent_turns[-12:],
        "last_role": last_role,
        "last_timestamp": last_ts,
        "pending_tools": pending_tool_names,
    }


def _find_archive(agent_dir: Path, conv_id: str) -> Optional[Path]:
    # Session-scoped layout (#1112):
    # - standalone: workspace/sessions/{conv_id}/archive.jsonl
    # - child:      workspace/sessions/{root}/{conv_id}/archive.jsonl
    ws = agent_dir / "workspace"
    if "--child-" in conv_id:
        root_id = conv_id.split("--child-", 1)[0]
        candidates = [
            ws / "sessions" / root_id / conv_id / "archive.jsonl",
            ws / "conversations" / conv_id / "archive.jsonl",
        ]
    else:
        candidates = [
            ws / "sessions" / conv_id / "archive.jsonl",
            ws / "conversations" / conv_id / "archive.jsonl",
            ws / "conversations" / f"{conv_id}.jsonl",
        ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="~/.decafclaw/decafclaw")
    parser.add_argument("--user", default="")
    parser.add_argument("--max-age-hours", type=float, default=24.0)
    args = parser.parse_args()

    agent_dir = Path(os.path.expanduser(args.data_dir))
    index_path = agent_dir / "web_conversations.json"
    if not index_path.is_file():
        print(json.dumps({"available": False, "error": f"Missing {index_path}", "conversations": []}))
        return 0

    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"available": False, "error": str(exc), "conversations": []}))
        return 0

    cutoff = time.time() - (args.max_age_hours * 3600.0)
    out: List[Dict[str, Any]] = []

    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get("archived"):
            continue
        if args.user and item.get("user_id") != args.user:
            continue
        conv_id = str(item.get("conv_id", ""))
        if not conv_id:
            continue

        archive = _find_archive(agent_dir, conv_id)
        mtime = 0.0
        size = 0
        parsed: Dict[str, Any] = {}
        if archive is not None:
            st = archive.stat()
            mtime = st.st_mtime
            size = st.st_size
            if mtime < cutoff:
                continue
            try:
                parsed = _parse_archive_head_tail(archive)
            except Exception:
                parsed = {}
        else:
            # Check updated_at from index
            upd = item.get("updated_at", "")
            try:
                dt = datetime.fromisoformat(upd.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt.timestamp() < cutoff:
                    continue
                mtime = dt.timestamp()
            except Exception:
                continue

        out.append(
            {
                "conv_id": conv_id,
                "user_id": item.get("user_id", ""),
                "title": item.get("title", conv_id),
                "created_at": item.get("created_at", ""),
                "updated_at": item.get("updated_at", ""),
                "agent_profile": item.get("agent_profile", ""),
                "mtime_ns": int(mtime * 1e9),
                "size": size,
                **parsed,
            }
        )

    out.sort(key=lambda c: c.get("updated_at", ""), reverse=True)
    print(
        json.dumps(
            {
                "available": True,
                "error": "",
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "conversations": out[:40],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
