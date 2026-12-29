"""Postgres drift: drop duplicate billing unique constraints; sheet-sync JSON columns to JSONB.

The billing tables were created with both a UNIQUE constraint and a unique index on the same
column; the unique index (which the models declare) keeps enforcing uniqueness. The sheet-sync
rows were created as JSON while the model uses JSONB on Postgres. SQLite has no drift here.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f2a3b4c5d6e7"
down_revision: str | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DUPLICATE_UNIQUES = (
    ("billing_plans", "billing_plans_code_key", "code"),
    ("billing_checkout_sessions", "billing_checkout_sessions_reference_key", "reference"),
    ("billing_payments", "billing_payments_reference_key", "reference"),
)
SHEET_JSON_COLUMNS = ("raw_data", "normalized_data", "validation_errors", "warnings")


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgres():
        return
    for table, name, _ in DUPLICATE_UNIQUES:
        op.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{name}"')
    for column in SHEET_JSON_COLUMNS:
        op.alter_column(
            "sheet_sync_rows", column, type_=postgresql.JSONB(), existing_type=sa.JSON(),
            postgresql_using=f"{column}::jsonb",
        )


def downgrade() -> None:
    if not _is_postgres():
        return
    for column in SHEET_JSON_COLUMNS:
        op.alter_column(
            "sheet_sync_rows", column, type_=sa.JSON(), existing_type=postgresql.JSONB(),
            postgresql_using=f"{column}::json",
        )
    for table, name, column in DUPLICATE_UNIQUES:
        op.create_unique_constraint(name, table, [column])
