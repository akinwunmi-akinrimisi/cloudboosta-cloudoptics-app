"""Load and check the move catalogue (ADR-024 §5, §6.1; plan Task 12; S42, S45, AC8).

One YAML file per move (``m1.yaml`` … ``m36.yaml``) plus ``wa_ids.yaml``, the Well-Architected
best-practice ids the moves may cite (consolidated framework, release of 16 Nov 2026). The
ADR-023 architecture moves (M1-M12) keep their own ids in ``arch_wa_ids.yaml`` and their facts in
``arch_facts.yaml``.

**Versions** (#233 review I3). ``moves_version`` is S5b's: ``wa_ids.yaml`` and the tune and
re-platform moves only, the same inputs as before the architecture moves came, so they never
change it (S5b's approvals are tied to it, ``deploy.plan.decision_key``). ``arch_version`` covers
both WA id files, ``arch_facts.yaml`` and M1-M12.

Load-time rules, each raising ``CatalogueError`` naming the file:

- the schema (``moves/schema.py``) and S42 (no price keys; "up to X%" only in claims or quotes);
- ``detect`` and every confidence rule compile against ``options/facts.yaml`` and
  ``arch_facts.yaml``, with string literals among the declared values;
- every ``wa_bp`` is listed in ``wa_ids.yaml`` (an architecture move's may also be in
  ``arch_wa_ids.yaml``) and none is ``retired``;
- every ``requires`` entry is a declared answer (``answers.*``), a veto id, or
  ``template:<x.y.z>``; every target option exists in the option catalogue;
- ``conflicts_with`` is symmetric;
- IaC templates are ``str.format_map`` templates whose fields are declared facts written
  ``{namespace[name]}``; rendering is text only and never touches AWS (AC8).
"""

from __future__ import annotations

import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from cloudoptics.costmap.model import KINDS
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.catalogue import (
    OPTIONS_DIR,
    CatalogueError,
    _check_up_to,
    _Checker,
    _read,
    _validate,
    check_no_dollar_figures,
    check_no_price_keys,
    load_catalogue,
    version_of,
)
from cloudoptics.costmap.options.expr import fact_specs

MOVES_DIR = Path(__file__).parent
WA_FILE = "wa_ids.yaml"
ARCH_WA_FILE = "arch_wa_ids.yaml"
ARCH_FACTS_FILE = "arch_facts.yaml"
_TEMPLATE_REQ = re.compile(r"^template:\d+\.\d+\.\d+$")
_FIELD = re.compile(r"^(?P<ns>[a-z_]+)\[(?P<name>[a-z0-9_]+)\]$")
#: What a field renders as when its fact couldn't be read.
UNKNOWN_TEXT = "<couldn't check>"


@dataclass(frozen=True)
class MoveCatalogue:
    moves: Mapping[str, Move]
    #: S5b's (tune and re-platform moves); the architecture moves have ``arch_version``.
    moves_version: str
    wa_ids: frozenset[str]
    retired_wa_ids: frozenset[str]
    arch_version: str


def iac_fields(template: str) -> list[str]:
    """The fact names a template reads (``{profile[floor_util]}`` → ``profile.floor_util``)."""
    names: list[str] = []
    for _, field, _, _ in string.Formatter().parse(template):
        if field is None:
            continue
        match = _FIELD.match(field)
        if not match:
            raise CatalogueError(f"IaC field {{{field}}} must be written {{namespace[name]}}")
        names.append(f"{match['ns']}.{match['name']}")
    return names


def render_iac(template: str, facts: Mapping[str, object]) -> str:
    """Fill a template from facts (``namespace.name`` keys). Text only: nothing is applied."""
    nested: dict[str, dict[str, object]] = {}
    for name in iac_fields(template):
        ns, short = name.split(".", 1)
        value = facts.get(name)
        nested.setdefault(ns, {})[short] = UNKNOWN_TEXT if value is None else value
    return template.format_map(nested)


def _wa(root: Path, name: str = WA_FILE) -> tuple[frozenset[str], frozenset[str], bytes]:
    path = root / name
    raw = _read(path)
    ids = frozenset(str(item["id"]) for item in raw["ids"])
    retired = frozenset(str(item) for item in raw.get("retired") or [])
    if ids & retired:
        raise CatalogueError(f"{name}: ids both listed and retired: {sorted(ids & retired)}")
    return ids, retired, path.read_bytes()


def _blob(root: Path, name: str) -> bytes:
    return name.encode() + b"\0" + (root / name).read_bytes()


@lru_cache
def load_moves(root: Path = MOVES_DIR, options_root: Path = OPTIONS_DIR) -> MoveCatalogue:
    specs = fact_specs()
    facts = frozenset(specs)
    checker = _Checker(facts, specs)
    options = load_catalogue(options_root)
    wa_ids, retired, wa_blob = _wa(root)
    arch_ids, arch_retired, _ = _wa(root, ARCH_WA_FILE)
    if wa_ids & arch_ids:
        raise CatalogueError(f"{ARCH_WA_FILE}: ids also in {WA_FILE}: {sorted(wa_ids & arch_ids)}")
    retired |= arch_retired
    blobs = [WA_FILE.encode() + b"\0" + wa_blob]
    arch_blobs = [blobs[0], _blob(root, ARCH_WA_FILE), _blob(root, ARCH_FACTS_FILE)]
    moves: dict[str, Move] = {}
    for path in sorted(root.glob("m*.yaml")):
        blob = path.name.encode() + b"\0" + path.read_bytes()
        raw = _read(path)
        check_no_price_keys(raw, path.name)
        check_no_dollar_figures(raw, path.name)
        _check_up_to(raw, path.name)
        move: Move = _validate(Move, raw, path.name)
        if path.stem != move.id.lower():
            raise CatalogueError(f"{path.name}: file name must be the move id {move.id}")
        where = f"{path.name} {move.id}"
        (arch_blobs if move.kind == "architecture" else blobs).append(blob)
        citable = wa_ids | arch_ids if move.kind == "architecture" else wa_ids
        checker.predicate(move.detect, f"{where} detect")
        for rule in move.confidence_rules:
            checker.predicate(rule.when, f"{where} confidence")
        for bp in move.wa_bp:
            if bp in retired:
                raise CatalogueError(f"{where}: {bp} is retired ({WA_FILE})")
            if bp not in citable:
                raise CatalogueError(f"{where}: {bp} is not in {WA_FILE}")
        for req in move.requires:
            ok = (
                (req.startswith("answers.") and req in facts)
                or req in options.vetoes
                or bool(_TEMPLATE_REQ.match(req))
            )
            if not ok:
                raise CatalogueError(f"{where}: unknown requirement {req}")
        for target in move.target_options:
            if target not in options.options:
                raise CatalogueError(f"{where}: unknown target option {target}")
        for snippet in move.iac:
            odd = sorted(set(snippet.kinds) - KINDS)
            if odd:
                raise CatalogueError(f"{where} iac: unknown kinds {odd}")
            try:
                fields = iac_fields(snippet.template)
            except (CatalogueError, ValueError) as exc:
                raise CatalogueError(f"{where} iac: {exc}") from exc
            undeclared = sorted(set(fields) - facts)
            if undeclared:
                raise CatalogueError(f"{where} iac: undeclared facts {undeclared}")
        moves[move.id] = move
    for move in moves.values():
        for other in move.conflicts_with:
            if other not in moves:
                raise CatalogueError(f"{move.id}: conflicts with unknown move {other}")
            if move.id not in moves[other].conflicts_with:
                raise CatalogueError(f"{move.id} conflicts with {other} but not the reverse")
    return MoveCatalogue(
        moves=dict(sorted(moves.items(), key=lambda item: int(item[0][1:]))),
        moves_version=version_of("m", blobs),
        wa_ids=wa_ids | arch_ids,
        retired_wa_ids=retired,
        arch_version=version_of("a", arch_blobs),
    )


def requirement_kinds(move: Move) -> dict[str, list[str]]:
    """``requires`` split into answers, vetoes and template versions (for the UI and judges)."""
    out: dict[str, list[str]] = {"answers": [], "vetoes": [], "template": []}
    for req in move.requires:
        if req.startswith("answers."):
            out["answers"].append(req)
        elif req.startswith("template:"):
            out["template"].append(req.removeprefix("template:"))
        else:
            out["vetoes"].append(req)
    return out


@lru_cache
def wa_pages(root: Path = MOVES_DIR) -> Mapping[str, tuple[str, str]]:
    """Each Well-Architected best-practice id of ``wa_ids.yaml`` and ``arch_wa_ids.yaml``: its
    title and its page."""
    return {
        str(item["id"]): (str(item["title"]), str(item["url"]))
        for name in (WA_FILE, ARCH_WA_FILE)
        for item in _read(root / name)["ids"]
    }
