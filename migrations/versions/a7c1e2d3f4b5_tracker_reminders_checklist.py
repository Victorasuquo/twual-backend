"""Tracker: Move reminders and checklist.

Adds `remind_at` (indexed, for the hourly reminder pass), `reminder_sent_at`, and a JSON
`checklist` of {id, label, done} items to `moves`.

Revision ID: a7c1e2d3f4b5
Revises: f2a3b4c5d6e7
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7c1e2d3f4b5"
down_revision: str | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_STORE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("moves") as batch:
        batch.add_column(sa.Column("remind_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("checklist", JSON_STORE, server_default=sa.text("'[]'"), nullable=False))
        batch.create_index("ix_moves_remind_at", ["remind_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("moves") as batch:
        batch.drop_index("ix_moves_remind_at")
        batch.drop_column("checklist")
        batch.drop_column("reminder_sent_at")
        batch.drop_column("remind_at")
