"""Keys derived from one root secret (ADR-027 §1 and §4).

Derivation: NIST SP 800-108r1-upd1 §4.1, KDF in counter mode, HMAC-SHA256 as the PRF, one
256-bit block: ``K = HMAC(root, [1]_32 || Label || 0x00 || Context || [256]_32)``. Each use has
its own Label, so a key derived for one use says nothing about another (domain separation):

- ``RATE_LIMIT_LABEL``, Context the UTC date: the rate-limit counters' daily pseudonym key.
- ``DELETED_SUBJECT_LABEL``, empty Context: the key for the hash of an erased person's sign-in
  ID, kept on their tombstone so that a token issued before the erasure is refused.

The root, in order:

1. ``CLOUDOPTICS_RATE_LIMIT_KEY`` when set (at least 32 bytes; settings check). Production
   requires it and refuses to start without it (``Settings.require_identity_settings``):
   SP 800-108r1-upd1 §5 wants a key-derivation key used for nothing else.
2. Otherwise, outside production, ``CLOUDOPTICS_LOCAL_DATA_KEY`` (not the published
   development key). Its text is the HMAC key; its own use (AES-GCM, connectors/crypto.py)
   never meets these derived keys, but one secret then serves two purposes, so staging logs a
   warning once.
3. Otherwise, in local, test, demo and staging: a random key per process (counts are per
   instance and tombstone hashes are per process). Staging logs a warning once. Production
   never gets here.

Changing the root (setting ``CLOUDOPTICS_RATE_LIMIT_KEY`` where the data key was the root,
rotating either, or a restart with a per-process key) changes every derived key. Rate-limit
counters only restart their minute. But the hashes already on tombstones no longer match the
hash of the same sign-in ID: from then on those accounts' tokens are no longer refused, and a
token for a pending deletion would create a new account with the person's email (the
deletion itself, and the outbox row, are not affected). So change the root only when
``account_provider_outbox`` is empty and the ``sign_in_hashes`` period has passed since the
last confirmed deletion (docs/11g RB-14; ADR-027 §1).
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
_warned_data_key = False


def kdf(root: bytes, label: bytes, context: bytes) -> bytes:
    """One 256-bit block of the SP 800-108r1 counter-mode KDF with HMAC-SHA256."""
    fixed = label + b"\x00" + context + _LENGTH
    return hmac.new(root, _COUNTER + fixed, hashlib.sha256).digest()


def configured_root(settings: Settings) -> bytes | None:
    """The configured root secret, or None when there is none (in production: no
    ``CLOUDOPTICS_RATE_LIMIT_KEY``)."""
    explicit = settings.rate_limit_key.get_secret_value()
    if explicit:
        return explicit.encode()
    data_key = settings.local_data_key
    if settings.environment != "production" and data_key and data_key != DEV_DATA_KEY:
        return data_key.encode()
    return None


def root_key(settings: Settings | None = None) -> bytes:
    global _warned, _warned_data_key
    settings = settings or get_settings()
    root = configured_root(settings)
    if root is not None:
        if (
            settings.environment == "staging"
            and not settings.rate_limit_key.get_secret_value()
            and not _warned_data_key
        ):
            _warned_data_key = True
            log.warning(
                "no CLOUDOPTICS_RATE_LIMIT_KEY: pseudonym keys derive from "
                "CLOUDOPTICS_LOCAL_DATA_KEY"
            )
        return root
    if settings.environment == "production":
        # require_identity_settings refuses to start first; never a per-process key here.
        raise RuntimeError("CLOUDOPTICS_RATE_LIMIT_KEY is not set")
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
