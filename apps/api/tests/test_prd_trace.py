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


def entry(i: str, text: str, status: str = "todo", **extra: Any) -> dict[str, Any]:
    return {"id": i, "text": text, "status": status, "tests": [], **extra}


def good_manifest() -> list[dict[str, Any]]:
    py = "apps/api/tests/test_a.py::test_plain"
    return [
        entry("3b-1", "First item", "done", tests=[py]),
        entry("3b-2", "Second item", "todo"),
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
    assert sum(i.id.startswith("3d-") for i in items) == 10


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
    m[2] = entry("7a-1", "Other clouds", "done", tests=m[0]["tests"])
    write_manifest(repo, m)
    assert has(errors(repo), "7a-1", "phase7")


def test_an_item_with_an_owner_action_cannot_be_done(repo: Path) -> None:
    m = good_manifest()
    m[0]["owner_action"] = "Founder signs"
    write_manifest(repo, m)
    assert has(errors(repo), "3b-1", "owner_action", "done")


def test_the_owner_status_needs_an_owner_action(repo: Path) -> None:
    m = good_manifest()
    m[5] = entry("ARC-AC10", "Tenth thing.", "owner")
    write_manifest(repo, m)
    assert has(errors(repo), "ARC-AC10", "owner_action")


def test_partial_and_gated_say_what_is_missing_or_the_gate(repo: Path) -> None:
    m = good_manifest()
    del m[3]["note"]
    write_manifest(repo, m)
    assert has(errors(repo), "CUR-AC1", "note")


def test_a_phase7_status_is_allowed_for_items_moved_out_of_other_stages(repo: Path) -> None:
    m = good_manifest()
    m[1] = entry("3b-2", "Second item", "phase7")
    write_manifest(repo, m)
    pt.write_status(repo)
    assert errors(repo) == []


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
    m[4] = entry(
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
    m[3]["tests"].append("apps/api/tests/test_b.py::test_cur_ac2_default_is_usd")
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
    m[1] = entry("3b-2", "Second item", "phase7")
    write_manifest(repo, m)
    assert has(errors(repo), "prd-status.md", "stale")


def test_the_status_file_counts_and_lists_by_stage_and_spec(repo: Path) -> None:
    titles = pt.group_titles(PRD)
    text = pt.render_status(pt.parse_prd(PRD), good_manifest(), titles)
    assert "Generated by scripts/prd_trace.py" in text
    assert "## Stage 3b · Beta features" in text
    assert "## Spec CUR — Currency switch (stage 3b)" in text
    assert "done 1, gated 0, partial 0, todo 1, owner 0, phase7 0" in text
    assert "- `3b-1` done: First item" in text
    assert text == pt.render_status(pt.parse_prd(PRD), list(reversed(good_manifest())), titles)


def test_the_summary_counts_overall_and_for_stages_3_to_6() -> None:
    s = pt.summary(pt.parse_prd(PRD), good_manifest())
    assert s["all"] == {
        "done": 1, "gated": 0, "partial": 1, "todo": 2, "owner": 1, "phase7": 1
    }  # fmt: skip
    assert s["stages 3a-6c"] == {
        "done": 1, "gated": 0, "partial": 0, "todo": 1, "owner": 0, "phase7": 0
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
    m[3] = entry("CUR-AC1", "A switch in the header.", "done", tests=m[0]["tests"])
    m[4] = entry("CUR-AC2", "USD is the default.", "done", tests=m[0]["tests"])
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


def test_the_committed_manifest_passes_against_the_real_repo() -> None:
    assert errors(SCRIPT.parents[1]) == []
