-- scanx_notification_service: database changes for image notifications.
-- Database: scanx_app. Paste into psql (Cloud Shell: gcloud sql connect <instance> --user=postgres --database=scanx_app).
-- Safe to run more than once. Runs in one transaction: all of it applies or none of it does.
--
-- Differences from the spec (§4), on purpose:
--   * appointment_id columns are varchar(64), the same as cc_image_invoices.appointment_id.
--   * notification_outbox.claimed_at: stops two overlapping /tasks/outbox runs from processing the same event.
--   * image_delivery: no foreign key to appointment (nothing reads it through one); no
--     assigned_sonographer column; source 'manual' + requested_by are for cards requested from
--     Command Center (POST /requests/images);
--     card_snapshot keeps what the card shows; action_token is the secret in the card's
--     "Images sent" link (cards are posted through an incoming webhook, so buttons are links).
--   * No unique index on cc_image_invoices.stripe_invoice_id: this service has no Stripe webhook.
--     The Command Center webhook marks invoices paid; the trigger below picks that up.

BEGIN;

-- 1. Outbox ------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS notification_outbox (
  id             bigserial PRIMARY KEY,
  event_type     text NOT NULL CHECK (event_type IN ('report_sent', 'image_invoice_paid')),
  appointment_id varchar(64) NOT NULL,
  payload        jsonb NOT NULL DEFAULT '{}'::jsonb,
  attempts       int NOT NULL DEFAULT 0,
  last_error     text,
  claimed_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  processed_at   timestamptz
);

CREATE INDEX IF NOT EXISTS notification_outbox_pending
  ON notification_outbox (id) WHERE processed_at IS NULL;

-- 2. report_status triggers -----------------------------------------------------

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

-- Replaces the pg_notify version from 2026-12-09 (if it exists) with an outbox insert.
CREATE OR REPLACE FUNCTION notify_report_sent()
RETURNS trigger AS $$
BEGIN
  IF NEW.report_sent IS TRUE
     AND (TG_OP = 'INSERT' OR OLD.report_sent IS DISTINCT FROM TRUE) THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('report_sent', NEW.appointment_id::varchar,
            json_build_object('report_sent_at', NEW.report_sent_at)::jsonb);
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_report_status_notify ON report_status;
CREATE TRIGGER trg_report_status_notify
AFTER INSERT OR UPDATE OF report_sent ON report_status
FOR EACH ROW EXECUTE FUNCTION notify_report_sent();

-- 3. cc_image_invoices: paid_notified_at + trigger -------------------------------

ALTER TABLE cc_image_invoices
  ADD COLUMN IF NOT EXISTS paid_notified_at timestamptz;  -- set once the "Image invoice paid" card is posted

CREATE OR REPLACE FUNCTION notify_image_invoice_paid()
RETURNS trigger AS $$
BEGIN
  IF NEW.status = 'paid' AND OLD.status IS DISTINCT FROM 'paid' THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('image_invoice_paid', NEW.appointment_id::varchar,
            json_build_object('invoice_id', NEW.id)::jsonb);
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_cc_image_invoices_paid ON cc_image_invoices;
CREATE TRIGGER trg_cc_image_invoices_paid
AFTER UPDATE OF status ON cc_image_invoices
FOR EACH ROW EXECUTE FUNCTION notify_image_invoice_paid();

-- 4. image_delivery ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS image_delivery (
  id                 bigserial PRIMARY KEY,
  appointment_id     varchar(64) NOT NULL,
  source             text NOT NULL CHECK (source IN ('booking_addon', 'invoice', 'manual')),
  requested_by       text,         -- who asked, for source = 'manual' (Command Center user)
  image_invoice_id   bigint REFERENCES cc_image_invoices(id),
  status             text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'sent', 'issue')),

  -- Google Chat references
  gchat_message_name text,         -- spaces/XXX/messages/YYY: used to update the card
  gchat_thread_name  text,         -- spaces/XXX/threads/ZZZ: used to reply (reminders, issues)
  card_posted_at     timestamptz,
  card_snapshot      jsonb,        -- the lines shown on the card (patient name etc. for the thread replies)
  action_token       text,         -- random secret in the card's "Images sent" link

  -- outcome
  sent_by            text,         -- email of whoever pressed "Images sent"
  sent_at            timestamptz,
  issue_reason       text,
  issue_reported_by  text,
  issue_reported_at  timestamptz,

  -- reminders
  reminder_count     int NOT NULL DEFAULT 0,
  last_reminder_at   timestamptz,

  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);

-- At most one open request per appointment (prevents duplicate cards)
-- For a table created by an earlier version of this file
ALTER TABLE image_delivery ADD COLUMN IF NOT EXISTS action_token text;
ALTER TABLE image_delivery ADD COLUMN IF NOT EXISTS requested_by text;
ALTER TABLE image_delivery DROP CONSTRAINT IF EXISTS image_delivery_source_check;
ALTER TABLE image_delivery ADD CONSTRAINT image_delivery_source_check
  CHECK (source IN ('booking_addon', 'invoice', 'manual'));

CREATE UNIQUE INDEX IF NOT EXISTS image_delivery_one_pending
  ON image_delivery (appointment_id) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS image_delivery_reminder_due
  ON image_delivery (card_posted_at) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS image_delivery_appointment
  ON image_delivery (appointment_id);

COMMIT;

-- 5. Optional: make report_status.report_sent_at timezone-aware (spec §11 #6) -----------
-- The service reads a timestamp without time zone as UTC. Check first which zone the
-- existing values are in (SHOW timezone; is UTC on Cloud SQL by default), then:
--
-- ALTER TABLE report_status
--   ALTER COLUMN report_sent_at TYPE timestamptz USING report_sent_at AT TIME ZONE 'UTC';

-- 6. If the service connects as a different DB user than the one that ran this file:
--
-- GRANT SELECT, INSERT, UPDATE ON notification_outbox, image_delivery TO <service_user>;
-- GRANT USAGE ON SEQUENCE notification_outbox_id_seq, image_delivery_id_seq TO <service_user>;
-- GRANT SELECT, UPDATE ON cc_image_invoices TO <service_user>;
-- GRANT SELECT ON report_status TO <service_user>;
