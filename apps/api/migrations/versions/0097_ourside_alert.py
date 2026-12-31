"""OURSIDE-ALERT: staff are emailed when our own AWS access fails (docs/11g RB-34, ADR-029 §8).

Expand only: three new tables, none with a workspace id or anything a workspace wrote; nothing
existing changes. Like ``billing_task`` (0085), they are shared tables: no row-level security,
and the app role's grants are the only limit (test_rls_lint.SHARED_TABLES lists each).

- ``ourside_signal``: what the worker learnt about our own AWS credentials, one row each: a
  check of a connection that AWS refused because of our credentials (a refused renewal of the
  broker's, a code about the credentials that signed the call, or IAM Roles Anywhere failing),
  and each 15-minute check of our credentials by the alert job (``connectors/ourside.py``), refused
  or working. The time, the outcome, the kind, the hop (the call that was refused) and AWS's code
  or the error's type; never a workspace, connection, account, ARN or AWS's message. Rows older
  than 30 days are deleted by the job.
- ``ourside_incident``: one row per failure of our own access that staff were (or are to be)
  told about: when the refusals began, when the job opened it, when a check of our credentials
  worked again (``ended_at``), the kind, hop and code that opened it, and how many workspaces had
  a connection check fail since it began (a count only). At most one is open (a partial UNIQUE
  index), so two runs cannot open two.
- ``staff_notification``: the staff emails sent at most once (``notifications/once.py``'s rules,
  ADR-038 §8, for emails with no workspace): one line per email key and staff address, claimed
  (``sending``) in a transaction of its own before Postmark is called, then ``sent``, ``failed``
  (certainly not sent: the next run tries it again), ``skipped`` (Postmark refused the address
  as inactive) or left ``sending`` when the outcome is unknown (never sent again). The address is
  a staff member's, from the settings; no workspace data.

The app role may read and write these rows (the worker's job, and nothing else, uses them), may
delete only old signals, and may not delete an incident or an email line.

Revision ID: 0097
Revises: 0085
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0097"
down_revision = "0085"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"

UPGRADE = f"""
CREATE TABLE ourside_signal (
  id      uuid PRIMARY KEY,
  at      timestamptz NOT NULL DEFAULT now(),
  outcome text NOT NULL CHECK (outcome IN ('refused', 'ok')),
  kind    text CHECK (kind IN ('broker_credentials', 'roles_anywhere')),
  hop     text NOT NULL CHECK (hop ~ '^[a-z_]{{1,40}}$'),
  code    text CHECK (code ~ '^[A-Za-z0-9 ._-]{{1,64}}$'),
  CHECK ((outcome = 'refused') = (kind IS NOT NULL AND code IS NOT NULL)),
  CHECK (outcome = 'refused' OR (kind IS NULL AND code IS NULL))
);
CREATE INDEX ourside_signal_at ON ourside_signal (at);
GRANT SELECT, INSERT, DELETE ON ourside_signal TO {APP_ROLE};

CREATE TABLE ourside_incident (
  id         uuid PRIMARY KEY,
  started_at timestamptz NOT NULL,
  opened_at  timestamptz NOT NULL,
  ended_at   timestamptz,
  kind       text NOT NULL CHECK (kind IN ('broker_credentials', 'roles_anywhere')),
  hop        text NOT NULL CHECK (hop ~ '^[a-z_]{{1,40}}$'),
  code       text NOT NULL CHECK (code ~ '^[A-Za-z0-9 ._-]{{1,64}}$'),
  workspaces integer NOT NULL DEFAULT 0 CHECK (workspaces >= 0),
  CHECK (opened_at >= started_at),
  CHECK (ended_at IS NULL OR ended_at >= opened_at)
);
CREATE UNIQUE INDEX ourside_incident_one_open ON ourside_incident ((true)) WHERE ended_at IS NULL;
CREATE INDEX ourside_incident_opened ON ourside_incident (opened_at);
GRANT SELECT, INSERT, UPDATE ON ourside_incident TO {APP_ROLE};

CREATE TABLE staff_notification (
  id         uuid PRIMARY KEY,
  dedupe_key text NOT NULL CHECK (char_length(dedupe_key) <= 200),
  recipient  text NOT NULL CHECK (char_length(recipient) <= 320),
  subject    text NOT NULL CHECK (char_length(subject) <= 200),
  status     text NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'skipped')),
  error      text CHECK (char_length(error) <= 500),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (dedupe_key, recipient)
);
GRANT SELECT, INSERT, UPDATE ON staff_notification TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS staff_notification;
DROP TABLE IF EXISTS ourside_incident;
DROP TABLE IF EXISTS ourside_signal;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
