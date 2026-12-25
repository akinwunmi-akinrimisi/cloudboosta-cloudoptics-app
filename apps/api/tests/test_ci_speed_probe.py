"""TEMPORARY (CI-SPEED): one failing test in one shard must fail "Backend (lint, types, tests)".
Reverted in the next commit of the same PR."""


def test_ci_speed_deliberate_failure_reverted_before_merge() -> None:
    assert 1 + 1 == 3, "deliberate failure (CI-SPEED probe)"
