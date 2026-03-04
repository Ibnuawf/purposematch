"""Initial schema — creates every table from the declarative metadata.

Revision ID: 0001
Revises:
Create Date: 2026-07-25
"""
from alembic import op

from app.db.base import Base
from app.db import models  # noqa: F401 — populate metadata

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
