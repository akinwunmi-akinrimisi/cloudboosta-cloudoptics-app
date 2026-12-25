"""Fixed, dated facts the location page shows (ADR-035): which bill lines hold stored data, which
services each planner location offers, and the rule texts we have read.

**Storage and databases (LOC AC2).** A bill line holds stored data when its service is one of
``STORES`` or it is an EBS line of Amazon EC2 (usage type ``EBS:...``, as AWS bills volumes and
snapshots). Service codes are the Price List's (each answered its ``region_index.json`` on
25 Dec 2026, https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<code>/current/region_index.json).

**Where each service runs (region planner).** Regions: a service is offered where AWS publishes
its prices for that Region (the same region indexes, read 25 Dec 2026; publication dates 10 to
24 Dec 2026). Lagos Local Zone: the Africa table of
https://aws.amazon.com/about-aws/global-infrastructure/localzones/features/ (read 25 Dec 2026):
EC2 "T3, C5, R5, G4dn, and M5 instances", EBS "gp2 volume type", ELB "ALB", ECS, EKS and VPC
ticked; RDS, S3, ElastiCache, FSx, EMR and NAT Gateway not ticked. The same page: "connect to
services such as Amazon DynamoDB and AWS Lambda in the AWS Region", so a service the zone does
not offer runs in its parent Region, Africa (Cape Town). A service none of these sources covers
is "couldn't check", never "available".

**Rule texts (LOC AC3).** Linked only after we fetched and read the official text; the date is
the read date. Each ``says`` is a quotation from the text itself, not advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from cloudoptics.costmap.options.rates import bare_usage_type

StoreKind = Literal["storage", "database"]

STORES: dict[str, tuple[str, StoreKind]] = {
    "AmazonS3": ("Amazon S3", "storage"),
    "AmazonGlacier": ("Amazon S3 Glacier", "storage"),
    "AmazonEFS": ("Amazon EFS", "storage"),
    "AmazonFSx": ("Amazon FSx", "storage"),
    "AWSBackup": ("AWS Backup", "storage"),
    "AmazonRDS": ("Amazon RDS", "database"),
    "AmazonDynamoDB": ("Amazon DynamoDB", "database"),
    "AmazonElastiCache": ("Amazon ElastiCache", "database"),
    "AmazonRedshift": ("Amazon Redshift", "database"),
    "AmazonDocDB": ("Amazon DocumentDB", "database"),
    "AmazonNeptune": ("Amazon Neptune", "database"),
    "AmazonMemoryDB": ("Amazon MemoryDB", "database"),
    "AmazonES": ("Amazon OpenSearch Service", "database"),
}
EBS: tuple[str, StoreKind] = ("Amazon EBS", "storage")


def store_of(service_code: str, usage_type: str | None) -> tuple[str, StoreKind] | None:
    """The stored-data service a bill line belongs to, or ``None`` (compute, network, ...)."""
    if service_code == "AmazonEC2":
        return EBS if bare_usage_type(usage_type or "").startswith("ebs:") else None
    return STORES.get(service_code)


# --- The region planner's locations (PRD v2 6a) -------------------------------------------------

CAPE_TOWN = "af-south-1"
LAGOS = "af-south-1-los-1"
#: The Europe Region (ADR-035 §4): among the Europe Regions compared, Ireland lists the lowest
#: S3 Standard storage and request prices (Price List of 14 Dec 2026: 0.023 / 0.0000050 USD
#: against London 0.024 / 0.0000053 and Frankfurt 0.0245 / 0.0000054), needs no opt-in, and
#: lists a price for every service checked (COST07-BP02, SUS01-BP01).
EUROPE = "eu-west-1"
LOCATIONS: tuple[str, ...] = (CAPE_TOWN, LAGOS, EUROPE)
WHY: dict[str, str] = {
    CAPE_TOWN: "The AWS Region nearest Nigeria and Kenya.",
    LAGOS: "The only AWS location in Nigeria: a Local Zone of Africa (Cape Town).",
    EUROPE: (
        "The Europe Region with the lowest AWS list prices of those we compared "
        "(Ireland, London, Frankfurt), on by default in every AWS account."
    ),
}

Status = Literal["here", "parent", "no", "couldnt_check"]
STATUS_TEXT: dict[Status, str] = {
    "here": "Offered here",
    "parent": "Runs in Africa (Cape Town)",
    "no": "Not offered",
    "couldnt_check": "Couldn't check",
}

#: family -> (label, Price List service code or None). The family of a bill line is
#: ``family_of``; its availability is read against the sources above.
FAMILIES: dict[str, tuple[str, str | None]] = {
    "ec2": ("EC2 servers", "AmazonEC2"),
    "ebs": ("EBS disks", "AmazonEC2"),
    "nat": ("NAT gateways", "AmazonEC2"),
    "data_transfer": ("Data transfer", "AWSDataTransfer"),
    "elb": ("Load balancers", "AWSELB"),
    "s3": ("Amazon S3", "AmazonS3"),
    "glacier": ("Amazon S3 Glacier", "AmazonGlacier"),
    "efs": ("Amazon EFS", "AmazonEFS"),
    "fsx": ("Amazon FSx", "AmazonFSx"),
    "backup": ("AWS Backup", "AWSBackup"),
    "rds": ("Amazon RDS", "AmazonRDS"),
    "dynamodb": ("Amazon DynamoDB", "AmazonDynamoDB"),
    "elasticache": ("Amazon ElastiCache", "AmazonElastiCache"),
    "redshift": ("Amazon Redshift", "AmazonRedshift"),
    "docdb": ("Amazon DocumentDB", "AmazonDocDB"),
    "neptune": ("Amazon Neptune", "AmazonNeptune"),
    "memorydb": ("Amazon MemoryDB", "AmazonMemoryDB"),
    "opensearch": ("Amazon OpenSearch Service", "AmazonES"),
    "lambda": ("AWS Lambda", "AWSLambda"),
    "ecs": ("Amazon ECS and Fargate", "AmazonECS"),
    "eks": ("Amazon EKS", "AmazonEKS"),
    "sqs": ("Amazon SQS", "AWSQueueService"),
    "sns": ("Amazon SNS", "AmazonSNS"),
    "apigateway": ("Amazon API Gateway", "AmazonApiGateway"),
    "vpc": ("Amazon VPC", "AmazonVPC"),
    "cloudwatch": ("Amazon CloudWatch", "AmazonCloudWatch"),
}
_BY_SERVICE = {
    code: key for key, (_, code) in FAMILIES.items() if code and key not in ("ebs", "nat")
}

#: Price List region indexes read 25 Dec 2026: the service codes listed for each Region.
_LISTED: dict[str, frozenset[str]] = {
    CAPE_TOWN: frozenset(
        {
            "AmazonEC2", "AWSDataTransfer", "AWSELB", "AmazonS3", "AmazonGlacier", "AmazonEFS",
            "AmazonFSx", "AWSBackup", "AmazonRDS", "AmazonDynamoDB", "AmazonElastiCache",
            "AmazonRedshift", "AmazonDocDB", "AmazonNeptune", "AmazonES", "AWSLambda",
            "AmazonECS", "AmazonEKS", "AWSQueueService", "AmazonSNS", "AmazonApiGateway",
            "AmazonVPC", "AmazonCloudWatch",
        }
    ),
    EUROPE: frozenset(
        {
            "AmazonEC2", "AWSDataTransfer", "AWSELB", "AmazonS3", "AmazonGlacier", "AmazonEFS",
            "AmazonFSx", "AWSBackup", "AmazonRDS", "AmazonDynamoDB", "AmazonElastiCache",
            "AmazonRedshift", "AmazonDocDB", "AmazonNeptune", "AmazonMemoryDB", "AmazonES",
            "AWSLambda", "AmazonECS", "AmazonEKS", "AWSQueueService", "AmazonSNS",
            "AmazonApiGateway", "AmazonVPC", "AmazonCloudWatch",
        }
    ),
}  # fmt: skip
#: Every service code whose Region index we read (a code not here is "couldn't check").
_CHECKED = _LISTED[EUROPE] | {"AmazonMemoryDB"}

#: The Lagos Local Zone (features page, Africa table, read 25 Dec 2026). "here": ticked;
#: "parent": not ticked, so it runs in Africa (Cape Town). Families the page does not name run
#: in the Region too ("Access Regional services").
_LAGOS_HERE = frozenset({"ec2", "ebs", "elb", "ecs", "eks", "vpc", "data_transfer"})
LAGOS_NOTE: dict[str, str] = {
    "ec2": "T3, C5, R5, G4dn and M5 servers only",
    "ebs": "gp2 disks only",
    "elb": "Application Load Balancer only",
    "data_transfer": "Priced for this zone in the AWS Price List",
}

SOURCE_REGIONS = "AWS Price List, read 25 Dec 2026"
SOURCE_LAGOS = "AWS Local Zones features page, read 25 Dec 2026"


def family_of(service_code: str, usage_type: str) -> str:
    """The planner family of a bill line (its service code when it is none of ``FAMILIES``)."""
    bare = bare_usage_type(usage_type)
    if service_code == "AmazonEC2":
        if bare.startswith("ebs:"):
            return "ebs"
        if bare.startswith("natgateway-"):
            return "nat"
        if "bytes" in bare and ("out" in bare or "in-" in bare or "regional" in bare):
            return "data_transfer"
        return "ec2"
    return _BY_SERVICE.get(service_code, service_code)


def label_of(family: str) -> str:
    return FAMILIES[family][0] if family in FAMILIES else family


def availability(location: str, family: str) -> tuple[Status, str]:
    """Whether ``family`` is offered at ``location``, and the source that says so."""
    code = FAMILIES[family][1] if family in FAMILIES else family
    if location == LAGOS:
        if family in _LAGOS_HERE:
            return "here", LAGOS_NOTE.get(family, SOURCE_LAGOS)
        if code in _LISTED[CAPE_TOWN]:
            return "parent", SOURCE_LAGOS
        return ("no" if code in _CHECKED else "couldnt_check"), SOURCE_REGIONS
    if code is None or code not in _CHECKED:
        return "couldnt_check", "Not in the sources we read"
    return ("here" if code in _LISTED[location] else "no"), SOURCE_REGIONS


# --- Rule texts (LOC AC3) -----------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    key: str
    title: str
    publisher: str
    #: ``None`` until the official text has been read: the page then says "rule text not yet
    #: reviewed" and links nothing.
    url: str | None
    read_on: date | None
    says: str | None


READ = date(2026, 12, 25)
RULES: tuple[Rule, ...] = (
    Rule(
        "cbn-2026-06-15",
        "Circular PSS/DIR/PUB/CIR/001/004 (15 June 2026): market structure, data localisation, "
        "beneficial ownership and oversight in the Nigeria payments system",
        "Central Bank of Nigeria",
        "https://www.cbn.gov.ng/Out/2026/CCD/CIRCULAR%20ON%20INTRODUCTION%20OF%20MARKET%20"
        "STRUCTURE%20REQUIREMENTS,%20DATA%20LOCALISATION,%20ULTIMATE%20BENEFICIAL%20OWNERSHIP%20"
        "DISCLOSURE,%20AND%20SYSTEMIC%20OVERSIGHT%20MEASURES%20IN%20THE%20NIGERIA%20PAYMENTS%20"
        "SYSTEM.pdf",
        READ,
        "Paragraph 2: payments transaction data generated within Nigeria are stored and managed "
        "in Nigeria; full compliance effective January 1, 2027.",
    ),
    Rule(
        "cbn-faq-2026-11-04",
        "Frequently asked questions on the data localisation circular (updated 4 November 2026)",
        "Central Bank of Nigeria",
        "https://www.cbn.gov.ng/Out/2026/CCD/FAQ%20Data%20Localisation%20Updated%2004-11-2026.pdf",
        READ,
        "Question 7: backup environments, disaster recovery sites, archives and replicated "
        "databases should all be located within Nigeria. The FAQ says the circular prevails.",
    ),
    Rule(
        "ndpa-2023",
        "Nigeria Data Protection Act, 2023 (Act No. 37), Part VIII, sections 41 to 43",
        "Nigeria Data Protection Commission",
        "https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf",
        READ,
        "Section 41: personal data is transferred from Nigeria to another country only with an "
        "adequate level of protection or under section 43, and the basis is recorded.",
    ),
    Rule(
        "ke-dpa-2019",
        "Data Protection Act, 2019 (No. 24 of 2019), Part VI, sections 48 to 50, as published "
        "in 2019 (later amendments not checked)",
        "Office of the Data Protection Commissioner, Kenya",
        "https://www.odpc.go.ke/wp-content/uploads/2024/02/TheDataProtectionAct__No24of2019.pdf",
        READ,
        "Section 50: the Cabinet Secretary may prescribe processing that shall only be effected "
        "through a server or a data centre located in Kenya.",
    ),
    Rule(
        "ke-regs-2021",
        "Data Protection (General) Regulations, 2021 (Legal Notice 263), regulation 26",
        "Office of the Data Protection Commissioner, Kenya",
        "https://www.odpc.go.ke/wp-content/uploads/2024/03/THE-DATA-PROTECTION-GENERAL-REGULATIONS-2021-1.pdf",
        READ,
        "Regulation 26: processing for the listed strategic interests of the state is done "
        "through a server and data centre in Kenya, or keeps at least one serving copy there.",
    ),
    # Found on ndpc.gov.ng on 25 Dec 2026 but not read: listed so nobody takes the list above
    # for every rule that applies (founder action in ADR-035).
    Rule(
        "ndpa-gaid-2025",
        "Nigeria Data Protection Act General Application and Implementation Directive, 2025",
        "Nigeria Data Protection Commission",
        None,
        None,
        None,
    ),
)
