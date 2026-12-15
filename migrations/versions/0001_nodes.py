import sqlalchemy as sa
from alembic import op

revision = "0001_nodes"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vpn_nodes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("token_digest", sa.LargeBinary(32), nullable=False, unique=True),
        sa.Column("desired_revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("applied_revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("snapshot", sa.LargeBinary(), nullable=True),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("desired_revision >= 0", name="ck_node_desired"),
        sa.CheckConstraint(
            "applied_revision >= 0 AND applied_revision <= desired_revision",
            name="ck_node_applied",
        ),
        sa.CheckConstraint(
            "(desired_revision = 0 AND snapshot IS NULL) OR "
            "(desired_revision > 0 AND snapshot IS NOT NULL)",
            name="ck_node_snapshot",
        ),
    )
    op.create_table(
        "node_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("node_id", sa.Uuid(), sa.ForeignKey("vpn_nodes.id"), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
    )
    op.create_index("ix_node_events_node_id", "node_events", ["node_id"])


def downgrade() -> None:
    op.drop_table("node_events")
    op.drop_table("vpn_nodes")
