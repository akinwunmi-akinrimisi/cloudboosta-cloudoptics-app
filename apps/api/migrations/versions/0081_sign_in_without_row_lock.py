"""Sign-in takes no row lock when nothing about the user changed (ADR-029 §2a).

Every signed-in request calls ``app_user_sign_in()`` (``cloudoptics.identity.deps``). Until now
it always ran ``INSERT ... ON CONFLICT (auth_subject) DO UPDATE``, which locks the user's row
even when the update writes the same values, and the lock lasts until the request's
transaction ends, after the response is sent. A browser's wave of requests from one person
therefore ran one at a time, each holding a pooled connection while it waited, and other
workspaces' requests queued behind them (review of PR #203).

From here the function first reads the row for this subject. When the email (exactly, case
included), the verified flag and the name the token carries (or no name) already match, it
returns the row as it is: no write, no lock. Anything else takes the 0041 path unchanged
(collision policy, release, upsert). The same values are returned either way, and the
function keeps 0041's security: SECURITY DEFINER, the fixed ``search_path``, the table owner
as its owner, EXECUTE for the app role only.

PostgreSQL 16, INSERT: "all rows will be locked when the ON CONFLICT DO UPDATE action is
taken"; explicit locking: FOR NO KEY UPDATE "is also acquired by any UPDATE that does not
acquire a FOR UPDATE lock", and row-level locks "are released at transaction end" (both read
24 Dec 2026).

Revision ID: 0081
Revises: 0080
"""

from cloudoptics.platform.migration_sql import run_sql

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None

APP_ROLE = "cloudoptics_app"
SIGNATURE = "app_user_sign_in(uuid, text, text, text, boolean)"

HEADER = """
CREATE OR REPLACE FUNCTION app_user_sign_in(p_id uuid, p_sub text, p_email text, p_name text,
                                            p_verified boolean)
RETURNS TABLE (id uuid, email text, display_name text, outcome text, released uuid,
               created boolean)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
#variable_conflict use_column
DECLARE
  holder record;
  freed uuid;
"""
MINE = "  mine record;\n"
BEGIN = "BEGIN"

# 0081: a returning user whose details are unchanged is read, not written.
UNCHANGED = """
  SELECT u.id, u.email::text AS email, u.display_name INTO mine FROM public.app_user u
    WHERE u.auth_subject = p_sub
      AND u.email::text = p_email
      AND u.email_verified = p_verified
      AND (p_name IS NULL OR u.display_name IS NOT DISTINCT FROM p_name);
  IF FOUND THEN
    RETURN QUERY SELECT mine.id, mine.email, mine.display_name, 'ok'::text, NULL::uuid, false;
    RETURN;
  END IF;
"""

# 0041's body, word for word.
BODY = """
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
"""

# CREATE OR REPLACE keeps the owner and the grants; stated again so the function's security
# never depends on that.
SECURITY = f"""
REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {SIGNATURE} TO {APP_ROLE};
DO $$
DECLARE tbl_owner name := (SELECT tableowner FROM pg_tables
                           WHERE schemaname = 'public' AND tablename = 'app_user');
BEGIN
  EXECUTE format('ALTER FUNCTION {SIGNATURE} OWNER TO %I', tbl_owner);
END $$;
"""

UPGRADE = HEADER + MINE + BEGIN + UNCHANGED + BODY + SECURITY
DOWNGRADE = HEADER + BEGIN + BODY + SECURITY  # 0041's function again


def upgrade() -> None:
    run_sql(UPGRADE)


def downgrade() -> None:
    run_sql(DOWNGRADE)
