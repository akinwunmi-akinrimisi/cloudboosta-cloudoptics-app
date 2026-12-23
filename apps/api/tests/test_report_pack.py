"""Redaction labels and the evidence pack (plan Task 25; X2, review I5).

Labels are made by a fixed rule, never by AI. Without real names the pack the wording step reads
carries no resource name, ARN, id, tag or account id; a recommended option that isn't approved
shows only that it's being checked."""

from __future__ import annotations

import json
import random
import re
from dataclasses import replace
from decimal import Decimal
from functools import cache
from typing import Any
from uuid import UUID

import pytest
from test_deploy_plan import plan_of, two_workloads

from cloudoptics.costmap.deploy.breakeven import BreakEven, Crossing
from cloudoptics.costmap.deploy.payback import PaybackRange
from cloudoptics.costmap.deploy.plan import Plan
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import DeployContext
from cloudoptics.costmap.deploy.workloads import Workload
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report.labels import LabelMap, make_labels, marker, restore, slug
from cloudoptics.costmap.report.pack import BEING_CHECKED, build_pack, pack_json, plan_item_id

GROUP = UUID("00000000-0000-0000-0000-000000000001")
ACCOUNT = "111122223333"


def wl(wid: str, kind: str, front: tuple[str, ...] = ()) -> Workload:
    primary = f"aws:{ACCOUNT}:us-east-1:{kind}:{wid}"
    return Workload(
        workload_id=wid,
        group_id=GROUP,
        kind=kind,  # type: ignore[arg-type]
        primary_node=primary,
        node_ids=(primary,),
        front_door_ids=front,
        data_store_ids=(),
        region="us-east-1",
        month_cost_usd=Decimal(10),
        month_list_usd=Decimal(10),
    )


def node(node_id: str, kind: str, **attrs: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=node_id,
        kind=kind,
        native_id=node_id.rsplit(":", 1)[-1],
        account_id=ACCOUNT,
        attrs=attrs,
    )


ALB = f"aws:{ACCOUNT}:us-east-1:alb:shop-prod-alb"
TG = f"aws:{ACCOUNT}:us-east-1:target_group:shop-prod-tg"
NLB = f"aws:{ACCOUNT}:us-east-1:nlb:shop-grpc"
NODES = {
    ALB: node(ALB, "alb"),
    TG: node(TG, "target_group", Protocol="HTTP"),
    NLB: node(NLB, "nlb"),
}
APP = [
    wl("w-0000000000000003", "asg", (ALB, TG)),
    wl("w-0000000000000001", "ecs_service", (NLB,)),
    wl("w-0000000000000002", "asg", (TG,)),
    wl("w-0000000000000004", "lambda_fn"),
    wl("w-0000000000000005", "db"),
    wl("w-0000000000000006", "db"),
    wl("w-0000000000000007", "eks_cluster"),
    wl("w-0000000000000008", "static_site"),
]


def test_labels_generic_and_ordinal() -> None:
    labels = make_labels(APP, NODES)
    # Every label carries its number (#185 review I4): never a bare "database".
    assert labels.by_id == {
        "w-0000000000000001": "worker 1",  # an NLB is no HTTP front door
        "w-0000000000000002": "web service 1",  # an HTTP target group
        "w-0000000000000003": "web service 2",
        "w-0000000000000004": "function 1",
        "w-0000000000000005": "database 1",
        "w-0000000000000006": "database 2",
        "w-0000000000000007": "Kubernetes cluster 1",
        "w-0000000000000008": "static site 1",
        ALB: "load balancer 1",
        NLB: "load balancer 2",
    }
    assert ("web service 2", "w-0000000000000003") in labels.legend
    assert slug("web service 2") == "web-service-2"


def test_labels_stable_under_shuffle() -> None:
    base = make_labels(APP, NODES)
    rng = random.Random(5)  # noqa: S311 (test shuffles, not secrets)
    for _ in range(20):
        shuffled = list(APP)
        rng.shuffle(shuffled)
        nodes = dict(rng.sample(list(NODES.items()), len(NODES)))
        assert make_labels(shuffled, nodes) == base


def test_restore_maps_markers_back_in_one_pass() -> None:
    """#185 review I4: only ``[[label]]`` markers are read (the Task 26 marker contract)."""
    labels = make_labels(APP, NODES)
    names = {"w-0000000000000003": "shop web", "w-0000000000000002": "worker 1"}
    text = "Move [[web service 2]] first; [[web service 1]] stays. [[database 2]] is quiet."
    assert restore(text, labels, names) == (
        "Move shop web first; worker 1 stays. w-0000000000000006 is quiet."
    )
    # A real name that reads like a label is never replaced again (one pass).
    assert restore("[[web service 1]]", labels, names) == "worker 1"
    assert marker("database 2") == "[[database 2]]"


@pytest.mark.parametrize(
    "text",
    [
        "Move the worker to a Lambda function.",
        "A managed database costs less here.",
        "The worker 1 and database 2 outside markers stay as written.",
        "[[database 9]] names no part, so it stays.",
        "[[Database 1]] is not a label either.",
        "[database 1] is not a marker.",
    ],
)
def test_restore_leaves_ordinary_words_and_unknown_markers(text: str) -> None:
    labels = make_labels(APP, NODES)
    assert restore(text, labels, {}) == text


@cache
def _plan() -> tuple[Plan, tuple[DeployContext, ...]]:
    contexts = tuple(two_workloads())
    return plan_of(list(contexts)), contexts


def _recommended(plan: Plan) -> OptionEval:
    return next(e for w in plan.workloads for e in w.options if e.status == "recommended")


def _pack(visible: bool, real_names: bool = False) -> tuple[str, Any, LabelMap]:
    plan, contexts = _plan()
    labels = make_labels([c.workload for c in contexts], {})
    pack = build_pack(plan, contexts, labels, real_names=real_names, visible=lambda e: visible)
    return pack_json(pack), pack, labels


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [x for v in value.values() for x in _leaves(v)]
    if isinstance(value, list):
        return [x for v in value for x in _leaves(v)]
    return [value]


def test_pack_without_real_names_has_no_names_or_ids() -> None:
    text, _, _ = _pack(True)
    _, contexts = _plan()
    secrets = {ACCOUNT}
    for c in contexts:
        w = c.workload
        secrets |= {w.workload_id, w.primary_node, *w.node_ids, *w.front_door_ids}
        secrets |= {n.rsplit(":", 1)[-1] for n in (w.primary_node, *w.front_door_ids)}
        secrets |= {h.commitment_id for h in c.held}
    found = sorted(s for s in secrets if s and s in text)
    assert found == []
    assert "arn:" not in text
    assert not re.search(r"\b\d{12}\b", text)


def test_pack_numbers_preformatted() -> None:
    _, pack, _ = _pack(True)
    for leaf in _leaves(json.loads(pack_json(pack))):
        assert leaf is None or isinstance(leaf, str | bool), leaf
    rec = _recommended(_plan()[0])
    assert rec.saving is not None
    item = next(v for k, v in pack.items.items() if k.endswith("lambda_event-x86-64"))
    assert item["saving_month"]["p50"] == "$118"  # a 730-hour month
    assert item["saving_month"]["text"] == "$116 to $120 a month, likely $118"
    assert item["item_id"] == plan_item_id(rec) == "lambda_event/x86_64"


def test_customer_pack_has_no_pending_item_numbers() -> None:
    shown, shown_pack, _ = _pack(True)
    hidden, hidden_pack, _ = _pack(False)
    pid = next(k for k in shown_pack.items if k.endswith("lambda_event-x86-64"))
    assert hidden_pack.items[pid] == {"item_id": "lambda_event/x86_64", "status": BEING_CHECKED}
    assert f"why:{pid}" in shown_pack.sections and f"why:{pid}" not in hidden_pack.sections
    saving = shown_pack.items[pid]["saving_month"]
    for value in (saving["p10"], saving["p50"], saving["p90"]):
        assert value in shown and value not in hidden
    assert not any(k.startswith("F-breakeven-") and "lambda_event" in k for k in hidden_pack.facts)
    # Listed options keep their numbers either way.
    listed = next(k for k in hidden_pack.items if k.endswith("ecs_fargate-x86-64"))
    assert hidden_pack.items[listed]["status"] == "listed"
    assert "saving_month" in hidden_pack.items[listed]


def test_pack_with_real_names_still_carries_labels_only() -> None:
    """Real names are put back after validation (``restore``), never sent in the pack."""
    plain, _, _ = _pack(True)
    named, pack, labels = _pack(True, real_names=True)
    assert pack.real_names is True and named == plain
    wid = next(iter(labels.by_id))
    assert restore(marker(labels.by_id[wid]), labels, {wid: "checkout"}) == "checkout"


def test_pack_identical_for_identical_facts() -> None:
    a, _, _ = _pack(True)
    plan, contexts = _plan()
    labels = make_labels([c.workload for c in reversed(contexts)], {})
    b = pack_json(
        build_pack(
            plan, tuple(reversed(contexts)), labels, real_names=False, visible=lambda e: True
        )
    )
    assert a == b
    assert replace(plan) == plan


def _with_options(plan: Plan, wid: str, options: tuple[OptionEval, ...]) -> Plan:
    return replace(
        plan,
        workloads=tuple(
            replace(wp, options=options) if wp.workload_id == wid else wp for wp in plan.workloads
        ),
    )


def _breakeven(k: float) -> BreakEven:
    return BreakEven(
        crossings=(Crossing(k, True),),
        always_cheaper=None,
        vetoed=(),
        margin_k1=Decimal(10),
        curve=(),
        computed=True,
        crossed=True,
    )


def test_breakeven_fact_per_variant() -> None:
    """#185 review I2: x86 recommended and arm64 listed (both priced) give two break-even facts,
    each named like its item; a pending (being checked) variant gives none."""
    plan, contexts = _plan()
    rec = _recommended(plan)
    arm = replace(rec, variant="arm64", status="listed", break_even=_breakeven(4.0))
    x86 = replace(rec, break_even=_breakeven(2.5))
    plan = _with_options(plan, rec.workload_id, (x86, arm))
    labels = make_labels([c.workload for c in contexts], {})
    shown = build_pack(plan, contexts, labels, real_names=False, visible=lambda e: True)
    facts = {k: v for k, v in shown.facts.items() if k.startswith("F-breakeven-")}
    s = slug(labels.by_id[rec.workload_id])
    assert set(facts) == {
        f"F-breakeven-{s}-lambda_event-x86-64",
        f"F-breakeven-{s}-lambda_event-arm64",
    }
    for key in facts:
        assert f"P-{key.removeprefix('F-breakeven-')}" in shown.items
    crossing = facts[f"F-breakeven-{s}-lambda_event-arm64"]["crossings"][0]  # type: ignore[index]
    assert crossing["text"] == "4 times today's traffic"
    pending = build_pack(plan, contexts, labels, real_names=False, visible=lambda e: False)
    assert set(k for k in pending.facts if k.startswith("F-breakeven-")) == {
        f"F-breakeven-{s}-lambda_event-arm64"
    }


def test_profile_shares_percentages_and_weekend_ratio() -> None:
    """#185 review I1: ``cpu_avg`` is already a percentage (0 to 100), never multiplied again;
    shares (0 to 1) are percentages; ``weekend_ratio`` says how much more or less."""
    plan, contexts = _plan()
    f = Features(cpu_avg=37.4, busy_share=0.25, zero_hour_share=0.0, weekend_ratio=1.3)
    ctx = replace(contexts[0], features=f)
    labels = make_labels([c.workload for c in contexts], {})
    pack = build_pack(plan, (ctx, *contexts[1:]), labels, real_names=False, visible=lambda e: True)
    s = slug(labels.by_id[ctx.workload.workload_id])
    assert pack.facts[f"F-profile-{s}-cpu-avg"] == "37%"
    assert pack.facts[f"F-profile-{s}-busy-share"] == "25%"
    assert pack.facts[f"F-profile-{s}-zero-hour-share"] == "0%"
    assert pack.facts[f"F-profile-{s}-weekend-ratio"] == "30% more at weekends"


def test_pack_holds_an_approved_and_a_pending_option() -> None:
    """One pack, an approved option with its payback and effort strings and a pending one with
    only its id and status (#185 review M9)."""
    plan, contexts = _plan()
    rec = _recommended(plan)
    payback = PaybackRange(Decimal("1.5"), Decimal("3.25"), Decimal(6), Decimal(0))
    approved = replace(rec, payback=payback, effort_days=(5.0, 10.0, 20.0))
    pending = replace(rec, variant="arm64", payback=payback, effort_days=(5.0, 10.0, 20.0))
    plan = _with_options(plan, rec.workload_id, (approved, pending))
    labels = make_labels([c.workload for c in contexts], {})
    pack = build_pack(
        plan, contexts, labels, real_names=False, visible=lambda e: e.variant == "x86_64"
    )
    s = slug(labels.by_id[rec.workload_id])
    shown = pack.items[f"P-{s}-lambda_event-x86-64"]
    assert shown["payback"]["text"] == "1.5 to 6.0 months, likely 3.2 months"  # type: ignore[index]
    assert shown["effort_days"]["text"] == (  # type: ignore[index]
        "about 10 engineer-days (5 to 20), our estimate"
    )
    assert pack.items[f"P-{s}-lambda_event-arm64"] == {
        "item_id": "lambda_event/arm64",
        "status": BEING_CHECKED,
    }
    text = pack_json(pack)
    assert text.count("1.5 to 6.0 months") == 1  # the approved option's only
    assert f"why:P-{s}-lambda_event-x86-64" in pack.sections
    assert f"why:P-{s}-lambda_event-arm64" not in pack.sections


def test_pack_scan_no_real_names_with_names_arns_tags_and_lbs() -> None:
    """#185 review M9: the nodes carry names, ARNs and tags and the workloads load balancers;
    without real names nothing of them reaches the pack."""
    plan, contexts = _plan()
    secrets: set[str] = set()
    nodes: dict[str, MapNodeRecord] = {}
    alb = f"aws:{ACCOUNT}:us-east-1:alb:checkout-prod-alb"
    arn = f"arn:aws:elasticloadbalancing:us-east-1:{ACCOUNT}:loadbalancer/app/checkout-prod-alb/1"
    nodes[alb] = MapNodeRecord(
        node_id=alb,
        kind="alb",
        native_id="checkout-prod-alb",
        account_id=ACCOUNT,
        arn=arn,
        name="checkout-prod-alb",
        tags={"Name": "checkout-web", "team": "payments-squad"},
    )
    secrets |= {alb, arn, "checkout-prod-alb", "checkout-web", "payments-squad"}
    fronted = []
    for c in contexts:
        w = c.workload
        nodes[w.primary_node] = MapNodeRecord(
            node_id=w.primary_node,
            kind={"lambda_fn": "lambda", "ecs_service": "ecs_service"}.get(w.kind, w.kind),
            native_id=w.primary_node.rsplit(":", 1)[-1],
            account_id=ACCOUNT,
            arn=f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:orders-handler-{w.workload_id}",
            name=f"orders-handler-{w.workload_id}",
            tags={"owner": "jane-ops"},
        )
        secrets |= {
            w.workload_id,
            w.primary_node,
            f"orders-handler-{w.workload_id}",
            "jane-ops",
        }
        fronted.append(replace(c, workload=replace(w, front_door_ids=(alb,))))
    labels = make_labels([c.workload for c in fronted], nodes)
    assert any(label.startswith("load balancer") for label in labels.by_id.values())
    text = pack_json(build_pack(plan, fronted, labels, real_names=False, visible=lambda e: True))
    assert sorted(x for x in secrets if x in text) == []
    assert "arn:" not in text and not re.search(r"\b\d{12}\b", text)
