"""scanx_notification_service: one Cloud Run service (scanx-notification-service).

Routes are plain `def` so FastAPI runs them in its thread pool (psycopg, Acuity and Chat
webhook calls are synchronous).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app.acuity import AcuityError
from app.auth import verify_request_caller, verify_scheduler
from app.chat.client import ChatError
from app.db import close_pool
from app.delivery import get_delivery, mark_sent_from_link
from app.handlers.manual_request import request_images_manually
from app.handlers.outbox import process_outbox
from app.handlers.reminders import send_reminders
from app.log import get_logger, log_fields, setup_logging

setup_logging()
log = get_logger(__name__)

# The token in the URL is the credential: don't send it on to other sites, don't cache the page.
NO_LEAK_HEADERS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Robots-Tag": "noindex"}

# The "Images sent" link opens this near-empty page. Its script makes the POST that records the
# click (the feedback itself is posted in the Chat space), then tries to close the tab.
# Link scanners fetch pages without running scripts, so they can't trigger it.
IMAGES_SENT_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="robots" content="noindex"><title>ScanX</title></head>
<body style="font-family:Arial,sans-serif;padding:2em;color:#5f6368">
<p id="m"></p>
<script>
(function () {
  var m = document.getElementById("m");
  fetch(location.href, {method: "POST"})
    .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, j: j}; }); })
    .then(function (res) {
      if (!res.ok) { m.textContent = "Not recorded: " + (res.j.detail || "error") + " Please click the button again."; return; }
      window.close();  // most browsers keep tabs they didn't open; then show a one-liner
      m.textContent = "Done. The update is in the Chat space; you can close this tab.";
    })
    .catch(function () { m.textContent = "Not recorded: couldn't reach the server. Please click the button again."; });
})();
</script>
<noscript>Please enable JavaScript, then click the button again.</noscript>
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


class ImageRequest(BaseModel):
    appointment_id: str = Field(pattern=r"^\d{1,64}$", description="Acuity appointment ID")
    requested_by: str | None = Field(default=None, max_length=100, description="Shown on the card")


@app.post("/requests/images", dependencies=[Depends(verify_request_caller)])
def request_images_endpoint(body: ImageRequest) -> JSONResponse:
    """Command Center: post the "Send Images to Patient" card for an appointment, whatever its
    report or payment status. See docs/command-center-integration.md."""
    requested_by = (body.requested_by or "").strip() or None
    try:
        result = request_images_manually(body.appointment_id, requested_by)
    except AcuityError as exc:
        log.exception("Acuity lookup failed", extra=log_fields(appointment_id=body.appointment_id))
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Couldn't reach Acuity. Try again.") from exc
    except ChatError as exc:
        log.exception("Could not post the card", extra=log_fields(appointment_id=body.appointment_id))
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Google Chat didn't accept the card. Try again.") from exc

    if result.status == "not_found":
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Appointment {body.appointment_id} wasn't found in Acuity.")
    if result.status == "canceled":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Appointment {body.appointment_id} is canceled.")

    row = get_delivery(result.delivery["id"]) if result.delivery else None
    posted_at = row["card_posted_at"].isoformat() if row and row["card_posted_at"] else None
    payload = {
        "status": result.status,  # posted | already_open
        "delivery_id": row["id"] if row else None,
        "appointment_id": body.appointment_id,
        "patient": result.patient,
        "card_posted_at": posted_at,
    }
    return JSONResponse(payload, status_code=status.HTTP_201_CREATED if result.status == "posted" else status.HTTP_200_OK)
