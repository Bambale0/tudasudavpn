import sqlalchemy as sa
from alembic import op

revision = "0011_payment_refunds"
down_revision = "0010_broadcasts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_orders", sa.Column(
        "refunded_kopecks", sa.BigInteger(), nullable=False, server_default="0",
    ))
    op.create_check_constraint(
        "ck_order_refunded_amount", "payment_orders",
        "refunded_kopecks BETWEEN 0 AND amount_kopecks",
    )
    op.add_column("payment_fulfillment", sa.Column(
        "prior_expires_at", sa.DateTime(timezone=True),
    ))
    op.add_column("payment_fulfillment", sa.Column("prior_plan_name", sa.String(100)))
    op.add_column("payment_fulfillment", sa.Column("target_access_revision", sa.BigInteger()))
    op.add_column("payment_fulfillment", sa.Column(
        "refund_reconciled_at", sa.DateTime(timezone=True),
    ))
    op.add_column("payment_fulfillment", sa.Column("refund_node_id", sa.Uuid()))
    op.add_column("payment_fulfillment", sa.Column("refund_node_revision", sa.BigInteger()))
    op.create_table(
        "payment_refund_observations",
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"), primary_key=True),
        sa.Column("total_kopecks", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("total_kopecks > 0", name="ck_refund_observation_total"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM payment_orders WHERE refunded_kopecks > 0) OR "
        "EXISTS (SELECT 1 FROM payment_fulfillment WHERE target_access_revision IS NOT NULL)"
    )):
        raise RuntimeError("Refund and renewal provenance must be retained")
    op.drop_table("payment_refund_observations")
    op.drop_column("payment_fulfillment", "refund_node_revision")
    op.drop_column("payment_fulfillment", "refund_node_id")
    op.drop_column("payment_fulfillment", "refund_reconciled_at")
    op.drop_column("payment_fulfillment", "target_access_revision")
    op.drop_column("payment_fulfillment", "prior_plan_name")
    op.drop_column("payment_fulfillment", "prior_expires_at")
    op.drop_constraint("ck_order_refunded_amount", "payment_orders", type_="check")
    op.drop_column("payment_orders", "refunded_kopecks")
