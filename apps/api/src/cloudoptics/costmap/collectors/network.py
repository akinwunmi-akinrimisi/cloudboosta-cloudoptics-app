"""EC2 and VPC collector for one Region (ADR-023 section 1, "EC2 / VPC" row).

Keeps ids, CIDRs, AZ, state, type, architecture, platform, tags, security group ids, an
instance's count of disks other than its root disk, and the ENI fields that say who owns an
interface. Never calls DescribeInstanceAttribute or launch template reads (user data), and
drops everything outside the allow-lists below. DescribeRegions is the caller's job (it picks
which Regions to scan), not a per-Region call.
"""

from __future__ import annotations

from typing import Any

from cloudoptics.costmap.model import (
    Collected,
    MapNodeRecord,
    keep,
    node_id,
    paged,
    partition_for,
    tags_of,
)

# Largest documented MaxResults per call (EC2 API Reference and botocore models, read 15 Dec 2026).
# Using it keeps EC2 on the larger token bucket. DescribeInstances and DescribeVolumes document no
# range; 1000 and 500 are inside the range their sibling calls document, and are confirmed in
# real-account test T10. Never combined with explicit ids (EC2 rejects that); we pass no ids.
MAX_RESULTS: dict[str, int] = {
    "DescribeVpcs": 1000,
    "DescribeSubnets": 1000,
    "DescribeRouteTables": 100,
    "DescribeInternetGateways": 1000,
    "DescribeEgressOnlyInternetGateways": 255,
    "DescribeNatGateways": 1000,
    "DescribeVpcEndpoints": 1000,
    "DescribeVpcPeeringConnections": 1000,
    "DescribeTransitGatewayAttachments": 1000,
    "DescribeSecurityGroups": 1000,
    "DescribeSecurityGroupRules": 1000,
    "DescribeNetworkInterfaces": 1000,
    "DescribeInstances": 1000,
    "DescribeVolumes": 500,
}


def instance_attrs(i: dict[str, Any]) -> dict[str, Any]:
    """The kept fields of one DescribeInstances instance. ``NonRootVolumes`` counts the
    ``BlockDeviceMapping`` entries whose ``DeviceName`` is not the instance's ``rootDeviceName``
    (EC2 API Reference, Instance, read 22 Dec 2026: "BlockDeviceMapping.N - Any block device
    mapping entries for the instance."; "rootDeviceName - The device name of the root device
    volume"). Without either field the count is left out: unknown, never 0 (#174 review B1).
    ``RootVolumeId`` is the EBS volume of the root device's mapping (plan Task 25).
    ``Platform`` ("This value is ``windows`` for Windows instances; otherwise, it is empty.") and
    ``PlatformDetails`` (the AMI billing field, such as "Linux/UNIX") are kept when present, for
    ``instance_facts.platform`` (EC2 API Reference, Instance, read 23 Dec 2026)."""
    attrs = keep(
        i, ("InstanceType", "Architecture", "SubnetId", "VpcId", "Platform", "PlatformDetails")
    )
    if i.get("State", {}).get("Name"):
        attrs["State"] = i["State"]["Name"]
    attrs["SecurityGroupIds"] = [
        g["GroupId"] for g in i.get("SecurityGroups", []) if g.get("GroupId")
    ]
    root = i.get("RootDeviceName")
    mappings = i.get("BlockDeviceMappings")
    if root and isinstance(mappings, list):
        attrs["NonRootVolumes"] = sum(1 for m in mappings if m.get("DeviceName") != root)
        # InstanceBlockDeviceMapping: "deviceName", and "ebs" (EbsInstanceBlockDevice) with
        # "volumeId" (EC2 API Reference, read 23 Dec 2026): the root disk M16 prices (Task 25).
        volume = next(
            (
                (m.get("Ebs") or {}).get("VolumeId")
                for m in mappings
                if m.get("DeviceName") == root and isinstance(m.get("Ebs"), dict)
            ),
            None,
        )
        if volume:
            attrs["RootVolumeId"] = volume
    return attrs


ROUTE_FIELDS = (
    "DestinationCidrBlock",
    "DestinationIpv6CidrBlock",
    "DestinationPrefixListId",
    "GatewayId",
    "NatGatewayId",
    "TransitGatewayId",
    "VpcPeeringConnectionId",
    "EgressOnlyInternetGatewayId",
    "InstanceId",
    "NetworkInterfaceId",
    "LocalGatewayId",
    "CarrierGatewayId",
    "CoreNetworkArn",
    "State",
)
RULE_FIELDS = (
    "IsEgress",
    "IpProtocol",
    "FromPort",
    "ToPort",
    "CidrIpv4",
    "CidrIpv6",
    "PrefixListId",
)


def _arn(account_id: str, region: str, kind: str, native_id: str) -> str:
    return f"arn:{partition_for(region)}:ec2:{region}:{account_id}:{kind}/{native_id}"


def _node(
    account_id: str,
    region: str,
    kind: str,
    native_id: str,
    item: dict[str, Any],
    attrs: dict[str, Any],
    *,
    arn_kind: str | None = None,
    **where: str | None,
) -> MapNodeRecord:
    tags = tags_of(item.get("Tags"))
    return MapNodeRecord(
        node_id=node_id(account_id, region, native_id),
        kind=kind,
        native_id=native_id,
        account_id=account_id,
        region=region,
        arn=_arn(account_id, region, arn_kind, native_id) if arn_kind else None,
        name=tags.get("Name"),
        tags=tags,
        attrs=attrs,
        **where,
    )


def _association(item: dict[str, Any]) -> dict[str, Any]:
    kept = keep(item, ("SubnetId", "GatewayId", "Main"))
    state = (item.get("AssociationState") or {}).get("State")
    if state:
        kept["AssociationState"] = {"State": state}
    return kept


def _call(
    ec2: Any, out: Collected, op: str, method: str, key: str, **kw: Any
) -> list[dict[str, Any]]:
    args = dict(kw)
    if op in MAX_RESULTS:
        args["MaxResults"] = MAX_RESULTS[op]
    return paged(out, f"ec2:{op}", getattr(ec2, method), key, "NextToken", "NextToken", **args)


def collect(ec2: Any, *, account_id: str, region: str) -> Collected:
    out = Collected()
    nodes = out.nodes
    a, r = account_id, region

    for z in _call(
        ec2, out, "DescribeAvailabilityZones", "describe_availability_zones", "AvailabilityZones"
    ):
        nodes.append(
            _node(
                a,
                r,
                "az",
                z["ZoneName"],
                {},
                keep(z, ("ZoneId", "State", "ZoneType")),
                az=z["ZoneName"],
            )
        )

    for v in _call(ec2, out, "DescribeVpcs", "describe_vpcs", "Vpcs"):
        nodes.append(
            _node(
                a,
                r,
                "vpc",
                v["VpcId"],
                v,
                keep(v, ("CidrBlock", "IsDefault", "State")),
                arn_kind="vpc",
                vpc_id=v["VpcId"],
            )
        )

    for s in _call(ec2, out, "DescribeSubnets", "describe_subnets", "Subnets"):
        attrs = keep(s, ("CidrBlock", "MapPublicIpOnLaunch", "State", "AvailabilityZoneId"))
        nodes.append(
            _node(
                a,
                r,
                "subnet",
                s["SubnetId"],
                s,
                attrs,
                arn_kind="subnet",
                az=s.get("AvailabilityZone"),
                vpc_id=s.get("VpcId"),
                subnet_id=s["SubnetId"],
            )
        )

    for rt in _call(ec2, out, "DescribeRouteTables", "describe_route_tables", "RouteTables"):
        attrs = {
            "Routes": [keep(x, ROUTE_FIELDS) for x in rt.get("Routes", [])],
            "Associations": [_association(x) for x in rt.get("Associations", [])],
        }
        nodes.append(
            _node(
                a,
                r,
                "route_table",
                rt["RouteTableId"],
                rt,
                attrs,
                arn_kind="route-table",
                vpc_id=rt.get("VpcId"),
            )
        )

    for g in _call(
        ec2, out, "DescribeInternetGateways", "describe_internet_gateways", "InternetGateways"
    ):
        vpcs = [x["VpcId"] for x in g.get("Attachments", []) if x.get("VpcId")]
        nodes.append(
            _node(
                a,
                r,
                "igw",
                g["InternetGatewayId"],
                g,
                {"VpcIds": vpcs},
                arn_kind="internet-gateway",
                vpc_id=vpcs[0] if vpcs else None,
            )
        )

    for g in _call(
        ec2,
        out,
        "DescribeEgressOnlyInternetGateways",
        "describe_egress_only_internet_gateways",
        "EgressOnlyInternetGateways",
    ):
        vpcs = [x["VpcId"] for x in g.get("Attachments", []) if x.get("VpcId")]
        nodes.append(
            _node(
                a,
                r,
                "eigw",
                g["EgressOnlyInternetGatewayId"],
                g,
                {"VpcIds": vpcs},
                arn_kind="egress-only-internet-gateway",
                vpc_id=vpcs[0] if vpcs else None,
            )
        )

    for n in _call(ec2, out, "DescribeNatGateways", "describe_nat_gateways", "NatGateways"):
        # AvailabilityMode zonal or regional, and AutoProvisionZones (regional only: AWS
        # manages its zones); a regional one has no subnet (EC2 API Reference, NatGateway,
        # read 1 Jan 2027). The architecture moves never read a regional one as one zone's.
        attrs = keep(n, ("State", "ConnectivityType", "AvailabilityMode", "AutoProvisionZones"))
        # Allocation ids only: the public and private addresses are not needed to draw it.
        attrs["AllocationIds"] = [
            x["AllocationId"] for x in n.get("NatGatewayAddresses", []) if x.get("AllocationId")
        ]
        nodes.append(
            _node(
                a,
                r,
                "nat_gateway",
                n["NatGatewayId"],
                n,
                attrs,
                arn_kind="natgateway",
                vpc_id=n.get("VpcId"),
                subnet_id=n.get("SubnetId"),
            )
        )

    for e in _call(ec2, out, "DescribeVpcEndpoints", "describe_vpc_endpoints", "VpcEndpoints"):
        kind = "vpce_gateway" if e.get("VpcEndpointType") == "Gateway" else "vpce_interface"
        attrs = keep(e, ("ServiceName", "VpcEndpointType", "State", "SubnetIds", "RouteTableIds"))
        attrs["SecurityGroupIds"] = [x["GroupId"] for x in e.get("Groups", []) if x.get("GroupId")]
        nodes.append(
            _node(
                a,
                r,
                kind,
                e["VpcEndpointId"],
                e,
                attrs,
                arn_kind="vpc-endpoint",
                vpc_id=e.get("VpcId"),
            )
        )

    for p in _call(
        ec2,
        out,
        "DescribeVpcPeeringConnections",
        "describe_vpc_peering_connections",
        "VpcPeeringConnections",
    ):
        attrs = {
            "Status": (p.get("Status") or {}).get("Code"),
            "RequesterVpc": keep(p.get("RequesterVpcInfo") or {}, ("VpcId", "Region", "CidrBlock")),
            "AccepterVpc": keep(p.get("AccepterVpcInfo") or {}, ("VpcId", "Region", "CidrBlock")),
        }
        nodes.append(
            _node(
                a,
                r,
                "vpc_peering",
                p["VpcPeeringConnectionId"],
                p,
                keep(attrs, attrs),
                arn_kind="vpc-peering-connection",
            )
        )

    for t in _call(
        ec2,
        out,
        "DescribeTransitGatewayAttachments",
        "describe_transit_gateway_attachments",
        "TransitGatewayAttachments",
    ):
        attrs = keep(t, ("TransitGatewayId", "ResourceType", "ResourceId", "State"))
        nodes.append(
            _node(
                a,
                r,
                "tgw_attachment",
                t["TransitGatewayAttachmentId"],
                t,
                attrs,
                arn_kind="transit-gateway-attachment",
                vpc_id=t.get("ResourceId") if t.get("ResourceType") == "vpc" else None,
            )
        )

    rules_by_group: dict[str, list[dict[str, Any]]] = {}
    rules = _call(
        ec2,
        out,
        "DescribeSecurityGroupRules",
        "describe_security_group_rules",
        "SecurityGroupRules",
    )
    for rule in rules:
        kept = keep(rule, RULE_FIELDS)
        ref = (rule.get("ReferencedGroupInfo") or {}).get("GroupId")
        if ref:
            kept["ReferencedGroupId"] = ref
        rules_by_group.setdefault(rule["GroupId"], []).append(kept)
    for g in _call(
        ec2, out, "DescribeSecurityGroups", "describe_security_groups", "SecurityGroups"
    ):
        attrs = keep(g, ("GroupName",))
        attrs["Rules"] = rules_by_group.get(g["GroupId"], [])
        nodes.append(
            _node(
                a,
                r,
                "security_group",
                g["GroupId"],
                g,
                attrs,
                arn_kind="security-group",
                vpc_id=g.get("VpcId"),
            )
        )

    for n in _call(
        ec2, out, "DescribeNetworkInterfaces", "describe_network_interfaces", "NetworkInterfaces"
    ):
        # Status (available | associated | attaching | in-use | detaching): stage 3 counts
        # running interfaces when it splits a NAT gateway (EC2 NetworkInterface, 16 Dec 2026).
        attrs = keep(
            n,
            (
                "InterfaceType",
                "RequesterManaged",
                "SubnetId",
                "VpcId",
                "PrivateIpAddress",
                "Status",
            ),
        )
        attachment = keep(n.get("Attachment") or {}, ("InstanceId",))
        if attachment:
            attrs["Attachment"] = attachment
        attrs["Groups"] = [g["GroupId"] for g in n.get("Groups", []) if g.get("GroupId")]
        nodes.append(
            _node(
                a,
                r,
                "eni",
                n["NetworkInterfaceId"],
                {"Tags": n.get("TagSet")},
                attrs,
                arn_kind="network-interface",
                az=n.get("AvailabilityZone"),
                vpc_id=n.get("VpcId"),
                subnet_id=n.get("SubnetId"),
            )
        )

    instances = _call(ec2, out, "DescribeInstances", "describe_instances", "Reservations")
    for res in instances:
        for i in res.get("Instances", []):
            attrs = instance_attrs(i)
            nodes.append(
                _node(
                    a,
                    r,
                    "ec2_instance",
                    i["InstanceId"],
                    i,
                    attrs,
                    arn_kind="instance",
                    az=(i.get("Placement") or {}).get("AvailabilityZone"),
                    vpc_id=i.get("VpcId"),
                    subnet_id=i.get("SubnetId"),
                )
            )

    for v in _call(ec2, out, "DescribeVolumes", "describe_volumes", "Volumes"):
        attrs = keep(v, ("VolumeType", "Size", "Iops", "Throughput", "State"))
        attrs["InstanceIds"] = [
            x["InstanceId"] for x in v.get("Attachments", []) if x.get("InstanceId")
        ]
        nodes.append(
            _node(
                a,
                r,
                "ebs_volume",
                v["VolumeId"],
                v,
                attrs,
                arn_kind="volume",
                az=v.get("AvailabilityZone"),
            )
        )

    for ip in _call(ec2, out, "DescribeAddresses", "describe_addresses", "Addresses"):
        if not ip.get("AllocationId"):
            continue  # an EC2-Classic address has only the IP itself as id: not drawn
        attrs = keep(ip, ("Domain", "InstanceId", "NetworkInterfaceId"))
        nodes.append(
            _node(a, r, "elastic_ip", ip["AllocationId"], ip, attrs, arn_kind="elastic-ip")
        )

    return out
