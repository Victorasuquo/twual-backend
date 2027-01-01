"""subscriptions.updated_at: give the column a database default.

The launch migration made subscriptions.updated_at NOT NULL without a server default, while
the model relies on one (server_default=now()). On Postgres every new subscription row
(created at checkout) failed with a NotNullViolation, so checkout returned 500.

Revision ID: d1a2b3c4e5f6
Revises: c9e4f5a6b7d8
Create Date: 2027-01-01
"""

import sqlalchemy as sa
from alembic import op

revision = "d1a2b3c4e5f6"
down_revision = "c9e4f5a6b7d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("subscriptions") as batch:
        batch.alter_column(
            "updated_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=False,
            server_default=sa.func.now(),
        )


def downgrade() -> None:
    with op.batch_alter_table("subscriptions") as batch:
        batch.alter_column(
            "updated_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=False,
            server_default=None,
        )
