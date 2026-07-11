# backend/config.py
from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    finmind_token: str = ""
    database_url: str = "sqlite:///./chip_strategy.db"
    host: str = "0.0.0.0"
    port: int = 8000
    scheduler_enabled: bool = True
    scheduler_timezone: str = "Asia/Taipei"
    admin_refresh_token: str = ""
    auto_bootstrap_etf_on_start: bool = False
    data_refresh_bootstrap_limit: int = 0
    data_refresh_bootstrap_bars: int = 420
    data_refresh_max_workers: int = 4
    data_refresh_mainforce_limit: int = 0
    data_refresh_mainforce_min_volume: int = 0
    data_refresh_mainforce_history_days: int = 45
    data_refresh_mainforce_min_history_days: int = 24
    data_refresh_mainforce_backfill_limit: int = 24
    # 可選：K 線 AI 分析（OpenAI 相容 Chat Completions）；未設定則使用內建規則引擎
    openai_api_key: str = ""
    openai_api_base: str = "https://api.openai.com"
    openai_model: str = "gpt-4o-mini"
    # 可選：Google Gemini（若同時設定，Gemini 優先）
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-pro"
    gemini_api_base: str = "https://generativelanguage.googleapis.com"
    # 啟動時自動同步永豐主力籌碼
    auto_sync_sinotrade_on_start: bool = False
    auto_sync_sinotrade_stock_ids: str = ""  # 逗號分隔；空值=依成交量自動挑選
    auto_sync_sinotrade_min_volume: int = 1000
    auto_sync_sinotrade_limit: int = 200

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache
def get_settings() -> Settings:
    return Settings()
