"""sprint_metrics: unplanned findings + computation version

Revision ID: 0019
Revises: 0018

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sprint_metrics") as batch:
        batch.add_column(
            sa.Column("unplanned_json", sa.JSON(), nullable=False, server_default="[]"),
        )
        batch.add_column(
            sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    with op.batch_alter_table("sprint_metrics") as batch:
        batch.drop_column("version")
        batch.drop_column("unplanned_json")
