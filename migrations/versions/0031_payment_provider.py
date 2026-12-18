import sqlalchemy as sa
from alembic import op

revision = "0031_payment_provider"
down_revision = "0030_payment_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_orders", sa.Column(
        "provider_name", sa.String(16), nullable=False, server_default="yookassa",
    ))
    op.create_check_constraint(
        "ck_order_provider", "payment_orders", "provider_name IN ('yookassa', 'lava_top')",
    )


def downgrade() -> None:
    raise RuntimeError("Removing provider ownership could replay payments across providers")
