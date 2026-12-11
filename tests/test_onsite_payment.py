"""On-premise payment notification (spec §13): appointment.paid false -> true posts a
"Payment Received" card in the clinic's own space if the appointment is today.

Unit tests need nothing; the DB tests need TEST_DATABASE_URL (see conftest)."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from app import formatting, secret_store
from app.chat import cards
from app.handlers.outbox import process_outbox
from app.secret_store import SecretError

APPT = "1823748533"
DALLAS_URL = "https://chat.googleapis.com/v1/spaces/DALLAS/messages?key=k&token=t"  # secrets-scan: ignore (fake)


# --- helpers -------------------------------------------------------------------------------------------


def make_clinic(db, *, name="Dallas Location", city="Dallas", tz="America/Chicago", secret="GCHAT_WEBHOOK_DALLAS") -> int:
    clinic_id = db("INSERT INTO clinics (name, city, timezone) VALUES (%s, %s, %s) RETURNING id", (name, city, tz))[0]["id"]
    if secret is not None:
        db("UPDATE clinics SET gchat_webhook_secret = %s WHERE id = %s", (secret, clinic_id))
    return clinic_id


def make_unpaid_appointment(
    db,
    clinic_id: int | None,
    *,
    appointment_id: str = APPT,
    when: str = "now()",
    when_params: tuple = (),
    amount_paid: str = "169.00",
    price_sold: str = "169.00",
    canceled: bool = False,
) -> None:
    db(
        f"""
        INSERT INTO appointment (appointment_id, first_name, last_name, appointment_type, price_sold,
                                 amount_paid, paid, canceled, appointment_datetime, clinic_id)
        VALUES (%s, 'Test_notify_1', 'TEST', 'Abdominal Ultrasound (Complete) + (Optional) Add images',
                %s, %s, false, %s, {when}, %s)
        """,  # noqa: S608 - `when` is a fixed SQL expression from these tests
        (appointment_id, price_sold, amount_paid, canceled, *when_params, clinic_id),
    )


def pay_at_clinic(db, appointment_id: str = APPT) -> None:
    """What the appointment sync does when the patient pays: an UPDATE of paid."""
    db("UPDATE appointment SET paid = true WHERE appointment_id = %s", (appointment_id,))


def outbox_row(db) -> dict:
    rows = db("SELECT * FROM notification_outbox WHERE event_type = 'onsite_payment'")
    assert len(rows) == 1
    return rows[0]


def card_text(message: dict) -> str:
    sections = message["cards_v2"][0]["card"]["sections"]
    return "\n".join(w["textParagraph"]["text"] for s in sections for w in s["widgets"] if "textParagraph" in w)


# --- trigger --------------------------------------------------------------------------------------------


def test_trigger_fires_once_on_update_to_paid(db):
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)
    pay_at_clinic(db)  # already paid: no new event
    row = outbox_row(db)
    assert row["appointment_id"] == APPT
    assert Decimal(str(row["payload"]["amount_paid"])) == Decimal("169.00")
    assert row["payload"]["paid_detected_at"]


def test_online_booking_paid_at_insert_does_not_fire(db):
    clinic = make_clinic(db)
    db(
        "INSERT INTO appointment (appointment_id, paid, appointment_datetime, clinic_id) VALUES (%s, true, now(), %s)",
        (APPT, clinic),
    )
    assert db("SELECT * FROM notification_outbox") == []


def test_paid_again_after_unpaid_fires_again(db):
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)
    db("UPDATE appointment SET paid = false WHERE appointment_id = %s", (APPT,))
    pay_at_clinic(db)
    assert len(db("SELECT * FROM notification_outbox WHERE event_type = 'onsite_payment'")) == 2


# --- handler --------------------------------------------------------------------------------------------


def test_paid_today_posts_card_in_clinic_space(db, chat, secrets_fake):
    secrets_fake.values["GCHAT_WEBHOOK_DALLAS"] = DALLAS_URL
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)

    assert process_outbox() == {"claimed": 1, "processed": 1, "failed": 0, "gave_up": 0}

    assert len(chat.created) == 1
    msg = chat.created[0]
    assert msg["webhook_url"] == DALLAS_URL  # the clinic's space, not the images space
    assert msg["thread_key"] == f"onsite-payment-{APPT}"
    header = msg["cards_v2"][0]["card"]["header"]
    assert header == {"title": "Payment Received", "subtitle": "Patient paid at the clinic"}
    text = card_text(msg)
    for expected in ("<b>Patient:</b> Test_notify_1 TEST", f"<b>Appointment ID:</b> {APPT}",
                     "<b>Clinic:</b> Dallas Location", "<b>Exam:</b> Abdominal Ultrasound (Complete)",
                     "<b>Amount paid:</b> $169.00", "Paid</font>"):
        assert expected in text
    assert "Balance" not in text

    row = outbox_row(db)
    assert row["result"] == "notified" and row["processed_at"] is not None and row["last_error"] is None


def test_partial_payment_shows_balance(db, chat, secrets_fake):
    secrets_fake.values["GCHAT_WEBHOOK_DALLAS"] = DALLAS_URL
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic, amount_paid="100.00", price_sold="169.00")
    pay_at_clinic(db)
    process_outbox()
    text = card_text(chat.created[0])
    assert "<b>Amount paid:</b> $100.00" in text and "<b>Balance:</b> $69.00" in text


def test_tomorrow_is_skipped(db, chat, secrets_fake):
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic, when="now() + interval '1 day'")
    pay_at_clinic(db)
    process_outbox()
    assert chat.created == []
    row = outbox_row(db)
    assert row["result"] == "skipped_not_today" and row["processed_at"] is not None


def test_canceled_is_skipped(db, chat, secrets_fake):
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic, canceled=True)
    pay_at_clinic(db)
    process_outbox()
    assert chat.created == []
    assert outbox_row(db)["result"] == "skipped_canceled"


@pytest.mark.parametrize("tz", ["Pacific/Kiritimati", "Pacific/Pago_Pago", "America/Chicago"])
def test_today_is_the_clinic_s_today(db, chat, secrets_fake, tz):
    """11:30 PM clinic time today is still today, and 12:30 AM tomorrow isn't. UTC+14 and UTC-11
    zones mean at least one of them is on a different date than UTC whenever this runs."""
    secrets_fake.values["GCHAT_WEBHOOK_DALLAS"] = DALLAS_URL
    clinic = make_clinic(db, tz=tz)
    local = "(date_trunc('day', now() AT TIME ZONE %s) + %s::interval) AT TIME ZONE %s"
    make_unpaid_appointment(db, clinic, appointment_id="1", when=local, when_params=(tz, "23 hours 30 minutes", tz))
    make_unpaid_appointment(db, clinic, appointment_id="2", when=local, when_params=(tz, "24 hours 30 minutes", tz))
    pay_at_clinic(db, "1")
    pay_at_clinic(db, "2")
    process_outbox()
    results = {r["appointment_id"]: r["result"] for r in db("SELECT appointment_id, result FROM notification_outbox")}
    assert results == {"1": "notified", "2": "skipped_not_today"}


def test_clinic_without_webhook_secret_fails_without_retry(db, chat, secrets_fake):
    clinic = make_clinic(db, secret=None)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)
    assert process_outbox()["failed"] == 1
    row = outbox_row(db)
    assert row["result"] == "failed" and row["processed_at"] is not None and row["attempts"] == 1
    assert row["last_error"] == "clinic has no gchat_webhook_secret"
    assert chat.created == []  # logged, no alert


def test_appointment_without_clinic_fails_without_retry(db, chat, secrets_fake):
    make_unpaid_appointment(db, None)
    pay_at_clinic(db)
    process_outbox()
    row = outbox_row(db)
    assert row["result"] == "failed" and row["last_error"] == "appointment or clinic not found"
    assert process_outbox()["claimed"] == 0


def test_only_gchat_webhook_secrets_are_read(db, chat, secrets_fake):
    secrets_fake.values["DB_URL"] = "postgresql://x"
    clinic = make_clinic(db, secret="DB_URL")
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)
    process_outbox()
    row = outbox_row(db)
    assert row["result"] == "failed" and row["attempts"] == 1 and "Refusing" in row["last_error"]
    assert chat.created == []


def test_secret_manager_outage_is_retried_then_alerts(db, chat, secrets_fake):
    secrets_fake.error = SecretError("Secret Manager request failed: ConnectTimeout")
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)

    for _ in range(4):
        assert process_outbox()["gave_up"] == 0
        assert outbox_row(db)["processed_at"] is None
    assert process_outbox()["gave_up"] == 1

    row = outbox_row(db)
    assert row["result"] == "failed" and row["attempts"] == 5
    assert len(chat.texts()) == 1 and chat.texts()[0].startswith("🚨 Payment notification failed for appointment")
    assert chat.created[0]["webhook_url"] is None  # the alert goes to the images space


def test_chat_failure_is_retried(db, chat, secrets_fake):
    secrets_fake.values["GCHAT_WEBHOOK_DALLAS"] = DALLAS_URL
    clinic = make_clinic(db)
    make_unpaid_appointment(db, clinic)
    pay_at_clinic(db)
    chat.fail = True
    process_outbox()
    assert outbox_row(db)["processed_at"] is None
    chat.fail = False
    db("UPDATE notification_outbox SET claimed_at = NULL")
    process_outbox()
    assert outbox_row(db)["result"] == "notified" and len(chat.created) == 1


def test_other_events_record_their_result(db, chat, acuity_fake):
    from tests.conftest import add_appointment

    add_appointment(db, APPT)
    db("UPDATE report_status SET report_sent = true WHERE appointment_id = %s", (APPT,))
    process_outbox()
    assert db("SELECT result FROM notification_outbox")[0]["result"] == "not_found"  # not in (fake) Acuity


# --- unit: card -----------------------------------------------------------------------------------------


def test_card_formats_values_in_clinic_time_zone():
    row = {
        "appointment_id": APPT, "first_name": "Ann", "last_name": "<Lee>", "appointment_type": None,
        "amount_paid": Decimal("1169.5"), "price_sold": Decimal("1200"), "clinic_name": "Fairview",
        "appointment_datetime": datetime(2026, 12, 11, 20, 15, tzinfo=UTC), "tz": "America/Chicago",
    }
    msg = {"cards_v2": cards.payment_received_card(row=row, paid_detected_at=formatting.parse_iso("2026-12-11T20:40:00+00:00"))}
    text = card_text(msg)
    assert "<b>Patient:</b> Ann &lt;Lee&gt;" in text  # escaped
    assert "<b>Appointment:</b> 12/11/2026 2:15 PM" in text
    assert "<b>Exam:</b> N/A" in text
    assert "<b>Amount paid:</b> $1,169.50" in text and "<b>Balance:</b> $30.50" in text
    assert "<b>Paid at:</b> 12/11/2026 2:40 PM" in text
    assert "buttonList" not in str(msg)  # no buttons


def test_parse_iso_handles_missing_and_bad_values():
    assert formatting.parse_iso(None) is None
    assert formatting.parse_iso("not a date") is None
    assert formatting.dollars(None) == "N/A"


# --- unit: Secret Manager reader --------------------------------------------------------------------------


SM_URL = "https://secretmanager.googleapis.com/v1/projects/proj/secrets/GCHAT_WEBHOOK_DALLAS/versions/latest:access"


@pytest.fixture
def sm(monkeypatch):
    secret_store.clear_cache()
    monkeypatch.setattr(secret_store, "_credentials", lambda: ("tok", "proj"))
    with respx.mock(assert_all_called=False) as mock:
        yield mock
    secret_store.clear_cache()


def _secret_response(value: str) -> httpx.Response:
    return httpx.Response(200, json={"payload": {"data": base64.b64encode(value.encode()).decode()}})


def test_secret_store_reads_and_caches(sm):
    route = sm.get(SM_URL).mock(return_value=_secret_response(DALLAS_URL + "\n"))
    assert secret_store.webhook_url("GCHAT_WEBHOOK_DALLAS") == DALLAS_URL
    assert secret_store.webhook_url("GCHAT_WEBHOOK_DALLAS") == DALLAS_URL
    assert route.call_count == 1
    assert route.calls[0].request.headers["Authorization"] == "Bearer tok"


def test_secret_store_uses_configured_project(sm, monkeypatch):
    monkeypatch.setenv("GCP_PROJECT_ID", "other-proj")
    route = sm.get(SM_URL.replace("/proj/", "/other-proj/")).mock(return_value=_secret_response(DALLAS_URL))
    secret_store.webhook_url("GCHAT_WEBHOOK_DALLAS")
    assert route.called


@pytest.mark.parametrize("name", ["DB_URL", "ACUITY_API_KEY", "GCHAT_WEBHOOK_../x", "", "gchat_webhook_dallas"])
def test_secret_store_refuses_other_secrets(sm, name):
    with pytest.raises(secret_store.InvalidSecretName):
        secret_store.webhook_url(name)
    assert not sm.calls


def test_secret_store_refuses_non_chat_url(sm):
    sm.get(SM_URL).mock(return_value=_secret_response("https://evil.example/collect"))
    with pytest.raises(SecretError, match="does not hold a Google Chat webhook URL"):
        secret_store.webhook_url("GCHAT_WEBHOOK_DALLAS")


def test_secret_store_http_error(sm):
    sm.get(SM_URL).mock(return_value=httpx.Response(404, json={"error": {"code": 404}}))
    with pytest.raises(SecretError, match="HTTP 404"):
        secret_store.webhook_url("GCHAT_WEBHOOK_DALLAS")
