"""T25 test service (ADR-024 s8 judge (a2)). The same code runs on EC2 (AL2023 system
Python 3.9), as a Lambda target of an ALB, and on Fargate. Keep it Python 3.9 compatible, standard
library only, and under 4,096 characters (CloudFormation's inline ZipFile limit).
Edit here, then run: python infra/roundtrip/embed.py
"""

import hashlib
import json
import os
import socket
import time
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
    began = time.thread_time()
    digest = work(n)
    cpu_ms = round((time.thread_time() - began) * 1000, 3)  # for the WorkN calibration
    return 200, json.dumps({"digest": digest, "cpu_ms": cpu_ms})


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


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # Several processes share the port; the kernel spreads connections across them.
        if hasattr(socket, "SO_REUSEPORT"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        super().server_bind()


def make_server(port):
    # All interfaces: the ALB reaches the instance or task on its VPC address.
    return Server(("0.0.0.0", port), Handler)  # noqa: S104


def process_count(env):
    """One process per vCPU (PROCS): one Python process uses at most one vCPU (the GIL)."""
    return max(1, int(env.get("PROCS", "1")))


if __name__ == "__main__":
    for _ in range(process_count(os.environ) - 1):
        if os.fork() == 0:
            break
    make_server(8080).serve_forever()
