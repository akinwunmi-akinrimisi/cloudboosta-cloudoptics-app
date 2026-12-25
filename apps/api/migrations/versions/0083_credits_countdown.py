"""PRD v2 CRD (stage 3b, ADR-030): several credits per balance, and the credits alerts' state.

- ``credit_balance.parts``: each credit an admin entered (``amountUsd``, ``expiresOn``, both
  required: every AWS credit has an expiry date), when entered one by one; NULL when entered as
  one total (``amount_usd`` and ``expires_on``, as before). The API also writes the total and the
  earliest expiry, so the previous release reads a sensible single figure during the deploy
  (expand only, docs/11f §2.4).
- ``credit_alert``: one row per threshold (90, 30 or 7 days before the run-out) per episode.
  ``unseen``: the workspace had a balance before this shipped (seeded here), so a threshold it has
  already passed at its first look is recorded as ``baseline`` and never emailed; ``armed``;
  then ``covered`` (crossed with a tighter one, named by its email), ``due`` (the outbox: to
  send), ``sending``, ``sent``, ``failed`` (tried again at ``next_try_at``), ``gave_up`` or
  ``skipped`` (no admin who gets it, or stale). A re-armed threshold is a new row (``episode``
  + 1), once its far date has held a day (``far_since``: when it was first seen far).
- ``notification_preference`` gains the kind ``credits_alert``: an optional email, on by
  default (PRD v1 FR-NOT-03). Its downgrade removes those preferences first.

``credit_balance`` is FORCE ROW LEVEL SECURITY and the schema owner on the managed cluster is no
superuser and has no BYPASSRLS, so the seed lifts FORCE for itself and puts it back (as 0075);
``credit_alert`` gets FORCE after its seed rows are in.

Revision ID: 0083
Revises: 0089
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0083"
down_revision = "0089"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"
#: A credit that is not an object with an amount (a string or a number) and an expiry date (a
#: string): ``[{}]``, ``[1]``, or one with no ``expiresOn`` or a null one.
BAD_PART = (
    '$[*] ? (@.type() != "object" || !(exists(@.amountUsd)) || !(exists(@.expiresOn))'
    ' || @.expiresOn.type() != "string"'
    ' || !(@.amountUsd.type() == "string" || @.amountUsd.type() == "number"))'
)
#: The kinds before this one (0025).
KINDS = "'weekly_digest', 'anomaly_alert', 'monthly_report', 'commitment_expiry'"

UPGRADE = f"""
ALTER TABLE credit_balance ADD COLUMN parts jsonb
  CHECK (parts IS NULL OR (jsonb_typeof(parts) = 'array'
                           AND jsonb_array_length(parts) BETWEEN 1 AND 20
                           AND NOT jsonb_path_exists(parts, '{BAD_PART}')));

CREATE TABLE credit_alert (
  id          uuid PRIMARY KEY,
  tenant_id   uuid NOT NULL REFERENCES tenant(id) ON DELETE CASCADE,
  threshold   smallint NOT NULL CHECK (threshold IN (90, 30, 7)),
  episode     integer NOT NULL CHECK (episode >= 1),
  status      text NOT NULL CHECK (status IN ('unseen', 'armed', 'baseline', 'covered', 'due',
                'sending', 'sent', 'failed', 'gave_up', 'skipped')),
  days_left   integer CHECK (days_left >= 0),
  run_out_on  date,
  crossed_on  date,
  attempts    smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  next_try_at timestamptz,
  claimed_at  timestamptz,
  sent_at     timestamptz,
  far_since   timestamptz,
  error       text CHECK (char_length(error) <= 500),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, threshold, episode),
  CHECK ((status IN ('unseen', 'armed')) = (crossed_on IS NULL)),
  CHECK ((crossed_on IS NULL) = (run_out_on IS NULL)),
  CHECK ((crossed_on IS NULL) = (days_left IS NULL)),
  CHECK ((status = 'sent') = (sent_at IS NOT NULL))
);
CREATE INDEX ON credit_alert (tenant_id, status)
  WHERE status IN ('due', 'sending', 'failed');

-- Workspaces with a balance already: their first look records what is passed, emails nothing.
ALTER TABLE credit_balance NO FORCE ROW LEVEL SECURITY;
INSERT INTO credit_alert (id, tenant_id, threshold, episode, status)
SELECT gen_random_uuid(), b.tenant_id, t.threshold, 1, 'unseen'
FROM (SELECT DISTINCT tenant_id FROM credit_balance) b
CROSS JOIN (VALUES (90), (30), (7)) AS t (threshold);
ALTER TABLE credit_balance FORCE ROW LEVEL SECURITY;

ALTER TABLE credit_alert ENABLE ROW LEVEL SECURITY;
ALTER TABLE credit_alert FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON credit_alert
  USING (tenant_id = app_current_tenant())
  WITH CHECK (tenant_id = app_current_tenant());
GRANT SELECT, INSERT, UPDATE ON credit_alert TO {APP_ROLE};

ALTER TABLE notification_preference DROP CONSTRAINT notification_preference_kind_check;
ALTER TABLE notification_preference ADD CONSTRAINT notification_preference_kind_check
  CHECK (kind IN ({KINDS}, 'credits_alert'));
"""

# notification_preference is FORCE ROW LEVEL SECURITY: the plain owner lifts it to remove the
# credits_alert rows of every workspace, and puts it back.
DOWNGRADE = f"""
DROP TABLE IF EXISTS credit_alert;
ALTER TABLE credit_balance DROP COLUMN IF EXISTS parts;
ALTER TABLE notification_preference NO FORCE ROW LEVEL SECURITY;
DELETE FROM notification_preference WHERE kind = 'credits_alert';
ALTER TABLE notification_preference FORCE ROW LEVEL SECURITY;
ALTER TABLE notification_preference DROP CONSTRAINT notification_preference_kind_check;
ALTER TABLE notification_preference ADD CONSTRAINT notification_preference_kind_check
  CHECK (kind IN ({KINDS}));
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
