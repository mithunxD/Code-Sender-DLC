from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Chrome CDP — second browser on port 9223
    CDP_URL: str = "http://127.0.0.1:9223"
    CHROME_PROFILE_DIR: str = r"D:\Code_Sender_DLC\chrome_profile"

    # FastAPI server port for this project
    PORT: int = 8001


settings = Settings()
