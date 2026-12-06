"""quarter_metrics: DM block of the quarter results

Revision ID: 0021
Revises: 0020

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quarter_metrics",
        sa.Column("quarter", sa.String(16), primary_key=True),
        sa.Column("report_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("plan_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("plan_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("quarter_metrics")
