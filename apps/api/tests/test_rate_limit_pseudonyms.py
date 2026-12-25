"""Rate-limit counters keep pseudonyms, not addresses, and go once their window ends (ADR-027).

UK GDPR Art 5(1)(c) and (e), 25, 32(1)(a): a counter needs a stable key for one minute, not a
readable address, and not one that can be matched across days.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import text

from cloudoptics.platform import jobs, keys, ratelimit
from cloudoptics.platform.db import get_side_engine
from cloudoptics.platform.settings import Settings, get_settings

KEY = "k" * 32
NOON = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


@pytest.fixture
def key(app) -> Iterator[Settings]:  # type: ignore[no-untyped-def]
    settings = get_settings()
    saved = settings.rate_limit_key
    settings.rate_limit_key = SecretStr(KEY)
    yield settings
    settings.rate_limit_key = saved


def test_3a_4_the_day_key_is_the_sp800_108_counter_mode_kdf(key: Settings) -> None:
    """K_day = HMAC-SHA256(K, [1]_32 || Label || 0x00 || Context || [256]_32), Context the UTC
    date (NIST SP 800-108r1 §4.1), and the pseudonym HMAC-SHA256(K_day, kind 0x00 value)."""
    fixed = b"\x00\x00\x00\x01" + ratelimit.KDF_LABEL + b"\x002026-12-24" + b"\x00\x00\x01\x00"
    day = hmac.new(KEY.encode(), fixed, hashlib.sha256).digest()
    assert ratelimit.day_key(date(2026, 12, 24), KEY.encode()) == day
    expected = hmac.new(day, b"ip\x00203.0.113.5", hashlib.sha256).hexdigest()[:32]
    assert ratelimit.pseudonym("ip", "203.0.113.5", NOON) == expected


def test_3a_4_a_day_old_pseudonym_does_not_match_todays(key: Settings) -> None:
    ip = "203.0.113.5"
    today = ratelimit._ip_key(ip, NOON)
    assert ratelimit._ip_key(ip, NOON + timedelta(hours=11, minutes=59)) == today
    # The key changes at midnight UTC, not at local midnight.
    tomorrow = NOON.replace(hour=0) + timedelta(days=1)
    assert ratelimit._ip_key(ip, tomorrow - timedelta(microseconds=1)) == today
    assert ratelimit._ip_key(ip, tomorrow) != today
    assert ratelimit._ip_key(ip, NOON - timedelta(days=1)) != today
    # 00:30 on the 25th in Lagos (UTC+1) is still the 24th in UTC.
    lagos = datetime(2026, 12, 25, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    assert ratelimit._ip_key(ip, lagos) == today


def test_3a_4_without_the_secret_the_pseudonym_cannot_be_recomputed(key: Settings) -> None:
    """The old scheme was an unsalted SHA-256: anyone could hash every IPv4 address."""
    ip = "203.0.113.5"
    assert ratelimit._ip_key(ip, NOON) != hashlib.sha256(ip.encode()).hexdigest()[:32]
    other = ratelimit.day_key(NOON.date(), b"x" * 32)
    guess = hmac.new(other, b"ip\x00" + ip.encode(), hashlib.sha256).hexdigest()[:32]
    assert ratelimit._ip_key(ip, NOON) != guess
    # Users get their own kind, so an address and a sign-in ID never share a counter.
    assert ratelimit.pseudonym("user", ip, NOON) != ratelimit.pseudonym("ip", ip, NOON)


def test_ip_keys_still_group_ipv6_by_64(key: Settings) -> None:
    k = ratelimit._ip_key
    assert k("2001:db8:1:2::1", NOON) == k("2001:db8:1:2:ffff::9", NOON)
    assert k("2001:db8:1:2::1", NOON) != k("2001:db8:1:3::1", NOON)
    assert k("::ffff:203.0.113.5", NOON) == k("203.0.113.5", NOON)
    assert k(None, NOON) == k("not an address", NOON)


# Known answers computed outside Python (Node 26 crypto; the day key also with OpenSSL 3):
#   node -e 'const c=require("crypto");const be=n=>{const b=Buffer.alloc(4);b.writeUInt32BE(n);
#     return b};const kdf=(r,l,x)=>c.createHmac("sha256",r).update(Buffer.concat([be(1),
#     Buffer.from(l),Buffer.from([0]),Buffer.from(x),be(256)])).digest();const root="k".repeat(32);
#     const d=kdf(root,"cloudoptics rate-limit pseudonym v1","2026-12-24");
#     console.log(d.toString("hex"));
#     console.log(c.createHmac("sha256",d).update("ip\x00203.0.113.5").digest("hex").slice(0,32));
#     const s=kdf(root,"cloudoptics deleted sign-in subject v1","");
#     console.log(c.createHmac("sha256",s).update("user_01KAT").digest("hex"))'
#   printf '\x00\x00\x00\x01cloudoptics rate-limit pseudonym v1\x002026-12-24\x00\x00\x01\x00' \
#     | openssl dgst -sha256 -mac HMAC -macopt key:kkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkk
KAT_DAY_KEY = "3b602324c4dd47394a9e4ed177c40796ce8838a08a99d5b75d6c35595a4282e8"  # gitleaks:allow
KAT_PSEUDONYM = "18d70e7290f3693a0d7978794128114d"
KAT_SUBJECT_HASH = "24ff08c9f353042bdee410d43fe231f591dac782f51ad89ed1a846dd27266b96"


def test_3a_4_the_kdf_matches_known_answers_computed_outside_python(key: Settings) -> None:
    """NIST SP 800-108r1 §4.1 counter mode; the expected values come from Node and OpenSSL."""
    assert ratelimit.day_key(date(2026, 12, 24), KEY.encode()).hex() == KAT_DAY_KEY
    assert ratelimit.pseudonym("ip", "203.0.113.5", NOON) == KAT_PSEUDONYM
    assert keys.subject_hash("user_01KAT").hex() == KAT_SUBJECT_HASH


DATA_KEY = base64.b64encode(b"d" * 32).decode()


def deployed(env: str, **values: str) -> Settings:
    return Settings(
        environment=env,  # type: ignore[arg-type]
        auth_mode="oidc",
        jobs_mode="queue",
        **values,  # type: ignore[arg-type]
    )


@pytest.fixture
def no_key_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("CLOUDOPTICS_RATE_LIMIT_KEY", "CLOUDOPTICS_LOCAL_DATA_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(keys, "_warned", False)
    monkeypatch.setattr(keys, "_warned_data_key", False)
    return monkeypatch


@pytest.mark.parametrize("env", ["local", "test", "demo"])
def test_3a_4_development_uses_a_random_key_per_process(
    env: str, no_key_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(environment=env)  # type: ignore[arg-type]
    assert keys.configured_root(settings) is None
    assert keys.root_key(settings) == keys._PROCESS_KEY
    assert len(keys._PROCESS_KEY) == 32
    assert keys._PROCESS_KEY != b"\x00" * 32
    assert not caplog.records


def test_3a_4_staging_without_a_rate_limit_key_derives_from_the_data_key_and_warns(
    no_key_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every staging instance with the same CLOUDOPTICS_LOCAL_DATA_KEY derives the same keys;
    it warns once that the AES key is serving as a KDF root (review item 6)."""
    one = deployed("staging", local_data_key=DATA_KEY)
    two = deployed("staging", local_data_key=DATA_KEY)
    with caplog.at_level(logging.WARNING, logger=keys.__name__):
        assert keys.root_key(one) == keys.root_key(two) == DATA_KEY.encode()
    assert keys.root_key(one) != keys._PROCESS_KEY
    assert keys.subject_hash("user_01X", one) == keys.subject_hash("user_01X", two)
    # Each use has its own label, so the deleted-subject key is not the rate-limit day key.
    day = keys.kdf(DATA_KEY.encode(), keys.RATE_LIMIT_LABEL, b"")
    assert keys.kdf(DATA_KEY.encode(), keys.DELETED_SUBJECT_LABEL, b"") != day
    assert [r.getMessage() for r in caplog.records] == [
        "no CLOUDOPTICS_RATE_LIMIT_KEY: pseudonym keys derive from CLOUDOPTICS_LOCAL_DATA_KEY"
    ]


def test_3a_4_production_never_uses_the_data_key_as_a_kdf_root(
    no_key_env: pytest.MonkeyPatch,
) -> None:
    """NIST SP 800-108r1-upd1 §5 (review item 6): a key-derivation key is not also used for
    another purpose, so production derives only from CLOUDOPTICS_RATE_LIMIT_KEY and refuses
    to start without it (``Settings.require_identity_settings``)."""
    settings = deployed("production", local_data_key=DATA_KEY)
    assert keys.configured_root(settings) is None
    with pytest.raises(RuntimeError, match="CLOUDOPTICS_RATE_LIMIT_KEY"):
        keys.root_key(settings)
    with pytest.raises(RuntimeError, match="CLOUDOPTICS_RATE_LIMIT_KEY is not set"):
        settings.require_identity_settings()
    keyed = deployed("production", local_data_key=DATA_KEY, rate_limit_key=KEY)
    keyed.require_identity_settings()
    assert keys.root_key(keyed) == KEY.encode()


@pytest.mark.parametrize("env", ["local", "staging", "production"])
def test_3a_4_an_explicit_rate_limit_key_comes_first(
    env: str, no_key_env: pytest.MonkeyPatch
) -> None:
    settings = deployed(env, local_data_key=DATA_KEY, rate_limit_key=KEY)
    assert keys.root_key(settings) == KEY.encode()


def test_3a_4_staging_without_any_root_warns_once_and_uses_a_random_key(
    no_key_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """KMS mode keeps the published development data key, so no root secret is configured."""
    settings = deployed("staging", kms_required="true", kms_key_id="kms-key")
    with caplog.at_level(logging.WARNING, logger=keys.__name__):
        assert keys.root_key(settings) == keys._PROCESS_KEY
        assert keys.root_key(settings) == keys._PROCESS_KEY
    assert [r.getMessage() for r in caplog.records] == [
        "no CLOUDOPTICS_RATE_LIMIT_KEY or CLOUDOPTICS_LOCAL_DATA_KEY: pseudonym keys are "
        "per process"
    ]


def test_3a_4_production_without_any_root_refuses_to_start(no_key_env: pytest.MonkeyPatch) -> None:
    settings = deployed("production", kms_required="true", kms_key_id="kms-key")
    with pytest.raises(RuntimeError, match="refusing to start in production"):
        settings.require_identity_settings()
    with pytest.raises(RuntimeError):
        keys.root_key(settings)  # never a per-process key in production either
    deployed(
        "production", kms_required="true", kms_key_id="kms-key", rate_limit_key=KEY
    ).require_identity_settings()


def test_a_short_rate_limit_key_is_refused() -> None:
    """RFC 2104 §3: keys shorter than the hash output (32 bytes) are strongly discouraged."""
    with pytest.raises(ValidationError, match="at least 32 bytes"):
        Settings(environment="test", rate_limit_key=SecretStr("k" * 31))
    assert Settings(environment="test", rate_limit_key=SecretStr("k" * 32))


INSERT = text(
    "INSERT INTO rate_limit_counter (bucket, window_start, hits) "
    "VALUES (:b, now() - CAST(:age AS interval), 1)"
)
LEFT = text("SELECT bucket FROM rate_limit_counter WHERE bucket LIKE :p ORDER BY bucket")


async def test_3a_4_a_counter_goes_once_its_window_has_ended(app) -> None:  # type: ignore[no-untyped-def]
    """In one transaction now() is fixed, so the boundary is exact: a counter whose window
    started 60 s ago has ended and goes; one that started 59.999999 s ago is still in use."""
    tag = f"purge-{secrets.token_hex(4)}"
    ages = {"a-current": "0 seconds", "b-last-us": "59.999999 seconds", "c-ended": "60 seconds"}
    ages["d-old"] = "11 minutes"
    async with get_side_engine().connect() as conn:
        trans = await conn.begin()
        for name, age in ages.items():
            await conn.execute(INSERT, {"b": f"{tag}:{name}", "age": age})
        removed = await ratelimit.purge_counters(conn)
        left = [r.bucket for r in await conn.execute(LEFT, {"p": f"{tag}:%"})]
        await trans.rollback()
    assert left == [f"{tag}:a-current", f"{tag}:b-last-us"]
    assert removed >= 2


async def test_3a_4_the_scheduled_purge_runs_whatever_the_traffic(app) -> None:  # type: ignore[no-untyped-def]
    tag = f"job-{secrets.token_hex(4)}"
    async with get_side_engine().begin() as conn:
        await conn.execute(INSERT, {"b": f"{tag}:old", "age": "2 minutes"})
        await conn.execute(INSERT, {"b": f"{tag}:new", "age": "1 second"})
    assert await jobs.purge_rate_limits(0) >= 1
    async with get_side_engine().connect() as conn:
        left = [r.bucket for r in await conn.execute(LEFT, {"p": f"{tag}:%"})]
    assert left == [f"{tag}:new"]
    periodic = jobs.get_job_app().periodic_registry.periodic_tasks.values()

    def cron(suffix: str) -> str:
        # By suffix: the cached app may have registered the blueprint more than once in a run
        # (see test_worker_jobs), which prefixes the namespace again.
        [found] = {p.cron for p in periodic if p.task.name.endswith(suffix)}
        return found

    assert cron("platform:ratelimit.purge") == f"*/{ratelimit.PURGE_EVERY_MINUTES} * * * *"
    assert cron("privacy:retention.run") == "41 2 * * *"
    # The sweep queues a due sign-in deletion within 10 minutes (account.queue_sign_in_deletion).
    assert cron("privacy:account.sign_in_sweep") == "*/10 * * * *"
    assert ratelimit.PURGE_EVERY_MINUTES == 5
