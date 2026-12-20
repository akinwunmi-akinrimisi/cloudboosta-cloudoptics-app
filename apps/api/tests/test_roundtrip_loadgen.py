"""T25 staging round trip (ADR-024 s8 judge (a2), plan Task 39 PR 12b-1): the test service that
runs unchanged on EC2, Lambda and Fargate, and the seeded load generator that sends the same
requests to each deployment."""

from __future__ import annotations

import http.client
import importlib.util
import itertools
import json
import threading
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROUNDTRIP = Path(__file__).resolve().parents[3] / "infra" / "roundtrip"
# 2027-01-04T10:00:00Z (the planned start of the run), in minutes since 1970-01-01 UTC.
START = 29_984_280
DAY = 1440
WEEK = 7 * DAY


def _module(path: Path, name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def service() -> types.ModuleType:
    return _module(ROUNDTRIP / "service.py", "roundtrip_service")


@pytest.fixture(scope="module")
def loadgen() -> types.ModuleType:
    return _module(ROUNDTRIP / "loadgen" / "handler.py", "roundtrip_loadgen")


# The default shape, as the loadgen stack passes it (loadgen.yaml parameter defaults).
SHAPE: dict[str, Any] = {
    "seed": "t25-2027-01",
    "base_rps": 3.0,
    "peak_rps": 8.0,
    "spike_x": 4.0,
    "start": START,
    "ramp_min": 30,
}


# --- The test service --------------------------------------------------------------------------


def test_work_is_deterministic_and_capped(service: types.ModuleType) -> None:
    assert service.work(1000) == service.work(1000)
    assert service.work(1000) != service.work(1001)
    # A request can't ask for unbounded CPU: above the cap it does the capped amount of work.
    assert service.work(service.MAX_N + 50) == service.work(service.MAX_N)


def test_alb_lambda_response_matches_the_documented_contract(service: types.ModuleType) -> None:
    # ELB User Guide, "Lambda functions as targets" (read 20 Dec 2026): the response must
    # include the Base64 encoding status, status code and headers.
    event = {
        "requestContext": {"elb": {"targetGroupArn": "arn:aws:elasticloadbalancing:x"}},
        "httpMethod": "GET",
        "path": "/work",
        "queryStringParameters": {"n": "500", "id": "1-0"},
        "headers": {},
        "isBase64Encoded": False,
        "body": "",
    }
    response = service.lambda_handler(event, None)
    assert response["statusCode"] == 200
    assert response["isBase64Encoded"] is False
    assert response["headers"]["Content-Type"] == "application/json"
    assert json.loads(response["body"])["digest"] == service.work(500)


def test_bad_requests_are_refused_not_crashed(service: types.ModuleType) -> None:
    assert service.respond("/work", {"n": "lots"})[0] == 400
    assert service.respond("/nope", {})[0] == 404
    assert service.respond("/health", {}) == (200, '{"ok": true}')


@pytest.fixture
def server(service: types.ModuleType) -> Iterator[int]:
    httpd = service.make_server(0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def test_http_server_gives_the_same_answer_as_lambda(
    service: types.ModuleType, server: int
) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    conn.request("GET", "/work?n=500&id=1-0")
    response = conn.getresponse()
    assert response.status == 200
    assert json.loads(response.read())["digest"] == service.work(500)
    conn.close()


# --- The load shape ----------------------------------------------------------------------------


def test_shape_is_reproducible_from_the_seed(loadgen: types.ModuleType) -> None:
    minutes = range(START, START + DAY)
    first = [loadgen.planned(m, **SHAPE) for m in minutes]
    again = [loadgen.planned(m, **SHAPE) for m in minutes]
    other = [loadgen.planned(m, **{**SHAPE, "seed": "other"}) for m in minutes]
    assert first == again
    assert first != other


def test_two_spikes_a_day(loadgen: types.ModuleType) -> None:
    for day in range(1, 7):  # day 0 starts at 10:00, after its morning spike
        midnight = START - 600 + day * DAY  # START is 10:00 UTC
        spiking = [
            m
            for m in range(midnight, midnight + DAY)
            if m >= START + SHAPE["ramp_min"] and loadgen.in_spike(m, SHAPE["seed"])
        ]
        # Two separate runs of SPIKE_MIN minutes each.
        runs = 1 + sum(1 for a, b in itertools.pairwise(spiking) if b != a + 1)
        assert runs == 2, day
        assert len(spiking) == 2 * loadgen.SPIKE_MIN, day


def test_spike_multiplies_the_rate(loadgen: types.ModuleType) -> None:
    seed = SHAPE["seed"]
    minute = next(m for m in range(START + DAY, START + 2 * DAY) if loadgen.in_spike(m, seed))
    calm = {k: v for k, v in SHAPE.items() if k != "spike_x"}
    spiked = loadgen.rate(minute, spike_x=4.0, **calm)
    flat = loadgen.rate(minute, spike_x=1.0, **calm)
    assert spiked == pytest.approx(4.0 * flat)


def test_warm_up_ramps_from_the_start(loadgen: types.ModuleType) -> None:
    counts = [loadgen.planned(START + i, **SHAPE) for i in range(SHAPE["ramp_min"] + 1)]
    assert counts[0] < counts[SHAPE["ramp_min"] // 2] < counts[SHAPE["ramp_min"]]
    assert loadgen.planned(START - 1, **SHAPE) == 0


def test_daily_shape_has_a_night_trough_and_an_afternoon_peak(loadgen: types.ModuleType) -> None:
    flat = {**SHAPE, "spike_x": 1.0}
    day2 = START - 600 + DAY
    assert loadgen.rate(day2 + 4 * 60, **flat) < loadgen.rate(day2 + 16 * 60, **flat)
    assert loadgen.rate(day2 + 4 * 60, **flat) == pytest.approx(SHAPE["base_rps"], rel=0.11)
    assert loadgen.rate(day2 + 16 * 60, **flat) == pytest.approx(SHAPE["peak_rps"], rel=0.11)


def test_planned_week_total_is_pinned(loadgen: types.ModuleType) -> None:
    """The README's request count per deployment comes from this number (our estimate)."""
    total = sum(loadgen.planned(m, **SHAPE) for m in range(START, START + WEEK))
    assert total == PLANNED_WEEK_TOTAL


# Requests each deployment gets from 2027-01-04T10:00Z for 7 days with the default shape.
PLANNED_WEEK_TOTAL = 3_630_767


# --- The handler -------------------------------------------------------------------------------

ENV = {
    "TARGETS": "asg=asg.internal,lambda=lambda.internal,fargate=",
    "SEED": "t25-2027-01",
    "BASE_RPS": "3",
    "PEAK_RPS": "8",
    "SPIKE_X": "4",
    "RAMP_MIN": "30",
    "RUN_START": "2027-01-04T10:00:00Z",
    "RUN_END": "2027-01-11T08:00:00Z",
    "WORK_N": "20000",
}


def _fake_send() -> tuple[list[tuple[str, str]], Any]:
    sent: list[tuple[str, str]] = []
    lock = threading.Lock()

    def send(host: str, path: str) -> tuple[int, float]:
        with lock:
            sent.append((host, path))
        return 200, 1.0

    return sent, send


def test_every_target_gets_the_same_requests(loadgen: types.ModuleType) -> None:
    sent, send = _fake_send()
    summary = loadgen.handle({"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None)
    by_host: dict[str, list[str]] = {}
    for host, path in sent:
        by_host.setdefault(host, []).append(path)
    # An empty target (Fargate not deployed) is skipped.
    assert set(by_host) == {"asg.internal", "lambda.internal"}
    assert sorted(by_host["asg.internal"]) == sorted(by_host["lambda.internal"])
    assert len(by_host["asg.internal"]) == summary["planned"] > 0
    assert all(p.startswith("/work?n=20000&id=") for p in by_host["asg.internal"])
    assert summary["targets"]["asg"]["ok"] == summary["planned"]


def test_scheduled_time_decides_the_minute_not_the_clock(loadgen: types.ModuleType) -> None:
    one, send_one = _fake_send()
    two, send_two = _fake_send()
    event = {"scheduled": "2027-01-05T12:00:00Z"}
    loadgen.handle(event, ENV, send_one, sleep=lambda s: None)
    loadgen.handle(event, ENV, send_two, sleep=lambda s: None)
    assert sorted(one) == sorted(two)


@pytest.mark.parametrize("when", ["2027-01-04T09:59:00Z", "2027-01-11T08:00:00Z"])
def test_nothing_is_sent_outside_the_run_window(loadgen: types.ModuleType, when: str) -> None:
    sent, send = _fake_send()
    summary = loadgen.handle({"scheduled": when}, ENV, send, sleep=lambda s: None)
    assert sent == []
    assert summary["planned"] == 0


def test_failures_are_counted_not_raised(loadgen: types.ModuleType) -> None:
    def send(host: str, path: str) -> tuple[int, float]:
        if host == "lambda.internal":
            raise OSError("connection refused")
        return 502, 3.0

    summary = loadgen.handle({"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None)
    assert summary["targets"]["lambda"]["err"] == summary["planned"]
    assert summary["targets"]["asg"]["err"] == summary["planned"]
    assert summary["targets"]["asg"]["ok"] == 0


# --- Review B1: no replayed minutes, no starved targets, bounded requests ----------------------


def test_a_slow_deployment_cannot_starve_the_others(loadgen: types.ModuleType) -> None:
    """Each target has its own worker pool: while every request to one deployment hangs, the
    other deployment still gets all of its requests."""
    released = threading.Event()
    lambda_done: list[str] = []
    planned: list[int] = []

    def send(host: str, path: str) -> tuple[int, float]:
        if host == "asg.internal":
            released.wait(10)
            return 200, 1.0
        lambda_done.append(path)
        if planned and len(lambda_done) == planned[0]:
            released.set()
        return 200, 1.0

    minute = loadgen.to_minute("2027-01-05T12:00:00Z")
    planned.append(
        loadgen.planned(minute, ENV["SEED"], 3.0, 8.0, 4.0, loadgen.to_minute(ENV["RUN_START"]), 30)
    )
    assert planned[0] > loadgen.WORKERS  # more requests than one pool's workers
    summary = loadgen.handle({"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None)
    assert released.is_set(), "the lambda target starved behind the hung asg target"
    assert summary["targets"]["lambda"]["ok"] == planned[0]


def test_requests_time_out_after_five_seconds(loadgen: types.ModuleType) -> None:
    assert loadgen.TIMEOUT_S == 5


def test_a_hung_server_counts_as_an_error(
    loadgen: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()  # accepts the connection, never answers
    monkeypatch.setattr(loadgen, "TIMEOUT_S", 0.2)
    with pytest.raises(OSError):
        loadgen.send("127.0.0.1", "/work?n=1", port=listener.getsockname()[1])
    listener.close()


def test_requests_past_the_minute_are_counted_unsent(loadgen: types.ModuleType) -> None:
    """If a request can't start before the minute's deadline, it isn't sent late (that would
    shift load into the next minute); it is counted as unsent for that deployment."""
    sent, send = _fake_send()
    now = [0.0]

    def clock() -> float:
        now[0] += 1.0  # every look at the clock costs a second: later requests miss the deadline
        return now[0]

    summary = loadgen.handle(
        {"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None, clock=clock
    )
    for name in ("asg", "lambda"):
        row = summary["targets"][name]
        assert row["unsent"] > 0
        assert row["ok"] + row["err"] + row["unsent"] == summary["planned"]
    assert len(sent) == summary["targets"]["asg"]["ok"] + summary["targets"]["lambda"]["ok"]


def test_unsent_is_zero_when_on_time(loadgen: types.ModuleType) -> None:
    _, send = _fake_send()
    summary = loadgen.handle({"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None)
    assert summary["targets"]["asg"]["unsent"] == 0


# --- Review I2: sizing -------------------------------------------------------------------------


def test_work_reports_its_cpu_time(service: types.ModuleType) -> None:
    """The 4 Jan calibration reads this to set WorkN (about 40 ms of CPU per request on A)."""
    status, body = service.respond("/work", {"n": "2000"})
    assert status == 200
    cpu_ms = json.loads(body)["cpu_ms"]
    assert isinstance(cpu_ms, float)
    assert cpu_ms >= 0.0


@pytest.mark.skipif(not hasattr(__import__("socket"), "SO_REUSEPORT"), reason="Linux only")
def test_several_processes_can_share_the_port(service: types.ModuleType) -> None:
    """One process per vCPU on A (Python's GIL limits one process to one vCPU): each process
    binds the same port with SO_REUSEPORT and the kernel spreads connections across them."""
    first = service.make_server(0)
    second = service.make_server(first.server_address[1])
    assert second.server_address[1] == first.server_address[1]
    first.server_close()
    second.server_close()


def test_process_count_comes_from_the_environment(service: types.ModuleType) -> None:
    assert service.process_count({}) == 1
    assert service.process_count({"PROCS": "2"}) == 2
    assert service.process_count({"PROCS": "0"}) == 1


def test_log_line_echoes_the_scheduled_time(loadgen: types.ModuleType) -> None:
    """Runbook step 6 checks the first line: Scheduler filled in <aws.scheduler.scheduled-time>."""
    _, send = _fake_send()
    summary = loadgen.handle({"scheduled": "2027-01-05T12:00:00Z"}, ENV, send, sleep=lambda s: None)
    assert summary["scheduled"] == "2027-01-05T12:00:00Z"
