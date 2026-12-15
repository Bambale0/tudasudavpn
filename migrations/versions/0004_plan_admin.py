import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004_plan_admin"
down_revision = "0003_telegram_menu"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "vpn_plans", sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.add_column("vpn_plans", sa.Column("creation_request", sa.String(64)))
    op.create_unique_constraint("uq_vpn_plans_creation_request", "vpn_plans", ["creation_request"])
    op.create_check_constraint("ck_vpn_plan_revision", "vpn_plans", "revision > 0")
    op.create_table(
        "plan_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id"), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("details", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_plan_events_plan_id", "plan_events", ["plan_id"])


def downgrade() -> None:
    op.drop_table("plan_events")
    op.drop_constraint("ck_vpn_plan_revision", "vpn_plans", type_="check")
    op.drop_constraint("uq_vpn_plans_creation_request", "vpn_plans", type_="unique")
    op.drop_column("vpn_plans", "creation_request")
    op.drop_column("vpn_plans", "revision")
