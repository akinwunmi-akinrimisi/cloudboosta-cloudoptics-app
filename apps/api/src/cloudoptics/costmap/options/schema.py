"""Pydantic models for the deployment-option catalogue (ADR-024 §3.1, plan Task 10, S42).

Every model forbids unknown keys and is frozen: "Providing extra data is not permitted, and a
ValidationError will be raised if this is the case" and frozen models are "faux-immutable"
(Pydantic configuration docs, https://pydantic.dev/docs/validation/latest/api/pydantic/config/,
read 20 Dec 2026). Models are strict: Pydantic "will instead error if the data is not of the
correct type" rather than coerce (strict mode docs,
https://pydantic.dev/docs/validation/latest/concepts/strict_mode/, read 20 Dec 2026), so a
quoted number or a ``yes`` that YAML read as a bool fails. The only lax fields are the YAML
number → Decimal and list → tuple conversions, marked ``strict=False``.

**There is no numeric price field.** A cost term names a ``price_ref`` that the rate card
resolves from the Price List at run time (§3.2), or says why it is ``unpriced``. The only number
on a cost term is ``factor`` (a multiplier such as Lambda Managed Instances' management fee),
and a factor other than 1 must appear in one of the entry's source quotes (checked by the
loader). Predicates are strings in the expression language (``expr.py``); the loader compiles
each one against ``facts.yaml``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    Strict,
    field_validator,
    model_validator,
)

MAX_QUOTE_WORDS = 25

#: A YAML number (int or float) read as an exact Decimal; the one lax conversion.
LaxDecimal = Annotated[Decimal, Strict(False)]

Status = Literal["open", "no_new_features", "closed_to_new_customers"]
Family = Literal["compute", "front_door", "static", "data", "component", "observability"]
RoleName = Literal["present", "target"]
OnUnknown = Literal["block", "caveat"]
Cap = Literal["low", "medium"]
UnitConvert = Literal["none", "per_hour_to_per_second", "per_month_to_per_hour", "per_million"]

#: Placeholders a price_ref filter value may use; the rate card fills them per evaluation.
#: ``$db_engine``: the Price List ``databaseEngine`` of the customer's database
#: (``rates.rds_engine``). ``$edge_location``: the CloudFront edge area its viewers are
#: served from, which nothing reads yet, so a ref that needs it is "couldn't price" (ADR-024 §3.3).
PLACEHOLDERS = frozenset(
    {"$variant", "$instance_type", "$operating_system", "$db_class", "$db_engine", "$edge_location"}
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Source(_Model):
    key: str
    url: HttpUrl
    retrieved: date
    quote: str

    @field_validator("quote")
    @classmethod
    def _short(cls, v: str) -> str:
        words = len(v.split())
        if not 0 < words <= MAX_QUOTE_WORDS:
            raise ValueError(f"quote has {words} words; 1 to {MAX_QUOTE_WORDS} allowed (S42)")
        return v


#: Filter operators after ``__``: a substring, or the usage type without its Region prefix.
FILTER_OPERATORS = frozenset({"contains", "bare"})


def _check_filters(filters: dict[str, str], where: str) -> None:
    for key in filters:
        if "__" not in key:
            continue
        attr, op = key.rsplit("__", 1)
        if op not in FILTER_OPERATORS:
            raise ValueError(f"{where} {key}: unknown operator {op}")
        if op == "bare" and attr != "usagetype":
            raise ValueError(f"{where} {key}: only usagetype__bare is allowed")


class PriceRef(_Model):
    """A Price List product. ``filters``: attribute → value (TERM_MATCH),
    ``<attribute>__contains`` → substring (CONTAINS), or ``usagetype__bare`` → the usage type
    without its Region prefix, exactly (``EUW2-Fargate-GB-Hours`` is ``Fargate-GB-Hours``; never
    ``Fargate-ARM-GB-Hours``); values may use ``PLACEHOLDERS``.

    ``by_variant``: variant → the extra filters that pick that variant's product, for products
    whose variants differ in more than one attribute value (Lambda Arm rows sit in their own
    ``-ARM`` groups; Fargate Arm rows carry ``cpuArchitecture: ARM`` and x86 rows no such
    attribute; Price List read 22 Dec 2026). They are added to ``filters`` once the variant is
    known; a ref with no variant to fill them is "couldn't price"."""

    service: str
    filters: dict[str, str] = Field(default_factory=dict)
    by_variant: dict[str, dict[str, str]] = Field(default_factory=dict)
    unit_convert: UnitConvert = "none"
    #: The Price List ``databaseEngine`` values a ``$db_engine`` ref is listed for: the weekly
    #: check fetches and checks it once per engine (review #262 S4).
    engines: list[str] = Field(default_factory=list)

    @field_validator("filters")
    @classmethod
    def _placeholders(cls, v: dict[str, str]) -> dict[str, str]:
        _check_filters(v, "filter")
        for key, value in v.items():
            if value.startswith("$") and value not in PLACEHOLDERS:
                raise ValueError(f"filter {key}: unknown placeholder {value}")
        return v

    @model_validator(mode="after")
    def _variant_filters(self) -> PriceRef:
        for variant, extra in self.by_variant.items():
            _check_filters(extra, f"by_variant {variant}")
            for key, value in extra.items():
                if value.startswith("$"):
                    raise ValueError(f"by_variant {variant} {key}: no placeholder here")
                if key in self.filters:
                    raise ValueError(f"by_variant {variant} {key}: already in filters")
        if bool(self.engines) != ("$db_engine" in self.filters.values()):
            raise ValueError("engines: exactly the refs whose filters use $db_engine list them")
        return self


class CostTerm(_Model):
    driver: str
    price_ref: PriceRef | None = None
    unpriced: str | None = None
    factor: LaxDecimal = Field(default=Decimal(1), gt=0, le=10)

    @model_validator(mode="after")
    def _exactly_one(self) -> CostTerm:
        if (self.price_ref is None) == (self.unpriced is None):
            raise ValueError(f"cost term {self.driver}: exactly one of price_ref and unpriced")
        return self


class Driver(_Model):
    name: str
    unit: str


class SourcedText(_Model):
    text: str
    source: str


class BillingRule(_Model):
    rule: str
    source: str


class IdleCost(_Model):
    kind: Literal["computed", "zero", "unknown", "bill_only"]
    note: str


class Discounts(_Model):
    commitment_portability: list[str] = []


class Limit(_Model):
    veto: str
    when: str
    on_unknown: OnUnknown


class OpsBurden(_Model):
    """Our own assessment, display only (§3.3): never a predicate or a ranking input."""

    level: Literal["low", "medium", "high"]
    reason: str


class Migration(_Model):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, populate_by_name=True)

    from_: str = Field(alias="from")
    effort_days: tuple[LaxDecimal, LaxDecimal, LaxDecimal] = Field(strict=False)
    dual_run_days: tuple[LaxDecimal, LaxDecimal] = Field(strict=False)
    basis: Literal["estimate", "aws_guide"]

    @model_validator(mode="after")
    def _ordered(self) -> Migration:
        lo, mode, hi = self.effort_days
        if not 0 <= lo <= mode <= hi:
            raise ValueError(f"effort_days {self.effort_days} must be min <= mode <= max")
        if not 0 <= self.dual_run_days[0] <= self.dual_run_days[1]:
            raise ValueError(f"dual_run_days {self.dual_run_days} must be min <= max")
        return self


class ConfidenceRule(_Model):
    cap: Cap
    when: str


class Regions(_Model):
    rule: Literal["price_list_presence"]


class Option(_Model):
    id: str
    title: str
    family: Family
    status: Status
    existing_customers: str | None = None
    successor: str | None = None
    role: list[RoleName] = Field(min_length=1)
    variants: list[str] = []
    drivers: list[Driver] = []
    cost: list[CostTerm] = []
    billing_rules: list[BillingRule] = []
    idle_cost: IdleCost
    discounts: Discounts = Discounts()
    limits: list[Limit] = []
    fits: list[SourcedText] = []
    not_fits: list[SourcedText] = []
    claims: list[SourcedText] = []
    ops_burden: OpsBurden | None = None
    migration: list[Migration] = []
    required_facts: list[str] = []
    confidence_rules: list[ConfidenceRule] = []
    regions: Regions
    sources: list[Source] = Field(min_length=1)
    verified_at: date

    @model_validator(mode="after")
    def _rules(self) -> Option:
        if self.status == "closed_to_new_customers" and not (
            self.existing_customers and self.successor
        ):
            raise ValueError(f"{self.id}: a closed option names existing_customers and successor")
        if any(t.unpriced for t in self.cost) and "target" in self.role:
            raise ValueError(f"{self.id}: an unpriced option is never a target")
        drivers = {d.name for d in self.drivers}
        for term in self.cost:
            if term.driver not in drivers:
                raise ValueError(f"{self.id}: cost driver {term.driver} is not in drivers")
        for term in self.cost:
            ref = term.price_ref
            if ref is None or not ref.by_variant:
                continue
            if set(ref.by_variant) != set(self.variants):
                raise ValueError(
                    f"{self.id}: cost {term.driver}: by_variant names {sorted(ref.by_variant)},"
                    f" the variants are {sorted(self.variants)}"
                )
            if "$variant" in ref.filters.values():
                raise ValueError(f"{self.id}: cost {term.driver}: $variant and by_variant")
        keys = [s.key for s in self.sources]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{self.id}: duplicate source keys")
        cited = [r.source for r in self.billing_rules]
        cited += [t.source for t in (*self.fits, *self.not_fits, *self.claims)]
        for key in cited:
            if key not in keys:
                raise ValueError(f"{self.id}: source {key} is not in sources")
        return self


class NearRule(_Model):
    """#174 review M2: the veto's facts are averages (hourly, per minute, per request) while
    the limit counts every second or every request. Within twice the limit the busiest moment
    may cross it, so this rule (half the threshold) gives a caveat: confidence capped at medium
    and the line below."""

    when: str
    when_by_option: dict[str, str] = Field(default_factory=dict)
    reason: str
    before_you_move: str

    def rule_for(self, option_id: str | None) -> str:
        if option_id is None:
            return self.when
        return self.when_by_option.get(option_id, self.when)

    def rules(self) -> list[str]:
        return [self.when, *self.when_by_option.values()]


class Veto(_Model):
    """One veto. ``when`` is the rule for every option in ``applies_to`` except those listed in
    ``when_by_option``, whose own threshold differs (a front door's payload or timeout limit).
    Every threshold lives here, next to its sources; an option's ``limits`` row must repeat its
    rule exactly (``load_catalogue`` checks it; review #168 I3)."""

    id: str
    applies_to: list[str] = Field(min_length=1)
    when: str
    when_by_option: dict[str, str] = Field(default_factory=dict)
    on_unknown: OnUnknown
    reason: str
    before_you_move: str | None = None
    #: A different "before you move" line for some options (#174 review round 2, 7: an
    #: edge-optimized REST API can be switched to Regional; an HTTP API can't).
    before_you_move_by_option: dict[str, str] = Field(default_factory=dict)
    sources: list[Source]
    #: X20 (#174 review I1, 22 Dec 2026): the veto rests on an AWS quota the customer can ask
    #: AWS to raise. True is then a caveat (the option stays in, confidence capped at medium,
    #: the "before you move" line says to ask for the increase), never a block.
    adjustable: bool = False
    near: NearRule | None = None
    #: #174 review round 2 (22 Dec 2026): what a caveat says when the rule is unknown. It says
    #: what we couldn't see and to check it before moving, never the limit as a fact. Required
    #: when ``on_unknown`` is ``caveat`` (adjustable and near vetoes are all caveats).
    unknown_reason: str | None = None
    unknown_before_you_move: str | None = None

    def before_you_move_for(self, option_id: str) -> str | None:
        """The "before you move" line for ``option_id``."""
        return self.before_you_move_by_option.get(option_id, self.before_you_move)

    @model_validator(mode="after")
    def _per_option(self) -> Veto:
        extra = sorted(set(self.when_by_option) - set(self.applies_to))
        if extra:
            raise ValueError(f"{self.id}: when_by_option names {extra}, not in applies_to")
        if set(self.before_you_move_by_option) - set(self.applies_to):
            raise ValueError(
                f"{self.id}: before_you_move_by_option names an option not in applies_to"
            )
        if self.near is not None and set(self.near.when_by_option) - set(self.applies_to):
            raise ValueError(f"{self.id}: near.when_by_option names an option not in applies_to")
        if self.on_unknown == "caveat" and not (
            self.unknown_reason and self.unknown_before_you_move
        ):
            raise ValueError(
                f"{self.id}: a caveat on unknown facts needs unknown_reason and "
                "unknown_before_you_move"
            )
        if self.adjustable and (self.on_unknown != "caveat" or not self.before_you_move):
            raise ValueError(
                f"{self.id}: an adjustable quota is a caveat with a before-you-move line"
            )
        return self

    def rule_for(self, option_id: str | None) -> str:
        if option_id is None:
            return self.when
        return self.when_by_option.get(option_id, self.when)


class KnownOption(_Model):
    """ADR-024 §3.4: exists, but S5b never assesses or recommends it."""

    id: str
    title: str
    status: Status
    source: Source
    why_not: str
