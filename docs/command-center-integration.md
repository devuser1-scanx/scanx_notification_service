# Command Center → "Send Images to Patient" card

Hand-off for wiring the **Send Images to Patient** Google Chat card into the Command Center backend
(`scanx_command_center_BE`). The card is owned by **scanx-notification-service**. Command Center does
**not** build or post the card: it calls one endpoint, and the service does the rest.

---

## 1. What this is for

The notification service already posts this card **automatically** when a patient has paid for
images (Acuity images add-on at booking, or a paid $45 image invoice) **and** their report has been sent.

Staff also need to ask the sonographer to send images **regardless of report or payment status**.
That is what Command Center adds: a staff action (e.g. a button on the patient/appointment
profile, next to "Send Image Invoice") that asks the notification service to post the card for an
appointment.

## 2. What the card looks like

Posted in the ScanX Google Chat space through the same incoming webhook as the "Image Invoice Sent"
card (`GCHAT_WEBHOOK_IMAGE_INVOICE_SENT`), in the same visual style:

```
🩻 Send Images to Patient
Requested by <requested_by>            ← subtitle; automatic cards say "Images paid. Report sent."
──────────────────────────
SEND IMAGES TO PATIENT                 (blue, bold)
──────────────────────────
Patient: Test_notify_1 TEST
Appointment ID: 1823748533
Date and time: Dec 10, 2026, 2:15 PM   (clinic time zone)
Clinic: Dallas Location
Exam: Abdominal Ultrasound (Complete)
Email: Not provided                    (Acuity email → latest image-invoice email → "Not provided")
Report: sent Dec 10, 2026, 6:33 AM     (or "not sent yet")

[ Images sent ]
```

All patient details come from Acuity (looked up by the service), plus `report_status` and
`cc_image_invoices`. Command Center only sends the appointment ID and who asked.

## 3. What the "Images sent" button does

It's a link button (incoming webhooks can only post link buttons), like **Admit patient** on the
check-in card.

1. The button opens `https://scanx-notification-service-794794356928.us-central1.run.app/images/{delivery_id}/sent?t={token}`
   in a new tab. `token` is a random secret stored per card in `image_delivery.action_token`.
2. That page's script immediately `POST`s to the same URL (link scanners don't run scripts, so they
   can't trigger it), then tries to close the tab. If the browser keeps the tab open, it shows
   one line: "Done. The update is in the Chat space; you can close this tab."
3. **First click:** `image_delivery.status` → `sent`, `sent_at` → now, and the service posts in the
   space (not as a thread reply):
   > ✅ The images for **&lt;patient&gt;** (Appt &lt;id&gt;) are marked as sent.
4. **Every later click:** nothing changes; the service posts:
   > ❌ The images for **&lt;patient&gt;** (Appt &lt;id&gt;) are already marked as sent.
5. A double click gives exactly one ✅ (the row is locked while it's posted). If Chat rejects the ✅
   message, nothing is recorded and the tab says to click again.
6. The click is not tied to a person (a link can't identify who opened it): `sent_by` stays NULL.
7. If the card is still pending **48 hours** after it was posted, the service posts one ⏰ reminder in
   the space.

Command Center doesn't need to do anything for the button. It works the same on cards requested
from Command Center and on automatic ones.

## 4. The endpoint Command Center calls

```
POST https://scanx-notification-service-794794356928.us-central1.run.app/requests/images
Authorization: Bearer <Google-signed ID token, see §5>
Content-Type: application/json

{
  "appointment_id": "1823748533",     // required: Acuity appointment ID, digits only, ≤ 64 chars
  "requested_by": "Bhavin ScanX"      // optional, ≤ 100 chars: shown on the card ("Requested by …")
}
```

What the service does:
1. Looks the appointment up in Acuity (name, date/time, clinic, exam, email).
2. If there is already an **open** (pending) card for this appointment, automatic or manual,
   it doesn't post another one and answers `already_open`.
3. Otherwise it creates an `image_delivery` row (`source = 'manual'`, `requested_by`), posts the card,
   and answers `posted`. This works even if images were already marked sent earlier: staff
   are deliberately asking again.
4. No report or payment check. If the appointment has a paid image invoice, the row is linked to it.

### Responses

| HTTP | Body | Meaning / what to show staff |
|---|---|---|
| **201** | `{"status": "posted", "delivery_id": 12, "appointment_id": "1823748533", "patient": "Test_notify_1 TEST", "card_posted_at": "2026-12-10T12:37:05.123456+00:00"}` | "Request sent to the sonographer in Google Chat." |
| **200** | same shape, `"status": "already_open"`, `card_posted_at` = when the open card was posted | "There's already an open request for this patient (posted …)." |
| **404** | `{"detail": "Appointment 999 wasn't found in Acuity."}` | Show `detail` |
| **409** | `{"detail": "Appointment 5 is canceled."}` | Show `detail` |
| **422** | FastAPI validation error | Bad `appointment_id` / `requested_by`: a bug on our side, log it |
| **401 / 403** | `{"detail": ...}` | ID token missing/invalid, or the caller isn't on the service's allowlist: configuration problem, log it |
| **502** | `{"detail": "Google Chat didn't accept the card. Try again."}` | Show `detail`; retrying is safe |
| **503** | `{"detail": "Couldn't reach Acuity. Try again."}` or `"Request auth is not configured"` | Show a retry message; log it |

Retrying is always safe: the service never posts two open cards for one appointment.

Timeouts: the service calls Acuity (≤15 s) and Google Chat (≤20 s). Use a client timeout of
**45 s**.

## 5. Authentication: Google-signed ID token

The service checks the `Authorization: Bearer` token in code:
- it must be a Google-signed **OIDC ID token** with **audience = `https://scanx-notification-service-794794356928.us-central1.run.app`**
  (exact string, no trailing slash, no path);
- its `email` claim must be verified and be one of the service's `REQUEST_CALLER_EMAILS`, which
  will be set to Command Center's Cloud Run runtime service account.

On Cloud Run, get the token from the metadata server. Command Center already uses `httpx`, so no
new dependency is needed. **`format=full` is required**: without it the token has no `email` claim
and the service answers 403.

```python
METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)

def _fetch_id_token(audience: str) -> str:
    resp = httpx.get(
        METADATA_IDENTITY_URL,
        params={"audience": audience, "format": "full"},
        headers={"Metadata-Flavor": "Google"},
        timeout=5.0,
    )
    resp.raise_for_status()
    return resp.text
```

Tokens last 1 hour. Fetching one per request is fine at this volume.

Local development has no metadata server. Either leave the setting empty (feature off), or mint a
token by hand for manual testing (`gcloud auth print-identity-token --impersonate-service-account=<CC SA>
--audiences=<service url> --include-email`) and pass it in.

## 6. Suggested Command Center implementation

Follow the existing patterns (`app/integrations/google_chat_client.py`, `app/services/image_invoices.py`,
`app/api/v1/routes/...`, settings in `app/core/config.py`).

**Setting** (env var, empty = feature off):

```python
notification_service_url: str | None = None   # https://scanx-notification-service-794794356928.us-central1.run.app
```

**Integration client**, e.g. `app/integrations/notification_service_client.py`:

```python
from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import settings

METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)


class ImageRequestError(RuntimeError):
    """Message is safe to show to staff."""


@dataclass
class ImageRequestResult:
    status: str               # "posted" | "already_open"
    delivery_id: int | None
    patient: str | None
    card_posted_at: str | None


def _fetch_id_token(audience: str) -> str:
    resp = httpx.get(
        METADATA_IDENTITY_URL,
        params={"audience": audience, "format": "full"},
        headers={"Metadata-Flavor": "Google"},
        timeout=5.0,
    )
    resp.raise_for_status()
    return resp.text


def request_images_card(appointment_id: str, requested_by: str | None) -> ImageRequestResult:
    base = (settings.notification_service_url or "").rstrip("/")
    if not base:
        raise ImageRequestError("Image requests are not configured.")

    try:
        token = _fetch_id_token(base)
        resp = httpx.post(
            f"{base}/requests/images",
            json={"appointment_id": str(appointment_id), "requested_by": requested_by},
            headers={"Authorization": f"Bearer {token}"},
            timeout=45.0,
        )
    except httpx.HTTPError as exc:
        raise ImageRequestError("Couldn't reach the notification service. Please try again.") from exc

    if resp.status_code in (200, 201):
        data = resp.json()
        return ImageRequestResult(
            status=data["status"],
            delivery_id=data.get("delivery_id"),
            patient=data.get("patient"),
            card_posted_at=data.get("card_posted_at"),
        )
    if resp.status_code in (404, 409, 502, 503):
        raise ImageRequestError(resp.json().get("detail") or "Request failed. Please try again.")
    # 401/403/422/other: configuration or programming error; don't show internals to staff
    raise RuntimeError(f"Notification service returned HTTP {resp.status_code}")
```

**Service + route:** a staff action such as `POST /api/v1/patients/{appointment_id}/image-request`
that:
- checks a permission. Suggestion: a new `patients.image_request`, granted like
  `patients.image_invoice` in migration 0022, i.e. to roles that hold `patients.view`;
- calls `request_images_card(appointment_id, requested_by=<current user's display name>)` through
  `run_in_threadpool` (the client is sync, like the existing Chat client);
- maps `ImageRequestError` to a 4xx with its message, and returns the result to the frontend.

**Frontend:** a button such as "Request images from sonographer" next to "Send Image Invoice".
Show the messages from the table in §4.

**Tests:** mock both HTTP calls with `respx`: the metadata URL (return a dummy token) and
`POST {base}/requests/images` (return each response in §4). No network or Google credentials
needed.

### Showing the status in Command Center (optional, read-only)

Command Center shares the `scanx_app` database, so it can **read** `image_delivery` to show
whether images were sent:

```sql
SELECT id, source, status, requested_by, card_posted_at, sent_at, reminder_count
FROM image_delivery
WHERE appointment_id = :appointment_id
ORDER BY id DESC;
```

| column | values |
|---|---|
| `source` | `booking_addon` (paid add-on at booking), `invoice` (paid image invoice), `manual` (requested from Command Center) |
| `status` | `pending` (card posted, not clicked yet), `sent` (Images sent clicked) |
| `requested_by` | the `requested_by` sent by Command Center (manual only) |
| `card_posted_at`, `sent_at` | timestamptz |

At most one `pending` row per appointment (unique partial index).

## 7. Don'ts

- **Don't build or post the card from Command Center**, and don't reuse the webhook for it.
  The button only works with a row and token created by the service.
- **Don't insert, update or delete `image_delivery` rows.** Reading is fine.
- **Don't put the ID token or the Chat webhook URL in logs.** Both are credentials.

## 8. Rollout checklist

1. **Database** (once, in Cloud Shell on `scanx_app`, if not already applied):
   ```sql
   ALTER TABLE image_delivery ADD COLUMN IF NOT EXISTS requested_by text;
   ALTER TABLE image_delivery DROP CONSTRAINT IF EXISTS image_delivery_source_check;
   ALTER TABLE image_delivery ADD CONSTRAINT image_delivery_source_check
     CHECK (source IN ('booking_addon', 'invoice', 'manual'));
   ```
2. **Find Command Center's runtime service account:**
   ```bash
   gcloud run services describe scanx-command-center-staging --region us-central1 \
     --format='value(spec.template.spec.serviceAccountName)'
   ```
   Empty output means the default compute account `794794356928-compute@developer.gserviceaccount.com`.
3. **Notification service:** set `REQUEST_CALLER_EMAILS` at the top of its `deploy.sh` to that
   email (comma-separate staging and production), then `bash deploy.sh`.
4. **Command Center:** set `NOTIFICATION_SERVICE_URL=https://scanx-notification-service-794794356928.us-central1.run.app`,
   ship the client, route and button, and deploy.
5. **Test:** request images for a test appointment. Expect a 201 and the card in the space; a second
   request answers `already_open`. Click **Images sent**: ✅ in the space; click again: ❌.
