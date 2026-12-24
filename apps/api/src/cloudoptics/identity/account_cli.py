"""Staff steps for account deletion (docs/11g RB-14), run in the worker's console.

``python -m cloudoptics.identity.account_cli erase <user-id>``: erase the account of a person
who cannot sign in, at their verified request, once they belong to no workspace.

``python -m cloudoptics.identity.account_cli sign-in-removed <outbox-id>``: after removing the
person's sign-in in the provider's console by hand (the outbox row is marked ``owner_step``),
record that it is done.

Prints ids and outcomes only, never a sign-in ID, email or exception message.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from sqlalchemy.exc import DBAPIError

from cloudoptics.identity import account


async def _run(command: str, target: uuid.UUID) -> tuple[int, str]:
    if command == "erase":
        try:
            outbox = await account.erase_on_request(target)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55000":
                return 1, f"{target}: still belongs to a workspace; remove the memberships first"
            raise
        if outbox is None:
            return 1, f"{target}: no live account with this id"
        return 0, f"{target}: erased; sign-in deletion queued as outbox row {outbox}"
    user = await account.confirm_sign_in_removed(target)
    if user is None:
        return 1, f"{target}: no pending outbox row with this id"
    return 0, f"{target}: sign-in removal recorded for account {user}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudoptics.identity.account_cli")
    parser.add_argument("command", choices=["erase", "sign-in-removed"])
    parser.add_argument("id", type=uuid.UUID, help="the user id (erase) or outbox row id")
    args = parser.parse_args(argv)
    code, message = asyncio.run(_run(args.command, args.id))
    print(message, file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
