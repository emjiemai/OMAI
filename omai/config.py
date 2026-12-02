"""Settings, read from the environment (or .env). Secrets never live in the repo.

Only what OMAI reads is set on the omai-api service (``render.yaml``; no mgmg-shared group). ``DATABASE_URL`` is set
by Render from OMAI's own database. Everything else is a constant below.
"""

from __future__ import annotations

import hashlib
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# --- policy starting values (the approved policy replaces them) ---
SYNC_STALE_MINUTES = 60          # a critical source older than this blocks digital release
COUNT_TOLERANCE_UNITS = 0.0      # any difference above this is "material"
COUNT_TOLERANCE_VALUE = 0.0
ADJUSTMENT_LIMIT_MANAGER = 5_000_000      # so'm; above → accountant / owner
ADJUSTMENT_LIMIT_ACCOUNTANT = 50_000_000

# --- 1C: stock is on the accounting register's stock accounts (docs/backend.md §4); finance confirms the list ---
ONEC_STOCK_ACCOUNTS = ("29", "10", "28")   # товары, материалы, готовая продукция

# --- where staff open the workspace from Telegram (the Render URL once deployed) ---
WORKSPACE_URL = "http://localhost:8000"

# --- Billz ---
BILLZ_BASE_URL = "https://api-admin.billz.ai"
BILLZ_STOCK_PATH = "/v2/products"   # verify with Billz for our plan


class Settings(BaseSettings):
    database_url: str = "sqlite:///./omai.db"
    environment: str = "development"   # ENVIRONMENT=production starts the daily schedule
    dry_run: bool = False               # DRY_RUN=true: nothing is sent out

    sap_push_webhook_secret: SecretStr = SecretStr("")   # the SAP gateway machine pushes to POST /sap/push
    # SAP data read from mgmg's database as omai_reader (scripts/mgmg_reader.sql): postgresql://omai_reader:…@host/db
    mgmg_sap_reader_url: SecretStr = SecretStr("")

    onec_odata_url: str = ""
    onec_login: str = ""
    onec_password: SecretStr = SecretStr("")

    billz_secret_token: SecretStr = SecretStr("")

    # OMAI's OWN bot (@BotFather), set on the OMAI service — never one of the company bots (docs/backend.md §6)
    omai_telegram_bot_token: SecretStr = SecretStr("")
    # Questions in words (omai/agent.py): the AI only picks the action — no key = keywords. Same OpenRouter as mgmg-agents.
    openrouter_api_key: SecretStr = SecretStr("")
    omai_ai_model: str = "google/gemini-3.8-flash"
    omai_ai_fallback_models: str = "google/gemini-3.7-flash"
    omai_ai_daily_limit: int = 400
    # The company bots' tokens arrive through mgmg-shared; read only to refuse them.
    admin_bot_telegram_bot_token: SecretStr = SecretStr("")
    ops_manager_bot_telegram_bot_token: SecretStr = SecretStr("")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    @property
    def tz(self) -> ZoneInfo:
        import os
        return ZoneInfo(os.getenv("TZ") or "Asia/Tashkent")

    @property
    def onec_configured(self) -> bool:
        return bool(self.onec_odata_url and self.onec_login)

    @property
    def mgmg_feed_configured(self) -> bool:
        return bool(self.mgmg_sap_reader_url.get_secret_value())

    @property
    def billz_configured(self) -> bool:
        return bool(self.billz_secret_token.get_secret_value())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.omai_telegram_bot_token.get_secret_value()) and not self.telegram_token_is_company_bot

    @property
    def telegram_token_is_company_bot(self) -> bool:
        """mgmg-api owns these bots by webhook: polling, setWebhook or sends from OMAI would break every employee's
        chat. OMAI's Telegram stays off with such a token."""
        mine = self.omai_telegram_bot_token.get_secret_value()
        return bool(mine) and mine in {self.admin_bot_telegram_bot_token.get_secret_value(),
                                       self.ops_manager_bot_telegram_bot_token.get_secret_value()} - {""}

    @property
    def public_url(self) -> str:
        """Where people open OMAI. Render sets RENDER_EXTERNAL_URL on every web service by itself."""
        import os
        return (os.getenv("RENDER_EXTERNAL_URL") or WORKSPACE_URL).rstrip("/")

    @property
    def run_scheduler(self) -> bool:
        return self.environment == "production"

    def derived_secret(self, purpose: str) -> str:
        """A per-purpose secret derived from the existing bot token (no extra variable)."""
        base = self.omai_telegram_bot_token.get_secret_value() or self.database_url
        return hashlib.sha256(f"omai:{purpose}:{base}".encode()).hexdigest()


settings = Settings()
