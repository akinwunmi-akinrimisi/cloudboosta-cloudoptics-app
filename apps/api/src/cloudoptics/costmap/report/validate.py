"""The wording validator (plan Task 26; ADR-023 §10.4 and A9).

Claude's text for a report section is shown only when this says it is fine; otherwise the
section gets template text (``report.copy.template_text``), which passes the same checks.

The rules, sentence by sentence:

- **Markers.** A part of the application is named only as ``[[<label>]]`` with a label of the
  pack (``report.labels``); any other marker fails (``unknown_label``).
- **Citations.** ``[F-…]`` and ``[P-…]`` must be fact or plan ids of the pack
  (``unknown_id``); a ``why:<P-id>`` section must cite its own item (``missing_own_citation``).
- **Numbers, an allow-list.** A number reaches the page only as a pack string of a fact or item
  the sentence cites, copied whole: a range, payback or effort only as its ``text`` ("$40 to $95
  a month, likely $70"), never a part of it, so no P10, P50 or P90 can change place or value.
  Those strings are taken out of the sentence. Each must stand alone: no letter, digit,
  decimal part, multiplication or approximately sign runs on from it, nor, after any spacing
  or common punctuation, a magnitude in any case such as "k", "M", "Bn" or "kUSD"; and no
  letter, digit, sign, currency symbol, multiplication or approximately sign comes before it.
  So "$1" never covers "$11", and neither "1,230,000k" nor "$412.50 (k)" is a quote.
  Then nothing numeric may be left: no character Unicode counts as numeric (digits of any
  script, "½", "②", "Ⅻ", superscripts), no per cent sign, no Roman numeral, and no number
  word (``NUMBER_WORDS``, including zero to nineteen, the tens, hundred to trillion, dozen,
  half, quarter, double, triple, twice, thrice, any "-fold", ordinals, "per cent").
  "one" passes only in "one-off"; "first" never. A sentence with a number left and no
  citation fails (``uncited_number``); one citing something fails (``number_not_in_pack``).
- **Plain characters.** Once the cited strings are out, a sentence holds only printable ASCII
  and common typographic punctuation (curly quotes, en and em dashes, the ellipsis, pound and
  euro signs; ``TYPOGRAPHIC``): a lookalike letter from
  another script can't hide a number word (``unexpected_character``).
- **Attribution.** A sentence that names parts (markers) may cite only facts and items about
  those parts (``copy.label_of``): not another part's, nor a fact about the whole application
  (``wrong_label``); what it may not cite, it may not quote. A sentence naming no part may cite
  any fact or item. The validator can't tell a verb: the right figure under the wrong verb (a
  cost called a saving) passes.
- **Being checked.** A sentence that cites an item being checked by Cloudboosta, or names a
  part that has one, holds no number at all, whatever it cites (``pending_with_number``). An
  item's title is a name, not a number, and may stand in it.
- **Ids.** An option, variant, move or veto id (``lambda_event``, ``x86_64``, ``M24``,
  ``V-PAYLOAD``) must be one of the pack's items (``unknown_plan_id``).
- **Names.** No ARN, node id, workload id, AWS resource id, email address or web address (with
  or without a scheme: "console.aws.amazon.com/…", "acme dot com"), and none of the
  real names or ids the caller passes in ``forbidden`` (the application's resource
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
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cloudoptics.costmap.report.copy import BANNED_WORDS, BEING_CHECKED, SUMMARY, WHY, label_of
from cloudoptics.costmap.report.labels import MARKER

if TYPE_CHECKING:
    from cloudoptics.costmap.report.pack import Pack

__all__ = ["MAX_CHARS", "Verdict", "validate"]

#: The longest section text we accept.
MAX_CHARS = 6000

CITE = re.compile(r"\[([FP]-[A-Za-z0-9_\-]+)\]")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_CARDINALS = (
    "zero|nil|nought|naught|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    "thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    "sixty|seventy|eighty|ninety|hundred|thousand|million|billion|trillion|dozen|score|couple|"
    "pair|fortnight|grand|brace|mil"
)
_ORDINALS = (
    "first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|"
    "thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth|"
    "thirtieth|fortieth|fiftieth|sixtieth|seventieth|eightieth|ninetieth|hundredth|thousandth|"
    "millionth|billionth"
)
#: Words that are numbers. Wider than needed on purpose: prose that trips it gets template text.
NUMBER_WORDS = re.compile(
    rf"\b(?:(?:{_CARDINALS}|{_ORDINALS}|half|halves|halve[sd]?|quarters?|double[sd]?|"
    r"triple[sd]?|quadruple[sd]?|twice|thrice)s?"
    rf"|(?:{_CARDINALS}|many|several|multi|n|x)-?fold|per\s*cent|pct)\b",
    re.IGNORECASE,
)
#: Roman numerals in capitals, two letters or more ("XII"); a lone "I" is a pronoun.
ROMAN = re.compile(
    r"\b(?=[MDCLXVI]{2,}\b)M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})\b"
)
#: The one use of "one" that is no quantity.
ONE_OFF = re.compile(r"\bone-off\b", re.IGNORECASE)
#: AWS product and architecture names whose digits are part of the name, as whole words only
#: (ADR-023 §10.4 gives the reason for each). Case as AWS writes them.
AWS_NAMES = re.compile(
    r"(?<![\w.\-])(?:EC2|S3|x86|arm64|IPv4|IPv6|Graviton[234]|(?<=Serverless )v2)"
    r"(?![\w\-]|\.\w)"
)
#: Spacing and hyphen variants read as their plain forms before any check.
PLAIN = str.maketrans({"\t": " ", "\u00a0": " ", "\u202f": " ", "\u2011": "-"})
PER_MILLE = frozenset("%\u2030\u2031\u066a\ufe6a\uff05")
#: Characters a sentence may hold besides printable ASCII: typographic punctuation, the
#: multiplication and approximately signs, and Latin-1 letters (``_odd``).
TYPOGRAPHIC = frozenset("\u2018\u2019\u201c\u201d\u2013\u2014\u2026\u00a3\u20ac\u00d7\u2248")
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
    # A domain without a scheme ("console.aws.amazon.com", "acme.co.uk").
    re.compile(
        r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|aws|dev|co|uk|app|cloud|ai|info|biz|"
        r"gov|edu|us|eu|de|fr|nl|ie|in|ng|za|ke|gh|me|xyz|tech|site|online|shop|store)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:dot|\(dot\)|\[dot\])\s*(?:com|net|org|io|co|uk|aws|dev)\b", re.IGNORECASE),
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


#: A magnitude that would scale a figure written before it ("$412.50 k" is $412,500), in any
#: case, after any spacing and common punctuation ("(k)", ", k", "— k"), with or without a
#: currency code ("kUSD"), and ending on a word boundary ("to", "then" and "more" are words).
MAGNITUDE = (
    r"[\s(\[\"'\u2018\u201c\-\u2013\u2014,]*"
    r"(?i:[kmbt]|bn|mn|mm|tn|thou|bil|mill?|kilo)(?i:usd|eur|gbp)?\b"
)


def _quoted(text: str) -> re.Pattern[str]:
    """``text`` where it stands alone: no letter, digit, decimal part, multiplication or
    approximately sign runs on from it, nor, after any spacing, a magnitude (``MAGNITUDE``);
    and no letter, digit, sign, currency symbol, multiplication or approximately sign comes
    before it. The checks look only around the quote."""
    return re.compile(
        rf"(?<![\w$\u00a3\u20ac.,+\-\u2212\u00d7\u2248]){re.escape(text)}"
        rf"(?![\w\u00d7\u2248]|[.,]\d|{MAGNITUDE})"
    )


def _numeric(text: str) -> bool:
    """Whether anything numeric is in ``text`` (module docstring)."""
    # Every character of a Unicode category N* has a numeric value, and so do numerals of other
    # categories ("一").
    if any(c in PER_MILLE or unicodedata.numeric(c, None) is not None for c in text):
        return True
    return bool(NUMBER_WORDS.search(text) or ROMAN.search(text))


def _latin1_letter(c: str) -> bool:
    return "\u00c0" <= c <= "\u00ff" and c.isalpha()


def _odd(text: str) -> bool:
    return any(
        not (" " <= c <= "~") and c not in TYPOGRAPHIC and not _latin1_letter(c) for c in text
    )


def _strings(pack: Pack, cid: str) -> Iterator[str]:
    return _quotable(pack.facts[cid] if cid in pack.facts else pack.items.get(cid))


def _title(pack: Pack, cid: str) -> str | None:
    item = pack.items.get(cid)
    title = item.get("title") if isinstance(item, Mapping) else None
    return title if isinstance(title, str) and title else None


def _pending_labels(pack: Pack) -> frozenset[str]:
    """Labels of parts with an item being checked."""
    return frozenset(
        label
        for pid, item in pack.items.items()
        if isinstance(item, Mapping)
        and item.get("status") == BEING_CHECKED
        and (label := label_of(pid, pack)) is not None
    )


def _sentence(
    sentence: str,
    pack: Pack,
    labels: frozenset[str],
    plan_ids: frozenset[str],
    pending_labels: frozenset[str],
) -> tuple[list[str], set[str]]:
    problems: list[str] = []
    named: set[str] = set()

    def label(m: re.Match[str]) -> str:
        if m.group(1) not in labels:
            problems.append("unknown_label")
        else:
            named.add(m.group(1))
        return " "

    rest = MARKER.sub(label, sentence)
    cited = set(CITE.findall(rest))
    rest = CITE.sub(" ", rest)
    known = {c for c in cited if c in pack.facts or c in pack.items}
    if known != cited:
        problems.append("unknown_id")

    def plan_id(m: re.Match[str]) -> str:
        if m.group(0) not in plan_ids:
            problems.append("unknown_plan_id")
        return " "

    rest = AWS_NAMES.sub(" ", rest)
    rest = PLAN_ID.sub(plan_id, rest)
    # Attribution: with a part named, only what is about a named part may be cited and quoted.
    allowed = {c for c in known if not named or label_of(c, pack) in named}
    if allowed != known:
        problems.append("wrong_label")
    # Names, not quantities: titles of cited items, and "one-off".
    for title in sorted({t for c in allowed if (t := _title(pack, c))}, key=len, reverse=True):
        rest = _quoted(title).sub(" ", rest)
    rest = ONE_OFF.sub(" ", rest)
    pending = bool(named & pending_labels) or any(
        isinstance(item := pack.items.get(c), Mapping) and item.get("status") == BEING_CHECKED
        for c in cited
    )
    if pending and _numeric(rest):
        problems.append("pending_with_number")
        return problems, cited
    quotable = {s for c in allowed for s in _strings(pack, c)}
    for s in sorted(quotable, key=len, reverse=True):
        rest = _quoted(s).sub(" ", rest)
    if _numeric(rest):
        problems.append("uncited_number" if not cited else "number_not_in_pack")
    if _odd(rest):
        problems.append("unexpected_character")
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
    pending_labels = _pending_labels(pack)
    cited_all: set[str] = set()
    for sentence in SENTENCE.split(text.translate(PLAIN)):
        if not sentence.strip():
            continue
        found, cited = _sentence(sentence, pack, labels, plan_ids, pending_labels)
        problems += found
        cited_all |= cited
    own = section_id.removeprefix(WHY)
    if section_id.startswith(WHY) and own not in cited_all:
        problems.append("missing_own_citation")
    unique = tuple(dict.fromkeys(problems))
    return Verdict(ok=not unique, problems=unique)
