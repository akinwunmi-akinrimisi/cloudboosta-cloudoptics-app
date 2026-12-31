"""PRD v2 CRD AC5: credits alerts at 90, 30 and 7 days, to workspace admins (ADR-030 §6).

The rules alone are ``test_crd_alert_rules``; here they run against the database: the state
(``credit_alert``), the outbox (claim, send with no transaction open, ``notification`` as the
per-email ledger, backoff) and the hourly poll.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import workspace
from test_crd import LEGACY_BALANCE, bills
from test_digest import member, recommendation
from test_invites import Outbox

from cloudoptics.credits import alerts
from cloudoptics.credits import jobs as credit_jobs
from cloudoptics.notifications.email import Email, EmailError, set_mailer

SEP30 = datetime(2026, 9, 30, 8, tzinfo=UTC)


class Mailbox(Outbox):
    """Fails for the addresses in ``down``."""

    def __init__(self) -> None:
        super().__init__()
        self.down: set[str] = set()

    async def send(self, email: Email) -> None:
        if set(email.to) & self.down:  # Postmark's words can name the address
            # A 422, which the real mailer marks as a refusal (email.REFUSED_STATUSES).
            raise EmailError(f"postmark_422: 300: {email.to[0]} is invalid", refused=True, code=300)
        self.sent.append(email)

    def to(self, address: str) -> list[Email]:
        return [m for m in self.sent if m.to == [address.lower()]]


@pytest.fixture
def mailbox() -> Iterator[Mailbox]:
    box = Mailbox()
    set_mailer(box)
    yield box
    set_mailer(None)


def rows(owner_sql, tid: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT threshold, episode, status, days_left, attempts FROM credit_alert "
        "WHERE tenant_id = %s ORDER BY threshold DESC, episode",
        tid,
    )


async def setup(client: AsyncClient, login, owner_sql, amount: float = 1500):  # type: ignore[no-untyped-def]
    """Bills to 30 Sep; a balance as of 20 Sep with 150 used since: 1,350 left at 15 a day
    runs out on 29 Dec, 90 days after 30 Sep."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    bills(owner_sql, tenant, connection)
    body = {"amountUsd": amount, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    url = f"/v1/tenants/{tenant['id']}/costs/credits/balance"
    assert (await client.put(url, json=body, headers=admin)).is_success
    return tenant, admin, url


async def test_crd_ac5_one_email_per_threshold_to_admins_only(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    tenant, admin, _ = await setup(client, login, owner_sql)
    tid = tenant["id"]
    me = (await client.get("/v1/me", headers=admin)).json()
    other, other_headers = await member(client, login, owner_sql, tenant, "admin")
    assert (
        await client.patch("/v1/me", json={"currency": "GBP"}, headers=other_headers)
    ).is_success
    viewer, _ = await member(client, login, owner_sql, tenant, "viewer")
    reader, _ = await member(client, login, owner_sql, tenant, "member")
    for day in (date(2026, 9, 30), date(2026, 11, 29), date(2026, 12, 22)):
        owner_sql(
            "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
            "VALUES (gen_random_uuid(), 'GBP', %s, 'official', 0.8, 'manual', %s)",
            day,
            me["id"],
        )
    t = uuid.UUID(tid)

    # 29 Sep, 91 days left: nothing yet; the thresholds are armed.
    assert (await alerts.run(t, SEP30 - timedelta(days=1))).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid)] == [
        (90, 1, "armed"),
        (30, 1, "armed"),
        (7, 1, "armed"),
    ]
    # 30 Sep: 90 days left. One email to each admin, in their own currency.
    done = await alerts.run(t, SEP30)
    assert (done.sent, done.failed, done.finished) == (2, 0, {"sent": 1})
    assert not mailbox.to(viewer) and not mailbox.to(reader)
    (mine,) = mailbox.to(me["email"])
    assert mine.subject == "Your AWS credits run out in about 90 days"
    assert mine.tag == "credits-alert"
    assert (
        "At the rate they were used over the last 30 days of bills (USD 15.00 a day), your AWS "
        "credits (USD 1,350.00 left) run out around 29 Dec 2026, in about 90 days."
    ) in mine.text
    # The first full month: January 2027, 31 days at the 20 a day spent before credits.
    assert (
        "The first full month without credits, January 2027, is likely to cost about USD 620.00 "
        "(between USD 496.00 and USD 744.00)."
    ) in mine.text
    assert "Cut before the cliff" not in mine.text  # no open recommendations
    assert "/costs" in mine.text and "Amounts in USD, as billed." in mine.text
    assert "as an admin of" in mine.text and "90, 30 and 7 days" in mine.text
    # Review 5: an optional email, so it says how to turn it off, as the digest does.
    assert "Turn it off under Settings, Email notifications: " in mine.text
    assert mine.text.rstrip().endswith("/settings") and '/settings">' in mine.html
    (theirs,) = mailbox.to(other)
    # Future amounts at today's rate (CUR AC7).
    assert "(GBP 12.00 a day)" in theirs.text and "GBP 496.00" in theirs.text
    assert "USD 620" not in theirs.text
    assert "Amounts in GBP at the official rate, rates as of 30 Sep 2026" in theirs.text
    assert [r[:4] for r in rows(owner_sql, tid)] == [
        (90, 1, "sent", 90),
        (30, 1, "armed", None),
        (7, 1, "armed", None),
    ]
    assert owner_sql(
        "SELECT count(*) FROM notification WHERE tenant_id = %s AND kind = 'credits_alert' "
        "AND status = 'sent'",
        tid,
    ) == [(2,)]

    # Re-runs, the next hour and the next day: nothing again.
    for later in (SEP30 + timedelta(hours=1), SEP30 + timedelta(days=1)):
        assert (await alerts.run(t, later)).sent == 0
    assert len(mailbox.sent) == 2

    # 29 Nov, 30 days left (no newer bills: the run-out date stands), with the list.
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, SEP30)
    done = await alerts.run(t, datetime(2026, 11, 29, 8, tzinfo=UTC))
    assert done.sent == 2
    thirty = mailbox.to(me["email"])[-1]
    assert thirty.subject == "Your AWS credits run out in about 30 days"
    assert (
        "Cut before the cliff: The biggest saving we found, about USD 40.00 a month. Done before "
        "the credits run out, the first full month comes down to about USD 580.00."
    ) in thirty.text
    assert "Delete volume build-cache: USD 40.00 a month, low risk, effort S" in thirty.text
    assert "<li>Delete volume build-cache" in thirty.html
    assert "about GBP 32.00 a month" in mailbox.to(other)[-1].text
    # 22 Dec: 7 days. Then nothing more.
    assert (await alerts.run(t, datetime(2026, 12, 22, 8, tzinfo=UTC))).sent == 2
    assert (await alerts.run(t, datetime(2026, 12, 23, 8, tzinfo=UTC))).sent == 0
    assert [m.subject for m in mailbox.to(me["email"])] == [
        "Your AWS credits run out in about 90 days",
        "Your AWS credits run out in about 30 days",
        "Your AWS credits run out in about 7 days",
    ]
    assert [r[2] for r in rows(owner_sql, tid)] == ["sent", "sent", "sent"]


async def test_crd_ac5_a_failed_email_is_tried_again_and_never_sent_twice(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox, caplog: pytest.LogCaptureFixture
) -> None:
    tenant, admin, _ = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    me = (await client.get("/v1/me", headers=admin)).json()
    other, _ = await member(client, login, owner_sql, tenant, "admin")

    mailbox.down = {me["email"].lower(), other}
    with caplog.at_level(logging.WARNING, logger="cloudoptics.notifications.email"):
        done = await alerts.run(t, SEP30)
    assert (done.sent, done.failed, done.finished) == (0, 2, {"failed": 1})
    # The log names the failure's type and Postmark's ErrorCode only, never an address.
    logged = [r.getMessage() for r in caplog.records if r.name == "cloudoptics.notifications.email"]
    assert (
        logged == [f"credits alert email for tenant {tid} not sent: EmailError (ErrorCode 300)"] * 2
    )
    assert rows(owner_sql, tid)[0][2:] == ("failed", 90, 1)
    # Not before the backoff: an hour after the first try.
    assert (await alerts.run(t, SEP30 + timedelta(minutes=59))).failed == 0
    # One admin's email goes through; the other's fails again (next try in two hours).
    mailbox.down = {other}
    done = await alerts.run(t, SEP30 + timedelta(hours=1))
    assert (done.sent, done.failed) == (1, 1)
    assert rows(owner_sql, tid)[0][2:] == ("failed", 90, 2)
    assert (await alerts.run(t, SEP30 + timedelta(hours=2))).failed == 0
    mailbox.down = set()
    done = await alerts.run(t, SEP30 + timedelta(hours=3))
    # Only the one still owed: the admin already sent to is not sent to again.
    assert (done.sent, done.finished) == (1, {"sent": 1})
    assert len(mailbox.to(me["email"])) == 1 and len(mailbox.to(other)) == 1
    assert rows(owner_sql, tid)[0][2:] == ("sent", 90, 3)

    # A worker that died while sending: the row is claimed again after half an hour.
    owner_sql(
        "UPDATE credit_alert SET status = 'sending', claimed_at = %s, sent_at = NULL "
        "WHERE tenant_id = %s AND threshold = 90",
        SEP30 + timedelta(hours=4),
        tid,
    )
    owner_sql("DELETE FROM notification WHERE tenant_id = %s AND dedupe_key LIKE %s", tid,
              f"credits:%:{other}")  # fmt: skip
    assert (await alerts.deliver(t, SEP30 + timedelta(hours=4, minutes=29))).sent == 0
    done = await alerts.deliver(t, SEP30 + timedelta(hours=4, minutes=31))
    assert (done.sent, done.finished) == (1, {"sent": 1})  # only the email not recorded
    assert len(mailbox.to(me["email"])) == 1 and len(mailbox.to(other)) == 2

    # Eight tries at most.
    owner_sql(
        "UPDATE credit_alert SET status = 'failed', attempts = 7, next_try_at = NULL, "
        "sent_at = NULL WHERE tenant_id = %s AND threshold = 90",
        tid,
    )
    owner_sql("DELETE FROM notification WHERE tenant_id = %s", tid)
    mailbox.down = {other}
    done = await alerts.deliver(t, SEP30 + timedelta(hours=5))
    assert done.finished == {"gave_up": 1}
    assert rows(owner_sql, tid)[0][2:] == ("gave_up", 90, 8)
    assert (await alerts.run(t, SEP30 + timedelta(days=2))).failed == 0


async def test_crd_ac5_no_admin_no_email(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    tenant, _, _ = await setup(client, login, owner_sql)
    owner_sql("UPDATE membership SET role = 'member' WHERE tenant_id = %s", tenant["id"])
    done = await alerts.run(uuid.UUID(tenant["id"]), SEP30)
    assert (done.sent, done.finished) == (0, {"skipped": 1}) and not mailbox.sent
    assert rows(owner_sql, tenant["id"])[0][2] == "skipped"


async def test_crd_ac5_an_alert_whose_runway_can_no_longer_be_read_is_dropped(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    me = (await client.get("/v1/me", headers=admin)).json()
    mailbox.down = {me["email"].lower()}
    assert (await alerts.run(t, SEP30)).failed == 1
    # Before the next try, a balance the bills have already overtaken: no countdown to send.
    body = {"amountUsd": 1, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success
    mailbox.down = set()
    done = await alerts.run(t, SEP30 + timedelta(hours=1))
    assert (done.sent, done.finished) == (0, {"skipped": 1}) and not mailbox.sent
    assert owner_sql(
        "SELECT status, error FROM credit_alert WHERE tenant_id = %s AND threshold = 90", tid
    ) == [("skipped", "no countdown")]


async def test_crd_ac5_crossings_from_before_the_feature_are_never_sent(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """0083 seeds ``unseen`` rows for every workspace that already had a balance: at the
    first look, thresholds already passed are a baseline, not an email."""
    tenant, _, _ = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    for threshold in (90, 30, 7):
        owner_sql(
            "INSERT INTO credit_alert (id, tenant_id, threshold, episode, status) "
            "VALUES (gen_random_uuid(), %s, %s, 1, 'unseen')",
            tid,
            threshold,
        )
    # 20 Nov: 39 days left. 90 had passed before the feature: baseline.
    assert (await alerts.run(t, datetime(2026, 11, 20, 8, tzinfo=UTC))).sent == 0
    assert [r[2:4] for r in rows(owner_sql, tid)] == [
        ("baseline", 39),
        ("armed", None),
        ("armed", None),
    ]
    # The crossings after it are sent: 30 days on 29 Nov.
    assert (await alerts.run(t, datetime(2026, 11, 29, 8, tzinfo=UTC))).sent == 1
    assert mailbox.sent[0].subject == "Your AWS credits run out in about 30 days"

    # A workspace first seen with 5 days left: every threshold is a baseline, nothing sent.
    late, _, _ = await setup(client, login, owner_sql)
    for threshold in (90, 30, 7):
        owner_sql(
            "INSERT INTO credit_alert (id, tenant_id, threshold, episode, status) "
            "VALUES (gen_random_uuid(), %s, %s, 1, 'unseen')",
            late["id"],
            threshold,
        )
    await alerts.run(uuid.UUID(late["id"]), datetime(2026, 12, 24, 8, tzinfo=UTC))
    assert [r[2] for r in rows(owner_sql, late["id"])] == ["baseline"] * 3
    assert len(mailbox.sent) == 1


async def test_crd_ac5_a_new_balance_re_arms_and_stale_alerts_are_dropped(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    assert (await alerts.run(t, SEP30)).sent == 1
    # More credits arrive. Up to 135 days left the 90 stays fired; over it, it re-arms as a
    # new episode.
    body = {"amountUsd": 2000, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success  # 132 days on 1 Oct
    assert (await alerts.run(t, SEP30 + timedelta(days=1))).sent == 0
    assert rows(owner_sql, tid)[0][:3] == (90, 1, "sent")
    body = {"amountUsd": 5000, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=2))).sent == 0
    # Review 9: not yet; the far date has to hold for a day.
    assert [r[:3] for r in rows(owner_sql, tid)][:2] == [(90, 1, "sent"), (30, 1, "armed")]
    assert (await alerts.run(t, SEP30 + timedelta(days=3))).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid)][:2] == [(90, 1, "sent"), (90, 2, "armed")]
    # The new episode crosses 90 like the first did: one more email.
    body = {"amountUsd": 1200, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success  # 80 days
    assert (await alerts.run(t, SEP30 + timedelta(days=3, hours=1))).sent == 1
    assert [r[:3] for r in rows(owner_sql, tid)][:2] == [(90, 1, "sent"), (90, 2, "sent")]
    assert len(mailbox.sent) == 2

    # A 90 not out yet when the run-out jumps to 20 days: the 30 goes, the 90 is dropped.
    mailbox.down = {m.to[0] for m in mailbox.sent}
    body = {"amountUsd": 5000, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success
    await alerts.run(t, SEP30 + timedelta(days=4))  # far: held from now
    await alerts.run(t, SEP30 + timedelta(days=5))  # held a day: re-arms 90 (episode 3)
    body = {"amountUsd": 1200, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=5, hours=1))).failed == 1  # 90 failed
    body = {"amountUsd": 300, "asOf": "2026-09-30", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success  # 20 days
    mailbox.down = set()
    done = await alerts.run(t, SEP30 + timedelta(days=5, hours=3))
    assert (done.sent, done.finished) == (1, {"sent": 1})
    assert mailbox.sent[-1].subject == "Your AWS credits run out in about 15 days"
    assert [r[:3] for r in rows(owner_sql, tid) if r[0] == 90][-1] == (90, 3, "skipped")
    assert [r[2] for r in rows(owner_sql, tid) if r[0] == 30] == ["sent"]

    # A balance out of date changes nothing.
    before = rows(owner_sql, tid)
    body = {"amountUsd": 1, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=6))).sent == 0
    assert rows(owner_sql, tid) == before


async def test_crd_ac5_a_typo_corrected_within_the_day_never_re_arms(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review 9: a far run-out date re-arms a fired threshold only once it has held for 24
    hours, so a balance typed wrong and put right within the hour sends no second email."""
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    right = {"amountUsd": 1500, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    typo = {**right, "amountUsd": 15000}
    assert (await alerts.run(t, SEP30)).sent == 1  # 90 days
    assert (await client.put(url, json=typo, headers=admin)).is_success
    # The hourly poll can look twice while the typo stands: still not a day.
    for later in (timedelta(minutes=5), timedelta(minutes=55)):
        assert (await alerts.run(t, SEP30 + later)).sent == 0
    assert rows(owner_sql, tid)[0][:3] == (90, 1, "sent")
    assert (await client.put(url, json=right, headers=admin)).is_success
    for later in (timedelta(minutes=65), timedelta(days=2)):
        assert (await alerts.run(t, SEP30 + later)).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid)] == [
        (90, 1, "sent"),
        (30, 1, "armed"),
        (7, 1, "armed"),
    ]
    # Far for a whole day: re-armed, so the next crossing is a new email.
    assert (await client.put(url, json=typo, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=2, hours=1))).sent == 0
    # The first typo's hold ended when the date came back near: this one starts its own day.
    assert len(rows(owner_sql, tid)) == 3
    assert (await alerts.run(t, SEP30 + timedelta(days=3, hours=1))).sent == 0
    assert rows(owner_sql, tid)[1][:3] == (90, 2, "armed")
    assert (await client.put(url, json=right, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=3, hours=2))).sent == 1
    assert len(mailbox.sent) == 2


async def test_crd_ac5_a_gap_with_no_countdown_restarts_the_day(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review round 2: the 24 hours a far date must hold run without a gap. While the runway
    has no countdown (here a balance out of date), nobody knows the date is still far, so the
    hold starts again once it reads far again."""
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    far = {"amountUsd": 15000, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    outdated = {**far, "amountUsd": 1}  # 150 used since 20 Sep: more than it held
    assert (await alerts.run(t, SEP30)).sent == 1  # 90 days
    assert (await client.put(url, json=far, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(minutes=5))).sent == 0  # the hold starts
    assert (await client.put(url, json=outdated, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(hours=1))).sent == 0  # no countdown
    assert (await client.put(url, json=far, headers=admin)).is_success
    # 25 hours after the hold first started, but only just far again: not re-armed.
    assert (await alerts.run(t, SEP30 + timedelta(days=1, hours=1))).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid) if r[0] == 90] == [(90, 1, "sent")]
    # A whole day far since it came back: re-armed.
    assert (await alerts.run(t, SEP30 + timedelta(days=2, hours=1))).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid) if r[0] == 90] == [
        (90, 1, "sent"),
        (90, 2, "armed"),
    ]
    assert len(mailbox.sent) == 1


async def test_crd_ac5_an_email_on_hold_waits_through_a_gap_with_no_countdown(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review round 2: a gap restarts the hold's day but does not release an email still owed
    while the date reads far: it keeps waiting, and goes out once the date reads near again."""
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    me = (await client.get("/v1/me", headers=admin)).json()
    near = {"amountUsd": 1500, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    far, outdated = {**near, "amountUsd": 15000}, {**near, "amountUsd": 1}
    mailbox.down = {me["email"].lower()}
    assert (await alerts.run(t, SEP30)).failed == 1  # 90 days; next try in an hour
    mailbox.down = set()
    assert (await client.put(url, json=far, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(minutes=5))).sent == 0  # on hold
    assert (await client.put(url, json=outdated, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(hours=2))).sent == 0  # no countdown
    assert rows(owner_sql, tid)[0][:3] == (90, 1, "failed")  # still owed, not dropped
    # Far again: a day after the hold first started, but its day restarted at the gap.
    assert (await client.put(url, json=far, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=1, hours=1))).sent == 0
    assert rows(owner_sql, tid)[0][:3] == (90, 1, "failed")
    assert (await client.put(url, json=near, headers=admin)).is_success
    assert (await alerts.run(t, SEP30 + timedelta(days=1, hours=2))).sent == 1
    assert rows(owner_sql, tid)[0][:3] == (90, 1, "sent")
    assert len(mailbox.sent) == 1


async def test_crd_ac5_a_balance_without_an_expiry_never_re_arms(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review 2: a v1 balance with no expiry date may run out sooner than its burn says, so a
    far date read from it is never far enough to re-arm (and is never ``ok``)."""
    tenant, admin, url = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    assert (await alerts.run(t, SEP30)).sent == 1  # 90 days
    body = {"amountUsd": 300, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    assert (await client.put(url, json=body, headers=admin)).is_success  # 20 days
    assert (await alerts.run(t, SEP30 + timedelta(hours=1))).sent == 1
    fired = [(90, 1, "sent"), (30, 1, "sent"), (7, 1, "armed")]
    assert [r[:3] for r in rows(owner_sql, tid)] == fired
    # About 60 days, past 45 (1.5 times 30), but without an expiry date: the date is only the
    # latest it could be, so the 30 never re-arms, however long it holds.
    owner_sql(LEGACY_BALANCE, tid, 900, "2026-09-20")
    runway = (
        await client.get(f"{url.removesuffix('/balance')}?today=2026-10-01", headers=admin)
    ).json()
    assert (runway["status"], runway["expiryUnknown"]) == ("ending_soon", True)
    assert runway["daysLeft"] > 45
    for later in (timedelta(days=1), timedelta(days=3)):
        assert (await alerts.run(t, SEP30 + later)).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid)] == fired
    # Far out without an expiry date is not a countdown at all (expiry_unknown): nothing moves.
    owner_sql(LEGACY_BALANCE, tid, 15000, "2026-09-20")
    for later in (timedelta(days=4), timedelta(days=6)):
        assert (await alerts.run(t, SEP30 + later)).sent == 0
    assert [r[:3] for r in rows(owner_sql, tid)] == fired


async def test_crd_ac5_the_email_shows_the_figures_the_app_shows(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review 4: the email converts the same exact amounts as the app, rounding once. A burn of
    USD 15.004 a day at NGN 1,550.25 is NGN 23,259.95 in both (23,259.951), not NGN 23,253.75
    (the USD rounded to 15.00 first); USD 1,320.392 left is NGN 2,046,937.70, not the
    2,046,934.60 of 1,320.39."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    day = date(2026, 9, 1)
    while day <= SEP30.date():
        cost(owner_sql, tenant, connection, day, 20)
        cost(owner_sql, tenant, connection, day, -15.004, category="Credit")
        day += timedelta(days=1)
    me = (await client.get("/v1/me", headers=admin)).json()
    assert (await client.patch("/v1/me", json={"currency": "NGN"}, headers=admin)).is_success
    owner_sql(
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
        "SELECT gen_random_uuid(), 'NGN', d, 'official', 1550.25, 'manual', %s "
        "FROM generate_series('2026-09-01'::date, '2026-09-30'::date, interval '1 day') AS d",
        me["id"],
    )
    # 1,350.40 on 28 Sep, less two days at 15.004: 1,320.392 left, 88 days.
    body = {"amountUsd": 1350.4, "asOf": "2026-09-28", "expiresOn": "2027-06-30"}
    url = f"/v1/tenants/{tid}/costs/credits"
    assert (await client.put(f"{url}/balance", json=body, headers=admin)).is_success
    app = (await client.get(f"{url}?today=2026-09-30", headers=admin)).json()
    assert (app["burnShown"]["amount"], app["burnShown"]["currency"]) == ("23259.95", "NGN")
    assert app["burnUsdDay"] == 15.0  # the USD figure beside it, to the cent
    assert app["remainingShown"]["amount"] == "2046937.70"
    assert app["remainingUsd"] == 1320.39
    cliff = (await client.get(f"{url}/cliff?today=2026-09-30", headers=admin)).json()
    assert (await alerts.run(t, SEP30)).sent == 1
    (mail,) = mailbox.to(me["email"])
    assert "(NGN 23,259.95 a day)" in mail.text and "(NGN 2,046,937.70 left)" in mail.text
    assert f"about NGN {Decimal(cliff['billShown']['amount']):,.2f}" in mail.text


async def test_crd_ac5_an_admin_can_turn_the_credits_alert_off(
    client: AsyncClient, login, owner_sql, mailbox: Mailbox
) -> None:
    """Review 5 (PRD v1 FR-NOT-02, 03, 06): the credits alert is one of the optional emails
    (``credits_alert``), on by default for admins, read through the same preferences."""
    tenant, admin, _ = await setup(client, login, owner_sql)
    tid, t = tenant["id"], uuid.UUID(tenant["id"])
    me = (await client.get("/v1/me", headers=admin)).json()
    other, other_headers = await member(client, login, owner_sql, tenant, "admin")
    prefs = f"/v1/tenants/{tid}/notification-preferences"
    mine = (await client.get(prefs, headers=admin)).json()
    assert (mine["mine"]["creditsAlert"], mine["defaults"]["creditsAlert"]) == (True, True)
    r = await client.put(f"{prefs}/me", json={"creditsAlert": False}, headers=other_headers)
    assert r.json()["mine"]["creditsAlert"] is False
    assert (await alerts.run(t, SEP30)).sent == 1
    assert mailbox.to(me["email"]) and not mailbox.to(other)
    # The workspace default off: an admin who has not chosen gets none either.
    r = await client.put(f"{prefs}/defaults", json={"creditsAlert": False}, headers=admin)
    assert r.json()["defaults"]["creditsAlert"] is False
    done = await alerts.run(t, datetime(2026, 11, 29, 8, tzinfo=UTC))  # 30 days
    assert (done.sent, done.finished) == (0, {"skipped": 1})
    assert len(mailbox.sent) == 1


async def test_crd_ac5_the_hourly_poll_queues_each_connected_workspace(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    import cloudoptics.platform.jobs as platform_jobs

    tenant, _, _ = await workspace(client, login, owner_sql)
    queued: list[tuple[str, str, str]] = []

    async def fake_defer(app, name, lock, **kwargs):  # type: ignore[no-untyped-def]
        queued.append((name, lock, kwargs["tenant_id"]))

    monkeypatch.setattr(credit_jobs, "defer_once", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await credit_jobs.poll(0) == len(queued)
    assert (credit_jobs.ALERTS_TASK, f"credit-alerts:{tenant['id']}", tenant["id"]) in queued
    assert await credit_jobs.alerts(tenant["id"]) == 0  # no bills, nothing to send


def test_crd_ac5_the_jobs_are_registered() -> None:
    from cloudoptics.platform.jobs import get_job_app

    # An app built twice in one process namespaces the blueprints again ("credits:credits:..."),
    # so match on the ending, as test_worker_jobs does.
    app = get_job_app()
    [task] = [t for n, t in app.tasks.items() if n.endswith(credit_jobs.ALERTS_TASK)]
    [poll] = [t for n, t in app.tasks.items() if n.endswith("credits:credits.alerts_poll")]
    assert (task.queue, poll.queue, poll.queueing_lock) == (
        "notifications",
        "notifications",
        "credits.poll",
    )
    assert task.retry_strategy is None  # the outbox row carries the backoff
    crons = {p.task.name: p.cron for p in app.periodic_registry.periodic_tasks.values()}
    assert crons[poll.name] == "23 * * * *"
