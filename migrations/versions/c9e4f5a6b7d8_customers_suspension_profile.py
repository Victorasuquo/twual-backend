"""Customers: account suspension, uploaded profile photo and bio.

Revision ID: c9e4f5a6b7d8
Revises: b8d2f3e4a5c6
"""

import sqlalchemy as sa
from alembic import op

revision = "c9e4f5a6b7d8"
down_revision = "b8d2f3e4a5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("avatar_key", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("bio", sa.String(length=300), nullable=True))
        batch.add_column(sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("suspended_reason", sa.String(length=500), nullable=True))
        batch.create_index("ix_users_suspended_at", ["suspended_at"])


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_index("ix_users_suspended_at")
        batch.drop_column("suspended_reason")
        batch.drop_column("suspended_at")
        batch.drop_column("bio")
        batch.drop_column("avatar_key")
