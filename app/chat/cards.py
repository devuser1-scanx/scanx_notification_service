"""Card builders (Google Chat cardsV2 JSON) and the plain-text thread replies.

Style follows the existing "New Appointment Scheduled" / "Image Invoice Sent" cards: a header
with title + subtitle, then lines of **label: value**, then link buttons. Cards are posted
through an incoming webhook, so buttons can only open links.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from app import formatting as fmt

GREEN = "#0f9d58"


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def _lines(pairs: list[tuple[str, str]]) -> dict:
    """One textParagraph of '<b>Label:</b> value' lines. Values must already be escaped."""
    return {"textParagraph": {"text": "<br>".join(f"<b>{label}:</b> {value}" for label, value in pairs)}}


def _link_button(text: str, url: str, filled: bool = False) -> dict:
    button: dict[str, Any] = {"text": text, "onClick": {"openLink": {"url": url}}}
    if filled:
        button["type"] = "FILLED"
    return button


def thread_key(delivery_id: int) -> str:
    """The sonographer card, its reminder and its "marked as sent" reply share this thread."""
    return f"image-delivery-{delivery_id}"


# --- "Send images to patient" (sonographer card) ----------------------------------------


def build_snapshot(
    *,
    appt: dict | None,
    appointment_id: str,
    fallback_email: str | None,
    report_sent: bool,
    report_sent_at: datetime | None,
) -> dict:
    """The facts shown on the sonographer card, stored in image_delivery.card_snapshot (the
    thread replies reuse the patient name and time zone without calling Acuity again)."""
    appt = appt or {}
    tz = appt.get("timezone") or fmt.DEFAULT_TZ
    email = (appt.get("email") or "").strip() or (fallback_email or "").strip() or "Not on file"
    if report_sent:
        report = f"sent {fmt.long_datetime(report_sent_at, tz)}" if report_sent_at else "sent"
    else:
        report = "not sent yet"
    return {
        "patient": fmt.patient_name(appt) if appt else "Unknown",
        "appointment_id": str(appointment_id),
        "appointment_time": fmt.long_datetime(fmt.parse_acuity_datetime(appt.get("datetime")), tz),
        "clinic": appt.get("calendar") or "—",
        "exam": fmt.exam_type(appt.get("type")),
        "email": email,
        "report": report,
        "subtitle": "Images paid. Report sent." if report_sent else "Images paid.",
        "tz": tz,
    }


def sonographer_card(*, delivery_id: int, snapshot: dict, images_sent_url: str) -> list[dict]:
    pairs = [
        ("Patient", _esc(snapshot.get("patient"))),
        ("Appointment ID", _esc(snapshot.get("appointment_id"))),
        ("Date and time", _esc(snapshot.get("appointment_time"))),
        ("Clinic", _esc(snapshot.get("clinic"))),
        ("Exam", _esc(snapshot.get("exam"))),
        ("Email", _esc(snapshot.get("email"))),
        ("Report", _esc(snapshot.get("report"))),
    ]
    return [
        {
            "cardId": f"send-images-{delivery_id}",
            "card": {
                "header": {"title": "Send Images to Patient", "subtitle": snapshot.get("subtitle") or ""},
                "sections": [
                    {"widgets": [_lines(pairs)]},
                    {"widgets": [{"buttonList": {"buttons": [_link_button("Images sent", images_sent_url, filled=True)]}}]},
                ],
            },
        }
    ]


# --- "Image invoice paid" -------------------------------------------------------------------


def invoice_paid_card(*, appt: dict | None, invoice: dict) -> list[dict]:
    appt = appt or {}
    tz = appt.get("timezone") or fmt.DEFAULT_TZ
    pairs = [
        ("Last Name", _esc(appt.get("lastName") or "—")),
        ("First Name", _esc(appt.get("firstName") or "—")),
        ("Patient / Appointment ID", _esc(invoice["appointment_id"])),
        ("Clinic", _esc(appt.get("calendar") or "—")),
        ("Exam Type", _esc(fmt.exam_type(appt.get("type")))),
        ("Appointment", _esc(fmt.short_datetime(fmt.parse_acuity_datetime(appt.get("datetime")), tz))),
        ("Phone", _esc(appt.get("phone") or "—")),
        ("Item", "Ultrasound Exam Images"),
        ("Amount", _esc(fmt.money(invoice.get("amount_cents"), invoice.get("currency")))),
        ("Invoice Sent", _esc(fmt.short_datetime(invoice.get("sent_at"), tz))),
        ("Paid On", _esc(fmt.short_datetime(invoice.get("paid_at"), tz))),
        ("Payment", f'<font color="{GREEN}"><b>Paid</b></font>'),
    ]
    widgets: list[dict] = [_lines(pairs)]
    if invoice.get("hosted_invoice_url"):
        widgets.append({"buttonList": {"buttons": [_link_button("View invoice", invoice["hosted_invoice_url"])]}})
    return [
        {
            "cardId": f"invoice-paid-{invoice['id']}",
            "card": {
                "header": {"title": "Image Invoice Paid", "subtitle": "Find payment details below"},
                "sections": [{"header": "IMAGE INVOICE PAID", "widgets": widgets}],
            },
        }
    ]


# --- Plain-text thread replies -----------------------------------------------------------


def sent_text(*, patient: str, appointment_id: str, when: str) -> str:
    return f"✅ Images marked as sent for *{patient}* (Appt {appointment_id}) on {when}."


def reminder_text(*, patient: str, appointment_id: str, hours: int) -> str:
    return (
        f"⏰ Reminder: images for *{patient}* (Appt {appointment_id}) haven't been marked as sent yet. "
        f"It's been {hours} hours since the request. Please send them and press *Images sent* on the card above."
    )


def failure_alert_text(*, appointment_id: str, event_type: str, error: str) -> str:
    return f"🚨 Image notification failed for appointment {appointment_id} ({event_type}): {error[:300]}"
