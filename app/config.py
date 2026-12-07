"""應用程式設定：一律從環境變數或 .env 讀取，不寫死在程式碼裡。"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FINANCE_", env_file=".env", extra="ignore")

    database_path: Path = Path("./data/finance.db")
    backup_dir: Path = Path("./backups")
    backup_keep: int = 30
    secret_key: str = "dev-only-secret-change-me"
    debug: bool = False
    secure_cookies: bool = False
    # 示範模式：./start.sh --demo 會設定，使用獨立的 data/demo.db
    demo_mode: bool = False
    # 每天下午自動下載持有股票的收盤價與外幣匯率（只下載公開行情，不送出任何資料）
    auto_market_update: bool = True

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.database_path}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
