"""PRD v2 CRD AC5: when a credits alert is due (``credits.alerts.decide``), without the database.

Each threshold (90, 30 and 7 days before the run-out date) has one row per episode: ``unseen``
(the workspace had a balance before this shipped and has not been looked at yet), ``armed``,
then one of the fired states. The rules:

- A crossing is an armed threshold whose days left are at or under it. One email goes out per
  crossing, for the tightest threshold crossed; looser ones crossed with it are ``covered`` (named
  by that email, never sent later).
- At the first look of a workspace that had a balance before this shipped, thresholds already
  passed are ``baseline``: recorded, never emailed (no alert for a crossing from before alerts
  existed). A workspace with no rows at all got its first balance after: its first look counts.
- A fired threshold re-arms (a new episode) only once the run-out date moves back out past one
  and a half times it (over 135, 45 or 10 days), and has stayed there for 24 hours (``held``),
  so a burn that wobbles around a threshold, or a balance typed wrong and put right, never
  sends twice. A run-out that is "not at this rate" (no credits applied for 30 days, or over ten
  years away) is as far as it gets: it re-arms. The burn is a 30-day average, so it cannot flip
  between "not at this rate" and a near date from one day to the next.
"""

from __future__ import annotations

import random

from cloudoptics.credits.alerts import THRESHOLDS, Decision, decide, rearms

ARMED = dict.fromkeys(THRESHOLDS, "armed")


def test_crd_ac5_an_armed_threshold_crossed_is_sent_once() -> None:
    assert decide(ARMED, 91) == Decision({}, frozenset())
    d = decide(ARMED, 90)
    assert (d.send, dict(d.actions)) == (90, {90: "send"})
    # The next run reads the row as fired: nothing more.
    assert decide({**ARMED, 90: "due"}, 90) == Decision({}, frozenset())
    assert decide({**ARMED, 90: "sent"}, 60) == Decision({}, frozenset())


def test_crd_ac5_several_crossed_at_once_send_only_the_tightest() -> None:
    d = decide(ARMED, 5)
    assert (d.send, dict(d.actions)) == (7, {90: "cover", 30: "cover", 7: "send"})
    d = decide({**ARMED, 90: "sent"}, 29)
    assert (d.send, dict(d.actions)) == (30, {30: "send"})
    # Credits gone (0 days left) with 7 still armed: the 7-day email says so.
    assert decide({90: "sent", 30: "sent", 7: "armed"}, 0).send == 7


def test_crd_ac5_a_tighter_crossing_supersedes_a_looser_email_not_yet_out() -> None:
    d = decide({90: "failed", 30: "armed", 7: "armed"}, 25)
    assert (d.send, d.stale) == (30, frozenset({90}))
    d = decide({90: "due", 30: "sent", 7: "armed"}, 6)
    assert (d.send, d.stale) == (7, frozenset({90}))
    # A looser one already sent, or being sent, is left as it is.
    assert decide({90: "sending", 30: "armed", 7: "armed"}, 25).stale == frozenset()


def test_crd_ac5_no_alert_for_a_crossing_from_before_alerts_existed() -> None:
    unseen = dict.fromkeys(THRESHOLDS, "unseen")
    d = decide(unseen, 20)
    assert (d.send, dict(d.actions)) == (None, {90: "baseline", 30: "baseline", 7: "arm"})
    assert dict(decide(unseen, 200).actions) == {90: "arm", 30: "arm", 7: "arm"}
    assert dict(decide(unseen, None).actions) == {90: "arm", 30: "arm", 7: "arm"}
    # Gone already at the first look: nothing to warn of ahead.
    assert decide(unseen, 0).send is None


def test_crd_ac5_a_first_balance_entered_after_this_shipped_counts() -> None:
    d = decide({}, 20)
    assert (d.send, dict(d.actions)) == (30, {90: "cover", 30: "send", 7: "arm"})
    assert dict(decide({}, 120).actions) == {90: "arm", 30: "arm", 7: "arm"}
    assert dict(decide({}, None).actions) == {90: "arm", 30: "arm", 7: "arm"}


def test_crd_ac5_rearm_needs_the_date_to_move_out_past_one_and_a_half_times() -> None:
    assert [rearms(90, d) for d in (135, 136)] == [False, True]
    assert [rearms(30, d) for d in (45, 46)] == [False, True]
    assert [rearms(7, d) for d in (10, 11)] == [False, True]
    assert rearms(7, None)
    fired = {90: "sent", 30: "sent", 7: "sent"}
    # New credits push the run-out to 200 days: every threshold re-arms (new episodes).
    assert dict(decide(fired, 200).actions) == {90: "arm", 30: "arm", 7: "arm"}
    # To 40 days: only the 7-day one.
    assert dict(decide(fired, 40).actions) == {7: "arm"}
    # An email not out yet when its threshold re-arms is stale.
    d = decide({90: "failed", 30: "armed", 7: "armed"}, 140)
    assert (dict(d.actions), d.stale) == ({90: "arm"}, frozenset({90}))
    # Burn stopped (no run-out at this rate): as far as it gets.
    assert dict(decide(fired, None).actions) == {90: "arm", 30: "arm", 7: "arm"}


def test_crd_ac5_a_re_arm_waits_until_the_far_date_has_held_a_day() -> None:
    """Review 9: a far date re-arms only once it has held for 24 hours (``held``), so a balance
    typed wrong and put right within the day changes nothing. Until then the threshold is on
    ``hold``, and an email of it not out yet is kept, not dropped."""
    fired = {90: "sent", 30: "sent", 7: "sent"}
    d = decide(fired, 200, held=frozenset())
    assert (dict(d.actions), d.stale) == ({90: "hold", 30: "hold", 7: "hold"}, frozenset())
    assert dict(decide(fired, 200, held=frozenset({90})).actions) == {
        90: "arm",
        30: "hold",
        7: "hold",
    }
    d = decide({90: "failed", 30: "armed", 7: "armed"}, 140, held=frozenset())
    assert (dict(d.actions), d.stale) == ({90: "hold"}, frozenset())
    # A date that is far for none of them (10 days: not over 10.5) holds nothing.
    assert decide(fired, 10, held=frozenset()) == Decision({}, frozenset())


def test_crd_ac5_a_wobbling_burn_sends_each_threshold_once_over_sixty_days() -> None:
    """60 simulated days closing in from 100 days left, the days left wobbling by up to 15% either
    way each day (a busy week moves the 30-day burn): one email per threshold, in order."""
    rng = random.Random(30)  # noqa: S311 - simulation, not security
    state: dict[int, str] = dict(ARMED)
    sent: list[int] = []
    for day in range(60):
        days = max(round((100 - day * 2) * rng.uniform(0.85, 1.15)), 0)
        d = decide(state, days)
        for t, action in d.actions.items():
            state[t] = {"send": "sent", "cover": "covered", "arm": "armed", "baseline": "baseline"}[
                action
            ]
        if d.send is not None:
            sent.append(d.send)
    assert sent == [90, 30, 7]
