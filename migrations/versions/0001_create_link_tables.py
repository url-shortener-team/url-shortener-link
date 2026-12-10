"""Create the initial Link Service tables."""

import sqlalchemy as sa
from alembic import op

revision = "0001_create_link_tables"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = "links"


def upgrade() -> None:
    op.create_table(
        "links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False),
        sa.Column("short_code", sa.String(32, collation="C"), nullable=False),
        sa.Column("title", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("max_uses", sa.BigInteger()),
        sa.Column("use_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("password_hash", sa.Text()),
        sa.PrimaryKeyConstraint("id", name="pk_links"),
        sa.UniqueConstraint("short_code", name="uq_links_short_code"),
        sa.CheckConstraint("max_uses > 0", name="ck_links_max_uses_positive"),
        sa.CheckConstraint("use_count >= 0", name="ck_links_use_count_nonnegative"),
        schema=SCHEMA,
    )
    op.create_index("ix_links_user_id", "links", ["user_id"], schema=SCHEMA)

    op.create_table(
        "short_code_reservations",
        sa.Column("short_code", sa.String(32, collation="C"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("short_code", name="pk_short_code_reservations"),
        schema=SCHEMA,
    )

    op.create_table(
        "link_visits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("visited_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_link_visits"),
        sa.UniqueConstraint("event_id", name="uq_link_visits_event_id"),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["links.links.id"],
            name="fk_link_visits_link",
            ondelete="CASCADE",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_link_visits_link_id_visited_at",
        "link_visits",
        ["link_id", "visited_at"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("link_visits", schema=SCHEMA)
    op.drop_table("short_code_reservations", schema=SCHEMA)
    op.drop_table("links", schema=SCHEMA)
