"""Test setup.

Unit tests need nothing. DB tests need TEST_DATABASE_URL pointing at a throwaway database
(it is wiped): e.g. postgresql://postgres@localhost:55432/scanx_test. Without it they are skipped.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = os.environ.get("TEST_DATABASE_URL")

os.environ.setdefault("GCHAT_WEBHOOK_IMAGE_INVOICE_SENT", "https://chat.googleapis.com/v1/spaces/TEST/messages?key=k&token=t")
os.environ.setdefault("SERVICE_URL", "https://svc.example")
os.environ.setdefault("ACUITY_USER_ID", "u")
os.environ.setdefault("ACUITY_API_KEY", "k")
if TEST_DB:
    os.environ["DB_URL"] = TEST_DB

# Never read the developer's .env (it may hold real secrets, e.g. the production DB_URL).
from app.config import Settings  # noqa: E402

Settings.model_config["env_file"] = None


@pytest.fixture(autouse=True)
def _fresh_settings():
    from app.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class FakeChat:
    """Stands in for the Chat webhook: records messages; messages with one thread_key share a thread."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.fail = False
        self.delay = 0.0
        self._lock = threading.Lock()
        self._n = 0

    def create_message(self, *, text=None, cards_v2=None, thread_key=None, webhook_url=None):
        from app.chat.client import ChatError

        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise ChatError("Chat webhook HTTP 500: boom")
        with self._lock:
            self._n += 1
            n = self._n
            self.created.append({"text": text, "cards_v2": cards_v2, "thread_key": thread_key, "webhook_url": webhook_url})
        thread = f"spaces/TEST/threads/{thread_key or f't{n}'}"
        return {"name": f"spaces/TEST/messages/m{n}", "thread": {"name": thread}}

    def cards_titled(self, title: str) -> list[dict]:
        return [m for m in self.created if m["cards_v2"] and m["cards_v2"][0]["card"]["header"]["title"].endswith(title)]

    def texts(self) -> list[str]:
        return [m["text"] for m in self.created if m["text"]]


@pytest.fixture
def chat(monkeypatch) -> FakeChat:
    from app.chat import client

    fake = FakeChat()
    monkeypatch.setattr(client, "create_message", fake.create_message)
    return fake


def make_appt(appointment_id: str, *, addon: bool = True, paid: str = "yes", canceled: bool = False, **extra) -> dict:
    appt = {
        "id": int(appointment_id),
        "firstName": "Test_notify_1",
        "lastName": "TEST",
        "phone": "+15555550100",
        "email": "patient@example.com",
        "datetime": "2026-12-10T14:15:00-0600",
        "paid": paid,
        "amountPaid": "0.00",
        "type": "Abdominal Ultrasound (Complete) + (Optional) Add patient-viewable ultrasound images (+$45).",
        "addonIDs": [6728090] if addon else [],
        "calendar": "Dallas Location",
        "calendarID": 12853377,
        "timezone": "America/Chicago",
        "canceled": canceled,
    }
    appt.update(extra)
    return appt


class FakeAcuity:
    def __init__(self) -> None:
        self.appointments: dict[str, dict] = {}
        self.error: Exception | None = None
        self.calls = 0

    def get_appointment(self, appointment_id: str):
        self.calls += 1
        if self.error:
            raise self.error
        return self.appointments.get(str(appointment_id))


class FakeSecrets:
    """Stands in for Secret Manager: secret name -> clinic webhook URL."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.error: Exception | None = None

    def webhook_url(self, name: str) -> str:
        from app import secret_store

        if not secret_store.SECRET_NAME.match(name or ""):
            raise secret_store.InvalidSecretName(f"Refusing to read secret {name!r}")
        if self.error:
            raise self.error
        if name not in self.values:
            raise secret_store.SecretError(f"Secret {name}: Secret Manager HTTP 404")
        return self.values[name]


@pytest.fixture
def secrets_fake(monkeypatch) -> FakeSecrets:
    from app import secret_store

    fake = FakeSecrets()
    monkeypatch.setattr(secret_store, "webhook_url", fake.webhook_url)
    return fake


@pytest.fixture
def acuity_fake(monkeypatch) -> FakeAcuity:
    from app import acuity

    fake = FakeAcuity()
    monkeypatch.setattr(acuity, "get_appointment", fake.get_appointment)
    return fake


# --- database --------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def _schema():
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg

    migrations = [p.read_text(encoding="utf-8") for p in sorted((ROOT / "migrations").glob("*.sql"))]
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.execute((ROOT / "tests" / "schema_stub.sql").read_text(encoding="utf-8"))
        for _ in range(2):  # every migration must be safe to run twice
            for migration in migrations:
                conn.execute(migration)
    yield


@pytest.fixture
def db(_schema):
    """A clean database for each test; returns a helper to run SQL."""
    import psycopg
    from psycopg.rows import dict_row

    from app.db import close_pool

    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute(
            "TRUNCATE image_delivery, notification_outbox, cc_image_invoices, report_status, appointment, clinics "
            "RESTART IDENTITY CASCADE"
        )

    def sql(query: str, params: tuple = ()) -> list[dict]:
        with psycopg.connect(TEST_DB, autocommit=True, row_factory=dict_row) as c:
            cur = c.execute(query, params)
            return cur.fetchall() if cur.description else []

    yield sql
    close_pool()


def add_appointment(sql, appointment_id: str, *, report_sent: bool = False) -> None:
    sql("INSERT INTO appointment (appointment_id) VALUES (%s)", (appointment_id,))
    sql("INSERT INTO report_status (appointment_id, report_sent) VALUES (%s, %s)", (appointment_id, report_sent))


def add_invoice(sql, appointment_id: str, *, stripe_invoice_id: str = "in_test_1", status: str = "sent") -> int:
    rows = sql(
        """
        INSERT INTO cc_image_invoices (appointment_id, customer_email, stripe_invoice_id, hosted_invoice_url,
                                       amount_cents, currency, status, sent_at)
        VALUES (%s, 'invoice@example.com', %s, 'https://invoice.stripe.com/i/test', 4500, 'usd', %s, now())
        RETURNING id
        """,
        (appointment_id, stripe_invoice_id, status),
    )
    return rows[0]["id"]
