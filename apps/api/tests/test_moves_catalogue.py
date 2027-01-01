"""The move catalogue M1-M12 (ADR-023 §6) and M13-M36 (ADR-024 §5, §6.1; plan Task 12; S42,
S45, AC8).

Several tests read the ADRs themselves (pillars, WA ids, effort table, sources), so the
catalogue and the ADRs cannot drift apart silently.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from cloudoptics.costmap.moves.catalogue import (
    MOVES_DIR,
    UNKNOWN_TEXT,
    iac_fields,
    load_moves,
    render_iac,
)
from cloudoptics.costmap.moves.schema import PILLARS
from cloudoptics.costmap.options.catalogue import CatalogueError
from cloudoptics.costmap.options.expr import UNKNOWN, compile_expr, fact_specs

ADR = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "adr"
    / "024-aws-deployment-model-recommendations.md"
)
ADR_023 = ADR.with_name("023-aws-application-cost-map.md")
#: M1-M12; M9 (consolidate ALBs, CloudWatch ConsumedLCUs) came with 5b-MOVES A2.
ARCHITECTURE = [f"M{n}" for n in range(1, 13)]
EXPECTED = [*ARCHITECTURE, *(f"M{n}" for n in (*range(13, 30), 31, 32, 35, 36))]
#: DC13 (read 20 Dec 2026): the question-level ids the ADR cites until DC13, and the best
#: practice chosen for each (wa_ids.yaml records the pages).
DC13 = {"REL07": "REL07-BP01", "COST05": "COST05-BP03", "COST04": "COST04-BP03"}
SAFE = {
    # ADR-023 §6 answer gates: M3, M4 and M5 need a rebuild, so never safe without answers;
    # M7 lowers reliability and M11/M12 apply to live applications only, so they need answers too.
    "M1": "yes",
    "M2": "yes",
    "M3": "no",
    "M4": "no",
    "M5": "no",
    "M6": "yes",
    "M7": "no",
    "M8": "yes",
    "M9": "no",
    "M10": "yes",
    "M11": "no",
    "M12": "no",
    "M13": "yes",
    "M14": "no",
    "M15": "forecast_only",
    "M16": "no",
    "M17": "no",
    "M18": "no",
    "M19": "no",
    "M20": "target_tracking_only",
    "M21": "no",
    "M22": "no",
    "M23": "yes",
}
MINUS = "\u2212"


def adr() -> str:
    return ADR.read_text(encoding="utf-8")


def adr_023() -> str:
    return ADR_023.read_text(encoding="utf-8")


def _score(text: str) -> int | str:
    text = text.strip().replace(MINUS, "-")
    if text == "±":
        return text
    if text == "0/+1":  # M3, M5, M19 performance: "0/+1" in the ADR, stored as 0 with the reason
        return 0
    return int(text)


def _plain(cell: str) -> str:
    """An ADR-023 table cell without its asides: "-1 (rebuild and test)" is "-1" (the ADR
    writes a minus sign there)."""
    return re.sub(r"\s*\([^)]*\)", "", cell)


def adr_pillars_and_wa() -> dict[str, tuple[list[int | str], list[str]]]:
    doc = adr()
    out: dict[str, tuple[list[int | str], list[str]]] = {}
    tune = doc[doc.index("## 5. Stay and tune") : doc.index("## 6. Re-platform")]
    for block in re.split(r"\n### ", tune)[1:]:
        move_id = block.split()[0]
        pillars = re.search(r"\*\*Pillars\.\*\* ([^\n]+?)\.\n", block)
        wa = re.search(r"\*\*WA ids\.\*\* ([^\n]+?)\.\n", block)
        assert pillars and wa, move_id
        out[move_id] = (
            [_score(p) for p in pillars.group(1).split(",")],
            [w.strip() for w in wa.group(1).split(",")],
        )
    table = doc[doc.index("### 6.1 Moves") : doc.index("### 6.2")]
    for line in table.splitlines():
        cells = [c.strip() for c in line.split("|")]
        if len(cells) > 8 and re.fullmatch(r"M\d{2}", cells[1]):
            out[cells[1]] = (
                [_score(p) for p in cells[6].split(",")],
                [w.strip() for w in cells[7].split(",")],
            )
    arch = adr_023()
    moves = arch[arch.index("## 6. Move catalogue v1") : arch.index("**Not repeated here.**")]
    for line in moves.splitlines():
        cells = [c.strip() for c in line.split("|")]
        if len(cells) > 7 and re.fullmatch(r"M\d{1,2}", cells[1]):
            out[cells[1]] = (
                [_score(p) for p in _plain(cells[5]).split(",")],
                [w.strip() for w in _plain(cells[6]).split(",")],
            )
    return out


def adr_effort() -> dict[str, tuple[tuple[Decimal, ...], tuple[Decimal, ...]]]:
    doc = adr()
    table = doc[doc.index("### 3.5 Migration effort") : doc.index("### 3.6")]
    out: dict[str, tuple[tuple[Decimal, ...], tuple[Decimal, ...]]] = {}
    for line in table.splitlines():
        cells = [c.strip() for c in line.split("|")]
        if len(cells) < 4 or "(M" not in cells[1]:
            continue
        ids: list[str] = []
        for part in re.search(r"\(([^)]*)\)", cells[1]).group(1).split(","):  # type: ignore[union-attr]
            bounds = re.findall(r"M(\d{2})", part)
            lo, hi = int(bounds[0]), int(bounds[-1])
            ids += [f"M{n}" for n in range(lo, hi + 1)]
        effort = tuple(Decimal(x.strip()) for x in cells[2].split(","))
        dual = tuple(Decimal(x.strip()) for x in cells[3].split(","))
        if len(dual) == 1:
            dual = (dual[0], dual[0])
        for move_id in ids:
            out[move_id] = (effort, dual)
    return out


def _load_modified(name: str, change: Callable[[Any], None], tmp_path: Path) -> None:
    root = Path(tempfile.mkdtemp(dir=tmp_path)) / "moves"
    shutil.copytree(MOVES_DIR, root, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    path = root / name
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    load_moves.__wrapped__(root)


# --- the list ------------------------------------------------------------------------------------


def test_all_moves_load() -> None:
    cat = load_moves()
    assert list(cat.moves) == EXPECTED
    assert not {"M30", "M33", "M34"} & set(cat.moves)
    assert re.fullmatch(r"m[0-9a-f]{12}", cat.moves_version)
    for move_id, move in cat.moves.items():
        number = int(move_id[1:])
        expected_kind = "architecture" if number <= 12 else "tune" if number <= 23 else "replatform"
        assert move.kind == expected_kind, move_id


def test_replatform_never_safe_without_answers(tmp_path: Path) -> None:
    cat = load_moves()
    for move in cat.moves.values():
        if move.kind == "replatform":
            assert move.safe_without_answers == "no", move.id
        else:
            assert move.safe_without_answers == SAFE[move.id], move.id
    with pytest.raises(CatalogueError, match="never safe without answers"):
        _load_modified("m24.yaml", lambda d: d.__setitem__("safe_without_answers", "yes"), tmp_path)


def test_pillars_six_in_order(tmp_path: Path) -> None:
    cat = load_moves()
    for move in cat.moves.values():
        assert tuple(p.pillar for p in move.pillars) == PILLARS, move.id
        assert all(p.reason.strip() for p in move.pillars), move.id
    assert [p.score for p in cat.moves["M31"].pillars][4] == "±"
    with pytest.raises(CatalogueError):
        _load_modified("m13.yaml", lambda d: d["pillars"].reverse(), tmp_path)
    with pytest.raises(CatalogueError, match="only allowed for M31"):
        _load_modified("m24.yaml", lambda d: d["pillars"][4].__setitem__("score", "±"), tmp_path)


def test_pillars_match_adr() -> None:
    expected = adr_pillars_and_wa()
    for move in load_moves().moves.values():
        assert [p.score for p in move.pillars] == expected[move.id][0], move.id


def test_wa_ids_known(tmp_path: Path) -> None:
    cat = load_moves()
    expected = adr_pillars_and_wa()
    for move in cat.moves.values():
        assert set(move.wa_bp) <= cat.wa_ids, move.id
        assert move.wa_bp == [DC13.get(w, w) for w in expected[move.id][1]], move.id
        assert all(re.fullmatch(r"[A-Z]{3,4}\d{2}-BP\d{2}", w) for w in move.wa_bp), move.id
    items = [
        item
        for name in ("wa_ids.yaml", "arch_wa_ids.yaml")
        for item in yaml.safe_load((MOVES_DIR / name).read_text(encoding="utf-8"))["ids"]
    ]
    for item in items:
        assert item["url"] == (
            "https://docs.aws.amazon.com/wellarchitected/latest/framework/"
            f"{item['id'].lower()}.html"
        )
        assert item["title"] and item["retrieved"] >= date(2026, 12, 20)
    assert {i["id"] for i in items} == {w for m in cat.moves.values() for w in m.wa_bp}
    with pytest.raises(CatalogueError, match=r"not in wa_ids\.yaml"):
        _load_modified("m13.yaml", lambda d: d["wa_bp"].append("COST99-BP01"), tmp_path)


def test_no_retired_wa_ids(tmp_path: Path) -> None:
    cat = load_moves()
    assert not cat.retired_wa_ids & {w for m in cat.moves.values() for w in m.wa_bp}

    def retire(d: Any) -> None:
        d["ids"] = [i for i in d["ids"] if i["id"] != "COST07-BP01"]
        d["retired"] = ["COST07-BP01"]

    with pytest.raises(CatalogueError, match="retired"):
        _load_modified("wa_ids.yaml", retire, tmp_path)


def test_conflicts_symmetric(tmp_path: Path) -> None:
    cat = load_moves()
    for move in cat.moves.values():
        for other in move.conflicts_with:
            assert move.id in cat.moves[other].conflicts_with, (move.id, other)
    assert "M36" in cat.moves["M35"].conflicts_with
    with pytest.raises(CatalogueError, match="not the reverse"):
        _load_modified(
            "m35.yaml", lambda d: d.__setitem__("conflicts_with", ["M36", "M13"]), tmp_path
        )


def test_effort_matches_adr_table() -> None:
    table = adr_effort()
    cat = load_moves()
    deploy = {i: m for i, m in cat.moves.items() if m.kind != "architecture"}
    assert set(deploy) <= set(table)  # every ADR-024 move has a row
    for move in cat.moves.values():
        if move.kind == "architecture":  # ADR-023 §6 gives no effort; none is invented
            assert move.effort_days is None and move.dual_run_days is None, move.id
            continue
        effort, dual = table[move.id]
        assert move.effort_days == effort, move.id
        assert move.dual_run_days == dual, move.id


def test_detect_predicates_compile(tmp_path: Path) -> None:
    declared = frozenset(fact_specs())
    cat = load_moves()
    for move in cat.moves.values():
        compile_expr(move.detect, declared)
    with pytest.raises(CatalogueError, match="detect"):
        _load_modified(
            "m13.yaml", lambda d: d.__setitem__("detect", "profile.units_h > 1"), tmp_path
        )
    with pytest.raises(CatalogueError, match="allowed"):
        _load_modified(
            "m24.yaml", lambda d: d.__setitem__("detect", "node.platform == 'linux2'"), tmp_path
        )


def _facts(**values: object) -> dict[str, object]:
    return dict(values)


def test_detect_screens_adr_examples() -> None:
    cat = load_moves()
    declared = frozenset(fact_specs())

    def detect(move_id: str, facts: dict[str, object]) -> object:
        return compile_expr(cat.moves[move_id].detect, declared).eval(facts)

    throttled = _facts(
        **{
            "workload.kind": "dynamodb",
            "workload.ddb_mode": "provisioned",
            "workload.provisioned_util_mean": 0.8,
            "profile.ddb_throttled_hour_share": 0.07,
        }
    )
    assert detect("M36", throttled) is True
    assert detect("M35", throttled) is False
    steady_lambda = _facts(
        **{
            "workload.kind": "lambda",
            "profile.busy_share": 0.7,
            "profile.zero_hour_share": 0.0,
            "profile.quiet_hour_share": 0.02,
            "bill.lambda_compute_cost_share": 0.8,
        }
    )
    assert detect("M26", steady_lambda) is True and detect("M27", steady_lambda) is True
    assert detect("M25", steady_lambda) is False
    # A fact we couldn't read leaves the screen unknown, never true.
    assert detect("M22", {}) is UNKNOWN
    assert detect("M31", _facts(**{"workload.kind": "apprunner_svc", "bill.bill_cost": 12.5}))


def test_iac_renders_from_declared_facts_only(tmp_path: Path) -> None:
    declared = frozenset(fact_specs())
    cat = load_moves()
    assert sum(len(m.iac) for m in cat.moves.values()) >= 10
    for move in cat.moves.values():
        for snippet in move.iac:
            fields = iac_fields(snippet.template)
            assert set(fields) <= declared, move.id
            rendered = render_iac(snippet.template, dict.fromkeys(fields, 2))
            assert "{" not in rendered.replace("{{", "") or snippet.format == "terraform"
            if fields:
                assert UNKNOWN_TEXT in render_iac(snippet.template, {})
    assert render_iac("MinSize: {scaling[two_az_floor]}", {"scaling.two_az_floor": 2}) == (
        "MinSize: 2"
    )
    with pytest.raises(CatalogueError, match="undeclared"):
        _load_modified(
            "m18.yaml",
            lambda d: d["iac"][0].__setitem__("template", "MinSize: {profile[units_h]}"),
            tmp_path,
        )
    with pytest.raises(CatalogueError, match="namespace"):
        _load_modified(
            "m18.yaml", lambda d: d["iac"][0].__setitem__("template", "Name: {name}"), tmp_path
        )


MONEY = re.compile(r"\$\s?\d|\bUSD\b|\d+(\.\d+)?\s?%|\bdollars?\b", re.IGNORECASE)


def _strings(node: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(node, str):
        return [(path, node)]
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in _strings(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [s for i, v in enumerate(node) for s in _strings(v, f"{path}[{i}]")]
    return []


def test_no_numeric_saving(tmp_path: Path) -> None:
    cat = load_moves()
    for path in sorted(MOVES_DIR.glob("m*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert not any(re.search(r"price|rate|usd|saving_", k, re.I) for k in raw if k != "saving")
        for where, text in _strings(raw):
            if ".sources[" in where or ".claims[" in where:
                continue  # quotes and claims are AWS's words, shown as such
            assert not MONEY.search(text), (path.name, where, text)
    assert all(m.saving and not MONEY.search(m.saving) for m in cat.moves.values())
    with pytest.raises(CatalogueError):
        _load_modified("m18.yaml", lambda d: d.__setitem__("saving_usd", 120), tmp_path)


def _source_urls(doc: str) -> set[str]:
    return {
        u.rstrip(".,;)")
        for u in re.findall(r"https://[^\s<>`\"]+", doc[doc.index("\n## Sources") :])
    }


def test_sources_short_dated_and_in_adr() -> None:
    """Each move cites only pages its own ADR lists under Sources (ADR-023 for M1-M12)."""
    deploy, arch = _source_urls(adr()), _source_urls(adr_023())
    for move in load_moves().moves.values():
        urls = arch if move.kind == "architecture" else deploy
        assert move.verified_at >= date(2026, 12, 20), move.id
        for s in move.sources:
            assert 0 < len(s.quote.split()) <= 25, (move.id, s.key)
            assert s.retrieved >= date(2026, 12, 20), (move.id, s.key)
            assert str(s.url) in urls, (move.id, str(s.url))


def test_local_state_and_answers_required() -> None:
    cat = load_moves()
    for move_id in ("M17", "M24", "M25"):
        assert {"V-LOCAL-STATE", "answers.replaceable"} <= set(cat.moves[move_id].requires)
    four = {"answers.live", "answers.downtime", "answers.sensitivity", "answers.busiest"}
    for move_id in ("M24", "M25", "M26", "M27", "M28", "M29", "M31"):
        assert four <= set(cat.moves[move_id].requires), move_id
    assert "answers.first_request_delay" in cat.moves["M25"].requires
    assert "V-THREAD-SAFETY" in cat.moves["M27"].requires
    assert "V-MI-14D" in cat.moves["M28"].requires
    assert (
        "V-DDB-SWITCH" in cat.moves["M35"].requires and "V-DDB-SWITCH" in cat.moves["M36"].requires
    )
    assert "template:2.2.0" in cat.moves["M13"].requires


def test_up_to_only_in_claims(tmp_path: Path) -> None:
    m19 = load_moves().moves["M19"]
    assert any("up to 20%" in s.quote for s in m19.sources)
    assert [c.source for c in m19.claims] == ["graviton_claim"]
    with pytest.raises(CatalogueError, match="up to"):
        _load_modified("m19.yaml", lambda d: d.__setitem__("saving", "up to 20% less"), tmp_path)


def test_targets_and_tune_moves() -> None:
    cat = load_moves()
    for move in cat.moves.values():
        if move.kind == "tune":
            assert move.target_options == [], move.id
    assert cat.moves["M31"].target_options == ["ecs_express_mode"]
    assert cat.moves["M25"].target_options == ["lambda_event"]
    assert set(cat.moves["M24"].target_options) == {"ecs_fargate", "ecs_express_mode"}


# --- the architecture moves M1-M12 (ADR-023 §6; 5b-MOVES) -------------------------------------


def test_architecture_moves_gates_in_catalogue() -> None:
    """ADR-023 §6 answer gates as the catalogue states them: M3/M4/M5 are never safe without
    answers, M11/M12 cost more (a negative cost pillar) and need the live and down-time
    answers, and every move that changes network paths says so."""
    cat = load_moves()
    arch = {i: m for i, m in cat.moves.items() if m.kind == "architecture"}
    assert list(arch) == ARCHITECTURE
    for move_id in ("M3", "M4", "M5"):
        assert arch[move_id].safe_without_answers == "no", move_id
    costs_more = {i for i, m in arch.items() if int(m.pillars[4].score) < 0}
    assert costs_more == {"M11", "M12"}
    lowers_reliability = {i for i, m in arch.items() if int(m.pillars[2].score) < 0}
    assert lowers_reliability == {"M7", "M9"}
    for move_id in costs_more | lowers_reliability:
        assert {"answers.live", "answers.downtime"} <= set(arch[move_id].requires), move_id
    assert {i for i, m in arch.items() if m.changes_network} == {
        "M1",
        "M6",
        "M7",
        "M9",
        "M10",
        "M11",
    }
    # M9: "COST06-BP04 Consider using shared resources" (consolidated framework, read 1 Jan 2027),
    # kept with the architecture ids so S5b's moves version stays as it was.
    assert cat.moves["M9"].wa_bp == ["COST06-BP04"]
    assert cat.moves["M3"].conflicts_with == ["M8"] and cat.moves["M7"].conflicts_with == ["M11"]


def test_linked_moves_name_real_analysis_rules() -> None:
    """Controller decision (25 Dec 2026): M2, M3, M6, M8 and M10 take their detection and
    saving from an analysis rule. Each names rules the registry has; no other move does."""
    from cloudoptics.analysis.registry import all_rules

    known = {rule_id for spec in all_rules() for rule_id in spec.rule_ids}
    linked = {i: m.linked_rules for i, m in load_moves().moves.items() if m.linked_rules}
    assert linked == {
        "M2": ["R3_gp2_gp3"],
        "M3": ["R6_graviton"],
        "M6": ["R10_idle_nat"],
        "M8": ["R7_schedule_ec2", "R7_schedule_rds"],
        "M10": ["R2_idle_lb"],
    }
    assert {r for rules in linked.values() for r in rules} <= known
    for move_id in linked:
        assert load_moves().moves[move_id].detect == "arch.rule_open", move_id


@pytest.mark.parametrize(
    "name,change,message",
    [
        ("m13.yaml", lambda d: d.__setitem__("kind", "architecture"), "M1-M12"),
        ("m1.yaml", lambda d: d.__setitem__("kind", "tune"), "M1-M12"),
        ("m13.yaml", lambda d: d.__setitem__("linked_rules", ["R3_gp2_gp3"]), "architecture only"),
        ("m13.yaml", lambda d: d.__setitem__("changes_network", True), "architecture only"),
        ("m12.yaml", lambda d: d.__setitem__("requires", []), "names them"),
    ],
)
def test_architecture_schema_rules(
    name: str, change: Callable[[Any], None], message: str, tmp_path: Path
) -> None:
    with pytest.raises(CatalogueError, match=message):
        _load_modified(name, change, tmp_path)


# --- #233 review I3: the architecture moves never move S5b's versions --------------------------

#: S5b's catalogue versions on main at f0dbcff (#222), worked out from the git blobs as
#: ``version_of`` does. S5b's approvals are tied to them (``deploy.plan.decision_key``), so the
#: architecture moves, their facts and their WA ids must never change them. A deliberate change
#: to an S5b option or move updates these values (and asks S5b's approvals again, as it should).
#: S5b PRICES (26 Dec 2026): ``cross_az_transfer`` priced from the one charged product (T17,
#: DC21; components.yaml) moved the options version from oc9ddf9561df5; moves unchanged.
#: PRICES-2 (31 Dec 2026): each price ref names one SKU per variant (API Gateway cache sizes,
#: Aurora engine and storage, RDS engine and deployment, RDS Proxy, CloudFront by edge
#: location) moved it from o85a3bd551aef; review #262 (the RDS refs' engines, the Aurora
#: ``aurora_mixed`` fact) to its value here; moves unchanged.
MAIN_OPTIONS_VERSION = "o2eb9b435fe0b"
MAIN_MOVES_VERSION = "mbbce0d44b974"


def test_s5b_versions_are_mains() -> None:
    from cloudoptics.costmap.options.catalogue import load_catalogue

    assert load_catalogue().options_version == MAIN_OPTIONS_VERSION
    assert load_moves().moves_version == MAIN_MOVES_VERSION
    assert re.fullmatch(r"a[0-9a-f]{12}", load_moves().arch_version)


def _edited(tmp_path: Path, name: str, change: Callable[[str], str]) -> Path:
    root = Path(tempfile.mkdtemp(dir=tmp_path)) / "moves"
    shutil.copytree(MOVES_DIR, root, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    path = root / name
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "name,change",
    [
        ("m1.yaml", lambda s: s.replace("Watch the NAT gateway's", "Watch the NAT gateway's own")),
        ("m12.yaml", lambda s: s + "# an edit\n"),
        ("m9.yaml", lambda s: s + "# an edit\n"),
        ("arch_facts.yaml", lambda s: s + "# an edit\n"),
        ("arch_wa_ids.yaml", lambda s: s + "# an edit\n"),
    ],
)
def test_editing_an_architecture_move_never_changes_s5bs_versions(
    name: str, change: Callable[[str], str], tmp_path: Path
) -> None:
    from cloudoptics.costmap.options.catalogue import load_catalogue

    before = load_moves.__wrapped__(MOVES_DIR)
    after = load_moves.__wrapped__(_edited(tmp_path, name, change))
    assert after.moves_version == before.moves_version == MAIN_MOVES_VERSION
    assert after.arch_version != before.arch_version
    assert load_catalogue().options_version == MAIN_OPTIONS_VERSION


def test_editing_an_s5b_move_changes_its_version_not_the_architecture_one(tmp_path: Path) -> None:
    before = load_moves.__wrapped__(MOVES_DIR)
    after = load_moves.__wrapped__(_edited(tmp_path, "m13.yaml", lambda s: s + "# an edit\n"))
    assert after.moves_version != before.moves_version
    assert after.arch_version == before.arch_version


def test_architecture_facts_and_wa_ids_live_apart() -> None:
    """The ``arch.*`` facts are declared in moves/arch_facts.yaml only (options/facts.yaml is
    S5b's and hashed into its options version), and the WA ids only M1-M12 cite are in
    arch_wa_ids.yaml."""
    options = yaml.safe_load(
        (MOVES_DIR.parent / "options" / "facts.yaml").read_text(encoding="utf-8")
    )
    assert "arch" not in options["facts"]
    arch = yaml.safe_load((MOVES_DIR / "arch_facts.yaml").read_text(encoding="utf-8"))
    assert list(arch["facts"]) == ["arch"]
    assert {f"arch.{k}" for k in arch["facts"]["arch"]} == {
        k for k in fact_specs() if k.startswith("arch.")
    }
    cat = load_moves()
    s5b = yaml.safe_load((MOVES_DIR / "wa_ids.yaml").read_text(encoding="utf-8"))
    own = yaml.safe_load((MOVES_DIR / "arch_wa_ids.yaml").read_text(encoding="utf-8"))
    s5b_ids = {i["id"] for i in s5b["ids"]}
    own_ids = {i["id"] for i in own["ids"]}
    assert not s5b_ids & own_ids and len(own_ids) == 6  # COST06-BP04 came with M9 (A2)
    cited = {i: set(m.wa_bp) for i, m in cat.moves.items()}
    assert (
        own_ids
        == {w for i, ws in cited.items() for w in ws if cat.moves[i].kind == "architecture"}
        - s5b_ids
    )
    s5b_cited = {w for i, ws in cited.items() for w in ws if cat.moves[i].kind != "architecture"}
    assert not own_ids & s5b_cited


def test_an_s5b_move_cannot_cite_an_architecture_wa_id(tmp_path: Path) -> None:
    with pytest.raises(CatalogueError, match=r"not in wa_ids\.yaml"):
        _load_modified("m13.yaml", lambda d: d["wa_bp"].append("REL10-BP01"), tmp_path)


def test_m10_and_m4_cite_what_their_detection_reads() -> None:
    """#233 review minor 9: M10 cites R2's own test (no healthy targets) and gives Trusted
    Advisor's idle check as Classic-only context; M4's ElastiCache source is the supported node
    types page, not data tiering."""
    moves = load_moves().moves
    m10 = {s.key: s for s in moves["M10"].sources}
    assert "only to the healthy targets" in m10["healthy_targets"].quote
    assert "Classic Load Balancer" in m10["ta_classic_only"].quote
    m4 = {str(s.url) for s in moves["M4"].sources}
    assert (
        "https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheNodes.SupportedTypes.html"
        in m4
    )
    assert not any("R6gd" in s.quote for s in moves["M4"].sources)
