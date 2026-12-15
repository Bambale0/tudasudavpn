import sqlalchemy as sa
from alembic import op

revision = "0003_telegram_menu"
down_revision = "0002_node_token_revocation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_users",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("id > 0 AND id < 4503599627370496", name="ck_telegram_user_id"),
    )
    op.create_table(
        "vpn_plans",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("price_stars", sa.Integer(), nullable=False),
        sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_vpn_plan_name"),
        sa.CheckConstraint("duration_days > 0 AND price_stars > 0", name="ck_vpn_plan_terms"),
    )
    op.create_table(
        "vpn_subscriptions",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("plan_name", sa.String(100), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("encrypted_config", sa.LargeBinary()),
    )
    op.create_table(
        "bot_settings",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("value", sa.String(1000), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("bot_settings")
    op.drop_table("vpn_subscriptions")
    op.drop_table("vpn_plans")
    op.drop_table("telegram_users")
