from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # загальне
    database_url: str = "sqlite:///./warehouse.db"
    upload_dir: str = "./uploads"
    api_key: str | None = None
    public_url: str = "http://localhost:8000"

    # розпізнавання
    extractor: Literal["claude", "mock"] = "claude"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"
    use_llm_ranker: bool = True

    # бекенд обліку
    backend: Literal["native", "onec_odata", "onec_file"] = "native"

    # зіставлення
    auto_match_threshold: float = 0.88
    suggest_threshold: float = 0.60

    # маржа й собівартість
    margin_low_pct: float = 15.0                 # нижче — «крутить гроші» (оборот є, а заробіток мізерний)

    # детектор аномалій
    anomaly_min_history: int = 3                 # мінімум закупівель, щоб порівнювати з «нормою»
    anomaly_price_up_pct: float = 30.0           # ціна вища за медіану на стільки % — підозріло
    anomaly_price_up_high_pct: float = 60.0      # …а це вже «потрібне підтвердження»
    anomaly_price_down_pct: float = 40.0         # різко нижча — можлива помилка одиниць/розпізнавання
    anomaly_qty_factor: float = 5.0              # кількість більша за типову у N разів
    anomaly_qty_high_factor: float = 10.0
    anomaly_new_supplier_amount: float = 10000.0   # новий постачальник із сумою від цієї (в ₴)
    anomaly_total_factor: float = 4.0            # сума накладної більша за типову для постачальника у N разів
    anomaly_stale_days: int = 90                 # дата накладної давніша — незвично

    # прогноз
    forecast_window_days: int = 30
    forecast_cover_days: int = 14
    default_lead_time_days: int = 3

    # оцінка заощадженого часу (припущення, змінюються під бізнес)
    manual_seconds_per_line: int = 40
    review_seconds_per_line: int = 4

    # 1С
    onec_base_url: str = ""
    onec_user: str = ""
    onec_password: str = ""
    onec_verify_ssl: bool = True
    onec_mapping_file: str | None = None
    onec_organization_key: str | None = None
    onec_warehouse_key: str | None = None
    onec_exchange_dir: str = "./exchange"

    # telegram
    telegram_bot_token: str | None = None
    telegram_allowed_user_ids: str = ""
    telegram_alert_chat_ids: str = ""
    telegram_alert_hour: int = 9

    @staticmethod
    def _ids(raw: str) -> list[int]:
        return [int(x) for x in raw.replace(" ", "").split(",") if x]

    @property
    def allowed_user_ids(self) -> list[int]:
        return self._ids(self.telegram_allowed_user_ids)

    @property
    def alert_chat_ids(self) -> list[int]:
        return self._ids(self.telegram_alert_chat_ids)


@lru_cache
def get_settings() -> Settings:
    return Settings()
