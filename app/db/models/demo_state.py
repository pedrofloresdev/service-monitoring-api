from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

DEMO_STATE_ID = 1


class DemoState(Base):
    """Spec 003c: the one row holding the last completed reset slot (RNF-2)."""

    __tablename__ = "demo_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_demo_state_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_completed_slot: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
