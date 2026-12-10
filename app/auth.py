"""Caller verification with Google-signed OIDC ID tokens (audience = SERVICE_URL):
Cloud Scheduler on /tasks/*, Command Center on /requests/images."""

from __future__ import annotations

from fastapi import HTTPException, Request, status
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.config import get_settings
from app.log import get_logger

log = get_logger(__name__)

_google_request = google_requests.Request()


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    return token.strip()


def verify_scheduler(request: Request) -> None:
    """OIDC token minted by Cloud Scheduler for SCHEDULER_SA_EMAIL, audience SERVICE_URL."""
    s = get_settings()
    if s.dev_skip_auth:
        return
    if not s.service_url or not s.scheduler_sa_email:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Scheduler auth is not configured")
    token = _bearer(request)
    try:
        claims = id_token.verify_oauth2_token(token, _google_request, audience=s.service_url)
    except ValueError as exc:
        log.warning(f"Rejected scheduler token: {exc}")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token") from exc
    if claims.get("email") != s.scheduler_sa_email or not claims.get("email_verified"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unexpected caller")


def _verified_email(request: Request) -> str:
    s = get_settings()
    token = _bearer(request)
    try:
        claims = id_token.verify_oauth2_token(token, _google_request, audience=s.service_url)
    except ValueError as exc:
        log.warning(f"Rejected ID token: {exc}")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token") from exc
    if not claims.get("email_verified"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unverified caller")
    return str(claims.get("email", "")).lower()


def verify_request_caller(request: Request) -> None:
    """ID token from one of REQUEST_CALLER_EMAILS (e.g. Command Center's runtime service account)."""
    s = get_settings()
    if s.dev_skip_auth:
        return
    if not s.service_url or not s.request_caller_list:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Request auth is not configured")
    if _verified_email(request) not in s.request_caller_list:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Caller not allowed")
