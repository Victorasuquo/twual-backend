"""add public Google Sheet sync workflow

Revision ID: d7e8f9a0b123
Revises: c6d4a8b7e901
"""

from alembic import op
import sqlalchemy as sa


revision = "d7e8f9a0b123"
down_revision = "c6d4a8b7e901"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON()
    op.create_table(
        "sheet_sync_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("spreadsheet_id", sa.String(length=180), nullable=False),
        sa.Column("source_url", sa.String(length=800), nullable=False),
        sa.Column("sheet_name", sa.String(length=120), nullable=False),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="running"),
        sa.Column("total_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidate_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rejected_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duplicate_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("warning_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(length=36), sa.ForeignKey("users.id"), nullable=True),
    )
    op.create_index("ix_sheet_sync_runs_spreadsheet_id", "sheet_sync_runs", ["spreadsheet_id"])
    op.create_index("ix_sheet_sync_runs_status", "sheet_sync_runs", ["status"])
    op.create_index("ix_sheet_sync_runs_created_by", "sheet_sync_runs", ["created_by"])
    op.create_table(
        "sheet_sync_rows",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("run_id", sa.String(length=36), sa.ForeignKey("sheet_sync_runs.id"), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("sheet_record_id", sa.String(length=180), nullable=True),
        sa.Column("dedupe_key", sa.String(length=300), nullable=False),
        sa.Column("content_hash", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=240), nullable=False, server_default=""),
        sa.Column("provider", sa.String(length=240), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="pending_review"),
        sa.Column("candidate_id", sa.String(length=36), nullable=True),
        sa.Column("image_url", sa.String(length=800), nullable=True),
        sa.Column("raw_data", json_type, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("normalized_data", json_type, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("validation_errors", json_type, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("warnings", json_type, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("run_id", "row_number", name="uq_sheet_sync_run_row"),
    )
    for index, columns in (
        ("ix_sheet_sync_rows_run_id", ["run_id"]),
        ("ix_sheet_sync_rows_sheet_record_id", ["sheet_record_id"]),
        ("ix_sheet_sync_rows_dedupe_key", ["dedupe_key"]),
        ("ix_sheet_sync_rows_content_hash", ["content_hash"]),
        ("ix_sheet_sync_rows_candidate_id", ["candidate_id"]),
        ("ix_sheet_sync_rows_status", ["status"]),
    ):
        op.create_index(index, "sheet_sync_rows", columns)


def downgrade() -> None:
    for index in ("ix_sheet_sync_rows_status", "ix_sheet_sync_rows_candidate_id", "ix_sheet_sync_rows_content_hash", "ix_sheet_sync_rows_dedupe_key", "ix_sheet_sync_rows_sheet_record_id", "ix_sheet_sync_rows_run_id"):
        op.drop_index(index, table_name="sheet_sync_rows")
    op.drop_table("sheet_sync_rows")
    for index in ("ix_sheet_sync_runs_created_by", "ix_sheet_sync_runs_status", "ix_sheet_sync_runs_spreadsheet_id"):
        op.drop_index(index, table_name="sheet_sync_runs")
    op.drop_table("sheet_sync_runs")
