"""add demo state

Spec 003c RNF-2: a one-row table holding the last completed demo reset slot, as a
timezone-aware UTC instant. Additive; no data is inserted (the first reset creates the row).
Approved in the 003c plan (2026-11-28).

Revision ID: a9574b57afaf
Revises: 30fbc6a1211a
Create Date: 2026-11-28 13:11:12.626298

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9574b57afaf"
down_revision: Union[str, Sequence[str], None] = "30fbc6a1211a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "demo_state",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("last_completed_slot", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_demo_state_single_row"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("demo_state")
