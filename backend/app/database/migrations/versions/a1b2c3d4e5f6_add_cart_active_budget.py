"""add nullable active_budget to carts

Revision ID: a1b2c3d4e5f6
Revises: cdb6de805608
Create Date: 2026-12-25 15:26:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "cdb6de805608"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("carts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("active_budget", sa.Integer(), nullable=True))
        batch_op.create_check_constraint(
            "ck_carts_active_budget_positive",
            "active_budget IS NULL OR active_budget > 0",
        )


def downgrade() -> None:
    with op.batch_alter_table("carts", schema=None) as batch_op:
        batch_op.drop_constraint("ck_carts_active_budget_positive", type_="check")
        batch_op.drop_column("active_budget")
