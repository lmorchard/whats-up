# What's Up Dashboard

A standalone, pull-based multi-host AI agent dashboard and incremental recap collator.

## What It Tracks
- **`portia`**: Live `wideboi` coding-agent panes (`claude-code`, `codex`, `oh-my-pi`, `opencode`) + standalone CLI sessions + recent on-disk transcripts, with non-agent panes (`btop`, `ghflow` watchers, plain shells) filtered out. Uses `wideboi-babysitting` SGR-faint classification so ghost autocomplete text is never flagged as blocking.
- **`decafclaw`**: Open and recent DecafClaw web conversations read from `web_conversations.json` and session `archive.jsonl` files.
- **Scavenger hosts**: Active `opencode` sessions and `ghflow` `latest.json` burndown state inside running `scavenger-*` / `ghflow*` containers.

## Running Locally / Development

```bash
uv run --extra dev pytest
uv run whats-up poll
uv run whats-up serve --host 127.0.0.1 --port 8540
```

## Configuration (Environment or `WHATSUP_CONFIG` JSON)

| Variable | Default | Notes |
|---|---|---|
| `WHATSUP_HOST` / `WHATSUP_PORT` | `127.0.0.1` / `8540` | Bind address |
| `WHATSUP_ROOT_PATH` | `""` | Set to `/whatsup` when behind `tailnet-proxy` subpath |
| `WHATSUP_DB_PATH` | `~/.local/share/whats-up/whatsup.db` | SQLite cache |
| `WHATSUP_RECENCY_HOURS` | `24` | Age cutoff for idle/closed sessions |
| `WHATSUP_POLL_INTERVAL_SEC` | `15` | Background collector cadence |
| `WHATSUP_PORTIA_HOST` | `portia` | SSH alias (`local` for localhost) |
| `WHATSUP_DECAFCLAW_HOST` | `""` | SSH alias or `local` |
| `WHATSUP_SCAVENGER_HOSTS` | `""` | Comma-separated SSH aliases (or reads `WHATSUP_SCAVENGER_FLEET_FILE`) |
| `WHATSUP_LLM_BASE_URL` | `http://synobian:4100/api/v1` | OpenAI-compatible inference endpoint |
| `WHATSUP_LLM_MODEL` | `google/gemini-3.8-flash` | Summarization model |

## Tailnet Proxy Snippet (`tailnet-proxy` Caddyfile)

```caddy
handle_path /whatsup/* {
  reverse_proxy 127.0.0.1:8540
}
```

## Phase 2 Hook Points (Quick Answers / Approvals)

Each `BlockingPrompt` already records `kind`, `question`, `options`, and a deterministic 16-char `fingerprint` matching `skills/wideboi-babysitting/executor.py`. Phase 2 can add a `POST /api/sessions/{key}/reply` route backed by `wideboi-babysitting`'s `verify()` + `AnswerLedger` + `apply_answer()` so stale prompts fail closed.
