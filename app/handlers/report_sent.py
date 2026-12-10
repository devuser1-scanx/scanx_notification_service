"""report_sent outbox event (spec §5.4): post the sonographer card if images were paid for."""

from __future__ import annotations

from app import acuity
from app.db import transaction
from app.delivery import latest_paid_invoice_id, request_images
from app.log import get_logger, log_fields

log = get_logger(__name__)


def handle_report_sent(appointment_id: str) -> str:
    """Returns a short outcome string (for logs/tests). Raises on errors worth retrying."""
    appt = acuity.get_appointment(appointment_id)
    if appt is None:
        log.warning("Appointment not found in Acuity", extra=log_fields(appointment_id=appointment_id))
        return "not_found"
    if acuity.is_canceled(appt):
        return "canceled"

    if acuity.booked_images_addon(appt):
        source, invoice_id = "booking_addon", None
    else:
        with transaction() as conn:
            invoice_id = latest_paid_invoice_id(conn, appointment_id)
        if invoice_id is None:
            return "no_images"  # report only
        source = "invoice"

    result = request_images(appointment_id=appointment_id, source=source, image_invoice_id=invoice_id, appt=appt)
    if result.skipped_reason:
        return result.skipped_reason
    return "card_posted" if result.card_posted else "card_exists"
