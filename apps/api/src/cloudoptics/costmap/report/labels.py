"""Redaction labels: generic names for an application's parts (plan Task 25, X2).

Claude never sees a resource name, ARN, id, tag or account id unless the workspace admin turned
on real names (``tenant.narrative_real_names``). It sees labels: "web service", "worker",
"function", "database", "static site", "Kubernetes cluster", and "load balancer" for a load
balancer in front of a workload. Every label carries its number from 1 ("web service 1", "web
service 2"; never a bare "database"), in ``workload_id`` order (node id order for load
balancers), so the same application gives the same labels whatever order it was read in (S49),
and a label can't be an ordinary word of a sentence.

**Marker contract (#185 review I4, for Task 26).** The wording cites a part only inside double
square brackets: ``[[database 2]]``. ``restore`` replaces a marker whose text is exactly a
label of the map with the real name, and only markers: words outside them ("Move the worker to a
Lambda function.") are never touched, and a marker that names no label is left as written (the
validator rejects it). Matching is exact; case doesn't come into it, as labels are generated.

The legend (label, real id) is ours: it is rendered by the report, never by the model.
``restore`` puts the real names back into text that already passed validation, and only when
real names are allowed.

Labels are never made by AI: the rule above names every group.

Pure: no AWS, database or model calls.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.model import MapNodeRecord

__all__ = ["MARKER", "LabelMap", "make_labels", "marker", "restore", "slug"]

#: A cited part in the wording: ``[[<label>]]`` (the marker contract above).
MARKER = re.compile(r"\[\[([^\[\]]+)\]\]")

#: The label of each workload kind; servers say "web service" or "worker" by their front door.
KIND_LABEL: Mapping[str, str] = {
    "lambda_fn": "function",
    "db": "database",
    "static_site": "static site",
    "eks_cluster": "Kubernetes cluster",
    "apprunner_svc": "web service",
}
SERVER_KINDS = frozenset({"asg", "ec2_set", "ecs_service"})
LB_KINDS = frozenset({"alb", "nlb"})
HTTP = frozenset({"HTTP", "HTTPS"})


@dataclass(frozen=True)
class LabelMap:
    #: Workload id or load balancer node id to its label.
    by_id: Mapping[str, str]
    #: (label, real workload or node id), in label order.
    legend: tuple[tuple[str, str], ...]


def _http_door(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> bool:
    """An Application Load Balancer, or a target group that speaks HTTP(S), in front of it."""
    for n in w.front_door_ids:
        node = nodes.get(n)
        if node is None:
            continue
        if node.kind == "alb":
            return True
        if node.kind == "target_group" and str(node.attrs.get("Protocol")) in HTTP:
            return True
    return False


def _base(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> str:
    if w.kind in SERVER_KINDS:
        return "web service" if _http_door(w, nodes) else "worker"
    return KIND_LABEL[w.kind]


def make_labels(workloads: Sequence[Workload], nodes: Mapping[str, MapNodeRecord]) -> LabelMap:
    """Each workload's label, then each load balancer in front of one (module docstring)."""
    named: list[tuple[str, str]] = [
        (w.workload_id, _base(w, nodes)) for w in sorted(workloads, key=lambda w: w.workload_id)
    ]
    lbs = sorted(
        {n for w in workloads for n in w.front_door_ids if n in nodes and nodes[n].kind in LB_KINDS}
    )
    named += [(n, "load balancer") for n in lbs]
    seen: Counter[str] = Counter()
    by_id: dict[str, str] = {}
    for real, base in named:
        seen[base] += 1
        by_id[real] = f"{base} {seen[base]}"
    legend = tuple(sorted(((label, real) for real, label in by_id.items()), key=_order))
    return LabelMap(by_id=by_id, legend=legend)


def _order(item: tuple[str, str]) -> tuple[str, int]:
    label = item[0]
    base, _, n = label.rpartition(" ")
    return (base, int(n)) if n.isdigit() else (label, 1)


def slug(label: str) -> str:
    """The label in a fact or item id: lower case, words joined by hyphens."""
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def marker(label: str) -> str:
    """How the wording cites a part: ``[[database 2]]``."""
    return f"[[{label}]]"


def restore(text: str, labels: LabelMap, names: Mapping[str, str]) -> str:
    """``text`` with each marker of a label replaced by the real name of what it stands for
    (``names``: real id to its name; the id itself when it has none), in one pass, so a real
    name is never read as a label. Only markers are read (module docstring); one naming no
    label stays as written."""
    real = dict(labels.legend)

    def name(m: re.Match[str]) -> str:
        rid = real.get(m.group(1))
        return m.group(0) if rid is None else names.get(rid, rid)

    return MARKER.sub(name, text)
