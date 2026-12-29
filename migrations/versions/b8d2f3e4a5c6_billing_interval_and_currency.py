"""Billing: record the interval (month/year) and currency on checkout sessions and subscriptions.

Twual Pro is sold monthly or yearly, in NGN or USD. Existing rows keep NULL, which readers treat
as a monthly NGN price (the only price that existed before this revision).

Revision ID: b8d2f3e4a5c6
Revises: a7c1e2d3f4b5
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d2f3e4a5c6"
down_revision: str | None = "a7c1e2d3f4b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("billing_checkout_sessions") as batch:
        batch.add_column(sa.Column("billing_interval", sa.String(length=16), nullable=True))
    with op.batch_alter_table("subscriptions") as batch:
        batch.add_column(sa.Column("billing_interval", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("currency", sa.String(length=8), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("subscriptions") as batch:
        batch.drop_column("currency")
        batch.drop_column("billing_interval")
    with op.batch_alter_table("billing_checkout_sessions") as batch:
        batch.drop_column("billing_interval")
