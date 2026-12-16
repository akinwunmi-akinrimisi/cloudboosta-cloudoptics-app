"""The optional NAT gateway cost allocation template (founder O1, cost map stage 3 PR B).

The customer runs it in their own account, for one NAT gateway, if they want AWS to split the
gateway's traffic by network interface. Cloudoptics never applies it. It is separate from the
access stack, holds no IAM role and grants no permission, and is served like the other
templates. Resource and property names: AWS CloudFormation template reference,
AWS::EC2::FcaPolicy and AWS::EC2::FcaPolicyAssociation, and the VPC user guide's "Allocate NAT
gateway costs" example (read 16 Dec 2026).
"""

from pathlib import Path

from test_cloudformation import TEMPLATES, load

NAME = "nat-cost-allocation.yaml"
REPO = TEMPLATES.parents[1]


def test_only_the_policy_and_its_association() -> None:
    t = load(NAME)
    assert {r["Type"] for r in t["Resources"].values()} == {
        "AWS::EC2::FcaPolicy",
        "AWS::EC2::FcaPolicyAssociation",
    }
    assert len(t["Resources"]) == 2  # no IAM role, no Lambda, nothing else


def test_policy_splits_nat_traffic_by_network_interface_with_showback() -> None:
    props = load(NAME)["Resources"]["NatCostAllocationPolicy"]["Properties"]
    assert props["NetworkResourceType"] == "natgw"
    # eni: the granularity our join reads (ADR-023, T12); both NAT charges for data.
    assert props["NatFcaPolicyDocument"] == {
        "ReportingGranularity": ["eni"],
        "Dimensions": ["data-transfer", "data-processing"],
    }
    assert props["ShowBackEnabled"] is True


def test_association_uses_the_policy_id_not_its_arn() -> None:
    # Ref on AWS::EC2::FcaPolicy returns the ARN; FcaPolicyId must match ^fcap-[a-f0-9]{17}$.
    props = load(NAME)["Resources"]["NatCostAllocationAssociation"]["Properties"]
    assert props["FcaPolicyId"] == {"GetAtt": "NatCostAllocationPolicy.FcaPolicyId"}
    assert props["NetworkResourceId"] == {"Ref": "NatGatewayId"}
    assert "NetworkResourceScopeType" not in props  # one NAT gateway, not an account or VPC


def test_one_nat_gateway_parameter() -> None:
    params = load(NAME)["Parameters"]
    assert set(params) == {"NatGatewayId"}
    assert params["NatGatewayId"]["AllowedPattern"] == "^nat-[0-9a-f]{8,17}$"


def test_served_like_the_other_templates_and_documented() -> None:
    for script in ("apps/site/scripts/copy-templates.mjs", "apps/web/scripts/copy-templates.mjs"):
        assert f"'{NAME}'" in (REPO / script).read_text(encoding="utf-8"), script
    bootstrap = (REPO / "infra" / "aws" / "bootstrap.py").read_text(encoding="utf-8")
    upload = bootstrap[bootstrap.index("def upload_templates") :]
    assert f'"{NAME}"' in upload[: upload.index("\ndef ")]
    doc = (REPO / "docs" / "aws-map-permissions.md").read_text(encoding="utf-8")
    assert NAME in doc and "AWS::EC2::FcaPolicy" in doc


def test_the_access_stack_does_not_carry_it() -> None:
    access = (TEMPLATES / "cloudoptics-access.yaml").read_text(encoding="utf-8")
    assert "FcaPolicy" not in access
    for path in Path(REPO / "apps" / "api" / "src").rglob("*.py"):
        assert "FcaPolicy" not in path.read_text(encoding="utf-8"), path


# The handler permissions of the two resource types, from the CloudFormation resource schemas
# (aws-ec2-fcapolicy.json, aws-ec2-fcapolicyassociation.json in
# https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip, read 16 Dec 2026).
# CloudFormation calls these as the person running the stack (no service role): create and read
# back, update, and delete on rollback or when the stack is deleted.
HANDLER_PERMISSIONS = {
    "AWS::EC2::FcaPolicy": {
        "create": ["ec2:CreateNetworkingFlexCostAllocationPolicy", "ec2:CreateTags"],
        "read": ["ec2:DescribeNetworkingFlexCostAllocationPolicies"],
        "update": [
            "ec2:ModifyNetworkingFlexCostAllocationPolicy",
            "ec2:DescribeNetworkingFlexCostAllocationPolicies",
            "ec2:CreateTags",
            "ec2:DeleteTags",
        ],
        "delete": ["ec2:DeleteNetworkingFlexCostAllocationPolicies"],
    },
    "AWS::EC2::FcaPolicyAssociation": {
        "create": [
            "ec2:AssociateNetworkingFlexCostAllocationPolicy",
            "ec2:DescribeInstances",
            "ec2:DescribeNatGateways",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcPeeringConnections",
            "ec2:DescribeVpcs",
        ],
        "read": ["ec2:DescribeNetworkingFlexCostAllocationPolicyAssociations"],
        "delete": ["ec2:DisassociateNetworkingFlexCostAllocationPolicy"],
    },
}


def test_permissions_doc_lists_every_handler_permission() -> None:
    """Review of #149: three actions were too few for CloudFormation to read back, roll back
    and delete the stack."""
    doc = (REPO / "docs" / "aws-map-permissions.md").read_text(encoding="utf-8")
    section = doc.split("## What you change yourself", 1)[1].split("\n## ", 1)[0]
    needed = {a for handlers in HANDLER_PERMISSIONS.values() for h in handlers.values() for a in h}
    missing = sorted(a for a in needed if f"`{a}`" not in section)
    assert not missing, missing
    for stack_action in ("CreateStack", "UpdateStack", "DeleteStack"):
        assert f"`cloudformation:{stack_action}`" in section
