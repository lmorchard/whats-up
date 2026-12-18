"""Incremental LLM session recap engine with heuristic fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from .config import Settings
from .models import SessionRecap, SessionRecord, utc_now_iso
from .store import WhatsUpStore

log = logging.getLogger(__name__)

_SYSTEM_PROMPT = """You summarize an active AI coding/assistant session for a human who is juggling many concurrent tasks and needs to re-orient in 5 seconds.

Given the session metadata, initial request, recent conversation, and latest terminal tail (plus any prior recap), return ONLY a JSON object with these 4 concise string fields:
- "title": Short 3-7 word human title for what this session is about (keep existing good title if already specific).
- "intent": 1-2 sentences stating what the user originally tasked this agent to accomplish.
- "progress": 1-3 sentences stating where the effort currently stands (what changed, ran, passed/failed, or got decided). Do NOT claim things landed/merged unless the context explicitly confirms it.
- "next_steps": 1-2 sentences stating what could come next, what is still open, or what decision the user needs to make right now.

Keep every field plain, direct, concrete, and free of filler."""

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def heuristic_recap(session: SessionRecord) -> SessionRecap:
    """Fallback recap derived without an LLM call."""
    lines = [l.strip() for l in session.condensed_context.splitlines() if l.strip()]
    intent = ""
    progress = ""
    for i, line in enumerate(lines):
        if line == "Initial user request:" and i + 1 < len(lines):
            intent = lines[i + 1][:220]
        elif line.startswith("[assistant] "):
            progress = line[len("[assistant] ") :][:240]
        elif line.startswith("[user] ") and not intent:
            intent = line[len("[user] ") :][:220]

    if session.blocking_prompt:
        next_steps = f"Needs decision: {session.blocking_prompt.question[:180]}"
    elif session.attention_state.value == "working":
        next_steps = "Agent is currently working; check back once the turn settles."
    elif session.attention_state.value == "your_turn":
        next_steps = "Waiting on your next prompt or review."
    else:
        next_steps = "Session is quiet."

    return SessionRecap(
        title=session.title,
        intent=intent or session.title,
        progress=progress or "No assistant summary extracted yet.",
        next_steps=next_steps,
        updated_at=utc_now_iso(),
        source_cursor=session.source_cursor,
    )


def _parse_recap_json(raw_text: str, fallback: SessionRecap) -> SessionRecap:
    match = _JSON_BLOCK_RE.search(raw_text)
    if not match:
        return fallback
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return fallback
    if not isinstance(data, dict):
        return fallback

    return SessionRecap(
        title=str(data.get("title") or fallback.title).strip()[:120],
        intent=str(data.get("intent") or fallback.intent).strip()[:500],
        progress=str(data.get("progress") or fallback.progress).strip()[:700],
        next_steps=str(data.get("next_steps") or fallback.next_steps).strip()[:500],
        updated_at=utc_now_iso(),
        source_cursor=fallback.source_cursor,
    )


class RecapEngine:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._sem = asyncio.Semaphore(max(1, settings.llm_max_concurrent))
        self._external_client = client

    async def summarize_session(self, session: SessionRecord) -> SessionRecap:
        fallback = heuristic_recap(session)
        if not self.settings.llm_enabled or not self.settings.llm_base_url:
            return fallback

        prior_block = ""
        if session.recap.intent or session.recap.progress:
            prior_block = (
                f"Prior recap:\n"
                f"- title: {session.recap.title}\n"
                f"- intent: {session.recap.intent}\n"
                f"- progress: {session.recap.progress}\n"
                f"- next_steps: {session.recap.next_steps}\n\n"
            )

        blocking_block = ""
        if session.blocking_prompt:
            opts = " | ".join(session.blocking_prompt.options)
            blocking_block = (
                f"\nBlocking prompt right now ({session.blocking_prompt.kind}): "
                f"{session.blocking_prompt.question}"
                + (f" [Options: {opts}]" if opts else "")
            )

        user_prompt = (
            f"{prior_block}"
            f"Current attention state: {session.attention_state.value}\n"
            f"{blocking_block}\n\n"
            f"{session.condensed_context}"
        )

        url = self.settings.llm_base_url.rstrip("/") + "/chat/completions"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"

        body: dict[str, Any] = {
            "model": self.settings.llm_model,
            "temperature": 0.2,
            "max_tokens": 450,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }

        async with self._sem:
            try:
                if self._external_client is not None:
                    resp = await self._external_client.post(
                        url, headers=headers, json=body, timeout=self.settings.llm_timeout_sec
                    )
                else:
                    async with httpx.AsyncClient(timeout=self.settings.llm_timeout_sec) as cli:
                        resp = await cli.post(url, headers=headers, json=body)
                resp.raise_for_status()
                payload = resp.json()
                text = payload["choices"][0]["message"]["content"]
                return _parse_recap_json(text, fallback)
            except Exception as exc:
                log.warning("Recap LLM failed for %s: %s", session.session_key, exc)
                # Keep prior LLM prose if available, updating only cursor/timestamp
                if session.recap.intent and session.recap.progress:
                    return SessionRecap(
                        title=session.recap.title or fallback.title,
                        intent=session.recap.intent,
                        progress=session.recap.progress,
                        next_steps=fallback.next_steps or session.recap.next_steps,
                        updated_at=utc_now_iso(),
                        source_cursor=session.source_cursor,
                    )
                return fallback

    async def refresh_pending(self, store: WhatsUpStore, limit: int = 12) -> int:
        pending = store.sessions_needing_recap()[:limit]
        if not pending:
            return 0

        async def _one(ses: SessionRecord) -> None:
            recap = await self.summarize_session(ses)
            store.save_recap(ses.session_key, recap)

        await asyncio.gather(*(_one(s) for s in pending))
        return len(pending)
