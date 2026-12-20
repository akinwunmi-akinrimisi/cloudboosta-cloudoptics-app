"""settle() is bounded: a hung inline run fails fast and names where it is stuck.

CI hung for 6 h (#163) and 25 min (#166) in a fixture's ``await settle()``; faulthandler shows
thread stacks only, not the stuck asyncio task.
"""

from __future__ import annotations

import asyncio

import pytest

from cloudoptics.costmap import jobs


async def test_settle_waits_for_runs_that_finish() -> None:
    done: list[int] = []

    async def run() -> None:
        await asyncio.sleep(0.01)
        done.append(1)

    task = asyncio.get_running_loop().create_task(run())
    jobs._after_commit.add(task)
    task.add_done_callback(jobs._after_commit.discard)
    await jobs.settle(timeout=5)
    assert done == [1]


async def test_settle_times_out_and_shows_the_stuck_run() -> None:
    async def stuck_waiting_for_a_lock() -> None:
        await asyncio.Event().wait()

    task = asyncio.get_running_loop().create_task(stuck_waiting_for_a_lock())
    jobs._after_commit.add(task)
    task.add_done_callback(jobs._after_commit.discard)
    try:
        with pytest.raises(TimeoutError, match="stuck_waiting_for_a_lock"):
            await jobs.settle(timeout=0.2)
        assert task.cancelled() or task.cancelling()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not jobs._after_commit
