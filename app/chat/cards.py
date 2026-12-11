"""Card builders (Google Chat cardsV2 JSON) and the plain-text messages.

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
BLUE = "#1a73e8"
MISSING = "N/A"


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def _rows(pairs: list[tuple[str, str]]) -> list[dict]:
    """One textParagraph per '<b>Label:</b> value' row: Chat spaces separate widgets apart, the same
    layout as Command Center's "Image Invoice Sent" card. Values must already be escaped."""
    return [{"textParagraph": {"text": f"<b>{label}:</b> {value}"}} for label, value in pairs]


def _title_section(text: str) -> dict:
    """The blue bold label in its own section under the header, as on "Image Invoice Sent"."""
    return {"widgets": [{"textParagraph": {"text": f'<b><font color="{BLUE}">{text}</font></b>'}}]}


def _link_button(text: str, url: str) -> dict:
    return {"text": text, "onClick": {"openLink": {"url": url}}}


# --- "Send images to patient" (sonographer card) ----------------------------------------


def build_snapshot(
    *,
    appt: dict | None,
    appointment_id: str,
    fallback_email: str | None,
    report_sent: bool,
    report_sent_at: datetime | None,
    source: str = "booking_addon",
    requested_by: str | None = None,
) -> dict:
    """The facts shown on the sonographer card, stored in image_delivery.card_snapshot (the
    messages reuse the patient name and time zone without calling Acuity again)."""
    appt = appt or {}
    tz = appt.get("timezone") or fmt.DEFAULT_TZ
    email = (appt.get("email") or "").strip() or (fallback_email or "").strip() or "Not provided"
    if report_sent:
        report = f"sent {fmt.long_datetime(report_sent_at, tz)}" if report_sent_at else "sent"
    else:
        report = "not sent yet"
    return {
        "patient": fmt.patient_name(appt) if appt else MISSING,
        "appointment_id": str(appointment_id),
        "appointment_time": fmt.long_datetime(fmt.parse_acuity_datetime(appt.get("datetime")), tz),
        "clinic": appt.get("calendar") or MISSING,
        "exam": fmt.exam_type(appt.get("type")),
        "email": email,
        "report": report,
        "subtitle": _subtitle(source=source, requested_by=requested_by, report_sent=report_sent),
        "tz": tz,
    }


def _subtitle(*, source: str, requested_by: str | None, report_sent: bool) -> str:
    if source == "manual":
        # Sent from Command Center, whatever the report or payment status.
        return f"Requested by {requested_by}" if requested_by else "Requested from Command Center"
    return "Images paid. Report sent." if report_sent else "Images paid."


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
    widgets = _rows(pairs) + [{"buttonList": {"buttons": [_link_button("Images sent", images_sent_url)]}}]
    return [
        {
            "cardId": f"send-images-{delivery_id}",
            "card": {
                "header": {"title": "Send Images to Patient", "subtitle": snapshot.get("subtitle") or ""},
                "sections": [_title_section("SEND IMAGES TO PATIENT"), {"widgets": widgets}],
            },
        }
    ]


# --- "Image invoice paid" -------------------------------------------------------------------


def invoice_paid_card(*, appt: dict | None, invoice: dict) -> list[dict]:
    appt = appt or {}
    tz = appt.get("timezone") or fmt.DEFAULT_TZ
    pairs = [
        ("Last Name", _esc(appt.get("lastName") or MISSING)),
        ("First Name", _esc(appt.get("firstName") or MISSING)),
        ("Patient / Appointment ID", _esc(invoice["appointment_id"])),
        ("Clinic", _esc(appt.get("calendar") or MISSING)),
        ("Exam Type", _esc(fmt.exam_type(appt.get("type")))),
        ("Appointment", _esc(fmt.short_datetime(fmt.parse_acuity_datetime(appt.get("datetime")), tz))),
        ("Phone", _esc(appt.get("phone") or MISSING)),
        ("Item", "Ultrasound Exam Images"),
        ("Amount", _esc(fmt.money(invoice.get("amount_cents"), invoice.get("currency")))),
        ("Invoice Sent", _esc(fmt.short_datetime(invoice.get("sent_at"), tz))),
        ("Paid On", _esc(fmt.short_datetime(invoice.get("paid_at"), tz))),
        ("Payment", f'<font color="{GREEN}">Paid</font>'),
    ]
    widgets = _rows(pairs)
    if invoice.get("hosted_invoice_url"):
        widgets.append({"buttonList": {"buttons": [_link_button("View invoice", invoice["hosted_invoice_url"])]}})
    return [
        {
            "cardId": f"invoice-paid-{invoice['id']}",
            "card": {
                "header": {"title": "🧾 Image Invoice Paid", "subtitle": "Find payment details below"},
                "sections": [_title_section("IMAGE INVOICE PAID"), {"widgets": widgets}],
            },
        }
    ]


# --- "Payment received" (on-premise payment, posted in the clinic's own space) ------------------------------


def payment_received_card(*, row: dict, paid_detected_at: datetime | None) -> list[dict]:
    """row: the appointment joined with its clinic (handlers/onsite_payment.py). No buttons."""
    tz = row.get("tz") or fmt.DEFAULT_TZ
    patient = " ".join(p for p in (row.get("first_name"), row.get("last_name")) if p).strip() or MISSING
    pairs = [
        ("Patient", _esc(patient)),
        ("Appointment ID", _esc(row["appointment_id"])),
        ("Appointment", _esc(fmt.short_datetime(row.get("appointment_datetime"), tz))),
        ("Clinic", _esc(row.get("clinic_name") or MISSING)),
        ("Exam", _esc(fmt.exam_type(row.get("appointment_type")))),
        ("Amount paid", _esc(fmt.dollars(row.get("amount_paid")))),
    ]
    paid, price = row.get("amount_paid"), row.get("price_sold")
    if paid is not None and price is not None and paid < price:
        pairs.append(("Balance", _esc(fmt.dollars(price - paid))))
    pairs += [
        ("Paid at", _esc(fmt.short_datetime(paid_detected_at, tz))),
        ("Payment", f'<font color="{GREEN}">Paid</font>'),
    ]
    return [
        {
            "cardId": f"payment-received-{row['appointment_id']}",
            "card": {
                "header": {"title": "Payment Received", "subtitle": "Patient paid at the clinic"},
                "sections": [_title_section("PAYMENT RECEIVED"), {"widgets": _rows(pairs)}],
            },
        }
    ]


# --- Plain-text messages (posted in the space, not as thread replies) -----------------------------------------------------------


# Feedback for the "Images sent" button, worded like the check-in card's
# "✅ The patient is notified..." / "❌ The patient is already notified..." lines.


def sent_text(*, patient: str, appointment_id: str) -> str:
    return f"✅ The images for *{patient}* (Appt {appointment_id}) are marked as sent."


def already_sent_text(*, patient: str, appointment_id: str) -> str:
    return f"❌ The images for *{patient}* (Appt {appointment_id}) are already marked as sent."


def reminder_text(*, patient: str, appointment_id: str, hours: int) -> str:
    return (
        f"⏰ Reminder: the images for *{patient}* (Appt {appointment_id}) haven't been marked as sent yet. "
        f"It's been {hours} hours since the request. Please send them and press *Images sent* "
        f"on that patient's \"Send Images to Patient\" card."
    )


def failure_alert_text(*, appointment_id: str, event_type: str, error: str) -> str:
    what = "Payment notification" if event_type == "onsite_payment" else "Image notification"
    return f"🚨 {what} failed for appointment {appointment_id} ({event_type}): {error[:300]}"
