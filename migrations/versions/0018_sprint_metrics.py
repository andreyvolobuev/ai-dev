"""sprint_metrics: per-developer sprint plan/fact snapshots for Grafana

Revision ID: 0018
Revises: 0017

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sprint_metrics",
        sa.Column("sprint_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("board_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("complete_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("developers_json", sa.JSON(), nullable=False),
        sa.Column("issues_json", sa.JSON(), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sprint_metrics_state", "sprint_metrics", ["state"])


def downgrade() -> None:
    op.drop_index("ix_sprint_metrics_state", table_name="sprint_metrics")
    op.drop_table("sprint_metrics")
