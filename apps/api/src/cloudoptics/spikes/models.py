"""Which Price List product prices each usage line (ADR-039 §2). Pure.

**Bedrock.** CloudWatch's ``AWS/Bedrock`` ``InputTokenCount`` and ``OutputTokenCount`` carry the
``ModelId`` they were invoked with: a model id (``amazon.nova-lite-v1:0``) or an inference
profile id, a model id with a prefix (``us.``, ``eu.``, ``apac.``, ``au.``, ``jp.``, ``ca.``,
``in.`` for a geographic profile, ``global.`` for the global one; "Supported Regions and models
for inference profiles" and the model cards, read 1 Jan 2027). The Price List names models, not
ids, so ``MODELS`` is a reviewed table from id to the Price List's ``model`` (files read 1 Jan
2027: AmazonBedrock 20261229164034, AmazonBedrockFoundationModels 20261222182239, us-east-1):

- Amazon models: service ``AmazonBedrock``, usage type ``<Region>-<Name>-input-tokens`` and
  ``-output-tokens``, unit ``1K tokens`` (Nova Lite USD 0.00006 and 0.00024). No global profile
  is priced for them.
- Anthropic models: service ``AmazonBedrockFoundationModels``, ``inferenceType`` ``Input tokens``
  or ``Output tokens``, unit ``1M tokens``; the global profile's usage type ends
  ``_InputTokenCount_Global-Units`` (Claude Sonnet 4.6 USD 3.00 in, 15.00 out) and the Regional
  and geographic ones ``_InputTokenCount-Units`` (USD 3.30 and 16.50).

A model not in the table, an application inference profile (an ARN) or a profile the table has
no price for is "couldn't estimate" with its reason, never zero.

**Compute.** ``AWS/Usage`` ``ResourceCount`` with ``Service=EC2, Type=Resource, Resource=vCPU``
counts running On-Demand vCPUs by ``Class`` (EC2 User Guide, "CloudWatch metrics for Amazon
EC2", usage metrics, read 1 Jan 2027: ``Standard/OnDemand`` is the A, C, D, H, I, M, R, T and Z
families; F, G, Inf, P and X their own). A class is priced per vCPU-hour from the account's own
running instances of that class in the Region (Linux On-Demand rates); a class with none seen
is "couldn't estimate".

**NAT gateways.** Bytes a gateway processed (``BytesInFromSource`` + ``BytesInFromDestination``)
at its per-GB processing rate (usage type ``NatGateway-Bytes``, the catalogue's own ref).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from cloudoptics.costmap.options.schema import PriceRef

Source = Literal["bedrock", "compute", "nat"]
SOURCES: tuple[Source, ...] = ("bedrock", "compute", "nat")

GEO_PREFIXES = ("us.", "eu.", "apac.", "au.", "jp.", "ca.", "in.")
GLOBAL_PREFIX = "global."
ON_DEMAND = "On-demand Inference"
#: Tokens per Price List unit.
TOKEN_UNITS: dict[str, int] = {"1K tokens": 1_000, "1M tokens": 1_000_000}
GIB = 1024**3


@dataclass(frozen=True)
class Model:
    service: str
    #: The Price List's ``model`` attribute.
    name: str
    #: Amazon models: the usage type's name part (``NovaLite``); None for Anthropic's.
    usage: str | None = None
    #: A global inference profile is priced (Anthropic's are; Amazon Nova has none).
    global_profile: bool = False


_FM = "AmazonBedrockFoundationModels"
#: Model id (no profile prefix) -> its Price List product. Reviewed 1 Jan 2027 against the
#: model cards and the Price List files (module doc); add a model only with both read.
MODELS: dict[str, Model] = {
    "anthropic.claude-sonnet-4-6": Model(_FM, "Claude Sonnet 4.6", global_profile=True),
    "anthropic.claude-haiku-4-5-20251001-v1:0": Model(_FM, "Claude Haiku 4.5", global_profile=True),
    "amazon.nova-lite-v1:0": Model("AmazonBedrock", "Nova Lite", usage="NovaLite"),
    "amazon.nova-pro-v1:0": Model("AmazonBedrock", "Nova Pro", usage="NovaPro"),
}

NAT_REF = PriceRef(
    service="AmazonEC2",
    filters={"productFamily": "NAT Gateway", "usagetype__bare": "NatGateway-Bytes"},
)


def profile(model_id: str) -> tuple[str, bool] | None:
    """(the model id, whether the global profile) of a CloudWatch ``ModelId``; None for an
    ARN (an application inference profile or a provisioned model: not in the table)."""
    if model_id.startswith("arn:"):
        return None
    if model_id.startswith(GLOBAL_PREFIX):
        return model_id.removeprefix(GLOBAL_PREFIX), True
    for prefix in GEO_PREFIXES:
        if model_id.startswith(prefix):
            return model_id.removeprefix(prefix), False
    return model_id, False


def bedrock_refs(model_id: str) -> tuple[PriceRef, PriceRef] | str:
    """The input and output token refs of a ``ModelId``, or why there are none (a reason
    key: ``model_not_mapped``, ``no_global_price``)."""
    parsed = profile(model_id)
    model = MODELS.get(parsed[0]) if parsed is not None else None
    if parsed is None or model is None:
        return "model_not_mapped"
    is_global = parsed[1]
    if is_global and not model.global_profile:
        return "no_global_price"
    if model.usage is not None:
        return tuple(  # type: ignore[return-value]
            PriceRef(
                service=model.service,
                filters={
                    "model": model.name,
                    "feature": ON_DEMAND,
                    "usagetype__bare": f"{model.usage}-{kind}-tokens",
                },
            )
            for kind in ("input", "output")
        )
    scope = "_Global" if is_global else ""
    return tuple(  # type: ignore[return-value]
        PriceRef(
            service=model.service,
            filters={
                "model": model.name,
                "feature": ON_DEMAND,
                "inferenceType": f"{kind} tokens",
                "usagetype__contains": f"_{kind}TokenCount{scope}-Units",
            },
        )
        for kind in ("Input", "Output")
    )


def ec2_ref(instance_type: str) -> PriceRef:
    """An instance type's Linux On-Demand rate (the ``ec2_on_demand`` option's filters)."""
    return PriceRef(
        service="AmazonEC2",
        filters={
            "instanceType": instance_type,
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
        },
    )


#: Instance family prefixes of the AWS/Usage vCPU classes, longest first (module doc).
_CLASS_PREFIXES: tuple[tuple[str, str | None], ...] = (
    ("inf", "Inf"),
    ("trn", None),
    ("hpc", None),
    ("mac", None),
    ("dl", None),
    ("vt", "G"),
    ("u-", None),
    ("u7", None),
)
_CLASS_LETTER: dict[str, str] = {
    **dict.fromkeys("acdhimrtz", "Standard"),
    "f": "F",
    "g": "G",
    "p": "P",
    "x": "X",
}


def vcpu_class(instance_type: str) -> str | None:
    """The AWS/Usage ``Class`` (without ``/OnDemand``) an instance type counts in, or None when
    the type is in a class not read here."""
    name = instance_type.strip().lower()
    for prefix, cls in _CLASS_PREFIXES:
        if name.startswith(prefix):
            return cls
    return _CLASS_LETTER.get(name[:1]) if name else None
