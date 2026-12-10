"""image_delivery rows, and posting the sonographer card exactly once per open request."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.chat import cards, client
from app.config import get_settings
from app.db import transaction
from app.log import get_logger, log_fields

log = get_logger(__name__)


@dataclass
class RequestResult:
    delivery: dict[str, Any] | None
    created: bool = False  # a new pending row was inserted
    card_posted: bool = False  # this call posted the card
    skipped_reason: str | None = None  # set when nothing was done


def images_sent_url(delivery_id: int, token: str) -> str:
    base = get_settings().service_url.rstrip("/")
    if not base:
        raise RuntimeError("SERVICE_URL is not set: it is needed for the Images sent link")
    return f"{base}/images/{delivery_id}/sent?t={token}"


# --- reads ------------------------------------------------------------------------------


def get_delivery(delivery_id: int) -> dict[str, Any] | None:
    with transaction() as conn:
        return conn.execute("SELECT * FROM image_delivery WHERE id = %s", (delivery_id,)).fetchone()


def closed_delivery_exists(conn: Connection, appointment_id: str) -> bool:
    """Images already sent, or an issue already reported, for this appointment."""
    row = conn.execute(
        "SELECT 1 FROM image_delivery WHERE appointment_id = %s AND status IN ('sent', 'issue') LIMIT 1",
        (appointment_id,),
    ).fetchone()
    return row is not None


def latest_paid_invoice_id(conn: Connection, appointment_id: str) -> int | None:
    row = conn.execute(
        """
        SELECT id FROM cc_image_invoices
        WHERE appointment_id = %s AND status = 'paid'
        ORDER BY paid_at DESC NULLS LAST, id DESC
        LIMIT 1
        """,
        (appointment_id,),
    ).fetchone()
    return row["id"] if row else None


def report_state(conn: Connection, appointment_id: str) -> tuple[bool, Any]:
    row = conn.execute(
        "SELECT report_sent, report_sent_at FROM report_status WHERE appointment_id = %s",
        (appointment_id,),
    ).fetchone()
    if not row:
        return False, None
    return bool(row["report_sent"]), row["report_sent_at"]


def _invoice_email(conn: Connection, appointment_id: str) -> str | None:
    row = conn.execute(
        """
        SELECT customer_email FROM cc_image_invoices
        WHERE appointment_id = %s AND customer_email IS NOT NULL AND customer_email <> ''
        ORDER BY (status = 'paid') DESC, id DESC
        LIMIT 1
        """,
        (appointment_id,),
    ).fetchone()
    return row["customer_email"] if row else None


# --- writes -----------------------------------------------------------------------------


def ensure_pending_delivery(
    conn: Connection,
    appointment_id: str,
    source: str,
    image_invoice_id: int | None,
    requested_by: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """The open (pending) request for the appointment, inserting one if there is none.
    Returns (row, created)."""
    row = conn.execute(
        """
        INSERT INTO image_delivery (appointment_id, source, image_invoice_id, requested_by)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (appointment_id) WHERE status = 'pending' DO NOTHING
        RETURNING *
        """,
        (appointment_id, source, image_invoice_id, requested_by),
    ).fetchone()
    if row:
        return row, True
    row = conn.execute(
        "SELECT * FROM image_delivery WHERE appointment_id = %s AND status = 'pending'",
        (appointment_id,),
    ).fetchone()
    if row is None:
        # The pending row was closed between the two statements; try once more.
        return ensure_pending_delivery(conn, appointment_id, source, image_invoice_id, requested_by)
    return row, False


def post_card_if_needed(delivery_id: int, appt: dict | None) -> bool:
    """Posts the sonographer card for a pending row that has none yet. The row stays locked
    while the card is posted, so two workers can never both post it. Returns True if posted."""
    with transaction() as conn:
        row = conn.execute("SELECT * FROM image_delivery WHERE id = %s FOR UPDATE", (delivery_id,)).fetchone()
        if row is None or row["status"] != "pending" or row["card_posted_at"] is not None:
            return False

        report_sent, report_sent_at = report_state(conn, row["appointment_id"])
        snapshot = cards.build_snapshot(
            appt=appt,
            appointment_id=row["appointment_id"],
            fallback_email=_invoice_email(conn, row["appointment_id"]),
            report_sent=report_sent,
            report_sent_at=report_sent_at,
            source=row["source"],
            requested_by=row["requested_by"],
        )
        token = secrets.token_urlsafe(24)
        message = client.create_message(
            cards_v2=cards.sonographer_card(
                delivery_id=delivery_id, snapshot=snapshot, images_sent_url=images_sent_url(delivery_id, token)
            ),
        )

        conn.execute(
            """
            UPDATE image_delivery
            SET gchat_message_name = %s, gchat_thread_name = %s, card_snapshot = %s, action_token = %s,
                card_posted_at = now(), updated_at = now()
            WHERE id = %s
            """,
            (message.get("name"), (message.get("thread") or {}).get("name"), Jsonb(snapshot), token, delivery_id),
        )
    log.info(
        "Posted sonographer card",
        extra=log_fields(appointment_id=row["appointment_id"], delivery_id=delivery_id, source=row["source"]),
    )
    return True


def request_images(
    *,
    appointment_id: str,
    source: str,
    image_invoice_id: int | None,
    appt: dict | None,
    requested_by: str | None = None,
) -> RequestResult:
    """Opens (or reuses) the pending request for the appointment and makes sure its card is posted.

    Automatic sources (booking_addon, invoice) do nothing once images were marked sent for the
    appointment. A manual request (from Command Center) may open a new one anyway: staff are
    deliberately asking again."""
    with transaction() as conn:
        if source != "manual" and closed_delivery_exists(conn, appointment_id):
            return RequestResult(delivery=None, skipped_reason="already_closed")
        delivery, created = ensure_pending_delivery(conn, appointment_id, source, image_invoice_id, requested_by)

    posted = post_card_if_needed(delivery["id"], appt)
    return RequestResult(delivery=delivery, created=created, card_posted=posted)


def mark_sent_from_link(delivery_id: int, token: str) -> str:
    """The "Images sent" link was clicked. Same feedback as the check-in card's buttons: the
    first valid click marks the row sent and posts a ✅ line in the space (not in the card's
    thread); every later click posts a ❌ "already marked" line and changes nothing.
    Returns recorded / already_recorded / invalid.

    The row stays locked while the ✅ line is posted, so a double click gives one ✅ and one ❌;
    if posting the ✅ fails nothing is recorded and the click can be retried."""
    with transaction() as conn:
        row = conn.execute("SELECT * FROM image_delivery WHERE id = %s FOR UPDATE", (delivery_id,)).fetchone()
        if row is None or not row["action_token"] or not hmac.compare_digest(row["action_token"], token):
            return "invalid"
        snap = row["card_snapshot"] or {}
        patient = snap.get("patient") or "the patient"
        appointment_id = str(row["appointment_id"])

        if row["status"] != "pending":
            try:
                client.create_message(text=cards.already_sent_text(patient=patient, appointment_id=appointment_id))
            except client.ChatError:
                log.exception("Could not post the 'already marked' line", extra=log_fields(delivery_id=delivery_id))
            return "already_recorded"

        client.create_message(text=cards.sent_text(patient=patient, appointment_id=appointment_id))
        now = datetime.now(UTC)
        conn.execute(
            "UPDATE image_delivery SET status = 'sent', sent_at = %s, updated_at = now() WHERE id = %s",
            (now, delivery_id),
        )
    log.info("Images marked sent", extra=log_fields(appointment_id=row["appointment_id"], delivery_id=delivery_id))
    return "recorded"
