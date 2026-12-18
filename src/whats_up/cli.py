"""CLI entrypoint for running the What's Up server or a one-shot poll."""

from __future__ import annotations

import argparse
import asyncio
import json

import uvicorn

from .app import build_board_payload, create_app
from .config import Settings
from .store import WhatsUpStore
from .summarizer import RecapEngine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="whats-up", description="What's Up agent dashboard")
    sub = parser.add_subparsers(dest="cmd")

    serve_p = sub.add_parser("serve", help="Run the web dashboard and background poller")
    serve_p.add_argument("--host", default=None)
    serve_p.add_argument("--port", type=int, default=None)
    serve_p.add_argument("--config", default=None)

    poll_p = sub.add_parser("poll", help="Run one collection + recap cycle and print JSON")
    poll_p.add_argument("--config", default=None)
    poll_p.add_argument("--recency-hours", type=float, default=None)

    args = parser.parse_args(argv)
    cfg = Settings.load(getattr(args, "config", None))

    if args.cmd == "poll":
        store = WhatsUpStore(cfg.db_path)
        app = create_app(cfg, store=store, start_poller=False)

        async def _run() -> dict:
            await app.state.coordinator.poll_once()
            return build_board_payload(store, cfg, recency_hours=args.recency_hours)

        try:
            payload = asyncio.run(_run())
            print(json.dumps(payload, indent=2))
        finally:
            store.close()
        return 0

    host = getattr(args, "host", None) or cfg.host
    port = getattr(args, "port", None) or cfg.port
    app = create_app(cfg)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
