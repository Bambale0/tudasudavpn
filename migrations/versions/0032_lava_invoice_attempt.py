import sqlalchemy as sa
from alembic import op

revision = "0032_lava_invoice_attempt"
down_revision = "0031_payment_provider"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lava_invoice_attempts",
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"),
                  primary_key=True),
        sa.Column("offer_id", sa.Uuid(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("invoice_created_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    raise RuntimeError("Removing invoice claims could create duplicate remote invoices")
