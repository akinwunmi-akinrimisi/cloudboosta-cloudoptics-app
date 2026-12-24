"""Tests for scripts/prd_trace.py, the PRD-to-tests traceability check.

Every rule has a case that passes and a mutation that must fail, so a rule cannot be dropped
without a test going red. Fixtures build a small repo in tmp_path; their file lines are written as
quoted pieces so this file's own test names never look like PRD ids to the scanner.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "prd_trace.py"
spec = importlib.util.spec_from_file_location("prd_trace", SCRIPT)
assert spec is not None
assert spec.loader is not None
pt = importlib.util.module_from_spec(spec)
sys.modules["prd_trace"] = pt
spec.loader.exec_module(pt)

PRD = "\n".join(
    [
        "# PRD",
        "### Phase 3: Beta (To do)",
        "#### 3b · Beta features — To do",
        "",
        "- First   item",
        "- Second item",
        "",
        "**Exit gate:** all pass.",
        "",
        "#### 5c · Moved — Moved to 7b",
        "",
        "#### 7a · Later — Not started",
        "",
        "- Other clouds",
        "",
        "## 6. Feature specs",
        "### CUR — Currency switch (stage 3b)",
        "",
        "*As anyone.*",
        "",
        "- **AC1.** A switch  in the header.",
        "- **AC2.** USD is the default.",
        "",
        "### ARC — Advice (stage 3d)",
        "- **AC10.** Tenth thing.",
        "",
        "## 7. Plans",
        "- Not a bullet we track",
    ]
)

PY_TESTS = "\n".join(
    [
        "def test_plain():",
        "    pass",
        "",
        "async def test_async_one():",
        "    pass",
        "",
        "class TestBox:",
        "    def test_in_class(self):",
        "        pass",
    ]
)
TS_TESTS = "\n".join(
    [
        "describe('x', () => {",
        "  it('shows the switch', () => {})",
        '  test("another one", () => {})',
        "  it(",
        "    'title on the next line',",
        "    () => {},",
        "  )",
        "})",
    ]
)


@pytest.fixture(autouse=True)
def _owner_allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pt, "OWNER_ALLOWED", {"ARC-AC10": "test fixture"})


def entry(i: str, text: str, status: str = "todo", **extra: Any) -> dict[str, Any]:
    return {"id": i, "text": text, "status": status, "tests": [], **extra}


def good_manifest() -> list[dict[str, Any]]:
    py = "apps/api/tests/test_a.py::test_plain"
    return [
        entry("3b-1", "First item", "done", tests=[py]),
        entry("3b-2", "Second item", "todo"),
        entry("3b-gate", "all pass.", "todo"),
        entry("7a-1", "Other clouds", "phase7"),
        entry("CUR-AC1", "A switch in the header.", "partial", tests=[py], note="No NGN yet."),
        entry("CUR-AC2", "USD is the default.", "todo"),
        entry("ARC-AC10", "Tenth thing.", "owner", owner_action="Founder signs the terms."),
    ]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "15_prd_v2.md").write_text(PRD, encoding="utf-8")
    (tmp_path / "apps/api/tests").mkdir(parents=True)
    (tmp_path / "apps/api/tests/test_a.py").write_text(PY_TESTS, encoding="utf-8")
    (tmp_path / "apps/web/src").mkdir(parents=True)
    (tmp_path / "apps/web/src/a.test.tsx").write_text(TS_TESTS, encoding="utf-8")
    write_manifest(tmp_path, good_manifest())
    pt.write_status(tmp_path)
    return tmp_path


def write_manifest(root: Path, entries: list[dict[str, Any]]) -> None:
    (root / "docs" / "prd-trace.yaml").write_text(
        yaml.safe_dump({"items": entries}, sort_keys=False, width=1000), encoding="utf-8"
    )


def errors(root: Path, **kw: Any) -> list[str]:
    return list(pt.check(root, **kw).errors)


def has(errs: list[str], *needles: str) -> bool:
    return any(all(n in e for n in needles) for e in errs)


def test_the_good_fixture_has_no_errors(repo: Path) -> None:
    assert errors(repo) == []


# ---- parsing the PRD -----------------------------------------------------------------------


def test_prd_items_are_numbered_in_document_order() -> None:
    items = pt.parse_prd(PRD)
    assert [(i.id, i.text) for i in items] == [
        ("3b-1", "First item"),
        ("3b-2", "Second item"),
        ("3b-gate", "all pass."),
        ("7a-1", "Other clouds"),
        ("CUR-AC1", "A switch in the header."),
        ("CUR-AC2", "USD is the default."),
        ("ARC-AC10", "Tenth thing."),
    ]


def test_bullets_outside_stages_and_specs_are_not_items() -> None:
    assert "Not a bullet we track" not in [i.text for i in pt.parse_prd(PRD)]


def test_the_real_prd_parses_to_a_sane_number_of_items() -> None:
    root = SCRIPT.parents[1]
    items = pt.parse_prd((root / "docs" / "15_prd_v2.md").read_text(encoding="utf-8"))
    ids = [i.id for i in items]
    assert len(ids) == len(set(ids))
    assert {"0a-1", "3d-1", "7c-1", "CUR-AC1", "ARC-AC10", "LOC-AC3"} <= set(ids)
    assert sum(i.id.startswith("3d-") for i in items) == 11  # ten bullets and the gate
    assert "3d-gate" in ids


# ---- rule 1: PRD and manifest in sync -----------------------------------------------------


def test_a_prd_item_without_an_entry_fails(repo: Path) -> None:
    write_manifest(repo, [e for e in good_manifest() if e["id"] != "3b-2"])
    assert has(errors(repo), "3b-2", "no manifest entry")


def test_an_entry_for_something_not_in_the_prd_fails(repo: Path) -> None:
    write_manifest(repo, [*good_manifest(), entry("3b-9", "Invented")])
    assert has(errors(repo), "3b-9", "not in the PRD")


def test_changed_prd_text_fails_but_whitespace_does_not(repo: Path) -> None:
    m = good_manifest()
    m[1]["text"] = "Second   item"  # whitespace only: fine
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo) == []
    m[1]["text"] = "Second items"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "text differs")


def test_duplicate_ids_fail(repo: Path) -> None:
    write_manifest(repo, [*good_manifest(), entry("3b-2", "Second item")])
    assert has(errors(repo), "3b-2", "duplicate")


# ---- rule 2: statuses and test references -------------------------------------------------


@pytest.mark.parametrize("status", ["done", "partial", "gated"])
def test_built_statuses_need_a_test(repo: Path, status: str) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", status, note="why")
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "needs at least one test")


def test_todo_and_owner_need_no_test(repo: Path) -> None:
    assert not has(errors(repo), "needs at least one test")


def test_an_unknown_status_fails(repo: Path) -> None:
    m = good_manifest()
    m[1]["status"] = "finished"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "status")


def test_a_reference_to_a_missing_file_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_nope.py::test_plain"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "test_nope.py", "file not found")


def test_a_reference_to_a_missing_python_test_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_a.py::test_missing"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "test_missing", "no test")


@pytest.mark.parametrize("name", ["test_async_one", "test_in_class", "TestBox::test_in_class"])
def test_python_references_find_async_and_class_tests(repo: Path, name: str) -> None:
    m = good_manifest()
    m[0]["tests"] = [f"apps/api/tests/test_a.py::{name}"]
    write_manifest(repo, m)
    assert errors(repo) == []


def test_a_python_name_must_match_whole_not_a_prefix(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_a.py::test_pla"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test")


@pytest.mark.parametrize("sub", ["shows the switch", "another", "next line"])
def test_ts_references_match_a_title_substring(repo: Path, sub: str) -> None:
    m = good_manifest()
    m[0]["tests"] = [f"apps/web/src/a.test.tsx::{sub}"]
    write_manifest(repo, m)
    assert errors(repo) == []


def test_a_ts_substring_that_matches_no_title_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["apps/web/src/a.test.tsx::never written"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test")


def test_a_name_that_exists_only_in_another_file_does_not_count(repo: Path) -> None:
    (repo / "apps/api/tests/test_c.py").write_text(
        "def test_other():\n    pass\n", encoding="utf-8"
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_c.py::test_plain"]  # test_plain lives in test_a.py
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test")


def test_a_reference_outside_the_repo_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["../x.py::test_plain"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "outside the repo")


def test_a_reference_without_a_name_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_a.py"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "path::name")


def test_references_are_checked_on_every_status(repo: Path) -> None:
    m = good_manifest()
    m[1]["tests"] = ["apps/api/tests/test_a.py::test_missing"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "no test")


# ---- rule: done is not allowed for owner and phase 7 items ----------------------------------


def test_a_phase7_stage_item_cannot_be_anything_but_phase7(repo: Path) -> None:
    m = good_manifest()
    m[3] = entry("7a-1", "Other clouds", "done", tests=m[0]["tests"])
    write_manifest(repo, m)
    assert has(errors(repo), "7a-1", "phase7")


def test_an_item_with_an_owner_action_cannot_be_done(repo: Path) -> None:
    m = good_manifest()
    m[0]["owner_action"] = "Founder signs"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "owner_action", "done")


def test_the_owner_status_needs_an_owner_action(repo: Path) -> None:
    m = good_manifest()
    m[6] = entry("ARC-AC10", "Tenth thing.", "owner")
    write_manifest(repo, m)
    assert has(errors(repo), "ARC-AC10", "owner_action")


def test_partial_and_gated_say_what_is_missing_or_the_gate(repo: Path) -> None:
    m = good_manifest()
    del m[4]["note"]
    write_manifest(repo, m)
    assert has(errors(repo), "CUR-AC1", "note")


def test_phase7_is_allowed_only_where_the_prd_says_the_item_moved(repo: Path) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", "phase7")  # the PRD does not say it moved
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "phase7", "moved to 7")
    moved = PRD.replace("- Second item", "- Second item (moved to 7a)")
    (repo / "docs" / "15_prd_v2.md").write_text(moved, encoding="utf-8")
    m[1] = entry("3b-2", "Second item (moved to 7a)", "phase7")
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo) == []


def test_a_from_marker_also_counts_as_moved(repo: Path) -> None:
    moved = PRD.replace("- Second item", "- Second item (from 2c)")
    (repo / "docs" / "15_prd_v2.md").write_text(moved, encoding="utf-8")
    m = good_manifest()
    m[1] = entry("3b-2", "Second item (from 2c)", "phase7")
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo) == []


def test_owner_is_only_for_the_allow_list(repo: Path) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", "owner", owner_action="Someone does it.")
    write_manifest(repo, m)
    assert has(errors(repo), "3b-2", "OWNER_ALLOWED")
    assert not has(errors(repo), "ARC-AC10")  # the allow-listed one is fine


# ---- rule: tagged tests ---------------------------------------------------------------------


def tag_test(repo: Path, py_name: str | None = None, ts_title: str | None = None) -> None:
    if py_name:
        p = repo / "apps/api/tests/test_b.py"
        p.write_text("def " + py_name + "():\n    pass\n", encoding="utf-8")
    if ts_title:
        p = repo / "apps/web/src/b.test.ts"
        p.write_text("it('" + ts_title + "', () => {})\n", encoding="utf-8")


def test_a_tag_is_read_from_python_names_in_any_case_and_spelling() -> None:
    assert pt.tags_in("test_cur_ac3_x") == ["CUR-AC3"]
    assert pt.tags_in("test_CUR_AC3") == ["CUR-AC3"]
    assert pt.tags_in("GRD-AC12 does a thing") == ["GRD-AC12"]
    assert pt.tags_in("grd ac1 and arc ac10") == ["GRD-AC1", "ARC-AC10"]


@pytest.mark.parametrize(
    "name", ["test_occur_ac3", "test_cur_ac", "test_maps_ac3", "test_xcur_ac1"]
)
def test_ordinary_words_are_not_tags(name: str) -> None:
    assert pt.tags_in(name) == []


def test_a_tag_must_be_followed_by_a_boundary_not_more_digits() -> None:
    assert pt.tags_in("test_cur_ac12_x") == ["CUR-AC12"]


def test_a_tag_naming_no_real_ac_is_reported_as_a_typo(repo: Path) -> None:
    tag_test(repo, py_name="test_cur_ac9_x")
    assert has(errors(repo), "CUR-AC9", "not a PRD id")


def test_a_ts_title_with_a_typo_is_reported_too(repo: Path) -> None:
    tag_test(repo, ts_title="XXX-AC1 nothing")  # unknown prefix is simply not a tag
    assert errors(repo) == []
    tag_test(repo, ts_title="CUR-AC77 something")
    assert has(errors(repo), "CUR-AC77", "not a PRD id")


def test_a_tagged_test_that_the_manifest_does_not_list_fails(repo: Path) -> None:
    tag_test(repo, py_name="test_cur_ac2_default_is_usd")
    assert has(errors(repo), "CUR-AC2", "tagged but unlisted", "test_cur_ac2_default_is_usd")


def test_listing_the_tagged_test_clears_the_error(repo: Path) -> None:
    tag_test(repo, py_name="test_cur_ac2_default_is_usd", ts_title="CUR-AC2 on the web")
    m = good_manifest()
    m[5] = entry(
        "CUR-AC2",
        "USD is the default.",
        "done",
        tests=[
            "apps/api/tests/test_b.py::test_cur_ac2_default_is_usd",
            "apps/web/src/b.test.ts::CUR-AC2 on the web",
        ],
    )
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo) == []


def test_listing_the_test_under_another_id_does_not_count(repo: Path) -> None:
    tag_test(repo, py_name="test_cur_ac2_default_is_usd")
    m = good_manifest()
    m[4]["tests"].append("apps/api/tests/test_b.py::test_cur_ac2_default_is_usd")
    write_manifest(repo, m)
    assert has(errors(repo), "CUR-AC2", "tagged but unlisted")


# ---- the generated status file ------------------------------------------------------------


def test_the_status_file_is_stale_when_missing_or_edited(repo: Path) -> None:
    out = repo / "docs" / "prd-status.md"
    out.write_text(out.read_text(encoding="utf-8") + "x", encoding="utf-8")
    assert has(errors(repo), "prd-status.md", "stale")
    out.unlink()
    assert has(errors(repo), "prd-status.md", "stale")


def test_a_manifest_change_makes_the_status_file_stale(repo: Path) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", "partial", tests=m[0]["tests"], note="Some.")
    write_manifest(repo, m)
    assert has(errors(repo), "prd-status.md", "stale")


def test_the_status_file_counts_and_lists_by_stage_and_spec(repo: Path) -> None:
    titles = pt.group_titles(PRD)
    text = pt.render_status(pt.parse_prd(PRD), good_manifest(), titles)
    assert "Generated by scripts/prd_trace.py" in text
    assert "## Stage 3b · Beta features" in text
    assert "## Spec CUR — Currency switch (stage 3b)" in text
    assert "done 1, gated 0, partial 0, todo 2, owner 0, phase7 0" in text
    assert "- `3b-1` done (1 test): First item" in text
    assert "- `3b-2` todo (0 tests): Second item" in text
    assert "- `3b-gate` todo (0 tests): all pass." in text
    assert "not a measure" in text  # the caveat line
    assert "cannot be detected statically" in text
    assert text == pt.render_status(pt.parse_prd(PRD), list(reversed(good_manifest())), titles)


def test_the_summary_counts_overall_and_for_stages_3_to_6() -> None:
    s = pt.summary(pt.parse_prd(PRD), good_manifest())
    assert s["all"] == {
        "done": 1, "gated": 0, "partial": 1, "todo": 3, "owner": 1, "phase7": 1
    }  # fmt: skip
    assert s["stages 3a-6c"] == {
        "done": 1, "gated": 0, "partial": 0, "todo": 2, "owner": 0, "phase7": 0
    }  # fmt: skip


# ---- --require-complete -------------------------------------------------------------------


def test_require_complete_fails_on_open_items_only(repo: Path) -> None:
    assert errors(repo) == []
    errs = errors(repo, require_complete=True)
    assert has(errs, "3b-2", "not complete")
    assert has(errs, "CUR-AC1", "not complete")
    assert not has(errs, "7a-1")
    assert not has(errs, "ARC-AC10")
    assert not has(errs, "3b-1")


def test_require_complete_accepts_gated(repo: Path) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", "gated", tests=m[0]["tests"], note="Off until the pilot.")
    m[2] = entry("3b-gate", "all pass.", "done", tests=m[0]["tests"])
    m[4] = entry("CUR-AC1", "A switch in the header.", "done", tests=m[0]["tests"])
    m[5] = entry("CUR-AC2", "USD is the default.", "done", tests=m[0]["tests"])
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo, require_complete=True) == []


# ---- the command line ---------------------------------------------------------------------


def test_main_exits_zero_when_clean_and_one_otherwise(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert pt.main(["--root", str(repo)]) == 0
    assert "all:" in capsys.readouterr().out
    write_manifest(repo, [e for e in good_manifest() if e["id"] != "3b-2"])
    assert pt.main(["--root", str(repo)]) == 1
    assert "3b-2" in capsys.readouterr().out


def test_main_write_regenerates_the_status_file(repo: Path) -> None:
    (repo / "docs" / "prd-status.md").write_text("old", encoding="utf-8")
    assert pt.main(["--root", str(repo), "--write"]) == 0
    assert pt.main(["--root", str(repo)]) == 0


def test_main_require_complete_exits_one_while_items_are_open(repo: Path) -> None:
    assert pt.main(["--root", str(repo), "--require-complete"]) == 1


def test_a_malformed_manifest_is_one_clear_error_not_a_crash(repo: Path) -> None:
    (repo / "docs" / "prd-trace.yaml").write_text("items: [1, 2]\n", encoding="utf-8")
    assert has(errors(repo), "manifest", "mapping")
    (repo / "docs" / "prd-trace.yaml").write_text("items: {a: b", encoding="utf-8")
    assert has(errors(repo), "manifest", "YAML")


def test_the_committed_manifest_passes_against_the_real_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()  # use the real owner allow-list
    assert errors(SCRIPT.parents[1]) == []


# ==== fix round 1 =============================================================================
# 1. what counts as a test: Python read with ast, TypeScript read after masking


def lines(*parts: str) -> str:
    return "\n".join(parts) + "\n"


def py(src: str) -> dict[str, bool]:
    """name -> skipped, for the collected tests in a module."""
    return {c.qual: c.skipped for c in pt.python_tests("t/test_x.py", src)}


def test_python_collects_top_level_tests_and_test_class_methods() -> None:
    src = lines(
        "def test_a(): pass",
        "async def test_b(): pass",
        "def helper(): pass",
        "class TestBox:",
        "    def test_c(self): pass",
        "    def not_a_test(self): pass",
        "class Plain:",
        "    def test_d(self): pass",
        "class TestInit:",
        "    def __init__(self): pass",
        "    def test_e(self): pass",
        "def outer():",
        "    def test_nested(): pass",
    )
    assert py(src) == {"test_a": False, "test_b": False, "TestBox::test_c": False}


def test_names_in_comments_and_strings_are_not_tests() -> None:
    src = lines(
        "# def test_comment(): pass", 's = "def test_string(): pass"', "def test_real(): pass"
    )
    assert py(src) == {"test_real": False}


@pytest.mark.parametrize(
    "decorator",
    [
        "@pytest.mark.skip",
        "@pytest.mark.skip(reason='x')",
        "@pytest.mark.skipif(True, reason='x')",
        "@pytest.mark.xfail",
        "@mark.skip",
    ],
)
def test_python_skip_marks_on_a_function_rule_it_out(decorator: str) -> None:
    assert py(lines(decorator, "def test_a(): pass", "def test_b(): pass")) == {
        "test_a": True,
        "test_b": False,
    }


def test_python_skip_marks_on_a_class_or_module_rule_out_what_they_cover() -> None:
    on_class = lines("@pytest.mark.skip", "class TestBox:", "    def test_c(self): pass")
    assert py(on_class) == {"TestBox::test_c": True}
    in_class = lines(
        "class TestBox:", "    pytestmark = pytest.mark.skipif(True)", "    def test_c(self): pass"
    )
    assert py(in_class) == {"TestBox::test_c": True}
    module = lines("pytestmark = [pytest.mark.slow, pytest.mark.skip]", "def test_a(): pass")
    assert py(module) == {"test_a": True}
    harmless = lines(
        "pytestmark = pytest.mark.slow", "@pytest.mark.parametrize('x', [1])", "def test_a(x): pass"
    )
    assert py(harmless) == {"test_a": False}


def test_only_pytest_test_files_are_read(repo: Path) -> None:
    d = repo / "apps/api/tests"
    (d / "helpers.py").write_text("def test_in_helper():\n    pass\n", encoding="utf-8")
    (d / "case_test.py").write_text("def test_suffix_file():\n    pass\n", encoding="utf-8")
    cases, _ = pt.discover_tests(repo)
    names = {(c.file, c.name) for c in cases}
    assert ("apps/api/tests/case_test.py", "test_suffix_file") in names
    assert not any(c.file.endswith("helpers.py") for c in cases)


def test_a_reference_to_a_skipped_python_test_fails(repo: Path) -> None:
    (repo / "apps/api/tests/test_s.py").write_text(
        lines("@pytest.mark.skip", "def test_off(): pass"), encoding="utf-8"
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/test_s.py::test_off"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "test_off", "skipped")


@pytest.mark.parametrize("ref", ["helpers.py::test_in_helper", "test_n.py::test_not_collected"])
def test_a_reference_to_a_test_pytest_would_not_collect_fails(repo: Path, ref: str) -> None:
    d = repo / "apps/api/tests"
    (d / "helpers.py").write_text("def test_in_helper():\n    pass\n", encoding="utf-8")
    (d / "test_n.py").write_text(
        lines("class Plain:", "    def test_not_collected(self): pass"), encoding="utf-8"
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/api/tests/" + ref]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test with that name")


def test_a_tagged_but_skipped_test_fails(repo: Path) -> None:
    (repo / "apps/api/tests/test_s.py").write_text(
        lines("@pytest.mark.skip", "def test_cur_ac2_off(): pass"), encoding="utf-8"
    )
    assert has(errors(repo), "CUR-AC2", "skipped")


def ts(src: str) -> dict[str, bool]:
    return {c.name: c.skipped for c in pt.ts_tests("a.test.ts", src)}


def test_ts_collects_it_and_test_and_reads_titles_on_the_next_line() -> None:
    src = lines(
        "it('a', () => {})", 'test("b", async () => {})', "it(", "  'c',", "  () => {},", ")"
    )
    assert ts(src) == {"a": False, "b": False, "c": False}


@pytest.mark.parametrize(
    "call",
    [
        "it.skip('t', () => {})",
        "test.skip('t', () => {})",
        "it.todo('t')",
        "it.skipIf(isWindows)('t', () => {})",
        "it.runIf(isLinux)('t', () => {})",
        "test.fixme('t', () => {})",
        "it.fails('t', () => {})",
        "it('t')",
        "describe.skip('d', () => { it('t', () => {}) })",
        "describe.skip('d', () => { describe('inner', () => { it('t', () => {}) }) })",
        "test.describe.skip('d', () => { test('t', () => {}) })",
        "describe.skipIf(x)('d', () => { it('t', () => {}) })",
        "it('t', { skip: true }, () => {})",
        "test('t', { todo: true }, () => {})",
        "it('t', { timeout: 5, fails: true }, () => {})",
        "it('t', () => {}, { skip: true })",
    ],
)
def test_ts_skips_todos_and_skipped_describes_rule_a_test_out(call: str) -> None:
    assert ts(call + "\n") == {"t": True}


@pytest.mark.parametrize(
    "call",
    [
        "it('t', { timeout: 5000 }, () => {})",
        "it('t', { skip: false }, () => { const o = { skip: true } })",
        "it('t', () => { const o = { skip: true } })",
    ],
)
def test_ts_options_objects_that_do_not_skip_leave_a_test_alone(call: str) -> None:
    assert ts(call + "\n") == {"t": False}


def test_ts_tests_outside_a_skipped_describe_still_count() -> None:
    src = lines("describe.skip('d', () => { it('in', () => {}) })", "it('out', () => {})")
    assert ts(src) == {"in": True, "out": False}


def test_ts_comments_strings_and_look_alikes_are_not_tests() -> None:
    src = lines(
        "// it('line comment', () => {})",
        "/* it('block comment', () => {}) */",
        "const s = \"it('in a string', () => {})\"",
        "const r = /x/.test('regex')",
        "it.each([1, 2])('parametrised %s', () => {})",
        "it(`dynamic ${name}`, () => {})",
        "test('real', async () => { await test.step('a step', async () => {}) })",
    )
    assert ts(src) == {"real": False}


def test_ts_skipped_words_in_comments_and_strings_do_not_skip_a_test() -> None:
    src = lines("// it.skip('x')", "it('t', () => { expect('it.skip(').toBe('') })")
    assert ts(src) == {"t": False}


def test_ts_a_lone_apostrophe_in_jsx_does_not_hide_later_tests() -> None:
    src = lines("it('first', () => { render(<p>Don't</p>) })", "it('second', () => {})")
    assert ts(src) == {"first": False, "second": False}


def test_a_reference_to_a_skipped_ts_test_fails_and_so_does_a_tagged_one(repo: Path) -> None:
    (repo / "apps/web/src/s.test.ts").write_text(
        lines("it.skip('skipped title', () => {})", "it.skip('CUR-AC2 off', () => {})"),
        encoding="utf-8",
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/web/src/s.test.ts::skipped title"]
    write_manifest(repo, m)
    errs = errors(repo)
    assert has(errs, "3b-1", "skipped title", "skipped")
    assert has(errs, "CUR-AC2", "skipped")


def test_playwright_spec_files_in_e2e_are_scanned_with_the_same_rules(repo: Path) -> None:
    d = repo / "apps/e2e/tests"
    d.mkdir(parents=True)
    (d / "x.spec.ts").write_text(
        lines("test('works end to end', async () => {})", "test.fixme('broken', async () => {})"),
        encoding="utf-8",
    )
    (d / "global.setup.ts").write_text("test('not a spec', () => {})\n", encoding="utf-8")
    m = good_manifest()
    m[0]["tests"] = ["apps/e2e/tests/x.spec.ts::works end to end"]
    write_manifest(repo, m)
    assert errors(repo) == []
    m[0]["tests"] = ["apps/e2e/tests/x.spec.ts::broken"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "skipped")
    m[0]["tests"] = ["apps/e2e/tests/global.setup.ts::not a spec"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test with that name")


def test_the_site_node_test_files_are_scanned_with_the_same_rules(repo: Path) -> None:
    d = repo / "apps/site/tests"
    d.mkdir(parents=True)
    (d / "legal.test.mjs").write_text(
        lines(
            "test('the switch is off by default', () => {})",
            "describe('built', { timeout: 900_000 }, () => {",
            "  test('the draft has a banner', () => {})",
            "})",
            "test.skip('not yet', () => {})",
        ),
        encoding="utf-8",
    )
    (d / "helpers.mjs").write_text(
        "test('a helper, not a test file', () => {})\n", encoding="utf-8"
    )
    m = good_manifest()
    for title in ("the switch is off by default", "the draft has a banner"):
        m[0]["tests"] = [f"apps/site/tests/legal.test.mjs::{title}"]
        write_manifest(repo, m)
        assert errors(repo) == []
    m[0]["tests"] = ["apps/site/tests/legal.test.mjs::not yet"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "skipped")
    m[0]["tests"] = ["apps/site/tests/helpers.mjs::a helper"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "no test with that name")


# 2. references must name one test


def test_a_substring_that_matches_two_ts_titles_fails(repo: Path) -> None:
    (repo / "apps/web/src/d.test.ts").write_text(
        lines("it('shows the total', () => {})", "it('shows the total again', () => {})"),
        encoding="utf-8",
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/web/src/d.test.ts::shows the"]
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "matches 2 tests")


def test_an_exact_title_wins_over_longer_titles_that_contain_it(repo: Path) -> None:
    (repo / "apps/web/src/d.test.ts").write_text(
        lines("it('shows the total', () => {})", "it('shows the total again', () => {})"),
        encoding="utf-8",
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/web/src/d.test.ts::shows the total"]
    write_manifest(repo, m)
    assert errors(repo) == []


def test_two_tests_with_the_same_title_or_name_are_ambiguous(repo: Path) -> None:
    (repo / "apps/web/src/d.test.ts").write_text(
        lines("it('same', () => {})", "it('same', () => {})"), encoding="utf-8"
    )
    (repo / "apps/api/tests/test_d.py").write_text(
        lines("def test_dup(): pass", "def test_dup(): pass"), encoding="utf-8"
    )
    m = good_manifest()
    m[0]["tests"] = ["apps/web/src/d.test.ts::same", "apps/api/tests/test_d.py::test_dup"]
    write_manifest(repo, m)
    assert len([e for e in errors(repo) if "matches 2 tests" in e]) == 2


# 3. the PRD parser must not drop anything silently


def prd(*body: str) -> str:
    return "\n".join(["## 5. Phases and stages", "#### 3b · Beta — To do", "", *body])


def parsed(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    items, problems = pt.parse_prd_checked(text)
    return [(i.id, i.text) for i in items], problems


def test_star_plus_and_numbered_bullets_are_items() -> None:
    items, problems = parsed(prd("* Star", "+ Plus", "1. Numbered", "2) Paren"))
    assert items == [("3b-1", "Star"), ("3b-2", "Plus"), ("3b-3", "Numbered"), ("3b-4", "Paren")]
    assert problems == []


def test_wrapped_lines_join_into_the_item_so_any_edit_is_seen() -> None:
    items, _ = parsed(prd("- first part", "  second part", "continued flush left", "", "- next"))
    assert items == [("3b-1", "first part second part continued flush left"), ("3b-2", "next")]


def test_nested_bullets_are_part_of_the_parent_text_not_items() -> None:
    items, problems = parsed(
        prd("- parent", "  - child one", "    - grandchild", "  - child two", "- next")
    )
    assert items == [("3b-1", "parent - child one - grandchild - child two"), ("3b-2", "next")]
    assert problems == []


def test_a_nested_bullet_with_no_parent_is_a_problem() -> None:
    _, problems = parsed(prd("  - orphan"))
    assert len(problems) == 1 and "nested" in problems[0]


def test_a_multi_line_exit_gate_is_one_item_after_the_bullets() -> None:
    items, _ = parsed(prd("- a", "", "**Exit gate:** it passes", "on a second line.", "", "prose"))
    assert items == [("3b-1", "a"), ("3b-gate", "it passes on a second line.")]


def test_a_malformed_stage_heading_in_section_5_is_a_problem() -> None:
    _, problems = parsed("## 5. Phases\n#### 3b Beta — To do\n- a\n")
    assert any("stage heading" in p for p in problems)
    _, none = parsed("## 4. Other\n#### Notes\n- a\n")
    assert none == []  # outside section 5 and 6 any heading is fine


def test_a_list_item_outside_any_stage_in_section_5_is_a_problem() -> None:
    _, problems = parsed("## 5. Phases\n### Phase 9: Later\n- stray\n")
    assert len(problems) == 1 and "outside" in problems[0]


def spec(*body: str) -> str:
    return "\n".join(["## 6. Feature specs", "### CUR — Currency (stage 3b)", "", *body])


def test_ac_variants_parse_to_the_same_ids() -> None:
    items, problems = parsed(
        spec("- **AC1.** one", "- **AC 2.** two", "* **AC10** ten", "- **AC3:** three")
    )
    assert items == [
        ("CUR-AC1", "one"),
        ("CUR-AC2", "two"),
        ("CUR-AC10", "ten"),
        ("CUR-AC3", "three"),
    ]
    assert problems == []


def test_a_list_item_in_a_spec_that_is_not_an_ac_is_a_problem() -> None:
    _, problems = parsed(spec("- **AC1.** one", "- AC2. not in bold", "- just a bullet"))
    assert len(problems) == 2 and all("AC" in p for p in problems)


def test_a_malformed_spec_heading_in_section_6_is_a_problem() -> None:
    _, problems = parsed("## 6. Feature specs\n### CUR - Currency\n- **AC1.** one\n")
    assert any("spec heading" in p for p in problems)


def test_a_duplicate_ac_is_a_problem_and_ac_text_wraps() -> None:
    items, problems = parsed(spec("- **AC1.** one", "  more", "- **AC1.** again"))
    assert items[0] == ("CUR-AC1", "one more")
    assert len(problems) == 1 and "twice" in problems[0]


def test_check_fails_on_a_prd_problem_and_on_an_edit_to_a_wrapped_line(repo: Path) -> None:
    wrapped = PRD.replace("- First   item", "- First   item\n  and its second line")
    (repo / "docs" / "15_prd_v2.md").write_text(wrapped, encoding="utf-8")
    assert has(errors(repo), "3b-1", "text differs")
    broken = "## 5. Phases\n#### 3b Beta\n" + PRD
    (repo / "docs" / "15_prd_v2.md").write_text(broken, encoding="utf-8")
    assert has(errors(repo), "stage heading")


# 4. phase7 and owner cannot hide open items (rules tested above); the allow-list stays honest


def test_every_owner_allow_list_entry_is_a_real_prd_id_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()  # the autouse fixture replaced the list
    text = (SCRIPT.parents[1] / "docs/15_prd_v2.md").read_text(encoding="utf-8")
    ids = {i.id for i in pt.parse_prd(text)}
    assert set(pt.OWNER_ALLOWED) <= ids
    assert all(r.strip() for r in pt.OWNER_ALLOWED.values())


# 6. exit gates are items


def test_a_missing_gate_entry_fails_and_a_changed_gate_text_fails(repo: Path) -> None:
    write_manifest(repo, [e for e in good_manifest() if e["id"] != "3b-gate"])
    assert has(errors(repo), "3b-gate", "no manifest entry")
    m = good_manifest()
    m[2]["text"] = "all pass, or so"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-gate", "text differs")


# 7. coverage depth


def test_the_status_page_shows_test_counts_and_marks_samples(repo: Path) -> None:
    m = good_manifest()
    m[0]["coverage"] = "sample"
    m[0]["tests"] = [*m[0]["tests"], "apps/api/tests/test_a.py::test_async_one"]
    write_manifest(repo, m)
    text = pt.render_status(pt.parse_prd(PRD), m, pt.group_titles(PRD))
    assert "- `3b-1` done (2 tests, sample): First item" in text
    assert "Items proven only by samples: 1" in text


def test_a_coverage_value_other_than_sample_fails(repo: Path) -> None:
    m = good_manifest()
    m[0]["coverage"] = "full"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "coverage")


# 10. a missing manifest or PRD is one clear message


def test_a_missing_manifest_is_one_clear_error(repo: Path) -> None:
    (repo / "docs" / "prd-trace.yaml").unlink()
    errs = errors(repo)
    assert len(errs) == 1 and "manifest not found" in errs[0]


def test_a_missing_prd_is_one_clear_error(repo: Path) -> None:
    (repo / "docs" / "15_prd_v2.md").unlink()
    errs = errors(repo)
    assert len(errs) == 1 and "PRD not found" in errs[0]


def test_write_refuses_to_write_from_broken_inputs(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "docs" / "prd-trace.yaml").unlink()
    (repo / "docs" / "prd-status.md").write_text("old", encoding="utf-8")
    assert pt.main(["--root", str(repo), "--write"]) == 1
    assert (repo / "docs" / "prd-status.md").read_text(encoding="utf-8") == "old"
    assert capsys.readouterr().out.count("manifest not found") == 1
