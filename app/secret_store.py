"""Clinic webhook URLs from Secret Manager, read at runtime.

The secret's name comes from clinics.gchat_webhook_secret, so it can't be mounted as an env var
at deploy time. Read over the Secret Manager REST API with the runtime service account's
credentials (google-auth, already a dependency) and cached for WEBHOOK_CACHE_SECONDS.

A database value decides which secret is read and where a card with patient details is posted,
so both are checked: only secrets named GCHAT_WEBHOOK_* are read, and only Google Chat webhook
URLs are used.
"""

from __future__ import annotations

import base64
import re
import threading
import time

import httpx

from app.config import get_settings

SECRET_NAME = re.compile(r"^GCHAT_WEBHOOK_[A-Z0-9_]{1,200}$")
CHAT_WEBHOOK_PREFIX = "https://chat.googleapis.com/"


class SecretError(RuntimeError):
    pass


class InvalidSecretName(SecretError):
    """The name isn't a GCHAT_WEBHOOK_* secret: retrying can't help."""


_cache: dict[str, tuple[str, float]] = {}
_lock = threading.Lock()
_project: str | None = None


def _credentials():
    """Application Default Credentials: the Cloud Run runtime service account."""
    import google.auth
    import google.auth.transport.requests

    creds, project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token, project


def _project_and_token() -> tuple[str, str]:
    global _project
    token, adc_project = _credentials()
    project = get_settings().gcp_project_id or _project or adc_project
    if not project:
        raise SecretError("GCP project unknown: set GCP_PROJECT_ID")
    _project = project
    return project, token


def _fetch(name: str) -> str:
    project, token = _project_and_token()
    url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access"
    try:
        resp = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15.0)
    except httpx.HTTPError as exc:
        raise SecretError(f"Secret Manager request failed: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        # The body has no secret material on errors; keep it short anyway.
        raise SecretError(f"Secret {name}: Secret Manager HTTP {resp.status_code}")
    try:
        return base64.b64decode(resp.json()["payload"]["data"]).decode("utf-8").strip()
    except (KeyError, ValueError) as exc:
        raise SecretError(f"Secret {name}: unexpected response") from exc


def webhook_url(secret_name: str) -> str:
    """The Chat incoming-webhook URL stored in the named secret (never logged: its query string
    is the credential)."""
    name = (secret_name or "").strip()
    if not SECRET_NAME.match(name):
        raise InvalidSecretName(f"Refusing to read secret {name[:80]!r}: only GCHAT_WEBHOOK_* secrets are allowed")

    now = time.monotonic()
    with _lock:
        cached = _cache.get(name)
        if cached and cached[1] > now:
            return cached[0]

    value = _fetch(name)
    if not value.startswith(CHAT_WEBHOOK_PREFIX):
        raise SecretError(f"Secret {name} does not hold a Google Chat webhook URL")

    with _lock:
        _cache[name] = (value, now + get_settings().webhook_cache_seconds)
    return value


def clear_cache() -> None:
    global _project
    with _lock:
        _cache.clear()
        _project = None
