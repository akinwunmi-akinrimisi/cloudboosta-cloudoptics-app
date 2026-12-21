"""Lambda memory without reading the function's configuration (ADR-024 §2.6; plan Task 8).

The map role may not call ``GetFunctionConfiguration`` (it returns environment variables), so
memory is derived: billed GB-seconds over the same 30 days divided by the summed ``Duration``
(milliseconds) in seconds. Owner T14 checks it against the console; until then Lambda-derived
savings are capped at medium confidence (ADR-024 §2.6).

Pure (S40).
"""

from __future__ import annotations

from decimal import Decimal


def lambda_memory_gb(billed_gb_s: Decimal, duration_sum_ms: float) -> float | None:
    """GB of memory configured: GB-seconds billed / seconds of duration; ``None`` without any
    duration (a function never invoked) or with a negative input."""
    if duration_sum_ms <= 0 or billed_gb_s < 0:
        return None
    return float(billed_gb_s) / (duration_sum_ms / 1000)
