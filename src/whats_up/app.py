"""FastAPI application, background polling coordinator, and SSE stream."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from .collectors import CollectionResult
from .collectors.decafclaw import collect_decafclaw
from .collectors.portia import collect_portia
from .collectors.scavenger import collect_all_scavenger
from .config import Settings
from .executor import execute_wideboi_reply
from .models import AttentionState, utc_now_iso
from .store import WhatsUpStore
from .summarizer import RecapEngine

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).with_name("static")


class AckRequest(BaseModel):
    acknowledged: bool = True


class ReplyRequest(BaseModel):
    expected_fingerprint: str
    kind: str
    value: str = ""


class Coordinator:
    def __init__(self, settings: Settings, store: WhatsUpStore, recap_engine: RecapEngine):
        self.settings = settings
        self.store = store
        self.recap_engine = recap_engine
        self._poll_lock = asyncio.Lock()
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._task: asyncio.Task[None] | None = None

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def broadcast(self, event: str, data: dict[str, Any] | None = None) -> None:
        msg = f"event: {event}\ndata: {json.dumps(data or {'ts': utc_now_iso()})}\n\n"
        for q in list(self._subscribers):
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(msg)
            except Exception:
                pass

    async def poll_once(self) -> dict[str, Any]:
        async with self._poll_lock:
            portia_task = collect_portia(self.settings)
            decaf_task = collect_decafclaw(self.settings)
            scav_task = collect_all_scavenger(self.settings)

            portia_res, decaf_res, scav_list = await asyncio.gather(
                portia_task, decaf_task, scav_task
            )
            results: list[CollectionResult] = [portia_res, decaf_res, *scav_list]

            for res in results:
                self.store.update_source_status(res.status)
                if res.status.status != "error":
                    self.store.upsert_sessions(
                        res.status.source_name,
                        res.sessions,
                        mark_missing_closed=res.mark_missing_closed,
                    )

            summarized = await self.recap_engine.refresh_pending(self.store)
            self.store.prune_closed()
            self.broadcast("board_updated", {"summarized": summarized, "ts": utc_now_iso()})
            return {
                "sources": [r.status.to_dict() for r in results],
                "summarized": summarized,
            }

    async def run_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Poll loop failed: %s", exc)
            await asyncio.sleep(max(5.0, self.settings.poll_interval_sec))


def build_board_payload(
    store: WhatsUpStore,
    settings: Settings,
    *,
    recency_hours: float | None = None,
    host: str | None = None,
    state: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    effective_hours = recency_hours if recency_hours is not None else settings.recency_hours
    sessions = store.list_board(
        recency_hours=effective_hours,
        host=host or None,
        state=state or None,
        project=project or None,
    )
    all_recent = store.list_board(recency_hours=effective_hours)

    counts = {s.value: 0 for s in AttentionState}
    counts["at_rest"] = 0
    hosts = sorted({s.host for s in all_recent})
    projects = sorted({s.project for s in all_recent if s.project})
    for s in all_recent:
        counts[s.attention_state.value] += 1
        if s.is_at_rest:
            counts["at_rest"] += 1

    return {
        "generated_at": utc_now_iso(),
        "recency_hours": effective_hours,
        "counts": counts,
        "hosts": hosts,
        "projects": projects,
        "sources": [src.to_dict() for src in store.list_source_statuses()],
        "sessions": [s.to_api_dict() for s in sessions],
    }


def create_app(
    settings: Settings | None = None,
    *,
    store: WhatsUpStore | None = None,
    start_poller: bool = True,
) -> FastAPI:
    cfg = settings or Settings.load()
    db = store or WhatsUpStore(cfg.db_path)
    engine = RecapEngine(cfg)
    coordinator = Coordinator(cfg, db, engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_poller:
            coordinator._task = asyncio.create_task(coordinator.run_loop())
        try:
            yield
        finally:
            if coordinator._task:
                coordinator._task.cancel()
                try:
                    await coordinator._task
                except asyncio.CancelledError:
                    pass
            if store is None:
                db.close()

    app = FastAPI(title="What's Up Dashboard", root_path=cfg.root_path, lifespan=lifespan)
    app.state.settings = cfg
    app.state.store = db
    app.state.coordinator = coordinator

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html)

    @app.get("/api/health")
    async def health() -> JSONResponse:
        sources = [s.to_dict() for s in db.list_source_statuses()]
        degraded = [s for s in sources if s["status"] != "ok"]
        return JSONResponse(
            {
                "status": "degraded" if degraded else "ok",
                "sources": sources,
                "recency_hours": cfg.recency_hours,
            }
        )

    @app.get("/api/board")
    async def get_board(
        recency_hours: float | None = Query(default=None, ge=0.0, le=720.0),
        host: str | None = Query(default=None),
        state: str | None = Query(default=None),
        project: str | None = Query(default=None),
    ) -> JSONResponse:
        return JSONResponse(
            build_board_payload(
                db,
                cfg,
                recency_hours=recency_hours,
                host=host,
                state=state,
                project=project,
            )
        )

    @app.get("/api/sessions/{session_key:path}")
    async def get_session_detail(session_key: str) -> JSONResponse:
        ses = db.get_session(session_key)
        if not ses:
            raise HTTPException(status_code=404, detail="session not found")
        payload = ses.to_api_dict()
        payload["condensed_context"] = ses.condensed_context
        return JSONResponse(payload)

    @app.post("/api/sessions/{session_key:path}/ack")
    async def ack_session(session_key: str, body: AckRequest) -> JSONResponse:
        updated = db.set_acknowledged(session_key, body.acknowledged)
        if not updated:
            raise HTTPException(status_code=404, detail="session not found")
        coordinator.broadcast("board_updated", {"session_key": session_key})
        return JSONResponse(updated.to_api_dict())

    @app.post("/api/sessions/{session_key:path}/reply")
    async def reply_session(session_key: str, body: ReplyRequest) -> JSONResponse:
        ses = db.get_session(session_key)
        if not ses:
            raise HTTPException(status_code=404, detail="session not found")
        if ses.host != "portia" or ses.pane_id is None:
            raise HTTPException(
                status_code=501,
                detail="Quick replies are only supported for live wideboi panes on portia",
            )
        status_code, result = await execute_wideboi_reply(
            settings=cfg,
            store=db,
            pane_id=ses.pane_id,
            expected_fingerprint=body.expected_fingerprint,
            kind=body.kind,
            value=body.value,
        )
        if result.get("applied") and not result.get("duplicate"):
            asyncio.create_task(coordinator.poll_once())
        elif status_code == 409:
            asyncio.create_task(coordinator.poll_once())
        return JSONResponse(result, status_code=status_code)

    @app.post("/api/refresh")
    async def refresh_now() -> JSONResponse:
        result = await coordinator.poll_once()
        return JSONResponse(result)

    @app.get("/api/events")
    async def sse_events() -> StreamingResponse:
        queue = coordinator.subscribe()

        async def event_stream() -> AsyncIterator[str]:
            try:
                yield f"event: hello\ndata: {json.dumps({'ts': utc_now_iso()})}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                        yield msg
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                coordinator.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
