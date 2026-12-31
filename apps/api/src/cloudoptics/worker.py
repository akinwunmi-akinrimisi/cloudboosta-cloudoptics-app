"""Worker process: ``python -m cloudoptics.worker`` runs queued jobs."""

import asyncio

from cloudoptics.platform import jobs, logs
from cloudoptics.platform.jobs import deadline_middleware, get_job_app
from cloudoptics.platform.settings import get_settings


async def main() -> None:
    logs.install()  # before anything can log: ids and error types only (platform/logs.py)
    settings = get_settings()
    settings.require_aws_connection_settings()
    app = get_job_app()
    # A pool sized to this worker's concurrency, not the API's queue-only one (ADR-029 §2).
    with app.replace_connector(jobs.worker_connector()):
        async with app.open_async():
            await app.run_worker_async(
                # Several jobs at once, so one tenant's long job does not hold every other
                # tenant's (platform/jobs.py has the deadlines and stalled-job recovery).
                concurrency=settings.worker_concurrency,
                worker_middleware=[deadline_middleware],
                queues=[
                    "connections",
                    "ingestion",
                    "fx",
                    "inventory",
                    "metrics",
                    "analysis",
                    "notifications",
                    "privacy",
                    "exports",
                    "costmap",
                    "billing",
                ],
            )


if __name__ == "__main__":
    asyncio.run(main())
