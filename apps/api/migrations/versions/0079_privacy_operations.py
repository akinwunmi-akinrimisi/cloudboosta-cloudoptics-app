"""Privacy operations (PRD v2 stage 3a, ADR-027): account deletion, terms acceptance and the
retention purges that the privacy notice and the DPA describe.

``retention_policy`` holds each data class's retention: whether its purge is enabled, its
period in days and whether it only counts (dry run). It is seeded here with every class
disabled and in dry run, at the periods the PM was recommended (docs/legal/decisions-for-pm.md).
CHECK constraints set a floor per class (the audit log at least 365 days, docs/09 §2.4 "at
least 12 months online"; ADR-027 §2 gives every floor and why). The app role may only read it;
only the owner can change it, which in practice means a reviewed migration. The purge
functions read the period and the switch from this table and take no period from the caller.

``app_user`` gains:

- ``deleted_at`` and ``deleted_subject_hash``: set when the account is erased. The row stays as
  a pseudonymous tombstone (email ``deleted+<id>@deleted.invalid``, no name, sign-in ID
  ``deleted|<id>``), because the audit log's hash chain covers each entry's ``actor_id``
  (ADR-015). ``deleted_subject_hash`` is an HMAC of the old sign-in ID under a key only the
  application holds (``cloudoptics.platform.keys``), and the ID itself is not kept.
  ``app_user_sign_in`` refuses a token for that ID while the sign-in's deletion at the provider
  is pending, and after that any token whose session began before the deletion was confirmed,
  or less than ``clock_skew`` (5 minutes) after it.
- ``sign_in_deleted_at``: when the provider confirmed that deletion (``account_provider_settle``).
  Once the ``sign_in_hashes`` period has passed since then (longer than any session at the
  provider could still be refreshed), the retention purge removes ``deleted_subject_hash`` too
  (UK GDPR Recital 26: the hash is a pseudonym, so personal data).
- ``last_seen_at``: the last sign-in, to the day: ``app_user_sign_in()`` writes it when the
  stored value is a day old or more, once, by the first request of the day's wave; the others
  skip the row rather than wait for its lock (``FOR NO KEY UPDATE SKIP LOCKED``), so 0081's
  path that reads an unchanged user without waiting stays the path for every request (review
  of PR #200). A changed sign-in still writes and waits as in 0081. Existing rows start at now(),
  so nobody's account counts as idle until the retention period has passed after this
  migration.
- ``terms_version`` and ``terms_accepted_at``: the terms a person accepted, and when. The app
  role may update these two columns of its own row only (``app_user_update_self``, 0041).

``account_provider_outbox``: the transactional outbox for deleting an erased person's sign-in
at WorkOS. The erasure and the outbox row commit together; a job then calls WorkOS with no
transaction open, and removes the row once WorkOS answers success or 404, or once an owner
confirms they removed the sign-in by hand (``owner_step``: the row waits for them until then).
The app role has no privilege on the table, only on the three functions that list, claim and
settle a row. Downgrading refuses while a row is pending.

Functions (SECURITY DEFINER, fixed ``search_path``, owned by the table owner, EXECUTE for the
app role only). Each that touches a table under FORCE ROW LEVEL SECURITY turns
``app.retention`` on for its own work and puts back the previous value before it returns
(``set_config(..., true)``: PostgreSQL refuses a CREATE FUNCTION ... SET clause on a custom
parameter to a creator who is not a superuser). The policies that let the owner see those rows
require that setting, so an ad-hoc statement run as the owner sees nothing (ADR-027 §6):

- ``app_user_erase_self(hash)``: erases the signed-in person's own account (``app.user_id``),
  only once they belong to no workspace; the route removes the memberships first.
- ``retention_account_candidates()`` and ``retention_erase_account()``: accounts that belong
  to no workspace and have not signed in for the ``accounts`` period (decision R5).
- ``retention_purge(class, apply)``: one statement per data class (R3, R5's sign-in hashes, R6,
  R8, R11, R12).
- ``audit_retention_chains()`` and ``audit_purge(tenant, apply)``: the audit log's purge (R4).
  ``audit_purge`` writes its own ``audit.purged`` anchor, hashed in SQL over the same canonical
  form as ``cloudoptics.audit.log``, then deletes the prefix. A restrictive policy stops the app
  role from writing an ``audit.purged`` entry itself, in any spelling that reads as one.

Revision ID: 0079
Revises: 0075
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0079"
down_revision = "0075"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"
PURGE_ACTION = "audit.purged"
# The outbox's mark for a sign-in that only an owner can remove (no WorkOS API for it): the row
# stays, and the next try waits this long (an API key set meanwhile then lets the job do it).
OWNER_STEP = "owner_step"
OWNER_STEP_WAIT = "7 days"

# Tables a retention or erasure function reads and deletes from (or updates: funnel_event), as
# the owner, under FORCE ROW LEVEL SECURITY.
RETENTION_TABLES = (
    "notification",
    "invite",
    "connect_invite",
    "funnel_event",
    "site_event",
    "export_job",
    "resource_metric",
)
# (class, decision, seeded period in days, floor, ceiling or None). Seeded disabled and in dry
# run. Floors and ceilings: ADR-027 §2.
POLICIES = (
    ("audit", "R4", 365, 365, None),
    ("accounts", "R5", 30, 30, None),
    # The hash of an erased person's sign-in ID, counted from the provider's confirmation that
    # the sign-in is deleted. The period must be at least the longest session the provider
    # allows (WorkOS: the maximum session length set in its dashboard, RB-14); the floor of 7
    # days keeps a later change from setting it below a plausible session length (ADR-027 §2).
    ("sign_in_hashes", "R5", 30, 7, None),
    ("email_log", "R8", 90, 30, None),
    ("invites", "R11", 30, 7, None),
    ("connect_invites", "R11", 30, 7, None),
    ("signups", "R12", 396, 30, None),
    ("site_visits", "R6", 400, 30, 400),
    ("exports", "R3", 7, 1, 7),
    ("metrics", "R3", 40, 32, 40),
)
FUNCTIONS = (
    "app_user_sign_in(uuid, text, text, text, boolean, bytea, timestamptz, timestamptz)",
    "app_user_erase_self(bytea)",
    "retention_account_candidates(text[], integer)",
    "retention_erase_account(uuid, text[], bytea)",
    "retention_purge(text, boolean)",
    "audit_retention_chains()",
    "audit_purge(uuid, boolean)",
    "account_provider_due(integer)",
    "account_provider_claim(uuid)",
    "account_provider_settle(uuid, boolean, text)",
)
INTERNAL_FUNCTIONS = (
    "app_user_tombstone(uuid, bytea)",
    "retention_cutoff(text)",
    "audit_isoformat(timestamptz)",
)

_CLASSES = ", ".join(f"'{p[0]}'" for p in POLICIES)
_FLOORS = " ".join(f"WHEN '{p[0]}' THEN {p[3]}" for p in POLICIES)
_CEILINGS = " ".join(f"WHEN '{p[0]}' THEN {p[4]}" for p in POLICIES if p[4] is not None)
_SEED = ",\n  ".join(f"('{p[0]}', '{p[1]}', {p[2]})" for p in POLICIES)
_FUNCTION_LIST = ", ".join(f"'{fn}'" for fn in (*FUNCTIONS, *INTERNAL_FUNCTIONS))
_TABLE_LIST = ", ".join(f"'{t}'" for t in RETENTION_TABLES)

# Only inside the functions below, which turn it on for their own work and put back what was
# there before they return, may the owner see rows (ADR-027 §6). PostgreSQL refuses a function
# SET clause on a custom parameter unless its creator is a superuser or holds SET on it
# (guc.c validate_option_array_item), and the managed cluster's owner is neither, so the
# functions call set_config(..., is_local => true) instead: an error ends the transaction or
# subtransaction, which undoes it too.
ON = "current_setting('app.retention', true) = 'on'"
OPEN = "PERFORM set_config('app.retention', 'on', true);"
CLOSE = "PERFORM set_config('app.retention', coalesce(was, ''), true);"
WAS = "was text := current_setting('app.retention', true);"
# The function header every retention or erasure function shares.
DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"

TABLES = f"""
ALTER TABLE app_user
  ADD COLUMN deleted_at timestamptz,
  ADD COLUMN deleted_subject_hash bytea CHECK (octet_length(deleted_subject_hash) = 32),
  ADD COLUMN sign_in_deleted_at timestamptz,
  ADD COLUMN last_seen_at timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN terms_version text CHECK (length(terms_version) BETWEEN 1 AND 40),
  ADD COLUMN terms_accepted_at timestamptz,
  ADD CONSTRAINT app_user_terms_together
    CHECK ((terms_version IS NULL) = (terms_accepted_at IS NULL)),
  -- The hash and the provider's confirmation exist only on a tombstone, and a tombstone keeps
  -- its hash until that confirmation (then the sign_in_hashes purge may remove it).
  ADD CONSTRAINT app_user_deleted_hash
    CHECK (deleted_at IS NOT NULL OR (deleted_subject_hash IS NULL
                                       AND sign_in_deleted_at IS NULL)),
  ADD CONSTRAINT app_user_deleted_hash_kept
    CHECK (deleted_at IS NULL OR deleted_subject_hash IS NOT NULL
           OR sign_in_deleted_at IS NOT NULL);
CREATE INDEX app_user_idle_idx ON app_user (last_seen_at) WHERE deleted_at IS NULL;
CREATE INDEX app_user_deleted_subject_idx ON app_user (deleted_subject_hash)
  WHERE deleted_subject_hash IS NOT NULL;
GRANT UPDATE (terms_version, terms_accepted_at) ON app_user TO {APP_ROLE};

CREATE TABLE retention_policy (
  data_class  text PRIMARY KEY CHECK (data_class IN ({_CLASSES})),
  decision    text NOT NULL,
  enabled     boolean NOT NULL DEFAULT false,
  period_days integer NOT NULL,
  dry_run     boolean NOT NULL DEFAULT true,
  CONSTRAINT retention_policy_floor
    CHECK (period_days >= CASE data_class {_FLOORS} END),
  CONSTRAINT retention_policy_ceiling
    CHECK (period_days <= CASE data_class {_CEILINGS} ELSE 36500 END)
);
INSERT INTO retention_policy (data_class, decision, period_days) VALUES
  {_SEED};
GRANT SELECT ON retention_policy TO {APP_ROLE};

CREATE TABLE account_provider_outbox (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         uuid NOT NULL REFERENCES app_user(id),
  subject         text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  attempts        integer NOT NULL DEFAULT 0,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_error      text CHECK (length(last_error) <= 100)
);
CREATE INDEX account_provider_outbox_due ON account_provider_outbox (next_attempt_at);
"""

SIGN_IN = """
-- 0081's sign-in (0041's, with a path that reads an unchanged user without writing), now also
-- recording the last sign-in and refusing the tokens of an erased account. p_subject_hash is
-- the HMAC of p_sub that the erasure stored on the tombstone (cloudoptics.platform.keys: the
-- tombstone no longer holds p_sub itself). p_issued_at is the token's iat (RFC 7519 §4.1.6),
-- p_auth_time its auth_time, each NULL when the token has none. WorkOS: auth_time is the time
-- "of the user's most recent active authentication", and "token refresh does not advance it"
-- (AuthKit sessions, read 25 Dec 2026), as OIDC Core 1.0 §12.2 has it; a refreshed token's
-- iat is new.
-- A matching tombstone refuses the token:
-- - while the deletion of the sign-in at the provider is pending (sign_in_deleted_at NULL: the
--   tombstone and its outbox row are written together, and account_provider_settle removes the
--   row and sets sign_in_deleted_at together), because until then the provider may still
--   refresh the person's sessions;
-- - after that, when the token's session began before the confirmation or less than
--   clock_skew after it: auth_time when the token has it, else iat; a token with neither
--   counts as before. clock_skew: iat and auth_time come from the provider's clock and
--   sign_in_deleted_at from ours, so a session begun just before the confirmation can carry a
--   time just after it (ADR-027 §4).
-- last_seen_at: an unchanged user still takes 0081's read-only path, which writes
-- last_seen_at only when it is a day old or more (seen_every), and then without waiting: the
-- first request of the day's page-load wave locks and writes the row, and the others, reading
-- the same day-old value, skip it rather than queue behind that lock (SKIP LOCKED: "any
-- selected rows that cannot be immediately locked are skipped"). FOR NO KEY UPDATE, the lock
-- any UPDATE of a non-key column takes, does not block a foreign key check (FOR KEY SHARE);
-- FOR UPDATE would. Under READ COMMITTED a row written meanwhile is re-checked against the
-- WHERE clause ("the updated version of the row"), so it is not written twice. PostgreSQL 16:
-- SELECT, The Locking Clause; explicit locking 13.3.2; transaction isolation 13.2.1 (read 25
-- Dec 2026). A request that skips writes nothing. The function runs as the table's owner
-- (SECURITY DEFINER) and app_user is not FORCE RLS (0041), so no policy applies to the lock or
-- the write, as for the upsert below.
DROP FUNCTION app_user_sign_in(uuid, text, text, text, boolean);
CREATE FUNCTION app_user_sign_in(p_id uuid, p_sub text, p_email text, p_name text,
                                 p_verified boolean, p_subject_hash bytea,
                                 p_issued_at timestamptz, p_auth_time timestamptz)
RETURNS TABLE (id uuid, email text, display_name text, outcome text, released uuid,
               created boolean)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
#variable_conflict use_column
DECLARE
  clock_skew CONSTANT interval := interval '5 minutes';
  seen_every CONSTANT interval := interval '1 day';
  holder record;
  freed uuid;
  mine record;
  began timestamptz := coalesce(p_auth_time, p_issued_at);
BEGIN
  IF EXISTS (SELECT 1 FROM public.app_user u
             WHERE u.deleted_subject_hash = p_subject_hash
               AND (u.sign_in_deleted_at IS NULL
                    OR began IS NULL
                    OR began < u.sign_in_deleted_at + clock_skew)) THEN
    RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'account_deleted'::text,
      NULL::uuid, false;
    RETURN;
  END IF;
  -- 0081: a returning user whose details are unchanged is read, not written (last_seen_at
  -- apart: once a day, by one request, and never waited for).
  SELECT u.id, u.email::text AS email, u.display_name INTO mine FROM public.app_user u
    WHERE u.auth_subject = p_sub
      AND u.email::text = p_email
      AND u.email_verified = p_verified
      AND (p_name IS NULL OR u.display_name IS NOT DISTINCT FROM p_name);
  IF FOUND THEN
    UPDATE public.app_user u SET last_seen_at = now()
      WHERE u.id = (SELECT v.id FROM public.app_user v
                    WHERE v.id = mine.id AND v.last_seen_at <= now() - seen_every
                    FOR NO KEY UPDATE SKIP LOCKED);
    RETURN QUERY SELECT mine.id, mine.email, mine.display_name, 'ok'::text, NULL::uuid, false;
    RETURN;
  END IF;
  -- Anything else writes the subject's row: wait for it first (an erasure in progress holds
  -- it, app_user_tombstone), then check the tombstone again against what has committed since.
  -- Otherwise a sign-in that passed the check above just before an erasure committed waits at
  -- the upsert below and then, the sign-in ID gone from the row, inserts a new account with
  -- the erased person's email and name (found checking the review of PR #200).
  PERFORM 1 FROM public.app_user u WHERE u.auth_subject = p_sub FOR NO KEY UPDATE;
  IF EXISTS (SELECT 1 FROM public.app_user u
             WHERE u.deleted_subject_hash = p_subject_hash
               AND (u.sign_in_deleted_at IS NULL
                    OR began IS NULL
                    OR began < u.sign_in_deleted_at + clock_skew)) THEN
    RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'account_deleted'::text,
      NULL::uuid, false;
    RETURN;
  END IF;
  SELECT u.id, u.email_verified INTO holder FROM public.app_user u
    WHERE u.email = p_email::citext AND u.auth_subject <> p_sub FOR UPDATE;
  IF FOUND THEN
    IF NOT p_verified OR holder.email_verified THEN
      RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'email_in_use'::text, NULL::uuid,
        false;
      RETURN;
    END IF;
    UPDATE public.app_user u
      SET email = 'released+' || holder.id::text || '@email-released.invalid',
          email_verified = false
      WHERE u.id = holder.id;
    freed := holder.id;
  END IF;
  BEGIN
    RETURN QUERY
      INSERT INTO public.app_user AS u (id, email, display_name, auth_subject, email_verified)
      VALUES (p_id, p_email, p_name, p_sub, p_verified)
      ON CONFLICT (auth_subject) DO UPDATE SET email = EXCLUDED.email,
        email_verified = EXCLUDED.email_verified,
        display_name = COALESCE(EXCLUDED.display_name, u.display_name),
        last_seen_at = now()
      RETURNING u.id, u.email::text, u.display_name, 'ok'::text, freed, (u.xmax = 0);
  EXCEPTION WHEN unique_violation THEN
    -- Another sign-in took the email between the check and the insert.
    RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'email_in_use'::text, freed, false;
  END;
END $$;
"""

ERASURE = f"""
-- The tombstone: not callable by the app role, only through the two functions below. In one
-- transaction it removes the person's invitations (the workspace invitations they accepted or
-- that are addressed to their email, and the cloud-connect invitations addressed to it),
-- queues the deletion of their sign-in at the provider (the outbox row carries the old sign-in
-- ID, which the row itself no longer keeps) and blanks the account.
CREATE FUNCTION app_user_tombstone(p_user uuid, p_subject_hash bytea) RETURNS uuid
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  {WAS}
  old record;
  queued uuid;
BEGIN
  {OPEN}
  IF EXISTS (SELECT 1 FROM public.membership m WHERE m.user_id = p_user) THEN
    RAISE EXCEPTION 'the account still belongs to a workspace' USING ERRCODE = '55000';
  END IF;
  IF p_subject_hash IS NULL THEN
    RAISE EXCEPTION 'the sign-in ID hash is required' USING ERRCODE = '22004';
  END IF;
  SELECT u.email, u.auth_subject INTO old FROM public.app_user u
    WHERE u.id = p_user AND u.deleted_at IS NULL FOR UPDATE;
  IF NOT FOUND THEN
    {CLOSE}
    RETURN NULL;
  END IF;
  DELETE FROM public.invite i WHERE i.accepted_by = p_user OR i.email = old.email;
  DELETE FROM public.connect_invite c WHERE c.email = old.email;
  INSERT INTO public.account_provider_outbox (user_id, subject)
    VALUES (p_user, old.auth_subject) RETURNING id INTO queued;
  UPDATE public.app_user u
    SET email = 'deleted+' || u.id::text || '@deleted.invalid',
        display_name = NULL,
        auth_subject = 'deleted|' || u.id::text,
        email_verified = false,
        mfa_enabled = false,
        terms_version = NULL,
        terms_accepted_at = NULL,
        deleted_subject_hash = p_subject_hash,
        deleted_at = now()
    WHERE u.id = p_user;
  {CLOSE}
  RETURN queued;
END $$;

CREATE FUNCTION app_user_erase_self(p_subject_hash bytea) RETURNS uuid
LANGUAGE sql VOLATILE {DEFINER} AS $$
  SELECT public.app_user_tombstone(public.app_current_user(), p_subject_hash)
$$;

-- A class's cutoff, or NULL when its purge is not enabled in retention_policy.
CREATE FUNCTION retention_cutoff(p_class text) RETURNS timestamptz
LANGUAGE sql STABLE {DEFINER} AS $$
  SELECT now() - make_interval(days => p.period_days) FROM public.retention_policy p
  WHERE p.data_class = p_class AND p.enabled
$$;

CREATE FUNCTION retention_account_candidates(p_keep text[], p_limit integer)
RETURNS TABLE (id uuid, auth_subject text)
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  {WAS}
  cut timestamptz := public.retention_cutoff('accounts');
BEGIN
  IF cut IS NULL THEN
    RETURN;  -- the accounts purge is not enabled
  END IF;
  {OPEN}
  RETURN QUERY
    SELECT u.id, u.auth_subject FROM public.app_user u
    WHERE u.deleted_at IS NULL AND u.last_seen_at < cut
      AND NOT (lower(u.email::text) = ANY (coalesce(p_keep, '{{}}'::text[])))
      AND NOT EXISTS (SELECT 1 FROM public.membership m WHERE m.user_id = u.id)
    ORDER BY u.last_seen_at, u.id
    LIMIT p_limit;
  {CLOSE}
END $$;

-- Erases one idle account if it still qualifies and the policy is enabled and not a dry run.
CREATE FUNCTION retention_erase_account(p_user uuid, p_keep text[], p_subject_hash bytea)
RETURNS uuid
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.retention_policy p
                 WHERE p.data_class = 'accounts' AND p.enabled AND NOT p.dry_run) THEN
    RETURN NULL;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.retention_account_candidates(p_keep, 2147483647) c WHERE c.id = p_user
  ) THEN
    RETURN NULL;  -- signed in, joined a workspace or was erased since the list was read
  END IF;
  RETURN public.app_user_tombstone(p_user, p_subject_hash);
END $$;
"""

PURGES = f"""
-- outcome: 'disabled' (nothing done), 'counted' (dry run: the policy's or the caller's) or
-- 'removed'. The period comes from retention_policy only.
CREATE FUNCTION retention_purge(p_class text, p_apply boolean)
RETURNS TABLE (outcome text, period_days integer, cutoff timestamptz, affected bigint)
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  {WAS}
  pol record;
  cut timestamptz;
  apply boolean;
  n bigint;
BEGIN
  SELECT p.enabled, p.period_days, p.dry_run INTO pol FROM public.retention_policy p
    WHERE p.data_class = p_class AND p_class NOT IN ('audit', 'accounts');
  IF NOT FOUND THEN
    RAISE EXCEPTION 'unknown retention class' USING ERRCODE = '22023';
  END IF;
  IF NOT pol.enabled THEN
    RETURN QUERY SELECT 'disabled'::text, pol.period_days, NULL::timestamptz, 0::bigint;
    RETURN;
  END IF;
  cut := now() - make_interval(days => pol.period_days);
  apply := coalesce(p_apply, false) AND NOT pol.dry_run;
  {OPEN}
  CASE p_class
  WHEN 'email_log' THEN
    IF apply THEN
      DELETE FROM public.notification WHERE created_at < cut;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.notification WHERE created_at < cut;
    END IF;
  WHEN 'invites' THEN
    -- An invitation ends when it is accepted, revoked or expires, whichever is first.
    IF apply THEN
      DELETE FROM public.invite WHERE LEAST(accepted_at, revoked_at, expires_at) < cut;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.invite
        WHERE LEAST(accepted_at, revoked_at, expires_at) < cut;
    END IF;
  WHEN 'connect_invites' THEN
    IF apply THEN
      DELETE FROM public.connect_invite WHERE LEAST(connected_at, revoked_at, expires_at) < cut;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.connect_invite
        WHERE LEAST(connected_at, revoked_at, expires_at) < cut;
    END IF;
  WHEN 'sign_in_hashes' THEN
    -- The hash of an erased person's sign-in ID, once the provider confirmed the sign-in's
    -- deletion longer ago than the period; the tombstone stays (ADR-015).
    IF apply THEN
      UPDATE public.app_user SET deleted_subject_hash = NULL
        WHERE sign_in_deleted_at < cut AND deleted_subject_hash IS NOT NULL;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.app_user
        WHERE sign_in_deleted_at < cut AND deleted_subject_hash IS NOT NULL;
    END IF;
  WHEN 'signups' THEN
    -- Totals only: the step stays (so the funnel counts it once and never again), the person
    -- and the campaign go.
    IF apply THEN
      UPDATE public.funnel_event SET user_id = NULL, source = NULL, medium = NULL,
        campaign = NULL, content = NULL, term = NULL, ref = NULL, landing_path = NULL
        WHERE occurred_at < cut
          AND num_nonnulls(user_id, source, medium, campaign, content, term, ref,
                           landing_path) > 0;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.funnel_event
        WHERE occurred_at < cut
          AND num_nonnulls(user_id, source, medium, campaign, content, term, ref,
                           landing_path) > 0;
    END IF;
  WHEN 'site_visits' THEN
    IF apply THEN
      DELETE FROM public.site_event WHERE occurred_at < cut;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.site_event WHERE occurred_at < cut;
    END IF;
  WHEN 'exports' THEN
    IF apply THEN
      DELETE FROM public.export_job WHERE created_at < cut;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.export_job WHERE created_at < cut;
    END IF;
  WHEN 'metrics' THEN
    -- Daily rows: a day is kept while it is on or after the cutoff's UTC date.
    IF apply THEN
      DELETE FROM public.resource_metric WHERE day < (cut AT TIME ZONE 'UTC')::date;
      GET DIAGNOSTICS n = ROW_COUNT;
    ELSE
      SELECT count(*) INTO n FROM public.resource_metric
        WHERE day < (cut AT TIME ZONE 'UTC')::date;
    END IF;
  END CASE;
  {CLOSE}
  RETURN QUERY SELECT CASE WHEN apply THEN 'removed' ELSE 'counted' END, pol.period_days, cut, n;
END $$;

-- The audit chains (tenant ids; NULL is the platform chain) with entries older than the
-- audit period; none while the audit purge is not enabled.
CREATE FUNCTION audit_retention_chains() RETURNS TABLE (tenant_id uuid)
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  {WAS}
  cut timestamptz := public.retention_cutoff('audit');
BEGIN
  IF cut IS NULL THEN
    RETURN;
  END IF;
  {OPEN}
  RETURN QUERY SELECT DISTINCT a.tenant_id FROM public.audit_log a WHERE a.occurred_at < cut;
  {CLOSE}
END $$;
"""

# The anchor's canonical form must equal cloudoptics.audit.log._canonical of the row as
# verify_chain reads it back: json.dumps(sort_keys=True, separators=(",", ":")), every value
# here ASCII (digits, hex, a UUID, ISO 8601 times), times as Python's datetime.isoformat() in
# UTC: no fraction when the microseconds are 0, else six digits, then "+00:00".
AUDIT_PURGE = f"""
CREATE FUNCTION audit_isoformat(p_at timestamptz) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT to_char(p_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN to_char(p_at AT TIME ZONE 'UTC', 'US') = '000000' THEN ''
            ELSE '.' || to_char(p_at AT TIME ZONE 'UTC', 'US') END
    || '+00:00'
$$;

CREATE FUNCTION audit_purge(p_tenant uuid, p_apply boolean)
RETURNS TABLE (outcome text, affected bigint, through_id bigint)
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  {WAS}
  pol record;
  cut timestamptz;
  through record;
  n bigint;
  previous bigint;
  head bytea;
  stamped_at timestamptz := now();
  older text;
  stamp text;
  anchor jsonb;
  canonical text;
  deleted bigint;
BEGIN
  SELECT p.enabled, p.period_days, p.dry_run INTO pol FROM public.retention_policy p
    WHERE p.data_class = 'audit';
  IF NOT coalesce(pol.enabled, false) THEN
    RETURN QUERY SELECT 'disabled'::text, 0::bigint, NULL::bigint;
    RETURN;
  END IF;
  cut := now() - make_interval(days => pol.period_days);
  IF cut > now() - interval '365 days' THEN  -- the table's CHECK already says so
    RAISE EXCEPTION 'audit entries younger than 365 days are never purged'
      USING ERRCODE = '22023';
  END IF;
  -- The writer's lock (cloudoptics.audit.log.record): nothing is appended meanwhile.
  PERFORM pg_advisory_xact_lock(
    hashtextextended('audit:' || coalesce(p_tenant::text, 'platform'), 0));
  {OPEN}
  -- The newest entry of the chain's oldest stretch that is entirely before the cutoff.
  SELECT a.id, a.row_hash INTO through FROM public.audit_log a
    WHERE a.tenant_id IS NOT DISTINCT FROM p_tenant AND a.occurred_at < cut
      AND a.id < coalesce((SELECT min(b.id) FROM public.audit_log b
                           WHERE b.tenant_id IS NOT DISTINCT FROM p_tenant
                             AND b.occurred_at >= cut), 9223372036854775807)
    ORDER BY a.id DESC LIMIT 1;
  IF through.id IS NULL THEN
    {CLOSE}
    RETURN QUERY SELECT 'nothing'::text, 0::bigint, NULL::bigint;
    RETURN;
  END IF;
  SELECT count(*) INTO n FROM public.audit_log a
    WHERE a.tenant_id IS NOT DISTINCT FROM p_tenant AND a.id <= through.id;
  IF NOT coalesce(p_apply, false) OR pol.dry_run THEN
    {CLOSE}
    RETURN QUERY SELECT 'counted'::text, n, through.id;
    RETURN;
  END IF;
  SELECT (a.after ->> 'totalPurged')::bigint INTO previous FROM public.audit_log a
    WHERE a.tenant_id IS NOT DISTINCT FROM p_tenant AND a.action = '{PURGE_ACTION}'
    ORDER BY a.id DESC LIMIT 1;
  SELECT a.row_hash INTO head FROM public.audit_log a
    WHERE a.tenant_id IS NOT DISTINCT FROM p_tenant ORDER BY a.id DESC LIMIT 1;
  older := public.audit_isoformat(cut);
  stamp := public.audit_isoformat(stamped_at);
  previous := coalesce(previous, 0) + n;
  anchor := jsonb_build_object('throughId', through.id,
                               'throughHash', encode(through.row_hash, 'hex'),
                               'count', n, 'totalPurged', previous, 'olderThan', older);
  canonical := '{{"action":"{PURGE_ACTION}","actor_id":null,"actor_type":"system","after":'
    || '{{"count":' || n || ',"olderThan":"' || older
    || '","throughHash":"' || encode(through.row_hash, 'hex')
    || '","throughId":' || through.id || ',"totalPurged":' || previous
    || '}},"before":null,"occurred_at":"' || stamp
    || '","target_id":null,"target_type":"audit_log","tenant_id":'
    || CASE WHEN p_tenant IS NULL THEN 'null' ELSE '"' || p_tenant::text || '"' END || '}}';
  INSERT INTO public.audit_log (tenant_id, actor_type, action, target_type, after,
                                occurred_at, prev_hash, row_hash)
    VALUES (p_tenant, 'system', '{PURGE_ACTION}', 'audit_log', anchor, stamped_at, head,
            sha256(coalesce(head, ''::bytea) || convert_to(canonical, 'UTF8')));
  DELETE FROM public.audit_log a
    WHERE a.tenant_id IS NOT DISTINCT FROM p_tenant AND a.id <= through.id;
  GET DIAGNOSTICS deleted = ROW_COUNT;
  IF deleted IS DISTINCT FROM n THEN
    RAISE EXCEPTION 'the purge does not match its anchor' USING ERRCODE = '55000';
  END IF;
  {CLOSE}
  RETURN QUERY SELECT 'removed'::text, deleted, through.id;
END $$;
"""

OUTBOX = f"""
-- Rows due for a try, oldest first.
CREATE FUNCTION account_provider_due(p_limit integer) RETURNS SETOF uuid
LANGUAGE sql STABLE {DEFINER} AS $$
  SELECT o.id FROM public.account_provider_outbox o WHERE o.next_attempt_at <= now()
  ORDER BY o.next_attempt_at, o.id LIMIT p_limit
$$;

-- Take a row that is due for one try: the next try is pushed 10 minutes out (a lease), so the
-- sweep does not queue it again while this one runs. A row still in its backoff is not taken.
-- The row lock lasts only for this statement's transaction, which the caller commits before
-- calling the provider.
CREATE FUNCTION account_provider_claim(p_id uuid) RETURNS TABLE (user_id uuid, subject text)
LANGUAGE sql VOLATILE {DEFINER} AS $$
  UPDATE public.account_provider_outbox o
    SET attempts = o.attempts + 1, next_attempt_at = now() + interval '10 minutes'
    WHERE o.id = p_id AND o.next_attempt_at <= now()
    RETURNING o.user_id, o.subject
$$;

-- Done (the provider deleted the sign-in, or an owner removed it by hand): the row goes and the
-- account records when (sign_in_deleted_at). Not done: the next try backs off (1, 2, 4 ...
-- minutes, at most a day), or waits {OWNER_STEP_WAIT} for an owner ('{OWNER_STEP}'). Returns
-- the account's id, or NULL when there was no such row.
CREATE FUNCTION account_provider_settle(p_id uuid, p_done boolean, p_error text)
RETURNS uuid
LANGUAGE plpgsql VOLATILE {DEFINER} AS $$
DECLARE
  who uuid;
BEGIN
  IF p_done THEN
    DELETE FROM public.account_provider_outbox o WHERE o.id = p_id RETURNING o.user_id INTO who;
    UPDATE public.app_user u SET sign_in_deleted_at = now() WHERE u.id = who;
  ELSE
    UPDATE public.account_provider_outbox o
      SET last_error = left(p_error, 100),
          next_attempt_at = now() + CASE
            WHEN p_error = '{OWNER_STEP}' THEN interval '{OWNER_STEP_WAIT}'
            ELSE LEAST(interval '1 minute' * power(2, LEAST(o.attempts, 11)), interval '1 day')
          END
      WHERE o.id = p_id
      RETURNING o.user_id INTO who;
  END IF;
  RETURN who;
END $$;
"""

OWNERSHIP = f"""
-- Restrictive: whatever else allows an insert, the app role never writes a purge anchor; only
-- audit_purge() (as the owner) does. Compared after lower case and with everything but letters
-- and dots removed, so no spelling that reads as one ('audit.purged ', 'Audit.Purged', ...) is
-- written either.
CREATE POLICY audit_no_forged_anchor ON audit_log AS RESTRICTIVE FOR INSERT TO {APP_ROLE}
  WITH CHECK (regexp_replace(lower(action), '[^a-z.]', '', 'g') NOT LIKE '{PURGE_ACTION}%');

DO $$
DECLARE
  fn text;
  tbl text;
  owner_of name;
BEGIN
  FOREACH fn IN ARRAY ARRAY[{_FUNCTION_LIST}] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO %I', fn,
      (SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = 'app_user'));
  END LOOP;
  FOREACH tbl IN ARRAY ARRAY[{_TABLE_LIST}] LOOP
    owner_of := (SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = tbl);
    EXECUTE format('CREATE POLICY %I ON %I FOR ALL TO %I USING (%s) WITH CHECK (%s)',
                   tbl || '_owner_retention', tbl, owner_of, $q${ON}$q$, $q${ON}$q$);
  END LOOP;
  owner_of := (SELECT tableowner FROM pg_tables
               WHERE schemaname = 'public' AND tablename = 'membership');
  EXECUTE format('CREATE POLICY membership_owner_read ON membership FOR SELECT TO %I '
                 'USING (%s)', owner_of, $q${ON}$q$);
  owner_of := (SELECT tableowner FROM pg_tables
               WHERE schemaname = 'public' AND tablename = 'audit_log');
  EXECUTE format('CREATE POLICY audit_owner_read ON audit_log FOR SELECT TO %I USING (%s)',
                 owner_of, $q${ON}$q$);
  EXECUTE format('CREATE POLICY audit_owner_purge ON audit_log FOR DELETE TO %I USING (%s)',
                 owner_of, $q${ON}$q$);
  EXECUTE format('CREATE POLICY audit_owner_anchor ON audit_log FOR INSERT TO %I '
                 'WITH CHECK (%s AND action = %L)', owner_of, $q${ON}$q$, '{PURGE_ACTION}');
END $$;
"""

UPGRADE = TABLES + SIGN_IN + ERASURE + PURGES + AUDIT_PURGE + OUTBOX + OWNERSHIP
for _fn in FUNCTIONS:
    UPGRADE += f"""
REVOKE ALL ON FUNCTION {_fn} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {_fn} TO {APP_ROLE};
"""
for _fn in INTERNAL_FUNCTIONS:
    UPGRADE += f"\nREVOKE ALL ON FUNCTION {_fn} FROM PUBLIC;\n"

_DROP_POLICIES = "\n".join(
    f"DROP POLICY IF EXISTS {t}_owner_retention ON {t};" for t in RETENTION_TABLES
)
_DROP_FUNCTIONS = "\n".join(
    f"DROP FUNCTION IF EXISTS {fn};" for fn in (*FUNCTIONS, *INTERNAL_FUNCTIONS)
)

DOWNGRADE = f"""
-- The outbox row is the only record of which provider user is still to be deleted.
DO $$
DECLARE
  pending bigint := (SELECT count(*) FROM account_provider_outbox);
BEGIN
  IF pending > 0 THEN
    RAISE EXCEPTION '% sign-in deletion(s) pending in account_provider_outbox (RB-14)', pending
      USING ERRCODE = '55000';
  END IF;
END $$;
DROP POLICY IF EXISTS audit_owner_anchor ON audit_log;
DROP POLICY IF EXISTS audit_owner_purge ON audit_log;
DROP POLICY IF EXISTS audit_owner_read ON audit_log;
DROP POLICY IF EXISTS membership_owner_read ON membership;
DROP POLICY IF EXISTS audit_no_forged_anchor ON audit_log;
{_DROP_POLICIES}
{_DROP_FUNCTIONS}

-- 0081's function again: 0041's, with the read-only path for an unchanged user.
CREATE FUNCTION app_user_sign_in(p_id uuid, p_sub text, p_email text, p_name text,
                                 p_verified boolean)
RETURNS TABLE (id uuid, email text, display_name text, outcome text, released uuid,
               created boolean)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
#variable_conflict use_column
DECLARE
  holder record;
  freed uuid;
  mine record;
BEGIN
  SELECT u.id, u.email::text AS email, u.display_name INTO mine FROM public.app_user u
    WHERE u.auth_subject = p_sub
      AND u.email::text = p_email
      AND u.email_verified = p_verified
      AND (p_name IS NULL OR u.display_name IS NOT DISTINCT FROM p_name);
  IF FOUND THEN
    RETURN QUERY SELECT mine.id, mine.email, mine.display_name, 'ok'::text, NULL::uuid, false;
    RETURN;
  END IF;

  SELECT u.id, u.email_verified INTO holder FROM public.app_user u
    WHERE u.email = p_email::citext AND u.auth_subject <> p_sub FOR UPDATE;
  IF FOUND THEN
    IF NOT p_verified OR holder.email_verified THEN
      RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'email_in_use'::text, NULL::uuid,
        false;
      RETURN;
    END IF;
    UPDATE public.app_user u
      SET email = 'released+' || holder.id::text || '@email-released.invalid',
          email_verified = false
      WHERE u.id = holder.id;
    freed := holder.id;
  END IF;
  BEGIN
    RETURN QUERY
      INSERT INTO public.app_user AS u (id, email, display_name, auth_subject, email_verified)
      VALUES (p_id, p_email, p_name, p_sub, p_verified)
      ON CONFLICT (auth_subject) DO UPDATE SET email = EXCLUDED.email,
        email_verified = EXCLUDED.email_verified,
        display_name = COALESCE(EXCLUDED.display_name, u.display_name)
      RETURNING u.id, u.email::text, u.display_name, 'ok'::text, freed, (u.xmax = 0);
  EXCEPTION WHEN unique_violation THEN
    -- Another sign-in took the email between the check and the insert.
    RETURN QUERY SELECT NULL::uuid, NULL::text, NULL::text, 'email_in_use'::text, freed, false;
  END;
END $$;
REVOKE ALL ON FUNCTION app_user_sign_in(uuid, text, text, text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_user_sign_in(uuid, text, text, text, boolean) TO {APP_ROLE};
DO $$
BEGIN
  EXECUTE format('ALTER FUNCTION app_user_sign_in(uuid, text, text, text, boolean) OWNER TO %I',
    (SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = 'app_user'));
END $$;

DROP TABLE IF EXISTS account_provider_outbox;
DROP TABLE IF EXISTS retention_policy;
REVOKE UPDATE (terms_version, terms_accepted_at) ON app_user FROM {APP_ROLE};
DROP INDEX IF EXISTS app_user_deleted_subject_idx;
DROP INDEX IF EXISTS app_user_idle_idx;
ALTER TABLE app_user DROP CONSTRAINT IF EXISTS app_user_deleted_hash_kept,
  DROP CONSTRAINT IF EXISTS app_user_deleted_hash,
  DROP CONSTRAINT IF EXISTS app_user_terms_together,
  DROP COLUMN IF EXISTS terms_accepted_at, DROP COLUMN IF EXISTS terms_version,
  DROP COLUMN IF EXISTS last_seen_at, DROP COLUMN IF EXISTS sign_in_deleted_at,
  DROP COLUMN IF EXISTS deleted_subject_hash, DROP COLUMN IF EXISTS deleted_at;
"""


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
