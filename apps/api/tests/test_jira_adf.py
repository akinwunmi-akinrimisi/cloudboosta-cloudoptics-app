"""The Jira issue's summary and its description in the Atlassian Document Format (ADF), checked
against the node rules Atlassian documents (ADF structure, paragraph, heading, bulletList,
listItem, text and the link mark; read 25 Dec 2026, ADR-033 Sources):

- the root is ``{"type": "doc", "version": 1, "content": [...]}``;
- a text node's ``text`` "must not be empty";
- a bulletList holds one or more listItem nodes, and a listItem's first node is a paragraph
  "with no marks";
- a heading needs ``attrs.level`` from 1 to 6;
- a link mark needs ``attrs.href`` (a URI).

The fake Jira (fake_jira.py) checks every description it receives with its own reading of the
same rules, so a builder that drifts from them fails the issue tests too."""

from __future__ import annotations

from typing import Any

import pytest

from cloudoptics.integrations.jira import adf
from cloudoptics.platform.settings import get_settings

APP = "https://cloudoptics.example.com"


@pytest.fixture(autouse=True)
def app_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Links in an issue go to the configured web app only."""
    monkeypatch.setattr(get_settings(), "app_url", APP)


def _texts(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [node["text"]] if node.get("type") == "text" else []
        for child in node.get("content", []):
            found += _texts(child)
        return found
    return []


def view(**overrides: Any) -> adf.IssueView:
    base: dict[str, Any] = {
        "recommendation_id": "0193f5c2-a1b0-7c3e-9d2f-4a6b8c0e1f23",
        "title": "Delete unattached gp3 volume vol-0abc (100 GiB)",
        "rule_name": "Unattached volume",
        "saving": "$8.00",
        "cost_now": "$8.00",
        "cost_after": "$0.00",
        "basis": "Amounts in USD, as billed.",
        "undo": "A backup snapshot is kept, so it can be restored from that.",
        "steps": ["Open the volume in the AWS console.", "Choose Actions, then Delete volume."],
        "notes": "Keep the snapshot until you are sure the data is not needed.",
        "evidence": [("State", "available for 40 days"), ("Created", "2026-09-01")],
        "where": "AWS account 123456789012, eu-west-1, vol-0abc",
        "link": "https://cloudoptics.example.com/recommendations/0193f5c2",
    }
    base.update(overrides)
    return adf.IssueView(**base)


def test_the_description_is_a_valid_adf_document_with_every_part() -> None:
    doc = adf.description(view())
    assert doc["type"] == "doc" and doc["version"] == 1
    assert adf.problems(doc) == []
    texts = _texts(doc)
    for part in (
        "Delete unattached gp3 volume vol-0abc (100 GiB)",
        "Unattached volume",
        "$8.00 a month",
        "Amounts in USD, as billed.",
        "Open the volume in the AWS console.",
        "State: available for 40 days",
        "AWS account 123456789012, eu-west-1, vol-0abc",
        "Open this recommendation in Cloudoptics",
    ):
        assert any(part in t for t in texts), part
    [linked] = [
        n
        for n in _walk(doc)
        if n.get("type") == "text" and any(m["type"] == "link" for m in n.get("marks", []))
    ]
    assert linked["marks"] == [
        {
            "type": "link",
            "attrs": {"href": "https://cloudoptics.example.com/recommendations/0193f5c2"},
        }
    ]


def _walk(node: Any) -> list[dict[str, Any]]:
    out = [node]
    for child in node.get("content", []):
        out += _walk(child)
    return out


def test_empty_parts_leave_no_empty_text_and_no_empty_list() -> None:
    doc = adf.description(view(steps=[], notes="", evidence=[], undo="", rule_name=""))
    assert adf.problems(doc) == []
    assert all(t for t in _texts(doc))
    assert not any(n["type"] == "bulletList" for n in _walk(doc))
    # With no steps, the description still says where they are.
    assert any("steps are in Cloudoptics" in t for t in _texts(doc))


def test_blank_and_control_characters_are_cleaned() -> None:
    doc = adf.description(
        view(steps=["  ", "Run\x00 it\x1b[31m now\n\nplease"], evidence=[("State", "  ")])
    )
    assert adf.problems(doc) == []
    assert "Run it[31m now please" in _texts(doc)
    assert not any(t.strip() == "" for t in _texts(doc))
    assert "State: not known" in _texts(doc)


def test_long_parts_are_cut_and_lists_capped() -> None:
    doc = adf.description(view(steps=[f"Step {i} " + "x" * 3000 for i in range(40)]))
    assert adf.problems(doc) == []
    [steps] = [n for n in _walk(doc) if n["type"] == "bulletList"][:1]
    assert len(steps["content"]) == adf.MAX_ITEMS
    assert all(len(t) <= adf.MAX_TEXT for t in _texts(doc))


def test_only_web_links_are_linked() -> None:
    with pytest.raises(ValueError):
        adf.description(view(link="javascript:alert(1)"))
    with pytest.raises(ValueError):
        adf.description(view(link="https://user:pass@example.com/x"))
    # A scheme with a host is still not a web link.
    for link in ("javascript://example.com/%0Aalert(1)", "ftp://example.com/x", "data://x/y"):
        with pytest.raises(ValueError):
            adf.description(view(link=link))


def test_the_summary_is_one_short_line() -> None:
    assert adf.summary("  Delete\nvolume\tvol-1  ") == "Delete volume vol-1"
    long = adf.summary("A" * 600)
    assert len(long) == adf.MAX_SUMMARY == 254 and long.endswith("…")
    assert adf.summary("x" * 254) == "x" * 254
    assert adf.summary("   ") == "Cloudoptics recommendation"


@pytest.mark.parametrize(
    ("broken", "problem"),
    [
        ({"type": "doc", "content": []}, "version"),
        ({"type": "doc", "version": 2, "content": []}, "version"),
        ({"type": "paragraph", "version": 1, "content": []}, "root"),
        (
            {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": ""}]}]},
            "empty text",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "bulletList", "content": []}]},
            "list item",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "bulletList", "content": [
                {"type": "listItem", "content": []}]}]},
            "paragraph",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "bulletList", "content": [
                {"type": "listItem", "content": [{"type": "paragraph",
                    "marks": [{"type": "alignment", "attrs": {"align": "end"}}],
                    "content": [{"type": "text", "text": "x"}]}]}]}]},
            "paragraph with no marks",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "bulletList", "content": [
                {"type": "listItem", "content": [{"type": "heading", "attrs": {"level": 3},
                    "content": [{"type": "text", "text": "x"}]}]}]}]},
            "starts with a paragraph",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "heading", "attrs": {"level": 7},
                "content": [{"type": "text", "text": "x"}]}]},
            "level",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": "x", "marks": [{"type": "link", "attrs": {}}]}]}]},
            "href",
        ),
        (
            {"type": "doc", "version": 1, "content": [{"type": "mention", "attrs": {}}]},
            "unknown",
        ),
    ],
)  # fmt: skip
def test_problems_finds_each_broken_rule(broken: dict[str, Any], problem: str) -> None:
    found = adf.problems(broken)
    assert found and any(problem in p for p in found), found


@pytest.mark.parametrize(
    "link",
    [
        "http://evil.example/x",  # reviewer probe S6: any http(s) host was linked
        "https://evil.example/recommendations/1",
        "http://cloudoptics.example.com/recommendations/1",  # ours, but not https
        "https://cloudoptics.example.com:8443/recommendations/1",
        "https://cloudoptics.example.com.evil.example/x",
        "https://evil.example/?next=https://cloudoptics.example.com/",
        "//evil.example/x",  # reviewer probe S5
        "https://cloudoptics.example.com@evil.example/x",  # reviewer probe S5
        "https://someone@cloudoptics.example.com/recommendations/1",  # user info, our host (M10)
        "data:text/html,<b>x</b>",  # reviewer probe S5
        "javascript:alert(1)",
    ],
)
def test_links_go_only_to_the_web_app_over_https(link: str) -> None:
    """The one link in an issue points back to Cloudoptics: the configured ``app_url`` origin
    (scheme, host and port compared exactly, OWASP SSRF Prevention Cheat Sheet: "compare
    them for exact equality; do not use substring or suffix matching"), over https."""
    with pytest.raises(ValueError):
        adf.description(view(link=link))
    bad = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {
                        "type": "text",
                        "text": "x",
                        "marks": [{"type": "link", "attrs": {"href": link}}],
                    }
                ],
            }
        ],
    }
    assert any("href" in p for p in adf.problems(bad))


def test_our_own_link_is_kept() -> None:
    doc = adf.description(view(link=f"{APP}/recommendations/0193f5c2"))
    assert adf.problems(doc) == []


def test_local_development_links_to_the_local_web_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local web app (``http://localhost:5173``, the default) is the one plain-http origin
    allowed, and only when it is the configured app."""
    monkeypatch.setattr(get_settings(), "app_url", "http://localhost:5173")
    assert adf.problems(adf.description(view(link="http://localhost:5173/recommendations/1"))) == []
    with pytest.raises(ValueError):
        adf.description(view(link="http://evil.example/recommendations/1"))
    monkeypatch.setattr(get_settings(), "app_url", "http://staging.example.com")
    with pytest.raises(ValueError):
        adf.description(view(link="http://staging.example.com/recommendations/1"))
