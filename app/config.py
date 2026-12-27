from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    redis_url: str
    jwt_secret: str
    jwt_ttl_hours: int = 24
    db_pool_size: int = 15
    port: int = 8000

    payment_webhook_secret: str
    webhook_tolerance_seconds: int = 300
    auto_accept_on_payment: bool = True

    eval_mode: bool = False
    admin_email: str | None = None
    admin_password: str | None = None

    # Dispatch
    offer_ttl_seconds: float = 30
    rider_offline_seconds: float = 60
    rider_stale_seconds: float = 8  # one missed ping: still online, but asked last
    search_radii_m: list[int] = [3000, 5000, 8000]
    worker_concurrency: int = 8
    decline_cooldown_seconds: int = 300

    # Batching and surge
    batch_pickup_gap_m: int = 300
    batch_dropoff_gap_m: int = 1500
    batch_extra_approach_m: int = 1000
    surge_threshold: float = 1.0

    # AI support
    # Any OpenAI-compatible provider. Without a key, answers come from the template.
    llm_api_key: str | None = None
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "openai/gpt-oss-120b"
    support_timeout_seconds: float = 15

    @field_validator("database_url")
    @classmethod
    def plain_postgres_scheme(cls, value: str) -> str:
        return value.replace("postgres://", "postgresql://", 1)

    @field_validator("jwt_secret")
    @classmethod
    def strong_secret(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
