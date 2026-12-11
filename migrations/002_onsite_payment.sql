-- scanx_notification_service: on-premise payment notification (spec §13).
-- Database: scanx_app. Run after 001_image_notifications.sql. Safe to run more than once.
--
-- When a patient pays at the clinic (appointment.paid false -> true on an UPDATE), a
-- "Payment Received" card goes to that clinic's Google Chat space, if the appointment is today
-- in the clinic's time zone. Each clinic's webhook URL is a Secret Manager secret; the clinics
-- row only holds the secret's NAME (the service reads it at runtime).

BEGIN;

-- 1. Clinics: which secret holds each clinic's GChat incoming-webhook URL ----------------------

ALTER TABLE clinics ADD COLUMN IF NOT EXISTS gchat_webhook_secret text;

-- check names first: SELECT id, name, city FROM clinics ORDER BY id;
-- (if two clinics share a city, update by id instead)
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_DALLAS'    WHERE city ILIKE 'dallas';
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_FAIRVIEW'  WHERE city ILIKE 'fairview';
UPDATE clinics SET gchat_webhook_secret = 'GCHAT_WEBHOOK_ARLINGTON' WHERE city ILIKE 'arlington';

-- 2. Outbox: the new event type, and the outcome of each event ---------------------------------

ALTER TABLE notification_outbox DROP CONSTRAINT IF EXISTS notification_outbox_event_type_check;
ALTER TABLE notification_outbox ADD CONSTRAINT notification_outbox_event_type_check
  CHECK (event_type IN ('report_sent', 'image_invoice_paid', 'onsite_payment'));

-- What happened to the event. onsite_payment: notified | skipped_not_today | skipped_canceled | failed.
-- The other events record their handler's outcome (card_posted, waiting_for_report, ...).
ALTER TABLE notification_outbox ADD COLUMN IF NOT EXISTS result text;

-- 3. appointment: paid false -> true on UPDATE only ---------------------------------------------
-- (an online booking paid at creation is an INSERT and never fires; trg_queue_refund is untouched)

CREATE OR REPLACE FUNCTION notify_onsite_payment()
RETURNS trigger AS $$
BEGIN
  IF NEW.paid IS TRUE AND OLD.paid IS DISTINCT FROM TRUE THEN
    INSERT INTO notification_outbox (event_type, appointment_id, payload)
    VALUES ('onsite_payment', NEW.appointment_id::varchar,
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

COMMIT;

-- Verify:
--   SELECT id, name, city, timezone, gchat_webhook_secret FROM clinics ORDER BY id;
--   SELECT tgname FROM pg_trigger WHERE tgrelid = 'appointment'::regclass AND NOT tgisinternal;
