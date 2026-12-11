# scanx_notification_service — Build Spec

> Hand this file to Claude Code. It describes everything needed to build, deploy and test the service end to end: database changes, service code, external integrations, deployment and open decisions.
> Written 2026-12-10 for ScanX (Vishwajeet Muthe). Patient data shown below is sample/test data.

---

## 0. TL;DR for the implementer

Build **one Cloud Run service** named **`scanx_notification_service`** (deployed on Cloud Run as **`scanx-notification-service`**, because Cloud Run names allow only lowercase letters, digits and hyphens; source-deployed with `gcloud run deploy --source .`) that:

1. Picks up "report sent" and "image invoice paid" events written by **Postgres triggers** into an **outbox table** in Cloud SQL (polled every minute by Cloud Scheduler).
2. For each report-sent event, calls **Acuity** to see whether the patient bought the images add-on at booking (add-on ID `6728090` and `paid == "yes"`), or checks whether they paid a **Stripe image invoice** later.
3. Posts **Google Chat cards** to the ScanX GChat space: "Image invoice paid" and "Send images to patient" (the sonographer card, with **Images sent** and **Report issue** buttons).
4. Does **not** handle Stripe itself: the existing Stripe webhook in the Command Center (set up with the $45 image invoice button) already marks `cc_image_invoices.status = 'paid'`. A trigger on that table feeds this service.
5. Receives **Google Chat interaction events** (button clicks, a slash command for manual requests by admins).
6. Sends a **reminder reply in the card's thread** if the sonographer hasn't pressed **Images sent** within **48 hours**.

7. **Feature 2 — on-premise payment notification (§13):** when a patient pays at the clinic (`appointment.paid` flips to true), post a "Payment received" card in **that clinic's** GChat space, only if the appointment is today in the clinic's time zone.

Keep it simple. The team explicitly does **not** want queues, CDNs, push/email workers or extra infrastructure. Postgres + one Cloud Run service + Cloud Scheduler + Google Chat + Stripe + Acuity is the whole system.

Default language: **Node.js 20 + TypeScript** (Express, `pg`, `google-auth-library`, `googleapis` or plain `fetch`). If the target repo already uses another language, follow the repo.

---

## 1. Business context

ScanX runs ultrasound clinics. Patients book in **Acuity Scheduling**. Reports are finalised and sent to patients; that part already works and is out of scope.

Patients can also get **patient-viewable ultrasound images** for **$45**. Images can only be sent by the **sonographer**. This service makes sure the right person is told, at the right moment, to send the images, and tracks that it happened.

### 1.1 The cases

| Case | Trigger | What happens |
|---|---|---|
| **1. Opted in at booking** | Report is marked as sent (`report_status.report_sent` → true) | Service fetches the appointment from Acuity. If `addonIDs` contains `6728090` **and** `paid == "yes"` **and** `canceled == false` → post the **sonographer card**. Otherwise do nothing (unless a paid image invoice exists, see case 2). |
| **2. Asks later** | Staff press the existing button that emails a $45 Stripe invoice (already built; it writes a row in `cc_image_invoices` and posts the existing "Image Invoice Sent" card). Patient pays. | the existing Command Center Stripe webhook marks the invoice **paid** → trigger writes an outbox event → service posts the **"Image invoice paid"** card, then (if the report has already been sent) the **sonographer card**. If the report hasn't been sent yet, the sonographer card goes out when the report-sent event arrives. |
| **3. Manual trigger** | The client or Teresa (admins) run a slash command in GChat | Service checks they're on the admin allowlist, looks up the appointment, and posts the **sonographer card**. |
| **Reminder** | 48 hours after the sonographer card was posted, still `pending` | Service replies **in the same card's thread** reminding the sonographer. |

### 1.2 The sonographer card buttons

- **Images sent** — only a sonographer may press it. Marks the delivery as sent (who/when), updates the card to show "Images sent by X at Y" and removes the buttons. Stops reminders.
- **Report issue** — opens a dialog asking for a reason, records it, posts the reason in the card's thread mentioning the admins, updates the card. Stops reminders.

---

## 2. Existing systems (already in place)

### 2.1 Cloud SQL (PostgreSQL), database `scanx_app`

**`appointment`** — existing; primary key `appointment_id` (varchar). Holds appointments synced from Acuity.

**`report_status`** — created on 2026-12-09:

```sql
CREATE TABLE report_status (
    appointment_id VARCHAR(50) PRIMARY KEY
        REFERENCES appointment(appointment_id),
    report_sent    BOOLEAN DEFAULT FALSE,
    report_sent_at TIMESTAMP          -- consider changing to TIMESTAMPTZ (see §11)
);
```

**`cc_image_invoices`** — existing; one row per $45 image invoice emailed via the staff button. Current columns (from a `SELECT *` on 2026-12-10):

| column | notes |
|---|---|
| `id` | PK (check type: likely `serial`/`integer` or `bigserial`) |
| `appointment_id` | Acuity appointment ID |
| `customer_email` | patient email the invoice went to |
| `stripe_customer_id` | `cus_…` |
| `stripe_invoice_id` | `in_…` |
| `hosted_invoice_url` | Stripe hosted invoice link (used for "View invoice" button) |
| `amount_cents` | `4500` |
| `currency` | `usd` |
| `status` | `sent` / `paid` (today almost always `sent` because nothing reports payment back) |
| `error_message` | |
| `sent_by_user_id` | |
| `sent_at` | timestamptz |
| `paid_at` | timestamptz |
| `last_stripe_event_id` | `evt_…` |
| `created_at`, `updated_at` | timestamptz |

> The existing Command Center webhook is what set `status = paid` on test row `1819320527`. Requirement for the trigger: it must change the `status` column to exactly `'paid'` (lowercase) via an UPDATE.

### 2.2 Acuity Scheduling API

- Endpoint: `GET https://acuityscheduling.com/api/v1/appointments/{appointment_id}`
- Auth: **HTTP Basic**, username = `ACUITY_USER_ID`, password = `ACUITY_API_KEY` (both stored in **Secret Manager** under exactly those names).
- Fields the service uses from the response (sample below):

| field | use |
|---|---|
| `id` | appointment ID |
| `firstName`, `lastName` | patient name on cards |
| `email`, `phone` | shown on cards (email can be empty) |
| `datetime` (ISO with offset), `date`, `time`, `timezone` | appointment date/time, display in clinic time zone |
| `type` | exam type; strip everything from `" + (Optional)"` onwards for display |
| `addonIDs` | **contains `6728090` ⇒ patient opted for images** |
| `paid` | string `"yes"`/`"no"` ⇒ paid at booking (string, not boolean) |
| `amountPaid` | informational only (test bookings show `"0.00"` with `paid: "yes"`; see §11) |
| `canceled` | skip if `true` |
| `calendar`, `calendarID` | clinic / location (e.g. "Dallas Location") |
| `scheduledBy` | informational |

Trimmed sample response:

```json
{
  "id": 1823748533,
  "firstName": "Test_notify_1",
  "lastName": "TEST",
  "phone": "+916355325189",
  "email": "",
  "date": "December 10, 2026",
  "time": "2:15pm",
  "datetime": "2026-12-10T14:15:00-0600",
  "price": "169.00",
  "paid": "yes",
  "amountPaid": "0.00",
  "type": "Abdominal Ultrasound (Complete) + (Optional) Add patient-viewable ultrasound images for your personal records (+$45). I acknowledge and accept the terms as outlined at: ...",
  "appointmentTypeID": 84883473,
  "addonIDs": [6728090],
  "category": "Abdominal",
  "calendar": "Dallas Location",
  "calendarID": 12853377,
  "timezone": "America/Chicago",
  "canceled": false,
  "scheduledBy": "devuser1scanx@gmail.com"
}
```

(The full response also contains `forms`, `formsText`, `confirmationPage`, etc. Not needed.)

Note: some endpoints return an array; the single-appointment endpoint returns one object. Handle both defensively (take `[0]` if an array comes back).

### 2.3 Stripe

- Image invoices are created and emailed by an existing staff button, which writes `cc_image_invoices`.
- Payment status: the **existing Stripe webhook in the Command Center** (configured with the $45 image invoice button) updates `cc_image_invoices` (`status = 'paid'`, `paid_at`, `last_stripe_event_id`). This service does **not** add its own Stripe webhook; it reacts to that update through the trigger in §4.3.

### 2.4 Google Chat

- Existing cards ("New Appointment Scheduled", "Image Invoice Sent") are posted via **incoming webhooks**. Incoming webhooks can only show **link buttons** (open a URL). They **cannot** receive button clicks or slash commands.
- The **Images sent / Report issue** buttons, the **Report issue dialog** and the **admin slash command** therefore need a **Google Chat app** (HTTP endpoint) — this service is that endpoint. The Chat app must be added to the ScanX GChat space.
- The existing "Image Invoice Sent" card stays as is (posted by the existing flow). This service posts the new cards.

---

## 3. Architecture

```mermaid
flowchart LR
  subgraph CloudSQL["Cloud SQL — scanx_app"]
    RS[report_status] -- trigger --> OB[(notification_outbox)]
    INV[cc_image_invoices] -- trigger on status=paid --> OB
    DEL[(image_delivery)]
  end

  SCH1[Cloud Scheduler\nevery 1 min] --> T1["/tasks/outbox"]
  SCH2[Cloud Scheduler\nhourly] --> T2["/tasks/reminders"]
  STRIPE[Stripe] -- invoice.paid --> CC[Command Center webhook\nexisting]
  CC --> INV
  CHAT[Google Chat app] -- clicks, slash command, dialogs --> CE["/chat/events"]

  subgraph Run["Cloud Run service: scanx-notification-service"]
    T1
    T2
    CE
  end

  T1 --> ACUITY[Acuity API]
  T1 --> OB
  T1 --> DEL
  T2 --> DEL
  CE --> DEL
  T1 & T2 & CE --> GCHAT[GChat space]
```

### 3.1 Why a Cloud Run **service**, not a job

- Google Chat interaction events (button clicks, dialogs, slash command) need an always-reachable HTTPS endpoint that answers within seconds. A Cloud Run **job** cannot receive requests.
- Scheduled work (outbox polling, reminders) is triggered by **Cloud Scheduler calling the service's `/tasks/*` endpoints**, so everything lives in one deployable.

### 3.2 Why an outbox table instead of `pg_notify`

An earlier draft used `pg_notify` + a `LISTEN` loop. On Cloud Run that's unreliable: instances scale to zero and CPU is throttled outside requests, and any `NOTIFY` that fires while nobody is listening is lost forever. The outbox pattern fixes this:

- Triggers `INSERT` a row into `notification_outbox` in the same transaction as the change.
- Every minute, Cloud Scheduler calls `/tasks/outbox`; the service claims pending rows with `FOR UPDATE SKIP LOCKED`, processes them, marks them processed.
- Nothing is lost, the service can scale to zero, worst-case latency ≈ 1 minute.

---

## 4. Database migrations

Run in this order. All statements are idempotent-ish where reasonable; if the `pg_notify` versions of the trigger functions from 2026-12-09 were already created, `CREATE OR REPLACE FUNCTION` below replaces their bodies and the existing triggers keep working.

Put these in `migrations/001_image_notifications.sql` in the repo.

### 4.1 Outbox table

```sql
CREATE TABLE IF NOT EXISTS notification_outbox (
  id             bigserial PRIMARY KEY,
  event_type     text NOT NULL CHECK (event_type IN ('report_sent', 'image_invoice_paid', 'onsite_payment')),
  appointment_id varchar(50) NOT NULL,
  payload        jsonb NOT NULL DEFAULT '{}'::jsonb,
  attempts       int NOT NULL DEFAULT 0,
  last_error     text,
  result         text,          -- notified | skipped_not_today | skipped_canceled | failed (used by onsite_payment)
  created_at     timestamptz NOT NULL DEFAULT now(),
  processed_at   timestamptz
);

CREATE INDEX IF NOT EXISTS notification_outbox_pending
  ON notification_outbox (id) WHERE processed_at IS NULL;
```

### 4.2 `report_status` triggers

```sql
-- Fill report_sent_at automatically when report_sent becomes true
CREATE OR REPLACE FUNCTION set_report_sent_at()
RETURNS trigger AS $$
BEGIN
  IF NEW.report_sent IS TRUE
     AND (TG_OP = 'INSERT' OR OLD.report_sent IS DISTINCT FROM TRUE) THEN
    NEW.report_sent_at := COALESCE(NEW.report_sent_at, now());
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_report_status_set_sent_at ON report_status;
CREATE TRIGGER trg_report_status_set_sent_at
BEFORE INSERT OR UPDATE OF report_sent ON report_status
FOR EACH ROW EXECUTE FUNCTION set_report_sent_at();

-- Write an outbox event only when report_sent flips to true
CREATE OR REPLACE FUNCTION notify_report_sent()
RETURNS trigger AS $$
BEGIN
  IF NEW.report_sent IS TRUE
     AND (TG_OP = 'INSERT' OR OLD.report_sent IS DISTINCT FROM TRUE) THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('report_sent', NEW.appointment_id,
            json_build_object('report_sent_at', NEW.report_sent_at)::jsonb);
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_report_status_notify ON report_status;
CREATE TRIGGER trg_report_status_notify
AFTER INSERT OR UPDATE OF report_sent ON report_status
FOR EACH ROW EXECUTE FUNCTION notify_report_sent();
```

### 4.3 `cc_image_invoices` additions + trigger

```sql
ALTER TABLE cc_image_invoices
  ADD COLUMN IF NOT EXISTS paid_notified_at timestamptz;   -- set once the "invoice paid" card is posted

-- optional: one row per Stripe invoice (protects against duplicates)
CREATE UNIQUE INDEX IF NOT EXISTS cc_image_invoices_stripe_invoice_id_key
  ON cc_image_invoices (stripe_invoice_id);

CREATE OR REPLACE FUNCTION notify_image_invoice_paid()
RETURNS trigger AS $$
BEGIN
  IF NEW.status = 'paid' AND OLD.status IS DISTINCT FROM 'paid' THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('image_invoice_paid', NEW.appointment_id,
            json_build_object('invoice_id', NEW.id)::jsonb);
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_cc_image_invoices_paid ON cc_image_invoices;
CREATE TRIGGER trg_cc_image_invoices_paid
AFTER UPDATE OF status ON cc_image_invoices
FOR EACH ROW EXECUTE FUNCTION notify_image_invoice_paid();
```

> If `cc_image_invoices.appointment_id` is not `varchar`, cast it: `NEW.appointment_id::varchar`.
> Before creating the unique index, check for duplicate `stripe_invoice_id` values: `SELECT stripe_invoice_id, count(*) FROM cc_image_invoices GROUP BY 1 HAVING count(*) > 1;`

### 4.4 `image_delivery` — tracks who the images were sent to

```sql
CREATE TABLE IF NOT EXISTS image_delivery (
  id                   bigserial PRIMARY KEY,
  appointment_id       varchar(50) NOT NULL REFERENCES appointment(appointment_id),
  source               text NOT NULL CHECK (source IN ('booking_addon', 'invoice', 'manual')),
  image_invoice_id     bigint REFERENCES cc_image_invoices(id),   -- match the actual type of cc_image_invoices.id
  status               text NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'sent', 'issue')),
  requested_by         text NOT NULL DEFAULT 'system',            -- 'system' or admin email
  assigned_sonographer text,                                       -- email, if known (see §11)

  -- Google Chat references
  gchat_message_name   text,          -- spaces/XXX/messages/YYY, used to update the card
  gchat_thread_name    text,          -- spaces/XXX/threads/ZZZ, used to reply (reminders, issues)
  card_posted_at       timestamptz,

  -- outcome
  sent_by              text,          -- sonographer email who pressed "Images sent"
  sent_at              timestamptz,
  issue_reason         text,
  issue_reported_by    text,
  issue_reported_at    timestamptz,

  -- reminders
  reminder_count       int NOT NULL DEFAULT 0,
  last_reminder_at     timestamptz,

  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);

-- At most one open request per appointment (prevents duplicate cards)
CREATE UNIQUE INDEX IF NOT EXISTS image_delivery_one_pending
  ON image_delivery (appointment_id) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS image_delivery_reminder_due
  ON image_delivery (card_posted_at) WHERE status = 'pending';
```

### 4.5 Quick SQL tests

```sql
-- Case 1 simulation
UPDATE report_status SET report_sent = true WHERE appointment_id = '<test appointment id>';
SELECT * FROM notification_outbox ORDER BY id DESC LIMIT 5;

-- Case 2 simulation (normally done by the Command Center Stripe webhook)
UPDATE cc_image_invoices SET status = 'paid', paid_at = now() WHERE stripe_invoice_id = '<in_...>';
SELECT * FROM notification_outbox ORDER BY id DESC LIMIT 5;
```

---

## 5. Service design

### 5.1 Project layout (suggested)

```
scanx_notification_service/          # repo folder; Cloud Run name: scanx-notification-service
  package.json            # "start": "node dist/index.js", "gcp-build": "npm run build", "build": "tsc"
  tsconfig.json
  migrations/001_image_notifications.sql
  src/
    index.ts              # Express app, routes
    config.ts             # env + secrets
    db.ts                 # pg Pool over Cloud SQL unix socket
    auth.ts               # verify Cloud Scheduler OIDC + Google Chat bearer tokens
    acuity.ts             # getAppointment(id), wantsImages(appt)
    chat/
      client.ts           # createMessage, updateMessage, replyInThread (Chat API, app auth)
      cards.ts            # card builders (cardsV2 JSON)
      events.ts           # handle CARD_CLICKED, slash command, dialog submit
    handlers/
      outbox.ts           # processOutbox()
      reportSent.ts
      invoicePaid.ts
      reminders.ts
    delivery.ts           # create/claim/update image_delivery rows
    log.ts                # structured JSON logs for Cloud Logging
  test/
```

### 5.2 Endpoints

| Method + path | Caller | Auth | Purpose |
|---|---|---|---|
| `POST /tasks/outbox` | Cloud Scheduler, every minute | OIDC token, audience = service URL, email = `SCHEDULER_SA_EMAIL` | Process pending outbox events |
| `POST /tasks/reminders` | Cloud Scheduler, hourly | same | Send 48-hour reminders |
| `POST /chat/events` | Google Chat | Google-signed bearer token (see §7.1) | Button clicks, dialogs, slash command |
| `GET /healthz` | anyone | none | Liveness |

The service must be deployed with `--allow-unauthenticated` because Google Chat calls it from outside; every non-health endpoint verifies its caller in code.

### 5.3 `/tasks/outbox` — processing loop

```sql
-- Claim up to 20 events atomically
UPDATE notification_outbox
SET attempts = attempts + 1
WHERE id IN (
  SELECT id FROM notification_outbox
  WHERE processed_at IS NULL AND attempts < 5
  ORDER BY id
  FOR UPDATE SKIP LOCKED
  LIMIT 20
)
RETURNING id, event_type, appointment_id, payload, attempts;
```

For each claimed row:
- dispatch by `event_type` to `handleReportSent` / `handleInvoicePaid` / `handleOnsitePayment` (§13);
- success → `UPDATE notification_outbox SET processed_at = now(), last_error = NULL WHERE id = $1`;
- failure → `UPDATE notification_outbox SET last_error = $2 WHERE id = $1` (it will be retried next minute);
- when `attempts` reaches 5 and it still fails → post a short alert card in the GChat space ("Image notification failed for appointment X: <error>") and set `processed_at = now()` so it stops retrying.

Handlers must be **idempotent**: running one twice must not post a second card.

### 5.4 `handleReportSent(appointment_id)`

1. `appt = acuity.getAppointment(appointment_id)`. If `appt.canceled` → done.
2. Decide whether images are due:
   - `bookedAddon = appt.addonIDs?.includes(IMAGES_ADDON_ID) && appt.paid === 'yes'` → source `booking_addon`;
   - else `paidInvoice = SELECT id FROM cc_image_invoices WHERE appointment_id = $1 AND status = 'paid' ORDER BY paid_at DESC LIMIT 1` → source `invoice` (covers "patient paid the invoice before the report went out");
   - neither → done (report only).
3. If an `image_delivery` row for this appointment already has `status = 'sent'` → done (don't re-request).
4. `ensurePendingDelivery(appointment_id, source, image_invoice_id)` (see §5.7) → returns the delivery row.
5. If `delivery.card_posted_at IS NULL` → post the **sonographer card** (§6.3), then `UPDATE image_delivery SET gchat_message_name, gchat_thread_name, card_posted_at = now(), updated_at = now()`.

### 5.5 `handleInvoicePaid(appointment_id, invoice_id)`

1. Load the invoice row. If `paid_notified_at IS NULL`:
   - fetch `appt` from Acuity (for name, clinic, exam, phone);
   - post the **"Image invoice paid"** card (§6.2);
   - `UPDATE cc_image_invoices SET paid_notified_at = now() WHERE id = $1 AND paid_notified_at IS NULL`.
2. Check `SELECT report_sent FROM report_status WHERE appointment_id = $1`.
   - If `true` → same as steps 3–5 of §5.4 with source `invoice` and `image_invoice_id = invoice_id`.
   - If not sent yet → done; `handleReportSent` will pick it up when the report goes out.

### 5.6 `/tasks/reminders`

```sql
UPDATE image_delivery
SET reminder_count   = reminder_count + 1,
    last_reminder_at = now(),
    updated_at       = now()
WHERE status = 'pending'
  AND card_posted_at <= now() - make_interval(hours => $1)   -- $1 = REMINDER_HOURS (48)
  AND last_reminder_at IS NULL                                -- one reminder only (see §11)
RETURNING id, appointment_id, gchat_thread_name, assigned_sonographer;
```

For each row: reply in `gchat_thread_name` with the **reminder message** (§6.4). If the reply fails, reset `last_reminder_at = NULL, reminder_count = reminder_count - 1` so the next run retries.

`status = 'sent'` or `'issue'` rows are never reminded.

### 5.7 `ensurePendingDelivery`

```sql
INSERT INTO image_delivery (appointment_id, source, image_invoice_id, requested_by, assigned_sonographer)
VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (appointment_id) WHERE status = 'pending' DO NOTHING
RETURNING *;
-- if nothing returned:
SELECT * FROM image_delivery WHERE appointment_id = $1 AND status = 'pending';
```

### 5.8 Stripe payments (no endpoint here)

Handled by the existing Command Center Stripe webhook, which updates `cc_image_invoices`. When it sets `status` to `'paid'`, the trigger in §4.3 writes an `image_invoice_paid` outbox row, and `/tasks/outbox` handles it (§5.5). Nothing Stripe-specific lives in this service.

### 5.9 `/chat/events`

Verify the bearer token first (§7.1). Then route by event:

**Button: Images sent** (`action function = "images_sent"`, parameter `delivery_id`)
1. Clicker email = `event.user.email`.
2. Authorise: clicker must be the `assigned_sonographer` if set, otherwise in `SONOGRAPHER_EMAILS`. Admins (`ADMIN_EMAILS`) may also mark sent if `ADMINS_CAN_MARK_SENT=true`. If not allowed → respond with a private message: "Only the sonographer can mark images as sent."
3. `UPDATE image_delivery SET status='sent', sent_by=$email, sent_at=now(), updated_at=now() WHERE id=$1 AND status='pending' RETURNING *`. If 0 rows → already handled; respond by refreshing the card from DB state.
4. Respond with `UPDATE_MESSAGE` replacing the card with the "done" version (§6.3, done state).

**Button: Report issue** (`action function = "report_issue"`, parameter `delivery_id`)
1. Same authorisation as above (sonographers; admins allowed).
2. Respond with a **dialog** containing a multi-line text input "What's the issue?" and a Submit button (`action function = "submit_issue"`).

**Dialog submit: submit_issue**
1. `UPDATE image_delivery SET status='issue', issue_reason=$reason, issue_reported_by=$email, issue_reported_at=now(), updated_at=now() WHERE id=$1 AND status='pending'`.
2. Reply in the card's thread: "Issue reported by <sonographer> for <patient> (Appt <id>): <reason>" and @mention the admins.
3. Close the dialog and update the card to the "issue reported" state.

**Slash command: `/request-images`** (manual trigger, case 3)
1. Authorise: `event.user.email` must be in `ADMIN_EMAILS` (the client and Teresa). Otherwise respond privately: "Only admins can request images."
2. Open a dialog: input "Appointment ID", Submit (`action function = "submit_manual_request"`).
3. On submit: validate the ID, `getAppointment` from Acuity (404 or canceled → show error in the dialog), optionally check payment if `REQUIRE_PAYMENT_FOR_MANUAL=true` (booking add-on paid **or** a paid `cc_image_invoices` row), then `ensurePendingDelivery(id, 'manual', invoiceIdOrNull, adminEmail, sonographer)`. If a pending one already exists → tell the admin "A request is already open for this appointment" with a link to it. Otherwise post the sonographer card, store message/thread names, confirm privately to the admin.

> Google Chat has two interaction event formats (classic Chat app events vs Chat apps built as Google Workspace add-ons). Configure the app as a classic **Chat app with an HTTP endpoint** and check the current Google Chat API docs for the exact event and response shapes (`actionResponse.type`: `NEW_MESSAGE`, `UPDATE_MESSAGE`, `DIALOG`; `dialogAction`; private messages via `privateMessageViewer`).

---

## 6. Google Chat cards (cardsV2)

All cards post to `GCHAT_SPACE` (e.g. `spaces/AAAA…`). Keep the visual style consistent with the existing "New Appointment Scheduled" and "Image Invoice Sent" cards: header with title + subtitle, then a list of **bold label: value** lines, then buttons.

Exam type display: take `appt.type` up to `" + (Optional)"` (trim). Dates: show in the appointment's `timezone` (e.g. `America/Chicago`), format like `12/10/2026 2:15 PM`.

### 6.1 "Image invoice sent" (existing — do NOT rebuild)

Already posted by the existing staff-button flow. Reference fields: Last Name, First Name, Patient / Appointment ID, Clinic, Exam Type, Appointment, Phone, Invoice Emailed To, Item ("Ultrasound Exam Images"), Amount ("$45.00 USD"), Due Date, Invoice Sent, Sent By, Payment ("Awaiting payment", red), button "View invoice" → `hosted_invoice_url`.

### 6.2 "Image invoice paid" (new)

- Header: `Image Invoice Paid` / subtitle `Find payment details below`
- Section title: `IMAGE INVOICE PAID`
- Lines: Last Name, First Name, Patient / Appointment ID, Clinic, Exam Type, Appointment (date/time), Phone, Item (`Ultrasound Exam Images`), Amount (`$45.00 USD` from `amount_cents`/`currency`), Invoice Sent (`sent_at`), Paid On (`paid_at`), **Payment: Paid** (green)
- Button: `View invoice` → `hosted_invoice_url` (link button)

### 6.3 "Send images to patient" — the sonographer card (new)

Pending state:
- Header: `Send Images to Patient` / subtitle `Images paid. Report sent.`
- Lines:
  - **Patient:** First Last
  - **Appointment ID:** 1818852805
  - **Date and time:** Dec 3, 2026, 3:45 PM
  - **Clinic:** Dallas Location
  - **Exam:** Abdominal Veins Ultrasound
  - **Email:** patient email (from Acuity; fall back to `cc_image_invoices.customer_email`; "Not on file" if empty)
  - **Report:** sent <report_sent_at>
  - (if `assigned_sonographer`) @mention the sonographer in the message text above the card
- Buttons (action buttons, parameter `delivery_id`):
  - `Images sent` (filled/primary) → `images_sent`
  - `Report issue` (outlined) → `report_issue`

Done state (after Images sent): same lines + **Status: Images sent by <email> on <time>**, no buttons.
Issue state: same lines + **Status: Issue reported by <email>: <reason>**, no buttons.

Removed on purpose (per Vishwajeet): no "Images: paid, $45" line, no "Sonographer" line, no "Patient email: on file" line — the email itself is shown instead.

### 6.4 Reminder (reply in the sonographer card's thread)

Plain text reply (no card needed):

> ⏰ Reminder: images for **<Patient name>** (Appt <id>) haven't been marked as sent yet — it's been 48 hours since the request. <@sonographer if known> please send them and press **Images sent** on the card above.

Post with `thread.name = gchat_thread_name` and `messageReplyOption = REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`.

### 6.5 Issue reply (in thread)

> ⚠️ Issue reported by <sonographer> for **<Patient>** (Appt <id>): "<reason>". <@admin1> <@admin2>

---

## 7. Auth & security

### 7.1 Google Chat requests → `/chat/events`

Google Chat sends `Authorization: Bearer <JWT>`. Verify it with `google-auth-library` according to how the Chat app's "Authentication audience" is configured in the Chat API settings (either the **HTTP endpoint URL** or the **project number**). Reject anything that doesn't verify. See Google's "Verify requests from Google Chat" docs.

### 7.2 Cloud Scheduler → `/tasks/*`

Scheduler jobs use an **OIDC token** for service account `SCHEDULER_SA_EMAIL`, audience = the service URL. Verify with `OAuth2Client.verifyIdToken({ idToken, audience: SERVICE_URL })` and check `payload.email === SCHEDULER_SA_EMAIL`.

### 7.3 Stripe

Not applicable: Stripe events go to the existing Command Center webhook.

### 7.4 Posting to Google Chat as the app

Use the Chat API (`spaces.messages.create`, `spaces.messages.patch`) with **app authentication** (scope `https://www.googleapis.com/auth/chat.bot`) using the Cloud Run runtime service account via Application Default Credentials. The Chat app must be configured in the same GCP project and added to the space. Save `message.name` and `message.thread.name` from the create response.

### 7.5 Data handling

Cards contain patient name, email and appointment details (PHI). This matches what the existing GChat cards already show; keep the space restricted to staff. Never log full Acuity payloads; log appointment IDs only.

---

## 8. Configuration

### 8.1 Secrets (Secret Manager → mounted as env vars)

| Name | Notes |
|---|---|
| `ACUITY_USER_ID` | already exists |
| `ACUITY_API_KEY` | already exists |
| `DB_PASS` | Cloud SQL user password (or use IAM DB auth instead) |

### 8.2 Plain env vars

| Name | Example | Notes |
|---|---|---|
| `INSTANCE_CONNECTION_NAME` | `project:region:instance` | Cloud SQL instance |
| `DB_NAME` | `scanx_app` | |
| `DB_USER` | `scanx_app` | |
| `GCHAT_SPACE` | `spaces/AAAA…` | the ScanX notifications space |
| `IMAGES_ADDON_ID` | `6728090` | Acuity add-on ID for images |
| `ADMIN_EMAILS` | `client@…,teresa@…` | can use `/request-images` |
| `SONOGRAPHER_EMAILS` | `a@…,b@…` | can press Images sent / Report issue |
| `ADMINS_CAN_MARK_SENT` | `false` | |
| `REQUIRE_PAYMENT_FOR_MANUAL` | `false` | see §11 |
| `REMINDER_HOURS` | `48` | |
| `SCHEDULER_SA_EMAIL` | `scheduler-invoker@project.iam.gserviceaccount.com` | |
| `SERVICE_URL` | `https://scanx-notification-service-xxxx.run.app` | OIDC audience |
| `CHAT_AUDIENCE` | project number or endpoint URL | for Chat token verification |

### 8.3 Database connection (Cloud SQL, source deploy)

Deploy with `--add-cloudsql-instances $INSTANCE_CONNECTION_NAME` and connect `pg` over the unix socket:

```ts
new Pool({
  host: `/cloudsql/${process.env.INSTANCE_CONNECTION_NAME}`,
  user: process.env.DB_USER,
  password: process.env.DB_PASS,
  database: process.env.DB_NAME,
  max: 5,
});
```

(Alternative: `@google-cloud/cloud-sql-connector`. Either is fine; the socket is simplest.)

---

## 9. Deployment (source deploy)

```bash
PROJECT=<gcp-project-id>
REGION=<region>                       # same region as Cloud SQL ideally
SA=scanx-notification-service@$PROJECT.iam.gserviceaccount.com
SCHED_SA=scheduler-invoker@$PROJECT.iam.gserviceaccount.com

# 1. APIs
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  sqladmin.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com chat.googleapis.com

# 2. Service accounts + roles
gcloud iam service-accounts create scanx-notification-service
gcloud iam service-accounts create scheduler-invoker
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/cloudsql.client
gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor

# 3. Run migrations (psql via Cloud SQL Auth Proxy or Cloud Shell)
psql "host=127.0.0.1 dbname=scanx_app user=..." -f migrations/001_image_notifications.sql

# 4. Deploy
gcloud run deploy scanx-notification-service \
  --source . \
  --region $REGION \
  --service-account $SA \
  --allow-unauthenticated \
  --add-cloudsql-instances $INSTANCE_CONNECTION_NAME \
  --set-secrets ACUITY_USER_ID=ACUITY_USER_ID:latest,ACUITY_API_KEY=ACUITY_API_KEY:latest,DB_PASS=DB_PASS:latest \
  --set-env-vars INSTANCE_CONNECTION_NAME=...,DB_NAME=scanx_app,DB_USER=...,GCHAT_SPACE=spaces/...,IMAGES_ADDON_ID=6728090,REMINDER_HOURS=48,SCHEDULER_SA_EMAIL=$SCHED_SA,ADMIN_EMAILS=...,SONOGRAPHER_EMAILS=...
# then set SERVICE_URL / CHAT_AUDIENCE with the URL printed above:
gcloud run services update scanx-notification-service --region $REGION --update-env-vars SERVICE_URL=https://...,CHAT_AUDIENCE=...

# 5. Scheduler jobs
gcloud scheduler jobs create http scanx-notif-outbox --location $REGION \
  --schedule "* * * * *" --http-method POST --uri "$SERVICE_URL/tasks/outbox" \
  --oidc-service-account-email $SCHED_SA --oidc-token-audience "$SERVICE_URL"
gcloud scheduler jobs create http scanx-notif-reminders --location $REGION \
  --schedule "0 * * * *" --http-method POST --uri "$SERVICE_URL/tasks/reminders" \
  --oidc-service-account-email $SCHED_SA --oidc-token-audience "$SERVICE_URL"
```

Source deploy notes (Google Cloud buildpacks, Node.js):
- `package.json` needs `"start": "node dist/index.js"` and `"gcp-build": "npm run build"` so TypeScript is compiled during the build.
- Set `"engines": { "node": "20" }`.
- Listen on `process.env.PORT`.

### 9.1 Stripe

No change: the existing Command Center webhook already receives `invoice.paid`. Just confirm it sets `status = 'paid'` on `cc_image_invoices`.

### 9.2 Google Chat app

Google Cloud console → Google Chat API → Configuration:
- App name e.g. "ScanX Images", avatar, description.
- Functionality: receive 1:1 messages off; **join spaces and group conversations** on.
- Connection settings: **HTTP endpoint URL** `https://<service-url>/chat/events`.
- Authentication audience: HTTP endpoint URL (or project number) → set `CHAT_AUDIENCE` to match.
- Slash command: `/request-images`, ID e.g. `1`, description "Ask the sonographer to send a patient's images", opens a dialog.
- Visibility: the ScanX workspace users.
- Then add the app to the ScanX GChat space.

---

## 10. Test plan

1. **Migrations:** flip `report_sent` on a test row → one `report_sent` outbox row; flip again → no new row. Mark a test invoice `paid` → one `image_invoice_paid` row; update it again → no new row.
2. **Case 1:** test Acuity booking with add-on 6728090 and paid → mark report sent → within a minute the sonographer card appears; `image_delivery` row `pending` with message/thread names.
3. **Case 1 negative:** booking without the add-on → report sent → no card.
4. **Case 2:** create a test-mode Stripe invoice via the existing button → pay it with a test card → the Command Center webhook marks the row paid → "Image invoice paid" card → sonographer card (report already sent).
5. **Case 2, paid before report:** pay invoice, then mark report sent → paid card first, sonographer card after report sent.
6. **Idempotency:** resend the same Stripe event from the dashboard → the row is already paid, so no new outbox row and no duplicate cards. Run `/tasks/outbox` twice concurrently → no duplicates.
7. **Buttons:** non-sonographer presses Images sent → private refusal. Sonographer presses → card updates, row `sent`. Report issue → dialog → reason saved, thread reply mentions admins.
8. **Manual:** admin runs `/request-images` with a valid ID → card posted; non-admin → refusal; duplicate → "already open".
9. **Reminder:** set `card_posted_at = now() - interval '49 hours'` on a pending row → call `/tasks/reminders` → one reply in the thread; call again → no second reply.
10. **Failure path:** break Acuity creds → outbox row retries 5 times, then an alert card is posted.

---

## 11. Open decisions (implement the default, make it configurable)

| # | Question | Default implemented |
|---|---|---|
| 1 | How is the "respective sonographer" for an appointment determined? Acuity has the clinic (`calendar`/`calendarID`) but no sonographer field. | No per-appointment assignment: any email in `SONOGRAPHER_EMAILS` may press the buttons; no @mention. Leave a hook `resolveSonographer(appt)` (e.g. a `calendarID → email` map env var `SONOGRAPHER_BY_CALENDAR` as JSON) to fill in later. |
| 2 | Reminders: once at 48h, repeat every 24h, or escalate to the client/Teresa at 72h? | One reminder at 48h (`last_reminder_at IS NULL`). |
| 3 | Should a manual `/request-images` require payment? | `REQUIRE_PAYMENT_FOR_MANUAL=false` (admins are trusted). |
| 4 | Can admins press Images sent themselves? | `ADMINS_CAN_MARK_SENT=false`. |
| 5 | Is Acuity `paid == "yes"` the right signal, given test bookings show `amountPaid: "0.00"`? | Use `paid == "yes"`. Confirm with real bookings. |
| 6 | `report_status.report_sent_at` is `timestamp without time zone`. | Recommend `ALTER TABLE report_status ALTER COLUMN report_sent_at TYPE timestamptz USING report_sent_at AT TIME ZONE 'UTC';` (confirm which zone existing values are in first). |
| 8 | Does the existing "Image Invoice Sent" card come from a place that could instead go through this service later? | Leave it as is for now. |

---

## 12. Decision history (for context)

- Started as a generic image notification UI module; the real need is a **staff workflow in Google Chat**, not a patient-facing UI.
- Rejected a generic cloud architecture (CDN, queues, push/email workers) as too complex.
- Report pipeline (Tricefy → downlink → GCS → n8n renames PDF, sends link, posts to GChat) is out of scope; the image flow starts from `report_status`.
- Trigger moved from n8n to a Postgres trigger on `report_status` (2026-12-03), then from `pg_notify` to an outbox table (2026-12-10) because of Cloud Run scale-to-zero.
- Final cases: (1) opted + paid at booking → sonographer card after report sent; (2) asked later → invoice sent (existing card) → invoice paid card → sonographer card.
- Client (2026-12-07): "I want to trigger a notification in the chat window so that either me or Teresa can trigger this notification in the chat, and the respective sonographer will take care of sending. Only the sonographer can send those images."
- 2026-12-10: Stripe payment status comes from the existing Command Center webhook, not this service.
- 2026-12-10: sonographer card shows patient email instead of the image payment line; add a 48-hour reminder in the same card thread.
- Architecture board: https://claude.ai/artifact/QQdooD6f2958riyMoTsmKq (page 1: image notifications; page 2: "On premise payment notification")
- 2026-12-11: added Feature 2, on-premise payment notification (§13). Agreed: reuse the outbox, no cleanup job, store each clinic's webhook secret name in `clinics.gchat_webhook_secret`.

---

## 13. Feature 2 — On-premise payment notification

> Same service, same outbox, same `/tasks/outbox` loop. No new Scheduler job, no new endpoint, no Chat app needed (the card has no action buttons, so it is posted through each clinic's existing **incoming webhook**).
> If Feature 1 is already built, this is an additive change: one migration file, one new handler, one card builder.

### 13.1 Problem

Clinic staff often book appointments with payment pending. Many patients pay after they arrive, while the sonographer is busy with another patient. Today the sonographer has to go back to the appointment board to check whether the payment came in. Goal: as soon as the patient pays, post a small **"Payment received"** card in **that clinic's** GChat space.

How we tell this payment apart from others: we don't listen to Stripe at all for this feature. We react to `appointment.paid` changing from `false` to `true` on an **UPDATE** (a booking paid online at creation is an INSERT and never fires), and we only notify if the appointment is **today in the clinic's time zone**. Image invoice payments ($45) live in `cc_image_invoices` and never touch `appointment.paid`, so they are excluded automatically.

### 13.2 Existing tables used (from `\d appointment`, `\d clinics` on 2026-12-11)

`appointment` (relevant columns):

| column | type | use |
|---|---|---|
| `id` | integer PK | |
| `appointment_id` | varchar(50), unique | Acuity ID, outbox key |
| `first_name`, `last_name` | varchar(100) | card |
| `phone`, `email` | varchar | optional on card |
| `appointment_type` | varchar(150) | exam; strip from `" + (Optional)"` onwards |
| `category` | varchar(50) | |
| `date` | timestamp **without** time zone | **do not use** for the "today" check |
| `time` | varchar(20) | |
| `price`, `price_sold`, `amount_paid` | numeric(10,2) | card: amount paid, balance |
| `paid` | boolean default false | **the trigger watches this** |
| `calendar`, `location` | varchar(100) | |
| `appointment_datetime` | **timestamptz** | **use this** for the "today" check |
| `clinic_id` | integer → `clinics(id)` | clinic lookup |
| `canceled` | boolean default false | skip if true |
| `booking_mode`, `scheduled_by` | varchar(255) | informational |
| `checkin`, `checked_in_at` | boolean / timestamp | informational |

Existing trigger on `appointment`: `trg_queue_refund AFTER INSERT OR UPDATE OF status_label, paid, canceled … EXECUTE FUNCTION queue_refund_on_status_change()`. The new trigger sits alongside it; do not modify `trg_queue_refund`.

`clinics`:

| column | type |
|---|---|
| `id` | integer PK |
| `name` | text not null |
| `address`, `city`, `phone`, `map_link` | text |
| `latitude`, `longitude` | numeric(10,6) |
| `timezone` | varchar(50), e.g. `America/Chicago` |

Three clinics today: **Dallas, Fairview, Arlington**. Their GChat incoming-webhook URLs are in Secret Manager as **`GCHAT_WEBHOOK_DALLAS`**, **`GCHAT_WEBHOOK_FAIRVIEW`**, **`GCHAT_WEBHOOK_ARLINGTON`**.

### 13.3 Migration `migrations/002_onsite_payment.sql`

```sql
-- 1. Clinics: which secret holds each clinic's GChat webhook
ALTER TABLE clinics ADD COLUMN IF NOT EXISTS gchat_webhook_secret text;

-- check names first: SELECT id, name, city FROM clinics ORDER BY id;
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_DALLAS'    WHERE city ILIKE 'dallas';
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_FAIRVIEW'  WHERE city ILIKE 'fairview';
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_ARLINGTON' WHERE city ILIKE 'arlington';
-- verify: SELECT id, name, city, gchat_webhook_secret FROM clinics ORDER BY id;
-- (if two clinics share a city, update by id instead)

-- 2. Outbox: allow the new event type and record the outcome
--    (no-ops if 001 was already run with the updated definition in §4.1)
ALTER TABLE notification_outbox DROP CONSTRAINT IF EXISTS notification_outbox_event_type_check;
ALTER TABLE notification_outbox ADD CONSTRAINT notification_outbox_event_type_check
  CHECK (event_type IN ('report_sent', 'image_invoice_paid', 'onsite_payment'));
ALTER TABLE notification_outbox ADD COLUMN IF NOT EXISTS result text;
  -- notified | skipped_not_today | skipped_canceled | failed

-- 3. Trigger on appointment: paid false -> true on UPDATE only
CREATE OR REPLACE FUNCTION notify_onsite_payment()
RETURNS trigger AS $$
BEGIN
  IF NEW.paid IS TRUE AND OLD.paid IS DISTINCT FROM TRUE THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('onsite_payment', NEW.appointment_id,
            json_build_object('amount_paid', NEW.amount_paid,
                              'paid_detected_at', now())::jsonb);
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_appointment_onsite_payment ON appointment;
CREATE TRIGGER trg_appointment_onsite_payment
AFTER UPDATE OF paid ON appointment
FOR EACH ROW EXECUTE FUNCTION notify_onsite_payment();
```

**No cleanup job.** Outbox rows are kept as the history of what was notified or skipped (decided 2026-12-11).

### 13.4 `handleOnsitePayment(outboxRow)`

1. Load the appointment with its clinic and the "is today" check, all in SQL:

```sql
SELECT a.appointment_id, a.first_name, a.last_name, a.phone, a.appointment_type,
       a.amount_paid, a.price_sold, a.canceled, a.appointment_datetime,
       c.id AS clinic_id, c.name AS clinic_name, c.gchat_webhook_secret,
       COALESCE(c.timezone, 'America/Chicago') AS tz,
       (a.appointment_datetime AT TIME ZONE COALESCE(c.timezone, 'America/Chicago'))::date
         = (now() AT TIME ZONE COALESCE(c.timezone, 'America/Chicago'))::date AS is_today
FROM appointment a
JOIN clinics c ON c.id = a.clinic_id
WHERE a.appointment_id = $1;
```

2. Decide:
   - no row (appointment missing or no `clinic_id`) → `result = 'failed'`, `last_error = 'appointment or clinic not found'`, mark processed, log a warning;
   - `canceled` → `result = 'skipped_canceled'`, mark processed;
   - `NOT is_today` → `result = 'skipped_not_today'`, mark processed;
   - `gchat_webhook_secret IS NULL` → `result = 'failed'`, `last_error = 'clinic has no gchat_webhook_secret'`, mark processed, log an error;
   - otherwise continue.
3. Resolve the webhook URL: read secret `projects/$PROJECT/secrets/<gchat_webhook_secret>/versions/latest` with the Secret Manager client **at runtime** (the name comes from the DB, so it can't be mounted as an env var). Cache URLs in memory for ~10 minutes.
4. POST the **Payment received** card (§13.5) to that webhook URL. Use `threadKey=onsite-payment-<appointment_id>` with `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD` so a rare duplicate lands in the same thread instead of a new one.
5. On success: `UPDATE notification_outbox SET processed_at = now(), result = 'notified', last_error = NULL WHERE id = $1`.
6. On error: leave `processed_at` NULL, set `last_error`; the normal outbox retry rules apply (5 attempts, then `result = 'failed'`, mark processed, and post the alert described in §5.3).

Re-firing: if `paid` goes true → false → true, the trigger fires again and a second card can be posted. That's acceptable (it reflects a real change); no extra guard needed.

### 13.5 "Payment received" card (cardsV2, posted via incoming webhook)

Style it like the existing "Image Invoice Sent" card.

- Header: `Payment Received` / subtitle `Patient paid at the clinic`
- Lines (**bold label:** value):
  - **Patient:** First Last
  - **Appointment ID:** 1823748533
  - **Appointment:** `12/11/2026 2:15 PM` (from `appointment_datetime` in `tz`)
  - **Clinic:** clinic name
  - **Exam:** `appointment_type` up to `" + (Optional)"`
  - **Amount paid:** `$169.00` (`amount_paid`; if `amount_paid < price_sold`, also show **Balance:** `price_sold - amount_paid`)
  - **Paid at:** time the event was detected (`payload.paid_detected_at` in `tz`)
  - **Payment:** `Paid` in green
- No buttons.

### 13.6 Config and permissions

- Grant the runtime service account `roles/secretmanager.secretAccessor` on `GCHAT_WEBHOOK_DALLAS`, `GCHAT_WEBHOOK_FAIRVIEW`, `GCHAT_WEBHOOK_ARLINGTON` (or project-wide if already granted in §9).
- Add env var `GCP_PROJECT_ID` if the code needs it to build secret paths.
- Dependency: `@google-cloud/secret-manager`.
- No new Scheduler job: the existing every-minute `/tasks/outbox` job covers it. Latency ≈ up to 1 minute. (Cloud Scheduler can't run more often than once a minute.)

### 13.7 Tests

1. Today's test appointment at Dallas with `paid = false` → `UPDATE appointment SET paid = true WHERE appointment_id = '…'` → within a minute a card appears in the **Dallas** space; outbox row `result = 'notified'`.
2. Same for an appointment **tomorrow** → no card; `result = 'skipped_not_today'`.
3. Canceled appointment → `result = 'skipped_canceled'`.
4. Update `paid = true` again on an already-paid row → no new outbox row.
5. New appointment inserted with `paid = true` (online booking) → no outbox row.
6. Clinic with `gchat_webhook_secret = NULL` → `result = 'failed'`, error logged.
7. Partial payment (`amount_paid < price_sold`) → card shows the balance.
8. Time zone edge: appointment at 11:30 PM clinic time, run at 11:45 PM clinic time → still "today".

### 13.8 Open questions (defaults implemented)

| # | Question | Default |
|---|---|---|
| 1 | How soon after the patient pays does `appointment.paid` change (what syncs it from Acuity/Stripe)? | Assumed within about a minute. If it's slower, the card is slower; nothing else changes. |
| 2 | Notify only for staff-booked appointments (`booking_mode = 'manual'`)? | No: any appointment paid on its day. Add a filter later if needed. |
| 3 | Notify partial payments? | `paid` is the trigger; if Acuity marks a partial payment as `paid`, the card shows the balance. |
