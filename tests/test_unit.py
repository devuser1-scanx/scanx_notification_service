"""Unit tests: no database, no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import acuity, formatting
from app.chat import cards
from tests.conftest import make_appt

# --- formatting ------------------------------------------------------------------------------


def test_exam_type_strips_optional_addon_text():
    raw = "Abdominal Ultrasound (Complete) + (Optional) Add patient-viewable ultrasound images (+$45)."
    assert formatting.exam_type(raw) == "Abdominal Ultrasound (Complete)"
    assert formatting.exam_type("Thyroid Ultrasound") == "Thyroid Ultrasound"
    assert formatting.exam_type(None) == "N/A"


def test_acuity_datetime_shown_in_clinic_time_zone():
    dt = formatting.parse_acuity_datetime("2026-12-10T14:15:00-0600")
    assert formatting.short_datetime(dt, "America/Chicago") == "12/10/2026 2:15 PM"
    assert formatting.long_datetime(dt, "America/Chicago") == "Dec 10, 2026, 2:15 PM"
    assert formatting.long_datetime(dt, "America/New_York") == "Dec 10, 2026, 3:15 PM"


def test_naive_timestamps_are_read_as_utc():
    naive = datetime(2026, 12, 10, 20, 15)  # report_status.report_sent_at has no time zone
    assert formatting.long_datetime(naive, "America/Chicago") == "Dec 10, 2026, 2:15 PM"
    assert formatting.long_datetime(None, "America/Chicago") == "N/A"


def test_money():
    assert formatting.money(4500, "usd") == "$45.00 USD"
    assert formatting.money(123456, "usd") == "$1,234.56 USD"


# --- Acuity ----------------------------------------------------------------------------------


def test_booked_images_addon_rules():
    assert acuity.booked_images_addon(make_appt("1"))
    assert not acuity.booked_images_addon(make_appt("1", addon=False))
    assert not acuity.booked_images_addon(make_appt("1", paid="no"))
    assert not acuity.booked_images_addon(make_appt("1", canceled=True))
    assert acuity.booked_images_addon(make_appt("1", addonIDs=["6728090"]))  # string IDs too


@respx.mock
def test_get_appointment_handles_object_array_and_404():
    base = "https://acuityscheduling.com/api/v1/appointments"
    respx.get(f"{base}/1").mock(return_value=httpx.Response(200, json={"id": 1, "firstName": "A"}))
    respx.get(f"{base}/2").mock(return_value=httpx.Response(200, json=[{"id": 2}]))
    respx.get(f"{base}/3").mock(return_value=httpx.Response(404, json={"message": "not found"}))
    respx.get(f"{base}/4").mock(return_value=httpx.Response(500, text="oops"))
    assert acuity.get_appointment("1")["firstName"] == "A"
    assert acuity.get_appointment("2")["id"] == 2
    assert acuity.get_appointment("3") is None
    with pytest.raises(acuity.AcuityError):
        acuity.get_appointment("4")


@respx.mock
def test_get_appointment_uses_basic_auth():
    route = respx.get("https://acuityscheduling.com/api/v1/appointments/9").mock(
        return_value=httpx.Response(200, json={"id": 9})
    )
    acuity.get_appointment("9")
    assert route.calls[0].request.headers["authorization"].startswith("Basic ")


# --- cards -----------------------------------------------------------------------------------


def _snapshot(**kw):
    return cards.build_snapshot(
        appt=make_appt("1818852805", **kw),
        appointment_id="1818852805",
        fallback_email="invoice@example.com",
        report_sent=True,
        report_sent_at=datetime(2026, 12, 10, 21, 0, tzinfo=UTC),
    )


def _card_text(cards_v2) -> str:
    return json.dumps(cards_v2)


def test_sonographer_card_has_one_link_button():
    url = "https://svc.example/images/7/sent?t=abc"
    card = cards.sonographer_card(delivery_id=7, snapshot=_snapshot(), images_sent_url=url)
    text = _card_text(card)
    assert card[0]["card"]["header"] == {"title": "🩻 Send Images to Patient", "subtitle": "Images paid. Report sent."}
    title, fields = card[0]["card"]["sections"]
    assert "SEND IMAGES TO PATIENT" in title["widgets"][0]["textParagraph"]["text"]
    # one widget per row (spacing like the "Image Invoice Sent" card), then the button
    rows = [w["textParagraph"]["text"] for w in fields["widgets"][:-1]]
    assert rows[0] == "<b>Patient:</b> Test_notify_1 TEST" and len(rows) == 7
    for expected in ("Test_notify_1 TEST", "1818852805", "Dec 10, 2026, 2:15 PM", "Dallas Location",
                     "Abdominal Ultrasound (Complete)", "patient@example.com", "sent Dec 10, 2026, 3:00 PM"):
        assert expected in text
    buttons = fields["widgets"][-1]["buttonList"]["buttons"]
    assert buttons == [{"text": "Images sent", "onClick": {"openLink": {"url": url}}}]
    # removed on purpose (spec §6.3); Report issue comes later
    assert "Sonographer" not in text and "$45" not in text and "Report issue" not in text


def test_feedback_texts():
    assert cards.sent_text(patient="A B", appointment_id="1") == "✅ The images for *A B* (Appt 1) are marked as sent."
    assert cards.already_sent_text(patient="A B", appointment_id="1") == (
        "❌ The images for *A B* (Appt 1) are already marked as sent."
    )


def test_sonographer_card_email_fallbacks():
    assert _snapshot(email="")["email"] == "invoice@example.com"
    snap = cards.build_snapshot(appt=make_appt("1", email=""), appointment_id="1", fallback_email=None,
                                report_sent=False, report_sent_at=None)
    assert snap["email"] == "Not provided"
    assert snap["report"] == "not sent yet"
    assert snap["subtitle"] == "Images paid."


def test_invoice_paid_card():
    invoice = {"id": 3, "appointment_id": "1823748533", "amount_cents": 4500, "currency": "usd",
               "sent_at": datetime(2026, 12, 9, 18, 0, tzinfo=UTC), "paid_at": datetime(2026, 12, 10, 18, 30, tzinfo=UTC),
               "hosted_invoice_url": "https://invoice.stripe.com/i/abc"}
    card = cards.invoice_paid_card(appt=make_appt("1823748533"), invoice=invoice)
    text = _card_text(card)
    assert card[0]["card"]["header"] == {"title": "🧾 Image Invoice Paid", "subtitle": "Find payment details below"}
    title, fields = card[0]["card"]["sections"]
    assert title["widgets"][0]["textParagraph"]["text"] == '<b><font color="#1a73e8">IMAGE INVOICE PAID</font></b>'
    assert len(fields["widgets"]) == 13  # 12 rows + View invoice
    for expected in ("$45.00 USD", "12/09/2026 12:00 PM", "12/10/2026 12:30 PM", "12/10/2026 2:15 PM",
                     "Ultrasound Exam Images", "Paid", "Dallas Location"):
        assert expected in text
    assert "https://invoice.stripe.com/i/abc" in text


# --- endpoint auth -------------------------------------------------------------------------------


def test_tasks_require_tokens(monkeypatch):
    monkeypatch.setenv("SERVICE_URL", "https://svc.example")
    monkeypatch.setenv("SCHEDULER_SA_EMAIL", "sched@p.iam.gserviceaccount.com")
    from app.main import app

    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.post("/tasks/outbox").status_code == 401
    assert client.post("/tasks/reminders", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401
    assert client.post("/chat/events", json={}).status_code == 404  # no Chat app


def test_tasks_fail_closed_when_auth_not_configured(monkeypatch):
    monkeypatch.delenv("SERVICE_URL", raising=False)
    from app.main import app

    assert TestClient(app).post("/tasks/outbox", headers={"Authorization": "Bearer x"}).status_code == 503


# --- Chat webhook client --------------------------------------------------------------------------


@respx.mock
def test_webhook_client_keeps_key_and_adds_thread():
    from app.chat import client

    route = respx.post("https://chat.googleapis.com/v1/spaces/TEST/messages").mock(
        return_value=httpx.Response(200, json={"name": "spaces/TEST/messages/1", "thread": {"name": "spaces/TEST/threads/x"}})
    )
    msg = client.create_message(text="hi", thread_key="image-delivery-5")
    assert msg["thread"]["name"] == "spaces/TEST/threads/x"
    params = dict(route.calls[0].request.url.params)
    assert params == {"key": "k", "token": "t", "threadKey": "image-delivery-5",
                      "messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}
    assert json.loads(route.calls[0].request.content) == {"text": "hi"}


@respx.mock
def test_webhook_client_raises_on_error():
    from app.chat import client

    respx.post("https://chat.googleapis.com/v1/spaces/TEST/messages").mock(return_value=httpx.Response(400, text="bad"))
    with pytest.raises(client.ChatError):
        client.create_message(text="hi")


# --- configuration -------------------------------------------------------------------------------


def test_db_url_accepts_sqlalchemy_style():
    from app.config import Settings

    url = "postgresql+psycopg://u:p%40ss@/scanx_app?host=/cloudsql/proj:us-central1:inst"  # secrets-scan: ignore (fake)
    expected = "postgresql://u:p%40ss@/scanx_app?host=/cloudsql/proj:us-central1:inst"  # secrets-scan: ignore (fake)
    assert Settings(db_url=url).psycopg_url == expected
    assert Settings(db_url="postgresql://u@h/db").psycopg_url == "postgresql://u@h/db"


# --- POST /requests/images: access control -------------------------------------------------------


def test_request_endpoint_requires_allowed_caller(monkeypatch):
    from app.main import app

    client = TestClient(app)
    body = {"appointment_id": "1823748533"}
    monkeypatch.setenv("REQUEST_CALLER_EMAILS", "")
    assert client.post("/requests/images", json=body, headers={"Authorization": "Bearer x"}).status_code == 503

    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("REQUEST_CALLER_EMAILS", "cc@p.iam.gserviceaccount.com")
    assert client.post("/requests/images", json=body).status_code == 401
    assert client.post("/requests/images", json=body, headers={"Authorization": "Bearer x.y.z"}).status_code == 401


def test_request_endpoint_rejects_caller_not_on_list(monkeypatch):
    from app import auth
    from app.main import app

    monkeypatch.setenv("REQUEST_CALLER_EMAILS", "cc@p.iam.gserviceaccount.com")
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token",
                        lambda *a, **k: {"email": "someone@else.com", "email_verified": True})
    resp = TestClient(app).post("/requests/images", json={"appointment_id": "1"}, headers={"Authorization": "Bearer t"})
    assert resp.status_code == 403


def test_request_endpoint_validates_body(monkeypatch):
    from app.auth import verify_request_caller
    from app.main import app

    app.dependency_overrides[verify_request_caller] = lambda: None
    try:
        client = TestClient(app)
        assert client.post("/requests/images", json={"appointment_id": "abc"}).status_code == 422
        assert client.post("/requests/images", json={}).status_code == 422
        assert client.post("/requests/images", json={"appointment_id": "1", "requested_by": "x" * 101}).status_code == 422
    finally:
        app.dependency_overrides.clear()
