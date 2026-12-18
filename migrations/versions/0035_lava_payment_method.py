"""Persist the selected one-time Lava RUB payment method on the order."""

import sqlalchemy as sa
from alembic import op

revision = "0035_lava_payment_method"
down_revision = "0034_lava_buyer_email"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_orders", sa.Column("lava_payment_method", sa.String(4)))
    op.create_check_constraint(
        "ck_order_lava_payment_method", "payment_orders",
        "lava_payment_method IS NULL OR "
        "(provider_name = 'lava_top' AND lava_payment_method IN ('CARD', 'SBP'))",
    )


def downgrade() -> None:
    raise RuntimeError("Preserve the immutable payment method on historical orders")
