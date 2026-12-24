"""Keys derived from one root secret (ADR-027 §1 and §4).

Derivation: NIST SP 800-108r1-upd1 §4.1, KDF in counter mode, HMAC-SHA256 as the PRF, one
256-bit block: ``K = HMAC(root, [1]_32 || Label || 0x00 || Context || [256]_32)``. Each use has
its own Label, so a key derived for one use says nothing about another (domain separation):

- ``RATE_LIMIT_LABEL``, Context the UTC date: the rate-limit counters' daily pseudonym key.
- ``DELETED_SUBJECT_LABEL``, empty Context: the key for the hash of an erased person's sign-in
  ID, kept on their tombstone so that a token issued before the erasure is refused.

The root, in order:

1. ``CLOUDOPTICS_RATE_LIMIT_KEY`` when set (at least 32 bytes; settings check).
2. Otherwise ``CLOUDOPTICS_LOCAL_DATA_KEY``, a secret that settings already require in staging
   and production (they refuse the published development key there unless KMS is required).
   The text of the setting is the HMAC key; its own use (AES-GCM, connectors/crypto.py) never
   meets these derived keys.
3. Otherwise, in local, test and demo: a random key per process (counts are per instance and
   tombstone hashes are per process, which development accepts). Staging logs a warning once
   and does the same; production refuses to start (``Settings._guard_production``).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets

from cloudoptics.platform.settings import DEV_DATA_KEY, Settings, get_settings

log = logging.getLogger(__name__)

RATE_LIMIT_LABEL = b"cloudoptics rate-limit pseudonym v1"
DELETED_SUBJECT_LABEL = b"cloudoptics deleted sign-in subject v1"
_COUNTER = (1).to_bytes(4, "big")
_LENGTH = (256).to_bytes(4, "big")

# Used only when no root secret is configured (see the module docstring); never stored or logged.
_PROCESS_KEY = secrets.token_bytes(32)
_warned = False


def kdf(root: bytes, label: bytes, context: bytes) -> bytes:
    """One 256-bit block of the SP 800-108r1 counter-mode KDF with HMAC-SHA256."""
    fixed = label + b"\x00" + context + _LENGTH
    return hmac.new(root, _COUNTER + fixed, hashlib.sha256).digest()


def configured_root(settings: Settings) -> bytes | None:
    """The configured root secret, or None when neither setting holds one."""
    explicit = settings.rate_limit_key.get_secret_value()
    if explicit:
        return explicit.encode()
    data_key = settings.local_data_key
    if data_key and data_key != DEV_DATA_KEY:
        return data_key.encode()
    return None


def root_key(settings: Settings | None = None) -> bytes:
    global _warned
    settings = settings or get_settings()
    root = configured_root(settings)
    if root is not None:
        return root
    if settings.environment == "staging" and not _warned:
        _warned = True
        log.warning(
            "no CLOUDOPTICS_RATE_LIMIT_KEY or CLOUDOPTICS_LOCAL_DATA_KEY: pseudonym keys are "
            "per process"
        )
    return _PROCESS_KEY


def subject_hash(subject: str, settings: Settings | None = None) -> bytes:
    """HMAC-SHA256 of a sign-in ID under the deleted-subject key (32 bytes)."""
    key = kdf(root_key(settings), DELETED_SUBJECT_LABEL, b"")
    return hmac.new(key, subject.encode(), hashlib.sha256).digest()
