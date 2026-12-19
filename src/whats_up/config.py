"""Configuration for the What's Up dashboard and collectors."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Settings:
    db_path: Path = Path(
        os.environ.get("WHATSUP_DB_PATH", "~/.local/share/whats-up/whatsup.db")
    ).expanduser()
    host: str = os.environ.get("WHATSUP_HOST", "127.0.0.1")
    port: int = int(os.environ.get("WHATSUP_PORT", "8540"))
    root_path: str = os.environ.get("WHATSUP_ROOT_PATH", "")
    recency_hours: float = float(os.environ.get("WHATSUP_RECENCY_HOURS", "24"))
    poll_interval_sec: float = float(os.environ.get("WHATSUP_POLL_INTERVAL_SEC", "15"))
    ssh_timeout_sec: float = float(os.environ.get("WHATSUP_SSH_TIMEOUT_SEC", "20"))

    # Portia collector (SSH or local when running directly on portia)
    portia_enabled: bool = os.environ.get("WHATSUP_PORTIA_ENABLED", "1") != "0"
    portia_ssh_host: str = os.environ.get("WHATSUP_PORTIA_HOST", "portia")
    portia_wideboi_bin: str = os.environ.get("WHATSUP_PORTIA_WIDEBOI_BIN", "wideboi")
    portia_wideboi_session: str = os.environ.get("WHATSUP_PORTIA_WIDEBOI_SESSION", "")

    # DecafClaw collector (SSH/HTTP/local archive path)
    decafclaw_enabled: bool = os.environ.get("WHATSUP_DECAFCLAW_ENABLED", "1") != "0"
    decafclaw_ssh_host: str = os.environ.get("WHATSUP_DECAFCLAW_HOST", "")
    decafclaw_data_dir: str = os.environ.get(
        "WHATSUP_DECAFCLAW_DATA_DIR", "~/.decafclaw/decafclaw"
    )
    decafclaw_web_url: str = os.environ.get("WHATSUP_DECAFCLAW_WEB_URL", "")
    decafclaw_public_url: str = os.environ.get(
        "WHATSUP_DECAFCLAW_PUBLIC_URL", "https://decafclaw.bun-velociraptor.ts.net"
    )
    portia_wideboi_host: str = os.environ.get("WHATSUP_PORTIA_WIDEBOI_HOST", "portia")
    portia_wideboi_url: str = os.environ.get("WHATSUP_PORTIA_WIDEBOI_URL", "")
    decafclaw_user: str = os.environ.get("WHATSUP_DECAFCLAW_USER", "lmorchard")

    # Scavenger / ghflow burndown collector
    scavenger_enabled: bool = os.environ.get("WHATSUP_SCAVENGER_ENABLED", "1") != "0"
    scavenger_ssh_host: str = os.environ.get("WHATSUP_SCAVENGER_CONTROLLER", "")
    scavenger_fleet_file: str = os.environ.get(
        "WHATSUP_SCAVENGER_FLEET_FILE", "~/.config/scavenger/fleet.json"
    )
    scavenger_hosts: list[str] = field(default_factory=list)

    # LLM incremental summarization (Otari / OpenAI-compatible)
    llm_enabled: bool = os.environ.get("WHATSUP_LLM_ENABLED", "1") != "0"
    llm_base_url: str = os.environ.get(
        "WHATSUP_LLM_BASE_URL", "http://synobian:4100/api/v1"
    )
    llm_api_key: str = os.environ.get("WHATSUP_LLM_API_KEY", "")
    llm_model: str = os.environ.get("WHATSUP_LLM_MODEL", "google/gemini-3.8-flash")
    llm_timeout_sec: float = float(os.environ.get("WHATSUP_LLM_TIMEOUT_SEC", "45"))
    llm_max_concurrent: int = int(os.environ.get("WHATSUP_LLM_MAX_CONCURRENT", "2"))

    @classmethod
    def load(cls, config_path: Path | str | None = None) -> Settings:
        settings = cls()
        env_hosts = os.environ.get("WHATSUP_SCAVENGER_HOSTS", "")
        if env_hosts:
            settings.scavenger_hosts = [
                h.strip() for h in env_hosts.split(",") if h.strip()
            ]
        path_raw = config_path or os.environ.get("WHATSUP_CONFIG")
        if path_raw:
            path = Path(path_raw).expanduser()
            if path.exists():
                data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
                for key, value in data.items():
                    if hasattr(settings, key):
                        if key == "db_path":
                            setattr(settings, key, Path(str(value)).expanduser())
                        else:
                            setattr(settings, key, value)
        return settings
