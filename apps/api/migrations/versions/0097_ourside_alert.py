"""OURSIDE-ALERT: staff are emailed when our own AWS access fails (docs/11g RB-34, ADR-029 §8).

Expand only: four new tables, none with a workspace id or anything a workspace wrote; nothing
existing changes. Like ``billing_task`` (0085), they are shared tables: no row-level security,
and the app role's grants are the only limit (test_rls_lint.SHARED_TABLES lists each).

- ``ourside_signal``: what the worker learnt about our own AWS access, one row each: who saw it
  (``source``: the alert job's own call, ``sweep``; a queued connection check, ``check``; a
  renewal of our credentials that failed while the current ones still worked, ``renewal``),
  the time, the outcome (``refused``, ``no_answer`` or, for the sweep only, ``ok``), the kind of
  refusal, the hop (the call) and AWS's code or the error's type; for a check, its job's id in
  the queue, from which the alert counts the workspaces stopped, as RB-34's A2 reads them. Never
  a workspace, connection, account, ARN or AWS's message. Rows older than 30 days are deleted
  by the job.
- ``ourside_incident``: one row per failure of our own access that staff were (or are to be)
  told about: when it began, when the job opened it, when a check of our credentials worked
  again (``ended_at``), the kind (our credentials refused, IAM Roles Anywhere, or AWS not
  answering), hop and code that opened it, how many workspaces had a check stopped by it (a
  count only), and whether a sweep found no staff address to email (``no_recipient``). At most
  one is open (a partial UNIQUE index), so two runs cannot open two.
- ``staff_notification``: the staff emails sent at most once (``notifications/once.py``'s rules,
  ADR-038 §8, for emails with no workspace): one line per email key and staff address, claimed
  (``sending``) in a transaction of its own before Postmark is called, then ``sent``, ``failed``
  (certainly not sent: the next run tries it again), ``skipped`` (Postmark refused the address
  as inactive) or left ``sending`` when the outcome is unknown (never sent again). The address is
  a staff member's, from the settings; no workspace data. Lines are deleted 90 days after they
  were claimed (review N3), so an address removed from the settings goes too.
- ``ourside_sweep``: when each run of the alert job finished, what its own call got and what it
  sent, so a runbook query (RB-34's A4) can tell that the job has stopped running. Rows older
  than 30 days are deleted by the job.

The app role may read, write and delete these rows, except that it may not delete an incident:
the job deletes old signals, sweeps and email lines, and nothing else uses the tables (review N2).
A DELETE limited to old rows by a policy would need row-level security on tables that hold no
workspace's data, where this schema's policies key on the workspace; and it would not stop the
app role from hiding an outage, since the same role writes every row the alert reads.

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
  source  text NOT NULL CHECK (source IN ('sweep', 'check', 'renewal')),
  outcome text NOT NULL CHECK (outcome IN ('ok', 'refused', 'no_answer')),
  kind    text CHECK (kind IN ('broker_credentials', 'roles_anywhere')),
  hop     text NOT NULL CHECK (hop ~ '^[a-z_]{{1,40}}$'),
  code    text CHECK (code ~ '^[A-Za-z0-9 ._-]{{1,64}}$'),
  job_id  bigint,
  CHECK ((outcome = 'refused') = (kind IS NOT NULL)),
  CHECK ((outcome = 'ok') = (code IS NULL)),
  CHECK (outcome <> 'ok' OR source = 'sweep'),
  CHECK (job_id IS NULL OR source = 'check')
);
CREATE INDEX ourside_signal_at ON ourside_signal (at);
GRANT SELECT, INSERT, DELETE ON ourside_signal TO {APP_ROLE};

CREATE TABLE ourside_incident (
  id           uuid PRIMARY KEY,
  started_at   timestamptz NOT NULL,
  opened_at    timestamptz NOT NULL,
  ended_at     timestamptz,
  kind         text NOT NULL
               CHECK (kind IN ('broker_credentials', 'roles_anywhere', 'no_answer')),
  hop          text NOT NULL CHECK (hop ~ '^[a-z_]{{1,40}}$'),
  code         text NOT NULL CHECK (code ~ '^[A-Za-z0-9 ._-]{{1,64}}$'),
  workspaces   integer NOT NULL DEFAULT 0 CHECK (workspaces >= 0),
  no_recipient boolean NOT NULL DEFAULT false,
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
CREATE INDEX staff_notification_created ON staff_notification (created_at);
GRANT SELECT, INSERT, UPDATE, DELETE ON staff_notification TO {APP_ROLE};

CREATE TABLE ourside_sweep (
  id          uuid PRIMARY KEY,
  finished_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  probe       text NOT NULL CHECK (probe IN ('ok', 'refused', 'no_answer')),
  status      text NOT NULL CHECK (status IN ('quiet', 'sent', 'no_recipient')),
  sent        integer NOT NULL DEFAULT 0 CHECK (sent >= 0)
);
CREATE INDEX ourside_sweep_finished ON ourside_sweep (finished_at);
GRANT SELECT, INSERT, DELETE ON ourside_sweep TO {APP_ROLE};
"""

DOWNGRADE = """
DROP TABLE IF EXISTS ourside_sweep;
DROP TABLE IF EXISTS staff_notification;
DROP TABLE IF EXISTS ourside_incident;
DROP TABLE IF EXISTS ourside_signal;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
