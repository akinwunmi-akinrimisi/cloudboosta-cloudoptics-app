"""Architecture moves M1-M12 (ADR-023 §6, §9, §10.3; PRD v2 stage 5b; 5b-MOVES).

Advisory only (ADR-023 AC8): nothing here writes to AWS or calls a customer account. The
planner (``plan.make_plan``) is pure; ``costmap/arch_routes.py`` reads its inputs from the
database and the cached Price List, and ``costmap/arch_jobs.py`` fetches prices the cache lacks
from our own account.

- ``model``: the planner's inputs and outputs;
- ``prices``: the Price List references the formulas read, and Graviton twins;
- ``detect``: one detector per move, over the graph the moves kept before produced;
- ``plan``: the answer gates, the ADR-023 §10.3 order, the totals and the canonical bytes.
"""
