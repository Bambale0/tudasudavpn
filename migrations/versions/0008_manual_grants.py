import sqlalchemy as sa
from alembic import op

revision = "0008_manual_grants"
down_revision = "0007_customer_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manual_grants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_key", sa.String(64), nullable=False, unique=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("access_revision", sa.BigInteger(), nullable=False),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id"), nullable=False),
        sa.Column("plan_revision", sa.BigInteger(), nullable=False),
        sa.Column("plan_name", sa.String(100), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("canceled_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("node_revision", sa.BigInteger()),
        sa.Column("target_expires_at", sa.DateTime(timezone=True)),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.Column("review_reason", sa.String(64)),
        sa.CheckConstraint("duration_days > 0", name="ck_grant_duration"),
        sa.CheckConstraint("access_revision > 0 AND plan_revision > 0", name="ck_grant_revisions"),
        sa.CheckConstraint(
            "(node_revision IS NULL AND target_expires_at IS NULL) OR "
            "(node_revision > 0 AND target_expires_at IS NOT NULL)", name="ck_grant_target",
        ),
    )
    op.create_index("ix_manual_grants_user", "manual_grants", ["user_id"])
    op.create_index("ix_manual_grants_plan", "manual_grants", ["plan_id"])
    op.create_index("ix_manual_grants_due", "manual_grants", ["next_attempt", "id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM manual_grants WHERE confirmed_at IS NOT NULL)"
    )).scalar():
        raise RuntimeError("Cannot discard confirmed manual grant audit")
    op.drop_table("manual_grants")
