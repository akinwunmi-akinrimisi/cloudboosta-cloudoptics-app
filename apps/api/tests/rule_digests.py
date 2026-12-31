"""The digest of what decides each rule's findings, for the guard in ``test_rule_versions.py``.

Verification tells a rule fix from the customer's fix by the rule version stored on each row
(RULE-FIX-VERIFY): a change to what a rule finds must bump ``RuleSpec.version``. This module
gives each registered rule a digest of the code that decides what it finds, and
``data/rule_digests.json`` holds the digest with the version it was recorded under. A changed
digest under the same version fails the guard: "bump the rule version".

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
shares (``Candidate``, ``Resource``, ``Context``, ``BilledUsage``) are not followed.

A false alarm (a change that cannot alter what a rule finds, such as a renamed local) costs a
bump, or ``--write --same-version "<rule>"``, which reviewers see in the diff. A missed change
costs a customer savings they did not make, so the digest errs on the wide side.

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
    emitted candidate's fields other than ``CANDIDATE_KEEPS``."""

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
            node.keywords = [k for k in node.keywords if k.arg in CANDIDATE_KEEPS]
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


def _stripped(nodes: list[ast.stmt]) -> list[ast.stmt]:
    module = ast.Module(body=[copy.deepcopy(n) for n in nodes], type_ignores=[])
    return _Strip().visit(module).body  # type: ignore[no-any-return]


def normalise(source: str) -> str:
    """The source as the digest reads it."""
    return _dump(_stripped(ast.parse(textwrap.dedent(source)).body))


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
    """Every piece of source one rule reaches: key -> normalised text."""

    def __init__(self) -> None:
        self.seen: dict[str, str] = {}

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
        if key in self.seen or found is None:
            return
        [cls] = [n for n in found.index[cls_name] if isinstance(n, ast.ClassDef)]
        statements = _member(cls, attr)
        if statements:
            self.record(found, key, statements)

    def record(self, found: _Module, key: str, statements: list[ast.stmt]) -> None:
        stripped = _stripped(statements)
        self.seen[key] = _dump(stripped)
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
    """What one rule's digest covers: ``"module:qualname"`` -> normalised source. ``rule_key``
    is one of the spec's rule IDs."""
    from cloudoptics.analysis import registry

    spec = next(s for s in registry.all_rules() if rule_key in s.rule_ids)
    return _Reach().start(_function(spec))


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
    """Every registered rule: its function, version and digest, as the code is now."""
    from cloudoptics.analysis import registry

    out = {}
    for spec in registry.all_rules():
        function = _function(spec)
        out[", ".join(spec.rule_ids)] = {
            "function": function,
            "version": spec.version,
            "digest": digest(_Reach().start(function)),
        }
    return dict(sorted(out.items()))


def recorded() -> dict[str, dict[str, Any]]:
    return json.loads(PATH.read_text("utf-8"))  # type: ignore[no-any-return]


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
        if new["version"] < old["version"]:
            out.append(
                f"{key}: version {new['version']} is lower than the recorded {old['version']}; "
                "a version only goes up."
            )
        elif new["version"] == old["version"] and new["digest"] != old["digest"]:
            if key in same_version:
                continue
            out.append(
                f"{key}: the code that decides what it finds changed ({new['function']}) but "
                f"its version is still {new['version']}: bump the rule version "
                "(RuleSpec.version), so the open recommendations it no longer finds expire "
                f"instead of counting as the customer's fix; then `{WRITE}`. A change that "
                f'cannot change what it finds: `{WRITE} --same-version "{key}"`.'
            )
        elif new != old:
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
    args = parser.parse_args(argv)
    now = current()
    was = recorded() if PATH.exists() else {}
    found = problems(was, now, same_version=frozenset(args.same_version))
    if not args.write:
        print("\n".join(found) or "every rule's digest matches its version")
        return 1 if found else 0
    # Writing records new versions and new or removed rules; never a change without a bump.
    blocking = [p for p in found if "bump the rule version" in p or "lower than" in p]
    if blocking:
        print("\n".join(blocking))
        return 1
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(now, indent=2) + "\n", "utf-8", newline="\n")
    print(f"recorded {len(now)} rules in {PATH.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
