import sqlalchemy as sa
from alembic import op

revision = "0030_payment_scope"
down_revision = "0029_default_notice_copy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_orders", sa.Column(
        "provider_test", sa.Boolean(), nullable=False, server_default=sa.true(),
    ))
    op.add_column("payment_orders", sa.Column("provider_shop_id", sa.String(64)))
    op.add_column("operating_expenses", sa.Column(
        "provider_test", sa.Boolean(), nullable=False, server_default=sa.true(),
    ))
    op.create_check_constraint(
        "ck_order_live_shop", "payment_orders",
        "provider_test OR provider_shop_id IS NOT NULL",
    )


def downgrade() -> None:
    # Dropping the scope could replay a live payment using test credentials.
    raise RuntimeError("Payment scope is not safely downgradeable")
