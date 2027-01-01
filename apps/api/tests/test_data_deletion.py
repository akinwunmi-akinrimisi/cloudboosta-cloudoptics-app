"""Data deletion (ADM-7): a disconnected connection's data, and a whole workspace.

Each test seeds one row into every workspace table for the connection or workspace being
deleted, and the same for a second connection and a second workspace that must stay.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient

from cloudoptics.notifications.email import Email, set_mailer
from cloudoptics.privacy.deletion import KEPT, TABLES

Sql = Callable[..., list[tuple[Any, ...]]]


class Outbox:
    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


def account_id() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(12))


async def workspace(client: AsyncClient, login, name: str = "Delete Me Ltd") -> tuple[str, dict]:
    headers = await login()
    r = await client.post("/v1/tenants", json={"name": name, "countryCode": "NG"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"], headers


async def connection(client: AsyncClient, tenant: str, headers: dict, account: str) -> str:
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    assert r.status_code == 201, r.text
    return str(r.json()["connection"]["id"])


async def member(client: AsyncClient, login, owner_sql: Sql, tenant: str, role: str) -> dict:
    headers = await login()
    me = (await client.get("/v1/me", headers=headers)).json()
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) VALUES (%s, %s, %s)",
        tenant,
        me["id"],
        role,
    )
    return headers


def seed_connection(owner_sql: Sql, tenant: str, conn: str, account: str) -> None:
    """One row in every table that belongs to a connection."""
    tag = hashlib.sha256(conn.encode()).digest()
    batch, resource, rec = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    snapshot, group, report = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [
        (
            "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
            "account_type) VALUES (%s, %s, %s, %s, 'standalone')",
            uuid.uuid4(),
            tenant,
            conn,
            account,
        ),
        (
            "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, status, started_at) "
            "VALUES (%s, %s, %s, 'ingest', 'succeeded', now())",
            uuid.uuid4(),
            tenant,
            conn,
        ),
        (
            "INSERT INTO ingest_batch (id, tenant_id, connection_id, billing_period, "
            "export_version, manifest_key, mapping_version, status) "
            "VALUES (%s, %s, %s, '2026-10-01', 'v1', 'k', 'm1', 'succeeded')",
            batch,
            tenant,
            conn,
        ),
        (
            "INSERT INTO billing_file (id, tenant_id, connection_id, batch_id, billing_period, "
            "export_version, object_key, sha256, size_bytes, status) "
            "VALUES (%s, %s, %s, %s, '2026-10-01', 'v1', 'data/1.parquet', %s, 1, 'aggregated')",
            uuid.uuid4(),
            tenant,
            conn,
            batch,
            "0" * 64,
        ),
        (
            "INSERT INTO tag_set (tenant_id, hash, tags) VALUES (%s, %s, '{}')",
            tenant,
            tag,
        ),
        (
            "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
            "provider_account_id, service_code, service_name, service_category, charge_category, "
            "tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) "
            "VALUES (%s, %s, '2026-10-02', '2026-10-01', %s, 'AmazonEC2', 'EC2', 'Compute', "
            "'Usage', %s, 1, 1, 1, 'v1')",
            tenant,
            conn,
            account,
            tag,
        ),
        (
            "INSERT INTO cost_resource_daily (tenant_id, connection_id, usage_date, "
            "billing_period, provider_account_id, service_code, "
            "usage_type, resource_id, tag_set_hash, "
            "effective_cost_usd, usage_quantity) VALUES (%s, %s, '2026-10-02', '2026-10-01', "
            "%s, 'AmazonEC2', 'BoxUsage', 'i-1', %s, 1, 1)",
            tenant,
            conn,
            account,
            tag,
        ),
        (
            # AWS split cost allocation lines (0057).
            "INSERT INTO cost_split_daily (tenant_id, connection_id, usage_date, billing_period, "
            "provider_account_id, kind, parent_resource_id, resource_id, service_code, "
            "usage_type, split_cost_usd) VALUES (%s, %s, '2026-10-02', '2026-10-01', %s, "
            "'container', 'i-1', 'arn:aws:ecs:us-east-1:111111111111:task/web/1', 'AmazonECS', "
            "'ECS-EC2-vCPU-Hours', 1)",
            tenant,
            conn,
            account,
        ),
        (
            "INSERT INTO cost_snapshot_ce (tenant_id, connection_id, period_start, through_date, "
            "effective_cost_usd, billed_cost_usd, credits_usd) "
            "VALUES (%s, %s, '2026-10-01', '2026-10-02', 1, 1, 0)",
            tenant,
            conn,
        ),
        (
            "INSERT INTO cost_reconciliation (tenant_id, connection_id, billing_period, "
            "export_version, through_date, status) VALUES (%s, %s, '2026-10-01', 'v1', "
            "'2026-10-02', 'ok')",
            tenant,
            conn,
        ),
        (
            "INSERT INTO resource (id, tenant_id, connection_id, provider_account_id, region_id, "
            "resource_type, resource_id) VALUES (%s, %s, %s, %s, 'eu-west-1', 'ebs_volume', "
            "'vol-1')",
            resource,
            tenant,
            conn,
            account,
        ),
        (
            "INSERT INTO resource_metric (tenant_id, resource_id, metric, day, hourly) "
            "VALUES (%s, %s, 'cpu', '2026-10-02', array_fill(0::real, ARRAY[24]))",
            tenant,
            resource,
        ),
        (
            "INSERT INTO commitment (id, tenant_id, connection_id, kind, commitment_id, "
            "description) VALUES (%s, %s, %s, 'savings_plan', 'sp-1', 'Compute SP')",
            uuid.uuid4(),
            tenant,
            conn,
        ),
        (
            "INSERT INTO commitment_snapshot (tenant_id, connection_id) VALUES (%s, %s)",
            tenant,
            conn,
        ),
        (
            # PRD v2 GRD (0078): the latest guardrail check, one row per connection.
            "INSERT INTO guardrail_check (tenant_id, connection_id, status, reason, "
            "budget_count, alerting, has_action, caveats, verdict, verdict_at) "
            "VALUES (%s, %s, 'missing', 'no_alert', 1, false, false, '{org_members}', 'missing', "
            "now())",
            tenant,
            conn,
        ),
        (
            # ADR-020: Azure settings beside a connection (seeded on this one for the guards).
            "INSERT INTO azure_connection (connection_id, tenant_id, directory_id, scope_type, "
            "subscription_ids, storage_account, container) VALUES (%s, %s, %s, 'subscription', "
            "ARRAY[%s], 'costexports', 'focus')",
            conn,
            tenant,
            uuid.uuid4(),
            str(uuid.uuid4()),
        ),
        (
            # ADR-021: a DigitalOcean sign-in state (workspace-wide, 10 minutes).
            "INSERT INTO oauth_state (id, tenant_id, user_id, provider, state_hash, expires_at) "
            "VALUES (%s, %s, %s, 'digitalocean', %s, now() + interval '10 minutes')",
            uuid.uuid4(),
            tenant,
            uuid.uuid4(),
            uuid.uuid4().bytes * 2,
        ),
        (
            # ADR-022: a "send to my cloud admin" request that set up this connection.
            "INSERT INTO connect_invite (id, tenant_id, provider, email, token_hash, "
            "connection_id, expires_at) VALUES (%s, %s, 'aws', %s, %s, %s, "
            "now() + interval '7 days')",
            uuid.uuid4(),
            tenant,
            f"cloud-admin-{secrets.token_hex(3)}@example.com",
            secrets.token_bytes(32),
            conn,
        ),
        (
            # ADR-023: a snapshot of the application map and one of its nodes.
            "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
            "VALUES (%s, %s, %s, 'succeeded', 'test')",
            snapshot,
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id) "
            "VALUES (%s, %s, 'ec2:i-1', 'ec2_instance', 'i-1', %s)",
            tenant,
            snapshot,
            account,
        ),
        (
            # ADR-023 stage 2 (0054): an edge of the snapshot, an application group of the
            # connection, the node's membership in it, and the group's four answers.
            "INSERT INTO map_edge (tenant_id, snapshot_id, src, dst, kind, provenance, evidence) "
            "VALUES (%s, %s, 'ec2:vol-1', 'ec2:i-1', 'attached', 'config', "
            "'ec2:DescribeVolumes#Volumes[0].Attachments[0].InstanceId')",
            tenant,
            snapshot,
        ),
        (
            "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
            "status, confirmed_at, confirmed_without_edit) VALUES (%s, %s, %s, 'stack:shop', "
            "'shop', 'stack', '{}', 'confirmed', now(), true)",
            group,
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason) "
            "VALUES (%s, %s, %s, 'ec2:i-1', 'member', 'stack shop')",
            tenant,
            snapshot,
            group,
        ),
        (
            "INSERT INTO map_group_answer (group_id, tenant_id, live) VALUES (%s, %s, 'live')",
            group,
            tenant,
        ),
        (
            # ADR-023 stage 3 (0056): the node's cost, a target group's request count and a
            # customer's split of a shared resource.
            "INSERT INTO map_cost (tenant_id, snapshot_id, bucket, node_id, usage_type_group, "
            "cost_usd) VALUES (%s, %s, 'node', 'ec2:i-1', 'compute', 1)",
            tenant,
            snapshot,
        ),
        (
            # ADR-024 S5b (0063): the node's scaling settings read with the map role.
            "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, "
            "coverage, fetched_at) VALUES (%s, %s, 'ec2:i-1', 'asg', %s, 'ok', now())",
            tenant,
            snapshot,
            '{"MinSize": 1}',
        ),
        (
            # ADR-024 S5b.2 (0065): a workload of the snapshot's application, a CloudWatch
            # series, a profile and the month's read limit of the connection.
            "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
            "primary_node, region, node_ids, month_cost_usd) VALUES (%s, %s, "
            "'w-0123456789abcdef', %s, 'ec2_set', 'ec2:i-1', 'us-east-1', '{ec2:i-1}', 1)",
            tenant,
            snapshot,
            group,
        ),
        (
            "INSERT INTO map_metric_series (tenant_id, connection_id, metric_key, period_s, "
            "start_at, values, fetched_at) VALUES (%s, %s, 'k', 3600, now(), '{1,NULL}', now())",
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_profile (id, tenant_id, connection_id, workload_id, snapshot_id, "
            "computed_at, features, coverage, metrics_requested, facts_hash) VALUES (%s, %s, %s, "
            "'w-0123456789abcdef', %s, now(), '{}', '{}', 0, '\\x00')",
            uuid.uuid4(),
            tenant,
            conn,
            snapshot,
        ),
        (
            "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics) "
            "VALUES (%s, %s, date_trunc('month', now())::date, 1000)",
            tenant,
            conn,
        ),
        (
            # ADR-024 S5b.4 (0066): a report of the application, its present and move rows,
            # and a judges' run of the connection.
            "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status) "
            "VALUES (%s, %s, %s, %s, 'ready')",
            report,
            tenant,
            group,
            snapshot,
        ),
        (
            "INSERT INTO map_option_eval (tenant_id, report_id, workload_id, option_id, status) "
            "VALUES (%s, %s, 'w-0123456789abcdef', 'present', 'couldnt_check')",
            tenant,
            report,
        ),
        (
            "INSERT INTO map_move_eval (tenant_id, report_id, workload_id, move_id, status) "
            "VALUES (%s, %s, 'w-0123456789abcdef', 'T1', 'listed')",
            tenant,
            report,
        ),
        (
            # S5b.5 (0067): a move of the application marked as done.
            "INSERT INTO map_move_done (tenant_id, group_id, workload_id, move_id, done_at) "
            "VALUES (%s, %s, 'w-0123456789abcdef', 'T1', now())",
            tenant,
            group,
        ),
        (
            # S5b PR 9 (0071): a review of the report's option and a build request.
            "INSERT INTO map_review (id, tenant_id, group_id, report_id, workload_id, option_id, "
            "decision_key) VALUES (%s, %s, %s, %s, 'w-0123456789abcdef', 'lambda_event', %s)",
            uuid.uuid4(),
            tenant,
            group,
            report,
            bytes(32),
        ),
        (
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind) VALUES (%s, %s, %s, %s, 'w-0123456789abcdef', 'M13', 'move')",
            uuid.uuid4(),
            tenant,
            group,
            report,
        ),
        (
            # 4b-ALR (0099): a spike episode of one line of the connection, and its last check.
            "INSERT INTO spike_episode (id, tenant_id, connection_id, account_id, region, source, "
            "item, started_at, last_spike_at, first_usd, first_baseline_usd, peak_usd, "
            "peak_baseline_usd, peak_at) VALUES (%s, %s, %s, %s, 'us-east-1', 'nat', "
            "'nat-0123456789abcdef0', '2026-12-20T09:00:00Z', '2026-12-20T09:00:00Z', 9, 1, 9, 1, "
            "'2026-12-20T09:00:00Z')",
            uuid.uuid4(),
            tenant,
            conn,
            account,
        ),
        (
            "INSERT INTO spike_check (tenant_id, connection_id, checked_hour, status) "
            "VALUES (%s, %s, '2026-12-20T09:00:00Z', 'checked')",
            tenant,
            conn,
        ),
        (
            # S5b.9 (0073): the daily drift check's state of one item of the connection.
            "INSERT INTO map_drift_state (tenant_id, connection_id, workload_id, option_id, "
            "state, days_in_state, last_margin, since, data_end) VALUES (%s, %s, "
            "'w-0123456789abcdef', 'ecs_fargate/x86_64', 'watching', 2, 0.12, '2026-12-20', "
            "'2026-12-20T04:10:00Z')",
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at) "
            "VALUES (%s, %s, %s, 'present', now())",
            uuid.uuid4(),
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_metric_sum (tenant_id, connection_id, target_group_arn, period, "
            "request_count, status) VALUES (%s, %s, 'arn:aws:elasticloadbalancing:us-east-1:"
            "111111111111:targetgroup/web/1', '[2026-10-01,2026-10-30]', 10, 'ok')",
            tenant,
            conn,
        ),
        (
            "INSERT INTO map_split_override (tenant_id, connection_id, node_id, shares) "
            "VALUES (%s, %s, 'ec2:nat-1', %s)",
            tenant,
            conn,
            f'{{"{group}": "1.00000"}}',
        ),
        (
            "INSERT INTO connection_intent (id, tenant_id, external_id_enc, connection_id) "
            "VALUES (%s, %s, '\\x00', %s)",
            uuid.uuid4(),
            tenant,
            conn,
        ),
        (
            "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, "
            "rule_version, rule_config, generation_id, "
            "resource_ref, provider_account_id, region_id, "
            "resource_id, title, cost_now_usd_month, cost_after_usd_month, savings_basis, "
            "effort, reversibility, risk_score, risk_level, confidence, priority_score, "
            "engine_version) VALUES (%s, %s, %s, 'R1', 'R1', 1, '{}', 1, %s, %s, 'eu-west-1', "
            "'vol-1', 'Delete volume', 10, 0, 'list_price', 'S', 'with_snapshot', 10, 'low', "
            "'high', 1, 'test')",
            rec,
            tenant,
            f"fp-{conn}",
            resource,
            account,
        ),
        (
            "INSERT INTO recommendation_event (id, tenant_id, recommendation_id, kind, body) "
            "VALUES (%s, %s, %s, 'commented', 'note')",
            uuid.uuid4(),
            tenant,
            rec,
        ),
        (
            # 4b-JIRA (0086): the recommendation's Jira issue goes with it.
            "INSERT INTO jira_issue_link (id, tenant_id, recommendation_id, cloud_id, site_url, "
            "project_id, issue_type_id, status, issue_id, issue_key, issue_url, created_at, "
            "requested_by) VALUES (%s, %s, %s, 'site-1', 'https://acme.atlassian.net', "
            "'10000', '10002', 'created', '10021', 'EX-21', "
            "'https://acme.atlassian.net/browse/EX-21', now(), %s)",
            uuid.uuid4(),
            tenant,
            rec,
            uuid.uuid4(),
        ),
        (
            # PRD v2 REV (0094): a weekly review email's link goes with its recommendation.
            "INSERT INTO review_link (id, tenant_id, user_id, recommendation_id, action, "
            "week_start, secret_hash, expires_at) SELECT %s, %s, m.user_id, %s, 'done', "
            "'2026-10-05', %s, now() + interval '7 days' FROM membership m "
            "WHERE m.tenant_id = %s LIMIT 1",
            uuid.uuid4(),
            tenant,
            rec,
            b"\x01" * 32,
            tenant,
        ),
        (
            # A Google Cloud connection's settings row (0044); keyed by the connection.
            "INSERT INTO gcp_connection (connection_id, tenant_id, billing_account_id, "
            "export_project_id, export_dataset_id, export_table_id, export_kind, "
            "query_project_id) VALUES (%s, %s, '01A2B3-C4D5E6-F7A8B9', 'acme-billing', "
            "'billing_export', 'focus', 'focus_export', 'acme-billing')",
            conn,
            tenant,
        ),
        (
            "INSERT INTO anomaly (id, tenant_id, usage_date, provider_account_id, service_code, "
            "service_name, actual_usd, expected_usd, mad_usd, impact_usd, engine_version) "
            "VALUES (%s, %s, '2026-10-02', %s, 'AmazonEC2', 'EC2', 10, 1, 1, 9, 'test')",
            uuid.uuid4(),
            tenant,
            account,
        ),
    ]
    for sql, *params in rows:
        owner_sql(sql, *params)


def seed_workspace(owner_sql: Sql, tenant: str) -> None:
    """One row in every workspace-wide table (membership and tenant exist already)."""
    grant = uuid.uuid4()
    rows = [
        (
            "INSERT INTO invite (id, tenant_id, email, role, expires_at) "
            "VALUES (%s, %s, %s, 'viewer', now() + interval '7 days')",
            uuid.uuid4(),
            tenant,
            f"guest-{secrets.token_hex(3)}@example.com",
        ),
        (
            "INSERT INTO budget (id, tenant_id, name, scope, amount, currency, thresholds, "
            "recipients) VALUES (%s, %s, 'Monthly', '{}', 100, 'USD', '[]', '[]')",
            uuid.uuid4(),
            tenant,
        ),
        (
            "INSERT INTO credit_balance (id, tenant_id, amount_usd, as_of) "
            "VALUES (%s, %s, 100, '2026-10-01')",
            uuid.uuid4(),
            tenant,
        ),
        # PRD v2 CRD (0083): a credits alert sent at 30 days, kept with the workspace.
        (
            "INSERT INTO credit_alert (id, tenant_id, threshold, episode, status, days_left, "
            "run_out_on, crossed_on, sent_at) VALUES (%s, %s, 30, 1, 'sent', 29, '2026-11-01', "
            "'2026-10-03', now())",
            uuid.uuid4(),
            tenant,
        ),
        ("INSERT INTO alert_setting (tenant_id) VALUES (%s)", tenant),
        # A month's rate paid (0076, PRD v2 FXT AC2).
        (
            "INSERT INTO fx_rate_paid (tenant_id, currency, month, rate) "
            "VALUES (%s, 'NGN', '2026-10-01', 1600)",
            tenant,
        ),
        # The workspace's tag keys for application grouping (0054): kept with the workspace.
        ("INSERT INTO map_setting (tenant_id) VALUES (%s)", tenant),
        ("INSERT INTO rule_setting (tenant_id) VALUES (%s)", tenant),
        ("INSERT INTO report_setting (tenant_id) VALUES (%s)", tenant),
        (
            "INSERT INTO monthly_report (tenant_id, month, content) "
            "VALUES (%s, '2026-10-01', '{}')",
            tenant,
        ),
        (
            "INSERT INTO export_job (id, tenant_id, requested_by, kind, file_name) "
            "SELECT %s, %s, m.user_id, 'costs', 'costs.csv' FROM membership m "
            "WHERE m.tenant_id = %s LIMIT 1",
            uuid.uuid4(),
            tenant,
            tenant,
        ),
        (
            "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
            "status) VALUES (%s, %s, 'digest', %s, '{}', 'Digest', 'sent')",
            uuid.uuid4(),
            tenant,
            secrets.token_hex(4),
        ),
        (
            "INSERT INTO notification_preference (tenant_id, kind, email) "
            "VALUES (%s, 'weekly_digest', true)",
            tenant,
        ),
        (
            "INSERT INTO aws_api_usage (tenant_id, day, api, units) "
            "VALUES (%s, '2026-10-02', 'GetMetricData', 5)",
            tenant,
        ),
        (
            "INSERT INTO support_access_grant (id, tenant_id, tenant_name, staff_user_id, "
            "justification, ticket_ref, expires_at) SELECT %s, %s, 'W', m.user_id, "
            "'Ticket 42 triage', 'SUP-42', "
            "now() + interval '1 hour' FROM membership m WHERE m.tenant_id = %s LIMIT 1",
            grant,
            tenant,
            tenant,
        ),
        (
            "INSERT INTO support_access_request (grant_id, tenant_id, method, path, allowed) "
            "VALUES (%s, %s, 'GET', '/v1/tenants', true)",
            grant,
            tenant,
        ),
        (
            "INSERT INTO funnel_event (event, tenant_id, source) VALUES ('connected', %s, 'x') "
            "ON CONFLICT DO NOTHING",
            tenant,
        ),
        # PRD v2 stage 3c (0087): a design partner and one answer, deleted with the workspace.
        # The answers are read only in the staff scope (0087's staff_notes): the deletion
        # job's counts must still see this one.
        # 4b-ALR (0099): the spike warning's settings.
        ("INSERT INTO spike_setting (tenant_id) VALUES (%s) ON CONFLICT DO NOTHING", tenant),
        (
            # PRD v2 REV (0094): the week's review actions (recommendation ids only).
            "INSERT INTO weekly_review (tenant_id, week_start, recommendation_ids) "
            "VALUES (%s, '2026-10-05', '{}') ON CONFLICT DO NOTHING",
            tenant,
        ),
        ("INSERT INTO design_partner (tenant_id) VALUES (%s)", tenant),
        (
            "INSERT INTO design_partner_answer (tenant_id, question, answer) "
            "VALUES (%s, 6, 'Seeded answer')",
            tenant,
        ),
        (
            # 4b-JIRA (0086): the workspace's Jira site, its tokens only encrypted.
            "INSERT INTO jira_connection (id, tenant_id, status, sites, cloud_id, site_name, "
            "site_url, scope, access_enc, refresh_enc, access_expires_at) VALUES (%s, %s, "
            "'connected', '[]', 'site-1', 'Acme', 'https://acme.atlassian.net', "
            "'read:jira-work write:jira-work offline_access', '\\x01', '\\x02', now()) "
            "ON CONFLICT (tenant_id) DO NOTHING",
            uuid.uuid4(),
            tenant,
        ),
        # Plans and billing (0085): a free account, an expired checkout and a kept invoice.
        ("INSERT INTO billing_account (tenant_id) VALUES (%s)", tenant),
        (
            "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, "
            "billing_interval, plan, price_ref, amount_minor, status) "
            "VALUES (%s, %s, 'checkout', 'stripe', 'USD', 'month', 'starter', 'price_x', 100, "
            "'expired')",
            uuid.uuid4(),
            tenant,
        ),
        (
            "INSERT INTO billing_invoice (tenant_id, provider, ref, status, currency, "
            "amount_due_minor, amount_paid_minor, issued_at, as_of) "
            "VALUES (%s, 'stripe', %s, 'paid', 'USD', 100, 100, now(), now())",
            tenant,
            f"in_{secrets.token_hex(6)}",
        ),
    ]
    for sql, *params in rows:
        owner_sql(sql, *params)


def tenant_rows(owner_sql: Sql, tenant: str) -> dict[str, int]:
    """Rows per table, counted as the superuser (no RLS)."""
    counts: dict[str, int] = {}
    for name, spec in TABLES.items():
        query = f"SELECT count(*) FROM {name} WHERE {spec.tenant_column} = %s"  # noqa: S608
        counts[name] = int(owner_sql(query, tenant)[0][0])
    return counts


def connection_rows(owner_sql: Sql, conn: str) -> dict[str, int]:
    one = "SELECT count(*) FROM {} WHERE connection_id = %s"
    counts = {
        name: int(owner_sql(one.format(name), conn)[0][0])
        for name, spec in TABLES.items()
        if spec.connection == "connection_id"
    }
    counts["cloud_connection"] = int(
        owner_sql("SELECT count(*) FROM cloud_connection WHERE id = %s", conn)[0][0]
    )
    return counts


async def disconnect(client: AsyncClient, tenant: str, headers: dict, conn: str) -> None:
    r = await client.delete(f"/v1/tenants/{tenant}/connections/{conn}", headers=headers)
    assert r.status_code == 204, r.text


# --- Coverage: every workspace table is known to the deletion code ---------------------


def test_every_tenant_table_is_covered_by_the_deletion_code(owner_sql: Sql) -> None:
    with_tenant = {
        r[0]
        for r in owner_sql(
            "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND column_name = 'tenant_id'"
        )
    }
    known = (set(TABLES) - {"tenant"}) | set(KEPT)
    assert with_tenant - known == set(), "add new tenant tables to privacy.deletion.TABLES"
    assert known - with_tenant == set(), "TABLES lists a table without tenant_id"

    # Each table goes with its workspace: tenant_id references tenant ON DELETE CASCADE.
    cascades = {
        r[0]
        for r in owner_sql(
            "SELECT c.conrelid::regclass::text FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
            "WHERE c.contype = 'f' AND c.confrelid = 'tenant'::regclass "
            "AND c.confdeltype = 'c' AND a.attname = 'tenant_id'"
        )
    }
    assert set(TABLES) - {"tenant"} - cascades == set()

    # Every table with a connection_id has a connection scope, and goes with the connection.
    with_connection = {
        r[0]
        for r in owner_sql(
            "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
            "AND column_name = 'connection_id'"
        )
    }
    scoped = {n for n, s in TABLES.items() if s.connection == "connection_id"}
    assert with_connection - set(KEPT) == scoped
    connection_cascades = {
        r[0]
        for r in owner_sql(
            "SELECT conrelid::regclass::text FROM pg_constraint WHERE contype = 'f' "
            "AND confrelid = 'cloud_connection'::regclass AND confdeltype = 'c'"
        )
    }
    assert scoped - connection_cascades == set()


# --- Connection data ------------------------------------------------------------------


async def test_deletes_a_disconnected_connections_data_and_nothing_else(
    client: AsyncClient, login, owner_sql: Sql, outbox: Outbox
) -> None:
    tenant, admin = await workspace(client, login)
    gone_account, kept_account = account_id(), account_id()
    gone = await connection(client, tenant, admin, gone_account)
    kept = await connection(client, tenant, admin, kept_account)
    seed_connection(owner_sql, tenant, gone, gone_account)
    seed_connection(owner_sql, tenant, kept, kept_account)
    seed_workspace(owner_sql, tenant)
    other, other_admin = await workspace(client, login, "Bystander")
    other_account = account_id()
    other_conn = await connection(client, other, other_admin, other_account)
    seed_connection(owner_sql, other, other_conn, other_account)
    other_before = tenant_rows(owner_sql, other)
    kept_before = connection_rows(owner_sql, kept)
    workspace_before = tenant_rows(owner_sql, tenant)

    await disconnect(client, tenant, admin, gone)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{gone}/delete-data",
        json={"confirm": gone_account},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed" and body["kind"] == "connection"
    assert body["targetLabel"] == gone_account
    tables = body["verification"]["tables"]
    assert body["verification"]["verified"] is True
    assert set(tables) == {n for n, s in TABLES.items() if s.connection is not None}
    assert all(t["before"] >= 1 and t["after"] == 0 for t in tables.values()), tables
    assert body["verification"]["unusedTagSetsDeleted"] == 1

    # Gone as seen by the superuser too, not only through RLS.
    assert all(n == 0 for n in connection_rows(owner_sql, gone).values())
    assert owner_sql(
        "SELECT count(*) FROM anomaly WHERE provider_account_id = %s", gone_account
    ) == [(0,)]
    assert owner_sql(
        "SELECT count(*) FROM recommendation WHERE provider_account_id = %s", gone_account
    ) == [(0,)]
    # The other connection, the workspace-wide rows and the other workspace are untouched.
    assert connection_rows(owner_sql, kept) == kept_before
    assert tenant_rows(owner_sql, other) == other_before
    after = tenant_rows(owner_sql, tenant)
    for name, spec in TABLES.items():
        if spec.connection is None and name not in ("tag_set", "notification"):
            assert after[name] == workspace_before[name], name
    assert after["tag_set"] == workspace_before["tag_set"] - 1
    # The confirmation email is logged.
    assert after["notification"] == workspace_before["notification"] + 1

    listed = await client.get(f"/v1/tenants/{tenant}/connections", headers=admin)
    assert [c["id"] for c in listed.json()] == [kept]
    history = (await client.get(f"/v1/tenants/{tenant}/deletions", headers=admin)).json()
    assert [h["id"] for h in history] == [body["id"]]

    log = (await client.get(f"/v1/tenants/{tenant}/audit-log", headers=admin)).json()
    entry = next(e for e in log["entries"] if e["action"] == "connection.data_deleted")
    assert entry["actor"]["type"] == "user"
    assert entry["after"]["tables"] == tables
    assert log["verified"] is True
    assert [e.subject for e in outbox.sent] == [f"Data for AWS account {gone_account} deleted"]


async def test_connection_data_needs_a_disconnect_and_the_typed_account_id(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    tenant, admin = await workspace(client, login)
    account = account_id()
    conn = await connection(client, tenant, admin, account)
    url = f"/v1/tenants/{tenant}/connections/{conn}/delete-data"

    r = await client.post(url, json={"confirm": account}, headers=admin)
    assert r.status_code == 409 and r.json()["code"] == "connection_not_disconnected"
    await disconnect(client, tenant, admin, conn)
    r = await client.post(url, json={"confirm": "000000000000"}, headers=admin)
    assert r.status_code == 422 and r.json()["code"] == "confirmation_mismatch"
    assert owner_sql("SELECT count(*) FROM cloud_connection WHERE id = %s", conn) == [(1,)]
    missing = f"/v1/tenants/{tenant}/connections/{uuid.uuid4()}/delete-data"
    assert (await client.post(missing, json={"confirm": account}, headers=admin)).status_code == 404


async def test_only_admins_of_the_workspace_delete_connection_data(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    tenant, admin = await workspace(client, login)
    account = account_id()
    conn = await connection(client, tenant, admin, account)
    await disconnect(client, tenant, admin, conn)
    url = f"/v1/tenants/{tenant}/connections/{conn}/delete-data"
    for role in ("member", "viewer"):
        headers = await member(client, login, owner_sql, tenant, role)
        r = await client.post(url, json={"confirm": account}, headers=headers)
        assert r.status_code == 403
        assert (
            await client.get(f"/v1/tenants/{tenant}/deletions", headers=headers)
        ).status_code == 403
    # An admin of another workspace cannot even see it.
    _, stranger = await workspace(client, login, "Elsewhere")
    assert (await client.post(url, json={"confirm": account}, headers=stranger)).status_code == 404
    assert owner_sql("SELECT count(*) FROM cloud_connection WHERE id = %s", conn) == [(1,)]


async def test_a_queued_connection_deletion_is_dropped_if_the_account_was_reconnected(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    from cloudoptics.privacy import jobs

    tenant, admin = await workspace(client, login)
    account = account_id()
    conn = await connection(client, tenant, admin, account)
    deletion = uuid.uuid4()
    owner_sql(
        "INSERT INTO data_deletion (id, tenant_id, kind, connection_id, target_label, "
        "scheduled_for) VALUES (%s, %s, 'connection', %s, %s, now())",
        deletion,
        tenant,
        conn,
        account,
    )
    # Still connected (pending): the job leaves the data alone.
    assert await jobs.execute(uuid.UUID(tenant), deletion, datetime.now(UTC)) == "cancelled"
    assert owner_sql("SELECT status FROM data_deletion WHERE id = %s", deletion) == [("cancelled",)]
    assert owner_sql("SELECT count(*) FROM cloud_connection WHERE id = %s", conn) == [(1,)]
    assert await jobs.execute(uuid.UUID(tenant), deletion, datetime.now(UTC)) == "skipped"


async def test_the_deletion_job_emails_the_admins_with_no_connection_held(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """The job commits the deletion, then emails the admins with no database connection held
    (ADR-029 §8), then logs the email in a transaction of its own."""
    from cloudoptics.platform.db import get_engine
    from cloudoptics.privacy import jobs

    held: list[int] = []

    class Counting:
        async def send(self, email: Email) -> None:
            held.append(get_engine().pool.checkedout())

    tenant, admin = await workspace(client, login)
    account = account_id()
    conn = await connection(client, tenant, admin, account)
    await disconnect(client, tenant, admin, conn)
    deletion = uuid.uuid4()
    owner_sql(
        "INSERT INTO data_deletion (id, tenant_id, kind, connection_id, target_label, "
        "scheduled_for) VALUES (%s, %s, 'connection', %s, %s, now())",
        deletion,
        tenant,
        conn,
        account,
    )
    set_mailer(Counting())
    try:
        assert await jobs.execute(uuid.UUID(tenant), deletion, datetime.now(UTC)) == "completed"
    finally:
        set_mailer(None)
    assert held == [0]
    assert owner_sql(
        "SELECT status FROM notification WHERE tenant_id = %s AND kind = 'data_deletion'", tenant
    ) == [("sent",)]


# --- Workspace ------------------------------------------------------------------------


async def test_workspace_deletion_waits_for_the_grace_period_and_can_be_cancelled(
    client: AsyncClient, login, owner_sql: Sql, outbox: Outbox
) -> None:
    from cloudoptics.privacy import jobs

    tenant, admin = await workspace(client, login, "Grace Period Co")
    account = account_id()
    await connection(client, tenant, admin, account)
    url = f"/v1/tenants/{tenant}/deletion"
    assert (await client.get(url, headers=admin)).json()["deletion"] is None

    r = await client.post(url, json={"confirmName": "grace period co"}, headers=admin)
    assert r.status_code == 422 and r.json()["code"] == "confirmation_mismatch"
    r = await client.post(url, json={"confirmName": "Grace Period Co"}, headers=admin)
    assert r.status_code == 202, r.text
    body = r.json()
    scheduled = datetime.fromisoformat(body["deletion"]["scheduledFor"])
    assert timedelta(days=6, hours=23) < scheduled - datetime.now(UTC) <= timedelta(days=7)
    assert body["graceDays"] == 7
    assert body["stacks"] == [
        {
            "awsAccountId": account,
            "accountType": "standalone",
            "stacks": ["cloudoptics-billing-access", "cloudoptics-resource-access"],
        }
    ]
    tenant_view = (await client.get(f"/v1/tenants/{tenant}", headers=admin)).json()
    assert tenant_view["status"] == "deleting"
    again = await client.post(url, json={"confirmName": "Grace Period Co"}, headers=admin)
    assert again.status_code == 409
    [scheduled_mail] = outbox.sent
    assert scheduled_mail.subject.startswith("Workspace Grace Period Co will be deleted on")
    assert account in scheduled_mail.text and "cloudoptics-billing-access" in scheduled_mail.text

    # Not due yet: the poll finds nothing and running it early does nothing.
    assert (tenant, body["deletion"]["id"]) not in await jobs.due()
    deletion = uuid.UUID(body["deletion"]["id"])
    assert await jobs.execute(uuid.UUID(tenant), deletion, datetime.now(UTC)) == "not_due"

    assert (await client.delete(url, headers=admin)).status_code == 204
    assert (await client.get(url, headers=admin)).json()["deletion"] is None
    assert (await client.get(f"/v1/tenants/{tenant}", headers=admin)).json()["status"] == "active"
    assert (await client.delete(url, headers=admin)).status_code == 404
    later = datetime.now(UTC) + timedelta(days=8)
    assert await jobs.execute(uuid.UUID(tenant), deletion, later) == "skipped"
    assert owner_sql("SELECT count(*) FROM tenant WHERE id = %s", tenant) == [(1,)]
    assert outbox.sent[-1].subject == "Deletion of workspace Grace Period Co cancelled"
    actions = [
        e["action"]
        for e in (await client.get(f"/v1/tenants/{tenant}/audit-log", headers=admin)).json()[
            "entries"
        ]
    ]
    assert actions[:2] == ["tenant.deletion_cancelled", "tenant.deletion_scheduled"]


# A statement that fails inside the deletion (module-level SQL, never formatted).
BROKEN_COUNT = "SELECT count(*) FROM r226_no_such_table"


async def test_a_failed_workspace_deletion_surfaces_its_own_error(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of #226 round 2 (N6): a statement that fails while the staff scope is on comes out
    as its own error. Nothing more runs on the aborted transaction (turning the scope off there
    fails with "current transaction is aborted" and hides it); the rollback ends the scope."""
    import psycopg
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from cloudoptics.platform.db import get_sessionmaker, scope
    from cloudoptics.privacy import deletion

    tenant, _ = await workspace(client, login, "Fails Half Way")
    real = deletion.tenant_counts
    calls = 0

    async def fails_after_the_delete(session, tenant_id):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        if calls == 2:
            await session.execute(text(BROKEN_COUNT))
        return await real(session, tenant_id)

    monkeypatch.setattr(deletion, "tenant_counts", fails_after_the_delete)
    with pytest.raises(DBAPIError) as caught:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=uuid.UUID(tenant))
            await deletion.delete_tenant_data(session, uuid.UUID(tenant))
    assert calls == 2
    assert isinstance(caught.value.orig, psycopg.errors.UndefinedTable), type(caught.value.orig)
    # Rolled back: the workspace and its rows are still there.
    assert owner_sql("SELECT count(*) FROM tenant WHERE id = %s", tenant) == [(1,)]


async def test_workspace_deletion_removes_every_table_and_keeps_the_audit_log(
    client: AsyncClient, login, owner_sql: Sql, outbox: Outbox
) -> None:
    from cloudoptics.platform.db import get_sessionmaker, scope
    from cloudoptics.privacy import jobs

    tenant, admin = await workspace(client, login, "Closing Down")
    account = account_id()
    conn = await connection(client, tenant, admin, account)
    seed_connection(owner_sql, tenant, conn, account)
    seed_workspace(owner_sql, tenant)
    viewer = await member(client, login, owner_sql, tenant, "viewer")
    other, other_admin = await workspace(client, login, "Still Here")
    other_account = account_id()
    other_conn = await connection(client, other, other_admin, other_account)
    seed_connection(owner_sql, other, other_conn, other_account)
    seed_workspace(owner_sql, other)
    other_before = tenant_rows(owner_sql, other)
    assert all(n >= 1 for n in tenant_rows(owner_sql, tenant).values())

    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Closing Down"}, headers=admin
    )
    assert r.status_code == 202, r.text
    deletion = r.json()["deletion"]["id"]
    owner_sql(
        "UPDATE data_deletion SET scheduled_for = now() - interval '1 minute' WHERE id = %s",
        deletion,
    )
    assert (tenant, deletion) in await jobs.due()
    audit_before = owner_sql("SELECT count(*) FROM audit_log WHERE tenant_id = %s", tenant)[0][0]

    assert await jobs.execute(uuid.UUID(tenant), uuid.UUID(deletion), datetime.now(UTC)) == (
        "completed"
    )

    assert all(n == 0 for n in tenant_rows(owner_sql, tenant).values())
    assert tenant_rows(owner_sql, other) == other_before
    record = owner_sql("SELECT status, verification FROM data_deletion WHERE id = %s", deletion)[0]
    assert record[0] == "completed"
    verification = record[1]
    assert set(verification["tables"]) == set(TABLES)
    assert all(t["before"] >= 1 and t["after"] == 0 for t in verification["tables"].values())
    assert verification["kept"]["audit_log"] == audit_before

    # The audit log stays, with the deletion as its last entry, and its chain still verifies.
    last = owner_sql(
        "SELECT action, actor_type FROM audit_log WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
        tenant,
    )
    assert last == [("tenant.data_deleted", "system")]
    from cloudoptics.audit.log import verify_chain

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        assert await verify_chain(session, uuid.UUID(tenant)) is True

    # Former members no longer see it; the deletion email went to its admins.
    assert (await client.get(f"/v1/tenants/{tenant}", headers=admin)).status_code == 404
    assert (await client.get(f"/v1/tenants/{tenant}", headers=viewer)).status_code == 404
    me = (await client.get("/v1/me", headers=admin)).json()
    assert tenant not in [m["tenantId"] for m in me["memberships"]]
    done = outbox.sent[-1]
    assert done.subject == "Workspace Closing Down deleted"
    assert "cloudoptics-billing-access" in done.text
    assert await jobs.execute(uuid.UUID(tenant), uuid.UUID(deletion), datetime.now(UTC)) == (
        "skipped"
    )


async def test_only_admins_schedule_or_cancel_a_workspace_deletion(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    tenant, admin = await workspace(client, login, "Guarded")
    url = f"/v1/tenants/{tenant}/deletion"
    for role in ("member", "viewer"):
        headers = await member(client, login, owner_sql, tenant, role)
        assert (
            await client.post(url, json={"confirmName": "Guarded"}, headers=headers)
        ).status_code == 403
        assert (await client.delete(url, headers=headers)).status_code == 403
    _, stranger = await workspace(client, login, "Guarded")
    assert (
        await client.post(url, json={"confirmName": "Guarded"}, headers=stranger)
    ).status_code == 404
    assert (await client.get(url, headers=admin)).json()["deletion"] is None
