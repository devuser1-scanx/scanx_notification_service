"""Integration tests against a real Postgres (TEST_DATABASE_URL): the spec's §10 test plan,
with Chat and Acuity faked."""

from __future__ import annotations

import json
import threading

from fastapi.testclient import TestClient

from app.acuity import AcuityError
from app.handlers.invoice_paid import handle_invoice_paid
from app.handlers.outbox import process_outbox
from app.handlers.reminders import send_reminders
from app.handlers.report_sent import handle_report_sent
from app.main import app
from tests.conftest import add_appointment, add_invoice, make_appt

APPT = "1823748533"


def _command_center_marks_paid(db, stripe_invoice_id="in_test_1", event_id="evt_1"):
    """What the Command Center Stripe webhook does on invoice.paid (it skips rows already paid/void)."""
    return db(
        """
        UPDATE cc_image_invoices
        SET status = 'paid', paid_at = now(), last_stripe_event_id = %s, updated_at = now()
        WHERE stripe_invoice_id = %s AND status NOT IN ('paid', 'void')
        RETURNING id
        """,
        (event_id, stripe_invoice_id),
    )


def _click_images_sent(db, delivery_id, token=None):
    """What the page's script does after the link opens: POST to the same URL."""
    if token is None:
        token = db("SELECT action_token FROM image_delivery WHERE id = %s", (delivery_id,))[0]["action_token"]
    return TestClient(app).post(f"/images/{delivery_id}/sent", params={"t": token})


def _send_report(db, appointment_id=APPT):
    db("UPDATE report_status SET report_sent = true WHERE appointment_id = %s", (appointment_id,))


# --- 1. migrations / triggers ----------------------------------------------------------------------


def test_report_sent_trigger_fires_once(db):
    add_appointment(db, APPT)
    _send_report(db)
    _send_report(db)  # already true: no new event
    rows = db("SELECT event_type, appointment_id, payload FROM notification_outbox")
    assert len(rows) == 1 and rows[0]["event_type"] == "report_sent"
    assert db("SELECT report_sent_at FROM report_status")[0]["report_sent_at"] is not None
    assert rows[0]["payload"]["report_sent_at"] is not None


def test_report_sent_on_insert_fires(db):
    db("INSERT INTO appointment VALUES (%s)", (APPT,))
    db("INSERT INTO report_status (appointment_id, report_sent) VALUES (%s, true)", (APPT,))
    assert len(db("SELECT 1 FROM notification_outbox")) == 1


def test_invoice_paid_trigger_fires_once(db):
    inv = add_invoice(db, APPT)
    db("UPDATE cc_image_invoices SET status = 'paid' WHERE id = %s", (inv,))
    db("UPDATE cc_image_invoices SET status = 'paid', paid_at = now() WHERE id = %s", (inv,))
    rows = db("SELECT event_type, payload FROM notification_outbox")
    assert rows == [{"event_type": "image_invoice_paid", "payload": {"invoice_id": inv}}]


# --- 2/3. case 1: add-on at booking ------------------------------------------------------------------


def test_case1_addon_paid_posts_card_once(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)
    add_appointment(db, APPT)
    _send_report(db)

    assert process_outbox() == {"claimed": 1, "processed": 1, "failed": 0, "gave_up": 0}
    assert len(chat.cards_titled("Send Images to Patient")) == 1
    row = db("SELECT * FROM image_delivery")[0]
    assert row["status"] == "pending" and row["source"] == "booking_addon"
    assert row["gchat_message_name"] == "spaces/TEST/messages/m1"
    assert row["gchat_thread_name"] == "spaces/TEST/threads/t1"
    assert chat.created[0]["thread_key"] is None
    assert row["card_snapshot"]["patient"] == "Test_notify_1 TEST"
    assert len(row["action_token"]) >= 30
    card_json = json.dumps(chat.created[0]["cards_v2"])
    assert f"https://svc.example/images/{row['id']}/sent?t={row['action_token']}" in card_json
    assert db("SELECT processed_at FROM notification_outbox")[0]["processed_at"] is not None

    # handler is idempotent
    assert handle_report_sent(APPT) == "card_exists"
    assert process_outbox()["claimed"] == 0
    assert len(chat.created) == 1


def test_case1_negative_no_addon(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT, addon=False)
    add_appointment(db, APPT)
    _send_report(db)
    assert process_outbox()["processed"] == 1
    assert chat.created == [] and db("SELECT * FROM image_delivery") == []


def test_case1_canceled_or_unpaid(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT, canceled=True)
    assert handle_report_sent(APPT) == "canceled"
    acuity_fake.appointments[APPT] = make_appt(APPT, paid="no")
    assert handle_report_sent(APPT) == "no_images"
    assert chat.created == []


def test_report_sent_after_images_already_sent_does_nothing(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)
    add_appointment(db, APPT, report_sent=True)
    handle_report_sent(APPT)
    delivery_id = db("SELECT id FROM image_delivery")[0]["id"]
    _click_images_sent(db, delivery_id)
    assert handle_report_sent(APPT) == "already_closed"
    assert len(chat.cards_titled("Send Images to Patient")) == 1


# --- 4/5. case 2: invoice paid later --------------------------------------------------------------------


def test_case2_invoice_paid_after_report(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT, addon=False)
    add_appointment(db, APPT, report_sent=True)
    inv = add_invoice(db, APPT)
    assert process_outbox()["processed"] == 1  # the report went out earlier: no images paid yet
    assert chat.created == []

    assert len(_command_center_marks_paid(db)) == 1
    assert _command_center_marks_paid(db, event_id="evt_retry") == []  # Stripe retry
    invoice = db("SELECT * FROM cc_image_invoices")[0]
    assert invoice["status"] == "paid" and invoice["last_stripe_event_id"] == "evt_1"

    process_outbox()
    process_outbox()
    assert len(chat.cards_titled("Image Invoice Paid")) == 1
    assert len(chat.cards_titled("Send Images to Patient")) == 1
    # invoice card first, then the sonographer card
    assert chat.created[0]["cards_v2"][0]["card"]["header"]["title"] == "🧾 Image Invoice Paid"
    row = db("SELECT * FROM image_delivery")[0]
    assert row["source"] == "invoice" and row["image_invoice_id"] == inv
    assert db("SELECT paid_notified_at FROM cc_image_invoices")[0]["paid_notified_at"] is not None


def test_case2_paid_before_report(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT, addon=False, email="")
    add_appointment(db, APPT, report_sent=False)
    add_invoice(db, APPT)
    _command_center_marks_paid(db)
    process_outbox()
    assert len(chat.cards_titled("Image Invoice Paid")) == 1
    assert chat.cards_titled("Send Images to Patient") == []

    _send_report(db)
    process_outbox()
    sono = chat.cards_titled("Send Images to Patient")
    assert len(sono) == 1
    # Acuity has no email, so the invoice email is shown
    assert "invoice@example.com" in json.dumps(sono[0]["cards_v2"])
    assert len(chat.cards_titled("Image Invoice Paid")) == 1


# --- 6. idempotency under concurrency -------------------------------------------------------------------


def test_concurrent_handlers_post_one_sonographer_card(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)  # add-on AND a paid invoice: both paths fire
    add_appointment(db, APPT, report_sent=True)
    inv = add_invoice(db, APPT, status="paid")
    chat.delay = 0.3

    threads = [
        threading.Thread(target=handle_report_sent, args=(APPT,)),
        threading.Thread(target=handle_invoice_paid, args=(APPT, inv)),
        threading.Thread(target=handle_report_sent, args=(APPT,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(chat.cards_titled("Send Images to Patient")) == 1
    assert len(chat.cards_titled("Image Invoice Paid")) == 1
    assert len(db("SELECT 1 FROM image_delivery")) == 1


def test_concurrent_outbox_runs_do_not_double_process(db, chat, acuity_fake):
    for i in range(6):
        appt_id = str(1000 + i)
        acuity_fake.appointments[appt_id] = make_appt(appt_id)
        add_appointment(db, appt_id)
        _send_report(db, appt_id)
    chat.delay = 0.1
    results = []
    threads = [threading.Thread(target=lambda: results.append(process_outbox())) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r["processed"] for r in results) == 6
    assert len(chat.cards_titled("Send Images to Patient")) == 6


# --- 7. "Images sent" link ------------------------------------------------------------------------------------


def _posted_delivery(db, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)
    add_appointment(db, APPT, report_sent=True)
    handle_report_sent(APPT)
    return db("SELECT id FROM image_delivery")[0]["id"]


def test_opening_the_link_alone_records_nothing(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    token = db("SELECT action_token FROM image_delivery")[0]["action_token"]
    page = TestClient(app).get(f"/images/{delivery_id}/sent", params={"t": token})
    assert page.status_code == 200 and "fetch(location.href" in page.text
    assert page.headers["referrer-policy"] == "no-referrer" and page.headers["cache-control"] == "no-store"
    assert db("SELECT status FROM image_delivery")[0]["status"] == "pending"  # a link scanner changes nothing


def test_images_sent_click_counts_once(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)

    resp = _click_images_sent(db, delivery_id)
    assert resp.status_code == 200 and resp.json() == {"status": "recorded"}
    row = db("SELECT * FROM image_delivery")[0]
    assert row["status"] == "sent" and row["sent_at"] is not None and row["sent_by"] is None
    ok_line = chat.created[-1]
    assert ok_line["thread_key"] is None  # in the space itself, not as a reply to the card
    assert ok_line["text"] == "✅ The images for *Test_notify_1 TEST* (Appt 1823748533) are marked as sent."

    for _ in range(2):  # every later click: a ❌ line, nothing changes
        again = _click_images_sent(db, delivery_id)
        assert again.status_code == 200 and again.json() == {"status": "already_recorded"}
    assert chat.texts()[1:] == ["❌ The images for *Test_notify_1 TEST* (Appt 1823748533) are already marked as sent."] * 2
    assert all(m["thread_key"] is None for m in chat.created[1:])
    assert db("SELECT sent_at FROM image_delivery")[0]["sent_at"] == row["sent_at"]


def test_images_sent_bad_links(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    assert _click_images_sent(db, delivery_id, token="wrong").status_code == 404
    assert _click_images_sent(db, delivery_id, token="").status_code == 404
    assert _click_images_sent(db, 999999, token="x").status_code == 404
    assert db("SELECT status FROM image_delivery")[0]["status"] == "pending"
    assert chat.texts() == []


def test_images_sent_chat_failure_can_be_retried(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    chat.fail = True
    assert _click_images_sent(db, delivery_id).status_code == 502
    assert db("SELECT status FROM image_delivery")[0]["status"] == "pending"
    chat.fail = False
    assert _click_images_sent(db, delivery_id).json() == {"status": "recorded"}


def test_double_click_posts_one_message(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    chat.delay = 0.3
    results = []
    threads = [threading.Thread(target=lambda: results.append(_click_images_sent(db, delivery_id).json()["status"]))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["already_recorded", "already_recorded", "recorded"]
    assert [t[0] for t in chat.texts()] == ["✅", "❌", "❌"]  # ✅ always first


# --- 9. reminders -------------------------------------------------------------------------------------------------


def test_reminder_once_after_48h(db, chat, acuity_fake):
    _posted_delivery(db, acuity_fake)
    assert send_reminders()["due"] == 0  # too early

    db("UPDATE image_delivery SET card_posted_at = now() - interval '49 hours'")
    assert send_reminders() == {"due": 1, "sent": 1, "failed": 0}
    reply = chat.created[-1]
    assert reply["thread_key"] is None  # in the space itself, not as a reply to the card
    assert "Test_notify_1 TEST" in reply["text"] and "48 hours" in reply["text"]

    assert send_reminders()["due"] == 0  # one reminder only
    assert db("SELECT reminder_count FROM image_delivery")[0]["reminder_count"] == 1


def test_reminder_retries_after_chat_failure_and_skips_closed(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    db("UPDATE image_delivery SET card_posted_at = now() - interval '49 hours'")
    chat.fail = True
    assert send_reminders() == {"due": 1, "sent": 0, "failed": 1}
    row = db("SELECT reminder_count, last_reminder_at FROM image_delivery")[0]
    assert row == {"reminder_count": 0, "last_reminder_at": None}

    chat.fail = False
    _click_images_sent(db, delivery_id)
    assert send_reminders()["due"] == 0  # sent rows are never reminded


# --- 10. failure path ------------------------------------------------------------------------------------------------


def test_outbox_retries_then_alerts(db, chat, acuity_fake):
    acuity_fake.error = AcuityError("Acuity returned HTTP 401")
    add_appointment(db, APPT)
    _send_report(db)

    for attempt in range(1, 5):
        summary = process_outbox()
        assert summary["failed"] == 1 and summary["gave_up"] == 0, attempt
        row = db("SELECT attempts, processed_at, last_error FROM notification_outbox")[0]
        assert row["attempts"] == attempt and row["processed_at"] is None and "401" in row["last_error"]

    assert process_outbox()["gave_up"] == 1
    row = db("SELECT attempts, processed_at FROM notification_outbox")[0]
    assert row["attempts"] == 5 and row["processed_at"] is not None
    assert len(chat.texts()) == 1 and "Image notification failed for appointment" in chat.texts()[0]
    assert process_outbox()["claimed"] == 0


def test_chat_failure_leaves_no_half_posted_card(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)
    add_appointment(db, APPT)
    _send_report(db)
    chat.fail = True
    assert process_outbox()["failed"] == 1
    assert db("SELECT card_posted_at FROM image_delivery")[0]["card_posted_at"] is None

    chat.fail = False
    assert process_outbox()["processed"] == 1
    assert len(chat.cards_titled("Send Images to Patient")) == 1
    assert db("SELECT card_posted_at FROM image_delivery")[0]["card_posted_at"] is not None


# --- POST /requests/images (Command Center) -------------------------------------------------------------------


def _cc_request(appointment_id, requested_by="Bhavin ScanX"):
    from app.auth import verify_request_caller

    app.dependency_overrides[verify_request_caller] = lambda: None
    try:
        return TestClient(app).post("/requests/images", json={"appointment_id": appointment_id, "requested_by": requested_by})
    finally:
        app.dependency_overrides.clear()


def test_cc_request_posts_card_regardless_of_report_and_payment(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT, addon=False, paid="no")  # no add-on, no invoice, no report

    resp = _cc_request(APPT)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "posted" and body["patient"] == "Test_notify_1 TEST" and body["card_posted_at"]
    row = db("SELECT * FROM image_delivery")[0]
    assert body["delivery_id"] == row["id"]
    assert row["source"] == "manual" and row["requested_by"] == "Bhavin ScanX" and row["status"] == "pending"
    card = chat.cards_titled("Send Images to Patient")[0]["cards_v2"]
    assert card[0]["card"]["header"]["subtitle"] == "Requested by Bhavin ScanX"
    assert "not sent yet" in json.dumps(card)

    again = _cc_request(APPT)
    assert again.status_code == 200 and again.json()["status"] == "already_open"
    assert again.json()["delivery_id"] == row["id"]
    assert len(chat.cards_titled("Send Images to Patient")) == 1

    # The button works the same on a Command Center card
    assert _click_images_sent(db, row["id"]).json() == {"status": "recorded"}


def test_cc_request_after_images_sent_opens_new_card(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)  # automatic card
    _click_images_sent(db, delivery_id)
    resp = _cc_request(APPT)
    assert resp.status_code == 201 and resp.json()["delivery_id"] != delivery_id
    assert len(chat.cards_titled("Send Images to Patient")) == 2


def test_cc_request_reuses_open_automatic_card(db, chat, acuity_fake):
    delivery_id = _posted_delivery(db, acuity_fake)
    resp = _cc_request(APPT)
    assert resp.status_code == 200 and resp.json() == {**resp.json(), "status": "already_open", "delivery_id": delivery_id}
    assert len(chat.cards_titled("Send Images to Patient")) == 1


def test_automatic_event_after_cc_card_posts_nothing_new(db, chat, acuity_fake):
    acuity_fake.appointments[APPT] = make_appt(APPT)
    _cc_request(APPT)
    add_appointment(db, APPT, report_sent=True)
    process_outbox()
    assert len(chat.cards_titled("Send Images to Patient")) == 1


def test_cc_request_errors(db, chat, acuity_fake):
    assert _cc_request("999").status_code == 404
    acuity_fake.appointments["5"] = make_appt("5", canceled=True)
    assert _cc_request("5").status_code == 409

    acuity_fake.appointments["6"] = make_appt("6")
    chat.fail = True
    assert _cc_request("6").status_code == 502
    chat.fail = False
    assert _cc_request("6").status_code == 201  # retry posts the card for the row left open

    acuity_fake.error = AcuityError("down")
    assert _cc_request("7").status_code == 503
    assert len(chat.cards_titled("Send Images to Patient")) == 1
