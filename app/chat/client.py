"""Posting to Google Chat through the space's incoming webhook (GCHAT_WEBHOOK_IMAGE_INVOICE_SENT).

Incoming webhooks can post cards with link buttons and reply in threads (threadKey), but can't
edit a message after it is posted or receive clicks. Clicks go to this service's own links.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings


class ChatError(RuntimeError):
    pass


def create_message(
    *,
    text: str | None = None,
    cards_v2: list[dict] | None = None,
    thread_key: str | None = None,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """Posts a message. Messages with the same thread_key go into one thread (the first one starts
    it). webhook_url posts to another space (a clinic's); by default the images space.
    Returns the created message."""
    url = webhook_url or get_settings().gchat_webhook_image_invoice_sent
    if not url:
        raise ChatError("GCHAT_WEBHOOK_IMAGE_INVOICE_SENT is not set")
    body: dict[str, Any] = {}
    if text:
        body["text"] = text
    if cards_v2:
        body["cardsV2"] = cards_v2
    target = httpx.URL(url)
    if thread_key:
        # Merge, don't replace: the webhook URL's own ?key=...&token=... must stay.
        target = target.copy_merge_params(
            {"threadKey": thread_key, "messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}
        )
    try:
        resp = httpx.post(target, json=body, timeout=20.0)
    except httpx.HTTPError as exc:
        raise ChatError(f"Chat webhook request failed: {type(exc).__name__}") from exc
    if resp.status_code >= 300:
        raise ChatError(f"Chat webhook HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json() if resp.content else {}
