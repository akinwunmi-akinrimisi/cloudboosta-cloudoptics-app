"""Fixed, dated facts the location page shows (ADR-035): which bill lines hold stored data, which
services each planner location offers, and the rule texts we have read.

**Storage and databases (LOC AC2).** A bill line holds stored data when its service is one of
``STORES`` or it is an EBS line of Amazon EC2 (usage type ``EBS:...``, as AWS bills volumes and
snapshots). Service codes are the Price List's (each answered its ``region_index.json`` on
25 Dec 2026, https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<code>/current/region_index.json).

**Logs, streams and recovery (review #227 item 7).** The CBN FAQ, question 3 (read 25 Dec 2026),
counts "transaction logs", "backup repositories, replicated datasets, disaster recovery
environments, archives", "operational telemetry" and "security logs" as data. Those services are
their own group (``GROUPS``), so the storage-and-databases count keeps its meaning: CloudWatch
Logs (only the Logs usage types of ``AmazonCloudWatch``: log storage ``TimedStorage-*`` and
ingestion ``DataProcessing-Bytes`` / ``VendedLog-Bytes``, as the Africa (Cape Town) offer of
17 Dec 2026 names them; metrics, alarms and API requests store no log), Kinesis Data Streams,
MSK, Lightsail, Keyspaces (``AmazonMCS``), Timestream, Storage Gateway and Elastic Disaster
Recovery. Service codes from the Price List offer index (publication 2026-12-25,
https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json, read 25 Dec 2026).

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
the read date. Each ``says`` is a paraphrase checked against the text, with the words in single
quotes taken from it verbatim (review #227 item 8): an extract, not advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal, NamedTuple

from cloudoptics.costmap.options.rates import bare_usage_type

StoreKind = Literal["storage", "database", "logs", "stream", "recovery"]
Group = Literal["stores", "logs_streams_recovery"]
GROUPS: dict[Group, str] = {
    "stores": "Storage and databases",
    "logs_streams_recovery": "Logs, streams and recovery",
}


class Store(NamedTuple):
    name: str
    kind: StoreKind
    group: Group


def _stores(group: Group, entries: dict[str, tuple[str, StoreKind]]) -> dict[str, Store]:
    return {code: Store(name, kind, group) for code, (name, kind) in entries.items()}


STORES: dict[str, Store] = {
    **_stores(
        "stores",
        {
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
        },
    ),
    **_stores(
        "logs_streams_recovery",
        {
            "AmazonKinesis": ("Amazon Kinesis Data Streams", "stream"),
            "AmazonMSK": ("Amazon MSK", "stream"),
            "AmazonLightsail": ("Amazon Lightsail", "storage"),
            "AmazonMCS": ("Amazon Keyspaces", "database"),
            "AmazonTimestream": ("Amazon Timestream", "database"),
            "AWSStorageGateway": ("AWS Storage Gateway", "storage"),
            "AWSElasticDisasterRecovery": ("AWS Elastic Disaster Recovery", "recovery"),
        },
    ),
}
EBS = Store("Amazon EBS", "storage", "stores")
CLOUDWATCH_LOGS = Store("Amazon CloudWatch Logs", "logs", "logs_streams_recovery")
#: CloudWatch's Logs usage types (bare, lower case): storage and ingestion.
CLOUDWATCH_LOG_USAGE = ("timedstorage-", "dataprocessing-", "vendedlog-")
#: Every service code whose bill lines can hold stored data (``store_of`` decides per line).
STORE_CODES = frozenset(STORES) | {"AmazonCloudWatch"}


def store_of(service_code: str, usage_type: str | None) -> Store | None:
    """The stored-data service a bill line belongs to, or ``None`` (compute, network, metrics,
    ...)."""
    bare = bare_usage_type(usage_type or "")
    if service_code == "AmazonEC2":
        return EBS if bare.startswith("ebs:") else None
    if service_code == "AmazonCloudWatch":
        return CLOUDWATCH_LOGS if bare.startswith(CLOUDWATCH_LOG_USAGE) else None
    return STORES.get(service_code)


# --- The region planner's locations (PRD v2 6a) -------------------------------------------------

CAPE_TOWN = "af-south-1"
LAGOS = "af-south-1-los-1"
#: The Europe Region (ADR-035 §4): among the Europe Regions compared, Ireland lists the lowest
#: S3 Standard storage and request prices in every tier (Price List of 14 Dec 2026, version
#: 20261214230727: first 50 TB 0.023 USD/GB-Mo and Tier1 requests 0.0000050 USD against London
#: 0.024 / 0.0000053 and Frankfurt 0.0245 / 0.0000054), needs no opt-in, and lists a price for
#: every service checked (COST07-BP02, SUS01-BP01). Only S3 Standard was compared: the "why"
#: says so (review #227 round 2 S3).
EUROPE = "eu-west-1"
LOCATIONS: tuple[str, ...] = (CAPE_TOWN, LAGOS, EUROPE)


@dataclass(frozen=True)
class Source:
    """An official page a "why" rests on, and the day we read it."""

    title: str
    url: str
    read_on: date


@dataclass(frozen=True)
class Why:
    """Why a location is compared: only what its dated sources say (review #227 round 2 S3:
    Cape Town is not the nearest Region to Lagos or Nairobi by distance, and Ireland's lowest
    prices were S3 Standard's only)."""

    text: str
    sources: tuple[Source, ...]


READ_WHY = date(2026, 12, 25)
#: 34 Regions, af-south-1 the only one in Africa, and an opt-in one.
REGIONS_LIST = Source(
    "AWS Regions",
    "https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html",
    READ_WHY,
)
#: af-south-1 "must be enabled before you can use" it; eu-west-1 is enabled by default.
ENABLE_REGIONS = Source(
    "Enable or disable AWS Regions in your account",
    "https://docs.aws.amazon.com/accounts/latest/reference/manage-acct-regions.html",
    READ_WHY,
)
#: Lagos (af-south-1-los-1a) the only location in Nigeria; Johannesburg and Nairobi announced.
LOCAL_ZONES = Source(
    "AWS Local Zones locations",
    "https://aws.amazon.com/about-aws/global-infrastructure/localzones/locations/",
    READ_WHY,
)
#: "you must first opt-in to a Local Zone".
ZONE_OPT_IN = Source(
    "Getting started with AWS Local Zones",
    "https://docs.aws.amazon.com/local-zones/latest/ug/getting-started.html",
    READ_WHY,
)


def _s3_offer(region: str, name: str) -> Source:
    return Source(
        f"AWS Price List: Amazon S3 in {name}",
        f"https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/{region}/index.json",
        READ_WHY,
    )


WHY: dict[str, Why] = {
    CAPE_TOWN: Why(
        "The only AWS Region in Africa (AWS Regions list, read 25 Dec 2026). An opt-in Region: an "
        "account administrator must enable it before it can be used.",
        (REGIONS_LIST, ENABLE_REGIONS),
    ),
    LAGOS: Why(
        "The only AWS Region or Local Zone in Nigeria (AWS lists, read 25 Dec 2026): a Local Zone "
        "of Africa (Cape Town). An account administrator must enable Africa (Cape Town), then opt "
        "in to the Lagos zone, before it can be used.",
        (REGIONS_LIST, LOCAL_ZONES, ZONE_OPT_IN),
    ),
    EUROPE: Why(
        "Lowest S3 Standard list prices of those compared: Ireland, London and Frankfurt (AWS "
        "Price List of 14 Dec 2026, read 25 Dec 2026). On by default in every AWS account.",
        (
            _s3_offer("eu-west-1", "Europe (Ireland)"),
            _s3_offer("eu-west-2", "Europe (London)"),
            _s3_offer("eu-central-1", "Europe (Frankfurt)"),
            REGIONS_LIST,
        ),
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
    "ebs_snapshot": ("EBS snapshots", "AmazonEC2"),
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
    code: key
    for key, (_, code) in FAMILIES.items()
    if code and key not in ("ebs", "ebs_snapshot", "nat")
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
#: in the Region too ("Access Regional services"). EBS snapshots: "By default, snapshots of
#: Amazon EBS volumes in a Local Zone are stored in Amazon S3 in the parent Region", and local
#: snapshots need a zone that offers S3 (EBS user guide, "Local snapshots in Local Zones", read
#: 25 Dec 2026), which Lagos does not: they stay in Africa (Cape Town).
_LAGOS_HERE = frozenset({"ec2", "ebs", "elb", "ecs", "eks", "vpc", "data_transfer"})
LAGOS_NOTE: dict[str, str] = {
    "ec2": "T3, C5, R5, G4dn and M5 servers only",
    "ebs": "gp2 disks only; snapshots are kept in Africa (Cape Town)",
    "elb": "Application Load Balancer only",
    "data_transfer": "Priced for this zone in the AWS Price List",
}

SOURCE_REGIONS = "AWS Price List, read 25 Dec 2026"
SOURCE_LAGOS = "AWS Local Zones features page, read 25 Dec 2026"
SOURCE_SNAPSHOTS = (
    "Snapshots are kept in Africa (Cape Town): Amazon EBS user guide, read 25 Dec 2026"
)


def family_of(service_code: str, usage_type: str) -> str:
    """The planner family of a bill line (its service code when it is none of ``FAMILIES``)."""
    bare = bare_usage_type(usage_type)
    if service_code == "AmazonEC2":
        if bare.startswith("ebs:snapshot"):
            return "ebs_snapshot"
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
        if family == "ebs_snapshot":
            return "parent", SOURCE_SNAPSHOTS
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
        "Paragraph 2: 'All Financial Institutions and participants facilitating payments within "
        "Nigeria shall ensure that payments transaction data generated within Nigeria are stored "
        "and managed in Nigeria'; affected financial institutions must fully comply from "
        "1 January 2027. Addressed to banks, payment service providers and other licensed "
        "operators in the Nigerian payments system.",
    ),
    Rule(
        "cbn-faq",
        "Frequently asked questions and answers on the data localisation circular issued on "
        "June 15, 2026",
        "Central Bank of Nigeria",
        "https://www.cbn.gov.ng/Out/2026/CCD/FAQ%20Data%20Localisation%20Updated%2004-11-2026.pdf",
        READ,
        "Question 7: 'Backup environments, disaster recovery sites, archives, business "
        "continuity repositories, and replicated databases should all be located within "
        "Nigeria.' The FAQ says it does not override the circular or any applicable law.",
    ),
    Rule(
        "ndpa-2023",
        "Nigeria Data Protection Act, 2023 (Act No. 37), Part VIII, sections 41 to 43",
        "Nigeria Data Protection Commission",
        "https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf",
        READ,
        "Section 41: a data controller or processor shall not transfer personal data from "
        "Nigeria to another country unless the recipient is subject to a law, binding corporate "
        "rules, contractual clauses, code of conduct or certification giving an adequate level "
        "of protection, or a section 43 condition applies; the basis and the adequacy must be "
        "recorded.",
    ),
    Rule(
        "ke-dpa-2019",
        "Data Protection Act, 2019 (No. 24 of 2019), Part VI, sections 48 to 50, as published "
        "in 2019 (later amendments not checked)",
        "Office of the Data Protection Commissioner, Kenya",
        "https://www.odpc.go.ke/wp-content/uploads/2024/02/TheDataProtectionAct__No24of2019.pdf",
        READ,
        "Sections 48-49: personal data may leave Kenya only with proof to the Data Commissioner "
        "of appropriate safeguards or where necessary for a listed purpose; sensitive personal "
        "data only with the data subject's consent and confirmed safeguards. Section 50: the "
        "Cabinet Secretary may prescribe, for strategic interests of the state or protection of "
        "revenue, processing done only through a server or data centre in Kenya.",
    ),
    Rule(
        "ke-regs-2021",
        "Data Protection (General) Regulations, 2021 (Legal Notice 263), regulation 26",
        "Office of the Data Protection Commissioner, Kenya",
        "https://www.odpc.go.ke/wp-content/uploads/2024/03/THE-DATA-PROTECTION-GENERAL-REGULATIONS-2021-1.pdf",
        READ,
        "Regulation 26: personal data processed for strategic interests of the state, which "
        "include civil registration, elections, public finance systems, protected computer "
        "systems, basic education and primary or secondary health care, shall be processed "
        "through a server and data centre in Kenya, or at least one serving copy stored in a "
        "data centre in Kenya.",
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
