"""Questions 5 and 6 (plan Task 22, ADR-024 §6.4, A3; Q-A5 and Q-A6).

``PUT …/answers`` takes optional ``replaceable`` and ``firstRequestDelay`` ("yes", "no",
"dont_know" or null) for a workspace with deployment advice. A key left out keeps the stored
value; an explicit null clears it (PR 10a review I1, I2). With deployment advice on, a confirmed
application with no answers yet has an ``answers`` object with all six questions null. Without
it, the two keys are neither shown nor stored, so the four questions work exactly as before.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_answers import ALL, answers_path, confirmed
from test_costmap_group_routes import WEB_FIXTURES, Built, detail, stable

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.report import copy
from cloudoptics.platform.settings import get_settings

SIX = ("live", "downtime", "sensitivity", "busiest", "replaceable", "firstRequestDelay")


@pytest.fixture(autouse=True)
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Reports the route queues, recorded instead of sent."""
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def record(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
        calls.append((tenant_id, group_id))

    monkeypatch.setattr(deploy_jobs, "defer_report", record)
    return calls


#: An answers object without deployment advice (ADR-023 section 4): nothing of S5b in it.
FOUR_QUESTION_KEYS = {
    "live",
    "downtime",
    "sensitivity",
    "busiest",
    "busiestTz",
    "complete",
    "answeredAt",
}


def deploy_on(monkeypatch: pytest.MonkeyPatch, w: Built) -> None:
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", w.tenant)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")  # the route queues reports


async def put(client: AsyncClient, w: Built, gid: str, body: dict[str, Any]) -> Any:
    return await client.put(answers_path(w, gid), headers=w.headers, json=body)


async def test_put_q5_q6_round_trip(client: AsyncClient, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    r = await put(client, w, g["id"], {**ALL, "replaceable": "yes", "firstRequestDelay": "no"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["replaceable"], got["firstRequestDelay"]) == ("yes", "no")
    assert got["complete"] is True  # still the four questions only
    d = await detail(client, w, g["id"])
    assert (d["answers"]["replaceable"], d["answers"]["firstRequestDelay"]) == ("yes", "no")
    [(r5, r6)] = owner_sql(
        "SELECT replaceable, first_request_delay FROM map_group_answer WHERE group_id = %s",
        g["id"],
    )
    assert (r5, r6) == ("yes", "no")
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    path = WEB_FIXTURES / "costmap.answers.json"
    path.write_text(json.dumps(stable(got, {}), indent=2, sort_keys=True) + "\n", encoding="utf-8")


async def test_q5_q6_optional_four_answers_unchanged(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    r = await put(client, w, g["id"], ALL)
    assert r.status_code == 200, r.text
    assert (r.json()["replaceable"], r.json()["firstRequestDelay"]) == (None, None)
    assert r.json()["complete"] is True and r.json()["live"] == "live"


async def test_without_deploy_advice_keys_neither_shown_nor_stored(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    r = await put(client, w, g["id"], {**ALL, "replaceable": "no"})
    assert r.status_code == 200, r.text
    # #174 review M5: exactly the seven keys the four-question web knows, on PUT and GET.
    assert set(r.json()) == FOUR_QUESTION_KEYS
    d = await detail(client, w, g["id"])
    assert set(d["answers"]) == FOUR_QUESTION_KEYS
    [(r5,)] = owner_sql("SELECT replaceable FROM map_group_answer WHERE group_id = %s", g["id"])
    assert r5 is None


async def test_invalid_value_422(client: AsyncClient, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    for body in ({"replaceable": "maybe"}, {"firstRequestDelay": True}, {"replaceable": "Yes"}):
        r = await put(client, w, g["id"], {**ALL, **body})
        assert r.status_code == 422, body


async def test_missing_q5_q6_keys_keep_stored_values(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    first = await put(
        client, w, g["id"], {**ALL, "replaceable": "dont_know", "firstRequestDelay": "yes"}
    )
    assert first.status_code == 200, first.text
    # An old web (or one that never loaded them) leaves both keys out: both are kept.
    kept = await put(client, w, g["id"], {**ALL, "answeredAt": first.json()["answeredAt"]})
    assert kept.status_code == 200, kept.text
    assert (kept.json()["replaceable"], kept.json()["firstRequestDelay"]) == ("dont_know", "yes")
    # An explicit null clears only that one.
    cleared = await put(
        client, w, g["id"], {**ALL, "answeredAt": kept.json()["answeredAt"], "replaceable": None}
    )
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["replaceable"], cleared.json()["firstRequestDelay"]) == (None, "yes")


async def test_unanswered_group_returns_all_six_keys_null(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    assert (await detail(client, w, g["id"]))["answers"] is None  # deployment advice off
    deploy_on(monkeypatch, w)
    answers = (await detail(client, w, g["id"]))["answers"]
    assert answers is not None
    assert {k: answers[k] for k in SIX} == dict.fromkeys(SIX)
    assert answers["answeredAt"] is None and answers["complete"] is False
    # The first save still sends answeredAt null, as before.
    r = await put(client, w, g["id"], {"replaceable": "yes", "answeredAt": None})
    assert r.status_code == 200, r.text


async def test_answer_change_queues_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, queued
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    one = await put(client, w, g["id"], {**ALL, "replaceable": "yes"})
    assert one.status_code == 200, one.text
    await costmap_jobs.settle()
    assert queued == [(uuid.UUID(w.tenant), uuid.UUID(g["id"]))]
    # Saving the same answers again queues nothing.
    same = await put(
        client, w, g["id"], {**ALL, "replaceable": "yes", "answeredAt": one.json()["answeredAt"]}
    )
    assert same.status_code == 200, same.text
    await costmap_jobs.settle()
    assert len(queued) == 1
    # #174 review M3: any answer change queues it, the four questions included (the report
    # reads them all: vetoes, moves and the busiest-hours time zone).
    four = await put(
        client,
        w,
        g["id"],
        {**ALL, "live": "internal", "answeredAt": same.json()["answeredAt"]},
    )
    assert four.status_code == 200, four.text
    await costmap_jobs.settle()
    assert len(queued) == 2
    tz = await put(
        client,
        w,
        g["id"],
        {
            **ALL,
            "live": "internal",
            "busiestTz": "Asia/Tokyo",
            "answeredAt": four.json()["answeredAt"],
        },
    )
    assert tz.status_code == 200, tz.text
    await costmap_jobs.settle()
    assert len(queued) == 3
    six = await put(
        client,
        w,
        g["id"],
        {**ALL, "firstRequestDelay": "no", "answeredAt": tz.json()["answeredAt"]},
    )
    assert six.status_code == 200, six.text
    await costmap_jobs.settle()
    assert len(queued) == 4
    monkeypatch.setattr(get_settings(), "jobs_mode", "inline")  # inline: the profile run queues it
    seven = await put(
        client,
        w,
        g["id"],
        {**ALL, "firstRequestDelay": "yes", "answeredAt": six.json()["answeredAt"]},
    )
    assert seven.status_code == 200, seven.text
    await costmap_jobs.settle()
    assert len(queued) == 4


async def test_refused_save_queues_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, queued
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    deploy_on(monkeypatch, w)
    assert (await put(client, w, g["id"], {**ALL, "replaceable": "yes"})).status_code == 200
    stale = await put(client, w, g["id"], {**ALL, "replaceable": "no"})  # answeredAt null: 409
    assert stale.status_code == 409
    await costmap_jobs.settle()
    assert len(queued) == 1


async def test_couldnt_see_line_until_q5_answered(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w, g = await confirmed(client, login, owner_sql)

    def keys(d: dict[str, Any]) -> list[str]:
        return [c["key"] for c in d["couldntSee"]]

    assert "replaceable" not in keys(await detail(client, w, g["id"]))  # advice off
    deploy_on(monkeypatch, w)
    d = await detail(client, w, g["id"])
    (line,) = [c for c in d["couldntSee"] if c["key"] == "replaceable"]
    assert "question 5" in line["detail"]
    r = await put(client, w, g["id"], {**ALL, "replaceable": "no"})
    assert r.status_code == 200, r.text
    assert "replaceable" not in keys(await detail(client, w, g["id"]))


def test_build_contexts_reads_both_answers() -> None:
    row = SimpleNamespace(
        live="live",
        downtime="hours",
        sensitivity="internal",
        busiest="evenings",
        busiest_tz=None,
        replaceable="no",
        first_request_delay="dont_know",
    )
    got = deploy_jobs._answers(row)
    assert (got.replaceable, got.first_request_delay) == ("no", "dont_know")
    assert "replaceable" in deploy_jobs.GROUP_ANSWERS.text
    assert "first_request_delay" in deploy_jobs.GROUP_ANSWERS.text


def test_question_words_match_the_web() -> None:
    """The API copy module and the web's words.ts hold the same question text (S45)."""
    words = (
        Path(__file__).resolve().parents[3] / "apps" / "web" / "src" / "pages" / "applications"
    ) / "words.ts"
    web = words.read_text(encoding="utf-8")
    for question, why in copy.QUESTIONS.values():
        assert question in web and why in web
        for word in ("finops", "topology", "allocation key", "showback", "monte carlo", "p50"):
            assert word not in (question + why).lower()
