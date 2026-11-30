"""All configuration comes from environment variables (or a local .env file)."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///./triage.db"

    # Shared secret configured on the GitHub webhook. Used to check the HMAC signature.
    github_webhook_secret: SecretStr = SecretStr("")
    # Comma-separated "owner/name" list. Webhooks from any other repository are refused,
    # so a leaked secret cannot be used to run (and pay for) triage on arbitrary repos.
    allowed_repos: str = ""

    # "stub" classifies with keyword rules and costs nothing. "agent" runs the real
    # model-backed agent and needs ANTHROPIC_API_KEY and GITHUB_TOKEN.
    triage_mode: Literal["stub", "agent"] = "stub"
    anthropic_api_key: SecretStr = SecretStr("")
    github_token: SecretStr = SecretStr("")
    # When true, approving a decision writes its labels and comment to GitHub.
    apply_on_approve: bool = False

    # Run the worker loop in a thread inside the API process. Useful on hosts that
    # give you one free process; locally the worker runs as its own container.
    run_worker_in_api: bool = False
    worker_poll_seconds: float = 2.0
    max_attempts: int = 3
    # A job still marked "running" after this long is assumed to belong to a worker
    # that died, and is picked up again.
    job_timeout_seconds: int = 600

    log_level: str = "INFO"

    @property
    def sqlalchemy_url(self) -> str:
        # Hosts such as Neon and Render hand out "postgres://" or "postgresql://" URLs.
        # Name the psycopg 3 driver explicitly so the same URL works everywhere.
        url = self.database_url
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        return url

    @property
    def allowed_repo_set(self) -> set[str]:
        return {repo.strip().lower() for repo in self.allowed_repos.split(",") if repo.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
