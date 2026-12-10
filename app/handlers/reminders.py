"""/tasks/reminders (spec §5.6): one reply in the card's thread after REMINDER_HOURS."""

from __future__ import annotations

from app.chat import cards, client
from app.config import get_settings
from app.db import transaction
from app.log import get_logger, log_fields

log = get_logger(__name__)


def send_reminders() -> dict[str, int]:
    hours = get_settings().reminder_hours
    with transaction() as conn:
        due = conn.execute(
            """
            UPDATE image_delivery
            SET reminder_count = reminder_count + 1,
                last_reminder_at = now(),
                updated_at = now()
            WHERE status = 'pending'
              AND card_posted_at IS NOT NULL
              AND card_posted_at <= now() - make_interval(hours => %s)
              AND last_reminder_at IS NULL
            RETURNING id, appointment_id, card_snapshot
            """,
            (hours,),
        ).fetchall()

    summary = {"due": len(due), "sent": 0, "failed": 0}
    for row in due:
        snap = row["card_snapshot"] or {}
        try:
            client.create_message(
                text=cards.reminder_text(
                    patient=snap.get("patient") or "the patient",
                    appointment_id=str(row["appointment_id"]),
                    hours=hours,
                ),
                thread_key=cards.thread_key(row["id"]),
            )
            summary["sent"] += 1
            log.info("Reminder sent", extra=log_fields(appointment_id=row["appointment_id"], delivery_id=row["id"]))
        except Exception:  # noqa: BLE001
            summary["failed"] += 1
            log.exception("Reminder failed; will retry", extra=log_fields(delivery_id=row["id"]))
            with transaction() as conn:
                conn.execute(
                    """
                    UPDATE image_delivery
                    SET last_reminder_at = NULL, reminder_count = reminder_count - 1, updated_at = now()
                    WHERE id = %s
                    """,
                    (row["id"],),
                )
    return summary
