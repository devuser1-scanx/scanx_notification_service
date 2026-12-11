# scanx_notification_service

This service tells the sonographer in Google Chat when a patient's ultrasound images are due, and tracks that they were sent.
It also tells a clinic's Chat space when a patient pays at the clinic on the day of their appointment ("Payment Received").
It's one FastAPI service on Cloud Run (`scanx-notification-service`). The original design is in
[scanx_notification_service-spec.md](scanx_notification_service-spec.md); the differences are listed below.

```
report_status.report_sent → true ──┐                                        ┌─ "Image Invoice Paid" card [View invoice]
cc_image_invoices.status → paid ───┼─ triggers → notification_outbox ─ /tasks/outbox ─┤
  (set by the Command Center       │                       (every minute)  └─ "Send Images to Patient" card [Images sent]
   Stripe webhook, already live)   │
"Images sent" link ─ /images/{id}/sent ─ first click: ✅ marked as sent; later clicks: ❌ already marked (in the space)
Cloud Scheduler, hourly ─ /tasks/reminders ─ one ⏰ reminder in the space if still pending 48 h after the card
appointment.paid false → true (UPDATE) ─ trigger → notification_outbox ─ /tasks/outbox ─ "Payment Received" card in that clinic's space
```

Image messages are posted through the images space's existing incoming webhook (`GCHAT_WEBHOOK_IMAGE_INVOICE_SENT`).
"Payment Received" cards go to each clinic's own space (see below). No Google Chat app is involved.

## Payment Received (on-premise payment)

When `appointment.paid` changes from false to true on an UPDATE, the `trg_appointment_onsite_payment` trigger writes an
`onsite_payment` event. Online bookings paid at creation are INSERTs and never fire it; image invoices never touch `appointment.paid`.

| Situation | `notification_outbox.result` | Card |
|---|---|---|
| Appointment is today in the clinic's time zone | `notified` | Posted in the clinic's space |
| Appointment is on another day | `skipped_not_today` | none |
| Appointment is canceled | `skipped_canceled` | none |
| Appointment missing, no clinic, or clinic has no `gchat_webhook_secret` | `failed` (no retries, logged) | none |
| Secret Manager or Chat unavailable | retried each minute; after 5 attempts `failed` + 🚨 alert in the images space | when it succeeds |

- **Which space:** `clinics.gchat_webhook_secret` holds the *name* of the Secret Manager secret with that clinic's webhook URL
  (`GCHAT_WEBHOOK_DALLAS`, `GCHAT_WEBHOOK_FAIRVIEW`, `GCHAT_WEBHOOK_ARLINGTON`). The service reads it at runtime and caches it for 10 minutes.
  Only secrets named `GCHAT_WEBHOOK_*` are read, and only `https://chat.googleapis.com/` URLs are used.
- **The card:** Patient, Appointment ID, Appointment, Clinic, Exam, Amount paid (plus Balance if less than `price_sold`), Paid at, Payment: Paid. No buttons.
- **Duplicates:** if `paid` goes true → false → true, a second card is posted (a real change). A retry after a post that succeeded lands in the same thread (`threadKey=onsite-payment-<id>`).
- **`notification_outbox.result`** is filled in for every event type: the handler's outcome (`card_posted`, `waiting_for_report`, …) or `failed`.

## Buttons

| Card | Button | What it does |
|---|---|---|
| Image Invoice Paid | **View invoice** | Opens the Stripe invoice (`cc_image_invoices.hosted_invoice_url`) |
| Send Images to Patient | **Images sent** | Records the click and posts feedback in the space, like the check-in card's "Admit patient" button |
| — | Report issue | Not built yet |

How the Images sent button behaves:

- **First click:** sets `status = 'sent'` and `sent_at`, and posts "✅ The images for … (Appt …) are marked as sent." in the space. It goes in the main chat, not as a reply to the card.
- **Every later click:** posts "❌ The images for … (Appt …) are already marked as sent." and changes nothing.
- **A tab opens for a moment.** A link button always opens one, as "Admit patient" does. The page is nearly empty and tries to close itself; if the browser won't allow that, it shows one line saying the update is in the Chat space.
- **Each card has its own link.** It carries a random token (`image_delivery.action_token`), so links can't be guessed.
- **Link scanners can't trigger it.** The page's script records the click, and scanners don't run scripts.
- **The button stays on the card.** Messages posted through a webhook can't be edited.
- **The click isn't tied to a person**, so `sent_by` stays empty.
- **If Chat rejects the ✅ line, nothing is recorded.** The tab says so, and clicking again retries.
- **The 48-hour reminder also goes in the main chat**, not as a reply. It names the patient and appointment so it can be matched to its card.

## Endpoints

| Route | Caller | Verified by |
|---|---|---|
| `POST /tasks/outbox` | Cloud Scheduler, every minute | OIDC token: audience `SERVICE_URL`, email `SCHEDULER_SA_EMAIL` |
| `POST /tasks/reminders` | Cloud Scheduler, hourly | same |
| `GET /images/{id}/sent` | browser, from the card | nothing to check: the page only loads its script |
| `POST /images/{id}/sent?t=…` | that page's script | the request's token |
| `POST /requests/images` | Command Center: post the card for an appointment, whatever its report or payment status | ID token from one of `REQUEST_CALLER_EMAILS` (audience `SERVICE_URL`). See [docs/command-center-integration.md](docs/command-center-integration.md). |
| `GET /healthz` | anyone | none |

## Where this differs from the spec

- **No Google Chat app.** Cards go through the incoming webhook, and "Images sent" is a link (described above). This means no "Report issue" dialog for now, the card can't be updated after posting, and the person who clicked isn't recorded.
- **No Stripe webhook here.** The Command Center backend's existing webhook (`/webhooks/stripe`) sets `cc_image_invoices.status = 'paid'`, and the trigger picks that up.
- **No slash command.** Cards come only from images bought at booking or a paid image invoice.
- **Schema changes:**
  - Appointment IDs are `varchar(64)`, as in `cc_image_invoices`.
  - `notification_outbox.claimed_at` stops two overlapping runs from processing the same event.
  - `image_delivery.card_snapshot` keeps the patient details for the ✅, ❌ and ⏰ messages.
  - `image_delivery.action_token` holds each card's link token.
- **No repeat cards.** Once images are marked sent for an appointment, no new card is posted for it.
- **Clinic webhooks are read over the Secret Manager REST API** with google-auth (already a dependency), not the Secret Manager client library.

## Database

Paste [migrations/001_image_notifications.sql](migrations/001_image_notifications.sql), then
[migrations/002_onsite_payment.sql](migrations/002_onsite_payment.sql), into psql in Cloud Shell
(`gcloud sql connect <instance> --user=<table owner> --database=scanx_app`). Each runs in one transaction and is safe to run twice.
If you already ran an earlier version of 001, run it again; it adds `image_delivery.action_token`.
002 must be in place before this version is deployed: the outbox writes `notification_outbox.result` for every event.

## Configuration

Secrets from Secret Manager, mounted under the same names:

| Secret | Use |
|---|---|
| `DB_URL` | Postgres URL. Over the Cloud SQL socket: `postgresql://user:pass@/scanx_app?host=/cloudsql/<project>:<region>:<instance>`. A SQLAlchemy-style `postgresql+psycopg://…` URL works too. |
| `ACUITY_USER_ID`, `ACUITY_API_KEY` | Acuity basic auth |
| `GCHAT_WEBHOOK_IMAGE_INVOICE_SENT` | The space's incoming webhook. Every card and reply goes through it. |
| `IMAGES_ADDON_ID` | Acuity add-on ID for images (`6728090`) |
| `GCHAT_WEBHOOK_DALLAS`, `GCHAT_WEBHOOK_FAIRVIEW`, `GCHAT_WEBHOOK_ARLINGTON` | Each clinic's incoming webhook. **Not mounted:** read at runtime by the name in `clinics.gchat_webhook_secret`. |

Plain environment variables (set by [deploy.sh](deploy.sh)):

| Env var | Value | Notes |
|---|---|---|
| `SERVICE_URL` | `https://scanx-notification-service-794794356928.us-central1.run.app` | The base of the Images sent links, and the audience of Cloud Scheduler's tokens |
| `SCHEDULER_SA_EMAIL` | `scheduler-invoker@vernal-maker-473121-k4.iam.gserviceaccount.com` | |
| `REQUEST_CALLER_EMAILS` | Command Center's runtime service account | Who may call `POST /requests/images`. Empty = endpoint off. |
| `REMINDER_HOURS` | `48` | One reminder per request |
| `OUTBOX_BATCH_SIZE`, `OUTBOX_MAX_ATTEMPTS` | `20`, `5` | After the last attempt fails, an alert is posted in the space |
| `GCP_PROJECT_ID` | `vernal-maker-473121-k4` | Project of the clinic webhook secrets |
| `WEBHOOK_CACHE_SECONDS` | `600` | How long a clinic webhook URL is cached |

## Deploy

1. Service accounts (once):

   ```bash
   PROJECT=vernal-maker-473121-k4
   SA=scanx-notification-service@$PROJECT.iam.gserviceaccount.com
   gcloud iam service-accounts create scanx-notification-service --display-name="ScanX notification service (Cloud Run runtime)"
   gcloud iam service-accounts create scheduler-invoker --display-name="Cloud Scheduler -> scanx-notification-service"
   for S in DB_URL ACUITY_USER_ID ACUITY_API_KEY GCHAT_WEBHOOK_IMAGE_INVOICE_SENT IMAGES_ADDON_ID \
            GCHAT_WEBHOOK_DALLAS GCHAT_WEBHOOK_FAIRVIEW GCHAT_WEBHOOK_ARLINGTON; do
     gcloud secrets add-iam-policy-binding $S --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor
   done
   gcloud projects add-iam-policy-binding $PROJECT --member=serviceAccount:$SA --role=roles/cloudsql.client
   ```

2. Deploy, the first time and every time after:

   ```bash
   bash deploy.sh
   ```

   The script checks your gcloud login and the project first. While it builds and deploys, it shows progress, and at the end it calls `/healthz`.

3. Scheduler jobs (once):

   ```bash
   SERVICE_URL=https://scanx-notification-service-794794356928.us-central1.run.app
   SCHED_SA=scheduler-invoker@vernal-maker-473121-k4.iam.gserviceaccount.com
   gcloud scheduler jobs create http scanx-notif-outbox --location us-central1 \
     --schedule "* * * * *" --http-method POST --uri "$SERVICE_URL/tasks/outbox" \
     --oidc-service-account-email $SCHED_SA --oidc-token-audience "$SERVICE_URL"
   gcloud scheduler jobs create http scanx-notif-reminders --location us-central1 \
     --schedule "0 * * * *" --http-method POST --uri "$SERVICE_URL/tasks/reminders" \
     --oidc-service-account-email $SCHED_SA --oidc-token-audience "$SERVICE_URL"
   ```

`--allow-unauthenticated` (in deploy.sh) is required because people's browsers open the Images sent links. Each endpoint except `/healthz` and the page itself checks its caller in code.

## Checks: lint, tests, security

[check.sh](check.sh) runs every check, or any one of them:

```bash
bash check.sh setup       # first time: create .venv and install the tools
bash check.sh             # everything: lint, test, security; summary at the end
bash check.sh lint        # ruff
bash check.sh test        # pytest (database tests only if TEST_DATABASE_URL is set)
bash check.sh security    # bandit + pip-audit + secrets scan
bash check.sh bandit      # or audit, or secrets: one security check alone
bash check.sh lint test   # several tasks at once
```

None of the checks change files. When you run several, a failure doesn't stop the rest. The script exits non-zero if anything failed.

What the security checks do:

- **bandit** looks for insecure code patterns in `app/`.
- **pip-audit** looks up the packages in `requirements.txt` in the known-vulnerability databases. It needs internet and takes about a minute.
- **The secrets scan** checks that `.env` isn't tracked by git, and that no project file contains:
  - a Chat webhook URL with its key;
  - a Google API key or service-account key;
  - a Stripe key;
  - a database URL with a password.

  To exclude a line that holds a deliberate fake value, add a `secrets-scan: ignore` comment to it.

## Tests

**The database tests wipe the database they point at.** Use a throwaway one, never `scanx_app`. The tests never read your `.env`.

What the database tests cover:

- the triggers;
- both cases (images bought at booking, invoice paid later);
- no duplicate cards, even with several workers running at once;
- the Images sent link: only one click counts, wrong tokens are refused, and a failed Chat post can be retried;
- reminders;
- retries and the failure alert.

To run the app locally: copy `.env.example` to `.env`, then run `uvicorn app.main:app --reload`.
