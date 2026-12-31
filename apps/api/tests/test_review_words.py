"""PRD v2 REV AC5: the weekly review reads plainly (ADR-038 §6).

Every term the review may show is explained on the page itself ("Words used in this review"):
the review's own words and every recommendation rule's titles, console steps and checklists,
read from the rules' source here so a new rule cannot add an unexplained term unnoticed. The
check: each acronym (two or more capitals, or a capital and a digit: CPU, S3, GiB) and each word
of a list of technical words is inside a match of some ``TERMS`` pattern. And no word the
customer-words standard bans (S45) appears anywhere in the review's text.
"""

from __future__ import annotations

import ast
import re
import uuid
from dataclasses import fields
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from cloudoptics.costmap.report.copy import BANNED_WORDS
from cloudoptics.credits import cliff as cliffs
from cloudoptics.credits import service as credits
from cloudoptics.reporting import review
from cloudoptics.reporting import review_words as words

SRC = Path(__file__).resolve().parents[1] / "src" / "cloudoptics"
RULE_FILES = sorted(SRC.glob("analysis/*.py")) + sorted(SRC.glob("providers/*/rules.py"))
ACRONYM = re.compile(r"\b[A-Za-z]*[A-Z][a-z]*[A-Z0-9][A-Za-z0-9]*\b")
#: Names a reader knows already: their provider, Cloudoptics, the provider's own products named
#: only to say where to click.
KNOWN = {"AWS", "CloudShell", "CloudOptics", "DigitalOcean"}
#: Technical words a non-specialist can't be expected to know, wherever they appear.
TECHNICAL = (
    "instance", "volume", "disk", "snapshot", "Elastic IP", "load balancer", "gp2", "gp3",
    "Graviton", "Arm", "Extended Support", "NAT gateway", "VPC endpoint", "bucket",
    "Intelligent-Tiering", "storage class", "Savings Plan", "Deallocate", "non-production",
    "console", "route table", "subnet", "security group", "throughput", "latency", "image",
    "stack", "lifecycle rule", "tag", "region", "Droplet", "terminate", "target",
    "Batch Operations", "command", "forecast", "budget alert", "credits", "cliff",
    "recommendation",
)  # fmt: skip
BANNED = [re.compile(re.escape(w).replace(r"\ ", r"\s+"), re.IGNORECASE) for w in BANNED_WORDS]


def _text(node: ast.expr) -> str | None:
    """A string literal or f-string, its values as ``x``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "x" for v in node.values)
    if isinstance(node, ast.BinOp):
        left, right = _text(node.left), _text(node.right)
        return None if left is None or right is None else left + right
    return None


def _strings(node: ast.expr) -> list[str]:
    items = node.elts if isinstance(node, ast.List | ast.Tuple) else [node]
    return [t for t in (_text(e) for e in items) if t is not None]


def rule_texts() -> list[str]:
    """Every rule's title, console steps and checklist, as written in its source."""
    found: list[str] = []
    for path in RULE_FILES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            named = isinstance(node, ast.keyword) and node.arg in ("title", "console_steps")
            assigned = isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in ("title", "console_steps") for t in node.targets
            )
            if named or assigned:
                found += _strings(node.value)  # type: ignore[attr-defined]
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "checklist":
                        found += _strings(value)
            elif isinstance(node, ast.FunctionDef) and node.name == "change_type_steps":
                found += [t for n in ast.walk(node) if isinstance(n, ast.expr)
                          for t in [_text(n)] if t]  # fmt: skip
    return found


def own_texts() -> list[str]:
    """Every fixed string of the review's words."""
    out: list[str] = []
    for name in dir(words):
        value = getattr(words, name)
        if name.isupper() and isinstance(value, str):
            out.append(value)
        elif name.isupper() and isinstance(value, dict):
            for v in value.values():
                out += [v] if isinstance(v, str) else list(v)
    return out


def unexplained(text: str) -> list[str]:
    """The terms in ``text`` that no ``TERMS`` pattern covers where they stand."""
    spans = [m.span() for t in words.TERMS for m in t.pattern.finditer(text)]

    def covered(start: int, end: int) -> bool:
        return any(a <= start and end <= b for a, b in spans)

    missing = [
        m.group() for m in ACRONYM.finditer(text)
        if m.group() not in KNOWN and m.group() != "x" and not covered(*m.span())
    ]  # fmt: skip
    for word in TECHNICAL:
        pattern = re.compile(rf"\b{re.escape(word)}s?\b", re.IGNORECASE)
        missing += [m.group() for m in pattern.finditer(text) if not covered(*m.span())]
    return missing


def test_rev_ac5_the_rules_titles_and_steps_find_their_sources() -> None:
    texts = rule_texts()
    # A broken walk would pass every check below: it must find the rules' words.
    assert len(texts) > 70
    assert any(t.startswith("Delete idle NAT gateway") for t in texts)
    assert "Open the volume in the AWS console." in texts
    assert any("arm64" in t for t in texts)  # a checklist
    assert any("Change instance type" in t for t in texts)  # change_type_steps


@pytest.mark.parametrize("text", rule_texts())
def test_rev_ac5_every_term_in_a_rules_words_is_explained(text: str) -> None:
    assert unexplained(text) == []


@pytest.mark.parametrize("text", own_texts())
def test_rev_ac5_every_term_in_the_reviews_own_words_is_explained(text: str) -> None:
    assert unexplained(text) == []


def test_rev_ac5_every_meaning_explains_itself_and_no_word_is_banned() -> None:
    for term in words.TERMS:
        # A meaning uses only plain words or other terms, which the list then explains too.
        assert unexplained(term.meaning) == [], term.name
    every = "\n".join(
        [*own_texts(), *rule_texts(), *(f"{t.name} {t.meaning}" for t in words.TERMS)]
    )
    assert [p.pattern for p in BANNED if p.search(every)] == []


def test_rev_ac5_the_terms_used_include_those_their_meanings_use() -> None:
    found = words.used("Delete unattached gp2 volume data (100 GiB)")
    names = [t.name for t in found]
    # The volume's meaning names a server; the server's an instance and a VM; gp2's disks.
    assert names == ["Server", "Volume", "gp2 and gp3", "GiB"]
    assert words.explain(found[0]).startswith("Server: a computer you rent")
    assert words.used("Nothing technical here.") == []
    # Exact-case terms are not found in ordinary words: "arm" of a chair, "id" in "idle".
    assert words.used("an idle arm") == []


def _review(actions: tuple[review.Action, ...]) -> review.Review:
    none = credits.Runway(
        "no_credits", None, 0.0, 0.0, 0, 0.0, None, None, None, None, None, False, []
    )
    return review.Review(
        workspace="Acme",
        week_start=date(2026, 10, 19),
        week_end=date(2026, 10, 25),
        through=date(2026, 10, 25),
        complete=date(2026, 10, 25),
        spend_days={date(2026, 10, 19): Decimal(20)},
        previous_days={date(2026, 10, 12): Decimal(10)},
        outlook=None,
        guardrails=None,
        runway=none,
        cliff=cliffs.Cliff(none, None, None, None),
        actions=actions,
    )


def test_rev_ac5_a_review_lists_the_meaning_of_every_term_it_uses() -> None:
    titles = [t for t in rule_texts() if t[:1].isupper()][:40]
    actions = tuple(
        review.Action(
            id=uuid.uuid4(),
            title=title,
            rule_id="R1",
            savings_usd_month=Decimal(10),
            risk_level="low",
            reversibility="with_snapshot",
            status="new",
            assignee_id=None,
            owner=None,
            steps=("Open the volume in the AWS console.", "Choose Modify DB instance."),
            console_url=None,
        )
        for title in titles[:5]
    )
    w = review.write(_review(actions), None)
    subject, text_, html_ = review.render(w, "Acme", "https://app.example", links={}, can_act=True)
    listed = {t.name for t in w.terms}
    assert {t.name for t in words.used(text_)} <= listed  # the email explains what it uses
    assert words.WORDS_TITLE in text_ and f"<h2>{words.WORDS_TITLE}</h2>" in html_
    for term in w.terms:
        assert words.explain(term) in text_
    # The guardrail check that is off says so, never "missing" or "fine" (ADR-026).
    assert words.GUARDRAIL_OFF in text_
    assert not re.search(r"\b(?:missing|fine)\b", text_, re.IGNORECASE)
    assert [p.pattern for p in BANNED if p.search(text_ + subject)] == []


def test_rev_ac5_each_written_field_is_text() -> None:
    # The page and the email show the same fields; a new one needs a look at its words.
    assert [f.name for f in fields(review.Written)] == [
        "heading", "intro", "sections", "actions_title", "actions", "terms", "basis", "subject",
    ]  # fmt: skip
