"""Test-only API for the E2E suite and the smoke load test: the real app, fake AWS.

    uv run python apps/e2e/server/serve.py            # from the repository root

What it does, in order:

1. Refuses to start unless ``CLOUDOPTICS_E2E=1``, the environment is ``test``, sign-in is the
   development token and jobs run inline. The API itself refuses dev sign-in in staging and
   production, and this file is not in the API image (apps/api/Dockerfile copies apps/api
   only), so it cannot run there.
2. Drops and recreates a throwaway database whose name must end in ``_e2e``, migrates it
   and gives the app role a login, as apps/api/tests/conftest.py does.
3. Writes two months of synthetic Cost and Usage Report (tools/cur-fixture) into a folder
   laid out like the export bucket: last month and this month.
4. Swaps the AWS session factory for ``fake_aws.FakeSessionFactory`` and the bill source for
   that folder, and points the Google Cloud plug-in at the fake Google Cloud
   (apps/api/tests/fake_gcp.py) with two months of synthetic FOCUS rows. Two test-only routes
   stand in for what the customer does in Google Cloud: ``POST /__e2e/gcp/billing-account``
   (a fresh billing account for the test's export) and ``POST /__e2e/gcp/label`` (the
   ``bq update --set_label`` command). The DigitalOcean API is the fake in
   ``apps/api/tests/fake_digitalocean.py``; "Connect DigitalOcean" (OAuth, ADR-021) is on,
   and ``GET /__e2e/digitalocean/authorize`` stands in for DigitalOcean's consent page: it
   approves at once (a new team per sign-in) and redirects back with ``code`` and ``state``.
   Then it serves the app with uvicorn on 127.0.0.1.
   ``bq update --set_label`` command). Every Azure call goes to the fake Azure
   (apps/api/tests/fake_azure.py, ADR-020); ``/e2e/azure`` and ``/e2e/azure/tag`` stand in for
   the customer there, and ``/__e2e/azure/authorize`` for Microsoft's sign-in page ("Connect
   Azure": the user is an Owner and approves at once). Then it serves the app with uvicorn on
   127.0.0.1.
5. Turns the founder weekly review on (``CLOUDOPTICS_WEEKLY_REVIEW``, ADR-038) for this
   test-only server, so the suite reaches its pages; no deployment sets it. ``POST
   /__e2e/weekly-review`` (``tenantId``) runs this week's send for one workspace as on Monday
   morning; the emails land in the outbox (``GET /__e2e/emails``).

Every workspace's connection reads the same bills; the stack callback, validation, the
resource scan, metrics and analysis all run for real against the fakes.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Module level: the route below is annotated with them, and annotations are strings here.
from fastapi import Request
from fastapi.responses import RedirectResponse

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]

DEFAULTS = {
    "CLOUDOPTICS_ENVIRONMENT": "test",
    "CLOUDOPTICS_AUTH_MODE": "dev",
    "CLOUDOPTICS_JOBS_MODE": "inline",
    "CLOUDOPTICS_E2E_ADMIN_URL": "postgresql://postgres:postgres@127.0.0.1:5432/postgres",
    "CLOUDOPTICS_E2E_DATABASE": "cloudoptics_e2e",
    "CLOUDOPTICS_CORS_ORIGINS": '["http://127.0.0.1:4173", "http://localhost:4173"]',
    "CLOUDOPTICS_APP_URL": "http://127.0.0.1:4173/app",
    "CLOUDOPTICS_API_PUBLIC_URL": "http://127.0.0.1:8000",
    # Staff who may set exchange rates: the suite's global setup signs in as this address.
    "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS": "fx-staff@example.com",
    # Every test signs in from 127.0.0.1, so the per-address limit on the public routes is
    # raised; the per-user limit is lowered so the rate-limit test reaches it quickly.
    "CLOUDOPTICS_RATE_LIMIT_PUBLIC_PER_MINUTE": "100000",
    "CLOUDOPTICS_RATE_LIMIT_CALLBACK_PER_MINUTE": "100000",
    "CLOUDOPTICS_RATE_LIMIT_TENANT_PER_MINUTE": "100000",
    "CLOUDOPTICS_RATE_LIMIT_USER_PER_MINUTE": "240",
    "CLOUDOPTICS_LOG_LEVEL": "WARNING",
    # The fake DigitalOcean's OAuth app (apps/api/tests/fake_digitalocean.py CLIENT_ID/SECRET).
    "CLOUDOPTICS_DO_OAUTH_CLIENT_ID": "fake-do-client-id",
    "CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET": "fake-do-client-secret",
    # The weekly review's pages (/review, /review/act) for the axe checks; off everywhere else.
    "CLOUDOPTICS_WEEKLY_REVIEW": "true",
}
# Same throwaway password as the pytest suite: the role is shared by every database on a
# developer's PostgreSQL, so both must agree.
APP_PASSWORD = "app-test-password"  # noqa: S105 - local throwaway database


class RefusedError(SystemExit):
    pass


def configure() -> dict[str, str]:
    for key, value in DEFAULTS.items():
        os.environ.setdefault(key, value)
    env = os.environ
    # DigitalOcean's consent page is this server's test-only route.
    # Microsoft's sign-in page for "Connect Azure" (ADR-020): this server's stand-in.
    env.setdefault(
        "CLOUDOPTICS_AZURE_SIGNIN_AUTHORIZE_URL",
        env["CLOUDOPTICS_API_PUBLIC_URL"].rstrip("/") + "/__e2e/azure/authorize",
    )
    env.setdefault(
        "CLOUDOPTICS_DO_OAUTH_AUTHORIZE_URL",
        env["CLOUDOPTICS_API_PUBLIC_URL"].rstrip("/") + "/__e2e/digitalocean/authorize",
    )
    if env.get("CLOUDOPTICS_E2E") != "1":
        raise RefusedError("refusing to start: set CLOUDOPTICS_E2E=1 (test-only server)")
    if env["CLOUDOPTICS_ENVIRONMENT"] != "test":
        raise RefusedError("refusing to start: CLOUDOPTICS_ENVIRONMENT must be 'test'")
    if env["CLOUDOPTICS_AUTH_MODE"] != "dev" or env["CLOUDOPTICS_JOBS_MODE"] != "inline":
        raise RefusedError("refusing to start: needs dev sign-in and inline jobs")
    database = env["CLOUDOPTICS_E2E_DATABASE"]
    if not database.endswith("_e2e") or not database.replace("_", "").isalnum():
        raise RefusedError("refusing to start: the E2E database name must end in '_e2e'")
    admin = env["CLOUDOPTICS_E2E_ADMIN_URL"]
    base, _ = admin.rsplit("/", 1)
    host = base.split("://", 1)[1].rsplit("@", 1)[-1]
    owner = base.replace("postgresql://", "postgresql+psycopg://", 1) + f"/{database}"
    env["CLOUDOPTICS_DATABASE_URL"] = owner
    env["CLOUDOPTICS_APP_DATABASE_URL"] = (
        f"postgresql+psycopg://cloudoptics_app:{APP_PASSWORD}@{host}/{database}"
    )
    return {"admin": admin, "database": database, "owner": owner}


def reset_database(admin_url: str, database: str, owner_url: str) -> None:
    import psycopg
    from alembic import command
    from alembic.config import Config
    from psycopg import sql

    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database))
        )
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    cfg = Config(str(REPO / "apps" / "api" / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "apps" / "api" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", owner_url)
    command.upgrade(cfg, "head")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(
            sql.SQL("ALTER ROLE cloudoptics_app LOGIN PASSWORD {}").format(
                sql.Literal(APP_PASSWORD)
            )
        )


def write_bills(root: Path, today: datetime) -> dict[str, dict[str, float]]:
    """Last month and this month, as AWS would deliver them to the export bucket.

    Returns the unblended cost per month and account, for the fake Cost Explorer.
    """
    from cur_fixture import BillingPeriod, generate, write_export

    this = BillingPeriod(today.year, today.month)
    last = (
        BillingPeriod(today.year - 1, 12)
        if today.month == 1
        else BillingPeriod(today.year, today.month - 1)
    )
    totals: dict[str, dict[str, float]] = {}
    for period in (last, this):
        fixture = generate(period)
        write_export(fixture, root / "cloudoptics")
        month = totals.setdefault(f"{period.year:04d}-{period.month:02d}", {})
        rows = fixture.table.select(["line_item_usage_account_id", "line_item_unblended_cost"])
        for account, cost in zip(*(rows.column(i).to_pylist() for i in range(2)), strict=True):
            month[account] = month.get(account, 0.0) + (cost or 0.0)
    return totals


def install_fakes(bills: Path, totals: dict[str, dict[str, float]]) -> Any:
    from fake_aws import FakeSessionFactory

    from cloudoptics.connectors import service as connectors
    from cloudoptics.ingestion import service as ingestion
    from cloudoptics.ingestion.source import LocalExportSource

    class BucketFolder(LocalExportSource):
        """Keys with forward slashes on every platform, as S3 has them."""

        def list_keys(self, prefix: str) -> list[str]:
            return sorted(
                p.relative_to(self._root).as_posix()
                for p in self._root.rglob("*")
                if p.is_file() and p.relative_to(self._root).as_posix().startswith(prefix)
            )

    connectors.set_session_factory(FakeSessionFactory(totals))
    ingestion.set_source_factory(lambda conn, tenant_id: BucketFolder(bills))
    # DigitalOcean (ADR-021): any well-formed token reads a team of its own with the same
    # synthetic invoices and resources (apps/api/tests/fake_digitalocean.py).
    sys.path.insert(0, str(REPO / "apps" / "api" / "tests"))
    from fake_digitalocean import FakeDigitalOcean

    from cloudoptics.providers.digitalocean import client as digitalocean

    fake = FakeDigitalOcean(accept_any=True)
    digitalocean.set_transport(fake.transport())
    return fake


def add_digitalocean_routes(app: Any, fake: Any) -> None:
    """DigitalOcean's consent page for the sign-in spec: the customer signs in, picks a team
    (a new one each time) and approves; the browser goes back to the app's callback page."""

    @app.get("/__e2e/digitalocean/authorize", include_in_schema=False)
    async def authorize(request: Request) -> RedirectResponse:
        return RedirectResponse(fake.authorize(dict(request.query_params)), status_code=302)


def install_gcp(app: object) -> None:
    """The fake Google Cloud, and the routes a test uses to act as the customer there."""
    sys.path.insert(0, str(REPO / "apps" / "api" / "tests"))
    from fake_gcp import (
        DATASET,
        EXPORT_PROJECT,
        FOCUS_FIELDS,
        FakeGcp,
        install,
        new_billing_account,
    )
    from fastapi import Body

    fake = FakeGcp().bill().grant_all()
    install(fake)

    def billing_account() -> dict[str, str]:
        fake.billing_account = new_billing_account()
        fake.bill()
        # The managed FOCUS export's table name, which the wizard fills in when left empty.
        table = "gcp_billing_export_focus_" + fake.billing_account.replace("-", "_")
        fake.tables[(EXPORT_PROJECT, DATASET, table)] = FOCUS_FIELDS
        return {"billingAccountId": fake.billing_account, "project": EXPORT_PROJECT,
                "dataset": DATASET}  # fmt: skip

    def share(service_account: str = Body(embed=True, alias="serviceAccount")) -> dict[str, str]:
        # Steps 2 and 3 of the wizard, as the customer does them in the console: share the
        # dataset with the connection's own account, and grant it the viewer roles.
        fake.customer_setup(service_account)
        return {"status": "shared"}

    app.add_api_route("/__e2e/gcp/billing-account", billing_account, methods=["POST"])  # type: ignore[attr-defined]
    app.add_api_route("/__e2e/gcp/share", share, methods=["POST"])  # type: ignore[attr-defined]


def install_azure_fake(today: datetime) -> Any:
    """The fake Azure (apps/api/tests/fake_azure.py, ADR-020): one customer directory and
    subscription that has consented, given the roles and created the FOCUS export, with last
    month's and this month's runs delivered. Only the ownership tag is left: the spec sets it
    through ``/e2e/azure/tag`` with the code the page shows, as the customer's script would."""
    sys.path.insert(0, str(REPO / "apps" / "api" / "tests"))
    from datetime import timedelta

    import fake_azure

    fake, _ = fake_azure.install()
    from cloudoptics.platform.settings import get_settings

    fake.redirect_uri = get_settings().azure_signin_callback_url
    fake.grant_all()
    fake.add_storage(None)
    fake.add_export()
    fake.add_resources(today)
    this = today.date().replace(day=1)
    last = (this - timedelta(days=1)).replace(day=1)
    fake.deliver(last, this - timedelta(days=1))
    fake.deliver(this, max(this, today.date() - timedelta(days=1)))
    return fake


def add_azure_routes(app: Any, fake: Any) -> None:
    """Test-only routes for the Azure spec (this server never runs outside the E2E stack)."""
    import fake_azure
    from fastapi import Body

    @app.get("/e2e/azure", include_in_schema=False)
    async def azure_customer() -> dict[str, str]:
        return {
            "directoryId": fake_azure.DIRECTORY,
            "subscriptionId": fake.subscription,
            "storageAccount": fake_azure.STORAGE,
            "container": fake_azure.CONTAINER,
            "exportPath": fake_azure.FOLDER,
        }

    @app.get("/__e2e/azure/authorize", include_in_schema=False)
    async def azure_authorize(request: Request) -> RedirectResponse:
        # Microsoft's sign-in and consent page: the user signs in as an Owner and approves.
        return RedirectResponse(fake.authorize(dict(request.query_params)), status_code=302)

    @app.post("/__e2e/azure/signin-subscription", include_in_schema=False)
    async def azure_signin_subscription() -> dict[str, str]:
        # A subscription of its own for each sign-in test (no other workspace reads it).
        import uuid

        sub = str(uuid.uuid4())
        fake.user_subscriptions = [sub]
        fake.user_rights = {"owner"}
        return {"subscriptionId": sub}

    @app.post("/e2e/azure/tag", include_in_schema=False)
    async def azure_tag(code: str = Body(embed=True)) -> dict[str, str]:
        fake.storage[fake_azure.STORAGE].tags["cloudoptics-verify"] = code
        return {"status": "tagged"}


def add_outbox(app: Any) -> None:
    """Emails are kept here instead of being sent; ``GET /__e2e/emails?to=`` reads them, as a
    person would read their inbox (the connect-invite spec opens the link from its email)."""
    from fastapi import Query

    from cloudoptics.notifications.email import Email, set_mailer

    sent: list[Email] = []

    class Outbox:
        async def send(self, email: Email) -> None:
            sent.append(email)

    set_mailer(Outbox())

    def emails(to: str = Query()) -> list[dict[str, str]]:
        return [
            {"subject": e.subject, "text": e.text, "tag": e.tag}
            for e in sent
            if any(to.lower() in a.lower() for a in e.to)
        ]

    app.add_api_route("/__e2e/emails", emails, methods=["GET"])


def add_weekly_review(app: Any) -> None:
    """``POST /__e2e/weekly-review``: this week's review for one workspace, sent as the hourly
    job would on Monday at 07:30 in its time zone (the week before is last week)."""
    import uuid
    from datetime import timedelta

    from fastapi import Body
    from sqlalchemy import text

    from cloudoptics.platform.db import get_sessionmaker, scope
    from cloudoptics.reporting import digest, review

    time_zone = text("SELECT time_zone FROM tenant WHERE id = :t")

    async def weekly_review(tenant_id: str = Body(embed=True, alias="tenantId")) -> dict[str, int]:
        tid = uuid.UUID(tenant_id)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tid)
            zone = (await session.execute(time_zone, {"t": tid})).scalar_one()
        local = datetime.now(digest.zone(zone))
        monday = local - timedelta(days=local.weekday())
        at = monday.replace(hour=7, minute=30, second=0, microsecond=0)
        return {"sent": await review.send_due(tid, at)}

    app.add_api_route("/__e2e/weekly-review", weekly_review, methods=["POST"])


def main() -> None:
    urls = configure()
    sys.path.insert(0, str(HERE))
    reset_database(urls["admin"], urls["database"], urls["owner"])
    bills = Path(os.environ.get("CLOUDOPTICS_E2E_BILLS", str(HERE.parent / ".bills")))
    if bills.exists():
        import shutil

        shutil.rmtree(bills)
    digitalocean = install_fakes(bills, write_bills(bills, datetime.now(UTC)))
    azure = install_azure_fake(datetime.now(UTC))

    import uvicorn

    from cloudoptics.main import create_app

    port = int(os.environ.get("CLOUDOPTICS_E2E_PORT", "8000"))
    app = create_app()
    install_gcp(app)
    add_azure_routes(app, azure)
    add_digitalocean_routes(app, digitalocean)
    add_outbox(app)
    add_weekly_review(app)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    # psycopg's async driver needs a selector event loop (Windows defaults to proactor).
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
