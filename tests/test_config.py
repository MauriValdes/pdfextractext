"""Pruebas de las variables de entorno que utiliza MS2."""

import pytest
from pydantic import ValidationError

from src.config.config import Settings


def test_settings_use_only_extraction_configuration(monkeypatch):
    monkeypatch.setenv("MAX_FILE_SIZE_MB", "12")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings()

    assert settings.max_file_size_mb == 12
    assert settings.log_level == "DEBUG"
    assert Settings.model_config.get("env_file") is None


def test_settings_default_max_admitted_extractions(monkeypatch):
    """Sin variable de entorno, la capacidad de admisión predeterminada es 2."""
    monkeypatch.delenv("MAX_ADMITTED_EXTRACTIONS", raising=False)

    settings = Settings()

    assert settings.max_admitted_extractions == 2


def test_settings_reads_max_admitted_extractions_from_env(monkeypatch):
    monkeypatch.setenv("MAX_ADMITTED_EXTRACTIONS", "7")

    settings = Settings()

    assert settings.max_admitted_extractions == 7


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_settings_rejects_invalid_max_admitted_extractions(monkeypatch, value):
    """La capacidad de admisión debe ser un entero positivo."""
    monkeypatch.setenv("MAX_ADMITTED_EXTRACTIONS", value)

    with pytest.raises(ValidationError):
        Settings()


CONSUL_ENV_VARS = (
    "CONSUL_ENABLED",
    "CONSUL_URL",
    "CONSUL_TOKEN",
    "CONSUL_CA_FILE",
    "CONSUL_TIMEOUT_SECONDS",
    "MS2_ADVERTISE_ADDRESS",
)


@pytest.fixture
def consul_env(monkeypatch):
    for name in CONSUL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_consul_registration_is_disabled_by_default_and_keeps_standalone_settings(
    consul_env,
):
    settings = Settings()

    assert settings.consul_enabled is False
    assert settings.consul_url is None
    assert settings.consul_token is None
    assert settings.consul_ca_file is None
    assert settings.consul_timeout_seconds > 0
    assert settings.max_file_size_mb == 5
    assert settings.max_admitted_extractions == 2
    assert settings.log_level == "INFO"


def test_consul_settings_are_read_from_environment(monkeypatch, consul_env):
    monkeypatch.setenv("CONSUL_ENABLED", "true")
    monkeypatch.setenv("CONSUL_URL", "https://consul.internal:8501")
    monkeypatch.setenv("CONSUL_TOKEN", "runtime-acl-secret")
    monkeypatch.setenv("CONSUL_CA_FILE", "/run/secrets/consul-ca.pem")
    monkeypatch.setenv("CONSUL_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("MS2_ADVERTISE_ADDRESS", "10.20.0.15")

    settings = Settings()

    assert settings.consul_enabled is True
    assert settings.consul_url == "https://consul.internal:8501"
    assert settings.consul_token == "runtime-acl-secret"
    assert settings.consul_ca_file == "/run/secrets/consul-ca.pem"
    assert settings.consul_timeout_seconds == 2.5
    assert settings.ms2_advertise_address == "10.20.0.15"


@pytest.mark.parametrize(
    "value",
    ["http://consul.internal:8500", "not-a-url", "https://"],
)
def test_enabled_consul_rejects_invalid_or_non_https_url(
    monkeypatch, consul_env, value
):
    monkeypatch.setenv("CONSUL_ENABLED", "true")
    monkeypatch.setenv("CONSUL_URL", value)
    monkeypatch.setenv("CONSUL_TOKEN", "runtime-acl-secret")
    monkeypatch.setenv("CONSUL_CA_FILE", "/run/secrets/consul-ca.pem")

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "missing_name",
    ["CONSUL_URL", "CONSUL_TOKEN", "CONSUL_CA_FILE"],
)
def test_enabled_consul_requires_url_acl_token_and_ca(
    monkeypatch, consul_env, missing_name
):
    monkeypatch.setenv("CONSUL_ENABLED", "true")
    monkeypatch.setenv("CONSUL_URL", "https://consul.internal:8501")
    monkeypatch.setenv("CONSUL_TOKEN", "runtime-acl-secret")
    monkeypatch.setenv("CONSUL_CA_FILE", "/run/secrets/consul-ca.pem")
    monkeypatch.delenv(missing_name)

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "invalid"])
def test_consul_timeout_must_be_positive_and_finite(monkeypatch, consul_env, value):
    monkeypatch.setenv("CONSUL_TIMEOUT_SECONDS", value)

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("value", ["http://consul.internal:8500", "not-a-url"])
def test_disabled_consul_rejects_invalid_configured_url(
    monkeypatch, consul_env, value
):
    monkeypatch.setenv("CONSUL_URL", value)

    with pytest.raises(ValidationError):
        Settings()


def test_consul_validation_errors_never_expose_acl_token(monkeypatch, consul_env):
    secret = "super-secret-consul-acl-token"
    monkeypatch.setenv("CONSUL_ENABLED", "true")
    monkeypatch.setenv("CONSUL_URL", "http://consul.internal:8500")
    monkeypatch.setenv("CONSUL_TOKEN", secret)
    monkeypatch.setenv("CONSUL_CA_FILE", "/run/secrets/consul-ca.pem")

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    assert secret not in str(exc_info.value)
