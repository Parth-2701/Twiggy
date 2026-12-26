"""add unique constraint on order_status_events (order_id, new_status)

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-26 00:45:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Deduplicate any pre-existing duplicate (order_id, new_status) rows before
    # adding the unique constraint (keep the earliest event per pair).
    conn = op.get_bind()
    events_tbl = sa.table(
        "order_status_events",
        sa.column("id", sa.String),
        sa.column("order_id", sa.String),
        sa.column("new_status", sa.String),
        sa.column("created_at", sa.DateTime),
    )
    rows = conn.execute(
        sa.select(events_tbl.c.id, events_tbl.c.order_id, events_tbl.c.new_status).order_by(
            events_tbl.c.order_id.asc(),
            events_tbl.c.new_status.asc(),
            events_tbl.c.created_at.asc(),
            events_tbl.c.id.asc(),
        )
    ).all()
    seen: set[tuple[str, str]] = set()
    dup_ids: list[str] = []
    for row_id, order_id, new_status in rows:
        key = (order_id, new_status)
        if key in seen:
            dup_ids.append(row_id)
        else:
            seen.add(key)
    for idx in range(0, len(dup_ids), 500):
        batch = dup_ids[idx : idx + 500]
        conn.execute(events_tbl.delete().where(events_tbl.c.id.in_(batch)))

    with op.batch_alter_table("order_status_events", schema=None) as batch_op:
        batch_op.create_unique_constraint(
            "uq_order_status_events_order_status",
            ["order_id", "new_status"],
        )


def downgrade() -> None:
    with op.batch_alter_table("order_status_events", schema=None) as batch_op:
        batch_op.drop_constraint(
            "uq_order_status_events_order_status",
            type_="unique",
        )
