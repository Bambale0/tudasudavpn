"""Persist monthly consent, contracts, invoice identity and verified paid periods."""

import sqlalchemy as sa
from alembic import op

revision = "0036_lava_monthly_contracts"
down_revision = "0035_lava_payment_method"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payment_orders", sa.Column("lava_monthly_offer_id", sa.Uuid()))
    op.add_column("payment_orders", sa.Column("lava_parent_order_id", sa.Uuid()))
    op.add_column("payment_orders", sa.Column("lava_paid_seconds", sa.Integer()))
    op.create_foreign_key(
        "fk_payment_orders_lava_parent", "payment_orders", "payment_orders",
        ["lava_parent_order_id"], ["id"],
    )
    op.create_check_constraint(
        "ck_order_lava_monthly", "payment_orders",
        "lava_monthly_offer_id IS NULL OR "
        "(provider_name = 'lava_top' AND lava_payment_method IS NOT NULL "
        "AND lava_payment_method = 'CARD' "
        "AND promo_code IS NULL AND NOT provider_test)",
    )
    op.create_check_constraint(
        "ck_order_lava_parent", "payment_orders",
        "lava_parent_order_id IS NULL OR "
        "(lava_monthly_offer_id IS NOT NULL AND lava_parent_order_id <> id)",
    )
    op.create_check_constraint(
        "ck_order_lava_paid_seconds", "payment_orders",
        "lava_paid_seconds IS NULL OR "
        "(lava_monthly_offer_id IS NOT NULL AND lava_paid_seconds BETWEEN 2332800 AND 3024000)",
    )
    op.create_check_constraint(
        "ck_order_lava_paid_period", "payment_orders",
        "lava_monthly_offer_id IS NULL OR status <> 'paid' OR lava_paid_seconds IS NOT NULL",
    )
    op.create_table(
        "lava_monthly_contracts",
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("payment_orders.id"), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("encrypted_email", sa.LargeBinary(), nullable=False),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("next_check", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("last_status", sa.String(16), nullable=False, server_default="NEW"),
        sa.Column("provider_expires_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_attempted_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "last_status IN ('NEW','ACTIVE','CANCELLED','FAILED')",
            name="ck_lava_monthly_contract_status",
        ),
    )
    op.create_index(
        "uq_lava_open_monthly_contract", "lava_monthly_contracts", ["user_id"], unique=True,
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_index("ix_lava_monthly_contract_due", "lava_monthly_contracts", ["next_check"])


def downgrade() -> None:
    raise RuntimeError("Preserve paid subscription and consent history")
