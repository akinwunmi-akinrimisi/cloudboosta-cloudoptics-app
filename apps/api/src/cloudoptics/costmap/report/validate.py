"""The wording validator (plan Task 26; ADR-023 §10.4 and A9).

Claude's text for a report section is shown only when this says it is fine; otherwise the
section gets template text (``report.copy.template_text``), which passes the same checks.

The rules, sentence by sentence:

- **Markers.** A part of the application is named only as ``[[<label>]]`` with a label of the
  pack (``report.labels``); any other marker fails (``unknown_label``).
- **Citations.** ``[F-…]`` and ``[P-…]`` must be fact or plan ids of the pack
  (``unknown_id``); a ``why:<P-id>`` section must cite its own item (``missing_own_citation``).
- **Numbers.** Every number of a sentence must come from a pack string of a fact or item that
  sentence cites, copied whole: a range, payback or effort only as its ``text`` ("$40 to $95 a
  month, likely $70"), never a part of it, so no P10, P50 or P90 can change place or value. A
  sentence with a number and no citation fails (``uncited_number``), one whose number is not in
  what it cites fails (``number_not_in_pack``), and so does a number in words ("twice",
  "three"). Matching respects digit boundaries: "$1" never covers "$11".
- **Being checked.** A sentence that cites an item being checked by Cloudboosta carries no
  number at all (``pending_with_number``).
- **Ids.** An option, variant, move or veto id (``lambda_event``, ``x86_64``, ``M24``,
  ``V-PAYLOAD``) must be one of the pack's items (``unknown_plan_id``).
- **Names.** No ARN, node id, workload id, AWS resource id, email address or web address, and
  none of the real names or ids the caller passes in ``forbidden`` (the application's resource
  names, ids and account ids). The pack never carries a real name, so one in the text is never
  ours: the check runs whether or not real names are allowed; they are put back only after
  validation (``labels.restore``) (``name_leak``).
- **Banned words** (``copy.BANNED_WORDS``) never appear (``banned_word``).

Problems are fixed codes, never an echo of the text: callers log them, and the model's text
never reaches a log.

Pure: no AWS, database or model calls.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cloudoptics.costmap.report.copy import BANNED_WORDS, BEING_CHECKED, SUMMARY, WHY
from cloudoptics.costmap.report.labels import MARKER

if TYPE_CHECKING:
    from cloudoptics.costmap.report.pack import Pack

__all__ = ["MAX_CHARS", "Verdict", "validate"]

#: The longest section text we accept.
MAX_CHARS = 6000

CITE = re.compile(r"\[([FP]-[A-Za-z0-9_\-]+)\]")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
DIGIT = re.compile(r"\d")
NUMBER_WORDS = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|"
    r"fifty|hundreds?|thousands?|millions?|billions?|twice|double[sd]?|halve[sd]?|half|"
    r"triple[sd]?|quadruple[sd]?|dozens?|percent|per cent)\b",
    re.IGNORECASE,
)
#: Option and variant ids (snake case), move ids and veto ids.
PLAN_ID = re.compile(r"(?<![\w-])(?:[a-z][a-z0-9]*_[a-z0-9_]+|M\d+|V(?:-[A-Z0-9]+)+)(?![\w-])")
LEAKS = (
    re.compile(r"arn:", re.IGNORECASE),
    re.compile(r"\baws:"),
    re.compile(r"\bw-[0-9a-f]{16}\b"),
    re.compile(
        r"\b(?:i|sg|vpc|subnet|eni|vol|ami|snap|igw|nat|rtb|acl|lt|eipalloc|fs|tgw|pcx)"
        r"-[0-9a-f]{8,17}\b"
    ),
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    re.compile(r"https?://|www\.", re.IGNORECASE),
)
BANNED = tuple(re.compile(rf"(?<!\w){re.escape(w)}(?!\w)", re.IGNORECASE) for w in BANNED_WORDS)
#: Pack keys whose values are ids or parts, never quoted as numbers: a range, payback or effort
#: is quoted whole, as its ``text``.
NOT_QUOTED = frozenset(
    {
        "p10",
        "p50",
        "p90",
        "low",
        "likely",
        "high",
        "times_today",
        "item_id",
        "kind",
        "status",
        "option",
        "variant",
        "move",
        "reason_key",
        "vetoes",
        "state",
    }
)
#: Real names shorter than this are not looked for (they would match ordinary words).
MIN_NAME = 3


@dataclass(frozen=True)
class Verdict:
    ok: bool
    problems: tuple[str, ...]


def _quotable(value: object, key: str | None = None) -> Iterator[str]:
    """The strings of a fact or item a sentence citing it may quote (``NOT_QUOTED`` aside)."""
    if key in NOT_QUOTED:
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from _quotable(v, str(k))
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _quotable(v, key)
    elif isinstance(value, str) and value:
        yield value


def _plan_ids(pack: Pack) -> frozenset[str]:
    ids: set[str] = set()
    for item in pack.items.values():
        if not isinstance(item, Mapping):
            continue
        for key in ("option", "variant", "move"):
            value = item.get(key)
            if isinstance(value, str) and value:
                ids.add(value)
        item_id = item.get("item_id")
        if isinstance(item_id, str):
            ids.update(p for p in item_id.split("/") if p)
        vetoes = item.get("vetoes")
        if isinstance(vetoes, list):
            ids.update(v for v in vetoes if isinstance(v, str))
    return frozenset(ids)


def _quoted(text: str) -> re.Pattern[str]:
    """``text`` where it stands alone as a number: no digit, or decimal part, runs on."""
    return re.compile(rf"(?<![\d$.,]){re.escape(text)}(?![\d]|[.,]\d)")


def _sentence(
    sentence: str, pack: Pack, labels: frozenset[str], plan_ids: frozenset[str]
) -> tuple[list[str], set[str]]:
    problems: list[str] = []

    def label(m: re.Match[str]) -> str:
        if m.group(1) not in labels:
            problems.append("unknown_label")
        return " "

    rest = MARKER.sub(label, sentence)
    cited = set(CITE.findall(rest))
    rest = CITE.sub(" ", rest)
    for cid in cited:
        if cid not in pack.facts and cid not in pack.items:
            problems.append("unknown_id")

    def plan_id(m: re.Match[str]) -> str:
        if m.group(0) not in plan_ids:
            problems.append("unknown_plan_id")
        return " "

    rest = PLAN_ID.sub(plan_id, rest)
    pending = any(
        isinstance(item := pack.items.get(c), Mapping) and item.get("status") == BEING_CHECKED
        for c in cited
    )
    has_number = bool(DIGIT.search(rest) or NUMBER_WORDS.search(rest))
    if pending and has_number:
        problems.append("pending_with_number")
        return problems, cited
    quotable = {
        s for c in cited for s in _quotable(pack.facts[c] if c in pack.facts else pack.items.get(c))
    }
    for s in sorted(quotable, key=len, reverse=True):
        rest = _quoted(s).sub(" ", rest)
    if DIGIT.search(rest) or NUMBER_WORDS.search(rest):
        problems.append("uncited_number" if not cited else "number_not_in_pack")
    return problems, cited


def _leaks(text: str, forbidden: Collection[str]) -> bool:
    if any(p.search(text) for p in LEAKS):
        return True
    lowered = text.lower()
    for name in forbidden:
        n = name.strip().lower()
        if len(n) < MIN_NAME or n not in lowered:
            continue
        if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", lowered):
            return True
    return False


def validate(text: str, pack: Pack, section_id: str, *, forbidden: Collection[str] = ()) -> Verdict:
    """Whether ``text`` may be shown as section ``section_id`` of a report from ``pack``
    (module docstring). ``forbidden``: the application's real names and ids, never allowed in
    the text before ``restore``."""
    problems: list[str] = []
    if section_id not in pack.sections or not (section_id == SUMMARY or section_id.startswith(WHY)):
        problems.append("unknown_section")
    if not text.strip():
        problems.append("empty")
    if len(text) > MAX_CHARS:
        problems.append("too_long")
    if any(p.search(text) for p in BANNED):
        problems.append("banned_word")
    if _leaks(text, forbidden):
        problems.append("name_leak")
    labels = frozenset(label for label, _ in pack.labels.legend) | frozenset(
        pack.labels.by_id.values()
    )
    plan_ids = _plan_ids(pack)
    cited_all: set[str] = set()
    for sentence in SENTENCE.split(text):
        if not sentence.strip():
            continue
        found, cited = _sentence(sentence, pack, labels, plan_ids)
        problems += found
        cited_all |= cited
    own = section_id.removeprefix(WHY)
    if section_id.startswith(WHY) and own not in cited_all:
        problems.append("missing_own_citation")
    unique = tuple(dict.fromkeys(problems))
    return Verdict(ok=not unique, problems=unique)
