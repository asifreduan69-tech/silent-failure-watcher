"""Loads non-secret settings from config.yaml and secrets strictly from .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv


@dataclass(frozen=True)
class WatcherConfig:
    base_dir: Path
    state_db_path: Path
    interval_minutes: int
    grace_minutes: int
    max_data_age_minutes: int
    payments_source: str
    payments_csv_path: Path
    orders_source: str
    orders_json_path: Path
    orders_table: str
    logs_path: Optional[Path]
    code_repo_path: Optional[Path]
    dry_run: bool
    max_retries: int
    # Secrets (from .env only)
    supabase_url: str
    supabase_readonly_key: str
    supabase_write_key: str
    telegram_bot_token: str
    owner_telegram_user_id: str
    owner_telegram_chat_id: str
    llm_provider: str
    gemini_model: str
    gemini_api_key: str

    @classmethod
    def load(cls, base_dir: Path | None = None, config_file: Path | None = None) -> "WatcherConfig":
        root = Path(base_dir) if base_dir else Path(__file__).resolve().parents[1]
        load_dotenv(root / ".env", override=False)
        cfg_path = config_file or (root / "config.yaml")
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}

        sched = raw.get("schedule", {})
        inp = raw.get("inputs", {})
        exe = raw.get("execution", {})

        def _resolve(val: Optional[str]) -> Optional[Path]:
            if not val:
                return None
            p = Path(val)
            return p if p.is_absolute() else (root / p)

        env_dry = os.getenv("DRY_RUN")
        dry_run = (env_dry.strip().lower() != "false") if env_dry is not None else bool(exe.get("dry_run", True))

        return cls(
            base_dir=root,
            state_db_path=root / "data" / "watcher_state.sqlite",
            interval_minutes=int(sched.get("interval_minutes", 15)),
            grace_minutes=int(sched.get("grace_minutes", 10)),
            max_data_age_minutes=int(sched.get("max_data_age_minutes", 60)),
            payments_source=str(inp.get("payments_source", "csv")).strip().lower(),
            payments_csv_path=_resolve(inp.get("payments_csv_path", "./sample_data/payments.csv")) or (root / "sample_data/payments.csv"),
            orders_source=str(inp.get("orders_source", "json_fixture")).strip().lower(),
            orders_json_path=_resolve(inp.get("orders_json_path", "./sample_data/orders_initial.json")) or (root / "sample_data/orders_initial.json"),
            orders_table=str(inp.get("orders_table", "orders")).strip(),
            logs_path=_resolve(inp.get("logs_path")),
            code_repo_path=_resolve(inp.get("code_repo_path")),
            dry_run=dry_run,
            max_retries=int(exe.get("max_retries", 3)),
            supabase_url=os.getenv("SUPABASE_URL", "").strip(),
            supabase_readonly_key=os.getenv("SUPABASE_READONLY_KEY", "").strip(),
            supabase_write_key=os.getenv("SUPABASE_WRITE_KEY", "").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            owner_telegram_user_id=os.getenv("OWNER_TELEGRAM_USER_ID", "").strip(),
            owner_telegram_chat_id=os.getenv("OWNER_TELEGRAM_CHAT_ID", "").strip(),
            llm_provider=os.getenv("LLM_PROVIDER", "gemini").strip().lower(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        )
