from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="MBM_",
        extra="ignore",
        # An empty MBM_BANXICO_TOKEN must not hide the other accepted name.
        env_ignore_empty=True,
        populate_by_name=True,
    )

    env: str = "development"
    log_level: str = "INFO"
    database_url: SecretStr | None = None
    supabase_url: str | None = None
    supabase_publishable_key: str | None = None
    supabase_secret_key: str | None = Field(default=None, repr=False)
    banxico_token: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices("MBM_BANXICO_TOKEN", "BANXICO_API_KEY"),
    )

    @property
    def database_configured(self) -> bool:
        return bool(self.database_url and self.database_url.get_secret_value().strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
