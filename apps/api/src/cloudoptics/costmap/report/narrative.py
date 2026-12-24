"""The report's wording by Claude (plan Task 26; Q7 = A, X2; ADR-023 §10.4 and §10.5).

The only module that imports ``anthropic`` (S40; ``test_no_llm_or_write_calls_in_costmap``).

``write_narrative`` gets the **customer** evidence pack only (``report.pack``: approved and
visible items, labels in place of names; review I5). It sends that pack, as canonical JSON, in
one request, and asks for every section of the pack as JSON. Each section the model writes is
shown only when it passes the validator (``report.validate``); every other section, and every
section when the feature is off, the workspace turned it off, there is no key, the request
fails, times out, is refused or is cut short, gets template text (``report.copy``). Model text
that failed is never shown, stored or logged: logs carry the error's class, the section ids,
the validator's fixed problem codes, the model id and the token counts, never the text, the
pack, an exception's message or the key.

Real names: the pack carries labels only, so Claude never sees a resource name, ARN or id. When
the workspace admin allowed real names (``tenant.narrative_real_names``), the ``[[label]]``
markers of validated text are replaced by the real names afterwards (``labels.restore``);
otherwise the markers become plain labels ("database 2").

Re-rendering a report reads the stored wording and never calls the model (ADR-023 §10.5,
Task 27).

**Anthropic docs check (N1, read 23 Dec 2026).**

- Models and prices (https://platform.claude.com/docs/en/about-claude/pricing): "Claude Opus 5.5
  | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok | $20 / MTok" (base input, 5-minute cache
  write, 1-hour cache write, cache hit, output); "Claude Sonnet 5.5 | $2 / MTok | $2.50 / MTok |
  $4 / MTok | $0.10 / MTok | $10 / MTok". The page also lists Claude Opus 5.6 and Claude Sonnet
  5.6 at the same prices; the model is a setting (``narrative_model``, O11).
- Structured outputs (https://platform.claude.com/docs/en/build-with-claude/structured-outputs):
  "Send your schema in ``output_config.format`` with ``type: "json_schema"``"; claude-opus-5-5
  is among the supported models; "Check the stop reason before you parse. A refusal or the
  token limit can end a response early."
- Refusals and fallback
  (https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/server-side-fallback):
  "Set ``fallbacks`` to ``"default"`` to retry on the model that Anthropic recommends for the
  refusal's category", beta ``server-side-fallback-2026-07-01``, claude-opus-5-5 supported, on
  ``client.beta.messages.create``. With a schema
  (…/server-side-fallback/responses#structured-outputs-and-strict-tool-use): "With structured
  outputs or strict tool use, you can receive a refusal with no further fallback attempt" (cases
  listed there), and "The top-level ``model`` names the model that produced the returned
  message." The combination is documented as supported, with those cases ending in a refusal,
  which gives template text here.
- SDK: ``anthropic`` 2.25.0 (released on PyPI 22 Dec 2026), which sends API version 2026-10-21.
  It is built on ``httpx2``: its metadata says ``Requires-Dist: httpx2<3,>=2.0.0`` and
  ``anthropic/_base_client.py`` imports ``httpx2``. Claude Opus 5.5 thinks adaptively and
  rejects ``thinking: disabled``; no ``thinking`` or ``temperature`` is sent.
  Thinking tokens are billed as output tokens.

Network: this module never calls the API in tests or CI (the tests pass a fake client).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

import anthropic
import structlog
from anthropic.types.beta import BetaMessageParam, BetaOutputConfigParam, BetaTextBlockParam

from cloudoptics.costmap.report.copy import template_text
from cloudoptics.costmap.report.labels import MARKER, restore
from cloudoptics.costmap.report.pack import Pack, pack_json
from cloudoptics.costmap.report.validate import validate

if TYPE_CHECKING:
    from cloudoptics.platform.settings import Settings

__all__ = [
    "SYSTEM_PROMPT",
    "TIMEOUT_NOTE",
    "Narrative",
    "Usage",
    "sections_schema",
    "write_narrative",
]

log = structlog.get_logger()

Source = Literal["llm", "template"]

MAX_TOKENS = 16000
EFFORT: Final = "medium"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_NOTE = "Some wording is plain because it took too long"

SYSTEM_PROMPT = """\
You write parts of a cloud cost report for the customer who owns the application. The user \
message is the evidence pack: JSON with "facts" (ids starting F-), "items" (plan ids starting \
P-), "sections" (the parts to write) and "labels" (the names of the application's parts).

Write each section listed in "sections", and nothing else:
- "summary": a short overview of what we recommend for the application.
- "why:<P-id>": why we recommend that plan item, from its numbers and the facts about the part \
it belongs to.

Rules:
- Use only the pack. Add nothing from elsewhere: no prices, limits or advice the pack doesn't \
hold.
- Cite a fact or plan id for every claim, in square brackets before the sentence's full stop, \
for example "[P-web-service-1-ecs_fargate]" or "[F-cost-web-service-1]". Cite only ids in the \
pack.
- Copy every number exactly as written in the pack, in a sentence that cites the fact or item \
it comes from. Quote a range, a payback or an effort whole, as its "text" (for example "$40 to \
$95 a month, likely $70"), never one end of it on its own.
- Never compute, round, add up or compare numbers, and never write a number in words: no \
"one", "first", "half", "twice", "tenfold", "a couple", "a pair", "a score" or the like \
("one-off" is fine), no Roman numerals and no other digits or symbols. Only the pack's strings \
carry numbers. Write only in English: no number words of any other language, and no \
magnitude after a number ("k", "M", "bn"). Product names with a digit may be written as they \
are: EC2, S3, x86, arm64, IPv4, IPv6, Graviton2, Graviton3, Graviton4 and "Serverless v2"; no \
other word with a digit in it.
- Don't put a letter, a digit or the signs "\u00d7" or "\u2248" right against a number you \
quote: leave a space. Write plain English letters (accented letters such as "\u00e9" are fine) \
and ordinary punctuation; no other symbols, emoji or letters from other alphabets.
- A sentence that names a part may cite and quote only facts and items about that part. Put a \
figure about the whole application in a sentence that names no part.
- Name a part of the application only by its label inside double square brackets, for example \
[[database 2]]. Never write any other name, id, ARN, account or web address.
- An item whose status is "being_checked" is being checked by Cloudboosta: you may say so, but \
never give it a number or describe what it would save. A sentence that names a part with \
an item being checked holds no number at all, and never attach a number to that part however \
you refer to it (a pronoun, its option's name or a noun such as "the database").
- Plain words for someone who isn't a cloud specialist. Short sentences, no headings, lists or \
tables. Never use the words "FinOps", "Monte Carlo", "P50", "topology", "showback" or \
"allocation key".
- Our figures are estimates: say "our estimate" where it helps.
"""


@dataclass(frozen=True)
class Usage:
    """Tokens one request used (thinking tokens are counted, and billed, as output)."""

    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int


@dataclass(frozen=True)
class Narrative:
    sections: dict[str, str]
    source: dict[str, Source]
    #: The model that wrote at least one shown section (a refusal fallback can change it; FQ10),
    #: else None.
    model_id: str | None
    note: str | None
    usage: Usage | None = None
    #: The validator's problem codes for each section whose model text was not shown.
    problems: dict[str, tuple[str, ...]] = field(default_factory=dict)


def sections_schema(pack: Pack) -> dict[str, Any]:
    """The JSON the model answers in: one entry per section of ``pack``."""
    return {
        "type": "object",
        "properties": {
            "sections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"enum": list(pack.sections)},
                        "text": {"type": "string"},
                    },
                    "required": ["id", "text"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["sections"],
        "additionalProperties": False,
    }


def _finish(text: str, pack: Pack, names: Mapping[str, str]) -> str:
    """Validated text as shown: real names in place of markers when allowed, else labels."""
    if pack.real_names:
        return restore(text, pack.labels, names)
    labels = set(pack.labels.by_id.values())
    return MARKER.sub(lambda m: m.group(1) if m.group(1) in labels else m.group(0), text)


def _usage(raw: Any) -> Usage | None:
    if raw is None:
        return None

    def n(name: str) -> int:
        value = getattr(raw, name, None)
        return value if isinstance(value, int) else 0

    return Usage(
        input_tokens=n("input_tokens"),
        output_tokens=n("output_tokens"),
        cache_read_input_tokens=n("cache_read_input_tokens"),
        cache_creation_input_tokens=n("cache_creation_input_tokens"),
    )


def _answer(response: Any) -> dict[str, str] | None:
    """The sections of the response's JSON (its last text block), a section given twice
    dropped; None when there is no JSON of the expected shape."""
    texts = [b.text for b in response.content if getattr(b, "type", None) == "text"]
    if not texts:
        return None
    try:
        data = json.loads(texts[-1])
    except ValueError:
        return None
    entries = data.get("sections") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return None
    out: dict[str, str] = {}
    twice: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sid, text = entry.get("id"), entry.get("text")
        if not isinstance(sid, str) or not isinstance(text, str):
            continue
        if sid in out:
            twice.add(sid)
        out[sid] = text
    return {k: v for k, v in out.items() if k not in twice}


def _log_usage(usage: Usage | None, model_id: str | None, stop_reason: str | None) -> None:
    if usage is None:
        return
    log.info(
        "costmap.narrative.usage",
        model=model_id,
        stop_reason=stop_reason,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_input_tokens=usage.cache_read_input_tokens,
        cache_creation_input_tokens=usage.cache_creation_input_tokens,
    )


async def write_narrative(
    pack: Pack,
    *,
    settings: Settings,
    tenant_enabled: bool,
    names: Mapping[str, str] | None = None,
    forbidden: Collection[str] = (),
    client: anthropic.AsyncAnthropic | None = None,
) -> Narrative:
    """The wording of every section of the customer ``pack`` (module docstring). ``names``:
    real id to real name, used only when the pack allows real names; ``forbidden``: the
    application's real names and ids, which the model's text may never contain."""
    real = names or {}
    templates = {s: template_text(s, pack) for s in pack.sections}

    def plain(note: str | None = None, usage: Usage | None = None) -> Narrative:
        return Narrative(
            sections={s: _finish(t, pack, real) for s, t in templates.items()},
            source=dict.fromkeys(pack.sections, "template"),
            model_id=None,
            note=note,
            usage=usage,
        )

    key = settings.anthropic_api_key
    if not settings.narrative_enabled or not tenant_enabled or key is None:
        return plain()
    secret = key.get_secret_value()
    if not secret:
        return plain()
    if client is None:
        client = anthropic.AsyncAnthropic(
            api_key=secret, timeout=settings.narrative_timeout_s, max_retries=0
        )
    system: list[BetaTextBlockParam] = [
        {"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
    ]
    messages: list[BetaMessageParam] = [{"role": "user", "content": pack_json(pack)}]
    output: BetaOutputConfigParam = {
        "effort": EFFORT,
        "format": {"type": "json_schema", "schema": sections_schema(pack)},
    }
    try:
        response = await client.beta.messages.create(
            model=settings.narrative_model,
            max_tokens=MAX_TOKENS,
            betas=[FALLBACK_BETA],
            fallbacks="default",
            system=system,
            messages=messages,
            output_config=output,
        )
    except anthropic.APITimeoutError:
        log.warning("costmap.narrative.failed", error="APITimeoutError")
        return plain(TIMEOUT_NOTE)
    except Exception as exc:
        # The class only: an API error's message can quote the request.
        log.warning("costmap.narrative.failed", error=type(exc).__name__)
        return plain()
    served = response.model if isinstance(response.model, str) else None
    usage = _usage(getattr(response, "usage", None))
    _log_usage(usage, served, response.stop_reason)
    if response.stop_reason != "end_turn":
        log.info("costmap.narrative.not_used", stop_reason=response.stop_reason, model=served)
        return plain(usage=usage)
    got = _answer(response)
    if got is None:
        log.info("costmap.narrative.not_used", stop_reason="unreadable", model=served)
        return plain(usage=usage)
    sections: dict[str, str] = {}
    source: dict[str, Source] = {}
    problems: dict[str, tuple[str, ...]] = {}
    for sid in pack.sections:
        text = got.get(sid)
        verdict = None if text is None else validate(text, pack, sid, forbidden=forbidden)
        if text is not None and verdict is not None and verdict.ok:
            sections[sid] = _finish(text, pack, real)
            source[sid] = "llm"
            continue
        problems[sid] = ("missing",) if verdict is None else verdict.problems
        sections[sid] = _finish(templates[sid], pack, real)
        source[sid] = "template"
    if problems:
        log.info("costmap.narrative.sections_rejected", model=served, problems=problems)
    any_llm = any(v == "llm" for v in source.values())
    return Narrative(
        sections=sections,
        source=source,
        model_id=served if any_llm else None,
        note=None,
        usage=usage,
        problems=problems,
    )
