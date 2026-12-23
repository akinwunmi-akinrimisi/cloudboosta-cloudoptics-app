"""Load and check the deployment-option catalogue (ADR-024 §3, §6.3; plan Task 10, S42).

Files in this package directory:

- one YAML file per §3.3 option (a mapping), plus ``components.yaml`` (``entries:``, a list);
- ``vetoes.yaml`` (``vetoes:``), ``known.yaml`` (``known:``, the §3.4 list), ``facts.yaml``.

The loader validates every file with the strict, frozen models of ``schema.py`` and then the
S42 rules that span files:

- no key containing ``price``, ``rate`` or ``usd`` other than ``price_ref`` and ``unpriced``
  (no numeric price);
- a ``factor`` other than 1 appears as a percentage or ratio in one of the entry's quotes;
- "up to X%" text only inside ``claims`` (which no predicate can read), or in the quote of a
  source that only claims cite;
- every ``limits[].veto`` exists, applies to the option and has the same ``on_unknown``;
- every predicate compiles against ``facts.yaml`` and compares str facts only with their
  declared values; every ``required_facts`` name is declared;
- a closed option names a successor that is itself in the catalogue.

Staleness (``verified_at`` older than 120 days, §3.6) is **not** a load error, so a stale entry
never stops reports: ``stale_entries`` reports it, CI fails on it
(``tests/test_options_catalogue.py``) and the daily ``catalogue.freshness`` job emails staff.

Versions: ``options_version`` is ``"o"`` + the first 12 hex digits of SHA-256 over the option,
component, fact and known files' bytes in name order; ``vetoes_version`` likewise (``"v"``) over
``vetoes.yaml``. Line endings are normalised to LF first, so a Windows checkout (CRLF) gives the
same version as Linux.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import ValidationError

from cloudoptics.costmap.options.expr import (
    UNKNOWN,
    Expr,
    ExprError,
    compile_expr,
    fact_specs,
)
from cloudoptics.costmap.options.schema import KnownOption, Option, Source, Veto

OPTIONS_DIR = Path(__file__).parent
VETOES_FILE = "vetoes.yaml"
KNOWN_FILE = "known.yaml"
FACTS_FILE = "facts.yaml"
COMPONENTS_FILE = "components.yaml"
#: ADR-024 §3.6: an entry older than this fails CI and the daily freshness job.
FRESH_DAYS = 120

VetoOutcome = Literal["clear", "blocked", "unknown_block", "caveat"]

_PRICE_KEY = re.compile(r"price|rate|usd", re.IGNORECASE)
_UP_TO = re.compile(r"up to \d+(\.\d+)?\s?%", re.IGNORECASE)


class CatalogueError(ValueError):
    """A catalogue file breaks the schema or an S42 rule (names the file and entry)."""


@dataclass(frozen=True)
class Catalogue:
    options: Mapping[str, Option]
    vetoes: Mapping[str, Veto]
    facts: frozenset[str]
    known: Mapping[str, KnownOption]
    options_version: str
    vetoes_version: str
    #: Compiled predicates by source text (limits, vetoes, confidence rules).
    compiled: Mapping[str, Expr]


def version_of(prefix: str, blobs: Iterable[bytes]) -> str:
    digest = hashlib.sha256()
    for blob in blobs:
        digest.update(blob.replace(b"\r\n", b"\n"))
    return prefix + digest.hexdigest()[:12]


#: The schema's own keys that name pricing without holding a number.
PRICE_WORD_KEYS = frozenset({"price_ref", "unpriced"})


def check_no_price_keys(node: Any, where: str, path: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key not in PRICE_WORD_KEYS and _PRICE_KEY.search(str(key)):
                raise CatalogueError(f"{where}: key {path}.{key} looks like a price field (S42)")
            if key != "price_ref":
                check_no_price_keys(value, where, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            check_no_price_keys(value, where, f"{path}[{i}]")


_DOLLAR = re.compile(r"\$\s?\d")


def check_no_dollar_figures(node: Any, where: str, path: str = "") -> None:
    """No "$<digits>" in our own free text (notes, reasons, claims, comments are not loaded).
    Source quotes are exempt: they are AWS's dated words, shown as quotes (review #168 M8)."""
    if isinstance(node, str):
        if _DOLLAR.search(node) and not path.endswith(".quote"):
            raise CatalogueError(f"{where}: dollar figure in our own text at {path}: {node!r}")
    elif isinstance(node, dict):
        for key, value in node.items():
            check_no_dollar_figures(value, where, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            check_no_dollar_figures(value, where, f"{path}[{i}]")


def _check_up_to(node: Any, where: str, path: str = "") -> None:
    """Raw-file pass: no "up to X%" outside ``claims``. Source quotes are checked per option
    afterwards (``_check_claim_quotes``): a quote may hold one only if only claims cite it."""
    if isinstance(node, str):
        if _UP_TO.search(node) and ".claims" not in path and ".sources[" not in path:
            raise CatalogueError(f"{where}: 'up to X%' outside claims at {path}")
    elif isinstance(node, dict):
        for key, value in node.items():
            _check_up_to(value, where, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _check_up_to(value, where, f"{path}[{i}]")


def _check_claim_quotes(option: Option) -> None:
    by_claims = {c.source for c in option.claims}
    by_others = {r.source for r in option.billing_rules}
    by_others |= {t.source for t in (*option.fits, *option.not_fits)}
    for source in option.sources:
        if _UP_TO.search(source.quote) and (source.key not in by_claims or source.key in by_others):
            raise CatalogueError(
                f"{option.id}: source {source.key} quotes 'up to X%' but backs more than claims"
            )


def _factor_forms(factor: Decimal) -> set[str]:
    pct = (factor * 100).normalize()
    pct_text = format(pct, "f")
    ratio = format(factor.normalize(), "f")
    return {f"{pct_text}%", f"{pct_text} %", f"{pct_text} percent", ratio}


def factor_in_quotes(factor: Decimal, sources: Sequence[Source]) -> bool:
    """True when the factor appears in a quote as a percentage ("15%") or a ratio ("0.15")."""
    forms = _factor_forms(factor)
    for source in sources:
        for form in forms:
            if re.search(rf"(?<![\d.]){re.escape(form)}", source.quote):
                return True
    return False


def _read(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CatalogueError(f"{path.name}: not valid YAML ({exc})") from exc


def _validate(model: Any, data: Any, where: str) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise CatalogueError(f"{where}: {exc}") from exc


class _Checker:
    def __init__(self, facts: frozenset[str], specs: Mapping[str, Mapping[str, Any]]) -> None:
        self.facts = facts
        self.specs = specs
        self.compiled: dict[str, Expr] = {}

    def predicate(self, src: str, where: str) -> Expr:
        try:
            expr = self.compiled.get(src) or compile_expr(src, self.facts)
        except ExprError as exc:
            raise CatalogueError(f"{where}: {exc} in {src!r}") from exc
        if not expr.is_predicate(self.specs):
            raise CatalogueError(
                f"{where}: {src!r} must answer true, false or unknown (a comparison or a bool fact)"
            )
        for name, literal in expr.literals:
            allowed = self.specs[name].get("values")
            if allowed is not None and literal not in allowed:
                raise CatalogueError(
                    f"{where}: {name} is compared with {literal!r}; allowed {allowed}"
                )
        self.compiled[src] = expr
        return expr


@lru_cache
def load_catalogue(root: Path = OPTIONS_DIR) -> Catalogue:
    specs = fact_specs()
    facts = frozenset(specs)
    checker = _Checker(facts, specs)
    option_blobs: list[bytes] = []
    options: dict[str, Option] = {}
    raw_vetoes: Any = None
    raw_known: Any = None
    vetoes_blob = b""
    for path in sorted(root.glob("*.yaml")):
        blob = path.read_bytes()
        if path.name == VETOES_FILE:
            vetoes_blob = blob
            raw_vetoes = _read(path)
            check_no_price_keys(raw_vetoes, path.name)
            check_no_dollar_figures(raw_vetoes, path.name)
            _check_up_to(raw_vetoes, path.name)
            continue
        option_blobs.append(path.name.encode() + b"\0" + blob)
        if path.name == FACTS_FILE:
            continue
        raw = _read(path)
        check_no_price_keys(raw, path.name)
        check_no_dollar_figures(raw, path.name)
        _check_up_to(raw, path.name)
        if path.name == KNOWN_FILE:
            raw_known = raw
            continue
        entries = raw["entries"] if path.name == COMPONENTS_FILE else [raw]
        for entry in entries:
            option = _validate(Option, entry, f"{path.name}")
            if option.id in options:
                raise CatalogueError(f"{path.name}: option {option.id} defined twice")
            if path.name != COMPONENTS_FILE and path.stem != option.id:
                raise CatalogueError(f"{path.name}: file name must be the option id {option.id}")
            options[option.id] = option
    if raw_vetoes is None or raw_known is None:
        raise CatalogueError(f"{root}: {VETOES_FILE} and {KNOWN_FILE} are required")

    vetoes: dict[str, Veto] = {}
    for item in raw_vetoes["vetoes"]:
        veto = _validate(Veto, item, f"{VETOES_FILE}")
        if veto.id in vetoes:
            raise CatalogueError(f"{VETOES_FILE}: veto {veto.id} defined twice")
        checker.predicate(veto.when, f"{VETOES_FILE} {veto.id}")
        for option_id, rule in veto.when_by_option.items():
            checker.predicate(rule, f"{VETOES_FILE} {veto.id} for {option_id}")
        for rule in veto.near.rules() if veto.near else ():
            checker.predicate(rule, f"{VETOES_FILE} {veto.id} near")
        for option_id in veto.applies_to:
            if option_id not in options:
                raise CatalogueError(f"{VETOES_FILE} {veto.id}: unknown option {option_id}")
        vetoes[veto.id] = veto

    known: dict[str, KnownOption] = {}
    for item in raw_known["known"]:
        k = _validate(KnownOption, item, KNOWN_FILE)
        if k.id in known or k.id in options:
            raise CatalogueError(f"{KNOWN_FILE}: {k.id} is listed twice")
        known[k.id] = k

    for option in options.values():
        where = f"{option.id}"
        for limit in option.limits:
            veto_def = vetoes.get(limit.veto)
            if veto_def is None:
                raise CatalogueError(f"{where}: limit names unknown veto {limit.veto}")
            if limit.on_unknown != veto_def.on_unknown:
                raise CatalogueError(f"{where}: {limit.veto} on_unknown differs from vetoes.yaml")
            if option.id not in veto_def.applies_to:
                raise CatalogueError(f"{where}: {limit.veto} does not apply to this option")
            checker.predicate(limit.when, f"{where} limit {limit.veto}")
            if limit.when != veto_def.rule_for(option.id):
                raise CatalogueError(
                    f"{where}: {limit.veto} when {limit.when!r} differs from vetoes.yaml "
                    f"({veto_def.rule_for(option.id)!r})"
                )
        for rule in option.confidence_rules:
            checker.predicate(rule.when, f"{where} confidence rule")
        _check_claim_quotes(option)
        for name in option.required_facts:
            if name not in facts:
                raise CatalogueError(f"{where}: required fact {name} is undeclared")
        for term in option.cost:
            if term.factor != 1 and not factor_in_quotes(term.factor, option.sources):
                raise CatalogueError(f"{where}: factor {term.factor} is in no source quote")
        if option.successor is not None and option.successor not in options:
            raise CatalogueError(f"{where}: successor {option.successor} is not an option")

    return Catalogue(
        options=options,
        vetoes=vetoes,
        facts=facts,
        known=known,
        options_version=version_of("o", option_blobs),
        vetoes_version=version_of("v", [vetoes_blob]),
        compiled=checker.compiled,
    )


def stale_entries(cat: Catalogue, today: date) -> list[str]:
    """Option ids whose ``verified_at`` is more than 120 days before ``today`` (§3.6)."""
    oldest = today - timedelta(days=FRESH_DAYS)
    return sorted(o.id for o in cat.options.values() if o.verified_at < oldest)


def evaluate_veto(
    v: Veto, facts: Mapping[str, object], option_id: str | None = None
) -> VetoOutcome:
    """§6.3: true blocks (a quota AWS can raise, ``adjustable``: a caveat, X20); false is clear
    unless the ``near`` rule holds (an average within twice the limit: a caveat, #174 M2);
    unknown follows
    ``on_unknown`` (block → ``unknown_block``). With ``option_id``, that option's own rule
    (``Veto.rule_for``) is evaluated."""
    result = compile_expr(v.rule_for(option_id), frozenset(fact_specs())).eval(facts)
    if result is not UNKNOWN and not isinstance(result, bool):
        raise CatalogueError(f"{v.id}: when gave {result!r}; it must be true, false or unknown")
    if result is UNKNOWN:
        return "unknown_block" if v.on_unknown == "block" else "caveat"
    if not result:
        near = v.near and compile_expr(v.near.rule_for(option_id), frozenset(fact_specs()))
        return "caveat" if near and near.eval(facts) is True else "clear"
    return "caveat" if v.adjustable else "blocked"
