from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent


def normalize_database_url(url: str) -> str:
    """Ensure Postgres URLs use the psycopg v3 driver consistently."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), str(BACKEND_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = f"sqlite:///{(BACKEND_DIR / 'twiggy.db').as_posix()}"

    # Auth
    jwt_secret: str = "dev-only-change-in-production-secret-key"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24 * 7

    # Gemini (free tier only)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.1-flash-lite"
    # Fernet key encrypting optional per-user BYOK Gemini keys (generate via Fernet.generate_key())
    user_api_key_encryption_key: str = ""

    # MCP transport & CORS
    mcp_base_url: str = "http://localhost:8000/mcp"
    allowed_hosts: str = "localhost,127.0.0.1,testserver"
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # Commerce & safety rules
    order_confirmation_ttl_seconds: int = 300
    order_status_interval_seconds: int = 15
    high_value_order_threshold: int = 2000
    road_distance_factor: float = 1.2
    avg_delivery_speed_kmph: float = 20.0
    enforce_open_hours: bool = False
    eval_token_enabled: bool = True

    # Optional eval pricing (USD per 1M tokens). Leave unset when billing rate is unknown.
    eval_input_cost_per_1m: float | None = None
    eval_output_cost_per_1m: float | None = None

    # Dataset path
    dataset_dir: Path = REPO_ROOT / "dataset"

    @property
    def sqlalchemy_database_url(self) -> str:
        return normalize_database_url(self.database_url)


settings = Settings()
