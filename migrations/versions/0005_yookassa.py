import sqlalchemy as sa
from alembic import op

revision = "0005_yookassa"
down_revision = "0004_plan_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vpn_plans", sa.Column("price_kopecks", sa.BigInteger()))
    op.create_check_constraint("ck_vpn_plan_rub_price", "vpn_plans", "price_kopecks > 0")
    op.create_table(
        "payment_orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("plan_id", sa.BigInteger(), sa.ForeignKey("vpn_plans.id"), nullable=False),
        sa.Column("plan_revision", sa.BigInteger(), nullable=False),
        sa.Column("plan_name", sa.String(100), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
        sa.Column("status", sa.String(16), nullable=False, server_default="creating"),
        sa.Column("provider_id", sa.Uuid(), unique=True),
        sa.Column("return_url", sa.Text(), nullable=False),
        sa.Column("checkout_url", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("next_check", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("currency = 'RUB'", name="ck_order_currency"),
        sa.CheckConstraint("amount_kopecks > 0 AND duration_days > 0", name="ck_order_terms"),
        sa.CheckConstraint(
            "status IN ('creating','pending','paid','canceled','review')", name="ck_order_status",
        ),
    )
    op.create_index("ix_payment_orders_user_id", "payment_orders", ["user_id"])
    op.create_index("ix_payment_orders_plan_id", "payment_orders", ["plan_id"])
    op.create_index("ix_payment_orders_due", "payment_orders", ["status", "next_check"])
    op.create_table(
        "payment_fulfillment",
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("payment_fulfillment")
    op.drop_table("payment_orders")
    op.drop_constraint("ck_vpn_plan_rub_price", "vpn_plans", type_="check")
    op.drop_column("vpn_plans", "price_kopecks")
