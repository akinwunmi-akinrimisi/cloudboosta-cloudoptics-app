"""T25 test service (ADR-024 s8 judge (a2)). The same code runs on EC2 (python3 -m, AL2023's
Python 3.9), as a Lambda target of an ALB, and on Fargate. Keep it Python 3.9 compatible, standard
library only, and under 4,096 characters (CloudFormation's inline ZipFile limit).
Edit here, then run: python infra/roundtrip/embed.py
"""

import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

MAX_N = 200000  # caps the CPU one request can ask for


def work(n):
    """n rounds of SHA-256: a fixed amount of CPU per request, the same on every platform."""
    digest = b"t25"
    for _ in range(max(0, min(n, MAX_N))):
        digest = hashlib.sha256(digest).digest()
    return digest.hex()


def respond(path, query):
    if path == "/health":
        return 200, json.dumps({"ok": True})
    if path != "/work":
        return 404, json.dumps({"error": "not found"})
    try:
        n = int(query.get("n", "20000"))
    except ValueError:
        return 400, json.dumps({"error": "n must be a whole number"})
    return 200, json.dumps({"digest": work(n)})


def lambda_handler(event, context):
    """ALB Lambda target: the documented event in, the documented response out."""
    status, body = respond(event.get("path", "/"), event.get("queryStringParameters") or {})
    return {
        "statusCode": status,
        "statusDescription": str(status),
        "isBase64Encoded": False,
        "headers": {"Content-Type": "application/json"},
        "body": body,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        status, body = respond(url.path, query)
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # one line per request would cost log ingestion
        pass


def make_server(port):
    # All interfaces: the ALB reaches the instance or task on its VPC address.
    return ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104


if __name__ == "__main__":
    make_server(8080).serve_forever()
