"""Store the payment contact encrypted and separately from the ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0034_lava_buyer_email"
down_revision = "0033_admin_payment_plan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lava_buyer_emails",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey(
            "telegram_users.id", ondelete="CASCADE",
        ), primary_key=True, autoincrement=False),
        sa.Column("encrypted_email", sa.LargeBinary(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )


def downgrade() -> None:
    raise RuntimeError("Export encrypted buyer contacts before removing this table")
