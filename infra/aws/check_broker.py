"""Check the broker credentials bootstrap.py just made, before the app gets them (ADR-036).

Production setup runs this between ``bootstrap.py`` and the App Platform deploy, with the
same settings the API will read (``CLOUDOPTICS_*`` from bootstrap's outputs; for the IAM-user
fallback, the user's key as ``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY``). It builds the
app's own ``SessionFactory`` (Roles Anywhere or the default chain, then AssumeRole into the
broker role) and checks that:

1. the session is the broker role of THIS environment
   (``cloudoptics.platform.settings.BROKER_ROLE_NAMES``): the role customers' stacks trust;
2. with ``CLOUDOPTICS_KMS_KEY_ID`` set, the broker can make and open a data key with a tenant
   in the encryption context, as the key policy demands (``connectors/crypto.py``).

A new IAM key or trust policy takes a few seconds to reach every AWS endpoint, so each check
is retried for about a minute. Prints the role's name and pass/fail only: the Actions log
is public, so no ARN, account ID or credential is printed.

    DEPLOY_ENVIRONMENT=production uv run python infra/aws/check_broker.py
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

from cloudoptics.connectors.aws import SessionFactory
from cloudoptics.connectors.crypto import encryption_context
from cloudoptics.platform.settings import BROKER_ROLE_NAMES

REGION = "eu-west-2"
ATTEMPTS = 12
DELAY_S = 5.0
# A tenant ID that no workspace has: the key policy only needs one to be present.
PROBE_TENANT = uuid.UUID(int=0)


def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def session_factory() -> SessionFactory:
    """The same construction as ``connectors.service.get_session_factory``."""
    role_arn = env("CLOUDOPTICS_AWS_BROKER_ROLE_ARN")
    if not role_arn:
        sys.exit("CLOUDOPTICS_AWS_BROKER_ROLE_ARN is not set (run bootstrap.py first)")
    credentials = None
    if env("CLOUDOPTICS_BROKER_CREDENTIALS") == "roles_anywhere":
        from cloudoptics.connectors.rolesanywhere import RolesAnywhereCredentials

        credentials = RolesAnywhereCredentials(
            certificate=env("CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE"),
            private_key=env("CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY"),
            trust_anchor_arn=env("CLOUDOPTICS_ROLES_ANYWHERE_TRUST_ANCHOR_ARN"),
            profile_arn=env("CLOUDOPTICS_ROLES_ANYWHERE_PROFILE_ARN"),
            role_arn=env("CLOUDOPTICS_ROLES_ANYWHERE_ROLE_ARN"),
        )
    return SessionFactory(broker_role_arn=role_arn, credentials=credentials)


def retried(what: str, call: Callable[[], Any], sleep: Callable[[float], None]) -> Any:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return call()
        except Exception as exc:  # AWS errors while a new key or policy propagates
            if attempt == ATTEMPTS:
                sys.exit(f"broker check failed: {what}: {type(exc).__name__}")
            sleep(DELAY_S)
    return None


def assumed_role_name(arn: str) -> str:
    """``arn:aws:sts::<account>:assumed-role/<role>/<session>`` -> ``<role>``."""
    resource = arn.split(":", 5)[-1]
    kind, _, rest = resource.partition("/")
    return rest.split("/", 1)[0] if kind == "assumed-role" else ""


def check(
    environment: str,
    factory: SessionFactory,
    kms_key_id: str,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    expected = BROKER_ROLE_NAMES[environment]

    def whoami() -> str:
        sts = factory.broker_session().client("sts", region_name=REGION)
        return str(sts.get_caller_identity()["Arn"])

    role = assumed_role_name(retried("becoming the broker role", whoami, sleep))
    if role != expected:
        sys.exit(f"broker check failed: the credentials became {role or 'no role'}, not {expected}")
    passed = [f"the credentials become {expected}"]
    if kms_key_id:

        def data_key() -> None:
            kms = factory.broker_client("kms", REGION)
            context = encryption_context(PROBE_TENANT)
            made = kms.generate_data_key(
                KeyId=kms_key_id, KeySpec="AES_256", EncryptionContext=context
            )
            opened = kms.decrypt(CiphertextBlob=made["CiphertextBlob"], EncryptionContext=context)
            if opened["Plaintext"] != made["Plaintext"]:
                raise ValueError("data key round trip differs")

        retried("making and opening a KMS data key", data_key, sleep)
        passed.append("the broker makes and opens a tenant data key with the secrets key")
    return passed


def main() -> int:
    environment = env("DEPLOY_ENVIRONMENT") or "staging"
    if environment not in BROKER_ROLE_NAMES:
        sys.exit(f"DEPLOY_ENVIRONMENT must be one of {sorted(BROKER_ROLE_NAMES)}")
    for line in check(environment, session_factory(), env("CLOUDOPTICS_KMS_KEY_ID")):
        print(f"broker check passed: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
