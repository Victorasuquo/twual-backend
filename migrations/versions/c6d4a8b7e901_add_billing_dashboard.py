"""add runner billing tables and subscription lifecycle fields"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c6d4a8b7e901"
down_revision: str | None = "b42f27c1d9a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_STORE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.add_column("subscriptions", sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("subscriptions", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("subscriptions", sa.Column("last_payment_status", sa.String(length=40), nullable=True))
    op.add_column("subscriptions", sa.Column("provider_subscription_token", sa.String(length=180), nullable=True))
    # SQLite cannot add a column with a non-constant default. The ORM supplies
    # the timestamp for new/updated rows, while Postgres receives the same
    # nullable-compatible column during deploy.
    op.add_column("subscriptions", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "billing_plans",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("code", sa.String(length=120), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("price_minor", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="NGN"),
        sa.Column("interval", sa.String(length=40), nullable=False, server_default="monthly"),
        sa.Column("paystack_plan_code", sa.String(length=120), nullable=True),
        sa.Column("features", JSON_STORE, nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
    )
    op.create_index("ix_billing_plans_code", "billing_plans", ["code"], unique=True)
    op.create_index("ix_billing_plans_active", "billing_plans", ["active"])

    op.create_table(
        "billing_checkout_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("plan_code", sa.String(length=120), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False, server_default="paystack"),
        sa.Column("reference", sa.String(length=180), nullable=False),
        sa.Column("authorization_url", sa.String(length=800), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="NGN"),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="pending"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_response", JSON_STORE, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference"),
    )
    op.create_index("ix_billing_checkout_sessions_user_id", "billing_checkout_sessions", ["user_id"])
    op.create_index("ix_billing_checkout_sessions_plan_code", "billing_checkout_sessions", ["plan_code"])
    op.create_index("ix_billing_checkout_sessions_reference", "billing_checkout_sessions", ["reference"], unique=True)
    op.create_index("ix_billing_checkout_sessions_status", "billing_checkout_sessions", ["status"])

    op.create_table(
        "billing_payments",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("checkout_session_id", sa.String(length=36), nullable=True),
        sa.Column("subscription_id", sa.String(length=36), nullable=True),
        sa.Column("provider", sa.String(length=40), nullable=False, server_default="paystack"),
        sa.Column("reference", sa.String(length=180), nullable=False),
        sa.Column("provider_transaction_id", sa.String(length=180), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="NGN"),
        sa.Column("channel", sa.String(length=80), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="pending"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_payload", JSON_STORE, nullable=False),
        sa.Column("receipt_url", sa.String(length=800), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["checkout_session_id"], ["billing_checkout_sessions.id"]),
        sa.ForeignKeyConstraint(["subscription_id"], ["subscriptions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference"),
    )
    op.create_index("ix_billing_payments_user_id", "billing_payments", ["user_id"])
    op.create_index("ix_billing_payments_checkout_session_id", "billing_payments", ["checkout_session_id"])
    op.create_index("ix_billing_payments_subscription_id", "billing_payments", ["subscription_id"])
    op.create_index("ix_billing_payments_reference", "billing_payments", ["reference"], unique=True)
    op.create_index("ix_billing_payments_status", "billing_payments", ["status"])

    op.bulk_insert(sa.table("billing_plans", sa.column("id", sa.String()), sa.column("code", sa.String()), sa.column("display_name", sa.String()), sa.column("price_minor", sa.Integer()), sa.column("currency", sa.String()), sa.column("interval", sa.String()), sa.column("features", JSON_STORE), sa.column("active", sa.Boolean())), [
        {"id": "plan_free", "code": "twual_free", "display_name": "Twual Free", "price_minor": 0, "currency": "NGN", "interval": "monthly", "features": ["Personalised Line", "Free opportunity discovery", "Locker"], "active": True},
        {"id": "plan_plus", "code": "twual_plus", "display_name": "Twual Plus", "price_minor": 99900, "currency": "NGN", "interval": "monthly", "features": ["Everything in Free", "Additional Locker capacity", "Deadline reminders", "Advanced alerts", "Application planning tools"], "active": True},
    ])


def downgrade() -> None:
    op.drop_index("ix_billing_payments_status", table_name="billing_payments")
    op.drop_index("ix_billing_payments_reference", table_name="billing_payments")
    op.drop_index("ix_billing_payments_subscription_id", table_name="billing_payments")
    op.drop_index("ix_billing_payments_checkout_session_id", table_name="billing_payments")
    op.drop_index("ix_billing_payments_user_id", table_name="billing_payments")
    op.drop_table("billing_payments")
    op.drop_index("ix_billing_checkout_sessions_status", table_name="billing_checkout_sessions")
    op.drop_index("ix_billing_checkout_sessions_reference", table_name="billing_checkout_sessions")
    op.drop_index("ix_billing_checkout_sessions_plan_code", table_name="billing_checkout_sessions")
    op.drop_index("ix_billing_checkout_sessions_user_id", table_name="billing_checkout_sessions")
    op.drop_table("billing_checkout_sessions")
    op.drop_index("ix_billing_plans_active", table_name="billing_plans")
    op.drop_index("ix_billing_plans_code", table_name="billing_plans")
    op.drop_table("billing_plans")
    op.drop_column("subscriptions", "updated_at")
    op.drop_column("subscriptions", "last_payment_status")
    op.drop_column("subscriptions", "cancelled_at")
    op.drop_column("subscriptions", "cancel_at_period_end")
    op.drop_column("subscriptions", "provider_subscription_token")
