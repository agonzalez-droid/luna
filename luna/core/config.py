"""Central configuration. One place to find every path, schedule, and env var.

Paths resolve relative to LUNA_HOME (default: the repo root) so the same code
runs in the cloud, on the laptop, or on a future always-on box.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[2]
LUNA_HOME = Path(os.environ.get("LUNA_HOME", REPO_ROOT))

TZ_LOCAL = ZoneInfo("America/Chicago")
TZ_MARKET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Paths:
    home: Path = LUNA_HOME
    data: Path = LUNA_HOME / "data"
    store: Path = LUNA_HOME / "data" / "store"          # point-in-time parquet
    logs: Path = LUNA_HOME / "data" / "logs"
    journals: Path = LUNA_HOME / "data" / "journals"
    knowledge: Path = LUNA_HOME / "data" / "knowledge"  # drop PDFs/notes here
    research: Path = LUNA_HOME / "data" / "research"    # school-data exports, memos
    health: Path = LUNA_HOME / "data" / "health"        # one JSON per service
    records: Path = LUNA_HOME / "data" / "records"      # glass-box records
    config: Path = LUNA_HOME / "config"
    limits_file: Path = LUNA_HOME / "config" / "limits.yaml"
    registry_db: Path = LUNA_HOME / "data" / "registry.sqlite"
    audit_db: Path = LUNA_HOME / "data" / "audit.sqlite"

    def ensure(self) -> "Paths":
        for p in (self.data, self.store, self.logs, self.journals, self.knowledge,
                  self.research, self.health, self.records, self.config):
            p.mkdir(parents=True, exist_ok=True)
        return self


@dataclass(frozen=True)
class Ports:
    collector: int = 8101
    valuation: int = 8102
    quant: int = 8103
    risk: int = 8104   # local-only; never exposed to Luna
    property: int = 8105  # Property Intel wrapper (read-only)
    deals: int = 8106     # Deal screener (flip / rental math, glass-box records)
    luna_tools: int = 8100
    voice: int = 8107  # voice front-end (luna/tools/voice.py); LAN only, Tier 0 by voice
    code: int = 8108      # Code desk: Claude Code runs in isolated worktrees (luna/services/code)
    remote: int = 8109    # remote MCP face (Tier 0 tools, bearer token); off unless LUNA_REMOTE=1


@dataclass(frozen=True)
class Schedule:
    """Local (America/Chicago) wall-clock times. Services convert as needed."""
    premarket_refresh: str = "06:30"
    daily_brief: str = "06:45"
    trader_run: str = "08:35"
    eod_reconcile: str = "16:30"
    journal: str = "21:30"
    collector_full: str = "22:00"
    weekly_redteam: str = "SUN 07:00"
    weekly_letter: str = "SUN 08:00"


@dataclass(frozen=True)
class Env:
    """Secrets are read lazily and never logged. Empty string means 'not set'."""

    @staticmethod
    def get(name: str, default: str = "") -> str:
        return os.environ.get(name, default)

    @property
    def alpaca_key(self) -> str: return self.get("ALPACA_API_KEY")
    @property
    def alpaca_secret(self) -> str: return self.get("ALPACA_API_SECRET")
    @property
    def alpaca_paper(self) -> bool: return self.get("ALPACA_PAPER", "true").lower() != "false"
    @property
    def anthropic_key(self) -> str: return self.get("ANTHROPIC_API_KEY")
    @property
    def telegram_token(self) -> str: return self.get("TELEGRAM_BOT_TOKEN")
    @property
    def telegram_user_id(self) -> str: return self.get("TELEGRAM_ALLOWED_USER_ID")
    @property
    def fred_key(self) -> str: return self.get("FRED_API_KEY")
    @property
    def edgar_user_agent(self) -> str:
        # SEC requires a descriptive UA with contact info.
        return self.get("EDGAR_USER_AGENT", "Luna personal research bot contact@example.com")
    @property
    def luna_halt_token(self) -> str: return self.get("LUNA_HALT_TOKEN", "dev-halt-token")
    @property
    def risk_officer_token(self) -> str: return self.get("RISK_OFFICER_TOKEN", "dev-risk-token")
    @property
    def luna_role(self) -> str:
        # Which process this is. Only "risk" may construct a broker (broker.get_broker).
        return self.get("LUNA_ROLE", "")
    @property
    def bind_host(self) -> str:
        # Where the Luna-facing services listen. 127.0.0.1 by default; "0.0.0.0" lets WSL2 (the
        # September Luna) reach them. The Risk Officer ignores this and always stays on loopback.
        return self.get("LUNA_BIND", "127.0.0.1")
    @property
    def remote_enabled(self) -> bool:
        return self.get("LUNA_REMOTE", "").strip().lower() in {"1", "true", "yes", "on"}
    @property
    def remote_token(self) -> str: return self.get("LUNA_REMOTE_TOKEN", "").strip()
    @property
    def ollama_url(self) -> str: return self.get("OLLAMA_URL", "http://127.0.0.1:11434")
    @property
    def ollama_model(self) -> str: return self.get("OLLAMA_MODEL", "qwen2.5:7b")  # see docs/MODELS.md
    @property
    def ollama_num_ctx(self) -> int:
        # Context window for local-model calls. Memory scales with this; 4096 keeps a 7B model
        # under ~6 GB and a 3B model under ~3 GB. Raise only once the machine has proven stable.
        try:
            return int(self.get("OLLAMA_NUM_CTX", "4096"))
        except ValueError:
            return 4096
    @property
    def chat_backend(self) -> str: return self.get("LUNA_CHAT_BACKEND", "ollama")  # "ollama" | "claude"
    @property
    def claude_chat_model(self) -> str: return self.get("LUNA_CLAUDE_CHAT_MODEL", "claude-haiku-5-5")
    @property
    def claude_heavy_model(self) -> str: return self.get("LUNA_CLAUDE_HEAVY_MODEL", "claude-sonnet-5-5")
    @property
    def code_auth(self) -> str:
        """How the Code desk's Claude Code signs in: "key" (ANTHROPIC_API_KEY, billed to the monthly cap)
        or "subscription" (Claude Code's own `claude login` on the Claude.ai plan; no per-token bill, no cap).
        Default: the key if one is set, else the subscription."""
        v = self.get("LUNA_CODE_AUTH", "").strip().lower()
        if v in ("key", "subscription"):
            return v
        return "key" if self.anthropic_key else "subscription"


PATHS = Paths().ensure()
PORTS = Ports()
SCHEDULE = Schedule()
ENV = Env()

# Default research universe. Small on purpose; the registry decides what grows.
DEFAULT_UNIVERSE: list[str] = [
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "BRK-B", "JPM", "V", "UNH",
    "XOM", "JNJ", "PG", "HD", "COST", "ABBV", "KO", "PEP", "MRK", "CSCO",
]
BENCHMARK = "SPY"
