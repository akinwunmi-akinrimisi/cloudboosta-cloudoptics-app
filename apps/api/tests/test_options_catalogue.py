"""The deployment-option catalogue, vetoes and the "known, not assessed" list (ADR-024 §3, §6.3;
plan Task 10, S42). Also run daily by the ``catalogue.freshness`` job (Task 11), which calls
``stale_entries`` the same way ``test_every_entry_loads_and_is_fresh`` does.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from cloudoptics.costmap.options import catalogue as cat_mod
from cloudoptics.costmap.options.catalogue import (
    OPTIONS_DIR,
    CatalogueError,
    evaluate_veto,
    load_catalogue,
    stale_entries,
)
from cloudoptics.costmap.options.expr import fact_specs
from cloudoptics.costmap.options.schema import Veto

REPO = Path(__file__).resolve().parents[3]
ADR = REPO / "docs" / "adr" / "024-aws-deployment-model-recommendations.md"
DEPLOY_DIR = OPTIONS_DIR.parent / "deploy"

# ADR-024 §3.3, one entry per row, plus the components priced inside alternatives.
SECTION_3_3 = {
    "ec2_on_demand", "ecs_ec2", "ecs_fargate", "ecs_express_mode", "ecs_managed_instances",
    "eks_control_plane", "eks_ec2_nodes", "lambda_event", "lambda_managed_instances",
    "app_runner", "alb", "nlb", "apigw_rest", "apigw_http", "lambda_function_url",
    "cloudfront_payg", "s3_cloudfront", "rds_instance", "aurora_provisioned",
    "aurora_serverless", "rds_proxy", "dynamodb_on_demand", "dynamodb_provisioned",
}  # fmt: skip
COMPONENTS = {"nat_gateway", "vpc_endpoint", "public_ipv4", "cross_az_transfer"}
# ADR-024 §3.4 rows (Known, not assessed in S5b).
SECTION_3_4 = {
    "lambda_web_functions", "lambda_microvms", "cloudfront_flat_rate", "fargate_spot",
    "ec2_burstable_t", "eks_fargate", "eks_auto_mode", "aurora_dsql",
    "aurora_provisioned_to_serverless", "aurora_serverless_to_provisioned",
    "elasticache_memorydb", "apigw_websocket", "amplify_hosting", "lightsail",
    "batch_beanstalk", "step_functions", "sqs_sns_eventbridge",
}  # fmt: skip


def test_every_entry_loads_and_is_fresh() -> None:
    cat = load_catalogue()
    assert set(cat.options) == SECTION_3_3 | COMPONENTS | {"cloudwatch_getmetricdata"}
    assert stale_entries(cat, date.today()) == []
    # Freshness is checked per entry, and names the entry.
    entry = cat.options["ecs_fargate"]
    assert stale_entries(cat, entry.verified_at.replace(year=entry.verified_at.year + 1)) != []
    assert "ecs_fargate" in stale_entries(cat, date(2099, 1, 1))


def test_versions_are_stable_and_prefixed() -> None:
    cat = load_catalogue()
    assert re.fullmatch(r"o[0-9a-f]{12}", cat.options_version)
    assert re.fullmatch(r"v[0-9a-f]{12}", cat.vetoes_version)
    # Line endings do not change the version (a Windows checkout reads CRLF).
    assert cat_mod.version_of("o", [b"a: 1\r\nb: 2\r\n"]) == cat_mod.version_of(
        "o", [b"a: 1\nb: 2\n"]
    )


PRICE_KEY = re.compile(r"price|rate|usd", re.IGNORECASE)


def _keys(node: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            found.append(f"{path}.{k}")
            found += _keys(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found += _keys(v, f"{path}[{i}]")
    return found


def _raw_files() -> dict[str, Any]:
    return {
        p.name: yaml.safe_load(p.read_text(encoding="utf-8"))
        for p in sorted(OPTIONS_DIR.glob("*.yaml"))
    }


def test_no_numeric_price_anywhere() -> None:
    for name, raw in _raw_files().items():
        for key in _keys(raw):
            last = key.rsplit(".", 1)[-1].split("[")[0]
            if last in ("price_ref", "unpriced") or name == "facts.yaml":
                continue
            assert not PRICE_KEY.search(last), f"{name}: {key}"
    # The loader rejects one too.
    with pytest.raises(CatalogueError, match="price"):
        cat_mod.check_no_price_keys({"cost": [{"driver": "x", "price_usd": 0.1}]}, "x.yaml")
    # And the schema has no numeric price field.
    from cloudoptics.costmap.options import schema

    for model in (schema.Option, schema.CostTerm, schema.PriceRef, schema.Veto):
        for field in model.model_fields:
            assert field in ("price_ref", "unpriced") or not PRICE_KEY.search(field), (model, field)


def test_factor_appears_in_a_quote() -> None:
    cat = load_catalogue()
    lmi = cat.options["lambda_managed_instances"]
    factors = {t.factor for t in lmi.cost}
    assert Decimal("0.15") in factors and Decimal("0.0975") in factors
    for option in cat.options.values():
        for term in option.cost:
            if term.factor != 1:
                assert cat_mod.factor_in_quotes(term.factor, option.sources), (option.id, term)
    assert cat_mod.factor_in_quotes(Decimal("0.15"), lmi.sources)
    assert not cat_mod.factor_in_quotes(Decimal("0.2"), lmi.sources)


def test_closed_option_names_successor() -> None:
    cat = load_catalogue()
    app_runner = cat.options["app_runner"]
    assert app_runner.status == "closed_to_new_customers"
    assert app_runner.successor == "ecs_express_mode"
    assert app_runner.existing_customers
    assert "target" not in app_runner.role
    for option in cat.options.values():
        if option.status == "closed_to_new_customers":
            assert option.successor in cat.options and option.existing_customers


def test_unpriced_never_target() -> None:
    cat = load_catalogue()
    for option in cat.options.values():
        if any(t.unpriced for t in option.cost):
            assert "target" not in option.role, option.id
    with pytest.raises(CatalogueError, match="target"):
        _load_modified("app_runner.yaml", lambda d: d.__setitem__("role", ["present", "target"]))


def test_vetoes_declared_with_on_unknown() -> None:
    cat = load_catalogue()
    facts = fact_specs()
    for option in cat.options.values():
        for limit in option.limits:
            veto = cat.vetoes[limit.veto]
            assert limit.on_unknown == veto.on_unknown, (option.id, limit.veto)
            assert option.id in veto.applies_to, (option.id, limit.veto)
    for veto in cat.vetoes.values():
        assert veto.on_unknown in ("block", "caveat")
        assert veto.sources, veto.id
        assert set(veto.applies_to) <= set(cat.options), veto.id
    # Every name in every predicate is declared (the loader compiles them all).
    for option in cat.options.values():
        assert set(option.required_facts) <= set(facts), option.id
    with pytest.raises(CatalogueError, match="V-NOPE"):
        _load_modified(
            "ecs_fargate.yaml",
            lambda d: d["limits"].append(
                {"veto": "V-NOPE", "when": "k > 1", "on_unknown": "block"}
            ),
        )
    with pytest.raises(CatalogueError, match="undeclared"):
        _load_modified(
            "ecs_fargate.yaml",
            lambda d: d["confidence_rules"].append({"cap": "low", "when": "profile.nope > 1"}),
        )


def test_string_literals_are_allowed_values() -> None:
    with pytest.raises(CatalogueError, match="Linux"):
        _load_modified(
            "ecs_fargate.yaml",
            lambda d: d["confidence_rules"].append(
                {"cap": "low", "when": "node.platform == 'Linux'"}
            ),
        )


def test_lambda_timeout_vetoes_pinned() -> None:
    cat = load_catalogue()
    timeout = cat.vetoes["V-LAMBDA-TIMEOUT"].when
    assert "> 1800" in timeout and "900" not in timeout
    lmi = cat.vetoes["V-LAMBDA-TIMEOUT-LMI"].when
    assert "> 1800" in lmi and "> 5400" in lmi
    whens = [v.when for v in cat.vetoes.values()]
    whens += [lim.when for o in cat.options.values() for lim in o.limits]
    whens += [c.when for o in cat.options.values() for c in o.confidence_rules]
    assert not any(re.search(r"\b900\b", w) for w in whens)
    for folder in (OPTIONS_DIR, DEPLOY_DIR):
        for path in folder.rglob("*") if folder.exists() else []:
            if path.suffix in (".py", ".yaml"):
                assert "15 min" not in path.read_text(encoding="utf-8"), path
    # The quotas page, not the stale decision guide (judge row 47).
    lambda_event = cat.options["lambda_event"]
    assert any("1,800 seconds" in s.quote for s in lambda_event.sources)
    assert evaluate_veto(cat.vetoes["V-LAMBDA-TIMEOUT"], {"profile.latency_max_s": 1000}) == (
        "clear"
    )
    assert evaluate_veto(cat.vetoes["V-LAMBDA-TIMEOUT"], {"profile.latency_max_s": 1801}) == (
        "blocked"
    )
    lmi_veto = cat.vetoes["V-LAMBDA-TIMEOUT-LMI"]
    sync = {"workload.invocation": "sync", "profile.latency_max_s": 2000}
    assert evaluate_veto(lmi_veto, sync) == "blocked"
    esm = {"workload.invocation": "esm", "profile.latency_max_s": 2000}
    assert evaluate_veto(lmi_veto, esm) == "clear"
    assert evaluate_veto(lmi_veto, {**esm, "profile.latency_max_s": 5401}) == "blocked"
    assert evaluate_veto(lmi_veto, {"profile.latency_max_s": 2000}) == "unknown_block"


def _adr_source_urls() -> set[str]:
    text = ADR.read_text(encoding="utf-8")
    sources = text[text.index("\n## Sources") :]
    return {u.rstrip(".,;)") for u in re.findall(r"https://[^\s<>`\"]+", sources)}


def test_sources_in_adr_or_plan() -> None:
    urls = _adr_source_urls()
    cat = load_catalogue()
    used: list[tuple[str, str]] = []
    for option in cat.options.values():
        used += [(option.id, str(s.url)) for s in option.sources]
    for veto in cat.vetoes.values():
        used += [(veto.id, str(s.url)) for s in veto.sources]
    used += [(k.id, str(k.source.url)) for k in cat.known.values()]
    missing = sorted({(who, url) for who, url in used if url not in urls})
    assert missing == [], missing


def test_quotes_are_short_and_dated() -> None:
    cat = load_catalogue()
    sources = [s for o in cat.options.values() for s in o.sources]
    sources += [s for v in cat.vetoes.values() for s in v.sources]
    sources += [k.source for k in cat.known.values()]
    for s in sources:
        assert 0 < len(s.quote.split()) <= 25, s
        assert s.retrieved >= date(2026, 12, 20), s
    with pytest.raises(CatalogueError):
        _load_modified(
            "ecs_fargate.yaml", lambda d: d["sources"][0].__setitem__("quote", "word " * 26)
        )


def test_every_source_key_resolves() -> None:
    with pytest.raises(CatalogueError, match="no_such_source"):
        _load_modified(
            "ecs_fargate.yaml",
            lambda d: d["fits"].append({"text": "x", "source": "no_such_source"}),
        )


def test_known_list_has_reasons() -> None:
    cat = load_catalogue()
    assert set(cat.known) == SECTION_3_4
    for k in cat.known.values():
        assert len(k.why_not) > 20, k.id
        assert k.id not in cat.options


UP_TO = re.compile(r"up to \d+(\.\d+)?\s?%", re.IGNORECASE)


def test_up_to_only_in_claims() -> None:
    for name, raw in _raw_files().items():
        for path, text in _strings(raw):
            if ".claims" in path or ".sources[" in path:
                continue
            assert not UP_TO.search(text), f"{name}{path}: {text}"
    # A quote may carry the figure only when nothing but a claim cites it.
    for option in load_catalogue().options.values():
        claim_keys = {c.source for c in option.claims}
        for source in option.sources:
            if UP_TO.search(source.quote):
                assert source.key in claim_keys, (option.id, source.key)
    # And claims exist where the research found an "up to" figure, so it is kept as text only.
    cat = load_catalogue()
    assert any(UP_TO.search(c.text) for c in cat.options["aurora_provisioned"].claims)
    with pytest.raises(CatalogueError, match="up to"):
        _load_modified(
            "ecs_fargate.yaml",
            lambda d: d["fits"].append({"text": "saves up to 70%", "source": "fargate_pricing"}),
        )


def _strings(node: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(node, str):
        return [(path, node)]
    if isinstance(node, dict):
        return [x for k, v in node.items() for x in _strings(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [x for i, v in enumerate(node) for x in _strings(v, f"{path}[{i}]")]
    return []


def test_evaluate_veto_three_valued() -> None:
    cat = load_catalogue()
    gpu = cat.vetoes["V-GPU"]  # block
    assert gpu.on_unknown == "block"
    assert evaluate_veto(gpu, {"node.gpu_family": "g5"}) == "blocked"
    assert evaluate_veto(gpu, {"node.gpu_family": ""}) == "clear"
    assert evaluate_veto(gpu, {}) == "unknown_block"
    size = cat.vetoes["V-FARGATE-SIZE"]  # caveat
    assert size.on_unknown == "caveat"
    assert evaluate_veto(size, {}) == "caveat"
    assert evaluate_veto(size, {"workload.unit_vcpu": 64, "workload.unit_memory_gib": 8}) == (
        "blocked"
    )
    assert evaluate_veto(size, {"workload.unit_vcpu": 2, "workload.unit_memory_gib": 4}) == (
        "clear"
    )
    # V-LOCAL-STATE: Q-A5 unanswered hides M17, M24, M25 (ADR §6.4).
    local = cat.vetoes["V-LOCAL-STATE"]
    assert evaluate_veto(local, {"node.nonroot_volumes": 0, "node.single_instance": False}) == (
        "unknown_block"
    )
    ok = {
        "workload.kind": "asg",
        "answers.replaceable": "yes",
        "node.nonroot_volumes": 0,
        "node.single_instance": False,
    }
    assert evaluate_veto(local, ok) == "clear"
    assert evaluate_veto(local, {**ok, "answers.replaceable": "dont_know"}) == "blocked"
    # #174 review I5: an unread source kind is never exempt, so "don't know" still blocks.
    unread = {k: v for k, v in ok.items() if k != "workload.kind"}
    assert evaluate_veto(local, {**unread, "answers.replaceable": "dont_know"}) == "unknown_block"
    # V-THREAD-SAFETY is always unknown, so always a caveat.
    assert evaluate_veto(cat.vetoes["V-THREAD-SAFETY"], {}) == "caveat"
    # A veto built by hand follows the same rules.
    v = Veto.model_validate(
        {
            "id": "V-T",
            "applies_to": ["ecs_fargate"],
            "when": "k > 2",
            "on_unknown": "caveat",
            "reason": "test",
            "before_you_move": None,
            "unknown_reason": "We couldn't see k.",
            "unknown_before_you_move": "Check k before you move.",
            "sources": [],
        }
    )
    assert evaluate_veto(v, {"k": 3}) == "blocked"


def test_price_ref_filters_marked_for_t17() -> None:
    # Filter values are the research's reading until the owner pins them with GetAttributeValues.
    for path in sorted(OPTIONS_DIR.glob("*.yaml")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "filters:" in line and "{}" not in line.split("filters:", 1)[1][:4]:
                assert "# T17" in line, f"{path.name}:{n}"


def test_schema_forbids_extra_fields_and_is_frozen() -> None:
    with pytest.raises(CatalogueError, match="extra"):
        _load_modified("ecs_fargate.yaml", lambda d: d.__setitem__("surprise", 1))
    option = load_catalogue().options["ecs_fargate"]
    with pytest.raises(Exception):  # noqa: B017 - pydantic frozen error type
        option.title = "x"  # type: ignore[misc]


def test_ops_burden_is_display_only() -> None:
    # ADR §3.3: our own assessment; it never enters a predicate or a cost term.
    assert "ops_burden" not in str(sorted(fact_specs()))
    levels = {o.id: o.ops_burden.level for o in load_catalogue().options.values() if o.ops_burden}
    assert levels["ecs_fargate"] == "low" and levels["eks_ec2_nodes"] == "high"


def test_migration_effort_matches_adr_section_3_5() -> None:
    cat = load_catalogue()
    fargate = {m.from_: m for m in cat.options["ecs_fargate"].migration}
    assert fargate["asg"].effort_days == (5, 10, 20)
    assert fargate["asg"].dual_run_days == (2, 7)
    assert fargate["lambda"].effort_days == (3, 5, 10)
    lam = {m.from_: m for m in cat.options["lambda_event"].migration}
    assert lam["asg"].effort_days == (10, 15, 30) and lam["asg"].dual_run_days == (3, 14)
    express = {m.from_: m for m in cat.options["ecs_express_mode"].migration}
    assert express["apprunner_svc"].effort_days == (2, 3, 5)
    for option in cat.options.values():
        for m in option.migration:
            lo, mode, hi = m.effort_days
            assert lo <= mode <= hi and m.basis == "estimate"


# --- helpers -------------------------------------------------------------------------------


def _load_modified(file: str, change: Any) -> None:
    """Load the catalogue from a temporary copy with one file changed (must raise)."""
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "options"
        shutil.copytree(OPTIONS_DIR, root, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
        data = yaml.safe_load((root / file).read_text(encoding="utf-8"))
        change(data)
        (root / file).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        cat_mod.load_catalogue.cache_clear()
        try:
            cat_mod.load_catalogue(root)
        finally:
            cat_mod.load_catalogue.cache_clear()


# --- review #168 M3: a veto answers true, false or unknown, nothing else ------------------------


def _veto_with_when(name: str, when: str) -> Any:
    def change(d: Any) -> None:
        next(v for v in d["vetoes"] if v["id"] == name)["when"] = when

    return change


def test_veto_result_must_be_bool_or_unknown() -> None:
    gpu = load_catalogue().vetoes["V-GPU"]
    assert gpu.when == "node.gpu_family != ''"
    # A str or number at the top level is a load error, not a truthiness guess.
    for when in ("node.gpu_family", "profile.latency_max_s", "profile.latency_max_s + 1", "'x'"):
        with pytest.raises(CatalogueError, match="true, false or unknown"):
            _load_modified("vetoes.yaml", _veto_with_when("V-GPU", when))
    with pytest.raises(CatalogueError, match="true, false or unknown"):
        _load_modified(
            "lambda_event.yaml",
            lambda d: next(x for x in d["limits"] if x["veto"] == "V-GPU").__setitem__(
                "when", "node.gpu_family"
            ),
        )
    # And at run time, should a non-bool ever reach evaluate_veto.
    bad = gpu.model_copy(update={"when": "profile.latency_max_s"})
    with pytest.raises(CatalogueError, match="true, false or unknown"):
        evaluate_veto(bad, {"profile.latency_max_s": 3})
    assert evaluate_veto(gpu, {"node.gpu_family": "g5"}) == "blocked"


# --- review #168 I3: one threshold per option, held in vetoes.yaml -----------------------------


def test_option_veto_rule_matches_the_shared_list() -> None:
    cat = load_catalogue()
    timeout = cat.vetoes["V-APIGW-TIMEOUT"]
    # X20 (#174 review I1): only an edge-optimized REST API's 29 s is a hard limit.
    assert timeout.rule_for("apigw_rest") == (
        "node.apigw_endpoint_type == 'edge' and profile.latency_max_s > 29"
    )
    assert timeout.rule_for("apigw_http") == "profile.latency_max_s > 30"
    # Every option row is a checked copy of its rule in vetoes.yaml.
    for option in cat.options.values():
        for limit in option.limits:
            assert limit.when == cat.vetoes[limit.veto].rule_for(option.id), (option.id, limit.veto)
    # A REST API whose slowest request takes 29.5 s is vetoed; an HTTP API is not.
    slow = {"profile.latency_max_s": 29.5, "node.apigw_endpoint_type": "edge"}
    assert evaluate_veto(timeout, slow, option_id="apigw_rest") == "blocked"
    assert evaluate_veto(timeout, slow, option_id="apigw_http") == "clear"
    raisable = cat.vetoes["V-APIGW-REST-TIMEOUT"]
    regional = {**slow, "node.apigw_endpoint_type": "regional"}
    assert evaluate_veto(timeout, regional, option_id="apigw_rest") == "clear"
    assert evaluate_veto(raisable, regional, option_id="apigw_rest") == "caveat"
    rest = {s.key: s for s in raisable.sources}["rest_timeout_range"]
    assert "29 seconds" in rest.quote and rest.retrieved >= date(2026, 12, 21)
    # The loader rejects an option row that disagrees with vetoes.yaml.
    with pytest.raises(CatalogueError, match=r"differs from vetoes\.yaml"):
        _load_modified(
            "apigw_rest.yaml",
            lambda d: next(x for x in d["limits"] if x["veto"] == "V-APIGW-TIMEOUT").__setitem__(
                "when", "profile.latency_max_s > 30"
            ),
        )
    with pytest.raises(CatalogueError, match="not in applies_to"):
        _load_modified(
            "vetoes.yaml",
            lambda d: next(v for v in d["vetoes"] if v["id"] == "V-APIGW-TIMEOUT")[
                "when_by_option"
            ].__setitem__("alb", "profile.latency_max_s > 1"),
        )


# --- review #168 M8: no dollar figures in our own words ---------------------------------------

DOLLAR = re.compile(r"\$\s?\d")


def _texts(node: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(node, str):
        return [(path, node)]
    if isinstance(node, dict):
        return [t for k, v in node.items() for t in _texts(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [t for i, v in enumerate(node) for t in _texts(v, f"{path}[{i}]")]
    return []


def test_no_dollar_figures_outside_quotes() -> None:
    """Notes, reasons, claims and every other free text are ours: no "$<digits>" in them, since
    any figure we write goes stale and is not a rate-card price. Source quotes are exempt: they
    are AWS's words, shown in quotation marks with their date, and factors are checked against
    them (S42)."""
    for path in sorted(OPTIONS_DIR.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        for where, text in _texts(raw):
            if where.endswith(".quote"):
                continue
            assert not DOLLAR.search(text), (path.name, where, text)
    with pytest.raises(CatalogueError, match="dollar figure"):
        _load_modified(
            "alb.yaml", lambda d: d["idle_cost"].__setitem__("note", "about $16 a month idle")
        )


def test_caveat_veto_needs_its_unknown_words() -> None:
    """#174 review round 2, finding 1: a caveat on unread facts has its own words."""
    for field in ("unknown_reason", "unknown_before_you_move"):
        with pytest.raises(CatalogueError, match="unknown"):
            _load_modified(
                "vetoes.yaml",
                lambda d, f=field: next(v for v in d["vetoes"] if v["id"] == "V-PAYLOAD").pop(f),
            )


def test_before_you_move_by_option_names_only_applicable_options() -> None:
    """#174 review round 2, 7: a per-option "before you move" line must name an option the veto
    applies to."""
    v = load_catalogue().vetoes["V-APIGW-TIMEOUT"]
    assert set(v.before_you_move_by_option) == {"apigw_rest"}
    with pytest.raises(ValueError, match="before_you_move_by_option"):
        v.model_validate({**v.model_dump(), "before_you_move_by_option": {"lambda_event": "x"}})


def test_local_state_cites_fargate_ephemeral_storage() -> None:
    """#174 review round 2, 10: Fargate tasks do have a disk (20 to 200 GiB of ephemeral
    storage), exempt because it ends with the task, not because there is none."""
    v = load_catalogue().vetoes["V-LOCAL-STATE"]
    keys = {src.key for src in v.sources}
    assert {"fargate_storage", "ecs_bind_mounts"} <= keys


def test_by_variant_names_every_variant_and_only_those() -> None:
    """A per-variant price ref lists exactly the option's variants (review 22 Dec 2026): a
    variant with no filters would price nothing, an unknown one is a typo."""

    def drop_arm(d: dict[str, Any]) -> None:
        del d["cost"][0]["price_ref"]["by_variant"]["arm64"]

    def typo(d: dict[str, Any]) -> None:
        bv = d["cost"][0]["price_ref"]["by_variant"]
        bv["aarch64"] = bv.pop("arm64")

    def with_placeholder(d: dict[str, Any]) -> None:
        d["cost"][0]["price_ref"]["filters"] = {"cpuArchitecture": "$variant"}

    for change in (drop_arm, typo, with_placeholder):
        with pytest.raises(CatalogueError, match="by_variant"):
            _load_modified("lambda_event.yaml", change)
