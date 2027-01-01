"""The digest of what decides each rule's findings, for the guard in ``test_rule_versions.py``.

Verification tells a rule fix from the customer's fix by the rule version stored on each row
(RULE-FIX-VERIFY): a change to what a rule finds must bump ``RuleSpec.version``. This module
gives each registered rule a digest of the code that decides what it finds, and
``data/rule_digests.json`` holds the digest with the version it was recorded under. A changed
digest under the same version fails the guard: "bump the rule version".

Two more entries (review of #269, round 1):

- ``engine``: the shared path every finding goes through (``engine.run_analysis`` and what it
  reaches: the resources read, those the workspace ignores, the fingerprint that keys a row,
  the upsert, which row is primary), versioned by ``registry.ENGINE_VERSION``, which every row
  stores; a changed digest under the same version fails with "bump the engine version" (S2).
  Left out, as ``ENGINE_LEAVES`` says why: the rules, verification, and the loaders the rules'
  own digests cover.
- R8 nets the savings of the open R4-R7 and R16 recommendations out of the bill it sizes the
  plan from (``commitments.service.netted_savings``), so its digest also follows those rules,
  keeping the candidate fields that set a saving and which row is primary (``NETS``, S3).

What the digest covers, read from the source (never from live objects, whose state can
change while tests run):

- the rule's function, and every function, class, method and module constant of
  ``cloudoptics`` it reaches by name or as a module attribute (``billing._window``);
- the settings it reads (``settings.idle_days``: the field's default; a method), the
  ``PriceBook`` methods it calls (``prices.price``), and the loader behind each input it
  reads from the context (``ctx.billing``: ``billing.load_billing``, ...).

What it leaves out, so wording does not fail the guard: docstrings, comments, layout,
annotations, the fields of the emitted ``Candidate`` other than ``rule_id`` and ``resource``
(its title, fix, console steps, evidence and costs say what was found, not whether;
``resource`` keys the stored row), and, inside a function, the assignments only those fields
read (``steps = [_cli(...)]`` for ``fix=``), with what they call. The data classes every rule
shares (``Candidate``, ``Resource``, ``Context``, ``BilledUsage``) are not followed. A
function's parameters and locals are read by where they are bound, not by name, so renaming
one does not change the digest (review of #269, round 1: N3).

The limit of following by name (N5): the settings, the price book and the context are
followed by the name they are read through (``settings.X``, ``prices.X``, ``ctx.X``), not by
their type. ``misnamed`` lists any parameter or field of those types named otherwise (the
guard's tests keep it empty); a local alias (``s = ctx.settings; s.idle_days``) is not
followed and no test finds it, so read those through the usual name.

A false alarm (a change that cannot alter what a rule finds) costs a bump, or
``--write --same-version "<rule>" --reason "<why>"``, which writes the reason into the
recorded file, so the diff carries a claim reviewers can reject. A missed change costs a
customer savings they did not make, so the digest errs on the wide side.

Record after a bump, from ``apps/api``: ``uv run python tests/rule_digests.py --write``.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import importlib
import inspect
import json
import re
import sys
import textwrap
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

PATH = Path(__file__).parent / "data" / "rule_digests.json"
WRITE = "uv run python tests/rule_digests.py --write"

# Rules found outside the per-resource loop (``RuleSpec.evaluate`` is None): their function.
OUTSIDE_THE_LOOP = {"R8_savings_plan": "cloudoptics.commitments.service:r8_candidates"}
# The emitted candidate: only these fields decide what is found and which row it is.
CANDIDATE = "Candidate"
CANDIDATE_KEEPS = frozenset({"rule_id", "resource"})
# A rule whose findings net other rules' savings: the module constant, a pattern of rule IDs,
# naming the rules it nets (S3). Their digests for it keep the fields that set a saving and
# which row for a resource is primary (``engine.score``), since the netting reads both.
NETS = {"R8_savings_plan": ("cloudoptics.commitments.service", "NETTED_RULES")}
NETTED_KEEPS = CANDIDATE_KEEPS | {"cost_now", "cost_after", "confidence", "effort", "risk_factors"}
# The shared engine path: its entry in the recorded file, where it starts, and its version.
ENGINE = "engine"
ENGINE_START = "cloudoptics.analysis.engine:run_analysis"
# Not followed from the engine path (a module, or "module:name"), each with the reason.
ENGINE_LEAVES = (
    # The rules: each has its own digest and version.
    "cloudoptics.analysis.registry",
    *OUTSIDE_THE_LOOP.values(),
    # What happens to a row once found or not: not what is found.
    "cloudoptics.recommendations.verification",
    # The rules' inputs: in the digest of each rule that reads them (``INPUTS``).
    "cloudoptics.analysis.engine:build_context",
    "cloudoptics.analysis.billing:load_billing",
    "cloudoptics.analysis.billing:newest_bill_days",
    "cloudoptics.metrics.puller:load_usage",
    "cloudoptics.analysis.pricing:load_price_book",
    # The workspace's own settings (not versioned yet, ADR-031); the members the path reads,
    # ``ignores`` and ``disabled_rules``, are followed.
    "cloudoptics.analysis.settings:load_rule_settings",
    # The fix's console link, the funnel event, the session, ids and deployment settings.
    "cloudoptics.analysis.engine:_fix",
    "cloudoptics.analytics",
    "cloudoptics.platform",
)
# Followed by the name they are read through (``_Reach.record``), so named so everywhere (N5).
FOLLOWED_BY_NAME = {
    "RuleSettings": frozenset({"settings"}),
    "PriceBook": frozenset({"prices"}),
    "Context": frozenset({"ctx", "context"}),
}
# Calls that only fill a local (``steps.append(...)``): a write, not a read, of it.
FILLS = frozenset({"append", "extend", "insert", "update", "add", "setdefault"})
# Data classes every rule shares: their fields carry values, not decisions.
SHAPES = frozenset(
    {
        "cloudoptics.analysis.rules:Candidate",
        "cloudoptics.analysis.rules:Resource",
        "cloudoptics.analysis.rules:Context",
        "cloudoptics.analysis.rules:BilledUsage",
    }
)
SETTINGS = ("cloudoptics.analysis.settings", "RuleSettings")
PRICES = ("cloudoptics.analysis.pricing", "PriceBook")
# The loader behind each input a rule reads from its context.
INPUTS = {
    "billing": "cloudoptics.analysis.billing:load_billing",
    "bill_ends": "cloudoptics.analysis.billing:newest_bill_days",
    "usage": "cloudoptics.metrics.puller:load_usage",
    "prices": "cloudoptics.analysis.pricing:load_price_book",
    "inventory": "cloudoptics.analysis.engine:build_context",
    "instances": "cloudoptics.analysis.engine:build_context",
    "snapshots": "cloudoptics.analysis.engine:build_context",
    "volumes": "cloudoptics.analysis.engine:build_context",
    "live_volumes": "cloudoptics.analysis.engine:build_context",
}


# --- Normalising source --------------------------------------------------------------------


class _Strip(ast.NodeTransformer):
    """Drop what cannot change a finding: docstrings, annotations, stray strings, and the
    emitted candidate's fields other than ``keeps``."""

    def __init__(self, keeps: frozenset[str] = CANDIDATE_KEEPS) -> None:
        self.keeps = keeps

    def _body(self, node: Any) -> Any:
        self.generic_visit(node)
        node.body = [s for s in node.body if not _is_string(s)]
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> Any:
        node.returns = None
        node.type_params = []
        return _prune(self._body(node))

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> Any:
        node.returns = None
        node.type_params = []
        return _prune(self._body(node))

    def visit_ClassDef(self, node: ast.ClassDef) -> Any:
        return self._body(node)

    def visit_arg(self, node: ast.arg) -> Any:
        node.annotation = None
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> Any:
        if node.value is None:
            return None
        return self.visit(ast.Assign(targets=[node.target], value=node.value))

    def visit_Expr(self, node: ast.Expr) -> Any:
        return None if _is_string(node) else self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> Any:
        if _name(node.func) == CANDIDATE:
            node.keywords = [k for k in node.keywords if k.arg in self.keeps]
        return self.generic_visit(node)


def _writes(stmt: ast.stmt) -> set[str] | None:
    """The locals a statement only writes (``x = ...``, ``x[k] = ...``, ``x += ...``,
    ``x.append(...)``), or None for any other statement."""
    if isinstance(stmt, ast.AugAssign):
        return {stmt.target.id} if isinstance(stmt.target, ast.Name) else None
    if isinstance(stmt, ast.Expr):
        call = stmt.value
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.attr in FILLS
        ):
            return {call.func.value.id}
        return None
    if not isinstance(stmt, ast.Assign) or any(
        isinstance(n, (ast.Yield, ast.YieldFrom, ast.NamedExpr)) for n in ast.walk(stmt.value)
    ):
        return None
    names: set[str] = set()
    for target in stmt.targets:
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
            names.add(target.value.id)
        elif isinstance(target, (ast.Tuple, ast.List)) and all(
            isinstance(e, ast.Name) for e in target.elts
        ):
            names |= {e.id for e in target.elts if isinstance(e, ast.Name)}
        else:
            return None
    return names


def _blocks(node: ast.AST) -> list[list[ast.stmt]]:
    """The statement lists in a function, not those of the functions and classes in it."""
    out: list[list[ast.stmt]] = []
    children: list[ast.AST] = [*getattr(node, "handlers", []), *getattr(node, "cases", [])]
    for name in ("body", "orelse", "finalbody"):
        stmts = getattr(node, name, None)
        if isinstance(stmts, list) and all(isinstance(s, ast.stmt) for s in stmts):
            out.append(stmts)
            children += [
                s
                for s in stmts
                if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            ]
    for child in children:
        out += _blocks(child)
    return out


def _loads(node: ast.AST) -> dict[str, int]:
    counts: dict[str, int] = {}
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            counts[n.id] = counts.get(n.id, 0) + 1
    return counts


def _emptied(stmt: ast.stmt) -> bool:
    """A loop or ``if`` left with nothing to do."""
    return isinstance(stmt, (ast.For, ast.AsyncFor, ast.If)) and not stmt.body and not stmt.orelse


def _prune(fn: Any) -> Any:
    """Drop the function's assignments to locals nothing else reads (once the candidate's
    other fields are gone, what only they read), and the loops and ``if``s left empty, until
    none is left."""
    while True:
        total = _loads(fn)
        writers = [
            (block, stmt, names)
            for block in _blocks(fn)
            for stmt in block
            if (names := _writes(stmt)) is not None
        ]
        own: dict[str, int] = {}
        for _, stmt, names in writers:
            for name, count in _loads(stmt).items():
                if name in names:
                    own[name] = own.get(name, 0) + count
        dead = [
            (block, stmt)
            for block, stmt, names in writers
            if all(total.get(n, 0) - own.get(n, 0) == 0 for n in names)
        ] + [(block, stmt) for block in _blocks(fn) for stmt in block if _emptied(stmt)]
        if not dead:
            return fn
        for block, stmt in dead:
            block[:] = [s for s in block if s is not stmt]


def _is_string(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dump(node: Any) -> str:
    """The tree as text without positions, empty fields or ``None``: stable across layout."""
    if isinstance(node, ast.AST):
        fields = [
            f"{name}={_dump(value)}"
            for name, value in ast.iter_fields(node)
            if value is not None and value != []
        ]
        return f"{type(node).__name__}({','.join(fields)})"
    if isinstance(node, list):
        return "[" + ",".join(_dump(n) for n in node) + "]"
    return repr(node)


def _stripped(nodes: list[ast.stmt], keeps: frozenset[str] = CANDIDATE_KEEPS) -> list[ast.stmt]:
    module = ast.Module(body=[copy.deepcopy(n) for n in nodes], type_ignores=[])
    return _Strip(keeps).visit(module).body  # type: ignore[no-any-return]


def _bound(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """The names the function binds (its parameters, then what it assigns, lambdas and
    functions inside it included), in a fixed order; not those it declares global."""
    declared = {
        name for n in ast.walk(fn) if isinstance(n, (ast.Global, ast.Nonlocal)) for name in n.names
    }
    out: list[str] = []
    for n in ast.walk(fn):
        if isinstance(n, ast.arguments):
            args = [*n.posonlyargs, *n.args, n.vararg, *n.kwonlyargs, n.kwarg]
            names = [a.arg for a in args if a is not None]
        elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            names = [n.id]
        else:
            continue
        out += [name for name in names if name not in declared and name not in out]
    return out


class _Rename(ast.NodeTransformer):
    def __init__(self, names: dict[str, str]) -> None:
        self.names = names

    def visit_Name(self, node: ast.Name) -> Any:
        node.id = self.names.get(node.id, node.id)
        return node

    def visit_arg(self, node: ast.arg) -> Any:
        node.arg = self.names.get(node.arg, node.arg)
        return node


def _canonical(nodes: list[ast.stmt]) -> list[ast.stmt]:
    """Each function's parameters and locals renamed by the order they are bound (``$0``,
    ``$1``: not a name Python allows), so a rename is not a change (N3). Names it reads but
    does not bind (helpers, constants, builtins) keep theirs."""
    out = [copy.deepcopy(n) for n in nodes]
    for top in out:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = {name: f"${i}" for i, name in enumerate(_bound(top))}
            _Rename(names).visit(top)
    return out


def normalise(source: str, keeps: frozenset[str] = CANDIDATE_KEEPS) -> str:
    """The source as the digest reads it."""
    return _dump(_canonical(_stripped(ast.parse(textwrap.dedent(source)).body, keeps)))


@dataclass
class _Uses:
    names: set[str] = field(default_factory=set)
    attributes: set[tuple[str, str]] = field(default_factory=set)  # (base name, attribute)


def _uses(nodes: list[ast.stmt]) -> _Uses:
    uses = _Uses()
    for top in nodes:
        for node in ast.walk(ast.Module(body=[top], type_ignores=[])):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                uses.names.add(node.id)
            elif isinstance(node, ast.Attribute):
                base = _name(node.value)
                if base is not None:
                    uses.attributes.add((base, node.attr))
    return uses


def referenced(source: str) -> set[str]:
    """The names the normalised source reads (``base.attr`` for attributes)."""
    uses = _uses(_stripped(ast.parse(textwrap.dedent(source)).body))
    return uses.names | {f"{b}.{a}" for b, a in uses.attributes}


# --- Following names through the source ----------------------------------------------------


@dataclass(frozen=True)
class _Module:
    name: str
    # Top-level name -> the statements that define it.
    index: dict[str, list[ast.stmt]]
    # The module's own imports of ``cloudoptics`` (``_imports``).
    aliases: dict[str, tuple[str, str | None]]


@cache
def _module(name: str) -> _Module | None:
    try:
        module = importlib.import_module(name)
    except ImportError:
        return None
    path = getattr(module, "__file__", None)
    if not path or not path.endswith(".py"):
        return None
    tree = ast.parse(Path(path).read_text("utf-8"))
    index: dict[str, list[ast.stmt]] = {}
    for node in tree.body:
        for defined in _defined(node):
            index.setdefault(defined, []).append(node)
    imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom, ast.If))]
    return _Module(name, index, _imports(imports))


@cache
def _is_module(name: str) -> bool:
    try:
        importlib.import_module(name)
    except ImportError:
        return False
    return True


def _imports(nodes: list[ast.stmt]) -> dict[str, tuple[str, str | None]]:
    """Alias -> (module, name), or (module, None) for a module alias; ``cloudoptics`` only."""
    out: dict[str, tuple[str, str | None]] = {}
    for top in nodes:
        for node in ast.walk(top):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cloudoptics"):
                for a in node.names:
                    full = f"{node.module}.{a.name}"
                    target = (full, None) if _is_module(full) else (node.module or "", a.name)
                    out[a.asname or a.name] = target
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("cloudoptics") and a.asname:
                        out[a.asname] = (a.name, None)
    return out


def _defined(node: ast.stmt) -> list[str]:
    """The names a top-level statement defines."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
    return []


def _member(cls: ast.ClassDef, attr: str) -> list[ast.stmt]:
    return [
        n
        for n in cls.body
        if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == attr)
        or (isinstance(n, ast.AnnAssign) and _name(n.target) == attr)
        or (isinstance(n, ast.Assign) and any(_name(t) == attr for t in n.targets))
    ]


class _Reach:
    """Every piece of source one rule reaches: key -> normalised text. ``keeps``: the fields of
    an emitted candidate kept; ``leaves``: modules and "module:name" keys not followed."""

    def __init__(
        self, keeps: frozenset[str] = CANDIDATE_KEEPS, leaves: tuple[str, ...] = ()
    ) -> None:
        self.seen: dict[str, str] = {}
        self.keeps = keeps
        self.leaves = leaves

    def leaf(self, module: str, name: str) -> bool:
        key = f"{module}:{name}"
        return any(
            key == leaf or module == leaf or module.startswith(f"{leaf}.") for leaf in self.leaves
        )

    def start(self, key: str) -> dict[str, str]:
        module, qualname = key.split(":")
        self.name(module, qualname)
        if key not in self.seen:
            raise LookupError(f"{key}: not found in the source")
        return self.seen

    def name(
        self, module: str, name: str, local: dict[str, tuple[str, str | None]] | None = None
    ) -> None:
        """Follow ``name`` as read in ``module`` (``local``: imports inside the function)."""
        if local and name in local:
            target_module, target = local[name]
            if target is not None:
                self.name(target_module, target)
            return
        if self.leaf(module, name):
            return
        found = _module(module)
        if found is None:
            return
        statements = found.index.get(name, [])
        if not statements:
            target = found.aliases.get(name)
            if target is not None and target[1] is not None:
                self.name(target[0], target[1])
            return
        key = f"{module}:{name}"
        if key in self.seen or key in SHAPES:
            return
        if len(statements) == 1 and isinstance(statements[0], ast.ClassDef):
            self.klass(found, statements[0])
            return
        self.record(found, key, statements)

    def klass(self, found: _Module, cls: ast.ClassDef) -> None:
        """A class: its class-level statements (fields and defaults) and each method."""
        key = f"{found.name}:{cls.name}"
        fields = [n for n in cls.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        header = ast.ClassDef(
            name=cls.name,
            bases=cls.bases,
            keywords=cls.keywords,
            body=fields or [ast.Pass()],
            decorator_list=cls.decorator_list,
            type_params=[],
        )
        self.record(found, key, [header])
        for n in cls.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.record(found, f"{key}.{n.name}", [n])

    def member(self, where: tuple[str, str], attr: str) -> None:
        module, cls_name = where
        key = f"{module}:{cls_name}.{attr}"
        found = _module(module)
        if key in self.seen or found is None or self.leaf(module, f"{cls_name}.{attr}"):
            return
        [cls] = [n for n in found.index[cls_name] if isinstance(n, ast.ClassDef)]
        statements = _member(cls, attr)
        if statements:
            self.record(found, key, statements)

    def record(self, found: _Module, key: str, statements: list[ast.stmt]) -> None:
        stripped = _stripped(statements, self.keeps)
        self.seen[key] = _dump(_canonical(stripped))
        local = _imports(stripped)
        uses = _uses(stripped)
        for name in sorted(uses.names):
            self.name(found.name, name, local)
        aliases = {**found.aliases, **local}
        for base, attr in sorted(uses.attributes):
            alias = aliases.get(base)
            if alias is not None and alias[1] is None:
                self.name(alias[0], attr)
            if base in ("ctx", "context") and attr in INPUTS:
                self.name(*INPUTS[attr].split(":"))
            if base == "settings":
                self.member(SETTINGS, attr)
            if base == "prices":
                self.member(PRICES, attr)


def reach(rule_key: str) -> dict[str, str]:
    """What one rule's digest covers: ``"module:qualname"`` -> normalised source (the rules it
    nets: ``"netted:module:qualname"``). ``rule_key`` is one of the spec's rule IDs, or
    ``ENGINE`` for the engine path."""
    from cloudoptics.analysis import registry

    if rule_key == ENGINE:
        return _engine_reach()
    spec = next(s for s in registry.all_rules() if rule_key in s.rule_ids)
    return _rule_reach(spec)


def _engine_reach() -> dict[str, str]:
    return _Reach(leaves=ENGINE_LEAVES).start(ENGINE_START)


def _rule_reach(spec: Any) -> dict[str, str]:
    reached = _Reach().start(_function(spec))
    for rule_id in spec.rule_ids:
        if rule_id in NETS:
            reached |= _netted(*NETS[rule_id])
    return reached


def _netted(module: str, constant: str) -> dict[str, str]:
    """The rules a netting rule nets (those with a rule ID the module constant's pattern
    matches), with ``NETTED_KEEPS``, keyed ``netted:<key>``."""
    from cloudoptics.analysis import registry

    found = _module(module)
    assert found is not None, module
    [assign] = found.index[constant]
    assert isinstance(assign, ast.Assign), constant
    pattern = re.compile(ast.literal_eval(assign.value))
    out: dict[str, str] = {}
    for spec in registry.all_rules():
        if spec.evaluate is not None and any(pattern.search(r) for r in spec.rule_ids):
            reached = _Reach(keeps=NETTED_KEEPS).start(_function(spec))
            out |= {f"netted:{k}": v for k, v in reached.items()}
    return out


def _function(spec: Any) -> str:
    if spec.evaluate is None:
        return OUTSIDE_THE_LOOP[", ".join(spec.rule_ids)]
    fn = inspect.unwrap(spec.evaluate)
    return f"{fn.__module__}:{fn.__qualname__}"


def digest(reached: dict[str, str]) -> str:
    text = "\n".join(f"{k}\n{v}" for k, v in sorted(reached.items()))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# --- The recorded file and the guard -------------------------------------------------------


def current() -> dict[str, dict[str, Any]]:
    """Every registered rule, and the engine path: its function, version and digest, as the
    code is now."""
    from cloudoptics.analysis import registry

    out: dict[str, dict[str, Any]] = {}
    for spec in registry.all_rules():
        out[", ".join(spec.rule_ids)] = {
            "function": _function(spec),
            "version": spec.version,
            "digest": digest(_rule_reach(spec)),
        }
    out[ENGINE] = {
        "function": ENGINE_START,
        "version": registry.ENGINE_VERSION,
        "digest": digest(_engine_reach()),
    }
    return dict(sorted(out.items()))


def recorded() -> dict[str, dict[str, Any]]:
    return json.loads(PATH.read_text("utf-8"))  # type: ignore[no-any-return]


def _core(entry: dict[str, Any]) -> dict[str, Any]:
    """What the guard compares: not a recorded ``same_version`` reason."""
    return {k: entry[k] for k in ("function", "version", "digest")}


def _order(version: int | str) -> tuple[int, ...]:
    """A rule's version (a number) or the engine's (numbers joined by dots), comparable."""
    return tuple(int(part) for part in str(version).split("."))


def _bump(key: str, entry: dict[str, Any]) -> str:
    version = entry["version"]
    if key == ENGINE:
        return (
            f"{key}: the shared engine path changed ({entry['function']} and what it reaches) "
            f"but ENGINE_VERSION is still {version}: bump the engine version (ENGINE_VERSION, "
            "analysis/registry.py), so the open recommendations the changed path no longer finds "
            f"expire instead of counting as the customer's fix; then `{WRITE}`. A change that "
            f'cannot change what is found: `{WRITE} --same-version {key} --reason "<why>"`.'
        )
    return (
        f"{key}: the code that decides what it finds changed ({entry['function']}) but "
        f"its version is still {version}: bump the rule version "
        "(RuleSpec.version), so the open recommendations it no longer finds expire "
        f"instead of counting as the customer's fix; then `{WRITE}`. A change that "
        f'cannot change what it finds: `{WRITE} --same-version "{key}" --reason "<why>"`.'
    )


def problems(
    was: dict[str, dict[str, Any]],
    now: dict[str, dict[str, Any]],
    *,
    same_version: frozenset[str] = frozenset(),
) -> list[str]:
    """What the guard reports, one line per rule."""
    out = []
    for key in sorted(set(was) | set(now)):
        if key not in now:
            out.append(f"{key}: no longer registered; record that with `{WRITE}`.")
            continue
        if key not in was:
            out.append(f"{key}: not in rule_digests.json; record it with `{WRITE}`.")
            continue
        old, new = was[key], now[key]
        if _order(new["version"]) < _order(old["version"]):
            out.append(
                f"{key}: version {new['version']} is lower than the recorded {old['version']}; "
                "a version only goes up."
            )
        elif new["version"] == old["version"] and new["digest"] != old["digest"]:
            if key in same_version:
                continue
            out.append(_bump(key, new))
        elif _core(new) != _core(old):
            out.append(
                f"{key}: version {old['version']} -> {new['version']}; record it with `{WRITE}`."
            )
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="record the current digests")
    parser.add_argument(
        "--same-version",
        action="append",
        default=[],
        metavar="RULE",
        help="record a changed digest without a bump (a change that cannot change findings)",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="why the changes named by --same-version cannot change what is found; written "
        "into the recorded file for review",
    )
    args = parser.parse_args(argv)
    reason = args.reason.strip()
    if args.same_version and not reason:
        print(
            '--same-version needs --reason "<why the change cannot change what is found>": '
            f"it is written into {PATH.name}, so the review sees the claim."
        )
        return 1
    now = current()
    was = recorded() if PATH.exists() else {}
    named = frozenset(args.same_version)
    found = problems(was, now, same_version=named)
    if not args.write:
        print("\n".join(found) or "every rule's digest matches its version")
        return 1 if found else 0
    # Writing records new versions and new or removed rules; never a change without a bump.
    blocking = [p for p in found if "bump the rule version" in p or "lower than" in p]
    if blocking:
        print("\n".join(blocking))
        return 1
    written: dict[str, dict[str, Any]] = {}
    for key, entry in now.items():
        old = was.get(key)
        if old is not None and _core(old) == entry:
            written[key] = old  # unchanged: keeps a recorded reason
        elif key in named and old is not None and old["version"] == entry["version"]:
            written[key] = {**entry, "same_version": reason}
        else:
            written[key] = entry
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(written, indent=2) + "\n", "utf-8", newline="\n")
    print(f"recorded {len(written)} entries in {PATH.name}")
    return 0


def misnamed() -> list[str]:
    """Parameters and class fields of a type the digest follows by name (``FOLLOWED_BY_NAME``)
    that are named otherwise, in the ``cloudoptics`` source: their reads would not be followed
    (N5)."""
    import cloudoptics

    src = Path(cloudoptics.__file__).parent
    out = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text("utf-8"))
        typed: list[tuple[int, str, ast.expr]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                typed += [
                    (node.lineno, arg.arg, arg.annotation)
                    for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]
                    if arg.annotation is not None
                ]
            elif isinstance(node, ast.ClassDef):
                typed += [
                    (n.lineno, n.target.id, n.annotation)
                    for n in node.body
                    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                ]
        for line, name, annotation in typed:
            types = {
                n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                else str(n.value)
                for n in ast.walk(annotation)
                if isinstance(n, (ast.Name, ast.Attribute))
                or (isinstance(n, ast.Constant) and isinstance(n.value, str))
            }  # fmt: skip
            for type_name, names in FOLLOWED_BY_NAME.items():
                if type_name in types and name not in names:
                    out.append(f"{path.relative_to(src).as_posix()}:{line} {name}: {type_name}")
    return out


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
