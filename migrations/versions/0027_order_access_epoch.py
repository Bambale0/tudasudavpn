"""Fence pre-revocation purchase intents without losing payment records."""

import sqlalchemy as sa
from alembic import op

revision = "0027_order_access_epoch"
down_revision = "0026_customer_expense_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "telegram_users",
        sa.Column("access_epoch", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.add_column(
        "payment_orders",
        sa.Column("access_epoch", sa.BigInteger(), nullable=False, server_default="1"),
    )
    op.create_check_constraint(
        "ck_telegram_access_epoch", "telegram_users", "access_epoch > 0",
    )
    op.create_check_constraint(
        "ck_order_access_epoch", "payment_orders", "access_epoch >= 0",
    )
    # Legacy orders do not carry the generation at creation. Do not guess from
    # transaction timestamps: lock acquisition can differ from transaction start.
    # Preserve fully processed orders and refund handling; conservatively fence
    # unresolved orders for accounts with any past block/revoke or current block.
    op.execute("""
        UPDATE payment_orders AS o SET access_epoch = 0
        WHERE NOT EXISTS (
            SELECT 1 FROM payment_fulfillment AS f
            WHERE f.order_id = o.id AND f.processed_at IS NOT NULL
        )
        AND (
            EXISTS (
                SELECT 1 FROM customer_access_events AS a
                WHERE a.user_id = o.user_id AND a.action IN ('block', 'revoke')
            )
            OR EXISTS (
                SELECT 1 FROM telegram_users AS u
                WHERE u.id = o.user_id AND u.blocked
            )
        )
    """)


def downgrade() -> None:
    # Dropping the fence would allow previously invalidated intents to issue keys.
    raise RuntimeError("Order access epoch downgrade requires operator reconciliation")
