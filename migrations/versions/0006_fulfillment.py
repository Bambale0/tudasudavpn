import sqlalchemy as sa
from alembic import op

revision = "0006_fulfillment"
down_revision = "0005_yookassa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vpn_nodes", sa.Column("last_ack_at", sa.DateTime(timezone=True)))
    op.add_column("vpn_nodes", sa.Column(
        "test_fulfillment", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("payment_fulfillment", sa.Column(
        "next_attempt", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(),
    ))
    op.add_column("payment_fulfillment", sa.Column("review_reason", sa.String(64)))
    op.add_column("payment_fulfillment", sa.Column("node_revision", sa.BigInteger()))
    op.add_column("payment_fulfillment", sa.Column(
        "target_expires_at", sa.DateTime(timezone=True),
    ))
    op.create_check_constraint(
        "ck_fulfillment_target", "payment_fulfillment",
        "(node_revision IS NULL AND target_expires_at IS NULL) OR "
        "(node_revision > 0 AND target_expires_at IS NOT NULL)",
    )
    op.create_index(
        "ix_fulfillment_due", "payment_fulfillment", ["next_attempt", "order_id"],
        postgresql_where=sa.text("processed_at IS NULL AND review_reason IS NULL"),
    )
    op.create_table(
        "vpn_assignments",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("node_id", sa.Uuid(), sa.ForeignKey("vpn_nodes.id"), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("encrypted_config", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_vpn_assignments_node_id", "vpn_assignments", ["node_id"])


def downgrade() -> None:
    # Preserve the ledger: operators must not downgrade after issuing entitlements.
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM vpn_assignments)")).scalar():
        raise RuntimeError("Cannot downgrade while VPN assignments exist")
    op.drop_table("vpn_assignments")
    op.drop_index("ix_fulfillment_due", table_name="payment_fulfillment")
    op.drop_constraint("ck_fulfillment_target", "payment_fulfillment", type_="check")
    for name in ("target_expires_at", "node_revision", "review_reason", "next_attempt"):
        op.drop_column("payment_fulfillment", name)
    op.drop_column("vpn_nodes", "test_fulfillment")
    op.drop_column("vpn_nodes", "last_ack_at")
