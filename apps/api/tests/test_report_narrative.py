"""The report's wording by Claude (plan Task 26; Q7 = A, X2, review I5).

Every test uses a fake ``AsyncAnthropic``: nothing here, or in CI, calls the API. The fake
records the request and answers with a canned response."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs
from test_report_pack import _pack
from test_report_validate import LISTED, PENDING, PID, SAVING, WHY, pack

from cloudoptics.costmap.report import narrative
from cloudoptics.costmap.report.copy import template_text
from cloudoptics.costmap.report.narrative import (
    SYSTEM_PROMPT,
    TIMEOUT_NOTE,
    sections_schema,
    write_narrative,
)
from cloudoptics.costmap.report.pack import pack_json
from cloudoptics.platform.settings import Settings, get_settings

KEY = "sk-ant-test-NEVER-LOGGED-123"
MODEL_TEXT = "MODEL-OUTPUT-MUST-NOT-BE-LOGGED"
SRC = Path(__file__).resolve().parents[1] / "src" / "cloudoptics"
GOOD_SUMMARY = f"For [[web service 1]], our estimate is a saving of {SAVING} [{PID}]."


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "narrative_enabled": True,
        "anthropic_api_key": SecretStr(KEY),
        "narrative_model": "claude-opus-5-5",
        "narrative_timeout_s": 60.0,
    }
    return get_settings().model_copy(update={**base, **kw})


def reply(
    sections: dict[str, str],
    *,
    stop: str = "end_turn",
    model: str = "claude-opus-5-5",
    raw: str | None = None,
) -> Any:
    body = (
        raw
        if raw is not None
        else json.dumps({"sections": [{"id": k, "text": v} for k, v in sections.items()]})
    )
    return SimpleNamespace(
        model=model,
        stop_reason=stop,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=body),
        ],
        usage=SimpleNamespace(
            input_tokens=3100,
            output_tokens=2400,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=900,
        ),
    )


class FakeMessages:
    def __init__(self, response: Any = None, exc: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response = response
        self.exc = exc

    async def create(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if self.exc is not None:
            raise self.exc
        return self.response


class FakeClient:
    def __init__(self, response: Any = None, exc: BaseException | None = None) -> None:
        self.messages = FakeMessages(response, exc)
        self.beta = SimpleNamespace(messages=self.messages)


def request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that forgets its fake fails instead of reaching the network."""

    def refuse(*a: Any, **kw: Any) -> Any:
        raise AssertionError("no real Anthropic client in tests")

    monkeypatch.setattr(narrative.anthropic, "AsyncAnthropic", refuse)


def templates(p: Any) -> dict[str, str]:
    return {s: narrative._finish(template_text(s, p), p, {}) for s in p.sections}


@pytest.mark.parametrize(
    ("kw", "tenant"),
    [
        ({"narrative_enabled": False}, True),
        ({}, False),
        ({"anthropic_api_key": None}, True),
        ({"anthropic_api_key": SecretStr("")}, True),
    ],
)
async def test_disabled_or_no_key_uses_template_without_call(
    kw: dict[str, Any], tenant: bool
) -> None:
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))
    n = await write_narrative(pack(), settings=settings(**kw), tenant_enabled=tenant, client=fake)
    assert fake.messages.calls == []
    assert n.model_id is None and n.note is None and n.usage is None
    assert set(n.source.values()) == {"template"}
    assert n.sections == templates(pack())
    # Off without a client: none is made (the autouse fixture would fail the test).
    n = await write_narrative(pack(), settings=settings(**kw), tenant_enabled=tenant)
    assert set(n.source.values()) == {"template"}


async def test_request_shape() -> None:
    p = pack()
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))
    await write_narrative(p, settings=settings(), tenant_enabled=True, client=fake)
    (call,) = fake.messages.calls
    assert set(call) == {
        "model",
        "max_tokens",
        "betas",
        "fallbacks",
        "system",
        "messages",
        "output_config",
    }
    assert "tools" not in call and "thinking" not in call and "temperature" not in call
    assert call["model"] == "claude-opus-5-5"
    assert call["max_tokens"] == 16000
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert call["system"] == [
        {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
    ]
    assert call["messages"] == [{"role": "user", "content": pack_json(p)}]
    assert call["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": sections_schema(p)},
    }
    schema = call["output_config"]["format"]["schema"]
    item = schema["properties"]["sections"]["items"]
    assert item["properties"]["id"] == {"enum": ["summary", WHY]}
    assert item["additionalProperties"] is False and schema["additionalProperties"] is False


async def test_client_made_with_key_timeout_and_no_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[dict[str, Any]] = []
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))

    def make(**kw: Any) -> Any:
        made.append(kw)
        return fake

    monkeypatch.setattr(narrative.anthropic, "AsyncAnthropic", make)
    await write_narrative(pack(), settings=settings(narrative_timeout_s=42.0), tenant_enabled=True)
    assert made == [{"api_key": KEY, "timeout": 42.0, "max_retries": 0}]
    assert len(fake.messages.calls) == 1


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "pause_turn"])
async def test_refusal_and_max_tokens_fall_back(stop: str) -> None:
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}, stop=stop))
    n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert set(n.source.values()) == {"template"}
    assert n.sections == templates(pack())
    assert n.model_id is None and n.usage is not None


@pytest.mark.parametrize("raw", ["not json", "[]", '{"sections": "x"}', '{"other": []}'])
async def test_unreadable_answer_falls_back(raw: str) -> None:
    fake = FakeClient(reply({}, raw=raw))
    n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert set(n.source.values()) == {"template"}


async def test_failing_section_falls_back_alone() -> None:
    bad_why = template_text(WHY, pack()).replace("$412.50", "$999.00") + f" {MODEL_TEXT}"
    fake = FakeClient(reply({"summary": GOOD_SUMMARY, WHY: bad_why}))
    with capture_logs() as logs:
        n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert n.source == {"summary": "llm", WHY: "template"}
    assert n.sections["summary"] == GOOD_SUMMARY.replace("[[web service 1]]", "web service 1")
    assert n.sections[WHY] == templates(pack())[WHY]
    assert n.problems == {WHY: ("number_not_in_pack",)}
    assert n.model_id == "claude-opus-5-5"
    assert MODEL_TEXT not in repr(logs) and "$999.00" not in repr(logs)
    rejected = [e for e in logs if e["event"] == "costmap.narrative.sections_rejected"]
    assert rejected and rejected[0]["problems"] == {WHY: ("number_not_in_pack",)}


async def test_missing_or_repeated_section_falls_back() -> None:
    raw = json.dumps(
        {
            "sections": [
                {"id": "summary", "text": GOOD_SUMMARY},
                {"id": WHY, "text": template_text(WHY, pack())},
                {"id": WHY, "text": template_text(WHY, pack())},
            ]
        }
    )
    n = await write_narrative(
        pack(), settings=settings(), tenant_enabled=True, client=FakeClient(reply({}, raw=raw))
    )
    assert n.source == {"summary": "llm", WHY: "template"}
    assert n.problems == {WHY: ("missing",)}


async def test_no_model_id_when_nothing_written_is_shown() -> None:
    """The model answered, but no section passed: the report names no model."""
    fake = FakeClient(reply({"summary": "It saves twice as much.", WHY: "Nothing cited."}))
    n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert set(n.source.values()) == {"template"}
    assert n.model_id is None and n.usage is not None


async def test_timeout_note() -> None:
    fake = FakeClient(exc=anthropic.APITimeoutError(request=request()))
    with capture_logs() as logs:
        n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert n.note == TIMEOUT_NOTE == "Some wording is plain because it took too long"
    assert set(n.source.values()) == {"template"} and n.model_id is None
    assert [e for e in logs if e["event"] == "costmap.narrative.failed"] == [
        {"event": "costmap.narrative.failed", "error": "APITimeoutError", "log_level": "warning"}
    ]


@pytest.mark.parametrize(
    "exc",
    [
        anthropic.APIConnectionError(request=request()),
        anthropic.APIStatusError(
            f"bad {KEY} {MODEL_TEXT}",
            response=httpx2.Response(500, request=request()),
            body={"error": MODEL_TEXT},
        ),
        RuntimeError(f"{KEY} {MODEL_TEXT}"),
    ],
)
async def test_errors_fall_back_and_log_the_class_only(
    exc: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeClient(exc=exc)
    with capture_logs() as logs:
        n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert set(n.source.values()) == {"template"} and n.note is None
    failed = [e for e in logs if e["event"] == "costmap.narrative.failed"]
    assert failed == [
        {"event": "costmap.narrative.failed", "error": type(exc).__name__, "log_level": "warning"}
    ]
    for text in (repr(logs), caplog.text):
        assert KEY not in text and MODEL_TEXT not in text


async def test_model_id_is_served_model() -> None:
    """A refusal fallback changes the model that answered (FQ10): we record that one."""
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}, model="claude-opus-5"))
    n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    assert n.model_id == "claude-opus-5"


async def test_labels_mapped_back_only_after_validation() -> None:
    names = {"w-a": "checkout-web", "w-b": "orders-db"}
    forbidden = ("checkout-web", "orders-db")
    # Allowed: validated text gets the real names; the template's markers too.
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))
    n = await write_narrative(
        pack(True),
        settings=settings(),
        tenant_enabled=True,
        names=names,
        forbidden=forbidden,
        client=fake,
    )
    assert n.sections["summary"] == GOOD_SUMMARY.replace("[[web service 1]]", "checkout-web")
    assert n.sections[WHY].startswith(
        "We recommend moving checkout-web to Amazon ECS on AWS Fargate"
    )
    # The model never got a name: the request holds labels only.
    sent = json.dumps(fake.messages.calls[0], default=str)
    assert "checkout-web" not in sent and "orders-db" not in sent
    # A real name written by the model is a leak even when names are allowed: rejected.
    leak = GOOD_SUMMARY.replace("[[web service 1]]", "checkout-web")
    fake = FakeClient(reply({"summary": leak}))
    n = await write_narrative(
        pack(True),
        settings=settings(),
        tenant_enabled=True,
        names=names,
        forbidden=forbidden,
        client=fake,
    )
    assert n.source["summary"] == "template" and n.problems["summary"] == ("name_leak",)
    # Not allowed: markers become plain labels, the names stay out.
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))
    n = await write_narrative(
        pack(False), settings=settings(), tenant_enabled=True, names=names, client=fake
    )
    assert n.sections["summary"] == GOOD_SUMMARY.replace("[[web service 1]]", "web service 1")
    assert all("checkout-web" not in t for t in n.sections.values())


async def test_key_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logs:
        for client in (
            FakeClient(reply({"summary": GOOD_SUMMARY + f" {MODEL_TEXT}"})),
            FakeClient(reply({"summary": GOOD_SUMMARY}, stop="refusal")),
            FakeClient(exc=anthropic.APITimeoutError(request=request())),
        ):
            await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=client)
    assert logs
    for text in (repr(logs), caplog.text):
        assert KEY not in text
        assert MODEL_TEXT not in text
        assert pack_json(pack()) not in text
    assert KEY not in repr(settings())


async def test_only_customer_pack_sent() -> None:
    """Review I5: the request holds the customer pack only, so no pending item's saving."""
    _, staff, _ = _pack(True)
    _, customer, _ = _pack(False)
    pid = next(k for k in staff.items if k.endswith("lambda_event-x86-64"))
    saving = staff.items[pid]["saving_month"]  # type: ignore[index]
    fake = FakeClient(reply({}, raw='{"sections": []}'))
    await write_narrative(customer, settings=settings(), tenant_enabled=True, client=fake)
    sent = fake.messages.calls[0]["messages"][0]["content"]
    assert sent == pack_json(customer)
    for value in (saving["p10"], saving["p50"], saving["p90"], saving["text"]):
        assert value not in sent
    assert '"being_checked"' in sent


async def test_usage_logged_with_thinking_tokens() -> None:
    """FQ2: input, output (thinking counted as output) and cache tokens per report."""
    fake = FakeClient(reply({"summary": GOOD_SUMMARY}))
    with capture_logs() as logs:
        n = await write_narrative(pack(), settings=settings(), tenant_enabled=True, client=fake)
    usage = [e for e in logs if e["event"] == "costmap.narrative.usage"]
    assert usage == [
        {
            "event": "costmap.narrative.usage",
            "model": "claude-opus-5-5",
            "stop_reason": "end_turn",
            "input_tokens": 3100,
            "output_tokens": 2400,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 900,
            "log_level": "info",
        }
    ]
    assert n.usage is not None and n.usage.output_tokens == 2400


def test_only_narrative_imports_anthropic() -> None:
    """S31/S40: across the whole API, only ``costmap/report/narrative.py`` imports anthropic."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(n == "anthropic" or n.startswith("anthropic.") for n in names):
                found.append(path.relative_to(SRC).as_posix())
    assert sorted(set(found)) == ["costmap/report/narrative.py"]


def test_system_prompt_fixed_and_plain() -> None:
    for rule in (
        "Use only the pack",
        "Cite a fact or plan id",
        "Copy every number exactly",
        "Never compute",
        "only by its label",
        "being_checked",
        "our estimate",
        "never write a number in words",
        "one-off",
        "only facts and items about that part",
        "web address",
        "a couple",
        "Graviton4",
        "right against a number",
        "however you refer to it",
        "Write only in English",
        "magnitude after a number",
    ):
        assert rule in SYSTEM_PROMPT, rule
    assert "{" not in SYSTEM_PROMPT  # a constant, never formatted with data
    assert LISTED and PENDING  # the fixture pack holds a listed and a pending item
