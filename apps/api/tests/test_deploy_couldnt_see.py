"""What we couldn't see for deployment advice (cost map S5b Task 41; ADR-024 section 11, AC10).

``deploy_lines`` is pure: one line per ADR section 11 row that applies, in the ADR's order, each
saying what we couldn't check and how to let us see more. ``for_application`` appends them after
the S4 lines only when deployment advice is on (``deploy`` given); with ``deploy=None`` the S4
list is byte for byte what it was. ``deploy_facts`` reads the facts from the database.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from test_costmap_couldnt_see import FACTS
from test_costmap_routes import COVERAGE
from test_profile_job import profiled_workspace

from cloudoptics.costmap import couldnt_see, deploy_couldnt_see, deploy_jobs
from cloudoptics.costmap.couldnt_see import for_application
from cloudoptics.costmap.deploy_couldnt_see import DeployFacts, deploy_lines
from cloudoptics.costmap.routes import CouldntSee
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

ADR_ORDER = [
    "scaling_settings",
    "profiles_paused",
    "workloads_over_limit",
    "ecs_schedules",
    "lmi_limits",
    "startup_time",
    "lambda_config",
    "k8s_autoscalers",
    "memory_use",
    "request_limits",
    "compute_optimizer",
    "replaceable",  # question 5 (plan Task 22), after the ADR section 11 rows
]
UPDATE = "We read these with the map on and access version 2.3.0 or later"
# The web's link labels (apps/web CouldntSeePanel and words.ts), for the repetition check.
LINK_LABELS = {
    "map_role": "Update Cloudoptics access to 2.3.0",
    "cw_limit": "Raise the monthly read limit",
    "compute_optimizer": "How to turn on Compute Optimizer",
}
BANNED = ("finops", "topology", "allocation key", "showback", "monte carlo", "p50", "missing")

# Everything seen: no line at all.
CLEAR = DeployFacts(
    kinds=frozenset(),
    scaling={},
    paused_this_month=False,
    over_limit=0,
    ecs_scheduled_read=True,
    lmi_functions=0,
    lmi_scaling_read=True,
    startup_known=True,
    eks_present=False,
    memory_metrics=True,
    any_replatform_listed=False,
    co_enrolled=True,
)
# Everything we could miss: every row.
ALL = DeployFacts(
    kinds=frozenset({"asg", "ecs_service", "lambda", "eks_cluster", "ec2_instance"}),
    scaling={"asg": "template_too_old", "aas_scheduled": "denied"},
    paused_this_month=True,
    over_limit=3,
    ecs_scheduled_read=False,
    lmi_functions=2,
    lmi_scaling_read=False,
    startup_known=False,
    eks_present=True,
    memory_metrics=False,
    any_replatform_listed=True,
    co_enrolled=False,
    template_current=False,
    replaceable_answered=False,
)


def keys(f: DeployFacts) -> list[str]:
    return [line.key for line in deploy_lines(f)]


def with_(f: DeployFacts, **kw: Any) -> DeployFacts:
    return dataclasses.replace(f, **kw)


# One case per key: facts that make the row apply, starting from CLEAR.
APPLIES: dict[str, dict[str, Any]] = {
    "scaling_settings": {"kinds": frozenset({"asg"}), "scaling": {"asg_policies": "denied"}},
    "profiles_paused": {"paused_this_month": True},
    "workloads_over_limit": {"over_limit": 1},
    "ecs_schedules": {"kinds": frozenset({"ecs_service"}), "ecs_scheduled_read": False},
    "lmi_limits": {"lmi_functions": 1, "lmi_scaling_read": False},
    "startup_time": {"kinds": frozenset({"asg"}), "startup_known": False},
    "lambda_config": {"kinds": frozenset({"lambda"})},
    "k8s_autoscalers": {"eks_present": True},
    "memory_use": {"kinds": frozenset({"ec2_instance"}), "memory_metrics": False},
    "request_limits": {"any_replatform_listed": True},
    "compute_optimizer": {"co_enrolled": False},
    "replaceable": {"kinds": frozenset({"asg"}), "replaceable_answered": False},
}
# The same facts with the one thing that keeps the row away.
NOT_APPLIES: dict[str, dict[str, Any]] = {
    "scaling_settings": {"kinds": frozenset({"asg"}), "scaling": {"asg_policies": "ok"}},
    "profiles_paused": {"paused_this_month": False},
    "workloads_over_limit": {"over_limit": 0},
    "ecs_schedules": {"kinds": frozenset({"ecs_service"}), "ecs_scheduled_read": True},
    "lmi_limits": {"lmi_functions": 0, "lmi_scaling_read": False},
    "startup_time": {"kinds": frozenset({"asg"}), "startup_known": True},
    "lambda_config": {"kinds": frozenset({"ec2_instance"})},
    "k8s_autoscalers": {"eks_present": False},
    "memory_use": {"kinds": frozenset({"ec2_instance"}), "memory_metrics": True},
    "request_limits": {"any_replatform_listed": False},
    "compute_optimizer": {"co_enrolled": True},
    "replaceable": {"kinds": frozenset({"lambda"}), "replaceable_answered": False},
}


def test_nothing_to_say_when_everything_was_seen() -> None:
    assert deploy_lines(CLEAR) == []


@pytest.mark.parametrize("key", ADR_ORDER)
def test_each_row_appears_only_when_it_applies(key: str) -> None:
    assert keys(with_(CLEAR, **APPLIES[key])) == [key]
    assert key not in keys(with_(CLEAR, **NOT_APPLIES[key]))


def test_rows_in_adr_section_11_order() -> None:
    assert keys(ALL) == ADR_ORDER
    assert set(ADR_ORDER) <= couldnt_see.KEYS


def test_template_too_old_gives_scaling_and_ecs_and_lmi_rows() -> None:
    """Review Focus 1: a connection on a template below 2.3.0 reads no scaling setting, so every
    row that needs them says so and points at the access update."""
    old = with_(
        CLEAR,
        kinds=frozenset({"asg", "ecs_service", "lambda"}),
        scaling={"asg": "template_too_old", "aas_scheduled": "template_too_old"},
        ecs_scheduled_read=False,
        lmi_functions=1,
        lmi_scaling_read=False,
        startup_known=False,
        template_current=False,
    )
    lines = {line.key: line for line in deploy_lines(old)}
    for key in ("scaling_settings", "ecs_schedules", "startup_time"):
        assert lines[key].detail == UPDATE, key
        assert lines[key].link == "map_role", key
    assert lines["scaling_settings"].item == "Scaling settings"
    assert lines["ecs_schedules"].item == "ECS schedules and forecasts"
    assert lines["lmi_limits"].item == "Lambda Managed Instances limits"
    # No qualifier source exists yet, so an update would not read them either (finding 2).
    assert lines["lmi_limits"].detail.startswith("Not available yet")
    assert lines["lmi_limits"].link is None
    assert lines["startup_time"].item == "How long your servers take to start"


def test_current_template_without_reads_says_not_yet_never_update() -> None:
    """Finding 1 (PR 9b review): on a 2.3.0 stack, a read not made yet (the job has not run, was
    superseded, throttled or failed once) is "couldn't check yet" until the next map refresh,
    never "update to 2.3.0" (which the customer already has)."""
    f = with_(
        CLEAR,
        kinds=frozenset({"asg", "ecs_service"}),
        scaling={
            "asg": "not_called",
            "asg_activities": "not_called",
            "aas_scheduled": "not_called",
        },
        ecs_scheduled_read=False,
        startup_known=False,
        template_current=True,
    )
    lines = deploy_lines(f)
    assert [line.key for line in lines] == ["scaling_settings", "ecs_schedules", "startup_time"]
    for line in lines:
        assert "Update" not in line.item + line.detail, line
        assert line.link == "refresh", line
        assert "couldn't check yet" in line.item.lower(), line
        assert line.detail == "We read these at the next map refresh"


def test_update_only_for_old_template_or_denied() -> None:
    base = with_(
        CLEAR,
        kinds=frozenset({"asg"}),
        scaling={"asg": "not_called"},
        template_current=True,
    )
    [yet] = deploy_lines(base)
    assert yet.link == "refresh"
    for f in (
        with_(base, scaling={"asg": "denied"}),
        with_(base, scaling={"asg": "template_too_old"}),
        with_(base, template_current=False),
    ):
        [line] = deploy_lines(f)
        assert line.link == "map_role", f
        assert line.item == "Scaling settings"


def test_reads_an_update_cannot_fix_say_so() -> None:
    """An ECS service on the older ARN format, or a function we cannot tell is a Managed
    Instances one, is not fixed by an access update: the line says what is, with no link."""
    f = with_(
        CLEAR,
        kinds=frozenset({"ecs_service", "lambda"}),
        ecs_scheduled_read=True,
        ecs_old_arn=1,
        lmi_functions=1,
        lmi_scaling_read=False,
    )
    lines = {line.key: line for line in deploy_lines(f)}
    assert "older ARN format" in lines["ecs_schedules"].detail
    assert "recreat" in lines["ecs_schedules"].detail
    assert lines["ecs_schedules"].link is None
    assert lines["lmi_limits"].detail.startswith("Not available yet")
    assert lines["lmi_limits"].link is None
    assert UPDATE not in {lines["ecs_schedules"].detail, lines["lmi_limits"].detail}


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("coverage", ["template_too_old", "denied", "not_called"])
def test_lmi_limits_not_available_yet_whatever_the_template(current: bool, coverage: str) -> None:
    """Finding 2: GetFunctionScalingConfig needs a qualifier we have no source for, so no
    access update reads these limits: always "Not available yet", never a link."""
    f = with_(
        CLEAR,
        kinds=frozenset({"lambda"}),
        scaling={"lambda_scaling": coverage},
        lmi_functions=2,
        lmi_scaling_read=False,
        template_current=current,
    )
    [line] = [line for line in deploy_lines(f) if line.key == "lmi_limits"]
    assert line.detail.startswith("Not available yet")
    assert line.link is None
    assert "Update" not in line.detail


def test_mixed_ecs_application_lists_both_lines() -> None:
    """Finding 8: a newer service whose reads failed and an old-ARN one without a cluster:
    both are said, neither hides the other."""
    f = with_(
        CLEAR,
        kinds=frozenset({"ecs_service"}),
        scaling={"aas_scheduled": "denied"},
        ecs_scheduled_read=False,
        ecs_old_arn=2,
        template_current=True,
    )
    ecs = [line for line in deploy_lines(f) if line.key == "ecs_schedules"]
    assert len(ecs) == 2
    assert ecs[0].link == "map_role"
    assert ecs[1].link is None
    assert ecs[1].detail.startswith("2 ECS services use the older ARN format")
    only_old = with_(f, scaling={}, ecs_scheduled_read=True, ecs_old_arn=1)
    [one] = [line for line in deploy_lines(only_old) if line.key == "ecs_schedules"]
    assert one.detail.startswith("1 ECS service uses the older ARN format")


def test_old_arn_service_matched_through_its_cluster_gets_no_recreate_advice() -> None:
    """Finding 7: once an old-ARN service is matched through its clusterArn its reads are
    ordinary ones, so no line tells the customer to recreate it."""
    matched = with_(CLEAR, kinds=frozenset({"ecs_service"}), ecs_scheduled_read=True)
    assert not [line for line in deploy_lines(matched) if "recreat" in line.detail]


def test_paused_row_links_to_limit_dialog() -> None:
    [line] = deploy_lines(with_(CLEAR, paused_this_month=True))
    assert line.item == "How your apps ran this month (paused)"
    assert line.detail == "This month's CloudWatch read limit is reached. An admin can raise it"
    assert line.link == "cw_limit"


def test_over_limit_counts_workloads() -> None:
    [three] = deploy_lines(with_(CLEAR, over_limit=3))
    assert three.item == "3 more parts of this application"
    # Finding 9: the ceiling is per connection, so say where the 50 are counted.
    assert three.detail == "Not offered: we look at the 50 most costly parts across your account"
    assert three.link is None
    [one] = deploy_lines(with_(CLEAR, over_limit=1))
    assert one.item == "1 more part of this application"


def test_compute_optimizer_row_only_when_not_enrolled() -> None:
    """Finding 3: only a known "not enrolled" (False) shows the opt-in line; unknown (None: no
    run yet, a failed check) and enrolled (True) hide it."""
    [line] = deploy_lines(with_(CLEAR, co_enrolled=False))
    assert line.key == "compute_optimizer"
    assert line.item == "A second opinion from AWS Compute Optimizer"
    assert line.link == "compute_optimizer"
    assert deploy_lines(with_(CLEAR, co_enrolled=None)) == []
    assert deploy_lines(with_(CLEAR, co_enrolled=True)) == []


@pytest.mark.parametrize(
    ("enrolment", "expected"),
    [
        ({"111111111111": "Active", "222222222222": "Active"}, True),
        ({"111111111111": "Active", "222222222222": "Inactive"}, False),
        ({"111111111111": "Inactive", "222222222222": "unknown"}, False),
        ({"111111111111": "Active", "222222222222": "Pending"}, None),
        ({"111111111111": "Active", "222222222222": "Failed"}, None),
        ({"111111111111": "Active", "222222222222": "unknown"}, None),
        ({}, None),
        (None, None),
        ([], None),
        ("Active", None),
        ({"111111111111": True}, None),
        ({"111111111111": "Inactive", "222222222222": 3}, None),
        ({"111111111111": "active"}, None),
    ],
)
def test_enrolment_state_from_judge_results(enrolment: Any, expected: bool | None) -> None:
    """The Task 38 shape, pinned in the plan: True when every account is Active, False when
    any is Inactive, None otherwise (and for anything malformed)."""
    assert deploy_couldnt_see.enrolment_state(enrolment) is expected


def test_memory_row_for_servers_and_ecs_on_ec2_only() -> None:
    lambda_only = with_(CLEAR, kinds=frozenset({"lambda"}), memory_metrics=False)
    assert "memory_use" not in keys(lambda_only)
    fargate = with_(CLEAR, kinds=frozenset({"ecs_service"}), memory_metrics=False)
    assert "memory_use" not in keys(fargate)
    on_ec2 = with_(fargate, ecs_on_ec2=True)
    assert "memory_use" in keys(on_ec2)


def test_ecs_on_ec2_says_we_dont_read_container_memory() -> None:
    """Findings 4 and 5: we don't read Container Insights, so turning it on is no fix."""
    [line] = deploy_lines(with_(CLEAR, kinds=frozenset({"ecs_service"}), ecs_on_ec2=True))
    assert line.key == "memory_use"
    assert line.detail == "We don't read container memory yet"
    assert line.link is None
    assert "Container Insights" not in line.item + line.detail


def test_server_memory_gap_names_the_agent_only() -> None:
    f = with_(CLEAR, kinds=frozenset({"asg"}), memory_metrics=False)
    [line] = deploy_lines(f)
    assert line.key == "memory_use"
    assert "CloudWatch agent" in line.detail
    assert "Container Insights" not in line.item + line.detail
    assert line.link is None


def test_server_memory_not_checked_before_the_first_profile() -> None:
    """No profile or workload yet: say "not checked yet", neither hide it nor count it seen."""
    f = with_(CLEAR, kinds=frozenset({"ec2_instance"}), memory_metrics=False, memory_checked=False)
    [line] = deploy_lines(f)
    assert line.key == "memory_use"
    assert "not checked yet" in line.item.lower()
    assert line.detail == "We check this after the first profile"
    assert line.link is None
    # Even with memory_metrics left True by mistake, unchecked is never "seen".
    assert keys(with_(f, memory_metrics=True)) == ["memory_use"]


def test_servers_and_ecs_on_ec2_give_both_memory_lines() -> None:
    f = with_(CLEAR, kinds=frozenset({"asg", "ecs_service"}), memory_metrics=False, ecs_on_ec2=True)
    details = [line.detail for line in deploy_lines(f) if line.key == "memory_use"]
    assert len(details) == 2
    assert "We don't read container memory yet" in details


@pytest.mark.parametrize(
    ("launch_types", "expected"),
    [(["EC2"], True), (["FARGATE"], False), ([None], False), ([None, "EC2"], True), ([], False)],
)
def test_missing_launch_type_is_unknown_not_ec2(launch_types: list[Any], expected: bool) -> None:
    """A capacity-provider service has no launchType and may well be on Fargate."""
    assert deploy_jobs.on_ec2(launch_types) is expected


def test_every_line_says_how_to_see_more() -> None:
    for line in deploy_lines(ALL):
        assert line.item and line.detail
        assert line.cost_usd is None
    links = {line.key: line.link for line in deploy_lines(ALL)}
    assert links == {
        "scaling_settings": "map_role",
        "profiles_paused": "cw_limit",
        "workloads_over_limit": None,
        "ecs_schedules": "map_role",
        "lmi_limits": None,
        "startup_time": "map_role",
        "lambda_config": None,
        "k8s_autoscalers": None,
        "memory_use": None,
        "request_limits": None,
        "compute_optimizer": "compute_optimizer",
        "replaceable": None,  # the questions are on the same page
    }


def _trigrams(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9.']+", text.lower())
    return {tuple(words[i : i + 3]) for i in range(len(words) - 2)}


def test_detail_does_not_repeat_its_link() -> None:
    """Finding 10: where a link carries the words, the detail doesn't say them again."""
    for line in deploy_lines(ALL):
        label = LINK_LABELS.get(line.link or "")
        if label:
            assert not _trigrams(label) & _trigrams(line.detail), (line.key, line.detail)


def _s4(**kw: Any) -> list[CouldntSee]:
    return for_application(
        COVERAGE,
        kinds={"lambda", "cloudfront", "sns_topic", "ecs_service", "ec2_instance"},
        subnets_unknown=True,
        possible_uses=2,
        not_drawn=4,
        costs=FACTS,
        **kw,
    )


# The S4 list for the fixture below, as main (0713424, before S5b PR 9b) gives it: SHA-256 of
# each line's camelCase JSON, joined by newlines (20 lines). Computed on a checkout of main.
S4_DIGEST = "5d003de5b5300846ba5cc4c749f5fa9009c03202710353bc869c80072c2342ca"


def _digest(lines: list[CouldntSee]) -> str:
    """The lines as main gave them: ``costShown`` (PRD v2 CUR, the same amount in the
    reader's currency) came later and is left out; every other field is compared."""
    blob = "\n".join(line.model_dump_json(by_alias=True, exclude={"cost_shown"}) for line in lines)
    return hashlib.sha256(blob.encode()).hexdigest()


def test_s4_lines_unchanged_when_deploy_off() -> None:
    """Finding 13: with deployment advice off (``deploy=None``, and the argument left out) the
    S4 output is byte for byte main's, pinned as a digest."""
    assert len(_s4()) == 20
    assert _digest(_s4()) == S4_DIGEST
    assert _digest(_s4(deploy=None)) == S4_DIGEST


def test_deploy_lines_come_after_the_s4_lines() -> None:
    on = _s4(deploy=ALL)
    assert _digest(on[:20]) == S4_DIGEST
    assert [line.key for line in on[20:]] == ADR_ORDER


def test_no_banned_words_in_rows() -> None:
    """S45 over every deployment line's wording, and the copy table itself."""
    texts = [t for line in deploy_lines(ALL) for t in (line.item, line.detail)]
    variants = [
        with_(ALL, ecs_old_arn=2),
        with_(CLEAR, over_limit=1),
    ]
    texts += [t for f in variants for line in deploy_lines(f) for t in (line.item, line.detail)]
    texts += [str(v) for v in deploy_couldnt_see.TEXT.values()]
    for t in texts:
        for word in BANNED:
            assert not re.search(rf"\b{re.escape(word)}\b", t.lower()), (word, t)


# --- deploy_facts (database) -------------------------------------------------------------------


def _hex(i: int) -> str:
    return f"w-{i:016x}"


async def _facts(w: Any, group: str) -> DeployFacts:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        return await deploy_jobs.deploy_facts(
            db, uuid.UUID(group), uuid.UUID(w.connection), snapshot_id=uuid.UUID(str(w.snapshot))
        )


def _asg_group(owner_sql, w: Any) -> tuple[str, list[str]]:  # type: ignore[no-untyped-def]
    """A confirmed application with an Auto Scaling group, and its ASG node ids."""
    rows = owner_sql(
        "SELECT m.group_id, n.node_id FROM map_membership m JOIN map_node n "
        "ON n.snapshot_id = m.snapshot_id AND n.node_id = m.node_id "
        "JOIN map_group g ON g.id = m.group_id "
        "WHERE m.snapshot_id = %s AND n.kind = 'asg' AND g.status = 'confirmed' "
        "ORDER BY m.group_id, n.node_id",
        str(w.snapshot),
    )
    assert rows, "the three-tier fixture has an Auto Scaling group in a confirmed application"
    group = str(rows[0][0])
    return group, [r[1] for r in rows if str(r[0]) == group]


async def test_deploy_facts_on_the_fixture_account(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Coverage per source (worst among the application's nodes), this month's paused budget,
    and the profiling ceiling: 53 workloads, the 3 cheapest over the limit."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group, asgs = _asg_group(owner_sql, w)
    for i, node in enumerate(asgs):
        for source in ("asg", "asg_policies", "asg_scheduled", "asg_warm_pool"):
            owner_sql(
                "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, "
                "coverage, fetched_at) VALUES (%s, %s, %s, %s, '{}', %s, now())",
                w.tenant,
                str(w.snapshot),
                node,
                source,
                "denied" if (source == "asg_policies" and i == 0) else "ok",
            )
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, paused_at) "
        "VALUES (%s, %s, date_trunc('month', now() AT TIME ZONE 'UTC')::date, 100, now())",
        w.tenant,
        w.connection,
    )
    for i in range(53):
        owner_sql(
            "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
            "primary_node, region, month_cost_usd, over_limit) "
            "VALUES (%s, %s, %s, %s, 'asg', %s, 'eu-west-1', %s, %s)",
            w.tenant,
            str(w.snapshot),
            _hex(i),
            group,
            asgs[0],
            Decimal(1000 - i),
            i >= 50,
        )
    f = await _facts(w, group)
    assert "asg" in f.kinds
    assert f.scaling["asg_policies"] == "denied"
    assert f.scaling["asg"] == "ok"
    # No asg_activities row was written: couldn't check how long the servers take to start.
    assert f.scaling["asg_activities"] == "not_called"
    assert f.startup_known is False
    assert f.paused_this_month is True
    assert f.over_limit == 3
    assert f.co_enrolled is None  # until judge (c) has run (map_judge_run, PR 5)
    assert "compute_optimizer" not in keys(f)  # unknown is not "not enrolled"
    # Workloads but no profile yet: server memory is "not checked yet", not seen.
    assert f.memory_checked is False
    assert "memory_use" in keys(f)
    got = keys(f)
    assert got[:3] == ["scaling_settings", "profiles_paused", "workloads_over_limit"]
    assert "startup_time" in got


async def test_current_stack_with_no_rows_never_says_update(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """A workspace on 2.3.0 whose scaling job has not written rows yet: "couldn't check yet",
    no "Update Cloudoptics access" anywhere (the T11 loop the review found)."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    owner_sql(
        "UPDATE cloud_connection SET stack_name = 'cloudoptics-access', stack_version = '2.3.0' "
        "WHERE id = %s",
        w.connection,
    )
    group, _ = _asg_group(owner_sql, w)
    f = await _facts(w, group)
    assert f.template_current is True
    lines = deploy_lines(f)
    assert "scaling_settings" in [line.key for line in lines]
    assert not [line for line in lines if "Update" in line.item + line.detail]
    assert {line.link for line in lines if line.key in ("scaling_settings", "startup_time")} == {
        "refresh"
    }
    owner_sql("UPDATE cloud_connection SET stack_version = '2.2.0' WHERE id = %s", w.connection)
    f = await _facts(w, group)
    assert f.template_current is False
    assert {line.link for line in deploy_lines(f) if line.key == "scaling_settings"} == {"map_role"}


async def test_over_limit_counted_on_the_snapshot_the_screen_draws(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Finding 9: a newer snapshot's workloads (a run in progress) do not change the count the
    drawn map shows."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group, asgs = _asg_group(owner_sql, w)
    newer = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
        "started_at) VALUES (%s, %s, %s, 'running', 'test', now() + interval '1 hour')",
        newer,
        w.tenant,
        w.connection,
    )
    for snapshot, over in ((str(w.snapshot), 3), (str(newer), 7)):
        for i in range(over):
            owner_sql(
                "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
                "primary_node, region, month_cost_usd, over_limit) "
                "VALUES (%s, %s, %s, %s, 'asg', %s, 'eu-west-1', 1, true)",
                w.tenant,
                snapshot,
                _hex(i),
                group,
                asgs[0],
            )
    assert (await _facts(w, group)).over_limit == 3


async def test_deploy_facts_last_month_pause_does_not_count(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group, _ = _asg_group(owner_sql, w)
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, paused_at) "
        "VALUES (%s, %s, (date_trunc('month', now() AT TIME ZONE 'UTC') - interval '1 month')"
        "::date, 100, now() - interval '35 days')",
        w.tenant,
        w.connection,
    )
    f = await _facts(w, group)
    assert f.paused_this_month is False
    assert f.over_limit == 0


async def test_co_enrolled_from_latest_judge_run(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group, _ = _asg_group(owner_sql, w)
    assert (await _facts(w, group)).co_enrolled is None
    for days, results in (
        (3, '{"enrolment": {"111111111111": "Active"}}'),
        (1, '{"enrolment": {"111111111111": "Active", "222222222222": "Inactive"}}'),
    ):
        owner_sql(
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
            "VALUES (gen_random_uuid(), %s, %s, 'compute_optimizer', "
            "now() - make_interval(days => %s), %s::jsonb)",
            w.tenant,
            w.connection,
            days,
            results,
        )
    assert (await _facts(w, group)).co_enrolled is False  # the latest run wins
    for malformed in ('{"enrolment": "Active"}', "[1, 2]", '"x"', '{"enrolment": {"1": 5}}'):
        owner_sql(
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
            "VALUES (gen_random_uuid(), %s, %s, 'compute_optimizer', now(), %s::jsonb)",
            w.tenant,
            w.connection,
            malformed,
        )
        assert (await _facts(w, group)).co_enrolled is None, malformed  # never a 500
        owner_sql("DELETE FROM map_judge_run WHERE run_at > now() - interval '1 minute'")


async def test_review_screen_lists_deploy_rows_only_when_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The review screen and the diagram append the deployment lines when deployment advice is
    on for the workspace, and are unchanged when it is off."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group, _ = _asg_group(owner_sql, w)
    review = f"{w.base}/applications/{group}"
    diagram = f"{w.base}/applications/{group}/diagram"
    on = {}
    for path in (review, diagram):
        r = await client.get(path, headers=w.headers)
        assert r.status_code == 200, r.text
        on[path] = [c["key"] for c in r.json()["couldntSee"]]
        added = [k for k in on[path] if k in ADR_ORDER]
        assert "scaling_settings" in added
        assert added == sorted(added, key=ADR_ORDER.index)
        assert on[path][-len(added) :] == added  # after the S4 lines
    monkeypatch.setattr(get_settings(), "costmap_deploy", False)
    for path in (review, diagram):
        r = await client.get(path, headers=w.headers)
        assert r.status_code == 200, r.text
        off = [c["key"] for c in r.json()["couldntSee"]]
        assert not set(off) & set(ADR_ORDER)
        assert off == [k for k in on[path] if k not in ADR_ORDER]
    # The S5b routes still answer 404 while it is off.
    r = await client.get(
        f"/v1/tenants/{w.tenant}/map/applications/{group}/profile", headers=w.headers
    )
    assert r.status_code == 404
    assert r.json() == {"detail": "Not available for this workspace."}


def test_question_5_line_words_live_in_the_copy_module() -> None:
    """#174 review M4: the S5b customer words for the question 5 line are in report/copy.py."""
    from pathlib import Path

    from cloudoptics.costmap.report import copy

    assert deploy_couldnt_see.TEXT["replaceable"] == copy.COULDNT_SEE_REPLACEABLE
    item, detail = copy.COULDNT_SEE_REPLACEABLE
    source = Path(deploy_couldnt_see.__file__).read_text(encoding="utf-8")
    assert item not in source and detail not in source
    [line] = [
        x
        for x in deploy_lines(dataclasses.replace(ALL, replaceable_answered=False))
        if x.key == "replaceable"
    ]
    assert (line.item, line.detail) == (item, detail)
