"""The cost map in its reader's currency, each cost at the rates of its own days (PRD v2 CUR AC7;
review B1, B2).

``map_cost`` holds each part of the period's bill as one USD figure. Converting it at a blended
month rate gives a resource billed on one day another day's rate, so here each part is
converted over the days its money came from, read from the daily bill tables:

- a resource's line: its own bill rows (``cost_resource_daily``) of that usage group; a line
  whose group has no rows (one from AWS split cost data, or a costed resource we did not
  discover), its resource's rows of every group;
- data transfer not tied to a resource: the account and Region's data transfer usage
  (``cost_daily``);
- a cost not tied to a resource: the account's rows of that charge category (``cost_daily``);
- a part with none of these: the connection's whole bill for the period.

Each day's USD is converted at that day's rate (``fx.shown``), in SQL. A part's local amount is
its USD times its rows' local per USD, which is exact when the part is all of those rows and
in proportion when a resource is split between applications. Sums are added unrounded and
rounded once, half to even, to the currency's ISO 4217 minor unit; a table's rows are shared out
(``share_out``) so the rows shown add up to the total shown (the #149 rule, now on the server).

Fail closed: when a day of the period with a bill row of half a cent or more has no rate, every
amount stays in USD and says so (``missing``; the screens show "No NGN rate for some days").
A USD reader's amounts are the USD figures, rounded once. Reads the database only.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap.usage_groups import is_data_transfer, usage_group
from cloudoptics.fx import book
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view

CURRENT_USER = text("SELECT app_current_user()")
# Every day of the period with its bill total, and whether any row of it is money (half a cent
# or more either way): such a day needs a rate.
SPEND_DAYS = text(
    "SELECT usage_date, sum(effective_cost_usd) AS cost, "
    "coalesce(sum(effective_cost_usd) FILTER (WHERE charge_category <> 'Credit'), 0) AS gross, "
    "bool_or(abs(effective_cost_usd) >= :nothing) AS spend FROM cost_daily "
    "WHERE connection_id = :c AND usage_date BETWEEN :start AND :through GROUP BY usage_date"
)
USAGE_TYPES = text(
    "SELECT DISTINCT usage_type FROM cost_resource_daily WHERE connection_id = :c "
    "AND provider = 'aws' AND usage_date BETWEEN :start AND :through"
)
# Each resource's USD and local per usage group: every day at its own rate.
RESOURCE_DAYS = text(
    "SELECT r.provider_account_id AS account_id, r.resource_id, g.grp, "
    "sum(r.effective_cost_usd) AS usd, sum(r.effective_cost_usd * x.rate) AS local "
    "FROM cost_resource_daily r JOIN unnest(CAST(:types AS text[]), CAST(:groups AS text[])) "
    "AS g(usage_type, grp) ON g.usage_type = r.usage_type "
    "JOIN unnest(CAST(:days AS date[]), CAST(:rates AS numeric[])) AS x(day, rate) "
    "ON x.day = r.usage_date WHERE r.connection_id = :c AND r.provider = 'aws' "
    "AND r.usage_date BETWEEN :start AND :through AND r.resource_id <> '' "
    "GROUP BY r.provider_account_id, r.resource_id, g.grp"
)
# The daily totals' USD and local per account, Region, usage type and charge category.
DAILY_DAYS = text(
    "SELECT d.provider_account_id AS account_id, d.region_id, d.usage_type, d.charge_category, "
    "sum(d.effective_cost_usd) AS usd, sum(d.effective_cost_usd * x.rate) AS local "
    "FROM cost_daily d JOIN unnest(CAST(:days AS date[]), CAST(:rates AS numeric[])) "
    "AS x(day, rate) ON x.day = d.usage_date WHERE d.connection_id = :c "
    "AND d.usage_date BETWEEN :start AND :through "
    "GROUP BY d.provider_account_id, d.region_id, d.usage_type, d.charge_category"
)
MAP_ROWS = text(
    "SELECT bucket, node_id, resource_id, account_id, region, service_code, detail, "
    "usage_type_group, source, cost_usd FROM map_cost WHERE snapshot_id = :s"
)
MEMBERSHIPS = text(
    "SELECT m.group_id, m.node_id, m.share, m.allocation_rule, g.signal = 'shared' AS shared, "
    "(g.status = 'rejected' OR g.merged_into IS NOT NULL) AS left_out "
    "FROM map_membership m JOIN map_group g ON g.id = m.group_id WHERE m.snapshot_id = :s"
)

ZERO = Decimal(0)


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


def account(value: Any) -> str:
    return str(value or "").strip()


def share_out(
    parts: Sequence[Decimal], total: Decimal, currency: str
) -> tuple[list[Decimal], Decimal]:
    """Rows in whole minor units that add up to the total rounded once (half to even): each row
    floored, the units left over to the largest remainders (the earlier row on a tie). When the
    rows are too far from the total to share out (the figures are not reconciled), each row is
    rounded on its own and the gap stays visible."""
    unit = Decimal(1).scaleb(-fx_shown.minor_digits(currency))
    whole = fx_shown.round_money(total, currency)
    floors = [(p / unit).to_integral_value(rounding=ROUND_FLOOR) for p in parts]
    left = int(whole / unit - sum(floors, ZERO))
    if left < 0 or left > len(parts):
        return [fx_shown.round_money(p, currency) for p in parts], whole
    order = sorted(range(len(parts)), key=lambda i: (-(parts[i] / unit - floors[i]), i))
    for i in order[:left]:
        floors[i] += 1
    return [(f * unit).quantize(unit) for f in floors], whole


#: The bases of a period at the rate paid that mixes months with and without one: the market
#: rate stands in for a month without a rate paid (FXT AC7).
STAND_IN_BASES = frozenset({"paid", "market"})


def period_basis(used: Iterable[book.ViewQuote]) -> tuple[book.ViewBasis | None, bool]:
    """The one basis the days took (None when more than one), and whether, at the rate paid,
    the market rate stood in for a month without one (review round 3)."""
    bases = {q.basis for q in used}
    return (next(iter(bases)) if len(bases) == 1 else None), bases == STAND_IN_BASES


def note_basis(local: Local) -> tuple[book.ViewBasis | None, bool]:
    """The rate note's basis and whether the market rate stood in (review round 3): a period
    mixing months with and without a rate paid reads "the rate paid (the market rate for a
    month without one)", never only "that day's rate". The web lays out what this says."""
    if local.stand_in:
        return "paid", True
    return local.basis, False


@dataclass
class Local:
    """One costed snapshot's amounts in the reader's currency. ``amount`` gives a ``map_cost``
    row's local amount (unrounded); ``shown`` rounds a sum once for the screen."""

    currency: str
    #: A day with spend has no rate: amounts stay in USD (fail closed).
    missing: bool = False
    estimated: bool = False
    rate: Decimal | None = None  # the period's one rate, when every day had the same
    rate_date: date | None = None
    basis: book.ViewBasis | None = None
    #: At the rate paid, some days took the market rate for a month without a rate paid
    #: (review round 3): the rate note says so (``note_basis``).
    stand_in: bool = False
    #: The rate note's average (CUR AC6; review round 2, items 2 and 4): the days' own rates
    #: weighted by each day's spend before credits (as ``fx.view.DAY_WEIGHTS``), six places.
    #: Words only: nothing is converted with it.
    average: Decimal | None = None
    #: Local per USD by (account, resource, usage group), (account, resource), (account,
    #: Region) of data transfer, and (account, charge category); ``whole`` for the bill.
    by_group: dict[tuple[str, str, str], Decimal] = field(default_factory=dict)
    by_resource: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    transfer: dict[tuple[str, str | None], Decimal] = field(default_factory=dict)
    category: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    whole: Decimal = Decimal(1)
    #: The connection's bill for the period, day by day.
    total_local: Decimal = ZERO
    total_usd: Decimal = ZERO
    rows: list[Any] = field(default_factory=list)
    node: dict[str, Decimal] = field(default_factory=dict)
    node_group: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    memberships: list[Any] = field(default_factory=list)

    @property
    def converted(self) -> bool:
        return self.currency != "USD" and not self.missing

    def factor(self, row: Any) -> Decimal:
        """Local per USD for one ``map_cost`` row (1 when nothing is converted)."""
        if not self.converted:
            return Decimal(1)
        acct = account(row.account_id)
        found: Decimal | None = None
        if row.bucket in ("node", "costed_not_discovered") and row.resource_id:
            if row.bucket == "node" and row.source == "bill":
                found = self.by_group.get((acct, row.resource_id, row.usage_type_group))
            if found is None:
                found = self.by_resource.get((acct, row.resource_id))
        elif row.bucket == "region_unattributed":
            found = self.transfer.get((acct, row.region))
        elif row.bucket == "no_resource":
            found = self.category.get((acct, row.detail or ""))
        return self.whole if found is None else found

    def amount(self, row: Any) -> Decimal:
        return _dec(row.cost_usd) * self.factor(row)

    def shown(self, local: Decimal) -> fx_shown.ShownMoney:
        """A sum (already local, unrounded) rounded once, with its rate facts."""
        return fx_shown.ShownMoney.of(self._shown(fx_shown.round_money(local, self.shows)))

    @property
    def shows(self) -> str:
        return self.currency if self.converted else "USD"

    def _shown(self, rounded: Decimal) -> fx_shown.Shown:
        if self.currency == "USD":
            return fx_shown.Shown(rounded, "USD", "USD", "days")
        if self.missing:
            return fx_shown.Shown(rounded, "USD", self.currency, "days", no_rate=True)
        return fx_shown.Shown(
            rounded,
            self.currency,
            self.currency,
            "days",
            self.estimated,
            self.rate,
            self.rate_date,
            self.basis,
        )

    def parts(
        self, parts: Sequence[Decimal], total: Decimal
    ) -> tuple[list[fx_shown.ShownMoney], fx_shown.ShownMoney]:
        """Rows and their total, shared out so the rows shown add up to the total shown."""
        rows, whole = share_out(parts, total, self.shows)
        return [fx_shown.ShownMoney.of(self._shown(r)) for r in rows], (
            fx_shown.ShownMoney.of(self._shown(whole))
        )

    @property
    def total_amount(self) -> Decimal:
        """The connection's bill for the period, each day at its own rate (unrounded)."""
        return self.total_local if self.converted else self.total_usd

    # --- sums over the snapshot's rows (the cost routes' SQL, in the reader's currency) -------

    def bucket(self, name: str) -> Iterable[Any]:
        return (r for r in self.rows if r.bucket == name)

    def group_totals(self) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
        """Per group: its cost and the part of it shared in (``cost_routes.GROUP_TOTALS``)."""
        out: dict[uuid.UUID, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
        for m in self.memberships:
            part = self.node.get(m.node_id, ZERO) * _dec(m.share)
            out[m.group_id][0] += part
            rule = m.allocation_rule
            if rule is not None and not rule.startswith("own:"):
                out[m.group_id][1] += part
        return {g: (v[0], v[1]) for g, v in out.items()}

    def group_cost(self, group_id: uuid.UUID) -> Decimal:
        return sum(
            (
                self.node.get(m.node_id, ZERO) * _dec(m.share)
                for m in self.memberships
                if m.group_id == group_id
            ),
            ZERO,
        )

    def not_in_application(self) -> Decimal:
        """Nodes in no group, and the groups left out (``NOT_IN_APPLICATION`` + left out)."""
        member = {m.node_id for m in self.memberships}
        unclaimed = sum((v for n, v in self.node.items() if n not in member), ZERO)
        left_out = sum(
            (
                self.node.get(m.node_id, ZERO) * _dec(m.share)
                for m in self.memberships
                if m.left_out
            ),
            ZERO,
        )
        return unclaimed + left_out

    def summed(self, name: str, key: Any) -> dict[Any, Decimal]:
        out: dict[Any, Decimal] = defaultdict(Decimal)
        for r in self.bucket(name):
            out[key(r)] += self.amount(r)
        return dict(out)


async def viewer(session: AsyncSession, tenant_id: uuid.UUID) -> fx_view.View:
    """The signed-in reader's view (their currency, the workspace's basis); USD without one."""
    user = (await session.execute(CURRENT_USER)).scalar_one_or_none()
    return await fx_view.view_for(session, tenant_id, user)


def _average(days: Sequence[Any], quotes: dict[date, book.ViewQuote]) -> Decimal | None:
    """The days' rates weighted by spend before credits, so a credit can neither turn the
    average negative nor move it (+$100 at 1500 and a -$95 credit at 1600 is 1500, not -400);
    the plain mean of the rates when nothing was spent before credits."""
    gross = {d.usage_date: _dec(d.gross) for d in days if d.usage_date in quotes}
    weight = sum((g for g in gross.values() if g > 0), ZERO)
    if weight >= book.NOTHING:
        total = sum((g * quotes[d].rate for d, g in gross.items() if g > 0), ZERO)
        return book.rate_text(total / weight)
    if not quotes:
        return None
    return book.rate_text(sum((q.rate for q in quotes.values()), ZERO) / len(quotes))


def _factor(local: Decimal, usd: Decimal) -> Decimal | None:
    return None if usd == 0 else local / usd


async def load(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    start: date,
    through: date,
) -> Local:
    """The ledger of one costed snapshot (``start`` to ``through``) for the signed-in reader."""
    view = await viewer(session, tenant_id)
    local = Local(view.currency)
    window = {"c": connection_id, "start": start, "through": through}
    days = list(await session.execute(SPEND_DAYS, {**window, "nothing": book.NOTHING}))
    local.total_usd = sum((_dec(d.cost) for d in days), ZERO)
    local.rows = list(await session.execute(MAP_ROWS, {"s": snapshot_id}))
    local.memberships = list(await session.execute(MEMBERSHIPS, {"s": snapshot_id}))
    if view.converted:
        rates = await fx_view.book_for(session, view, start, through, through)
        quotes: dict[date, book.ViewQuote] = {}
        for d in days:
            quote = rates.on(d.usage_date)
            if quote is None:
                if d.spend:
                    local.missing = True
                    break
                continue
            quotes[d.usage_date] = quote
        if not local.missing:
            await _factors(session, local, window, quotes)
            spend = {d.usage_date for d in days if d.spend}
            used = [q for d, q in quotes.items() if d in spend] or list(quotes.values())
            local.estimated = any(q.estimated for q in used)
            one = {q.rate for q in used}
            local.rate = next(iter(one)) if len(one) == 1 else None
            local.basis, local.stand_in = period_basis(used)
            local.rate_date = max(quotes) if quotes else None
            local.average = _average(days, quotes)
            local.total_local = sum(
                (_dec(d.cost) * quotes[d.usage_date].rate for d in days if d.usage_date in quotes),
                ZERO,
            )
    for r in local.rows:
        if r.bucket == "node":
            value = local.amount(r)
            local.node[r.node_id] = local.node.get(r.node_id, ZERO) + value
            key = (r.node_id, r.usage_type_group)
            local.node_group[key] = local.node_group.get(key, ZERO) + value
    return local


async def _factors(
    session: AsyncSession,
    local: Local,
    window: dict[str, Any],
    quotes: dict[date, book.ViewQuote],
) -> None:
    rated = {"days": list(quotes), "rates": [q.rate for q in quotes.values()]}
    types = sorted(t for t in (await session.execute(USAGE_TYPES, window)).scalars() if t)
    groups = [usage_group(t) for t in types]
    by_resource: dict[tuple[str, str], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
    for r in await session.execute(
        RESOURCE_DAYS, {**window, **rated, "types": types, "groups": groups}
    ):
        acct, usd, value = account(r.account_id), _dec(r.usd), _dec(r.local)
        found = _factor(value, usd)
        if found is not None:
            local.by_group[(acct, r.resource_id, r.grp)] = found
        both = by_resource[(acct, r.resource_id)]
        both[0] += usd
        both[1] += value
    for key, (usd, value) in by_resource.items():
        found = _factor(value, usd)
        if found is not None:
            local.by_resource[key] = found
    transfer: dict[tuple[str, str | None], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
    category: dict[tuple[str, str], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
    whole = [ZERO, ZERO]
    for r in await session.execute(DAILY_DAYS, {**window, **rated}):
        acct, usd, value = account(r.account_id), _dec(r.usd), _dec(r.local)
        if r.charge_category == "Usage" and r.usage_type and is_data_transfer(r.usage_type):
            pair = transfer[(acct, r.region_id)]
            pair[0] += usd
            pair[1] += value
        pair = category[(acct, str(r.charge_category or ""))]
        pair[0] += usd
        pair[1] += value
        whole[0] += usd
        whole[1] += value
    for t_key, (usd, value) in transfer.items():
        found = _factor(value, usd)
        if found is not None:
            local.transfer[t_key] = found
    for c_key, (usd, value) in category.items():
        found = _factor(value, usd)
        if found is not None:
            local.category[c_key] = found
    found = _factor(whole[1], whole[0])
    if found is None:
        # No net spend at all: the period's average rate for whatever is left.
        found = sum((q.rate for q in quotes.values()), ZERO) / len(quotes) if quotes else None
    local.whole = found if found is not None else Decimal(1)
