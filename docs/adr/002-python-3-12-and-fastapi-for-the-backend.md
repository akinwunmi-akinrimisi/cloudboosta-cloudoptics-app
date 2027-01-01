# ADR-002: Python 3.12+ and FastAPI for the backend

**Status:** Proposed

## Context

Most of the work is billing-data processing (Parquet, DuckDB, statistics) and AWS API calls. The hiring pool in Lagos, Nairobi and Cape Town knows Python well.

## Decision

Python 3.12+ (3.13 in the repo), FastAPI, Pydantic v2, SQLAlchemy 2.x with psycopg 3, Alembic. Tooling: uv workspace, ruff, mypy strict, pytest with Hypothesis.

## Consequences

Strong data and AWS libraries (boto3 covers Cost Explorer, Cost Optimization Hub, Compute Optimizer, BCM Data Exports). OpenAPI 3.1 is generated, so the web client is typed from it. Lower raw CPU speed than Go or the JVM is acceptable because heavy maths runs in DuckDB and Arrow.

## Alternatives considered

Node.js + NestJS (weaker data ecosystem); Go (slower to build analytics; possible for a v2 collector); Kotlin/Spring (heavy for a small team).

## References

docs/11a §2.1

## Update, 1 Jan 2027: a HEAD request runs the GET handler (HEAD-AUDIT)

FastAPI 0.170.0 (28 Dec 2026, PR #17052; we run 0.170.1) answers a HEAD request to any GET route by running the GET handler and its dependencies and sending the headers without the body. Before, a HEAD got 405. Inside the handler `request.method` is still `"HEAD"`. So every GET handler that also changes something did that change on a HEAD too: staff "viewed" and "listed" audit rows, `/v1/me` joining a workspace, settling connect invites (with their emails), making a Google Cloud service account, and queuing price fetches.

**Decision.** HEAD is a safe method (RFC 9110 §9.2.1), so a GET handler skips any change for a HEAD. It asks `platform/head.py` `is_head(request)`. When the skipped change would also have changed the GET's body, the handler passes `changes_body=True`, and the `HeadLength` middleware drops `Content-Length` from that HEAD response (RFC 9110 §8.6 forbids one that differs from the GET's; §9.3.2 lets a server leave it out). Some effects stay on purpose, each with its reason in `platform/head.py`: the rate limits count a HEAD, signing in updates the user's details, the support access log records a HEAD as a HEAD, the stored secret is re-encrypted under KMS when due, the Jira pages call Jira (saving a rotated token), and the in-process query cache keeps what it computed.

**Consequences.** `tests/test_head_requests.py` sends a HEAD to every GET route in the app, in a workspace with a row behind every path parameter, and checks from outside the app that no table gained, lost or changed a row and that no email went out. Rate-limit counters are the only exception, and the test checks they did count the HEADs. A new GET handler that writes fails that test. Nothing we ship sends HEAD today: the workflows, the end-to-end tests, the web app and the public site all send GET or POST. DigitalOcean's docs don't say which method its health checks use; `/readyz` has no side effect either way.

### Sources (read 1 Jan 2027)

- FastAPI release 0.170.0, published 28 Dec 2026 17:03 UTC, and 0.170.1, published 18:22 UTC: https://github.com/fastapi/fastapi/releases/tag/0.170.0 and https://github.com/fastapi/fastapi/releases/tag/0.170.1
- FastAPI PR #17052, merged 28 Dec 2026 16:34 UTC: https://github.com/fastapi/fastapi/pull/17052 (its tests: the handler and dependencies run, `request.method == "HEAD"`, `Allow: GET, HEAD`)
- RFC 9110 HTTP Semantics, June 2022: §9.2.1 Safe Methods, §9.3.2 HEAD, §8.6 Content-Length: https://www.rfc-editor.org/rfc/rfc9110
- Starlette routing: https://www.starlette.io/routing/ (no HEAD section), and the installed Starlette 1.9.0 source (`Route` adds HEAD to a GET route; `FileResponse` sends headers only for HEAD)
- DigitalOcean App Platform app spec, `health_check` (page updated 5 Nov 2026): https://docs.digitalocean.com/products/app-platform/reference/app-spec/ ; App Platform health checks (updated 6 May 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-health-checks/ ; Uptime checks (updated 27 Jun 2024): https://docs.digitalocean.com/products/uptime/details/features/ . None of them names the request method.
