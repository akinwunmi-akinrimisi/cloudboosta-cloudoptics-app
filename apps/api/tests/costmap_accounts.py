"""The three synthetic accounts of ADR-023 section 12, run through the real S1 collectors.

``load(name)`` builds real boto3 clients with ``costmap_stub.stubbed`` (the allow-list guard
stays on: any operation the map role may not call fails), answers each call from
``tests/fixtures/aws_map/accounts/<name>/``, runs ``discovery._collect_account`` (the
network, compute, data and account collectors) and then the real ``_merge_account``. Nothing
here builds a ``MapNodeRecord`` by hand.

Each file holds the documented response of one operation, named ``<service>_<operation>``
(``ec2_describe_route_tables.json``). Calls made once per parent (target health per target
group, rules per listener, ...) use ``{"byParam": "<request parameter>", "responses":
{"<value>": <response>}}``; a value with no entry, and an operation with no file, answer
``{}``. Every response is checked against the botocore service model with
``Stubber.add_response`` before it is served, the same check a queued Stubber response gets.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from botocore import xform_name
from botocore.awsrequest import AWSResponse
from costmap_stub import FIXTURES, stubbed

from cloudoptics.costmap import discovery
from cloudoptics.costmap.model import MapNodeRecord

ACCOUNTS = FIXTURES / "accounts"
ACCOUNT = "111122223333"
REGION = "us-east-1"
NAMES = ("three_tier", "serverless", "messy")


@dataclass(frozen=True)
class Account:
    nodes: tuple[MapNodeRecord, ...]
    coverage: dict[str, Any]
    # (service, Operation) of every call the collectors made, in order.
    calls: tuple[tuple[str, str], ...] = field(default=())

    def by_kind(self, kind: str) -> list[MapNodeRecord]:
        return [n for n in self.nodes if n.kind == kind]

    def named(self, kind: str, name: str) -> MapNodeRecord:
        [node] = [n for n in self.nodes if n.kind == kind and n.name == name]
        return node

    def native(self, native_id: str) -> MapNodeRecord:
        [node] = [n for n in self.nodes if n.native_id == native_id]
        return node


def _files(name: str) -> dict[tuple[str, str], Any]:
    folder = ACCOUNTS / name
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    out: dict[tuple[str, str], Any] = {}
    for path in sorted(folder.glob("*.json")):
        service, op = path.stem.split("_", 1)
        out[(service, op)] = json.loads(path.read_text(encoding="utf-8"))
    return out


def _validate(files: dict[tuple[str, str], Any]) -> None:
    """Every response matches its operation's output shape (raises ParamValidationError)."""
    for (service, op), data in files.items():
        client, stubber = stubbed(service, REGION)
        if not hasattr(client, op):
            raise AssertionError(f"{service}:{op} is not an operation")
        responses = data["responses"].values() if "byParam" in data else [data]
        for response in responses:
            stubber.add_response(op, response)


class _Session:
    """What ``_collect_account`` calls ``aws``: builds one canned client per call."""

    def __init__(self, files: dict[tuple[str, str], Any], deny: dict[str, str]) -> None:
        self.files = files
        self.deny = deny
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def answer(self, service: str, op: str, params: dict[str, Any]) -> dict[str, Any] | str:
        if f"{service}:{op}" in self.deny:
            return self.deny[f"{service}:{op}"]
        data = self.files.get((service, xform_name(op)), {})
        if "byParam" in data:
            data = data["responses"].get(str(params.get(data["byParam"])), {})
        return dict(data)

    def client(self, service: str, region: str = REGION) -> Any:
        client, _ = stubbed(service, region)

        def remember(params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
            context["api_params"] = dict(params)

        def respond(model: Any, context: dict[str, Any], **_: Any) -> Any:
            with self.lock:
                self.calls.append((service, model.name))
            found = self.answer(service, model.name, context.get("api_params", {}))
            if isinstance(found, str):
                error = {"Error": {"Code": found, "Message": found}, "ResponseMetadata": {}}
                return AWSResponse(None, 400, {}, None), error
            return AWSResponse(None, 200, {}, None), found

        client.meta.events.register("before-parameter-build.*.*", remember)
        client.meta.events.register("before-call.*.*", respond)
        return client


@cache
def _run(name: str, deny: tuple[tuple[str, str], ...]) -> Account:
    files = _files(name)
    _validate(files)
    session = _Session(files, dict(deny))
    deadline = time.monotonic() + discovery.DISCOVERY_DEADLINE_S
    per_region, whole = discovery._collect_account(session, ACCOUNT, [REGION], deadline)
    if whole is None:
        raise AssertionError(f"the account collector did not finish for {name}")
    run = discovery.Run()
    run.accounts[ACCOUNT] = "ok"
    run.regions.add(REGION)
    nodes: list[MapNodeRecord] = []
    for region, collected in per_region.items():
        nodes.extend(collected.nodes)
        run.record(region, collected)
    nodes.extend(whole.nodes)
    run.record(discovery.GLOBAL, whole)
    discovery._merge_account(run, whole, nodes)
    unique: dict[str, MapNodeRecord] = {}
    for node in run.nodes:  # as discovery stores them: the first record of a node_id wins
        unique.setdefault(node.node_id, node)
    coverage = {"accounts": run.accounts, "calls": run.calls(), "uncovered": run.uncovered}
    return Account(tuple(unique.values()), coverage, tuple(session.calls))


def account(name: str, *, deny: Iterable[str] = (), code: str = "AccessDenied") -> Account:
    """``deny`` names actions as ``<boto3 service>:<Operation>`` that answer ``code``."""
    return _run(name, tuple(sorted((d, code) for d in deny)))


def load(name: str, *, deny: Iterable[str] = ()) -> list[MapNodeRecord]:
    return list(account(name, deny=deny).nodes)


def fixture_files() -> list[Path]:
    return sorted(ACCOUNTS.glob("*/*.json"))
