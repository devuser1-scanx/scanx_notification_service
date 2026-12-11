"""/tasks/outbox (spec §5.3): claim pending events, dispatch, record the outcome in
notification_outbox.result (the handler's return value, or 'failed')."""

from __future__ import annotations

from typing import Any

from app.chat import cards, client
from app.config import get_settings
from app.db import transaction
from app.handlers.invoice_paid import handle_invoice_paid
from app.handlers.onsite_payment import PermanentFailure, handle_onsite_payment
from app.handlers.report_sent import handle_report_sent
from app.log import get_logger, log_fields

log = get_logger(__name__)

# A claimed row whose worker died is picked up again after this long.
STALE_CLAIM = "5 minutes"


def _claim(limit: int, max_attempts: int) -> list[dict[str, Any]]:
    with transaction() as conn:
        rows = conn.execute(
            """
            UPDATE notification_outbox
            SET attempts = attempts + 1, claimed_at = now()
            WHERE id IN (
              SELECT id FROM notification_outbox
              WHERE processed_at IS NULL
                AND attempts < %s
                AND (claimed_at IS NULL OR claimed_at < now() - %s::interval)
              ORDER BY id
              FOR UPDATE SKIP LOCKED
              LIMIT %s
            )
            RETURNING id, event_type, appointment_id, payload, attempts
            """,
            (max_attempts, STALE_CLAIM, limit),
        ).fetchall()
    return sorted(rows, key=lambda r: r["id"])


def _dispatch(row: dict[str, Any]) -> str:
    appointment_id = str(row["appointment_id"])
    if row["event_type"] == "report_sent":
        return handle_report_sent(appointment_id)
    if row["event_type"] == "image_invoice_paid":
        return handle_invoice_paid(appointment_id, int((row["payload"] or {})["invoice_id"]))
    if row["event_type"] == "onsite_payment":
        return handle_onsite_payment(appointment_id, row["payload"])
    raise ValueError(f"Unknown event_type {row['event_type']!r}")


def _finish(row_id: int, *, error: str | None, give_up: bool, result: str | None = None) -> None:
    with transaction() as conn:
        if error is None:
            conn.execute(
                "UPDATE notification_outbox SET processed_at = now(), last_error = NULL, claimed_at = NULL, result = %s "
                "WHERE id = %s",
                (result, row_id),
            )
        elif give_up:
            conn.execute(
                "UPDATE notification_outbox SET processed_at = now(), last_error = %s, claimed_at = NULL, result = 'failed' "
                "WHERE id = %s",
                (error, row_id),
            )
        else:
            conn.execute(
                "UPDATE notification_outbox SET last_error = %s, claimed_at = NULL WHERE id = %s",
                (error, row_id),
            )


def process_outbox() -> dict[str, int]:
    s = get_settings()
    rows = _claim(s.outbox_batch_size, s.outbox_max_attempts)
    summary = {"claimed": len(rows), "processed": 0, "failed": 0, "gave_up": 0}

    for row in rows:
        fields = log_fields(outbox_id=row["id"], event_type=row["event_type"], appointment_id=row["appointment_id"])
        try:
            outcome = _dispatch(row)
        except PermanentFailure as exc:
            # Retrying can't fix it (logged by the handler); close it as failed, no alert.
            summary["failed"] += 1
            _finish(row["id"], error=str(exc)[:1000], give_up=True)
            continue
        except Exception as exc:  # noqa: BLE001 - every failure is recorded and retried
            error = f"{type(exc).__name__}: {exc}"[:1000]
            give_up = row["attempts"] >= s.outbox_max_attempts
            log.exception("Outbox event failed", extra={"fields": {**fields["fields"], "attempts": row["attempts"]}})
            if give_up:
                try:
                    client.create_message(
                        text=cards.failure_alert_text(
                            appointment_id=str(row["appointment_id"]), event_type=row["event_type"], error=error
                        )
                    )
                except Exception:  # noqa: BLE001
                    log.exception("Could not post the failure alert", extra=fields)
                summary["gave_up"] += 1
            summary["failed"] += 1
            _finish(row["id"], error=error, give_up=give_up)
            continue

        log.info(f"Outbox event processed: {outcome}", extra=fields)
        _finish(row["id"], error=None, give_up=False, result=outcome)
        summary["processed"] += 1

    return summary
