"""POST /requests/images: Command Center asks for the "Send Images to Patient" card for an
appointment, whatever its report or payment status (source = 'manual')."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app import acuity, formatting
from app.db import transaction
from app.delivery import latest_paid_invoice_id, request_images
from app.log import get_logger, log_fields

log = get_logger(__name__)


@dataclass
class ManualResult:
    status: str  # posted | already_open | not_found | canceled
    delivery: dict[str, Any] | None = None
    patient: str | None = None


def request_images_manually(appointment_id: str, requested_by: str | None) -> ManualResult:
    """Raises acuity.AcuityError (Acuity unreachable) or chat.client.ChatError (Chat refused the card)."""
    appt = acuity.get_appointment(appointment_id)
    if appt is None:
        return ManualResult(status="not_found")
    if acuity.is_canceled(appt):
        return ManualResult(status="canceled")

    with transaction() as conn:
        invoice_id = latest_paid_invoice_id(conn, appointment_id)  # linked if there is one; not required

    result = request_images(
        appointment_id=appointment_id,
        source="manual",
        image_invoice_id=invoice_id,
        appt=appt,
        requested_by=requested_by,
    )
    patient = formatting.patient_name(appt)
    if result.created or result.card_posted:
        log.info("Manual image request posted", extra=log_fields(appointment_id=appointment_id))
        return ManualResult(status="posted", delivery=result.delivery, patient=patient)
    return ManualResult(status="already_open", delivery=result.delivery, patient=patient)
