"""PRD traceability check: every PRD v2 item maps to tests, and CI can prove it.

Reads docs/15_prd_v2.md (the source of truth) and docs/prd-trace.yaml (the manifest) and fails when
they disagree or when a claim has no test behind it. Also writes docs/prd-status.md.

    python scripts/prd_trace.py                    check (CI)
    python scripts/prd_trace.py --write            regenerate docs/prd-status.md, then check
    python scripts/prd_trace.py --require-complete also fail while any buildable item is open

What counts as a PRD item (document order, ids in brackets):
  * each top-level list item under a `#### <stage> · ...` heading in section 5 [`3b-1`];
  * each stage's `**Exit gate:**` paragraph [`3b-gate`];
  * each `- **AC<n>.** ...` item under a `### <SPEC> — ...` heading in section 6 [`CUR-AC3`].
An item's text is all of its lines up to the next blank line or heading, joined and whitespace
normalised. Nested (indented) sub-bullets are part of their parent's text, not items of their own.
A list line the parser cannot place, or a heading in sections 5 and 6 that does not match, fails.

What counts as a test (so a skipped or never-collected test is never proof):
  * Python: files test_*.py or *_test.py; top-level `test*` functions and `test*` methods of
    `Test*` classes without `__init__` (pytest's good-practices rules), read with `ast`.
    Skip, skipif and xfail marks on the function or its class, or in a module or class
    `pytestmark`, rule it out.
  * TypeScript and JavaScript: `it`/`test`/`describe`/`suite` calls in *.test.ts(x), *.spec.ts(x)
    and the public site's node:test files (apps/site/tests/*.test.mjs), read after
    comments and string contents are masked. `.skip`, `.skipIf`, `.runIf`, `.todo`, `.fixme`,
    `.fails`, an options object with `skip`/`todo`/`fails`/`fixme: true`, a test with no body,
    and anything inside a `describe` with those rule it out.
    Parametrised titles (`.each`, template strings with `${}`) cannot be named, so are not listed.

Needs PyYAML (safe_load only). Output is sorted, so two runs print the same bytes.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PRD_PATH = "docs/15_prd_v2.md"
MANIFEST_PATH = "docs/prd-trace.yaml"
STATUS_PATH = "docs/prd-status.md"

STATUSES = ("done", "gated", "partial", "todo", "owner", "phase7")
NEEDS_TEST = ("done", "partial", "gated")
NEEDS_NOTE = ("partial", "gated")
OPEN_OK = ("owner", "phase7")  # --require-complete does not ask for these
PREFIXES = ("CUR", "FXT", "GRD", "CRD", "REV", "ALR", "CLW", "MAP", "ARC", "LOC")
TEST_ROOTS = (
    "apps/api/tests",
    "tools/cur-fixture/tests",
    "apps/web/src",
    "apps/e2e",
    "apps/site/tests",
)
SKIP_DIRS = {"node_modules", "__pycache__", ".venv", "dist"}
TS_SUFFIXES = (".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".test.mjs")

# `owner` hides an item from --require-complete, so only these may use it. Each is a business
# action or a measurement by people, not code. Adding to this list is a reviewed decision.
OWNER_ALLOWED: dict[str, str] = {
    "1b-gate": "Founder acceptance of the PRD v1 Increment 2 stories",
    "2c-gate": "Usability test with a non-technical founder on staging",
    "3c-1": "Recruiting design partners is a business action",
    "3c-2": "Asking the six design-partner questions is a business action",
    "3c-gate": "Partner counts and connect times are measured in the beta",
    "4a-1": "Prices per spend band are a founder decision",
    "4d-1": "The outside pen test is commissioned by the founder",
    "4d-2": "SOC 2 readiness review is a business action",
    "4d-3": "Launch in Nigeria is a business action",
    "4d-gate": "Conversion of design partners is measured after launch",
    "LOC-AC1": "Design partners must confirm the need (question 5) before it is turned on",
}
MOVED = re.compile(r"\bmoved to 7[abc]\b|\(from \d[a-z]\)", re.I)
SKIP_MARKS = {"skip", "skipif", "xfail"}
TS_BAD_MODS = {"skip", "skipIf", "runIf", "todo", "fixme", "fails", "fail"}
TS_OPTION_OFF = re.compile(r"\b(?:skip|todo|fails|fixme)\s*:\s*true\b")
TS_DYNAMIC_MODS = {"each", "for", "step", "use", "beforeAll", "beforeEach", "afterAll", "afterEach"}

SECTION = re.compile(r"^## (\d+)\.")
STAGE_HEAD = re.compile(r"^#### (\d[a-z]) · (.*)$")
SPEC_HEAD = re.compile(r"^### ([A-Z]{3}) — (.*)$")
LIST_LINE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(\S.*)$")
GATE_LINE = re.compile(r"^\*\*Exit gate:\*\*\s*(.*)$")
AC_TEXT = re.compile(r"^\*\*AC\s*(\d+)\s*[.:]?\*\*\s*(.*)$")
TAG = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(PREFIXES) + r")[ _-]?AC(\d+)(?!\d)", re.I)
TS_CALL = re.compile(
    r"(?<![.\w$])(describe|it|test|suite)((?:\.\w+)*)(\((?:[^()]|\([^()]*\))*\))?\s*\(\s*(['\"`])"
)


@dataclass(frozen=True)
class PrdItem:
    id: str
    text: str
    group: str  # "3b" for a stage, "CUR" for a feature spec


@dataclass(frozen=True)
class TestCase:
    file: str  # repo-relative, forward slashes
    name: str  # Python function name, or the TS test title
    qual: str = ""  # Python "Class::name" (or just the name)
    skipped: bool = False  # collected, but switched off, so never proof


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    summary: dict[str, dict[str, int]] = field(default_factory=dict)


def norm(text: str) -> str:
    return " ".join(str(text).split())


# ---- the PRD --------------------------------------------------------------------------------


def parse_prd_checked(text: str) -> tuple[list[PrdItem], list[str]]:
    """The items of sections 5 and 6, plus a problem for anything the parser cannot place."""
    items: list[PrdItem] = []
    problems: list[str] = []
    section: int | None = None
    stage: str | None = None
    spec: str | None = None
    count = 0
    seen: set[str] = set()
    open_: list[Any] | None = None  # [id, group, parts]

    def close() -> None:
        nonlocal open_
        if open_:
            items.append(PrdItem(open_[0], norm(" ".join(open_[2])), open_[1]))
        open_ = None

    def start(item_id: str, group: str, first: str, where: str) -> None:
        nonlocal open_
        if item_id in seen:
            problems.append(f"PRD line {where}: {item_id} appears twice")
        seen.add(item_id)
        open_ = [item_id, group, [first]]

    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("#"):
            close()
            stage = spec = None
            if m := SECTION.match(line):
                section = int(m.group(1))
            elif line.startswith("#### "):
                if m := STAGE_HEAD.match(line):
                    stage, count = m.group(1), 0
                elif section == 5:
                    problems.append(f"PRD line {n}: heading is not a stage heading: {line!r}")
            elif line.startswith("### "):
                if m := SPEC_HEAD.match(line):
                    spec = m.group(1)
                elif section == 6:
                    problems.append(f"PRD line {n}: heading is not a spec heading: {line!r}")
            continue
        if not line.strip():
            close()
            continue
        li = LIST_LINE.match(line)
        if stage is None and spec is None:
            if section in (5, 6) and li and not li.group(1):
                problems.append(f"PRD line {n}: list item outside any stage or spec: {line!r}")
            continue
        if stage:
            if g := GATE_LINE.match(line):
                close()
                start(f"{stage}-gate", stage, g.group(1), str(n))
            elif li and not li.group(1):
                close()
                count += 1
                start(f"{stage}-{count}", stage, li.group(3), str(n))
            elif open_:
                open_[2].append(line.strip())
            elif li:
                problems.append(f"PRD line {n}: nested list item with no parent: {line!r}")
        elif spec:
            if li and not li.group(1):
                close()
                if am := AC_TEXT.match(li.group(3)):
                    start(f"{spec}-AC{am.group(1)}", spec, am.group(2), str(n))
                else:
                    problems.append(f"PRD line {n}: list item is not '**AC<n>.** text': {line!r}")
            elif open_:
                open_[2].append(line.strip())
            elif li:
                problems.append(f"PRD line {n}: nested list item with no parent: {line!r}")
    close()
    return items, problems


def parse_prd(text: str) -> list[PrdItem]:
    return parse_prd_checked(text)[0]


def group_titles(text: str) -> dict[str, str]:
    """Heading text per group, without the trailing ' — status', for the status page."""
    titles: dict[str, str] = {}
    for line in text.splitlines():
        if m := STAGE_HEAD.match(line):
            titles[m.group(1)] = f"{m.group(1)} · {m.group(2).split(' — ')[0]}"
        elif m := SPEC_HEAD.match(line):
            titles[m.group(1)] = f"{m.group(1)} — {m.group(2)}"
    return titles


# ---- tests in the repo ----------------------------------------------------------------------


def tags_in(name: str) -> list[str]:
    """PRD ids written in a test name: cur_ac3, CUR-AC3, 'CUR AC3' (any case)."""
    return [f"{m.group(1).upper()}-AC{m.group(2)}" for m in TAG.finditer(name)]


def _is_skip_mark(node: ast.AST) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute) and n.attr in SKIP_MARKS:
            v = n.value
            if (isinstance(v, ast.Attribute) and v.attr == "mark") or (
                isinstance(v, ast.Name) and v.id == "mark"
            ):
                return True
    return False


def _has_pytestmark_skip(body: list[ast.stmt]) -> bool:
    return any(
        isinstance(st, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in st.targets)
        and _is_skip_mark(st.value)
        for st in body
    )


def python_tests(rel: str, source: str) -> list[TestCase]:
    tree = ast.parse(source)
    module_off = _has_pytestmark_skip(tree.body)
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    found: list[TestCase] = []
    for node in tree.body:
        if isinstance(node, funcs) and node.name.startswith("test"):
            off = module_off or any(_is_skip_mark(d) for d in node.decorator_list)
            found.append(TestCase(rel, node.name, node.name, off))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            if any(isinstance(m, funcs) and m.name == "__init__" for m in node.body):
                continue
            class_off = (
                module_off
                or any(_is_skip_mark(d) for d in node.decorator_list)
                or _has_pytestmark_skip(node.body)
            )
            for m in node.body:
                if isinstance(m, funcs) and m.name.startswith("test"):
                    off = class_off or any(_is_skip_mark(d) for d in m.decorator_list)
                    found.append(TestCase(rel, m.name, f"{node.name}::{m.name}", off))
    return found


def _mask_ts(src: str) -> str:
    """Same length as src, with comments blanked and string contents replaced by '_'."""
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        nxt = src[i + 1 : i + 2]
        if c == "/" and nxt == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif c == "/" and nxt == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        elif c in "'\"`":
            j = i + 1
            while j < n and src[j] != c:
                if c != "`" and src[j] == "\n":
                    break  # a lone quote (JSX text, regex): not a string
                if src[j] == "\\":
                    j += 1
                elif c == "`" and src.startswith("${", j):
                    depth, j = 1, j + 2
                    while j < n and depth:
                        depth += (src[j] == "{") - (src[j] == "}")
                        j += 1
                    continue
                j += 1
            if j >= n or src[j] != c:
                out.append(c)
                i += 1
            else:
                out.append(c + "_" * (j - i - 1) + c)
                i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _close_paren(masked: str, open_idx: int) -> int:
    depth = 0
    for k in range(open_idx, len(masked)):
        depth += (masked[k] == "(") - (masked[k] == ")")
        if depth == 0:
            return k
    return len(masked)


def ts_tests(rel: str, src: str) -> list[TestCase]:
    masked = _mask_ts(src)
    calls = []
    for m in TS_CALL.finditer(masked):
        mods = [x for x in m.group(2).split(".") if x]
        q = m.start(4)
        open_idx = masked.rfind("(", m.start(), q)
        calls.append((m.group(1), mods, open_idx, q, _close_paren(masked, open_idx)))
    off_ranges = [
        (o, e)
        for kind, mods, o, _q, e in calls
        if (kind in ("describe", "suite") or "describe" in mods) and TS_BAD_MODS & set(mods)
    ]
    found: list[TestCase] = []
    for kind, mods, open_idx, q, end in calls:
        if kind in ("describe", "suite") or "describe" in mods or TS_DYNAMIC_MODS & set(mods):
            continue
        close_q = masked.find(masked[q], q + 1)
        raw = src[q + 1 : close_q]
        if close_q < 0 or (masked[q] == "`" and "${" in raw):
            continue
        title = norm(re.sub(r"\\(.)", r"\1", raw))
        after = masked[close_q + 1 :].lstrip()
        args = masked[close_q + 1 : end]
        option_obj = re.match(r"\s*,\s*\{([^{}]*)\}", args) or re.search(
            r",\s*\{([^{}]*)\}\s*$", args
        )
        off = (
            bool(TS_BAD_MODS & set(mods))
            or bool(option_obj and TS_OPTION_OFF.search(option_obj.group(1)))
            or after.startswith(")")  # it("title") with no body is a todo
            or any(o < open_idx < e for o, e in off_ranges)
        )
        found.append(TestCase(rel, title, title, off))
    return found


def discover_tests(root: Path) -> tuple[list[TestCase], list[str]]:
    cases: list[TestCase] = []
    problems: list[str] = []
    for rel_root in TEST_ROOTS:
        base = root / rel_root
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if SKIP_DIRS & set(p.parts) or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            is_py = p.suffix == ".py" and (p.name.startswith("test_") or p.stem.endswith("_test"))
            if not (is_py or p.name.endswith(TS_SUFFIXES)):
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            if is_py:
                try:
                    cases += python_tests(rel, text)
                except SyntaxError:
                    problems.append(f"{rel}: cannot be parsed as Python")
            else:
                cases += ts_tests(rel, text)
    return cases, problems


def resolve(ref: str, cases: list[TestCase]) -> list[TestCase]:
    """Tests a manifest reference `path::name` points at (exact name, else unique TS substring)."""
    path, _, name = ref.partition("::")
    here = [c for c in cases if c.file == path]
    if path.endswith(".py"):
        return [c for c in here if c.qual == name or ("::" not in name and c.name == name)]
    wanted = norm(name)
    exact = [c for c in here if c.name == wanted]
    return exact or [c for c in here if wanted in c.name]


# ---- the manifest ---------------------------------------------------------------------------


def load_manifest(root: Path, errs: list[str]) -> list[dict[str, Any]]:
    path = root / MANIFEST_PATH
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        errs.append(f"{MANIFEST_PATH}: manifest not found (create it; see scripts/prd_trace.py)")
        return []
    except yaml.YAMLError:
        errs.append(f"{MANIFEST_PATH}: manifest is not valid YAML")
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        errs.append(f"{MANIFEST_PATH}: manifest must be a mapping with an 'items' list of mappings")
        return []
    return items


def _entry_errors(e: dict[str, Any]) -> list[str]:
    i = e.get("id", "?")
    errs: list[str] = []
    if e.get("status") not in STATUSES:
        errs.append(f"{i}: status must be one of {', '.join(STATUSES)}")
    if not isinstance(e.get("text"), str):
        errs.append(f"{i}: text is missing")
    if not isinstance(e.get("tests", []), list):
        errs.append(f"{i}: tests must be a list")
    if e.get("coverage") not in (None, "sample"):
        errs.append(f"{i}: coverage may only be 'sample'")
    return errs


def _rule_errors(e: dict[str, Any], prd_text: str) -> list[str]:
    i, status, tests = str(e["id"]), e["status"], e.get("tests") or []
    errs: list[str] = []
    if status in NEEDS_TEST and not tests:
        errs.append(f"{i}: status {status} needs at least one test reference")
    if status in NEEDS_NOTE and not norm(e.get("note") or ""):
        errs.append(f"{i}: status {status} needs a note (what is missing, or the gate)")
    if i.startswith("7") and status != "phase7":
        errs.append(f"{i}: Phase 7 items must have status phase7, not {status}")
    if status == "phase7" and not i.startswith("7") and not MOVED.search(prd_text):
        errs.append(f"{i}: status phase7 needs the PRD text to say it moved to 7a, 7b or 7c")
    if e.get("owner_action") and status == "done":
        errs.append(f"{i}: an item with an owner_action cannot be done")
    if status == "owner":
        if not norm(e.get("owner_action") or ""):
            errs.append(f"{i}: status owner needs an owner_action")
        if i not in OWNER_ALLOWED:
            errs.append(
                f"{i}: status owner is only for items in OWNER_ALLOWED (scripts/prd_trace.py)"
            )
    return errs


def _ref_errors(root: Path, e: dict[str, Any], cases: list[TestCase]) -> list[str]:
    errs: list[str] = []
    for ref in e.get("tests") or []:
        path, sep, name = str(ref).partition("::")
        full = (root / path).resolve()
        if not sep or not name.strip():
            errs.append(f"{e['id']}: reference {ref!r} must look like path::name")
        elif not full.is_relative_to(root.resolve()):
            errs.append(f"{e['id']}: reference {ref!r} is outside the repo")
        elif not full.is_file():
            errs.append(f"{e['id']}: reference {ref!r}: file not found")
        else:
            hits = resolve(str(ref), cases)
            if not hits:
                errs.append(f"{e['id']}: reference {ref!r}: no test with that name")
            elif len(hits) > 1:
                errs.append(f"{e['id']}: reference {ref!r}: matches {len(hits)} tests; name one")
            elif hits[0].skipped:
                errs.append(f"{e['id']}: reference {ref!r}: that test is skipped or switched off")
    return errs


# ---- the status page ------------------------------------------------------------------------


def _counts(ids: list[str], status: dict[str, str]) -> dict[str, int]:
    c = Counter(status.get(i, "todo") for i in ids)
    return {s: c[s] for s in STATUSES}


def _fmt(c: dict[str, int]) -> str:
    return ", ".join(f"{s} {c[s]}" for s in STATUSES)


def summary(items: list[PrdItem], manifest: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    status = {str(e.get("id")): str(e.get("status")) for e in manifest}
    stage_ids = [i.id for i in items if i.id[0].isdigit()]
    return {
        "all": _counts([i.id for i in items], status),
        "stages 3a-6c": _counts([i for i in stage_ids if i[0] in "3456"], status),
    }


def render_status(
    items: list[PrdItem], manifest: list[dict[str, Any]], titles: dict[str, str] | None = None
) -> str:
    by_id = {str(e.get("id")): e for e in manifest}
    status = {k: str(v.get("status")) for k, v in by_id.items()}
    titles = titles or {}
    sampled = sum(1 for e in manifest if e.get("coverage") == "sample")
    out = [
        "# PRD v2 status",
        "",
        "Generated by scripts/prd_trace.py from docs/15_prd_v2.md and docs/prd-trace.yaml. "
        "Do not edit; run `python scripts/prd_trace.py --write`. CI fails if this file is stale.",
        "",
        "Statuses: done (built, tested), gated (fully built and tested, switched off until its "
        "gate), partial (some built), todo, owner (an owner or business action, not code), "
        "phase7 (after the AWS pilot).",
        "",
        "Caveat: the number after each item is how many tests the manifest cites, not a measure "
        "of how much of the item they prove. Items marked `sample` are broad, and the cited tests "
        "are only a sample of what covers them. A skip decided while a test runs (inside its body) "
        "cannot be detected statically.",
        "",
        "## All items",
        "",
        _fmt(summary(items, manifest)["all"]),
        "",
        "Stages 3a to 6c: " + _fmt(summary(items, manifest)["stages 3a-6c"]),
        "",
        f"Items proven only by samples: {sampled}",
    ]
    groups: dict[str, list[PrdItem]] = {}
    for it in items:
        groups.setdefault(it.group, []).append(it)
    for g, its in groups.items():
        kind = "Stage" if g[0].isdigit() else "Spec"
        out += ["", f"## {kind} {titles.get(g, g)}", "", _fmt(_counts([i.id for i in its], status))]
        out.append("")
        for it in its:
            e = by_id.get(it.id, {})
            n = len(e.get("tests") or [])
            depth = f"{n} test{'s' * (n != 1)}" + (
                ", sample" if e.get("coverage") == "sample" else ""
            )
            out.append(f"- `{it.id}` {status.get(it.id, 'todo')} ({depth}): {it.text}")
    return "\n".join(out) + "\n"


def _read_prd(root: Path) -> tuple[str, list[PrdItem], list[str]]:
    prd = (root / PRD_PATH).read_text(encoding="utf-8")
    items, problems = parse_prd_checked(prd)
    return prd, items, problems


def _status_text(prd: str, items: list[PrdItem], manifest: list[dict[str, Any]]) -> str:
    return render_status(items, manifest, group_titles(prd))


def write_status(root: Path) -> list[str]:
    """Write docs/prd-status.md. Returns problems (and writes nothing) if the inputs are broken."""
    if not (root / PRD_PATH).is_file():
        return [f"{PRD_PATH}: PRD not found"]
    prd, items, problems = _read_prd(root)
    errs: list[str] = []
    manifest = load_manifest(root, errs)
    if errs or problems:
        return errs + problems
    (root / STATUS_PATH).write_text(
        _status_text(prd, items, manifest), encoding="utf-8", newline="\n"
    )
    return []


# ---- the checks -----------------------------------------------------------------------------


def check(root: Path, *, require_complete: bool = False) -> Report:
    rep = Report()
    errs = rep.errors
    if not (root / PRD_PATH).is_file():
        errs.append(f"{PRD_PATH}: PRD not found")
        return rep
    prd, items, prd_problems = _read_prd(root)
    manifest = load_manifest(root, errs)
    if errs:  # one clear message, not a pile of follow-on errors
        return rep
    errs += prd_problems
    by_id: dict[str, dict[str, Any]] = {}
    for e in manifest:
        i = str(e.get("id"))
        if i in by_id:
            errs.append(f"{i}: duplicate manifest entry")
        by_id[i] = e
    prd_ids = {i.id for i in items}
    cases, parse_problems = discover_tests(root)
    errs += parse_problems

    for it in items:
        if it.id not in by_id:
            errs.append(f"{it.id}: PRD item has no manifest entry")
        elif norm(by_id[it.id].get("text") or "") != it.text:
            errs.append(f"{it.id}: manifest text differs from the PRD")
    errs += [f"{i}: manifest entry is not in the PRD" for i in sorted(set(by_id) - prd_ids)]
    prd_text = {i.id: i.text for i in items}
    for e in manifest:
        problems = _entry_errors(e)
        errs += problems
        if not problems:
            errs += _rule_errors(e, prd_text.get(str(e["id"]), ""))
            errs += _ref_errors(root, e, cases)

    for c in cases:
        for tag in sorted(set(tags_in(c.name))):
            where = f"{c.file}::{c.qual or c.name}"
            listed = any(c in resolve(str(r), cases) for r in by_id.get(tag, {}).get("tests") or [])
            if tag not in prd_ids:
                errs.append(f"{where}: {tag} is not a PRD id (typo?)")
            elif c.skipped:
                errs.append(f"{where}: tagged {tag} but the test is skipped or switched off")
            elif not listed:
                errs.append(f"{where}: tagged but unlisted under {tag} in the manifest")

    if require_complete:
        for e in manifest:
            if e.get("status") not in ("done", "gated", *OPEN_OK):
                errs.append(f"{e.get('id')}: not complete (status {e.get('status')})")

    status_file = root / STATUS_PATH
    expected = _status_text(prd, items, manifest)
    current = None
    if status_file.exists():
        current = status_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    if current != expected:
        errs.append(f"{STATUS_PATH}: stale or missing; run python scripts/prd_trace.py --write")
    rep.summary = summary(items, manifest)
    rep.errors = sorted(set(errs))
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--write", action="store_true", help="regenerate docs/prd-status.md first")
    ap.add_argument("--require-complete", action="store_true")
    args = ap.parse_args(argv)
    if args.write:
        problems = write_status(args.root)
        for e in problems:
            print(f"FAIL {e}")
        if problems:
            return 1
    rep = check(args.root, require_complete=args.require_complete)
    for label, counts in rep.summary.items():
        print(f"{label}: {_fmt(counts)}")
    for e in rep.errors:
        print(f"FAIL {e}")
    print(f"{len(rep.errors)} problem(s)" if rep.errors else "PRD trace OK")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
