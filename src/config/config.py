import math
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    max_file_size_mb: int = 5

    # Capacidad de admisión por proceso (Factor 8). Controla cuántas
    # solicitudes POST /extract pueden estar admitidas simultáneamente.
    # No confundir con la capacidad de extracción, serializada a 1 por
    # proceso mediante app.state.extraction_lock.
    max_admitted_extractions: int = 2

    # 📝 Nivel de logging
    log_level: str = "INFO"

    consul_enabled: bool = False
    consul_url: str | None = None
    consul_token: str | None = Field(default=None, repr=False)
    consul_ca_file: str | None = None
    consul_timeout_seconds: float = 5.0
    ms2_advertise_address: str | None = None

    @field_validator("consul_url")
    @classmethod
    def validate_consul_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc or not parsed.hostname:
            raise ValueError("CONSUL_URL debe ser una URL HTTPS válida")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("CONSUL_URL debe ser una URL HTTPS válida") from exc
        return value

    @field_validator("consul_timeout_seconds")
    @classmethod
    def validate_consul_timeout_seconds(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError("CONSUL_TIMEOUT_SECONDS debe ser positivo y finito")
        return value

    @model_validator(mode="after")
    def validate_enabled_consul_configuration(self):
        if self.consul_enabled and not all(
            (self.consul_url, self.consul_token, self.consul_ca_file)
        ):
            raise ValueError(
                "CONSUL_URL, CONSUL_TOKEN y CONSUL_CA_FILE son obligatorios "
                "cuando CONSUL_ENABLED está habilitado"
            )
        return self

    @field_validator("max_admitted_extractions")
    @classmethod
    def validate_max_admitted_extractions(cls, value: int) -> int:
        """La capacidad de admisión debe ser un entero positivo."""
        if value <= 0:
            raise ValueError("max_admitted_extractions debe ser un entero positivo")
        return value

    @property
    def logging_level(self) -> str:
        """Nivel de logging con valor por defecto INFO."""
        return self.log_level

settings = Settings()
