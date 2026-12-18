"""Seed one operator-requested, admin-only checkout smoke tariff."""

import sqlalchemy as sa
from alembic import op

revision = "0033_admin_payment_plan"
down_revision = "0032_lava_invoice_attempt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "vpn_plans",
        sa.Column("admin_only", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    # Some restored databases contain explicit historical IDs. Advance the
    # identity sequence beyond both the current sequence and all existing IDs.
    op.execute("""
        SELECT setval(
            pg_get_serial_sequence('vpn_plans', 'id'),
            GREATEST(
                nextval(pg_get_serial_sequence('vpn_plans', 'id')),
                COALESCE((SELECT max(id) FROM vpn_plans), 1)
            ), true
        )
    """)
    op.execute("""
        INSERT INTO vpn_plans
            (name, duration_days, price_stars, price_kopecks, published,
             admin_only, creation_request)
        VALUES ('Контрольная оплата (админ)', 1, 1, 10000, true, true,
                'system:admin-payment-smoke-v1')
        ON CONFLICT (creation_request) DO NOTHING
    """)


def downgrade() -> None:
    raise RuntimeError("Cannot remove the admin-only scope without reconciling orders")
