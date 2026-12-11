"""Settings, read once from env vars. Secrets come from Secret Manager, mounted as env vars
under the same names: DB_URL, ACUITY_USER_ID, ACUITY_API_KEY, GCHAT_WEBHOOK_IMAGE_INVOICE_SENT,
IMAGES_ADDON_ID."""

from __future__ import annotations

import re
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database (secret DB_URL). A SQLAlchemy-style URL (postgresql+psycopg://...) is accepted too.
    db_url: str = ""
    db_pool_max: int = 5

    # Acuity (secrets ACUITY_USER_ID, ACUITY_API_KEY, IMAGES_ADDON_ID)
    acuity_user_id: str = ""
    acuity_api_key: str = ""
    acuity_base_url: str = "https://acuityscheduling.com/api/v1"
    images_addon_id: int = 6728090

    # Google Chat incoming webhook (secret). Every card, message and alert is posted through it.
    gchat_webhook_image_invoice_sent: str = ""

    # This service's own Cloud Run URL: the audience of Cloud Scheduler's tokens, and the base
    # of the "Images sent" links on the cards.
    service_url: str = ""
    scheduler_sa_email: str = ""
    # Service accounts allowed to call POST /requests/images (comma-separated), e.g. the
    # Command Center's Cloud Run runtime service account. Empty = the endpoint refuses everyone.
    request_caller_emails: str = ""

    # On-premise payment cards: each clinic's webhook URL is read from Secret Manager at runtime
    # (secret name in clinics.gchat_webhook_secret). Project defaults to the runtime's own.
    gcp_project_id: str = ""
    webhook_cache_seconds: int = 600

    # Behaviour
    reminder_hours: int = 48
    outbox_batch_size: int = 20
    outbox_max_attempts: int = 5

    # Local development only: skip caller verification on /tasks/*. Never set in Cloud Run.
    dev_skip_auth: bool = False

    @property
    def request_caller_list(self) -> set[str]:
        return {e.strip().lower() for e in self.request_caller_emails.split(",") if e.strip()}

    @property
    def psycopg_url(self) -> str:
        """DB_URL with any SQLAlchemy driver suffix removed (postgresql+psycopg:// -> postgresql://)."""
        return re.sub(r"^postgres(?:ql)?\+\w+://", "postgresql://", self.db_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
