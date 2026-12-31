"""PRD v2 4a (ADR-032): plans and billing, in the payment providers' test modes.

Expand only: six new tables and three lookup functions; nothing existing changes.

- ``billing_account``: one row per workspace that has started a checkout, holding the state
  machine's state (``billing/state.py``) and the provider's references (customer, subscription,
  the Stripe subscription item or the Paystack email token used to disable it, the price). No
  card data, names or emails. Goes with the workspace (ON DELETE CASCADE). A subscription
  belongs to one workspace only (UNIQUE per provider), so a provider object can never move two
  workspaces. A Stripe customer is one workspace's too (each checkout makes its own); a
  Paystack customer is not: Paystack keeps one customer per email, so a person paying for two
  workspaces is one customer with two subscriptions (review round 1, B1).
- ``billing_checkout``: each hosted checkout started (and each Paystack plan change): the
  catalogue price and amount the server chose, its status, when it lapses (``expires_at``: the
  Stripe session's own expiry; Paystack's transactions have none, so 30 minutes here) and
  provider references. At most one open checkout per workspace (a partial UNIQUE index: two
  requests at once cannot both start one, OWASP ASVS 5.0 2.3.4). Goes with the workspace. The
  sweep reads it across workspaces (``scheduler_read``) for lapsed checkouts and due changes,
  and for changes to look for strays of before they start (``checked_at``: when it last
  looked, PR #228 review round 3, F2(b)).
- ``billing_invoice``: the invoices and payments read from the provider (amounts in minor
  units, status, dates, references; no hosted links, names or emails). Kept when the workspace
  is deleted (privacy/deletion.py KEPT: tax and accounting records), so it has no foreign key
  to ``tenant``; RLS still isolates it and the app role cannot DELETE.
- ``billing_event``: the webhook inbox, shared (no workspace data): a provider's event id or
  body hash, the event type and the reference of the object to read; never the body. Its
  primary key is the replay and duplicate guard.
- ``billing_task``: the outbox of provider calls made after a commit (ADR-032 section 5):
  end a subscription, expire a Stripe checkout, make a Paystack plan change, alert staff.
  Shared, with provider references, our checkout id and a reason code only; one pending row
  per call (a partial UNIQUE index), retried by the sweep.
- ``billing_tombstone``: the provider references (subscription, checkout id, Stripe session) of
  a deleted workspace, so a later payment or renewal is recognised, ended and reported to staff
  (review round 1, B2). Shared: references and the deletion request's id; no personal data.
- ``billing_owner(provider, kind, ref)``: a webhook is processed before any workspace scope
  exists, so the job needs the workspace a checkout, session, subscription or (Stripe only)
  customer belongs to. SECURITY DEFINER with a fixed ``search_path``; it returns that
  workspace's id and nothing else.
- ``billing_change_for(provider, customer, price, starts, created)``: the Paystack plan
  changes a subscription no workspace holds may be a stray of (a create Paystack committed
  after the change looked for it, review round 3, F2(c)): the workspace's plan is the
  customer's, the change is to that plan, starts within a minute of that date and began by
  then. SECURITY DEFINER like ``billing_owner``; it returns the workspace's and the change's
  ids only, at most two (two alike are not ours to choose between).
- ``billing_payment_pending(provider, customer, price, created)``: whether a payment could
  still bind a Paystack subscription (PR #228 review round 4, P5). Paystack makes a paid
  checkout's subscription after the charge and charges every subscription at one time of day,
  so a payer's new purchase made on a change's start day looks like that change's stray until
  the payment binds it: a checkout on that plan, open (its customer not known yet) or paid by
  that customer, with no subscription yet and started by then. SECURITY DEFINER like the
  others; it returns a boolean only.
- ``billing_payment_lapsed(provider, customer, price, created, since, older)``: the checkouts
  on that plan that lapsed here (``expired``) with no subscription yet, their payer not known
  here or that customer, started by then: those that lapsed after ``since`` (72 hours ago:
  Paystack's webhook retries; PR #228 review round 7) and, while the subscription itself was
  made after ``since``, the ``older`` newest that lapsed before it (paid since, one may still
  bind, its 72 hours run from the payment; review round 8). A payment made on Paystack before
  or after such a checkout lapsed may still bind; the app asks Verify Transaction which were
  paid, and when, outside any transaction. A checkout always stores its lapse time; the window
  also counts one without it, 30 minutes after it began. SECURITY DEFINER like the others; it
  returns each checkout's id, reference and lapse time only. Its index,
  ``billing_checkout_lapsed``, reads only the window and the newest before it.

Revision ID: 0085
Revises: 0094
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0085"
down_revision = "0094"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE billing_account (
  tenant_id            uuid PRIMARY KEY REFERENCES tenant(id) ON DELETE CASCADE,
  provider             text CHECK (provider IN ('stripe', 'paystack')),
  currency             text CHECK (currency IN ('USD', 'GBP', 'NGN')),
  billing_interval     text CHECK (billing_interval IN ('month', 'year')),
  customer_ref         text CHECK (char_length(customer_ref) <= 255),
  subscription_ref     text CHECK (char_length(subscription_ref) <= 255),
  item_ref             text CHECK (char_length(item_ref) <= 255),
  price_ref            text CHECK (char_length(price_ref) <= 255),
  plan                 text NOT NULL DEFAULT 'free'
                         CHECK (plan IN ('free', 'starter', 'growth', 'scale')),
  status               text NOT NULL DEFAULT 'free'
                         CHECK (status IN ('free', 'trialing', 'active', 'past_due', 'canceled')),
  period_end           timestamptz,
  cancel_at_period_end boolean NOT NULL DEFAULT false,
  as_of                timestamptz,
  kept_plan            text CHECK (kept_plan IN ('starter', 'growth', 'scale')),
  kept_until           timestamptz,
  due_since            timestamptz,
  price_locked_until   timestamptz,
  updated_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, subscription_ref),
  CHECK ((kept_plan IS NULL) = (kept_until IS NULL)),
  CHECK ((provider = 'paystack') = (currency = 'NGN'))
);
CREATE UNIQUE INDEX billing_account_stripe_customer ON billing_account (customer_ref)
  WHERE provider = 'stripe';

CREATE TABLE billing_checkout (
  id               uuid PRIMARY KEY,
  tenant_id        uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  kind             text NOT NULL CHECK (kind IN ('checkout', 'change')),
  provider         text NOT NULL CHECK (provider IN ('stripe', 'paystack')),
  currency         text NOT NULL CHECK (currency IN ('USD', 'GBP', 'NGN')),
  billing_interval text NOT NULL CHECK (billing_interval IN ('month', 'year')),
  plan             text NOT NULL CHECK (plan IN ('starter', 'growth', 'scale')),
  price_ref        text NOT NULL CHECK (char_length(price_ref) <= 255),
  amount_minor     bigint NOT NULL CHECK (amount_minor > 0),
  partner          boolean NOT NULL DEFAULT false,
  status           text NOT NULL CHECK (status IN ('starting', 'open', 'paid', 'complete',
                     'scheduled', 'expired', 'failed', 'refused')),
  session_ref      text CHECK (char_length(session_ref) <= 255),
  checkout_url     text CHECK (char_length(checkout_url) <= 2048),
  customer_ref     text CHECK (char_length(customer_ref) <= 255),
  subscription_ref text CHECK (char_length(subscription_ref) <= 255),
  starts_at        timestamptz,
  expires_at       timestamptz,
  checked_at       timestamptz,
  created_by       uuid,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, session_ref),
  CHECK ((provider = 'paystack') = (currency = 'NGN'))
);
CREATE UNIQUE INDEX billing_checkout_one_open ON billing_checkout (tenant_id)
  WHERE status IN ('starting', 'open');
CREATE INDEX ON billing_checkout (tenant_id, created_at DESC);
CREATE INDEX ON billing_checkout (provider, subscription_ref) WHERE subscription_ref IS NOT NULL;
CREATE INDEX ON billing_checkout (status, expires_at) WHERE status IN ('starting', 'open');
CREATE INDEX ON billing_checkout (starts_at) WHERE kind = 'change' AND status = 'scheduled';
-- billing_payment_lapsed: the checkouts that lapsed on one plan with no subscription, by lapse
-- (PR #228 review round 8: a sequential scan of every checkout without it).
CREATE INDEX billing_checkout_lapsed ON billing_checkout (provider, price_ref, expires_at)
  WHERE kind = 'checkout' AND status = 'expired' AND subscription_ref IS NULL;

CREATE TABLE billing_invoice (
  tenant_id         uuid NOT NULL,
  provider          text NOT NULL CHECK (provider IN ('stripe', 'paystack')),
  ref               text NOT NULL CHECK (char_length(ref) <= 255),
  number            text CHECK (char_length(number) <= 64),
  status            text NOT NULL CHECK (status IN ('draft', 'open', 'paid', 'uncollectible',
                      'void', 'failed')),
  currency          text NOT NULL CHECK (currency IN ('USD', 'GBP', 'NGN')),
  amount_due_minor  bigint NOT NULL CHECK (amount_due_minor >= 0),
  amount_paid_minor bigint NOT NULL CHECK (amount_paid_minor >= 0),
  period_start      timestamptz,
  period_end        timestamptz,
  issued_at         timestamptz NOT NULL,
  subscription_ref  text CHECK (char_length(subscription_ref) <= 255),
  as_of             timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, provider, ref)
);
CREATE INDEX ON billing_invoice (tenant_id, issued_at DESC);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['billing_account', 'billing_checkout', 'billing_invoice'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I '
                   'USING (tenant_id = app_current_tenant()) '
                   'WITH CHECK (tenant_id = app_current_tenant())', t);
  END LOOP;
END $$;

CREATE POLICY scheduler_read ON billing_checkout FOR SELECT USING (app_scheduler());

GRANT SELECT, INSERT, UPDATE ON billing_account TO {APP_ROLE};
GRANT SELECT, INSERT, UPDATE ON billing_checkout TO {APP_ROLE};
GRANT SELECT, INSERT, UPDATE ON billing_invoice TO {APP_ROLE};

CREATE TABLE billing_event (
  provider     text NOT NULL CHECK (provider IN ('stripe', 'paystack')),
  dedup_key    text NOT NULL CHECK (char_length(dedup_key) <= 255),
  event_type   text NOT NULL CHECK (event_type ~ '^[a-z_.]{{1,100}}$'),
  object_ref   text NOT NULL CHECK (char_length(object_ref) <= 255),
  status       text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'done', 'ignored', 'failed')),
  attempts     integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  outcome      text CHECK (char_length(outcome) <= 64),
  received_at  timestamptz NOT NULL DEFAULT now(),
  processed_at timestamptz,
  PRIMARY KEY (provider, dedup_key)
);
CREATE INDEX billing_event_pending ON billing_event (received_at) WHERE status = 'pending';
GRANT SELECT, INSERT, UPDATE, DELETE ON billing_event TO {APP_ROLE};

CREATE TABLE billing_task (
  id           uuid PRIMARY KEY,
  kind         text NOT NULL
                 CHECK (kind IN ('end_subscription', 'expire_checkout', 'change_plan', 'alert')),
  provider     text NOT NULL CHECK (provider IN ('stripe', 'paystack')),
  ref          text NOT NULL CHECK (char_length(ref) <= 255),
  checkout_id  uuid,
  reason       text NOT NULL CHECK (reason ~ '^[a-z_]{{1,64}}$'),
  status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
  attempts     integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  outcome      text CHECK (char_length(outcome) <= 64),
  not_before   timestamptz NOT NULL DEFAULT now(),
  created_at   timestamptz NOT NULL DEFAULT now(),
  processed_at timestamptz
);
CREATE UNIQUE INDEX billing_task_once ON billing_task (kind, provider, ref, reason)
  WHERE status = 'pending';
CREATE INDEX billing_task_due ON billing_task (not_before) WHERE status = 'pending';
-- Whether our side ended a subscription (service.ENDED_HERE), whatever the task's status (PR
-- #228 review round 8: a sequential scan of the 90 days of tasks without it).
CREATE INDEX billing_task_ended ON billing_task (provider, ref) WHERE kind = 'end_subscription';
GRANT SELECT, INSERT, UPDATE, DELETE ON billing_task TO {APP_ROLE};

CREATE TABLE billing_tombstone (
  provider    text NOT NULL CHECK (provider IN ('stripe', 'paystack')),
  kind        text NOT NULL CHECK (kind IN ('subscription', 'checkout', 'session')),
  ref         text NOT NULL CHECK (char_length(ref) <= 255),
  deletion_id uuid NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (provider, kind, ref)
);
GRANT SELECT, INSERT ON billing_tombstone TO {APP_ROLE};

CREATE FUNCTION billing_owner(p_provider text, p_kind text, p_ref text)
RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT tenant_id FROM (
    SELECT a.tenant_id, 1 AS rank FROM public.billing_account a
    WHERE a.provider = p_provider AND (
      (p_kind = 'subscription' AND a.subscription_ref = p_ref) OR
      (p_kind = 'customer' AND p_provider = 'stripe' AND a.customer_ref = p_ref))
    UNION ALL
    SELECT c.tenant_id, 2 FROM public.billing_checkout c
    WHERE c.provider = p_provider AND (
      (p_kind = 'checkout' AND c.id::text = p_ref) OR
      (p_kind = 'session' AND c.session_ref = p_ref) OR
      (p_kind = 'subscription' AND c.subscription_ref = p_ref) OR
      (p_kind = 'customer' AND p_provider = 'stripe' AND c.customer_ref = p_ref))
  ) found
  ORDER BY rank
  LIMIT 1
$$;
REVOKE ALL ON FUNCTION billing_owner(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_owner(text, text, text) TO {APP_ROLE};

CREATE FUNCTION billing_change_for(p_provider text, p_customer text, p_price text,
                                   p_starts timestamptz, p_created timestamptz)
RETURNS TABLE (tenant_id uuid, id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT c.tenant_id, c.id FROM public.billing_checkout c
  JOIN public.billing_account a ON a.tenant_id = c.tenant_id AND a.provider = c.provider
  WHERE c.provider = p_provider AND c.kind = 'change' AND a.customer_ref = p_customer
    AND c.price_ref = p_price
    AND c.starts_at > p_starts - interval '1 minute'
    AND c.starts_at < p_starts + interval '1 minute'
    AND date_trunc('second', c.created_at) <= p_created
  ORDER BY c.created_at
  LIMIT 2
$$;
REVOKE ALL ON FUNCTION billing_change_for(text, text, text, timestamptz, timestamptz)
  FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_change_for(text, text, text, timestamptz, timestamptz)
  TO {APP_ROLE};

CREATE FUNCTION billing_payment_pending(p_provider text, p_customer text, p_price text,
                                        p_created timestamptz)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.billing_checkout c
    WHERE c.provider = p_provider AND c.kind = 'checkout' AND c.price_ref = p_price
      AND c.status IN ('open', 'paid') AND c.subscription_ref IS NULL
      AND (c.customer_ref IS NULL OR c.customer_ref = p_customer)
      AND date_trunc('second', c.created_at) <= p_created
  )
$$;
REVOKE ALL ON FUNCTION billing_payment_pending(text, text, text, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_payment_pending(text, text, text, timestamptz)
  TO {APP_ROLE};

CREATE FUNCTION billing_payment_lapsed(p_provider text, p_customer text, p_price text,
                                       p_created timestamptz, p_since timestamptz,
                                       p_older integer)
RETURNS TABLE (id uuid, session_ref text, lapsed_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  (SELECT c.id, c.session_ref, coalesce(c.expires_at, c.created_at + interval '30 minutes')
   FROM public.billing_checkout c
   WHERE c.provider = p_provider AND c.kind = 'checkout' AND c.price_ref = p_price
     AND c.status = 'expired' AND c.subscription_ref IS NULL AND c.session_ref IS NOT NULL
     AND (c.customer_ref IS NULL OR c.customer_ref = p_customer)
     AND date_trunc('second', c.created_at) <= p_created
     AND (c.expires_at > p_since
          OR (c.expires_at IS NULL AND c.created_at + interval '30 minutes' > p_since)))
  UNION ALL
  (SELECT c.id, c.session_ref, c.expires_at
   FROM public.billing_checkout c
   WHERE c.provider = p_provider AND c.kind = 'checkout' AND c.price_ref = p_price
     AND c.status = 'expired' AND c.subscription_ref IS NULL AND c.session_ref IS NOT NULL
     AND (c.customer_ref IS NULL OR c.customer_ref = p_customer)
     AND date_trunc('second', c.created_at) <= p_created
     AND p_created > p_since AND c.expires_at <= p_since
   ORDER BY c.expires_at DESC, c.id LIMIT p_older)
  ORDER BY 3 DESC, 1
$$;
REVOKE ALL ON FUNCTION billing_payment_lapsed(text, text, text, timestamptz, timestamptz,
  integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_payment_lapsed(text, text, text, timestamptz, timestamptz,
  integer) TO {APP_ROLE};

-- FORCE row-level security binds the owner too (doadmin on staging is not a superuser): the
-- function, running as the owner, must see every account and checkout to find one's workspace.
DO $$
DECLARE owner_name name := (SELECT tableowner FROM pg_tables
                            WHERE schemaname = 'public' AND tablename = 'billing_account');
BEGIN
  EXECUTE format('ALTER FUNCTION billing_owner(text, text, text) OWNER TO %I', owner_name);
  EXECUTE format('ALTER FUNCTION billing_change_for(text, text, text, timestamptz, '
                 'timestamptz) OWNER TO %I', owner_name);
  EXECUTE format('ALTER FUNCTION billing_payment_pending(text, text, text, timestamptz) '
                 'OWNER TO %I', owner_name);
  EXECUTE format('ALTER FUNCTION billing_payment_lapsed(text, text, text, timestamptz, '
                 'timestamptz, integer) OWNER TO %I', owner_name);
  EXECUTE format('CREATE POLICY billing_account_owner ON billing_account FOR SELECT TO %I '
                 'USING (true)', owner_name);
  EXECUTE format('CREATE POLICY billing_checkout_owner ON billing_checkout FOR SELECT TO %I '
                 'USING (true)', owner_name);
END $$;
"""

DOWNGRADE = """
DROP FUNCTION IF EXISTS billing_payment_lapsed(text, text, text, timestamptz, timestamptz,
  integer);
DROP FUNCTION IF EXISTS billing_payment_pending(text, text, text, timestamptz);
DROP FUNCTION IF EXISTS billing_change_for(text, text, text, timestamptz, timestamptz);
DROP FUNCTION IF EXISTS billing_owner(text, text, text);
DROP TABLE IF EXISTS billing_tombstone;
DROP TABLE IF EXISTS billing_task;
DROP TABLE IF EXISTS billing_event;
DROP TABLE IF EXISTS billing_invoice;
DROP TABLE IF EXISTS billing_checkout;
DROP TABLE IF EXISTS billing_account;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
