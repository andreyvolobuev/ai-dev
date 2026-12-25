"""merged_mr_cache: discussions and diff size of merged MRs survive a deploy

Revision ID: 0023
Revises: 0022

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "merged_mr_cache",
        sa.Column("project_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("iid", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("discussions_json", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("diff_lines", sa.Integer(), nullable=True),
        sa.Column("cached_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("merged_mr_cache")
