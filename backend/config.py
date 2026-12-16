"""Centralised configuration.

Everything in this project reads its settings from one place: the repository
root `.env`, loaded here with python-dotenv. No other module calls os.getenv
directly and no sub-directory has its own .env file.

Secrets (the LLM key) come from the environment only - never from source.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = REPO_ROOT / ".env"

load_dotenv(ENV_FILE)


def _str(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def _int(key: str, default: int) -> int:
    try:
        return int(_str(key) or default)
    except ValueError:
        return default


def _float(key: str, default: float) -> float:
    try:
        return float(_str(key) or default)
    except ValueError:
        return default


def _bool(key: str, default: bool) -> bool:
    raw = _str(key).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # application
    app_name: str = field(default_factory=lambda: _str("APP_NAME", "Restaurant-AI-Agents"))
    app_env: str = field(default_factory=lambda: _str("APP_ENV", "development"))
    log_level: str = field(default_factory=lambda: _str("LOG_LEVEL", "INFO"))

    # llm - openrouter and openai share the same SDK; only the base URL differs
    llm_provider: str = field(default_factory=lambda: _str("LLM_PROVIDER", "none").lower())
    llm_api_key: str = field(default_factory=lambda: _str("LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _str("LLM_MODEL"))
    llm_api_base: str = field(default_factory=lambda: _str("LLM_API_BASE"))
    llm_api_version: str = field(default_factory=lambda: _str("LLM_API_VERSION"))
    llm_temperature: float = field(default_factory=lambda: _float("LLM_TEMPERATURE", 0.0))

    # database
    database_path: str = field(
        default_factory=lambda: _str("DATABASE_PATH", "./data/restaurant_demo.db")
    )

    # servers
    # Loopback by default: the demo holds an API key and binds no public
    # interface unless BACKEND_HOST is set deliberately.
    backend_host: str = field(default_factory=lambda: _str("BACKEND_HOST", "127.0.0.1"))
    backend_port: int = field(default_factory=lambda: _int("BACKEND_PORT", 8000))
    frontend_port: int = field(default_factory=lambda: _int("FRONTEND_PORT", 5173))

    # dataset
    use_synthetic_data: bool = field(default_factory=lambda: _bool("USE_SYNTHETIC_DATA", True))
    restaurants: int = field(default_factory=lambda: _int("SYNTHETIC_RESTAURANTS", 4))
    history_days: int = field(default_factory=lambda: _int("SYNTHETIC_HISTORY_DAYS", 90))
    transactions: int = field(default_factory=lambda: _int("SYNTHETIC_TRANSACTIONS", 48_000))
    employees: int = field(default_factory=lambda: _int("SYNTHETIC_EMPLOYEES", 120))
    ingredients: int = field(default_factory=lambda: _int("SYNTHETIC_INGREDIENTS", 200))
    suppliers: int = field(default_factory=lambda: _int("SYNTHETIC_SUPPLIERS", 12))
    seed: int = field(default_factory=lambda: _int("SYNTHETIC_RANDOM_SEED", 42))
    end_date: str = field(default_factory=lambda: _str("SYNTHETIC_END_DATE", "2026-03-31"))

    DATA_BANNER: str = (
        "Demonstration data, fictional locations. Sales, labour, reservations and "
        "guest survey are loaded from the provided CSV extracts; the inventory "
        "domain is simulated. Not real operational records."
    )

    @property
    def db_file(self) -> Path:
        """Absolute path to the SQLite file (relative paths resolve to repo root)."""
        p = Path(self.database_path.replace("\\", "/"))
        return p if p.is_absolute() else (REPO_ROOT / p).resolve()

    @property
    def llm_enabled(self) -> bool:
        """True only when a real model is configured.

        False puts the app in deterministic demo mode: the LangGraph flow, the
        SQL and every number are unchanged - only the narration is templated,
        and the response is labelled so a demo answer is never mistaken for a
        live model answer.
        """
        return (
            self.llm_provider in {"openrouter", "azure_openai", "openai"}
            and bool(self.llm_api_key)
            and bool(self.llm_model)
        )

    def public_dict(self) -> dict:
        """Config snapshot safe to return from /api/health - no secrets."""
        return {
            "app_name": self.app_name,
            "app_env": self.app_env,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model if self.llm_enabled else None,
            "llm_mode": "live" if self.llm_enabled else "deterministic_demo",
            "llm_api_key": "set" if self.llm_api_key else "unset",
            "database": self.db_file.name,
            "synthetic_data": self.use_synthetic_data,
            "data_banner": self.DATA_BANNER,
        }


settings = Settings()


def configure_logging() -> logging.Logger:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    return logging.getLogger("restaurant_ai")


logger = configure_logging()

__all__ = ["settings", "Settings", "logger", "REPO_ROOT", "ENV_FILE", "configure_logging"]
