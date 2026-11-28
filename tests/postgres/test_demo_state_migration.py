"""Spec 003c RNF-2: the demo_state migration on PostgreSQL."""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, inspect, text

from tests.postgres.conftest import AlembicRunner

pytestmark = pytest.mark.postgres

PRE_003C_REVISION = "30fbc6a1211a"


def test_demo_state_table_single_row_timestamptz_and_downgrade(
    make_database: Callable[[], str], alembic: AlembicRunner
) -> None:
    url = make_database()
    assert alembic(url, "upgrade", PRE_003C_REVISION).returncode == 0
    upgrade = alembic(url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.output

    engine = create_engine(url)
    try:
        slot = datetime(2026, 11, 29, tzinfo=UTC)
        with engine.begin() as conn:
            conn.execute(text("SET TIME ZONE 'America/Mexico_City'"))
            conn.execute(
                text("INSERT INTO demo_state (id, last_completed_slot) VALUES (1, :slot)"),
                {"slot": slot},
            )
            stored = conn.execute(text("SELECT last_completed_slot FROM demo_state")).scalar_one()
        assert stored.tzinfo is not None and stored == slot  # same instant, aware

        with pytest.raises(Exception, match="ck_demo_state_single_row"):
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO demo_state (id) VALUES (2)"))
        with pytest.raises(Exception, match="demo_state_pkey"):
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO demo_state (id) VALUES (1)"))
    finally:
        engine.dispose()

    downgrade = alembic(url, "downgrade", PRE_003C_REVISION)
    assert downgrade.returncode == 0, downgrade.output
    check = create_engine(url)
    try:
        assert "demo_state" not in inspect(check).get_table_names()
    finally:
        check.dispose()
