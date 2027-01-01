"""The AWS rules, in the order the engine has always run them (R1-R7, R6b, R10), then the
PRD v2 4c rules from the bill (R15, R3b, R14; ADR-031), then R8."""

from __future__ import annotations

from cloudoptics.analysis import billing, compute, rules, schedule, services, storage
from cloudoptics.analysis.registry import RuleSpec, check_unique

#: R8 sizes a Savings Plan for the payer from the bills, after the other rules have run
#: (``commitments.service.r8_candidates``); listed here for its metadata.
R8 = RuleSpec(
    id="R8",
    provider="aws",
    rule_ids=("R8_savings_plan",),
    resource_types=frozenset({"savings_plan_scope"}),
    # 2: the open R16 savings are netted too (#235), which can shrink the plan below the
    # minimum (RULE-FIX-VERIFY: a rule change bumps the version).
    version=2,
)

AWS_RULES: tuple[RuleSpec, ...] = check_unique(
    (
        *rules.RULE_SPECS,
        *compute.RULE_SPECS,
        *schedule.RULE_SPECS,
        *billing.RULE_SPECS,
        *storage.RULE_SPECS,
        *services.RULE_SPECS,
        R8,
    )
)
