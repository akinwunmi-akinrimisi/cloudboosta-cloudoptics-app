"""The Jira issue's summary and description (ADR-033 §5).

The description is an Atlassian Document Format (ADF) document, as Jira REST v3 requires for
``description`` ("the ``description``, ``environment``, and any ``textarea`` type custom fields
(multi-line text fields) take Atlassian Document Format content", Create issue). The node rules
followed here are Atlassian's (read 25 Dec 2026):

- the root is ``doc`` with ``version`` 1 and ``content`` (ADF structure);
- ``text`` "must not be empty" (text node), so empty parts are left out, never sent empty;
- ``bulletList`` holds one or more ``listItem``; a ``listItem``'s content starts with a
  ``paragraph`` "with no marks" (bulletList, listItem);
- ``heading`` needs ``attrs.level`` 1 to 6 (heading);
- a ``link`` mark needs ``attrs.href`` (link mark). The only link is back to Cloudoptics: the
  configured web app's origin (``app_url``: scheme, host and port compared exactly, as the OWASP
  SSRF Prevention Cheat Sheet asks of allow lists), over https; plain http only for the local
  web app (``localhost``) in development.

``problems`` checks a document against those rules; the job refuses to send one that breaks
them. Everything here is pure: the job reads the recommendation and the money words first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from cloudoptics.platform.settings import get_settings

#: Jira refuses a summary of 255 characters or more ("Summary must be less than 255
#: characters", Jira's validation message; the REST reference states no limit).
MAX_SUMMARY = 254
#: Each text part and each list are kept short: an issue points back to Cloudoptics for detail.
MAX_TEXT = 500
MAX_ITEMS = 15
FALLBACK_SUMMARY = "Cloudoptics recommendation"
LINK_TEXT = "Open this recommendation in Cloudoptics"

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class IssueView:
    """What the issue says, already in words (money in the requester's currency, at today's
    rate, from the API's one conversion: ``fx.view.Wording``)."""

    recommendation_id: str
    title: str
    rule_name: str
    saving: str
    cost_now: str
    cost_after: str
    basis: str
    undo: str
    steps: list[str] = field(default_factory=list)
    notes: str = ""
    evidence: list[tuple[str, str]] = field(default_factory=list)
    where: str = ""
    link: str = ""


def clean(value: object, limit: int = MAX_TEXT) -> str:
    """One line of plain text: control characters dropped, spaces collapsed, cut at ``limit``
    with an ellipsis."""
    text = _SPACE.sub(" ", _CONTROL.sub("", str(value or ""))).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def summary(title: str) -> str:
    return clean(title, MAX_SUMMARY) or FALLBACK_SUMMARY


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """(scheme, host, port) of an absolute http(s) URL with a host and no user info."""
    try:
        parts = urlsplit(url)
        port = parts.port  # raises on a bad port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host or "@" in parts.netloc:
        return None
    return parts.scheme, host, port


def web_link(url: str) -> str:
    """``url`` if it is on the web app's own origin (``app_url``), else ValueError. https only,
    but for the local web app in development (``http://localhost...``)."""
    ours = _origin(get_settings().app_url)
    theirs = _origin(url)
    if ours is None or theirs != ours:
        raise ValueError("not a link to the web app")
    scheme, host, _ = ours
    if scheme != "https" and host not in LOCAL_HOSTS:
        raise ValueError("not a link to the web app")
    return url


# --- nodes ---------------------------------------------------------------------------------


def _text(value: object, href: str | None = None) -> dict[str, Any] | None:
    words = clean(value)
    if not words:
        return None
    node: dict[str, Any] = {"type": "text", "text": words}
    if href is not None:
        node["marks"] = [{"type": "link", "attrs": {"href": web_link(href)}}]
    return node


def _paragraph(*parts: dict[str, Any] | None) -> dict[str, Any] | None:
    content = [p for p in parts if p is not None]
    return {"type": "paragraph", "content": content} if content else None


def _heading(value: str, level: int = 3) -> dict[str, Any] | None:
    node = _text(value)
    if node is None:
        return None
    return {"type": "heading", "attrs": {"level": level}, "content": [node]}


def _bullets(items: list[str]) -> dict[str, Any] | None:
    content = []
    for item in items:
        paragraph = _paragraph(_text(item))
        if paragraph is not None:
            content.append({"type": "listItem", "content": [paragraph]})
        if len(content) == MAX_ITEMS:
            break
    return {"type": "bulletList", "content": content} if content else None


def _doc(*blocks: dict[str, Any] | None) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": [b for b in blocks if b is not None]}


def description(v: IssueView) -> dict[str, Any]:
    """The issue's description: the plain-language summary, the monthly saving, what to do,
    the evidence, where it is, and a link back to the recommendation."""
    steps = _bullets(v.steps)
    evidence = _bullets(
        [f"{clean(k, 120)}: {clean(val, 300) or 'not known'}" for k, val in v.evidence]
    )
    kind = clean(v.rule_name, 120)
    return _doc(
        _paragraph(_text(f"Cloudoptics found a saving: {clean(v.title)}")),
        _paragraph(_text(f"Kind: {kind}.")) if kind else None,
        _heading("Monthly saving"),
        _paragraph(
            _text(
                f"{clean(v.saving, 60)} a month: {clean(v.cost_now, 60)} now, "
                f"{clean(v.cost_after, 60)} after the change."
            )
        ),
        _paragraph(_text(v.basis)),
        _heading("What to do"),
        steps or _paragraph(_text("The steps are in Cloudoptics (link below).")),
        _paragraph(_text(v.notes)),
        _paragraph(_text(v.undo)),
        _heading("Why we suggest it") if evidence else None,
        evidence,
        _heading("Where") if clean(v.where) else None,
        _paragraph(_text(v.where)),
        _paragraph(_text(LINK_TEXT, href=v.link)) if v.link else None,
    )


# --- checking a document against the documented rules ---------------------------------------

_BLOCKS = {"paragraph", "heading", "bulletList"}


def problems(doc: Any) -> list[str]:
    """Every documented rule ``doc`` breaks (empty when it is valid for what we build)."""
    found: list[str] = []
    if not isinstance(doc, dict) or doc.get("type") != "doc":
        return ["root: not a doc node"]
    if doc.get("version") != 1:
        found.append("root: version must be 1")
    content = doc.get("content")
    if not isinstance(content, list):
        return [*found, "root: content must be a list"]
    for i, block in enumerate(content):
        found += _block(block, f"content[{i}]")
    return found


def _block(node: Any, at: str) -> list[str]:
    kind = node.get("type") if isinstance(node, dict) else None
    if kind not in _BLOCKS:
        return [f"{at}: unknown block {kind!r}"]
    if kind == "bulletList":
        items = node.get("content")
        if not isinstance(items, list) or not items:
            return [f"{at}: a bulletList needs a list item"]
        out: list[str] = []
        for i, item in enumerate(items):
            out += _list_item(item, f"{at}.content[{i}]")
        return out
    out = []
    if kind == "heading":
        level = (node.get("attrs") or {}).get("level")
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 6:
            out.append(f"{at}: heading level must be 1 to 6")
    for i, inline in enumerate(node.get("content") or []):
        out += _inline(inline, f"{at}.content[{i}]")
    return out


def _list_item(node: Any, at: str) -> list[str]:
    if not isinstance(node, dict) or node.get("type") != "listItem":
        return [f"{at}: a bulletList holds list item nodes only"]
    content = node.get("content")
    if not isinstance(content, list) or not content:
        return [f"{at}: a listItem needs a paragraph"]
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "paragraph" or first.get("marks"):
        return [f"{at}: a listItem starts with a paragraph with no marks"]
    out: list[str] = []
    for i, block in enumerate(content):
        out += _block(block, f"{at}.content[{i}]")
    return out


def _inline(node: Any, at: str) -> list[str]:
    if not isinstance(node, dict) or node.get("type") != "text":
        return [f"{at}: unknown inline node"]
    text = node.get("text")
    if not isinstance(text, str) or not text:
        return [f"{at}: empty text"]
    out: list[str] = []
    for mark in node.get("marks") or []:
        if not isinstance(mark, dict) or mark.get("type") != "link":
            out.append(f"{at}: unknown mark")
            continue
        href = (mark.get("attrs") or {}).get("href")
        try:
            web_link(href if isinstance(href, str) else "")
        except ValueError:
            out.append(f"{at}: a link needs an http(s) href")
    return out
