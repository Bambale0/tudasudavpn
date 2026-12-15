import sqlalchemy as sa
from alembic import op

revision = "0019_promotions"
down_revision = "0018_subscription_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_promotions",
        sa.Column("code", sa.String(32), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("discount", sa.BigInteger(), nullable=False),
        sa.Column("bonus_days", sa.Integer(), nullable=False),
        sa.Column("max_orders", sa.Integer(), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("max_orders > 0 AND bonus_days >= 0", name="ck_promotion_limits"),
        sa.CheckConstraint(
            "(kind = 'percent' AND discount BETWEEN 1 AND 99) OR "
            "(kind = 'fixed' AND discount > 0) OR "
            "(kind = 'bonus' AND discount = 0 AND bonus_days > 0)",
            name="ck_promotion_terms",
        ),
    )
    op.add_column("payment_orders", sa.Column(
        "promo_code", sa.String(32), sa.ForeignKey("payment_promotions.code"),
    ))
    op.add_column("payment_orders", sa.Column(
        "discount_kopecks", sa.BigInteger(), nullable=False, server_default="0",
    ))
    op.add_column("payment_orders", sa.Column(
        "promo_bonus_days", sa.Integer(), nullable=False, server_default="0",
    ))
    op.create_check_constraint(
        "ck_order_promo_terms", "payment_orders",
        "discount_kopecks >= 0 AND promo_bonus_days >= 0 AND "
        "(promo_code IS NOT NULL OR (discount_kopecks = 0 AND promo_bonus_days = 0))",
    )
    op.create_index("ix_payment_orders_promo_active", "payment_orders", ["promo_code", "user_id"],
                    postgresql_where=sa.text("promo_code IS NOT NULL AND status <> 'canceled'"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM payment_promotions)")):
        raise RuntimeError("Promotion definitions and order terms must be retained")
    op.drop_index("ix_payment_orders_promo_active", table_name="payment_orders")
    op.drop_constraint("ck_order_promo_terms", "payment_orders", type_="check")
    op.drop_column("payment_orders", "promo_bonus_days")
    op.drop_column("payment_orders", "discount_kopecks")
    op.drop_column("payment_orders", "promo_code")
    op.drop_table("payment_promotions")
