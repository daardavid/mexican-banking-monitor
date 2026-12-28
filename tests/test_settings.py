import pytest

from mx_bank_monitor.settings import Settings

SECRET_MARKER = "THIS_PASSWORD_MUST_NEVER_APPEAR"


def _clear_banxico_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MBM_BANXICO_TOKEN", raising=False)
    monkeypatch.delenv("BANXICO_API_KEY", raising=False)


def test_supabase_keys_use_modern_environment_names(monkeypatch) -> None:
    monkeypatch.setenv("MBM_SUPABASE_PUBLISHABLE_KEY", "example-publishable-key")
    monkeypatch.setenv("MBM_SUPABASE_SECRET_KEY", "example-secret-key")

    settings = Settings(_env_file=None)

    assert settings.supabase_publishable_key == "example-publishable-key"
    assert settings.supabase_secret_key == "example-secret-key"


def test_supabase_secret_key_is_redacted_from_repr() -> None:
    settings = Settings(_env_file=None, supabase_secret_key=SECRET_MARKER)

    assert SECRET_MARKER not in repr(settings)


def test_database_url_is_redacted_from_repr() -> None:
    database_url = f"postgresql://monitor:{SECRET_MARKER}@db.invalid:6543/postgres"
    settings = Settings(_env_file=None, database_url=database_url)

    assert SECRET_MARKER not in repr(settings)
    assert database_url not in repr(settings)


def test_database_configuration_requires_a_nonempty_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MBM_DATABASE_URL", raising=False)
    assert Settings(_env_file=None).database_configured is False
    assert Settings(_env_file=None, database_url="").database_configured is False
    assert Settings(_env_file=None, database_url="   ").database_configured is False
    monkeypatch.setenv("MBM_DATABASE_URL", "")
    assert Settings(_env_file=None).database_configured is False
    monkeypatch.setenv("MBM_DATABASE_URL", "   ")
    assert Settings(_env_file=None).database_configured is False


@pytest.mark.parametrize("env_name", ["MBM_BANXICO_TOKEN", "BANXICO_API_KEY"])
def test_banxico_token_accepts_either_name_and_is_redacted(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    _clear_banxico_env(monkeypatch)
    assert Settings(_env_file=None).banxico_token is None
    monkeypatch.setenv(env_name, SECRET_MARKER)

    settings = Settings(_env_file=None)

    assert settings.banxico_token is not None
    assert settings.banxico_token.get_secret_value() == SECRET_MARKER
    assert SECRET_MARKER not in repr(settings)
    assert SECRET_MARKER not in str(settings)


def test_empty_mbm_banxico_token_does_not_hide_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_banxico_env(monkeypatch)
    monkeypatch.setenv("MBM_BANXICO_TOKEN", "")
    monkeypatch.setenv("BANXICO_API_KEY", SECRET_MARKER)

    settings = Settings(_env_file=None)

    assert settings.banxico_token is not None
    assert settings.banxico_token.get_secret_value() == SECRET_MARKER


def test_mbm_banxico_token_wins_when_both_names_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_banxico_env(monkeypatch)
    monkeypatch.setenv("MBM_BANXICO_TOKEN", "first-token")
    monkeypatch.setenv("BANXICO_API_KEY", "second-token")

    settings = Settings(_env_file=None)

    assert settings.banxico_token is not None
    assert settings.banxico_token.get_secret_value() == "first-token"


def test_mbm_banxico_token_in_env_file_wins_over_api_key_in_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _clear_banxico_env(monkeypatch)
    monkeypatch.setenv("BANXICO_API_KEY", "process-api-key")
    env_file = tmp_path / ".env"
    env_file.write_text("MBM_BANXICO_TOKEN=file-token\n", encoding="utf-8")

    settings = Settings(_env_file=env_file)

    assert settings.banxico_token is not None
    assert settings.banxico_token.get_secret_value() == "file-token"


def test_spaces_only_mbm_banxico_token_in_env_file_does_not_hide_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _clear_banxico_env(monkeypatch)
    monkeypatch.setenv("BANXICO_API_KEY", "process-api-key")
    env_file = tmp_path / ".env"
    env_file.write_text('MBM_BANXICO_TOKEN="   "\n', encoding="utf-8")

    settings = Settings(_env_file=env_file)

    assert settings.banxico_token is not None
    assert settings.banxico_token.get_secret_value() == "process-api-key"


@pytest.mark.parametrize("env_name", ["MBM_BANXICO_TOKEN", "BANXICO_API_KEY"])
def test_blank_banxico_token_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    _clear_banxico_env(monkeypatch)
    monkeypatch.setenv(env_name, "")

    assert Settings(_env_file=None).banxico_token is None
