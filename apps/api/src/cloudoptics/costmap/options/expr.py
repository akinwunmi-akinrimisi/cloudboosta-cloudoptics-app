"""The catalogue expression language, with Kleene three-valued logic (ADR-024 §3.1, Task 9).

Predicates and cost terms in the option, veto and move catalogues are short expressions such as
``profile.latency_max_s > 1800`` or ``node.platform == 'linux' and not node.gpu_family``.

**Safety.** A source string is parsed with ``ast.parse(src, mode="eval")`` and every node is
checked against a whitelist before anything runs; the checked tree is turned into a small
tuple form that :meth:`Expr.eval` walks. Nothing is passed to ``eval``, ``exec`` or
``compile``; there is no attribute access on Python objects (a dotted name is one fact key) and
no call other than ``min``, ``max`` and ``ceil``. Allowed:

- ``and``/``or``/``not``; unary minus; ``+ - * /``;
- comparisons ``== != < <= > >= in``, ``not in`` (chains allowed);
- constants: int, float, str, bool; tuples and lists of those constants;
- declared fact names, plain (``k``) or dotted (``profile.cpu_p95``);
- ``min(x, y, …)``, ``max(x, y, …)`` (two or more arguments), ``ceil(x)``.

The Python docs warn that "It is possible to crash the Python interpreter with a sufficiently
large/complex string due to stack depth limitations in Python's AST compiler"
(https://docs.python.org/3/library/ast.html, read 20 Dec 2026), so the source length and the
bracket depth are bounded *before* ``ast.parse`` runs, and the tree depth after.

**Three-valued logic.** A missing or ``None`` fact is :data:`UNKNOWN`. Arithmetic, a comparison
or a call with an ``UNKNOWN`` operand is ``UNKNOWN``, and so is a NaN or infinite number (a fact
or a result); so is anything that would raise at run time
(a division by zero, a type mismatch, ``ceil`` of infinity), which makes evaluation total.
``and``/``or``/``not`` follow Kleene's strong logic K3: with F < U < T, ``and`` is the minimum
and ``or`` the maximum ("true OR unknown equals true",
https://en.wikipedia.org/wiki/Three-valued_logic, read 20 Dec 2026). Non-bool operands of the
logical operators count by Python truthiness (an empty ``gpu_family`` string is false).
"""

from __future__ import annotations

import ast
import itertools
import math
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml

FACTS_FILE = Path(__file__).with_name("facts.yaml")
#: The architecture moves' ``arch.*`` facts (ADR-023 §6), kept out of facts.yaml so S5b's options
#: version, which hashes that file, never changes with them (#233 review I3).
ARCH_FACTS_FILE = Path(__file__).parents[1] / "moves" / "arch_facts.yaml"

#: Longest expression accepted, and the deepest nesting (brackets before parsing, nodes after).
MAX_SOURCE = 1000
MAX_BRACKETS = 32
MAX_DEPTH = 64

FUNCTIONS: Final = frozenset({"min", "max", "ceil"})


class Unknown:
    """The third truth value: a fact we couldn't check. A singleton; never truthy or falsy."""

    _instance: Unknown | None = None

    def __new__(cls) -> Unknown:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        raise TypeError("UNKNOWN has no truth value; use Kleene logic")

    def __repr__(self) -> str:
        return "UNKNOWN"

    def __reduce__(self) -> str:
        return "UNKNOWN"


UNKNOWN: Final = Unknown()
Tri = bool | Unknown


class ExprError(ValueError):
    """The expression is not in the language (names the offending node or name)."""


_BINOPS: dict[type[ast.operator], str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
}
_CMPOPS: dict[type[ast.cmpop], str] = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.In: "in",
    ast.NotIn: "not in",
}

# The compiled form: nested tuples whose first item is a tag.
Node = tuple[Any, ...]


def _dotted(node: ast.expr) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _constant(value: object, where: str) -> object:
    if isinstance(value, bool | int | float | str):
        return value
    raise ExprError(f"{where}: constant {value!r} is not allowed")


class _Compiler:
    def __init__(self, declared: frozenset[str]) -> None:
        self.declared = declared
        self.names: set[str] = set()
        self.literals: set[tuple[str, str]] = set()

    def node(self, n: ast.expr, depth: int = 0) -> Node:
        if depth > MAX_DEPTH:
            raise ExprError("expression nests too deeply")
        d = depth + 1
        if isinstance(n, ast.BoolOp):
            tag = "and" if isinstance(n.op, ast.And) else "or"
            return (tag, tuple(self.node(v, d) for v in n.values))
        if isinstance(n, ast.UnaryOp):
            if isinstance(n.op, ast.Not):
                return ("not", self.node(n.operand, d))
            if isinstance(n.op, ast.USub):
                return ("neg", self.node(n.operand, d))
            raise ExprError(f"UnaryOp {type(n.op).__name__} is not allowed")
        if isinstance(n, ast.BinOp):
            op = _BINOPS.get(type(n.op))
            if op is None:
                raise ExprError(f"BinOp {type(n.op).__name__} is not allowed")
            return ("bin", op, self.node(n.left, d), self.node(n.right, d))
        if isinstance(n, ast.Compare):
            ops = []
            for o in n.ops:
                name = _CMPOPS.get(type(o))
                if name is None:
                    raise ExprError(f"Compare {type(o).__name__} is not allowed")
                ops.append(name)
            operands = [n.left, *n.comparators]
            for op, right in zip(ops, n.comparators, strict=True):
                # Membership is against a literal tuple or list only: ``x in some_str`` would be
                # a substring test that reads like membership (review #168 M4).
                if op in ("in", "not in") and not isinstance(right, ast.Tuple | ast.List):
                    raise ExprError(f"'{op}' needs a tuple or list literal on the right")
            for left, right in itertools.pairwise(operands):
                self._record_literal(left, right)
                self._record_literal(right, left)
            return ("cmp", tuple(ops), tuple(self.node(x, d) for x in operands))
        if isinstance(n, ast.Constant):
            return ("const", _constant(n.value, "Constant"))
        if isinstance(n, ast.Tuple | ast.List):
            items = []
            for e in n.elts:
                if not isinstance(e, ast.Constant):
                    raise ExprError(f"{type(n).__name__} may hold constants only")
                items.append(_constant(e.value, type(n).__name__))
            return ("const", tuple(items))
        if isinstance(n, ast.Name | ast.Attribute):
            name = _dotted(n)
            if name is None:
                raise ExprError(f"{type(n).__name__} is not a dotted fact name")
            if name not in self.declared:
                raise ExprError(f"undeclared fact name {name!r}")
            self.names.add(name)
            return ("name", name)
        if isinstance(n, ast.Call):
            func = n.func.id if isinstance(n.func, ast.Name) else None
            if func not in FUNCTIONS:
                raise ExprError("Call is allowed only to min, max and ceil")
            if n.keywords or any(isinstance(a, ast.Starred) for a in n.args):
                raise ExprError(f"Call {func}: keywords and * are not allowed")
            if func == "ceil" and len(n.args) != 1:
                raise ExprError("ceil takes exactly one argument")
            if func in ("min", "max") and len(n.args) < 2:
                raise ExprError(f"{func} takes two or more arguments")
            return ("call", func, tuple(self.node(a, d) for a in n.args))
        raise ExprError(f"{type(n).__name__} is not allowed")

    def _record_literal(self, a: ast.expr, b: ast.expr) -> None:
        name = _dotted(a) if isinstance(a, ast.Name | ast.Attribute) else None
        if name is None:
            return
        if isinstance(b, ast.Constant) and isinstance(b.value, str):
            self.literals.add((name, b.value))
        elif isinstance(b, ast.Tuple | ast.List):
            for e in b.elts:
                if isinstance(e, ast.Constant) and isinstance(e.value, str):
                    self.literals.add((name, e.value))


class Expr:
    """A compiled expression. ``names``: the facts it reads; ``literals``: (fact, string)
    pairs it compares, so a catalogue test can check them against the fact's allowed values."""

    __slots__ = ("_tree", "literals", "names", "source")

    def __init__(
        self, source: str, tree: Node, names: frozenset[str], literals: frozenset[tuple[str, str]]
    ) -> None:
        self.source = source
        self._tree = tree
        self.names = names
        self.literals = literals

    def __repr__(self) -> str:
        return f"Expr({self.source!r})"

    def eval(self, facts: Mapping[str, object]) -> object:
        return _eval(self._tree, facts)

    def is_predicate(self, specs: Mapping[str, Mapping[str, Any]]) -> bool:
        """True when the expression can only yield a bool or UNKNOWN: a comparison, a bool
        constant or bool fact, or and/or/not over those. ``node.gpu_family`` (a str) is not a
        predicate; ``node.gpu_family != ''`` is (review #168 M3)."""
        return _boolean(self._tree, specs)


def _boolean(node: Node, specs: Mapping[str, Mapping[str, Any]]) -> bool:
    tag = node[0]
    if tag == "cmp":
        return True
    if tag == "const":
        return isinstance(node[1], bool)
    if tag == "name":
        return specs.get(node[1], {}).get("type") == "bool"
    if tag in ("and", "or"):
        return all(_boolean(c, specs) for c in node[1])
    if tag == "not":
        return _boolean(node[1], specs)
    return False


def compile_expr(src: str, declared: frozenset[str]) -> Expr:
    if not isinstance(src, str) or not src.strip():
        raise ExprError("empty expression")
    if len(src) > MAX_SOURCE:
        raise ExprError(f"expression longer than {MAX_SOURCE} characters")
    depth = 0
    for ch in src:
        if ch in "([{":
            depth += 1
            if depth > MAX_BRACKETS:
                raise ExprError("expression nests too deeply")
        elif ch in ")]}":
            depth -= 1
    try:
        parsed = ast.parse(src, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ExprError(f"not an expression: {type(exc).__name__}") from exc
    compiler = _Compiler(declared)
    tree = compiler.node(parsed.body)
    return Expr(src, tree, frozenset(compiler.names), frozenset(compiler.literals))


# --- evaluation ---------------------------------------------------------------------------------


def _is_number(v: object) -> bool:
    return isinstance(v, int | float | Decimal) and not isinstance(v, bool)


def _finite(v: object) -> object:
    """A NaN or infinite number is not a fact anyone measured: it is UNKNOWN (review #168 I4)."""
    if isinstance(v, float) and not math.isfinite(v):
        return UNKNOWN
    if isinstance(v, Decimal) and not v.is_finite():
        return UNKNOWN
    return v


def _truth(v: object) -> Tri:
    if v is UNKNOWN:
        return UNKNOWN
    return bool(v)


def _and(values: list[Tri]) -> Tri:
    if any(v is False for v in values):
        return False
    if any(v is UNKNOWN for v in values):
        return UNKNOWN
    return True


def _or(values: list[Tri]) -> Tri:
    if any(v is True for v in values):
        return True
    if any(v is UNKNOWN for v in values):
        return UNKNOWN
    return False


_ERRORS = (ArithmeticError, TypeError, ValueError, InvalidOperation)


def _binop(op: str, a: object, b: object) -> object:
    if a is UNKNOWN or b is UNKNOWN or not (_is_number(a) and _is_number(b)):
        return UNKNOWN
    x: Any = a
    y: Any = b
    try:
        if op == "+":
            return _finite(x + y)
        if op == "-":
            return _finite(x - y)
        if op == "*":
            return _finite(x * y)
        return _finite(x / y)
    except _ERRORS:
        return UNKNOWN


def _compare(op: str, a: object, b: object) -> Tri:
    if a is UNKNOWN or b is UNKNOWN:
        return UNKNOWN
    x: Any = a
    y: Any = b
    try:
        if op in ("in", "not in"):
            if not isinstance(y, tuple | list):
                return UNKNOWN
            found = any(_equal(x, item) for item in y)
            return found if op == "in" else not found
        if op == "==":
            return _equal(x, y)
        if op == "!=":
            return not _equal(x, y)
        if not ((_is_number(x) and _is_number(y)) or (isinstance(x, str) and isinstance(y, str))):
            return UNKNOWN
        if op == "<":
            return bool(x < y)
        if op == "<=":
            return bool(x <= y)
        if op == ">":
            return bool(x > y)
        return bool(x >= y)
    except _ERRORS:
        return UNKNOWN


def _equal(x: object, y: object) -> bool:
    # bool and numbers never equal each other (True == 1 is a Python quirk, not a fact).
    if isinstance(x, bool) != isinstance(y, bool):
        return False
    try:
        return bool(x == y)
    except _ERRORS:
        return False


def _call(func: str, args: list[object]) -> object:
    if any(a is UNKNOWN for a in args) or not all(_is_number(a) for a in args):
        return UNKNOWN
    vals: list[Any] = args
    try:
        if func == "ceil":
            return math.ceil(vals[0])  # a non-finite argument is UNKNOWN before this
        if any(isinstance(v, float) and math.isnan(v) for v in vals):
            return UNKNOWN
        return min(vals) if func == "min" else max(vals)
    except _ERRORS:
        return UNKNOWN


def _eval(node: Node, facts: Mapping[str, object]) -> object:
    tag = node[0]
    if tag == "const":
        return _finite(node[1])
    if tag == "name":
        value = facts.get(node[1])
        return UNKNOWN if value is None else _finite(value)
    if tag == "and":
        return _and([_truth(_eval(c, facts)) for c in node[1]])
    if tag == "or":
        return _or([_truth(_eval(c, facts)) for c in node[1]])
    if tag == "not":
        v = _truth(_eval(node[1], facts))
        return UNKNOWN if v is UNKNOWN else not v
    if tag == "neg":
        operand: Any = _eval(node[1], facts)
        return _finite(-operand) if _is_number(operand) else UNKNOWN
    if tag == "bin":
        return _binop(node[1], _eval(node[2], facts), _eval(node[3], facts))
    if tag == "cmp":
        ops: tuple[str, ...] = node[1]
        values = [_eval(c, facts) for c in node[2]]
        return _and([_compare(op, values[i], values[i + 1]) for i, op in enumerate(ops)])
    if tag == "call":
        return _call(node[1], [_eval(a, facts) for a in node[2]])
    raise AssertionError(tag)  # pragma: no cover - the compiler emits only the tags above


# --- facts.yaml ---------------------------------------------------------------------------------


@lru_cache
def fact_specs() -> dict[str, dict[str, Any]]:
    """facts.yaml and the architecture moves' arch_facts.yaml: every fact name with its type,
    source and (for strings) allowed values."""
    specs: dict[str, dict[str, Any]] = {}
    for path in (FACTS_FILE, ARCH_FACTS_FILE):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for namespace, entries in data["facts"].items():
            for short, spec in entries.items():
                name = short if namespace == "context" else f"{namespace}.{short}"
                if name in specs:
                    raise ExprError(f"fact {name} declared twice")
                specs[name] = dict(spec)
    return specs


def load_facts() -> frozenset[str]:
    return frozenset(fact_specs())
