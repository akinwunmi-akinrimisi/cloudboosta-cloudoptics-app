"""One version per rule, set in one place, and a rule fix bumps it (RULE-FIX-VERIFY).

Verification tells a rule fix from the customer's by the version stored on each row
(``test_rule_changes.py``). That works only if (1) the row's version is the registry's, with
no second copy at the emit site to drift, and (2) a change to what a rule finds comes with a
new version. (2) is the digest guard: ``rule_digests.json`` holds, per rule, its version and
a digest of the code that decides what it finds (``rule_digests.py``); a changed digest under
the same version fails with "bump the rule version". The shared engine path has its own entry,
versioned by ``ENGINE_VERSION`` (review of #269, round 1: S2), and R8's covers the savings it
nets (S3).
"""

import ast
import dataclasses
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
import rule_digests

import cloudoptics
from cloudoptics.analysis import engine, registry, rules

SRC = Path(cloudoptics.__file__).parent
RULE_ID = re.compile(r"^(R\d+[a-z]?|GCP\d+|AZ\d+|DO\d+)_[a-z0-9_]+$")


def _candidate_calls() -> list[tuple[Path, ast.Module, ast.Call]]:
    """Every ``Candidate(...)`` of ``analysis.rules`` in the source (other packages have
    classes of the same name)."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text("utf-8"))
        imported = path == Path(rules.__file__) or any(
            isinstance(n, ast.ImportFrom)
            and n.module == "cloudoptics.analysis.rules"
            and any(a.name == "Candidate" for a in n.names)
            for n in ast.walk(tree)
        )
        if not imported:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Candidate":
                found.append((path, tree, node))
    return found


def test_every_rule_id_the_engine_can_emit_is_in_the_registry_and_no_emit_sets_a_version() -> None:
    """The version lives in the registry only (``RuleSpec.version``); the engine stamps it on
    each stored row (``engine.store``), so an emit site has no version of its own to drift.
    Every rule ID a candidate can carry is registered: a literal, a module constant (R8), or,
    for a rule ID chosen at run time (R6's two variants), every rule ID the module names."""
    versions = registry.rule_versions()
    assert "rule_version" not in {f.name for f in dataclasses.fields(rules.Candidate)}
    calls = _candidate_calls()
    assert len(calls) >= 30  # every provider's rules, R8 included
    emitted: set[str] = set()
    for path, tree, call in calls:
        where = f"{path.relative_to(SRC)}:{call.lineno}"
        keywords = {k.arg: k.value for k in call.keywords}
        assert "rule_version" not in keywords, f"{where} sets its own rule version"
        value = keywords["rule_id"]
        if isinstance(value, ast.Constant):
            emitted.add(value.value)
            continue
        assert isinstance(value, ast.Name), where
        module_constants = {
            t.id: n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        imported = {a.asname or a.name for n in tree.body if isinstance(n, ast.ImportFrom)
                    for a in n.names}  # fmt: skip
        if value.id in module_constants:
            emitted.add(module_constants[value.id])
        elif value.id in imported:
            emitted.add(getattr(_module_of(path), value.id))
        else:
            named = {
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and RULE_ID.match(n.value)
            }
            assert named, where
            emitted |= named
    assert {"R1_unattached_ebs", "R6_graviton", "R8_savings_plan", "AZ5_underused_vm",
            "GCP7_rightsize_cloudsql", "DO5_idle_load_balancer"} <= emitted  # fmt: skip
    assert emitted <= set(versions), sorted(emitted - set(versions))


def _module_of(path: Path) -> object:
    import importlib

    name = ".".join(("cloudoptics", *path.relative_to(SRC).with_suffix("").parts))
    return importlib.import_module(name)


def _candidate(rule_id: str) -> rules.Candidate:
    now = datetime(2026, 12, 31, tzinfo=UTC)
    resource = rules.Resource(
        id=uuid.uuid4(), account_id="111122223333", region_id="eu-west-1",
        resource_type="ebs_volume", resource_id="vol-1", name=None, state="available",
        config={}, tags={}, state_since=now, first_seen_at=now,
    )  # fmt: skip
    return rules.Candidate(
        rule_id=rule_id, type="delete_unattached_volume", resource=resource, title="t",
        current_config={}, recommended_config={}, cost_now=10.0, cost_after=0.0,
        basis="list_price", effort="S", reversibility="with_snapshot", confidence="high",
        risk_factors=[], evidence=[], fix={},
    )  # fmt: skip


def test_the_engine_stamps_the_registry_version_and_refuses_an_unknown_rule() -> None:
    """The stored row carries the registry's version; a rule ID the registry does not know
    has no version, so the run fails rather than store a row nothing can verify."""
    row = engine._row(engine.score(_candidate("R10_idle_nat")), 1)
    assert row["rule_version"] == registry.rule_versions()["R10_idle_nat"] == 3
    row = engine._row(engine.score(_candidate("R1_unattached_ebs")), 1, {"R1_unattached_ebs": 7})
    assert row["rule_version"] == 7
    with pytest.raises(engine.UnregisteredRuleError, match="R9_retired"):
        engine._row(engine.score(_candidate("R9_retired")), 1)


def test_rule_versions_come_from_the_registry() -> None:
    versions = registry.rule_versions()
    assert versions["R10_idle_nat"] == registry.spec_for("R10_idle_nat").version  # type: ignore[union-attr]
    assert versions["R6_graviton"] == versions["R6_newer_generation"]
    every = {r for s in registry.all_rules() for r in s.rule_ids}
    assert set(versions) == every


# The guard.


def test_a_rule_whose_logic_changed_has_a_new_version() -> None:
    """CI guard: each rule's digest and version against ``rule_digests.json``. A changed
    digest under the same version means a fix without a bump: open recommendations the
    changed rule stops finding would be credited as the customer's fix."""
    problems = rule_digests.problems(rule_digests.recorded(), rule_digests.current())
    assert not problems, "\n".join(problems)


def test_the_guard_says_bump_the_rule_version() -> None:
    entry = {"function": "m:f", "version": 2, "digest": "a"}
    recorded = {"R1_x": entry}
    assert rule_digests.problems(recorded, {"R1_x": {**entry}}) == []
    [same] = rule_digests.problems(recorded, {"R1_x": {**entry, "digest": "b"}})
    assert "R1_x" in same and "bump the rule version" in same
    [bumped] = rule_digests.problems(recorded, {"R1_x": {**entry, "version": 3, "digest": "b"}})
    assert "--write" in bumped and "bump" not in bumped
    [only_version] = rule_digests.problems(recorded, {"R1_x": {**entry, "version": 3}})
    assert "--write" in only_version
    [lower] = rule_digests.problems(recorded, {"R1_x": {**entry, "version": 1, "digest": "b"}})
    assert "lower" in lower
    [new] = rule_digests.problems({}, {"R1_x": entry})
    assert "not in rule_digests.json" in new
    [gone] = rule_digests.problems(recorded, {})
    assert "no longer registered" in gone


def test_the_digest_follows_what_decides_a_finding_not_its_words() -> None:
    """Comments, docstrings, layout, annotations, the fields of the emitted candidate (title,
    fix, console steps, evidence) and the locals only they read do not change the digest; a
    threshold, a filter, the rule ID or a helper a decision calls does."""
    base = '''
def rule(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """Finds idle things."""
    for r in resources:
        if r.state != "available" or age(r) < 7:  # a week
            continue
        steps = [cli(r)]
        for t in tables(r):
            steps.append(route_cli(t))
        cost, basis = price(r)
        if cost <= 0:
            continue
        yield Candidate(rule_id="R1_x", resource=r, title=f"Delete {r.name}",
                        fix={"steps": steps}, basis=basis)
'''
    same = base.replace('"""Finds idle things."""', '"""Other words."""').replace(
        "# a week", "").replace('f"Delete {r.name}"', 'f"Remove {r.name}"').replace(
        "[cli(r)]", "[other_cli(r), more(r)]").replace(
        "ctx: Context, resources: list[Resource]", "ctx, resources")  # fmt: skip
    norm = rule_digests.normalise
    assert norm(same) == norm(base)
    assert norm(base.replace("< 7", "< 14")) != norm(base)
    assert norm(base.replace('"available"', '"in-use"')) != norm(base)
    assert norm(base.replace("cost <= 0", "cost < 0")) != norm(base)
    assert norm(base.replace('rule_id="R1_x"', 'rule_id="R1_y"')) != norm(base)
    # The resource keys the stored row: another one is another row.
    assert norm(base.replace("resource=r,", "resource=virtual(r),")) != norm(base)
    # Names a decision reads are followed; those only the emitted fields read are not.
    assert rule_digests.referenced(base) >= {"age", "price", "Candidate"}
    assert not {"cli", "tables", "route_cli"} & rule_digests.referenced(base)


def test_the_digest_reaches_helpers_settings_and_inputs() -> None:
    """R1's digest covers ``volume_month_cost`` (a volume costing nothing is not flagged), R4's
    the tenant's idle thresholds, and the bill rules the loader that picks their lines."""
    reach = rule_digests.reach
    assert "cloudoptics.analysis.rules:volume_month_cost" in reach("R1_unattached_ebs")
    assert "cloudoptics.analysis.settings:RuleSettings.idle_cpu_percent" in reach("R4_idle_ec2")
    assert "cloudoptics.analysis.billing:load_billing" in reach("R10_idle_nat")
    assert "cloudoptics.analysis.billing:_Billed.add" in reach("R10_idle_nat")
    assert "cloudoptics.analysis.rules:_cli" not in reach("R1_unattached_ebs")


def test_the_guard_covers_the_engine_path() -> None:
    """Review of #269, round 1: S2. The path every finding goes through (the resources read,
    those the workspace ignores, the rules it runs, the fingerprint that keys a row, the upsert
    and which row is primary) has its own digest, recorded with ``ENGINE_VERSION``. Not in it:
    the rules (each has its own), verification, and the loaders the rules' digests cover."""
    reached = rule_digests.reach(rule_digests.ENGINE)
    for key in (
        "cloudoptics.analysis.engine:_load",
        "cloudoptics.analysis.engine:evaluate",
        "cloudoptics.analysis.engine:Scored.fingerprint",
        "cloudoptics.analysis.engine:score",
        "cloudoptics.analysis.engine:store",
        "cloudoptics.analysis.engine:UPSERT",
        "cloudoptics.analysis.settings:RuleSettings.ignores",
        "cloudoptics.analysis.settings:RuleSettings.disabled_rules",
    ):
        assert key in reached, key
    leaves = ("cloudoptics.analysis.registry:", "cloudoptics.recommendations.verification:")
    assert not [k for k in reached if k.startswith(leaves)]
    for key in (
        "cloudoptics.commitments.service:r8_candidates",
        "cloudoptics.analysis.billing:load_billing",
        "cloudoptics.analysis.engine:build_context",
        "cloudoptics.analysis.engine:_fix",
    ):
        assert key not in reached, key
    entry = rule_digests.current()[rule_digests.ENGINE]
    assert entry["function"] == "cloudoptics.analysis.engine:run_analysis"
    assert entry["version"] == registry.ENGINE_VERSION
    assert rule_digests.recorded()[rule_digests.ENGINE]["version"] == registry.ENGINE_VERSION


def test_the_guard_says_bump_the_engine_version() -> None:
    entry = {"function": "m:run", "version": "2026.10.1", "digest": "a"}
    was = {rule_digests.ENGINE: entry}
    [same] = rule_digests.problems(was, {rule_digests.ENGINE: {**entry, "digest": "b"}})
    assert "bump the engine version (ENGINE_VERSION" in same
    bumped = {**entry, "version": "2026.10.2", "digest": "b"}
    [record] = rule_digests.problems(was, {rule_digests.ENGINE: bumped})
    assert "--write" in record and "bump" not in record
    # Versions compare as numbers: 2026.9.9 is older than 2026.10.1.
    older = {**entry, "version": "2026.9.9", "digest": "b"}
    [lower] = rule_digests.problems(was, {rule_digests.ENGINE: older})
    assert "lower" in lower


def test_r8s_digest_covers_the_savings_it_nets() -> None:
    """Review of #269, round 1: S3. R8 sizes the plan from the bill less the savings of the open
    R4-R7 and R16 recommendations (``commitments.service.netted_savings``, primaries only), so
    how those rules size a saving decides what R8 finds. R8's digest follows them with the
    fields that set a saving and which row is primary (costs, confidence, effort, risk)."""
    reached = rule_digests.reach("R8_savings_plan")
    netted = {k.removeprefix("netted:") for k in reached if k.startswith("netted:")}
    assert {
        "cloudoptics.analysis.compute:idle_instances",
        "cloudoptics.analysis.compute:idle_databases",
        "cloudoptics.analysis.compute:rightsizing",
        "cloudoptics.analysis.compute:previous_generation",
        "cloudoptics.analysis.schedule:schedule_instances",
        "cloudoptics.analysis.services:idle_lambda_provisioned_concurrency",
    } <= netted
    assert "cloudoptics.analysis.rules:unattached_volumes" not in netted
    # The netted rules keep the candidate's cost fields; their own digests do not.
    base = """
def rule(ctx, resources):
    for r in resources:
        cost = month_cost(r)
        yield Candidate(rule_id="R4_x", resource=r, cost_now=cost, cost_after=0.0)
"""
    doubled = base.replace("month_cost(r)", "month_cost(r) * 2")
    assert rule_digests.normalise(doubled) == rule_digests.normalise(base)
    keeps = rule_digests.NETTED_KEEPS
    assert rule_digests.normalise(doubled, keeps) != rule_digests.normalise(base, keeps)


def test_renaming_a_local_or_a_parameter_keeps_the_digest() -> None:
    """Review of #269, round 1: N3 (the reviewer's GM8 and GM12). A function's locals and
    parameters are read by where they are bound, not by name: renaming one cannot change what
    a rule finds. Reading another name, a module constant in place of a local, or swapping
    which value is compared does."""
    base = """
def _eligible(ctx, r, source):
    share = running_share(ctx, r, MIN_DAYS)
    if share is None or share < MIN_RUNNING_SHARE:
        return None
    return source, share
"""
    norm = rule_digests.normalise
    renamed = base
    for old, new in (
        ("share = ", "running = "),
        ("if share is None or share <", "if running is None or running <"),
        ("source, share", "source, running"),
    ):
        renamed = renamed.replace(old, new)
    assert "running_share(" in renamed and renamed != base
    assert norm(renamed) == norm(base)
    param = base
    for old, new in (
        ("(ctx, r, source)", "(context, resource, origin)"),
        ("(ctx, r, MIN_DAYS)", "(context, resource, MIN_DAYS)"),
        ("return source,", "return origin,"),
    ):
        param = param.replace(old, new)
    assert norm(param) == norm(base)
    assert norm(base.replace("share < MIN_RUNNING_SHARE", "share < MIN_DAYS")) != norm(base)
    assert norm(base.replace("return source, share", "return source, MIN_DAYS")) != norm(base)
    assert norm(base.replace("(ctx, r, MIN_DAYS)", "(r, ctx, MIN_DAYS)")) != norm(base)
    # What is followed is still read by name.
    assert {"running_share", "MIN_DAYS", "MIN_RUNNING_SHARE"} <= rule_digests.referenced(base)


def test_the_objects_the_guard_follows_by_name_are_named_so() -> None:
    """Review of #269, round 1: N5. The digest follows the workspace's settings, the price book
    and the context by the name they are read through (``settings.X``, ``prices.X``,
    ``ctx.X``), not by type. Every parameter of those types is named so, so a renamed parameter
    cannot hide a change from the digest. A local alias still could (``rule_digests.py``)."""
    assert rule_digests.misnamed() == []


def test_the_recorded_file_is_sorted_and_names_each_rule_function() -> None:
    data = json.loads(rule_digests.PATH.read_text("utf-8"))
    assert list(data) == sorted(data)
    assert {"R8_savings_plan", "R6_newer_generation, R6_graviton"} <= set(data)
    assert data["R8_savings_plan"]["function"] == "cloudoptics.commitments.service:r8_candidates"


def test_writing_refuses_a_change_without_a_bump_unless_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--write`` records bumps; a changed digest under the same version only with
    ``--same-version "<rule>" --reason "<why>"``: the reason is written into the recorded
    file, so the diff carries a claim a reviewer can reject (review of #269, round 1: N3)."""
    path = tmp_path / "rule_digests.json"
    was = {"R1_x": {"function": "m:f", "version": 1, "digest": "a"}}
    path.write_text(json.dumps(was), "utf-8")
    monkeypatch.setattr(rule_digests, "PATH", path)
    changed = {"R1_x": {"function": "m:f", "version": 1, "digest": "b"}}
    monkeypatch.setattr(rule_digests, "current", lambda: changed)
    assert rule_digests.main([]) == 1
    assert rule_digests.main(["--write"]) == 1
    assert "bump the rule version" in capsys.readouterr().out
    assert json.loads(path.read_text("utf-8")) == was
    assert rule_digests.main(["--write", "--same-version", "R1_x"]) == 1
    assert "--reason" in capsys.readouterr().out
    assert json.loads(path.read_text("utf-8")) == was
    why = "the new name only labels the log line"
    assert rule_digests.main(["--write", "--same-version", "R1_x", "--reason", why]) == 0
    assert json.loads(path.read_text("utf-8")) == {"R1_x": {**changed["R1_x"], "same_version": why}}
    # The reason stays while the digest does; the guard reads only the digest and version.
    assert rule_digests.main([]) == 0
    assert rule_digests.main(["--write"]) == 0
    assert json.loads(path.read_text("utf-8"))["R1_x"]["same_version"] == why
    bumped = {"R1_x": {"function": "m:f", "version": 2, "digest": "c"}}
    monkeypatch.setattr(rule_digests, "current", lambda: bumped)
    assert rule_digests.main(["--write"]) == 0
    assert json.loads(path.read_text("utf-8")) == bumped
    assert rule_digests.main([]) == 0
