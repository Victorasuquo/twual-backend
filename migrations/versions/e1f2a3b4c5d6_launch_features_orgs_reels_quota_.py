"""launch features: orgs, reels, quota, sharing, collections, oauth

Revision ID: e1f2a3b4c5d6
Revises: d7e8f9a0b123
"""

import re
import secrets
import string
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

JSON_STORE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

revision: str = "e1f2a3b4c5d6"
down_revision: str | None = "d7e8f9a0b123"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _code() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def _slug(name: str, used: set[str]) -> str:
    base = (
        re.sub(r"[^a-z0-9]+", "-", (name or "organisation").lower()).strip("-")[:100]
        or "organisation"
    )
    slug, n = base, 2
    while slug in used:
        slug, n = f"{base}-{n}", n + 1
    used.add(slug)
    return slug


def _dedupe(table: str) -> None:
    """Keep the earliest row per (user_id, opportunity_id) before adding the unique constraint."""
    op.execute(
        f"DELETE FROM {table} WHERE id IN ("
        f"SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id, opportunity_id "
        f"ORDER BY created_at, id) AS rn FROM {table}) ranked WHERE rn > 1)"
    )


def upgrade() -> None:
    op.create_table(
        "site_metric_lines",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.String(length=400), nullable=False),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_site_metric_lines_position"), "site_metric_lines", ["position"], unique=False
    )
    op.create_table(
        "collections",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("title", sa.String(length=180), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("published", sa.Boolean(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_collections_kind"), "collections", ["kind"], unique=False)
    op.create_index(op.f("ix_collections_slug"), "collections", ["slug"], unique=True)
    op.create_table(
        "oauth_states",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("nonce", sa.String(length=128), nullable=False),
        sa.Column("redirect_to", sa.String(length=500), nullable=True),
        sa.Column("exchange_code_hash", sa.String(length=64), nullable=True),
        sa.Column("user_id", sa.String(length=36), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("exchange_code_hash"),
    )
    op.create_index(op.f("ix_oauth_states_state_hash"), "oauth_states", ["state_hash"], unique=True)
    op.create_table(
        "share_links",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("code", sa.String(length=16), nullable=False),
        sa.Column("target_type", sa.String(length=20), nullable=False),
        sa.Column("target_id", sa.String(length=36), nullable=False),
        sa.Column("sharer_user_id", sa.String(length=36), nullable=True),
        sa.Column("channel", sa.String(length=40), nullable=True),
        sa.Column("open_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["sharer_user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_share_links_code"), "share_links", ["code"], unique=True)
    op.create_index(
        op.f("ix_share_links_sharer_user_id"), "share_links", ["sharer_user_id"], unique=False
    )
    op.create_index(op.f("ix_share_links_target_id"), "share_links", ["target_id"], unique=False)
    op.create_table(
        "collection_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("collection_id", sa.String(length=36), nullable=False),
        sa.Column("opportunity_id", sa.String(length=36), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["collection_id"],
            ["collections.id"],
        ),
        sa.ForeignKeyConstraint(
            ["opportunity_id"],
            ["opportunities.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("collection_id", "opportunity_id", name="uq_collection_opportunity"),
    )
    op.create_index(
        op.f("ix_collection_items_collection_id"),
        "collection_items",
        ["collection_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_collection_items_opportunity_id"),
        "collection_items",
        ["opportunity_id"],
        unique=False,
    )
    op.create_table(
        "opportunity_views",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("opportunity_id", sa.String(length=36), nullable=False),
        sa.Column("view_date", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["opportunity_id"],
            ["opportunities.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "opportunity_id", "view_date", name="uq_view_user_opp_day"),
    )
    op.create_index(
        op.f("ix_opportunity_views_opportunity_id"),
        "opportunity_views",
        ["opportunity_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_opportunity_views_user_id"), "opportunity_views", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_opportunity_views_view_date"), "opportunity_views", ["view_date"], unique=False
    )
    op.create_table(
        "reels",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("organisation_id", sa.String(length=36), nullable=True),
        sa.Column("opportunity_id", sa.String(length=36), nullable=True),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("provider_video_id", sa.String(length=64), nullable=False),
        sa.Column("source_url", sa.String(length=800), nullable=False),
        sa.Column("thumbnail_url", sa.String(length=800), nullable=True),
        sa.Column("orientation", sa.String(length=20), nullable=False),
        sa.Column("title", sa.String(length=240), nullable=False),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column("tags", JSON_STORE, nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("share_code", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.String(length=36), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
        ),
        sa.ForeignKeyConstraint(
            ["opportunity_id"],
            ["opportunities.id"],
        ),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_reels_opportunity_id"), "reels", ["opportunity_id"], unique=False)
    op.create_index(op.f("ix_reels_organisation_id"), "reels", ["organisation_id"], unique=False)
    op.create_index(op.f("ix_reels_published_at"), "reels", ["published_at"], unique=False)
    op.create_index(op.f("ix_reels_share_code"), "reels", ["share_code"], unique=True)
    op.create_index(op.f("ix_reels_status"), "reels", ["status"], unique=False)
    op.create_table(
        "move_steps",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("move_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("opportunity_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=40), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["move_id"],
            ["moves.id"],
        ),
        sa.ForeignKeyConstraint(
            ["opportunity_id"],
            ["opportunities.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_move_steps_move_id"), "move_steps", ["move_id"], unique=False)
    op.create_index(
        op.f("ix_move_steps_opportunity_id"), "move_steps", ["opportunity_id"], unique=False
    )
    op.create_index(op.f("ix_move_steps_user_id"), "move_steps", ["user_id"], unique=False)
    op.create_table(
        "watch_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("reel_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=True),
        sa.Column("anon_id", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "last_heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seconds_watched", sa.Float(), nullable=False),
        sa.Column("max_position", sa.Float(), nullable=False),
        sa.Column("duration", sa.Float(), nullable=True),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.Column("orientation", sa.String(length=20), nullable=True),
        sa.Column("device", sa.String(length=120), nullable=True),
        sa.ForeignKeyConstraint(
            ["reel_id"],
            ["reels.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_watch_sessions_anon_id"), "watch_sessions", ["anon_id"], unique=False)
    op.create_index(
        op.f("ix_watch_sessions_last_heartbeat_at"),
        "watch_sessions",
        ["last_heartbeat_at"],
        unique=False,
    )
    op.create_index(op.f("ix_watch_sessions_reel_id"), "watch_sessions", ["reel_id"], unique=False)
    op.create_index(op.f("ix_watch_sessions_user_id"), "watch_sessions", ["user_id"], unique=False)
    _dedupe("locks")
    _dedupe("moves")
    with op.batch_alter_table("locks") as batch:
        batch.create_unique_constraint("uq_lock_user_opportunity", ["user_id", "opportunity_id"])
    with op.batch_alter_table("moves") as batch:
        batch.create_unique_constraint("uq_move_user_opportunity", ["user_id", "opportunity_id"])

    # share_code is added nullable, backfilled, then made NOT NULL + unique.
    with op.batch_alter_table("opportunities") as batch:
        batch.add_column(sa.Column("share_code", sa.String(length=16), nullable=True))
        batch.add_column(
            sa.Column("sponsored", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.add_column(sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    bind = op.get_bind()
    opportunities = sa.table(
        "opportunities", sa.column("id", sa.String), sa.column("share_code", sa.String)
    )
    for (opportunity_id,) in bind.execute(sa.select(opportunities.c.id)).all():
        bind.execute(
            opportunities.update()
            .where(opportunities.c.id == opportunity_id)
            .values(share_code=_code())
        )
    with op.batch_alter_table("opportunities") as batch:
        batch.alter_column("share_code", existing_type=sa.String(length=16), nullable=False)
        batch.create_index("ix_opportunities_share_code", ["share_code"], unique=True)

    with op.batch_alter_table("organisations") as batch:
        batch.add_column(sa.Column("slug", sa.String(length=120), nullable=True))
        batch.add_column(sa.Column("description", sa.Text(), nullable=True))
        batch.add_column(sa.Column("country", sa.String(length=120), nullable=True))
        batch.add_column(sa.Column("contact_email", sa.String(length=320), nullable=True))
        batch.add_column(
            sa.Column("socials", JSON_STORE, server_default=sa.text("'{}'"), nullable=False)
        )
        batch.add_column(sa.Column("logo_key", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("banner_key", sa.String(length=500), nullable=True))
        batch.add_column(
            sa.Column("status", sa.String(length=40), server_default="pending", nullable=False)
        )
        batch.add_column(sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("verified_by", sa.String(length=36), nullable=True))
        batch.add_column(
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            )
        )
        batch.create_unique_constraint("uq_organisations_slug", ["slug"])
        batch.create_foreign_key(
            "fk_organisations_verified_by_users", "users", ["verified_by"], ["id"]
        )
    organisations = sa.table(
        "organisations",
        sa.column("id", sa.String),
        sa.column("name", sa.String),
        sa.column("slug", sa.String),
        sa.column("status", sa.String),
        sa.column("verified", sa.Boolean),
    )
    used: set[str] = set()
    for org_id, name, verified in bind.execute(
        sa.select(organisations.c.id, organisations.c.name, organisations.c.verified)
    ).all():
        slug = _slug(name, used)
        bind.execute(
            organisations.update()
            .where(organisations.c.id == org_id)
            .values(slug=slug, status="active" if verified else "pending")
        )

    subscriptions = sa.table("subscriptions", sa.column("updated_at", sa.DateTime(timezone=True)))
    bind.execute(
        subscriptions.update()
        .where(subscriptions.c.updated_at.is_(None))
        .values(updated_at=sa.func.now())
    )
    with op.batch_alter_table("subscriptions") as batch:
        batch.alter_column("updated_at", existing_type=sa.DateTime(timezone=True), nullable=False)

    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("token_version", sa.Integer(), server_default="0", nullable=False)
        )
        batch.add_column(sa.Column("google_sub", sa.String(length=255), nullable=True))
        batch.add_column(sa.Column("avatar_url", sa.String(length=800), nullable=True))
        batch.add_column(sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(
            sa.Column("privacy_accepted_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_unique_constraint("uq_users_google_sub", ["google_sub"])


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_constraint("uq_users_google_sub", type_="unique")
        for column in (
            "deleted_at",
            "privacy_accepted_at",
            "terms_accepted_at",
            "avatar_url",
            "google_sub",
            "token_version",
        ):
            batch.drop_column(column)
    with op.batch_alter_table("subscriptions") as batch:
        batch.alter_column("updated_at", existing_type=sa.DateTime(timezone=True), nullable=True)
    with op.batch_alter_table("organisations") as batch:
        batch.drop_constraint("fk_organisations_verified_by_users", type_="foreignkey")
        batch.drop_constraint("uq_organisations_slug", type_="unique")
        for column in (
            "created_at",
            "verified_by",
            "verified_at",
            "status",
            "banner_key",
            "logo_key",
            "socials",
            "contact_email",
            "country",
            "description",
            "slug",
        ):
            batch.drop_column(column)
    with op.batch_alter_table("opportunities") as batch:
        batch.drop_index("ix_opportunities_share_code")
        for column in ("published_at", "sponsored", "share_code"):
            batch.drop_column(column)
    with op.batch_alter_table("moves") as batch:
        batch.drop_constraint("uq_move_user_opportunity", type_="unique")
    with op.batch_alter_table("locks") as batch:
        batch.drop_constraint("uq_lock_user_opportunity", type_="unique")
    op.drop_index(op.f("ix_watch_sessions_user_id"), table_name="watch_sessions")
    op.drop_index(op.f("ix_watch_sessions_reel_id"), table_name="watch_sessions")
    op.drop_index(op.f("ix_watch_sessions_last_heartbeat_at"), table_name="watch_sessions")
    op.drop_index(op.f("ix_watch_sessions_anon_id"), table_name="watch_sessions")
    op.drop_table("watch_sessions")
    op.drop_index(op.f("ix_move_steps_user_id"), table_name="move_steps")
    op.drop_index(op.f("ix_move_steps_opportunity_id"), table_name="move_steps")
    op.drop_index(op.f("ix_move_steps_move_id"), table_name="move_steps")
    op.drop_table("move_steps")
    op.drop_index(op.f("ix_reels_status"), table_name="reels")
    op.drop_index(op.f("ix_reels_share_code"), table_name="reels")
    op.drop_index(op.f("ix_reels_published_at"), table_name="reels")
    op.drop_index(op.f("ix_reels_organisation_id"), table_name="reels")
    op.drop_index(op.f("ix_reels_opportunity_id"), table_name="reels")
    op.drop_table("reels")
    op.drop_index(op.f("ix_opportunity_views_view_date"), table_name="opportunity_views")
    op.drop_index(op.f("ix_opportunity_views_user_id"), table_name="opportunity_views")
    op.drop_index(op.f("ix_opportunity_views_opportunity_id"), table_name="opportunity_views")
    op.drop_table("opportunity_views")
    op.drop_index(op.f("ix_collection_items_opportunity_id"), table_name="collection_items")
    op.drop_index(op.f("ix_collection_items_collection_id"), table_name="collection_items")
    op.drop_table("collection_items")
    op.drop_index(op.f("ix_share_links_target_id"), table_name="share_links")
    op.drop_index(op.f("ix_share_links_sharer_user_id"), table_name="share_links")
    op.drop_index(op.f("ix_share_links_code"), table_name="share_links")
    op.drop_table("share_links")
    op.drop_index(op.f("ix_oauth_states_state_hash"), table_name="oauth_states")
    op.drop_table("oauth_states")
    op.drop_index(op.f("ix_collections_slug"), table_name="collections")
    op.drop_index(op.f("ix_collections_kind"), table_name="collections")
    op.drop_table("collections")
    op.drop_index(op.f("ix_site_metric_lines_position"), table_name="site_metric_lines")
    op.drop_table("site_metric_lines")
