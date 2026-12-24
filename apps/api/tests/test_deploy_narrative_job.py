"""The report job's wording step and the workspace's wording settings (plan Task 26).

- Every ready report stores template text for each section first (``narrative_source``
  "template", no ``model_id``); then, with the wording step on for the platform and the
  workspace and a key set, Claude's validated text replaces the sections that pass.
- ``narrativeEnabled`` and ``narrativeRealNames`` are on ``PATCH /v1/tenants/{t}``: admin only,
  audited.

The Anthropic client is a fake: nothing here calls the API."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from httpx import AsyncClient
from pydantic import SecretStr
from structlog.testing import capture_logs
from test_costmap_routes import as_role
from test_deploy_report_job import profiled, report
from test_deploy_routes_done import audits
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap.report import narrative
from cloudoptics.costmap.report.copy import NOTHING_TO_RECOMMEND
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

KEY = "sk-ant-test-NEVER-LOGGED-456"


def _stored(owner_sql, group: str) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT narrative, narrative_source, model_id, wording_note, pack FROM map_report "
        "WHERE group_id = %s AND status = 'ready' ORDER BY created_at DESC LIMIT 1",
        group,
    )
    return tuple(row)


class _Fake:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=self)

    async def create(self, **kw: Any) -> Any:
        self.calls.append(kw)
        body = {"sections": [{"id": "summary", "text": NOTHING_TO_RECOMMEND}]}
        return SimpleNamespace(
            model="claude-opus-5-5",
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=json.dumps(body))],
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=20,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


async def test_report_stores_template_wording_without_a_call(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    def refuse(**kw: Any) -> Any:
        raise AssertionError("no Anthropic client when the wording step is off")

    monkeypatch.setattr(narrative.anthropic, "AsyncAnthropic", refuse)
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        assert await report(w, group) == "ready"
        sections, source, model_id, note, pack = _stored(owner_sql, group)
        assert set(sections) == set(pack["sections"]) and "summary" in sections
        assert set(source.values()) == {"template"} and set(source) == set(sections)
        assert model_id is None and note is None
        assert all("[[" not in t for t in sections.values())  # markers become labels
    finally:
        clear(owner_sql, w)


async def test_report_job_uses_claude_wording_when_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    fake = _Fake()
    made: list[dict[str, Any]] = []

    def make(**kw: Any) -> Any:
        made.append(kw)
        return fake

    monkeypatch.setattr(narrative.anthropic, "AsyncAnthropic", make)
    settings = get_settings()
    monkeypatch.setattr(settings, "narrative_enabled", True)
    monkeypatch.setattr(settings, "anthropic_api_key", SecretStr(KEY))
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        # Off for a workspace until its admin turns it on (0072): template text, nothing sent.
        assert owner_sql("SELECT narrative_enabled FROM tenant WHERE id = %s", w.tenant) == [
            (False,)
        ]
        assert await report(w, group) == "ready"
        assert fake.calls == [] and made == []
        assert set(_stored(owner_sql, group)[1].values()) == {"template"}
        # On: one request with the stored customer pack; the summary passes and is shown.
        owner_sql("UPDATE tenant SET narrative_enabled = true WHERE id = %s", w.tenant)
        with capture_logs() as logs:
            assert await report(w, group, DAY1 + timedelta(minutes=5)) == "ready"
        sections, source, model_id, note, pack = _stored(owner_sql, group)
        assert len(fake.calls) == 1 and made[0]["max_retries"] == 0
        sent = json.loads(fake.calls[0]["messages"][0]["content"])
        assert sent["sections"] == pack["sections"]
        assert source["summary"] == "llm" and sections["summary"] == NOTHING_TO_RECOMMEND
        assert model_id == "claude-opus-5-5" and note is None
        assert KEY not in repr(logs)
        done = [e for e in logs if e["event"] == "costmap.report.narrative"]
        assert done and done[0]["llm"] == 1
    finally:
        clear(owner_sql, w)


async def test_report_job_keeps_template_when_wording_fails(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    class Broken:
        def __init__(self, **kw: Any) -> None:
            raise RuntimeError(f"broken {KEY}")

    monkeypatch.setattr(narrative.anthropic, "AsyncAnthropic", Broken)
    settings = get_settings()
    monkeypatch.setattr(settings, "narrative_enabled", True)
    monkeypatch.setattr(settings, "anthropic_api_key", SecretStr(KEY))
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        owner_sql("UPDATE tenant SET narrative_enabled = true WHERE id = %s", w.tenant)
        with capture_logs() as logs:
            assert await report(w, group) == "ready"
        assert set(_stored(owner_sql, group)[1].values()) == {"template"}
        failed = [e for e in logs if e["event"] == "costmap.report.narrative_failed"]
        assert [e["error"] for e in failed] == ["RuntimeError"]
        assert KEY not in repr(logs)
    finally:
        clear(owner_sql, w)


async def test_tenant_narrative_settings_admin_only_and_audited(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    admin = await login()
    r = await client.post("/v1/tenants", json={"name": "Words", "countryCode": "GB"}, headers=admin)
    tenant = r.json()["id"]
    path = f"/v1/tenants/{tenant}"
    got = (await client.get(path, headers=admin)).json()
    # Both off for a new workspace (0072: opt-in).
    assert (got["narrativeEnabled"], got["narrativeRealNames"]) == (False, False)
    for role in ("member", "viewer"):
        other = await as_role(client, login, owner_sql, tenant, role)
        for change in ({"narrativeEnabled": True}, {"narrativeRealNames": True}):
            r = await client.patch(path, headers=other, json=change)
            assert r.status_code == 403, (role, change)
    assert owner_sql(
        "SELECT narrative_enabled, narrative_real_names FROM tenant WHERE id = %s", tenant
    ) == [(False, False)]
    assert not [
        a for a in audits(owner_sql, tenant, "tenant.updated") if "narrative_enabled" in a[2]
    ]
    r = await client.patch(
        path, headers=admin, json={"narrativeEnabled": True, "narrativeRealNames": True}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["narrativeEnabled"], r.json()["narrativeRealNames"]) == (True, True)
    # Another field alone leaves them as they are.
    r = await client.patch(path, headers=admin, json={"name": "Words 2"})
    assert (r.json()["narrativeEnabled"], r.json()["narrativeRealNames"]) == (True, True)
    assert owner_sql(
        "SELECT narrative_enabled, narrative_real_names FROM tenant WHERE id = %s", tenant
    ) == [(True, True)]
    updates = [
        (before, after)
        for _, before, after in audits(owner_sql, tenant, "tenant.updated")
        if "narrative_enabled" in after or "narrative_real_names" in after
    ]
    assert updates == [
        (
            {"narrative_enabled": False, "narrative_real_names": False},
            {"narrative_enabled": True, "narrative_real_names": True},
        )
    ]
