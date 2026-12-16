"""Account-wide collectors against Stubber clients with documented response shapes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from botocore.stub import Stubber
from costmap_stub import load, stubbed

from cloudoptics.costmap.collectors import account

ACCOUNT = "111122223333"
US = "us-east-1"
EU = "eu-west-1"
APP_ID = "0abc1234567890def12345678a"
APP_ARN = f"arn:aws:servicecatalog:{US}:{ACCOUNT}:/applications/{APP_ID}"
STACK_ARN = (
    f"arn:aws:cloudformation:{US}:{ACCOUNT}:stack/orders-api/11111111-aaaa-bbbb-cccc-000000000001"
)
NESTED_ARN = (
    f"arn:aws:cloudformation:{US}:{ACCOUNT}:stack/orders-api-DbStack-ABC123/"
    "22222222-aaaa-bbbb-cccc-000000000002"
)
SERVICE = {
    "s3": "s3",
    "route53": "route53",
    "cloudformation": "cloudformation",
    "tagging": "resourcegroupstaggingapi",
    "appregistry": "servicecatalog-appregistry",
    "explorer": "resource-explorer-2",
}
ACTIVE = list(account.ACTIVE_STACK_STATUSES)


class Rig:
    """Stubbed clients by role; the ``with`` block activates and then checks them all."""

    def __init__(self, regions: Sequence[str] = (US,)) -> None:
        self.regions = list(regions)
        self.clients: dict[str, Any] = {}
        self.stubbers: dict[str, Stubber] = {}
        self.by_region: dict[str, dict[str, Any]] = {}

    def global_client(self, role: str, key: str | None = None) -> None:
        self.clients[key or role] = self._make(role, role, US)

    def _make(self, name: str, role: str, region: str) -> Any:
        client, stubber = stubbed(SERVICE[role], region)
        self.stubbers[name] = stubber
        self.clients[name] = client
        return client

    def regional(self, role: str, key: str) -> None:
        mapping: dict[str, Any] = {}
        for region in self.regions:
            mapping[region] = self._make(f"{role}:{region}", role, region)
        self.clients[key] = mapping

    def __enter__(self) -> Rig:
        for stubber in self.stubbers.values():
            stubber.activate()
        return self

    def __exit__(self, *exc: object) -> None:
        for stubber in self.stubbers.values():
            stubber.deactivate()
        if exc[0] is None:
            for stubber in self.stubbers.values():
                stubber.assert_no_pending_responses()

    def add(self, name: str, method: str, response: dict[str, Any], **params: Any) -> None:
        self.stubbers[name].add_response(method, response, params)

    def fail(self, name: str, method: str, code: str, status: int = 400, **params: Any) -> None:
        self.stubbers[name].add_client_error(
            method, service_error_code=code, http_status_code=status, expected_params=params or None
        )

    def collect(self) -> account.AccountCollected:
        return account.collect(self.clients, account_id=ACCOUNT, regions=self.regions)


def s3_rig(regions: Sequence[str] = (US,), tagged: Sequence[str] = ("orders-assets",)) -> Rig:
    rig = Rig(regions)
    rig.global_client("s3")
    rig.add("s3", "list_buckets", load("s3_list_buckets"), MaxBuckets=10000)
    for name in tagged:
        rig.add("s3", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket=name)
    return rig


def cfn_rig(regions: Sequence[str] = (US,)) -> Rig:
    rig = Rig(regions)
    rig.regional("cloudformation", "cloudformation_by_region")
    name = f"cloudformation:{regions[0]}"
    rig.add(name, "list_stacks", load("cloudformation_list_stacks"), StackStatusFilter=ACTIVE)
    rig.add(
        name,
        "list_stack_resources",
        load("cloudformation_list_stack_resources"),
        StackName=STACK_ARN,
    )
    rig.add(
        name,
        "list_stack_resources",
        load("cloudformation_list_stack_resources_nested"),
        StackName=NESTED_ARN,
    )
    return rig


def appregistry_rig() -> Rig:
    rig = Rig()
    rig.regional("appregistry", "appregistry_by_region")
    name = f"appregistry:{US}"
    rig.add(name, "list_applications", load("appregistry_list_applications"), maxResults=100)
    rig.add(name, "get_application", load("appregistry_get_application"), application=APP_ID)
    return rig


def explorer_rig(response: dict[str, Any] | None = None) -> Rig:
    rig = Rig()
    rig.global_client("explorer", "resource_explorer")
    if response is not None:
        rig.add("explorer", "list_resources", response, MaxResults=1000)
    return rig


def only(rig: Rig) -> account.AccountCollected:
    with rig:
        return rig.collect()


# ---- S3 ----------------------------------------------------------------------------------------


def test_buckets_outside_scanned_regions_are_counted_not_listed() -> None:
    out = only(s3_rig((US, EU), tagged=("orders-assets", "orders-logs-eu")))
    buckets = {n.native_id: n for n in out.nodes if n.kind == "s3_bucket"}
    assert sorted(buckets) == ["orders-assets", "orders-logs-eu"]
    assert buckets["orders-logs-eu"].region == EU
    assert buckets["orders-assets"].arn == "arn:aws:s3:::orders-assets"
    assert out.uncovered["s3:bucket (other Regions)"] == 1
    assert out.calls["s3:ListAllMyBuckets"] == "ok"
    assert out.calls["s3:GetBucketTagging"] == "ok"


def test_bucket_tags_come_from_get_bucket_tagging() -> None:
    out = only(s3_rig())
    (bucket,) = [n for n in out.nodes if n.kind == "s3_bucket"]
    assert bucket.tags == {"app": "orders", "env": "prod"}
    assert bucket.node_id == f"{ACCOUNT}:{US}:orders-assets"


def test_no_tag_set_means_empty_tags() -> None:
    rig = Rig()
    rig.global_client("s3")
    rig.add("s3", "list_buckets", load("s3_list_buckets"), MaxBuckets=10000)
    rig.fail("s3", "get_bucket_tagging", "NoSuchTagSet", 404, Bucket="orders-assets")
    out = only(rig)
    (bucket,) = [n for n in out.nodes if n.kind == "s3_bucket"]
    assert bucket.tags == {}
    assert out.calls["s3:GetBucketTagging"] == "ok"


def test_bucket_attrs_are_exactly_name_and_region() -> None:
    out = only(s3_rig())
    (bucket,) = [n for n in out.nodes if n.kind == "s3_bucket"]
    assert set(bucket.attrs) == {"Name", "BucketRegion"}
    assert bucket.attrs == {"Name": "orders-assets", "BucketRegion": US}


def test_bucket_tag_calls_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    assert account.MAX_BUCKET_TAG_CALLS == 1000
    monkeypatch.setattr(account, "MAX_BUCKET_TAG_CALLS", 1)
    out = only(s3_rig((US, EU), tagged=("orders-assets",)))
    buckets = {n.native_id: n for n in out.nodes if n.kind == "s3_bucket"}
    assert sorted(buckets) == ["orders-assets", "orders-logs-eu"]
    assert buckets["orders-assets"].tags == {"app": "orders", "env": "prod"}
    assert buckets["orders-logs-eu"].tags == {}
    assert out.calls["s3:GetBucketTagging"] == "error"


def test_bucket_tags_use_the_client_for_the_buckets_own_region() -> None:
    rig = Rig((US, EU))
    rig.global_client("s3")
    rig._make("s3:eu", "s3", EU)
    rig.clients["s3_by_region"] = {EU: rig.clients["s3:eu"]}
    rig.add("s3", "list_buckets", load("s3_list_buckets"), MaxBuckets=10000)
    rig.add("s3", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket="orders-assets")
    rig.add("s3:eu", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket="orders-logs-eu")
    out = only(rig)
    assert out.calls["s3:GetBucketTagging"] == "ok"
    assert all(n.tags for n in out.nodes if n.kind == "s3_bucket")


@pytest.mark.parametrize("code", ["PermanentRedirect", "AuthorizationHeaderMalformed"])
def test_wrong_region_for_a_bucket_is_an_error_not_a_crash(code: str) -> None:
    rig = Rig()
    rig.global_client("s3")
    rig.add("s3", "list_buckets", load("s3_list_buckets"), MaxBuckets=10000)
    rig.fail("s3", "get_bucket_tagging", code, 301, Bucket="orders-assets")
    out = only(rig)  # exactly one call was queued: a retry in another Region would fail the rig
    (bucket,) = [n for n in out.nodes if n.kind == "s3_bucket"]
    assert bucket.tags == {}
    assert out.calls["s3:GetBucketTagging"] == "error"


def test_list_buckets_denied_is_recorded() -> None:
    rig = Rig()
    rig.global_client("s3")
    rig.fail("s3", "list_buckets", "AccessDenied", 403, MaxBuckets=10000)
    out = only(rig)
    assert out.calls["s3:ListAllMyBuckets"] == "denied"
    assert out.calls["s3:GetBucketTagging"] == "not_called"
    assert not [n for n in out.nodes if n.kind == "s3_bucket"]


def test_list_buckets_follows_continuation_token() -> None:
    page1 = {"Buckets": load("s3_list_buckets")["Buckets"][:1], "ContinuationToken": "tok"}
    page2 = {"Buckets": load("s3_list_buckets")["Buckets"][1:2]}
    rig = Rig((US, EU))
    rig.global_client("s3")
    rig.add("s3", "list_buckets", page1, MaxBuckets=10000)
    rig.add("s3", "list_buckets", page2, MaxBuckets=10000, ContinuationToken="tok")
    rig.add("s3", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket="orders-assets")
    rig.add("s3", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket="orders-logs-eu")
    out = only(rig)
    assert len([n for n in out.nodes if n.kind == "s3_bucket"]) == 2


# ---- Route 53 ----------------------------------------------------------------------------------


def test_route53_zones_keep_name_and_record_count_only() -> None:
    rig = Rig()
    rig.global_client("route53")
    rig.add("route53", "list_hosted_zones", load("route53_list_hosted_zones"), MaxItems="100")
    out = only(rig)
    (zone,) = [n for n in out.nodes if n.kind == "route53_zone"]
    assert zone.name == "example.com."
    assert zone.native_id == "Z0123456789ABC"
    assert zone.region is None
    assert set(zone.attrs) == {"ResourceRecordSetCount"}
    assert zone.attrs["ResourceRecordSetCount"] == 14
    assert out.calls["route53:ListHostedZones"] == "ok"


def test_route53_record_sets_call_is_rejected_by_the_allow_list_hook() -> None:
    client, _ = stubbed("route53")
    with pytest.raises(AssertionError):
        client.list_resource_record_sets(HostedZoneId="Z0123456789ABC")


# ---- CloudFormation ----------------------------------------------------------------------------


def test_stack_resources_map_physical_ids_and_never_describe_stacks() -> None:
    out = only(cfn_rig())
    assert out.stack_of == {
        (US, "orders-assets"): "orders-api",
        f"arn:aws:elasticloadbalancing:{US}:{ACCOUNT}:loadbalancer/app/orders/50dc6c495c0c9188": (
            "orders-api"
        ),
        (US, "orders-db"): "orders-api-DbStack-ABC123",
    }
    assert out.calls["cloudformation:ListStacks"] == "ok"
    assert out.calls["cloudformation:ListStackResources"] == "ok"
    assert "cloudformation:DescribeStacks" not in out.calls


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [("describe_stacks", {}), ("get_template", {"StackName": "orders-api"})],
)
def test_stack_parameter_and_template_calls_are_rejected_by_the_allow_list_hook(
    method: str, kwargs: dict[str, Any]
) -> None:
    client, _ = stubbed("cloudformation")
    with pytest.raises(AssertionError):
        getattr(client, method)(**kwargs)


def test_stack_nodes_keep_name_status_nesting_and_resource_ids_only() -> None:
    out = only(cfn_rig())
    stacks = {n.name: n for n in out.nodes if n.kind == "cfn_stack"}
    assert sorted(stacks) == ["orders-api", "orders-api-DbStack-ABC123"]
    root = stacks["orders-api"]
    assert root.native_id == STACK_ARN
    assert root.arn == STACK_ARN
    assert root.region == US
    assert set(root.attrs) == {"StackName", "StackStatus", "Resources"}
    assert root.attrs["StackStatus"] == "CREATE_COMPLETE"
    assert root.attrs["Resources"][0] == {
        "LogicalResourceId": "AssetsBucket",
        "PhysicalResourceId": "orders-assets",
        "ResourceType": "AWS::S3::Bucket",
    }
    nested = stacks["orders-api-DbStack-ABC123"]
    assert set(nested.attrs) == {
        "StackName",
        "StackStatus",
        "ParentId",
        "RootId",
        "Resources",
    }
    assert nested.attrs["RootId"] == STACK_ARN


def test_list_stacks_asks_for_active_statuses_only() -> None:
    assert "DELETE_COMPLETE" not in account.ACTIVE_STACK_STATUSES
    assert "CREATE_COMPLETE" in account.ACTIVE_STACK_STATUSES
    assert "UPDATE_ROLLBACK_COMPLETE" in account.ACTIVE_STACK_STATUSES


def test_list_stacks_follows_next_token() -> None:
    summaries = load("cloudformation_list_stacks")["StackSummaries"]
    rig = Rig()
    rig.regional("cloudformation", "cloudformation_by_region")
    name = f"cloudformation:{US}"
    rig.add(
        name,
        "list_stacks",
        {"StackSummaries": summaries[:1], "NextToken": "t"},
        StackStatusFilter=ACTIVE,
    )
    rig.add(
        name,
        "list_stacks",
        {"StackSummaries": summaries[1:]},
        StackStatusFilter=ACTIVE,
        NextToken="t",
    )
    for arn, fixture in (
        (STACK_ARN, "cloudformation_list_stack_resources"),
        (NESTED_ARN, "cloudformation_list_stack_resources_nested"),
    ):
        rig.add(name, "list_stack_resources", load(fixture), StackName=arn)
    out = only(rig)
    assert len([n for n in out.nodes if n.kind == "cfn_stack"]) == 2


def test_stack_resource_reads_are_bounded_per_region(monkeypatch: pytest.MonkeyPatch) -> None:
    assert account.MAX_STACKS == 500
    monkeypatch.setattr(account, "MAX_STACKS", 1)
    rig = Rig()
    rig.regional("cloudformation", "cloudformation_by_region")
    name = f"cloudformation:{US}"
    rig.add(name, "list_stacks", load("cloudformation_list_stacks"), StackStatusFilter=ACTIVE)
    rig.add(
        name,
        "list_stack_resources",
        load("cloudformation_list_stack_resources"),
        StackName=STACK_ARN,
    )
    out = only(rig)
    stacks = [n for n in out.nodes if n.kind == "cfn_stack"]
    assert len(stacks) == 2
    assert out.calls["cloudformation:ListStackResources"] == "error"
    assert (US, "orders-db") not in out.stack_of


def test_list_stacks_denied_marks_resources_not_called() -> None:
    rig = Rig()
    rig.regional("cloudformation", "cloudformation_by_region")
    rig.fail(f"cloudformation:{US}", "list_stacks", "AccessDenied", 403, StackStatusFilter=ACTIVE)
    out = only(rig)
    assert out.calls["cloudformation:ListStacks"] == "denied"
    assert out.calls["cloudformation:ListStackResources"] == "not_called"
    assert out.stack_of == {}


# ---- Tagging -----------------------------------------------------------------------------------


def test_tagging_maps_arn_to_tags() -> None:
    rig = Rig()
    rig.regional("tagging", "tagging_by_region")
    rig.add(f"tagging:{US}", "get_resources", load("tagging_get_resources"), ResourcesPerPage=100)
    out = only(rig)
    assert out.tags_by_arn["arn:aws:s3:::orders-assets"] == {"app": "orders"}
    instance = out.tags_by_arn[f"arn:aws:ec2:{US}:{ACCOUNT}:instance/i-0123456789abcdef0"]
    assert instance["Name"] == "web-1"
    assert out.calls["tag:GetResources"] == "ok"


def test_tagging_follows_pagination_token() -> None:
    items = load("tagging_get_resources")["ResourceTagMappingList"]
    rig = Rig()
    rig.regional("tagging", "tagging_by_region")
    name = f"tagging:{US}"
    rig.add(
        name,
        "get_resources",
        {"ResourceTagMappingList": items[:1], "PaginationToken": "p2"},
        ResourcesPerPage=100,
    )
    rig.add(
        name,
        "get_resources",
        {"ResourceTagMappingList": items[1:], "PaginationToken": ""},
        ResourcesPerPage=100,
        PaginationToken="p2",
    )
    out = only(rig)
    assert len(out.tags_by_arn) == 2


# ---- AppRegistry -------------------------------------------------------------------------------


def test_app_registry_applications_become_nodes() -> None:
    out = only(appregistry_rig())
    (app,) = [n for n in out.nodes if n.kind == "aws_application"]
    assert app.name == "orders"
    assert app.arn == APP_ARN
    assert app.native_id == APP_ARN
    assert app.region == US
    assert app.tags == {"team": "shop"}
    assert out.calls["servicecatalog:ListApplications"] == "ok"
    assert out.calls["servicecatalog:GetApplication"] == "ok"


def test_application_attrs_are_exactly_id_name_tag_and_count() -> None:
    out = only(appregistry_rig())
    (app,) = [n for n in out.nodes if n.kind == "aws_application"]
    assert set(app.attrs) == {"id", "name", "applicationTag", "associatedResourceCount"}
    assert app.attrs["applicationTag"] == {
        "awsApplication": f"arn:aws:resource-groups:{US}:{ACCOUNT}:group/orders/{APP_ID}"
    }


def test_application_reads_are_bounded_per_region(monkeypatch: pytest.MonkeyPatch) -> None:
    assert account.MAX_APPLICATIONS == 500
    monkeypatch.setattr(account, "MAX_APPLICATIONS", 1)
    apps = load("appregistry_list_applications")["applications"]
    second = {**apps[0], "id": "1abc1234567890def12345678a", "name": "billing"}
    rig = Rig()
    rig.regional("appregistry", "appregistry_by_region")
    name = f"appregistry:{US}"
    rig.add(name, "list_applications", {"applications": [apps[0], second]}, maxResults=100)
    rig.add(name, "get_application", load("appregistry_get_application"), application=APP_ID)
    out = only(rig)
    by_name = {n.name: n for n in out.nodes if n.kind == "aws_application"}
    assert sorted(by_name) == ["billing", "orders"]
    assert set(by_name["billing"].attrs) == {"id", "name"}
    assert out.calls["servicecatalog:GetApplication"] == "error"


def test_application_detail_denied_keeps_the_listed_application() -> None:
    rig = Rig()
    rig.regional("appregistry", "appregistry_by_region")
    name = f"appregistry:{US}"
    rig.add(name, "list_applications", load("appregistry_list_applications"), maxResults=100)
    rig.fail(name, "get_application", "AccessDeniedException", 403, application=APP_ID)
    out = only(rig)
    (app,) = [n for n in out.nodes if n.kind == "aws_application"]
    assert app.name == "orders"
    assert out.calls["servicecatalog:GetApplication"] == "denied"


# ---- Resource Explorer -------------------------------------------------------------------------


def test_resource_explorer_missing_index_is_not_available() -> None:
    rig = explorer_rig()
    rig.fail("explorer", "list_resources", "ResourceNotFoundException", 404, MaxResults=1000)
    out = only(rig)
    assert out.calls["resource-explorer-2:ListResources"] == "not_available"
    assert out.uncovered == {}


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException", "Whatever"])
def test_any_resource_explorer_error_is_not_available(code: str) -> None:
    rig = explorer_rig()
    rig.fail("explorer", "list_resources", code, 400, MaxResults=1000)
    out = only(rig)
    assert out.calls["resource-explorer-2:ListResources"] == "not_available"


def test_uncovered_types_counted() -> None:
    out = only(explorer_rig(load("resource_explorer_list_resources")))
    assert out.uncovered == {"lambda:function": 3, "states:stateMachine": 1}
    assert out.calls["resource-explorer-2:ListResources"] == "ok"


def test_covered_set_holds_the_types_the_collectors_draw() -> None:
    for resource_type in (
        "ec2:instance",
        "ec2:vpc",
        "elasticloadbalancing:loadbalancer/app",
        "rds:db",
        "dynamodb:table",
        "sqs:queue",
        "sns:topic",
        "s3:bucket",
        "route53:hostedzone",
        "cloudformation:stack",
    ):
        assert resource_type in account.COVERED_RESOURCE_TYPES
    assert "lambda:function" not in account.COVERED_RESOURCE_TYPES


def test_resource_explorer_follows_next_token() -> None:
    items = load("resource_explorer_list_resources")["Resources"]
    rig = explorer_rig()
    rig.add(
        "explorer", "list_resources", {"Resources": items[:3], "NextToken": "n"}, MaxResults=1000
    )
    rig.add("explorer", "list_resources", {"Resources": items[3:]}, MaxResults=1000, NextToken="n")
    out = only(rig)
    assert out.uncovered == {"lambda:function": 3, "states:stateMachine": 1}


def test_resource_explorer_is_called_without_a_view() -> None:
    # expected_params is exactly MaxResults, so a ViewArn argument would fail the stubbed call
    # and the verdict would not be "ok".
    out = only(explorer_rig(load("resource_explorer_list_resources")))
    assert out.calls["resource-explorer-2:ListResources"] == "ok"


# ---- Whole collect -----------------------------------------------------------------------------


def test_missing_clients_are_not_called() -> None:
    out = account.collect({}, account_id=ACCOUNT, regions=[US])
    assert out.nodes == []
    assert out.stack_of == {}
    assert out.uncovered == {}
    assert out.tags_by_arn == {}
    assert out.calls == {
        "s3:ListAllMyBuckets": "not_called",
        "s3:GetBucketTagging": "not_called",
        "route53:ListHostedZones": "not_called",
        "cloudformation:ListStacks": "not_called",
        "cloudformation:ListStackResources": "not_called",
        "tag:GetResources": "not_called",
        "servicecatalog:ListApplications": "not_called",
        "servicecatalog:GetApplication": "not_called",
        "resource-explorer-2:ListResources": "not_called",
    }


def test_a_denied_service_does_not_stop_the_others() -> None:
    rig = Rig()
    rig.global_client("route53")
    rig.global_client("explorer", "resource_explorer")
    rig.fail("route53", "list_hosted_zones", "AccessDenied", 403, MaxItems="100")
    rig.add("explorer", "list_resources", load("resource_explorer_list_resources"), MaxResults=1000)
    out = only(rig)
    assert out.calls["route53:ListHostedZones"] == "denied"
    assert out.uncovered["lambda:function"] == 3


def test_every_kind_the_collector_makes_is_a_known_kind() -> None:
    out = only(cfn_rig())
    assert {n.kind for n in out.nodes} == {"cfn_stack"}


def test_ecs_cluster_is_not_a_covered_type() -> None:
    # Clusters are read as parents but not drawn, so the cross-check reports them.
    assert "ecs:cluster" not in account.COVERED_RESOURCE_TYPES


def test_same_named_resources_in_two_regions_do_not_collide_in_stack_of() -> None:
    rig = Rig((US, EU))
    rig.regional("cloudformation", "cloudformation_by_region")
    for region in (US, EU):
        name = f"cloudformation:{region}"
        stacks = load("cloudformation_list_stacks")["StackSummaries"][:1]
        rig.add(name, "list_stacks", {"StackSummaries": stacks}, StackStatusFilter=ACTIVE)
        rig.add(
            name,
            "list_stack_resources",
            load("cloudformation_list_stack_resources"),
            StackName=STACK_ARN,
        )
    out = only(rig)
    assert (US, "orders-assets") in out.stack_of
    assert (EU, "orders-assets") in out.stack_of


def test_items_missing_their_key_are_skipped_and_counted_as_errors() -> None:
    buckets = {"Buckets": [{"BucketRegion": US}, load("s3_list_buckets")["Buckets"][0]]}
    rig = Rig()
    rig.global_client("s3")
    rig.add("s3", "list_buckets", buckets, MaxBuckets=10000)
    rig.add("s3", "get_bucket_tagging", load("s3_get_bucket_tagging"), Bucket="orders-assets")
    out = only(rig)
    assert [n.native_id for n in out.nodes] == ["orders-assets"]
    assert out.calls["s3:ListAllMyBuckets"] == "error"

    rig = Rig()
    rig.regional("tagging", "tagging_by_region")
    items = load("tagging_get_resources")["ResourceTagMappingList"]
    bad = {"Tags": [{"Key": "a", "Value": "b"}]}
    rig.add(
        f"tagging:{US}",
        "get_resources",
        {"ResourceTagMappingList": [bad, items[0]]},
        ResourcesPerPage=100,
    )
    out = only(rig)
    assert list(out.tags_by_arn) == ["arn:aws:s3:::orders-assets"]
    assert out.calls["tag:GetResources"] == "error"

    rig = Rig()
    rig.regional("appregistry", "appregistry_by_region")
    listed = {"applications": [{"id": APP_ID, "name": "no-arn"}]}
    rig.add(f"appregistry:{US}", "list_applications", listed, maxResults=100)
    out = only(rig)
    assert out.nodes == []
    assert out.calls["servicecatalog:ListApplications"] == "error"


# ---- Planted missing keys: Route 53 and CloudFormation -----------------------------------------
# Shapes from the API Reference data types, read 16 Dec 2026 (Stubber also checks each response
# against the botocore model, so only what AWS may really send is planted):
# https://docs.aws.amazon.com/Route53/latest/APIReference/API_HostedZone.html (Id, Name and
#   CallerReference required, Id "Maximum length of 32" and no minimum; ResourceRecordSetCount
#   not required)
# https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_StackSummary.html
#   (StackName, StackStatus, CreationTime required; StackId not required)
# https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_StackResourceSummary.html
#   (PhysicalResourceId not required)


def test_route53_zone_with_an_empty_id_is_skipped_and_a_missing_count_is_left_out() -> None:
    good = load("route53_list_hosted_zones")["HostedZones"][0]
    no_count = {k: v for k, v in good.items() if k != "ResourceRecordSetCount"}
    no_count |= {"Id": "/hostedzone/Z0SECONDZONE00", "Name": "example.org."}
    empty_id = {**good, "Id": "", "Name": "no-id.example."}  # Id is required but may be empty
    rig = Rig()
    rig.global_client("route53")
    rig.add(
        "route53",
        "list_hosted_zones",
        {
            "HostedZones": [empty_id, no_count],
            "Marker": "",
            "IsTruncated": False,
            "MaxItems": "100",
        },
        MaxItems="100",
    )
    out = only(rig)
    (zone,) = [n for n in out.nodes if n.kind == "route53_zone"]
    assert (zone.native_id, zone.name) == ("Z0SECONDZONE00", "example.org.")
    assert zone.attrs == {}
    assert out.calls["route53:ListHostedZones"] == "error"  # one zone could not be read


def test_stack_without_an_id_is_skipped_and_resources_without_a_physical_id_kept() -> None:
    summaries = load("cloudformation_list_stacks")["StackSummaries"]
    no_id = {k: v for k, v in summaries[0].items() if k != "StackId"}
    no_id["StackName"] = "no-id-stack"
    resources = load("cloudformation_list_stack_resources")["StackResourceSummaries"]
    unnamed = {k: v for k, v in resources[0].items() if k != "PhysicalResourceId"}
    unnamed["LogicalResourceId"] = "NotCreatedYet"
    rig = Rig()
    rig.regional("cloudformation", "cloudformation_by_region")
    name = f"cloudformation:{US}"
    rig.add(
        name, "list_stacks", {"StackSummaries": [no_id, summaries[0]]}, StackStatusFilter=ACTIVE
    )
    # No ListStackResources for the stack without an id: only the one with an id is read.
    rig.add(
        name,
        "list_stack_resources",
        {"StackResourceSummaries": [unnamed, resources[1]]},
        StackName=STACK_ARN,
    )
    out = only(rig)
    (stack,) = [n for n in out.nodes if n.kind == "cfn_stack"]
    assert stack.native_id == STACK_ARN
    assert out.calls["cloudformation:ListStacks"] == "error"
    assert out.calls["cloudformation:ListStackResources"] == "ok"
    assert stack.attrs["Resources"][0] == {
        "LogicalResourceId": "NotCreatedYet",
        "ResourceType": "AWS::S3::Bucket",
    }
    # A resource without a physical id cannot be joined to anything, so stack_of skips it.
    assert out.stack_of == {resources[1]["PhysicalResourceId"]: "orders-api"}
