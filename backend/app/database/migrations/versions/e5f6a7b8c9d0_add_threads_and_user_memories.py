"""add thread metadata columns to conversations and create user_memories table

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-27 00:35:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("title", sa.String(length=80), nullable=False, server_default="New chat")
        )
        batch_op.add_column(
            sa.Column("title_is_custom", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column(
                "memory_scope",
                sa.String(length=20),
                nullable=False,
                server_default="all_chats",
            )
        )
        batch_op.create_check_constraint(
            "ck_conversations_memory_scope",
            "memory_scope IN ('all_chats', 'thread_only')",
        )

    op.create_table(
        "user_memories",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("category", sa.String(length=48), nullable=False),
        sa.Column("memory_key", sa.String(length=120), nullable=False),
        sa.Column("memory_value", sa.String(length=280), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False, server_default="chat"),
        sa.Column("source_conversation_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "source IN ('chat', 'order', 'manual')",
            name="ck_user_memories_source",
        ),
        sa.ForeignKeyConstraint(["source_conversation_id"], ["conversations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "category", "memory_key", name="uq_user_memories_user_cat_key"),
    )
    op.create_index(op.f("ix_user_memories_category"), "user_memories", ["category"], unique=False)
    op.create_index(op.f("ix_user_memories_user_id"), "user_memories", ["user_id"], unique=False)
    op.create_index("ix_user_memories_user_updated", "user_memories", ["user_id", "updated_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_user_memories_user_updated", table_name="user_memories")
    op.drop_index(op.f("ix_user_memories_user_id"), table_name="user_memories")
    op.drop_index(op.f("ix_user_memories_category"), table_name="user_memories")
    op.drop_table("user_memories")

    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_constraint("ck_conversations_memory_scope", type_="check")
        batch_op.drop_column("memory_scope")
        batch_op.drop_column("title_is_custom")
        batch_op.drop_column("title")
