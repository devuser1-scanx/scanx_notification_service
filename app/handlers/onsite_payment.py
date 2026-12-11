"""onsite_payment outbox event (spec §13): a patient paid at the clinic (appointment.paid
false -> true). Posts a "Payment Received" card in that clinic's own space if the appointment
is today in the clinic's time zone.

Returns the outcome stored in notification_outbox.result: notified, skipped_not_today or
skipped_canceled. Problems that retrying can't fix (no appointment/clinic, no webhook secret
configured) raise PermanentFailure: the event is closed as failed without retries. Anything
else (Secret Manager or Chat down) raises and is retried by the outbox.
"""

from __future__ import annotations

from typing import Any

from app import formatting as fmt
from app import secret_store
from app.chat import cards, client
from app.db import transaction
from app.log import get_logger, log_fields

log = get_logger(__name__)


class PermanentFailure(Exception):
    """The event can never succeed as things stand: record it as failed, don't retry."""


_LOAD = """
SELECT a.appointment_id, a.first_name, a.last_name, a.appointment_type,
       a.amount_paid, a.price_sold, a.canceled, a.appointment_datetime,
       c.id AS clinic_id, c.name AS clinic_name, c.gchat_webhook_secret,
       COALESCE(c.timezone, %(default_tz)s) AS tz,
       (a.appointment_datetime AT TIME ZONE COALESCE(c.timezone, %(default_tz)s))::date
         = (now() AT TIME ZONE COALESCE(c.timezone, %(default_tz)s))::date AS is_today
FROM appointment a
JOIN clinics c ON c.id = a.clinic_id
WHERE a.appointment_id = %(appointment_id)s
"""


def handle_onsite_payment(appointment_id: str, payload: dict[str, Any] | None) -> str:
    fields = log_fields(appointment_id=appointment_id)
    with transaction() as conn:
        row = conn.execute(_LOAD, {"appointment_id": appointment_id, "default_tz": fmt.DEFAULT_TZ}).fetchone()

    if row is None:
        log.warning("Onsite payment: appointment or clinic not found", extra=fields)
        raise PermanentFailure("appointment or clinic not found")
    if row["canceled"]:
        return "skipped_canceled"
    if not row["is_today"]:
        return "skipped_not_today"
    if not (row["gchat_webhook_secret"] or "").strip():
        log.error("Onsite payment: clinic has no gchat_webhook_secret",
                  extra=log_fields(appointment_id=appointment_id, clinic_id=row["clinic_id"]))
        raise PermanentFailure("clinic has no gchat_webhook_secret")

    try:
        url = secret_store.webhook_url(row["gchat_webhook_secret"])
    except secret_store.InvalidSecretName as exc:
        raise PermanentFailure(str(exc)) from exc

    paid_detected_at = fmt.parse_iso((payload or {}).get("paid_detected_at"))
    client.create_message(
        cards_v2=cards.payment_received_card(row=row, paid_detected_at=paid_detected_at),
        webhook_url=url,
        # A rare duplicate (post succeeded, then the outbox update failed) lands in the same
        # thread instead of a second card in the space.
        thread_key=f"onsite-payment-{appointment_id}",
    )
    log.info("Posted payment-received card", extra=log_fields(appointment_id=appointment_id, clinic_id=row["clinic_id"]))
    return "notified"
