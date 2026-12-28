from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="MBM_",
        extra="ignore",
    )

    env: str = "development"
    log_level: str = "INFO"
    database_url: SecretStr | None = None
    supabase_url: str | None = None
    supabase_publishable_key: str | None = None
    supabase_secret_key: str | None = Field(default=None, repr=False)
    mbm_banxico_token: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias="MBM_BANXICO_TOKEN",
    )
    banxico_api_key: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias="BANXICO_API_KEY",
    )

    @property
    def banxico_token(self) -> SecretStr | None:
        for candidate in (self.mbm_banxico_token, self.banxico_api_key):
            if candidate is not None:
                value = candidate.get_secret_value().strip(" \t")
                if value:
                    return SecretStr(value)
        return None

    @property
    def database_configured(self) -> bool:
        return bool(self.database_url and self.database_url.get_secret_value().strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
