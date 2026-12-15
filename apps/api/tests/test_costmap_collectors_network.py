"""Network and compute collectors against Stubber clients with documented response shapes."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import BotoCoreError, EndpointConnectionError
from botocore.stub import Stubber
from costmap_stub import load, stubbed

from cloudoptics.costmap import model
from cloudoptics.costmap.collectors import compute, network
from cloudoptics.costmap.model import Collected, MapNodeRecord

ACCOUNT = "111122223333"
REGION = "us-east-1"
LB = (
    "arn:aws:elasticloadbalancing:us-east-1:111122223333"
    ":loadbalancer/app/my-load-balancer/50dc6c495c0c9188"
)
LISTENER = LB.replace("loadbalancer/app", "listener/app") + "/f2f7dc8efc522ab2"
TG = "arn:aws:elasticloadbalancing:us-east-1:111122223333:targetgroup/my-targets/73e2d6bc24d8a067"
CLUSTER = "arn:aws:ecs:us-east-1:111122223333:cluster/default"
SERVICE = "arn:aws:ecs:us-east-1:111122223333:service/default/sample-webapp"

# (boto3 method, fixture name, MaxResults the collector must pass: from the EC2 API Reference)
EC2_CALLS: list[tuple[str, str, int | None]] = [
    ("describe_availability_zones", "ec2_describe_availability_zones", None),
    ("describe_vpcs", "ec2_describe_vpcs", 1000),
    ("describe_subnets", "ec2_describe_subnets", 1000),
    ("describe_route_tables", "ec2_describe_route_tables", 100),
    ("describe_internet_gateways", "ec2_describe_internet_gateways", 1000),
    ("describe_egress_only_internet_gateways", "ec2_describe_egress_only_internet_gateways", 255),
    ("describe_nat_gateways", "ec2_describe_nat_gateways", 1000),
    ("describe_vpc_endpoints", "ec2_describe_vpc_endpoints", 1000),
    ("describe_vpc_peering_connections", "ec2_describe_vpc_peering_connections", 1000),
    ("describe_transit_gateway_attachments", "ec2_describe_transit_gateway_attachments", 1000),
    ("describe_security_group_rules", "ec2_describe_security_group_rules", 1000),
    ("describe_security_groups", "ec2_describe_security_groups", 1000),
    ("describe_network_interfaces", "ec2_describe_network_interfaces", 1000),
    ("describe_instances", "ec2_describe_instances", 1000),
    ("describe_volumes", "ec2_describe_volumes", 500),
    ("describe_addresses", "ec2_describe_addresses", None),
]


def queue_ec2(stubber: Stubber, pages: dict[str, list[str]] | None = None) -> None:
    """Queue every call network.collect makes, in its order, pinning MaxResults and NextToken."""
    pages = pages or {}
    for method, fixture, max_results in EC2_CALLS:
        for n, name in enumerate(pages.get(method, [fixture])):
            params: dict[str, Any] = {} if max_results is None else {"MaxResults": max_results}
            if n:
                params["NextToken"] = f"token-{n}"
            stubber.add_response(method, load(name), params)


def run_network(pages: dict[str, list[str]] | None = None) -> Collected:
    ec2, stubber = stubbed("ec2")
    queue_ec2(stubber, pages)
    with stubber:
        out = network.collect(ec2, account_id=ACCOUNT, region=REGION)
    stubber.assert_no_pending_responses()
    return out


def by_kind(out: Collected, kind: str) -> list[MapNodeRecord]:
    return [n for n in out.nodes if n.kind == kind]


def one(out: Collected, native_id: str) -> MapNodeRecord:
    return next(n for n in out.nodes if n.native_id == native_id)


def test_subnets_vpcs_and_route_tables_become_nodes() -> None:
    out = run_network()
    kinds = {n.kind for n in out.nodes}
    assert kinds == {
        "az", "vpc", "subnet", "route_table", "igw", "eigw", "nat_gateway", "vpce_gateway",
        "vpce_interface", "vpc_peering", "tgw_attachment", "security_group", "eni",
        "ec2_instance", "ebs_volume", "elastic_ip",
    }  # fmt: skip
    assert kinds <= model.KINDS
    vpc = one(out, "vpc-0ee975135dEXAMPLE")
    assert vpc.vpc_id == vpc.native_id and vpc.name == "MyVPC"
    assert vpc.node_id == f"{ACCOUNT}:{REGION}:vpc-0ee975135dEXAMPLE"
    subnet = one(out, "subnet-0aaa1111EXAMPLE")
    assert (subnet.vpc_id, subnet.subnet_id, subnet.az) == (
        vpc.native_id,
        subnet.native_id,
        "us-east-1a",
    )
    assert subnet.attrs["MapPublicIpOnLaunch"] is True
    private = one(out, "rtb-0private00000001")
    assert private.vpc_id == vpc.native_id
    assert private.attrs["routes"][1] == {
        "DestinationCidrBlock": "0.0.0.0/0",
        "NatGatewayId": "nat-05a4fd8a2a3e2574d",
    }
    assert private.attrs["associations"] == [{"SubnetId": "subnet-0bbb2222EXAMPLE", "Main": False}]
    main = one(out, "rtb-1122334455667788a")
    assert main.attrs["routes"][1]["GatewayId"] == "igw-012345678901abcdef"
    assert main.attrs["associations"] == [{"Main": True}]
    nat = one(out, "nat-05a4fd8a2a3e2574d")
    assert nat.subnet_id == "subnet-0aaa1111EXAMPLE" and nat.attrs["AllocationIds"] == [
        "eipalloc-8f409cb1"
    ]
    assert "203.0.113.5" not in str(nat.attrs)
    assert one(out, "vpce-0gateway0000001").kind == "vpce_gateway"
    assert one(out, "vpce-0interface000001").attrs["SecurityGroupIds"] == ["sg-e4076980"]
    assert all(v == "ok" for v in out.calls.values()) and len(out.calls) == len(EC2_CALLS)
    assert out.calls["ec2:DescribeVpcs"] == "ok"


def test_security_group_keeps_rules_without_descriptions() -> None:
    sg = one(run_network(), "sg-e4076980")
    assert sg.attrs["rules"] == [
        {
            "IsEgress": False,
            "IpProtocol": "tcp",
            "FromPort": 443,
            "ToPort": 443,
            "CidrIpv4": "0.0.0.0/0",
        },
        {"IsEgress": False, "IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432,
         "ReferencedGroupId": "sg-0db0000000000001"},
        {
            "IsEgress": True,
            "IpProtocol": "-1",
            "FromPort": -1,
            "ToPort": -1,
            "CidrIpv4": "0.0.0.0/0",
        },
    ]  # fmt: skip
    assert "https from anywhere" not in str(sg.attrs)


def test_eni_keeps_interface_type_and_owner() -> None:
    out = run_network()
    eni = one(out, "eni-0f62d866")
    assert eni.attrs == {
        "InterfaceType": "interface",
        "RequesterManaged": False,
        "Attachment": {"InstanceId": "i-1234567890abcdef0"},
        "SubnetId": "subnet-0aaa1111EXAMPLE",
        "VpcId": "vpc-0ee975135dEXAMPLE",
        "Groups": ["sg-e4076980"],
        "PrivateIpAddress": "10.0.1.146",
    }
    assert (eni.az, eni.subnet_id) == ("us-east-1a", "subnet-0aaa1111EXAMPLE")
    lam = one(out, "eni-0lambda00000001")
    assert lam.attrs["InterfaceType"] == "lambda" and lam.attrs["RequesterManaged"] is True
    assert "Attachment" not in lam.attrs


def test_instance_keeps_type_arch_subnet_sgs_and_drops_everything_else() -> None:
    inst = one(run_network(), "i-1234567890abcdef0")
    assert set(inst.attrs) == {
        "InstanceType",
        "Architecture",
        "State",
        "SubnetId",
        "VpcId",
        "SecurityGroupIds",
    }
    assert inst.attrs["SecurityGroupIds"] == ["sg-e4076980"]
    assert inst.arn == f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-1234567890abcdef0"
    assert inst.tags["aws:autoscaling:groupName"] == "web-asg" and inst.name == "web-1"
    assert (inst.az, inst.subnet_id) == ("us-east-1a", "subnet-0aaa1111EXAMPLE")
    flat = str(inst)
    for dropped in ("my_keypair", "AdminRole", "54.194.252.215", "ec2-54-194"):
        assert dropped not in flat


def test_ec2_calls_pass_max_results() -> None:
    # queue_ec2 pins MaxResults on every call (and none on the two that do not take it): the
    # Stubber raises StubAssertionError on any mismatch.
    run_network()


def test_paginates_describe_instances() -> None:
    out = run_network(
        {"describe_instances": ["ec2_describe_instances_page1", "ec2_describe_instances_page2"]}
    )
    assert {n.native_id for n in by_kind(out, "ec2_instance")} == {
        "i-1234567890abcdef0",
        "i-0598c7d356eba48d7",
    }
    assert out.calls["ec2:DescribeInstances"] == "ok"


def test_paged_stops_on_repeated_token() -> None:
    calls = []

    def fn(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"Items": [{"n": len(calls)}], "NextToken": "same"}

    out = Collected()
    items = model.paged(out, "x:List", fn, "Items", "NextToken", "NextToken")
    assert len(calls) == 2 and len(items) == 2 and out.calls["x:List"] == "error"


def test_paged_stops_after_max_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model, "MAX_PAGES", 5)
    n = {"i": 0}

    def fn(**kw: Any) -> dict[str, Any]:
        n["i"] += 1
        return {"Items": [1], "Marker": f"m{n['i']}"}

    out = Collected()
    items = model.paged(out, "x:List", fn, "Items", "Marker", "Marker")
    assert n["i"] == 5 and len(items) == 5 and out.calls["x:List"] == "error"


def test_paged_records_botocore_errors_and_keeps_partial_results() -> None:
    n = {"i": 0}

    def fn(**kw: Any) -> dict[str, Any]:
        n["i"] += 1
        if n["i"] == 2:
            raise EndpointConnectionError(endpoint_url="https://ec2.example")
        return {"Items": [1], "NextToken": "t1"}

    out = Collected()
    assert model.paged(out, "x:List", fn, "Items", "NextToken", "NextToken") == [1]
    assert out.calls["x:List"] == "error"
    assert issubclass(EndpointConnectionError, BotoCoreError)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("AccessDenied", "denied"),
        ("AccessDeniedException", "denied"),
        ("UnauthorizedOperation", "denied"),
        ("UnauthorizedException", "denied"),
        ("Throttling", "throttled"),
        ("ThrottlingException", "throttled"),
        ("RequestLimitExceeded", "throttled"),
        ("TooManyRequestsException", "throttled"),
        ("OptInRequired", "not_available"),
        ("UnrecognizedClientException", "not_available"),
        ("AuthFailure", "not_available"),
        ("InvalidAction", "not_available"),
        ("InternalError", "error"),
        ("ValidationError", "error"),
    ],
)
def test_coverage_mapping_table(code: str, expected: str) -> None:
    assert model.coverage_for(code) == expected


def test_worst_coverage_wins_and_extend_merges() -> None:
    a, b = Collected(), Collected()
    a.record("x:A", "ok")
    a.record("x:A", "denied")
    a.record("x:A", "ok")
    b.record("x:A", "throttled")
    b.record("x:B", "ok")
    a.extend(b)
    assert a.calls == {"x:A": "denied", "x:B": "ok"}


def test_denied_ec2_call_is_recorded_and_others_continue() -> None:
    ec2, stubber = stubbed("ec2")
    for method, fixture, max_results in EC2_CALLS:
        params = {} if max_results is None else {"MaxResults": max_results}
        if method == "describe_vpcs":
            stubber.add_client_error(
                method, "UnauthorizedOperation", http_status_code=403, expected_params=params
            )
        else:
            stubber.add_response(method, load(fixture), params)
    with stubber:
        out = network.collect(ec2, account_id=ACCOUNT, region=REGION)
    assert out.calls["ec2:DescribeVpcs"] == "denied"
    assert not by_kind(out, "vpc") and by_kind(out, "subnet")


def test_node_record_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError):
        MapNodeRecord(node_id="x", kind="nonsense", native_id="x", account_id=ACCOUNT)


# ---- compute ----------------------------------------------------------------------------------


def queue_elb(stubber: Stubber) -> None:
    page = {"PageSize": 400}
    stubber.add_response("describe_load_balancers", load("elbv2_describe_load_balancers"), page)
    stubber.add_response(
        "describe_listeners", load("elbv2_describe_listeners"), {"LoadBalancerArn": LB, **page}
    )
    stubber.add_response(
        "describe_rules", load("elbv2_describe_rules"), {"ListenerArn": LISTENER, **page}
    )
    stubber.add_response("describe_target_groups", load("elbv2_describe_target_groups"), page)
    stubber.add_response(
        "describe_target_health", load("elbv2_describe_target_health"), {"TargetGroupArn": TG}
    )
    stubber.add_response("describe_tags", load("elbv2_describe_tags"), {"ResourceArns": [LB, TG]})


def queue_ecs(stubber: Stubber) -> None:
    stubber.add_response("list_clusters", load("ecs_list_clusters"), {"maxResults": 100})
    stubber.add_response(
        "describe_clusters", load("ecs_describe_clusters"), {"clusters": [CLUSTER]}
    )
    stubber.add_response(
        "list_services", load("ecs_list_services"), {"cluster": CLUSTER, "maxResults": 100}
    )
    stubber.add_response(
        "describe_services",
        load("ecs_describe_services"),
        {"cluster": CLUSTER, "services": [SERVICE], "include": ["TAGS"]},
    )


def queue_eks(stubber: Stubber) -> None:
    stubber.add_response("list_clusters", load("eks_list_clusters"), {"maxResults": 100})
    stubber.add_response("describe_cluster", load("eks_describe_cluster"), {"name": "prod"})
    stubber.add_response(
        "list_nodegroups", load("eks_list_nodegroups"), {"clusterName": "prod", "maxResults": 100}
    )
    stubber.add_response(
        "describe_nodegroup",
        load("eks_describe_nodegroup"),
        {"clusterName": "prod", "nodegroupName": "workers"},
    )


def queue_lambda(stubber: Stubber) -> None:
    stubber.add_response(
        "list_event_source_mappings", load("lambda_list_event_source_mappings"), {"MaxItems": 100}
    )


def run_compute(*, eks_denied: bool = False) -> Collected:
    elb, s_elb = stubbed("elbv2")
    ecs, s_ecs = stubbed("ecs")
    eks, s_eks = stubbed("eks")
    lam, s_lam = stubbed("lambda")
    queue_elb(s_elb)
    queue_ecs(s_ecs)
    if eks_denied:
        s_eks.add_client_error(
            "list_clusters",
            "AccessDeniedException",
            http_status_code=403,
            expected_params={"maxResults": 100},
        )
    else:
        queue_eks(s_eks)
    queue_lambda(s_lam)
    with s_elb, s_ecs, s_eks, s_lam:
        out = compute.collect(
            {"elbv2": elb, "ecs": ecs, "eks": eks, "lambda": lam}, account_id=ACCOUNT, region=REGION
        )
    for s in (s_elb, s_ecs, s_eks, s_lam):
        s.assert_no_pending_responses()
    return out


def test_denied_call_is_recorded_and_others_continue() -> None:
    out = run_compute(eks_denied=True)
    assert out.calls["eks:ListClusters"] == "denied"
    assert [n.kind for n in out.nodes if n.kind in ("alb", "nlb")] == ["alb"]
    assert by_kind(out, "ecs_service") and by_kind(out, "event_source_mapping")
    assert not by_kind(out, "eks_cluster")


def test_load_balancer_listener_rules_and_tags() -> None:
    out = run_compute()
    lb = one(out, LB)
    assert (
        lb.kind == "alb" and lb.vpc_id == "vpc-0ee975135dEXAMPLE" and lb.name == "my-load-balancer"
    )
    assert lb.attrs == {
        "Scheme": "internet-facing",
        "Type": "application",
        "SecurityGroups": ["sg-e4076980"],
        "State": "active",
        "AvailabilityZones": [
            {"ZoneName": "us-east-1a", "SubnetId": "subnet-0aaa1111EXAMPLE"},
            {"ZoneName": "us-east-1b", "SubnetId": "subnet-0bbb2222EXAMPLE"},
        ],
    }
    assert lb.tags == {"project": "shop"}
    listener = one(out, LISTENER)
    assert listener.attrs["Port"] == 443
    assert listener.attrs["Actions"] == [{"Type": "forward", "TargetGroupArns": [TG]}]
    assert "Certificates" not in listener.attrs and "SslPolicy" not in listener.attrs
    rule = next(n for n in out.nodes if n.kind == "listener_rule" and n.attrs["Priority"] == "10")
    assert rule.attrs["Conditions"] == [
        {"Field": "path-pattern", "Values": ["/img/*"]},
        {"Field": "http-header"},
    ]
    assert "s3cret-value" not in str(out.nodes)
    assert out.calls["elasticloadbalancing:DescribeTags"] == "ok"


def test_target_health_targets_kept() -> None:
    tg = one(run_compute(), TG)
    assert tg.kind == "target_group" and tg.tags == {"project": "shop"}
    assert tg.attrs["Targets"] == [
        {"Id": "i-1234567890abcdef0", "Port": 80, "State": "healthy"},
        {"Id": "10.0.2.77", "Port": 80, "AvailabilityZone": "all", "State": "unhealthy"},
    ]
    assert tg.attrs["TargetType"] == "instance" and tg.attrs["LoadBalancerArns"] == [LB]
    assert "Description" not in str(tg.attrs)


def test_ecs_service_keeps_load_balancers_and_network_config() -> None:
    svc = one(run_compute(), SERVICE)
    assert (
        svc.kind == "ecs_service"
        and svc.name == "sample-webapp"
        and svc.tags == {"project": "shop"}
    )
    assert svc.attrs == {
        "launchType": "FARGATE",
        "desiredCount": 2,
        "status": "ACTIVE",
        "schedulingStrategy": "REPLICA",
        "clusterArn": CLUSTER,
        "loadBalancers": [{"targetGroupArn": TG, "containerPort": 80}],
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "subnets": ["subnet-0bbb2222EXAMPLE"],
                "securityGroups": ["sg-e4076980"],
                "assignPublicIp": "DISABLED",
            }
        },
    }
    assert "taskDefinition" not in svc.attrs


def test_eks_cluster_and_nodegroup_kept_without_ssh_or_roles() -> None:
    out = run_compute()
    cluster = one(out, "prod")
    assert cluster.kind == "eks_cluster" and cluster.vpc_id == "vpc-0ee975135dEXAMPLE"
    assert cluster.attrs["resourcesVpcConfig"] == {
        "vpcId": "vpc-0ee975135dEXAMPLE",
        "subnetIds": ["subnet-0aaa1111EXAMPLE", "subnet-0bbb2222EXAMPLE"],
        "securityGroupIds": ["sg-e4076980"],
    }
    group = one(out, "prod/workers")
    assert group.kind == "eks_nodegroup"
    assert (
        group.attrs["instanceTypes"] == ["m5.large"]
        and group.attrs["scalingConfig"]["maxSize"] == 4
    )
    flat = str(out.nodes)
    for dropped in ("my_keypair", "eks-node", "LS0tLS1CRUdJTi1FWEFNUExF"):
        assert dropped not in flat


def test_event_source_mapping_kept() -> None:
    m = next(n for n in run_compute().nodes if n.kind == "event_source_mapping")
    assert m.attrs == {
        "EventSourceArn": "arn:aws:sqs:us-east-1:111122223333:orders",
        "FunctionArn": "arn:aws:lambda:us-east-1:111122223333:function:orders-worker",
        "State": "Enabled",
    }


def test_missing_client_is_not_called() -> None:
    lam, s_lam = stubbed("lambda")
    queue_lambda(s_lam)
    with s_lam:
        out = compute.collect({"lambda": lam}, account_id=ACCOUNT, region=REGION)
    assert out.calls["eks:ListClusters"] == "not_called"
    assert out.calls["elasticloadbalancing:DescribeLoadBalancers"] == "not_called"
    assert out.calls["lambda:ListEventSourceMappings"] == "ok"


def test_allow_list_hook_rejects_unknown_operation() -> None:
    ec2, _ = stubbed("ec2")
    with pytest.raises(AssertionError, match="not a map operation"):
        ec2.describe_instance_attribute(InstanceId="i-1234567890abcdef0", Attribute="userData")


def test_allow_list_hook_rejects_operation_missing_from_map_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cloudoptics.costmap import permissions

    monkeypatch.setattr(permissions, "MAP_ACTIONS", frozenset())
    monkeypatch.setattr("costmap_stub.MAP_ACTIONS", frozenset())
    ec2, _ = stubbed("ec2")
    with pytest.raises(AssertionError, match="not in MAP_ACTIONS"):
        ec2.describe_vpcs()


def test_failures_log_only_action_and_code(caplog: pytest.LogCaptureFixture) -> None:
    ec2, stubber = stubbed("ec2")
    stubber.add_client_error(
        "describe_vpcs", "AccessDenied", "not authorized for 111122223333",
        403,
        expected_params={"MaxResults": 1000},
    )  # fmt: skip
    out = Collected()
    with stubber, caplog.at_level("WARNING", logger="cloudoptics.costmap.model"):
        model.paged(
            out,
            "ec2:DescribeVpcs",
            ec2.describe_vpcs,
            "Vpcs",
            "NextToken",
            "NextToken",
            MaxResults=1000,
        )
    assert "ec2:DescribeVpcs: denied (AccessDenied)" in caplog.text
    assert "111122223333" not in caplog.text and "not authorized" not in caplog.text
