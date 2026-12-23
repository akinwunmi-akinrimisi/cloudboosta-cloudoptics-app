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

from test_deploy_plan import plan_of, two_workloads

from cloudoptics.costmap.deploy.plan import Plan
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import DeployContext
from cloudoptics.costmap.deploy.workloads import Workload
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.report.labels import LabelMap, make_labels, restore, slug
from cloudoptics.costmap.report.pack import BEING_CHECKED, build_pack, pack_json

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
    assert labels.by_id == {
        "w-0000000000000001": "worker",  # an NLB is no HTTP front door
        "w-0000000000000002": "web service",  # an HTTP target group
        "w-0000000000000003": "web service 2",
        "w-0000000000000004": "function",
        "w-0000000000000005": "database",
        "w-0000000000000006": "database 2",
        "w-0000000000000007": "Kubernetes cluster",
        "w-0000000000000008": "static site",
        ALB: "load balancer",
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


def test_restore_maps_labels_back_in_one_pass() -> None:
    labels = make_labels(APP, NODES)
    names = {"w-0000000000000003": "shop web", "w-0000000000000002": "worker pool"}
    text = "Move web service 2 first; web service stays. The database 2 is quiet."
    assert restore(text, labels, names) == (
        "Move shop web first; worker pool stays. The w-0000000000000006 is quiet."
    )
    # A real name that reads like a label is never replaced again.
    assert "worker pool" in restore("web service", labels, names)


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
    assert item["saving_month"]["text"] == "$116 to $120 (likely $118)"


def test_customer_pack_has_no_pending_item_numbers() -> None:
    shown, shown_pack, _ = _pack(True)
    hidden, hidden_pack, _ = _pack(False)
    pid = next(k for k in shown_pack.items if k.endswith("lambda_event-x86-64"))
    assert hidden_pack.items[pid] == {"status": BEING_CHECKED}
    assert f"why:{pid}" in shown_pack.sections and f"why:{pid}" not in hidden_pack.sections
    saving = shown_pack.items[pid]["saving_month"]
    for value in (saving["p10"], saving["p50"], saving["p90"]):
        assert value in shown and value not in hidden
    assert not any(
        k.startswith("F-breakeven-") and k.endswith("lambda-event") for k in hidden_pack.facts
    )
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
    assert restore(labels.by_id[wid], labels, {wid: "checkout"}) == "checkout"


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
