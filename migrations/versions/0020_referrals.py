import sqlalchemy as sa
from alembic import op

revision = "0020_referrals"
down_revision = "0019_promotions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "referral_rule",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id")),
        sa.Column("bonus_days", sa.Integer()),
        sa.Column("hold_days", sa.Integer()),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("id = 1 AND revision > 0", name="ck_referral_rule_singleton"),
        sa.CheckConstraint(
            "NOT enabled OR (plan_id IS NOT NULL AND bonus_days > 0 AND hold_days >= 0 "
            "AND bonus_days IS NOT NULL AND hold_days IS NOT NULL)",
            name="ck_referral_rule_enabled",
        ),
    )
    op.create_table(
        "referral_codes",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
    )
    op.create_table(
        "referrals",
        sa.Column("invitee_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("inviter_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  nullable=False),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id"), nullable=False),
        sa.Column("bonus_days", sa.Integer(), nullable=False),
        sa.Column("hold_days", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("inviter_id <> invitee_id", name="ck_referral_not_self"),
        sa.CheckConstraint("bonus_days > 0 AND hold_days >= 0", name="ck_referral_terms"),
    )
    op.create_index("ix_referrals_inviter", "referrals", ["inviter_id"])
    op.create_index("ix_referrals_plan", "referrals", ["plan_id"])
    op.create_table(
        "referral_awards",
        sa.Column("invitee_id", sa.BigInteger(), sa.ForeignKey("referrals.invitee_id"),
                  primary_key=True, autoincrement=False),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"),
                  nullable=False, unique=True),
        sa.Column("grant_id", sa.Uuid(), sa.ForeignKey("manual_grants.id"),
                  nullable=False, unique=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM referrals)")):
        raise RuntimeError("Referral attribution and bonuses must be retained")
    op.drop_table("referral_awards")
    op.drop_table("referrals")
    op.drop_table("referral_codes")
    op.drop_table("referral_rule")
