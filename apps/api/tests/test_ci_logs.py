"""The repository is public, and so are its Actions logs: no workflow prints app output.

An app log can hold exception messages, request data and test fixtures. Workflows that need to
say why a run failed pipe the log through scripts/app-log-summary.sh (exception classes, our own
traceback frames, exit codes), as deploy-staging.yml does for the staging logs.

The patterns below are a tripwire for the usual ways a log reaches the job output, not a proof
that none can: review any new step that reads app or service output.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
SUMMARY = ROOT / "scripts" / "app-log-summary.sh"
# A log read straight into the job's output (or its step summary, which is just as public):
# cat/tail/head/less/more of a *.log file or a $...log... variable, or a log-dumping command.
RAW_LOG = re.compile(
    r"\b(cat|tail|head|less|more)\b[^|\n>]*"
    r"(\.log\b|\$\{?(?i:(?:\w*_)?log(?:file|_\w*)?)\b)"
    r"|\b(docker(\s+compose)?\s+logs|journalctl|kubectl\s+logs|doctl\s+apps\s+logs)\b"
)
# The only way out for such a read: piped, in the same command, straight into the summary.
PIPED = re.compile(r"(?:2>&1|[^;&#\n])*\|\s*sh\s+scripts/app-log-summary\.sh\b")


def leaks(line: str) -> bool:
    return any(not PIPED.match(line, m.end()) for m in RAW_LOG.finditer(line))


def test_there_are_workflows_to_check() -> None:
    assert WORKFLOWS, ".github/workflows not found"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_prints_a_log_file(workflow: Path) -> None:
    lines = [
        f"{workflow.name}:{n}: {line.strip()}"
        for n, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), 1)
        if leaks(line) and not line.lstrip().startswith("#")
    ]
    assert not lines, "use scripts/app-log-summary.sh instead:\n" + "\n".join(lines)


def test_the_pattern_catches_the_old_e2e_lines() -> None:
    assert RAW_LOG.search("          cat api.log; exit 1")
    assert RAW_LOG.search("        run: cat api.log")
    assert RAW_LOG.search("tail -n 200 e2e-api.log")
    assert not RAW_LOG.search("        run: sh scripts/app-log-summary.sh api.log")


def test_the_pattern_catches_other_ways_a_log_reaches_the_output() -> None:
    for line in (
        'cat "$LOGFILE"',
        "tail -n 50 ${api_log}",
        "cat api.log >> $GITHUB_STEP_SUMMARY",
        "docker logs app",
        "docker compose logs api",
        "journalctl -u postgresql",
        "kubectl logs deploy/api",
        "doctl apps logs $APP_ID api",
    ):
        assert RAW_LOG.search(line), line
    assert not RAW_LOG.search("cat apps/web/package.json")
    assert not RAW_LOG.search("run: uv run pytest -q")
    for harmless in ("cat $catalog", "head $LOGIN", "tail -n1 $CHANGELOG", "more $dialog_x"):
        assert not RAW_LOG.search(harmless), harmless


def test_only_a_pipe_into_the_summary_lets_a_log_read_through() -> None:
    assert not leaks("docker logs app 2>&1 | sh scripts/app-log-summary.sh /dev/stdin")
    assert not leaks("        run: sh scripts/app-log-summary.sh api.log")
    assert leaks("cat x.log; sh scripts/app-log-summary.sh y")
    assert leaks("cat api.log # app-log-summary.sh")
    assert leaks("cat api.log && sh scripts/app-log-summary.sh api.log")
    assert leaks("cat a.log | sh scripts/app-log-summary.sh; tail b.log")


def test_the_playwright_api_writes_to_a_file_in_ci() -> None:
    config = (ROOT / "apps" / "e2e" / "playwright.config.ts").read_text(encoding="utf-8")
    assert "serve.py > e2e-api.log 2>&1" in config
    assert "stdout: CI ? 'ignore' : 'pipe'" in config
    assert "stderr: CI ? 'ignore' : 'pipe'" in config


def test_the_summary_keeps_classes_and_frames_and_drops_messages(tmp_path: Path) -> None:
    log = tmp_path / "api.log"
    log.write_text(
        "INFO request alice@example.com GET /v1/me 200\n"
        "Traceback (most recent call last):\n"
        '  File "/w/apps/api/src/cloudoptics/fx/book.py", line 42, in money\n'
        "decimal.InvalidOperation: secret-token-123 bad amount\n"
        "ValueError: customer Acme Ltd has no rate\n"
        "worker exited with code 3\n",
        encoding="utf-8",
    )
    sh = shutil.which("sh")
    assert sh, "a POSIX shell is needed (CI runs on Linux)"
    # Fixed argv: the repo's own script and a file this test wrote.
    out = subprocess.run(  # noqa: S603
        [sh, str(SUMMARY), str(log)], capture_output=True, text=True, check=True
    ).stdout
    assert 'cloudoptics/fx/book.py", line 42' in out
    assert "ValueError" in out and "exited with code 3" in out
    for leaked in ("alice@example.com", "secret-token-123", "Acme", "bad amount", "/v1/me"):
        assert leaked not in out
