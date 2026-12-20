"""T25 load generator (ADR-024 s8 (a2)). Called once a minute with the scheduled time, it sends
that minute's requests, the same ones to every target ALB, and logs one JSON line. The shape is a
pure function of the seed and the minute. Keep under 4,096 characters (inline ZipFile); after
editing, run: python infra/roundtrip/embed.py
"""

import calendar
import hashlib
import http.client
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

SPIKE_MIN = 20  # two spikes a day, near 09:00 and 19:00 UTC
WORKERS = 32  # per target, so a slow deployment can't starve the others
TIMEOUT_S = 5
LATE_S = 5  # a request this late is not sent (it would land in another minute)


def unit(seed, *parts):
    text = ":".join([seed, *map(str, parts)]).encode()
    return int.from_bytes(hashlib.sha256(text).digest()[:8], "big") / 2**64


def in_spike(minute, seed):
    day, m = divmod(minute, 1440)
    for k, hour in enumerate((9, 19)):
        begin = hour * 60 - 30 + int(unit(seed, "spike", day, k) * 60)
        if begin <= m < begin + SPIKE_MIN:
            return True
    return False


def rate(minute, seed, base_rps, peak_rps, spike_x, start, ramp_min):
    """Requests a second: lowest at 04:00 UTC, highest at 16:00, spikes, +/-10% noise."""
    hour = minute % 1440 / 60
    r = base_rps + (peak_rps - base_rps) * (1 - math.cos(2 * math.pi * (hour - 4) / 24)) / 2
    if in_spike(minute, seed):
        r *= spike_x
    return r * (0.9 + 0.2 * unit(seed, "noise", minute))


def planned(minute, seed, base_rps, peak_rps, spike_x, start, ramp_min):
    if minute < start:
        return 0
    ramp = min(1.0, (minute - start + 1) / ramp_min)
    return round(rate(minute, seed, base_rps, peak_rps, spike_x, start, ramp_min) * 60 * ramp)


def to_minute(iso):
    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")) // 60


def send(host, path, port=80):
    began = time.monotonic()
    conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT_S)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        response.read()
        return response.status, (time.monotonic() - began) * 1000
    finally:
        conn.close()


def handle(event, env, send, sleep, clock=time.monotonic):
    minute = to_minute(event["scheduled"])
    start, end = to_minute(env["RUN_START"]), to_minute(env["RUN_END"])
    n = 0
    if start <= minute < end:
        shape = [float(env[k]) for k in ("BASE_RPS", "PEAK_RPS", "SPIKE_X")]
        n = planned(minute, env["SEED"], *shape, start, int(env["RAMP_MIN"]))
    targets = [t.split("=", 1) for t in env["TARGETS"].split(",")]
    targets = [(name, host) for name, host in targets if host]
    results = {name: [] for name, _ in targets}
    began = clock()

    def one(name, host, i):
        due = began + i * 60 / n
        sleep(max(0.0, due - clock()))
        if clock() - due > LATE_S:
            results[name].append(None)
            return
        try:
            status, ms = send(host, f"/work?n={env['WORK_N']}&id={minute}-{i}")
        except (OSError, http.client.HTTPException):
            status, ms = 0, 0.0
        results[name].append((status, ms))

    pools = [ThreadPoolExecutor(max_workers=WORKERS) for _ in targets]
    for i in range(n):
        for pool, (name, host) in zip(pools, targets, strict=True):
            pool.submit(one, name, host, i)
    for pool in pools:
        pool.shutdown(wait=True)
    summary = {"minute": minute, "planned": n, "targets": {}}
    for name, rows in results.items():
        done = [r for r in rows if r]
        ok = sorted(ms for status, ms in done if status == 200)
        summary["targets"][name] = {
            "ok": len(ok),
            "err": len(done) - len(ok),
            "unsent": len(rows) - len(done),
            "p50_ms": round(ok[len(ok) // 2], 1) if ok else None,
        }
    return summary


def lambda_handler(event, context):
    summary = handle(event, os.environ, send, time.sleep)
    print(json.dumps(summary))
    return summary
