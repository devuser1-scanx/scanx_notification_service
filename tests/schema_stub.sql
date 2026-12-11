-- Minimal copies of the existing scanx_app tables the migration builds on (test database only).

CREATE TABLE clinics (
  id       serial PRIMARY KEY,
  name     text NOT NULL,
  city     text,
  timezone varchar(50)
);

-- The columns of the real appointment table that the on-premise payment card reads.
CREATE TABLE appointment (
  appointment_id       varchar(50) PRIMARY KEY,
  first_name           varchar(100),
  last_name            varchar(100),
  appointment_type     varchar(150),
  price_sold           numeric(10,2),
  amount_paid          numeric(10,2),
  paid                 boolean DEFAULT false,
  canceled             boolean DEFAULT false,
  appointment_datetime timestamptz,
  clinic_id            integer REFERENCES clinics(id)
);

CREATE TABLE report_status (
  appointment_id varchar(50) PRIMARY KEY REFERENCES appointment(appointment_id),
  report_sent    boolean DEFAULT false,
  report_sent_at timestamp
);

-- As created by Command Center migration 0022 (minus the cc_users foreign key).
CREATE TABLE cc_image_invoices (
  id                   bigserial PRIMARY KEY,
  appointment_id       varchar(64) NOT NULL,
  customer_email       varchar(255) NOT NULL,
  stripe_customer_id   varchar(100),
  stripe_invoice_id    varchar(100),
  hosted_invoice_url   text,
  amount_cents         int NOT NULL,
  currency             varchar(3) NOT NULL,
  status               varchar(32) NOT NULL,
  error_message        text,
  sent_by_user_id      bigint,
  sent_at              timestamptz,
  paid_at              timestamptz,
  last_stripe_event_id varchar(150),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_cc_image_invoices_stripe_invoice_id ON cc_image_invoices (stripe_invoice_id);
CREATE UNIQUE INDEX uq_cc_image_invoices_active_appointment
  ON cc_image_invoices (appointment_id) WHERE status IN ('pending', 'sent', 'paid');
