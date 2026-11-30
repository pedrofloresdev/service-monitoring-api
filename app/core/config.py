from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.demo_rules import parse_demo_flag
from app.services.retention_rules import minimum_retention_days, require_digits


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DATABASE_URL: str
    FAIL_THRESHOLD: int = 3
    CHECK_TIMEOUT_SECONDS: int = 10
    # Bounds the whole name resolution of one host, both address families (spec 002).
    RESOLUTION_TIMEOUT_SECONDS: float = Field(default=2.0, gt=0, le=30)
    # Spec 003a RF-1: read always, strictly. The other demo settings are only read while
    # demo mode is on (app.core.demo_settings), so a malformed one never affects startup.
    DEMO_MODE: str | None = None
    # Spec 005 RF-1: metrics retention, read always.
    METRICS_RETENTION_DAYS: int = Field(default=30, le=3650)
    METRICS_CLEANUP_INTERVAL_MINUTES: int = Field(default=60, ge=5, le=1440)
    METRICS_CLEANUP_BATCH_SIZE: int = Field(default=1000, ge=100, le=100000)
    METRICS_CLEANUP_BATCH_PAUSE_SECONDS: float = Field(
        default=0.1, ge=0, le=10, allow_inf_nan=False
    )
    METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=300)

    @field_validator(
        "METRICS_RETENTION_DAYS",
        "METRICS_CLEANUP_INTERVAL_MINUTES",
        "METRICS_CLEANUP_BATCH_SIZE",
        "METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS",
        mode="before",
    )
    @classmethod
    def _check_digits(cls, value: object) -> object:
        return require_digits(value)  # RF-2: pydantic alone would accept "30.0" or " 30"

    @field_validator("METRICS_RETENTION_DAYS")
    @classmethod
    def _check_retention(cls, value: int, info: ValidationInfo) -> int:
        threshold = info.data.get("FAIL_THRESHOLD")
        if threshold is None:  # FAIL_THRESHOLD itself is invalid and reported on its own
            return value
        minimum = minimum_retention_days(threshold)
        if value < minimum:
            raise ValueError(f"must be at least FAIL_THRESHOLD + 1 ({minimum}) days")
        return value

    @field_validator("DEMO_MODE")
    @classmethod
    def _check_demo_mode(cls, value: str | None) -> str | None:
        parse_demo_flag(value)  # raises ValueError -> startup fails naming DEMO_MODE
        return value

    @property
    def demo_mode(self) -> bool:
        return parse_demo_flag(self.DEMO_MODE)


settings = Settings()
