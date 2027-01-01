"""HEAD requests run the GET handler, and change nothing a GET would change (HEAD-AUDIT).

Since FastAPI 0.170.0 (PR #17052, 28 Dec 2026) a HEAD request to a GET route runs the GET
handler and its dependencies and sends the headers without the body; before, it got 405.
``request.method`` is still ``"HEAD"`` inside the handler. A HEAD shows nothing: it gets the
status and headers and never the content (RFC 9110 §9.3.2), and its client "does not expect"
any state change (§9.2.1). So nothing a person would see should follow from it, and a GET
handler whose read also changes something asks :func:`is_head` and skips that change for a HEAD:

- staff reads of a customer's review, build request or design-partner record write no
  "viewed" or "listed" audit row (``costmap/review_routes.py``, ``analytics/partners.py``): the
  audit log must not say someone looked when nobody did. A staff HEAD writes no viewed row; it
  carries no body length, so it shows no more than the staff lists already do;
- ``GET /v1/me`` accepts no workspace invite (``identity/routes.py``);
- the connect-invite list and the invite's own pages settle no invite, so nothing is marked
  connected or expired and no email goes (``connectors/handoff.py``); the next GET or the
  15-minute sweep settles it;
- the Google Cloud setup page makes no service account (``providers/gcp/routes.py``);
- the architecture moves and the region planner queue no price fetch
  (``costmap/arch_routes.py``, ``location/routes.py``).

What a HEAD still does, on purpose (RFC 9110 §9.2.1 allows side effects the client did not ask
for, its example being an access log):

- rate limits count it (``platform/ratelimit.py``): a HEAD runs the whole handler, so a HEAD
  that cost nothing would be a free way round the limits;
- signing in: the user row follows the token (``app_user_sign_in`` writes only when the
  token's details changed), the first sign-in's ``signup_completed`` event, and the staff MFA
  check (``identity/deps.py``) belong to who asks, not to the page;
- a support engineer's request under a grant is written to the customer's access log with its
  method, HEAD included (``support/service.py``: "no unrecorded access");
- storage upkeep a read finds due, which changes nothing anyone sees: a connection's external
  id still under the old key is encrypted again under KMS (``connectors/service.py``);
- the Jira pages call Jira (``integrations/jira/routes.py``), as the status they answer depends
  on it; a refresh saves Atlassian's rotated refresh token (the old one stops working), and a
  grant Jira reports gone is marked for reconnecting;
- the per-process query cache (``platform/conditional.py``) keeps what the read computed; it
  costs no AWS or third-party call.

Only the change is skipped. Every check that decides the status, the headers or who may see
what still runs on a HEAD, so a HEAD answers the status a GET would: the handler guards the
change itself and never returns early for a HEAD. A HEAD cannot foresee a failure of the change
it skips, though: the Google Cloud setup page (Phase 7, off by default) may answer 200 to a HEAD
where the GET answers 503 because Google refused to make the account.

When a skipped change would have changed the GET's body too (a joined workspace, a settled
invite, a made account, the planner's price status), the handler says so with
``changes_body=True`` and :class:`HeadLength` drops ``Content-Length`` from the HEAD response:
a server "MUST NOT send Content-Length in such a response unless its field value equals" what
the GET would send (RFC 9110 §8.6), and the header may be left out (§9.3.2). The staff reads
say so too, so their HEAD tells no one how big a customer's record is.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Set in the request's state by :func:`is_head` when the body a GET would send differs.
NO_LENGTH = "head_no_length"


def is_head(request: Request, *, changes_body: bool = False) -> bool:
    """Whether ``request`` is a HEAD, so the GET handler skips what a read must not change.
    Skip only the change: every check that decides the status, the headers or who may see what
    still runs on a HEAD. Guard the change (``if not is_head(request): change()``); don't return
    early. ``changes_body``: the skipped change would have changed the GET's body too (or the
    body's length must not show), so the HEAD response goes without ``Content-Length``."""
    if request.method != "HEAD":
        return False
    if changes_body:
        setattr(request.state, NO_LENGTH, True)
    return True


class HeadLength:
    """Drops ``Content-Length`` from a HEAD response whose handler skipped a change to its body
    (:func:`is_head`). Every other response passes untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "HEAD":
            await self.app(scope, receive, send)
            return
        # Made here, so the handler's request.state is this same dict.
        state = scope.setdefault("state", {})

        async def send_without_length(message: Message) -> None:
            if message["type"] == "http.response.start" and state.get(NO_LENGTH):
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"content-length"
                ]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_without_length)
