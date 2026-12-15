import sqlalchemy as sa
from alembic import op

revision = "0010_broadcasts"
down_revision = "0009_node_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telegram_users", sa.Column(
        "broadcast_opt_in", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.create_table(
        "broadcast_campaigns",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("segment", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("segment IN ('all','active','inactive')", name="ck_broadcast_segment"),
        sa.CheckConstraint(
            "status IN ('draft','queued','canceled','complete')", name="ck_broadcast_status",
        ),
    )
    op.create_index("ix_broadcast_actor", "broadcast_campaigns", ["actor_id", "created_at"])
    op.create_table(
        "broadcast_recipients",
        sa.Column("campaign_id", sa.Uuid(), sa.ForeignKey("broadcast_campaigns.id"),
                  primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("attempts >= 0", name="ck_broadcast_attempts"),
        sa.CheckConstraint(
            "status IN ('pending','sending','sent','failed','skipped','unknown')",
            name="ck_broadcast_recipient_status",
        ),
    )
    op.create_index("ix_broadcast_recipient_due", "broadcast_recipients",
                    ["status", "next_attempt"])
    op.create_index("ix_broadcast_recipient_user", "broadcast_recipients", ["user_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM broadcast_campaigns)"
    )).scalar():
        raise RuntimeError("Cannot discard broadcast history")
    op.drop_table("broadcast_recipients")
    op.drop_table("broadcast_campaigns")
    op.drop_column("telegram_users", "broadcast_opt_in")
