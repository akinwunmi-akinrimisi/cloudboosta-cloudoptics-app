"""PRD traceability check: every PRD v2 item maps to tests, and CI can prove it.

Reads docs/15_prd_v2.md (the source of truth) and docs/prd-trace.yaml (the manifest) and fails when
they disagree or when a claim has no test behind it. Also writes docs/prd-status.md.

    python scripts/prd_trace.py                    check (CI)
    python scripts/prd_trace.py --write            regenerate docs/prd-status.md, then check
    python scripts/prd_trace.py --require-complete also fail while any buildable item is open

Needs PyYAML (safe_load only). Output is sorted, so two runs print the same bytes.
"""

from __future__ import annotations

import argparse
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
TEST_ROOTS = ("apps/api/tests", "tools/cur-fixture/tests", "apps/web/src", "apps/e2e")
SKIP_DIRS = {"node_modules", "__pycache__", ".venv", "dist"}

STAGE_HEAD = re.compile(r"^#### (\d[a-z]) · (.*)$")
SPEC_HEAD = re.compile(r"^### ([A-Z]{3}) — (.*)$")
AC_LINE = re.compile(r"^- \*\*AC(\d+)\.\*\* (.*)$")
TAG = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(PREFIXES) + r")[ _-]?AC(\d+)(?!\d)", re.I)
PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)", re.M)
TS_TEST = re.compile(
    r"\b(?:it|test)(?:\.(?:only|skip|concurrent))?\(\s*(['\"`])((?:\\.|(?!\1).)*)\1"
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


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    summary: dict[str, dict[str, int]] = field(default_factory=dict)


def norm(text: str) -> str:
    return " ".join(str(text).split())


# ---- the PRD --------------------------------------------------------------------------------


def parse_prd(text: str) -> list[PrdItem]:
    """Stage bullets (`<stage>-<n>`, document order) and feature-spec ACs (`CUR-AC3`)."""
    items: list[PrdItem] = []
    stage: str | None = None
    spec: str | None = None
    count = 0
    for line in text.splitlines():
        if line.startswith("#"):
            stage = spec = None
            if m := STAGE_HEAD.match(line):
                stage, count = m.group(1), 0
            elif m := SPEC_HEAD.match(line):
                spec = m.group(1)
            continue
        if stage and line.startswith("- "):
            count += 1
            items.append(PrdItem(f"{stage}-{count}", norm(line[2:]), stage))
        elif spec and (m := AC_LINE.match(line)):
            items.append(PrdItem(f"{spec}-AC{m.group(1)}", norm(m.group(2)), spec))
    return items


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


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for rel in TEST_ROOTS:
        base = root / rel
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if SKIP_DIRS & set(p.parts) or not p.is_file():
                continue
            if p.suffix == ".py" or p.name.endswith((".test.ts", ".test.tsx")):
                found.append(p)
    return found


def discover_tests(root: Path) -> list[TestCase]:
    cases: list[TestCase] = []
    for p in _files(root):
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix == ".py":
            cases += [TestCase(rel, m.group(1)) for m in PY_DEF.finditer(text)]
        else:
            cases += [TestCase(rel, norm(m.group(2))) for m in TS_TEST.finditer(text)]
    return cases


def ref_matches(ref: str, case: TestCase) -> bool:
    """Does the manifest reference `path::name` point at this test?"""
    path, _, name = ref.partition("::")
    if path != case.file:
        return False
    if case.file.endswith(".py"):
        return name.split("::")[-1].split("[")[0] == case.name
    return norm(name) in case.name


# ---- the manifest ---------------------------------------------------------------------------


def load_manifest(root: Path, errs: list[str]) -> list[dict[str, Any]]:
    path = root / MANIFEST_PATH
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        errs.append(f"{MANIFEST_PATH}: manifest not found")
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
    return errs


def _rule_errors(e: dict[str, Any]) -> list[str]:
    i, status, tests = str(e["id"]), e["status"], e.get("tests") or []
    errs: list[str] = []
    if status in NEEDS_TEST and not tests:
        errs.append(f"{i}: status {status} needs at least one test reference")
    if status in NEEDS_NOTE and not norm(e.get("note") or ""):
        errs.append(f"{i}: status {status} needs a note (what is missing, or the gate)")
    if i.startswith("7") and status != "phase7":
        errs.append(f"{i}: Phase 7 items must have status phase7, not {status}")
    if e.get("owner_action") and status == "done":
        errs.append(f"{i}: an item with an owner_action cannot be done")
    if status == "owner" and not norm(e.get("owner_action") or ""):
        errs.append(f"{i}: status owner needs an owner_action")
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
        elif not any(ref_matches(str(ref), c) for c in cases):
            errs.append(f"{e['id']}: reference {ref!r}: no test with that name")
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
    out = [
        "# PRD v2 status",
        "",
        "Generated by scripts/prd_trace.py from docs/15_prd_v2.md and docs/prd-trace.yaml. "
        "Do not edit; run `python scripts/prd_trace.py --write`. CI fails if this file is stale.",
        "",
        "Statuses: done (built, tested), gated (built, off until its gate), partial (some built), "
        "todo, owner (an owner or business action, not code), phase7 (after the AWS pilot).",
        "",
        "## All items",
        "",
        _fmt(summary(items, manifest)["all"]),
        "",
        "Stages 3a to 6c: " + _fmt(summary(items, manifest)["stages 3a-6c"]),
    ]
    groups: dict[str, list[PrdItem]] = {}
    for it in items:
        groups.setdefault(it.group, []).append(it)
    for g, its in groups.items():
        kind = "Stage" if g[0].isdigit() else "Spec"
        out += [
            "",
            f"## {kind} {titles.get(g, g)}",
            "",
            _fmt(_counts([i.id for i in its], status)),
            "",
        ]
        for it in its:
            st = status.get(it.id, "todo")
            n = len(by_id.get(it.id, {}).get("tests") or [])
            out.append(
                f"- `{it.id}` {st}: {it.text}" + (f" ({n} test{'s' * (n != 1)})" if n else "")
            )
    return "\n".join(out) + "\n"


def _status_text(root: Path) -> str:
    prd = (root / PRD_PATH).read_text(encoding="utf-8")
    errs: list[str] = []
    return render_status(parse_prd(prd), load_manifest(root, errs), group_titles(prd))


def write_status(root: Path) -> None:
    (root / STATUS_PATH).write_text(_status_text(root), encoding="utf-8", newline="\n")


# ---- the checks -----------------------------------------------------------------------------


def check(root: Path, *, require_complete: bool = False) -> Report:
    rep = Report()
    errs = rep.errors
    prd = (root / PRD_PATH).read_text(encoding="utf-8")
    items = parse_prd(prd)
    manifest = load_manifest(root, errs)
    by_id: dict[str, dict[str, Any]] = {}
    for e in manifest:
        i = str(e.get("id"))
        if i in by_id:
            errs.append(f"{i}: duplicate manifest entry")
        by_id[i] = e
    prd_ids = {i.id for i in items}
    cases = discover_tests(root)

    if manifest:
        for it in items:
            if it.id not in by_id:
                errs.append(f"{it.id}: PRD item has no manifest entry")
            elif norm(by_id[it.id].get("text") or "") != it.text:
                errs.append(f"{it.id}: manifest text differs from the PRD")
        errs += [f"{i}: manifest entry is not in the PRD" for i in sorted(set(by_id) - prd_ids)]
        for e in manifest:
            problems = _entry_errors(e)
            errs += problems
            if not problems:
                errs += _rule_errors(e) + _ref_errors(root, e, cases)

    for c in cases:
        for tag in sorted(set(tags_in(c.name))):
            if tag not in prd_ids:
                errs.append(f"{c.file}::{c.name}: {tag} is not a PRD id (typo?)")
            elif not any(ref_matches(str(r), c) for r in by_id.get(tag, {}).get("tests") or []):
                errs.append(f"{c.file}::{c.name}: tagged but unlisted under {tag} in the manifest")

    if require_complete:
        for e in manifest:
            if e.get("status") not in ("done", "gated", *OPEN_OK):
                errs.append(f"{e.get('id')}: not complete (status {e.get('status')})")

    status_file = root / STATUS_PATH
    expected = _status_text(root)
    current = (
        status_file.read_text(encoding="utf-8").replace("\r\n", "\n")
        if status_file.exists()
        else None
    )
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
        write_status(args.root)
    rep = check(args.root, require_complete=args.require_complete)
    for label, counts in rep.summary.items():
        print(f"{label}: {_fmt(counts)}")
    for e in rep.errors:
        print(f"FAIL {e}")
    print(f"{len(rep.errors)} problem(s)" if rep.errors else "PRD trace OK")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
