"""The migrations form one line: exactly one Alembic head (no database needed).

Two branches that each add a migration on the same parent merge into two heads, and
``alembic upgrade head`` then refuses to run. This fails first, with what to do."""

from __future__ import annotations

from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import API_DIR


def test_migrations_have_exactly_one_head() -> None:
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    heads = sorted(script.get_heads())
    assert len(heads) == 1, (
        f"Alembic has {len(heads)} heads: {', '.join(heads)}. "
        "rebase and re-point down_revision to main's head"
    )
