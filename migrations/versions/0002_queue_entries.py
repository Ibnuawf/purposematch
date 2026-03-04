"""Durable backup of the matching queue.

The queue lives in Redis, which on single-process deployments is in-process
fakeredis — so a restart discarded everyone who was waiting. This table lets the
queue be rebuilt on startup.

Revision ID: 0002
Revises: 0001
Create Date: 2026-07-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "queue_entries",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("category_slug", sa.String(length=64), nullable=False),
        sa.Column("joined_at", sa.Float(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index(
        "ix_queue_entries_category_slug", "queue_entries", ["category_slug"]
    )


def downgrade() -> None:
    op.drop_index("ix_queue_entries_category_slug", table_name="queue_entries")
    op.drop_table("queue_entries")
