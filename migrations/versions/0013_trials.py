import sqlalchemy as sa
from alembic import op

revision = "0013_trials"
down_revision = "0012_service_notices"
branch_labels = None
depends_on = None


def upgrade() -> None:
    config = op.create_table(
        "vpn_trial_rule",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id")),
        sa.Column("duration_days", sa.Integer()),
        sa.Column("updated_by", sa.BigInteger()),
        sa.CheckConstraint("id = 1", name="ck_trial_rule_singleton"),
        sa.CheckConstraint("duration_days > 0", name="ck_trial_rule_duration"),
        sa.CheckConstraint(
            "NOT enabled OR (plan_id IS NOT NULL AND duration_days IS NOT NULL)",
            name="ck_trial_rule_enabled",
        ),
    )
    op.bulk_insert(config, [{"id": 1}])
    op.create_table(
        "vpn_trials",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id"), nullable=False),
        sa.Column("plan_name", sa.String(100), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("access_revision", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("node_revision", sa.BigInteger()),
        sa.Column("target_expires_at", sa.DateTime(timezone=True)),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.Column("review_reason", sa.String(64)),
        sa.CheckConstraint("duration_days > 0", name="ck_trial_duration"),
        sa.CheckConstraint(
            "(node_revision IS NULL AND target_expires_at IS NULL) OR "
            "(node_revision > 0 AND target_expires_at IS NOT NULL)",
            name="ck_trial_target",
        ),
    )
    op.create_index("ix_trial_due", "vpn_trials", ["next_attempt", "user_id"],
                    postgresql_where=sa.text("processed_at IS NULL AND review_reason IS NULL"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM vpn_trials)")):
        raise RuntimeError("Trial claim history must be retained")
    op.drop_table("vpn_trials")
    op.drop_table("vpn_trial_rule")
