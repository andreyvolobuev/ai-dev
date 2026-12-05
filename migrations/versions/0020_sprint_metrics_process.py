"""sprint_metrics: process health snapshot per sprint

Revision ID: 0020
Revises: 0019

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sprint_metrics") as batch:
        batch.add_column(
            sa.Column("process_json", sa.JSON(), nullable=False, server_default="{}"),
        )


def downgrade() -> None:
    with op.batch_alter_table("sprint_metrics") as batch:
        batch.drop_column("process_json")
