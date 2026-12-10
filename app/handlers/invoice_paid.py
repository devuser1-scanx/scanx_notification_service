"""image_invoice_paid outbox event (spec §5.5): "Image invoice paid" card, then the
sonographer card if the report has already gone out."""

from __future__ import annotations

from app import acuity
from app.chat import cards, client
from app.db import transaction
from app.delivery import report_state, request_images
from app.log import get_logger, log_fields

log = get_logger(__name__)


def handle_invoice_paid(appointment_id: str, invoice_id: int) -> str:
    appt = acuity.get_appointment(appointment_id)  # outside the row lock; may be None

    with transaction() as conn:
        invoice = conn.execute(
            "SELECT * FROM cc_image_invoices WHERE id = %s FOR UPDATE", (invoice_id,)
        ).fetchone()
        if invoice is None:
            log.warning("Image invoice not found", extra=log_fields(appointment_id=appointment_id, invoice_id=invoice_id))
            return "invoice_not_found"
        appointment_id = str(invoice["appointment_id"])

        if invoice["paid_notified_at"] is None:
            client.create_message(cards_v2=cards.invoice_paid_card(appt=appt, invoice=invoice))
            conn.execute(
                "UPDATE cc_image_invoices SET paid_notified_at = now() WHERE id = %s AND paid_notified_at IS NULL",
                (invoice_id,),
            )
            log.info("Posted invoice-paid card", extra=log_fields(appointment_id=appointment_id, invoice_id=invoice_id))

        report_sent, _ = report_state(conn, appointment_id)

    if not report_sent:
        return "waiting_for_report"  # handle_report_sent posts the card when the report goes out
    if appt is None or acuity.is_canceled(appt):
        return "no_appointment"

    result = request_images(appointment_id=appointment_id, source="invoice", image_invoice_id=invoice_id, appt=appt)
    if result.skipped_reason:
        return result.skipped_reason
    return "card_posted" if result.card_posted else "card_exists"
