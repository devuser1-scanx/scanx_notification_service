"""scanx_notification_service: one Cloud Run service (scanx-notification-service).

Routes are plain `def` so FastAPI runs them in its thread pool (psycopg, Acuity and Chat
webhook calls are synchronous).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import HTMLResponse

from app.auth import verify_scheduler
from app.chat.client import ChatError
from app.db import close_pool
from app.delivery import mark_sent_from_link
from app.handlers.outbox import process_outbox
from app.handlers.reminders import send_reminders
from app.log import get_logger, log_fields, setup_logging

setup_logging()
log = get_logger(__name__)

# The token in the URL is the credential: don't send it on to other sites, don't cache the page.
NO_LEAK_HEADERS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Robots-Tag": "noindex"}

# Opening the link only loads this page; its script makes the POST that records the click.
# Link scanners fetch pages without running scripts, so they can't mark images as sent.
IMAGES_SENT_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="robots" content="noindex"><title>ScanX</title></head>
<body style="font-family:Arial,sans-serif;padding:2em;color:#333">
<p id="m">Recording&hellip;</p>
<script>
(function () {
  var m = document.getElementById("m");
  fetch(location.href, {method: "POST"})
    .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, j: j}; }); })
    .then(function (res) {
      if (!res.ok) { m.textContent = "Couldn't record it: " + (res.j.detail || "error") + " Please try again."; return; }
      m.textContent = res.j.status === "already_recorded"
        ? "This was already recorded. You can close this tab."
        : "Recorded. You can close this tab.";
      window.close();  // allowed by some browsers only; the text above covers the rest
    })
    .catch(function () { m.textContent = "Couldn't reach the server. Please try again."; });
})();
</script>
<noscript>Please enable JavaScript to record this.</noscript>
</body></html>
"""


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    close_pool()


app = FastAPI(title="scanx_notification_service", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/tasks/outbox", dependencies=[Depends(verify_scheduler)])
def tasks_outbox() -> dict[str, int]:
    return process_outbox()


@app.post("/tasks/reminders", dependencies=[Depends(verify_scheduler)])
def tasks_reminders() -> dict[str, int]:
    return send_reminders()


@app.get("/images/{delivery_id}/sent", response_class=HTMLResponse)
def images_sent_page(delivery_id: int) -> HTMLResponse:
    return HTMLResponse(IMAGES_SENT_PAGE, headers=NO_LEAK_HEADERS)


@app.post("/images/{delivery_id}/sent")
def images_sent(delivery_id: int, t: str = Query(default="", max_length=200)) -> dict[str, str]:
    try:
        outcome = mark_sent_from_link(delivery_id, t)
    except ChatError as exc:
        log.exception("Could not post the 'marked as sent' message", extra=log_fields(delivery_id=delivery_id))
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Google Chat didn't accept the message.") from exc
    if outcome == "invalid":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link isn't valid.")
    return {"status": outcome}
