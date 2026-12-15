import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0021_node_metrics"
down_revision = "0020_referrals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vpn_nodes", sa.Column("metrics", JSONB()))
    op.add_column("vpn_nodes", sa.Column("metrics_received_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_node_metrics_pair", "vpn_nodes",
        "(metrics IS NULL) = (metrics_received_at IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_node_metrics_pair", "vpn_nodes", type_="check")
    op.drop_column("vpn_nodes", "metrics_received_at")
    op.drop_column("vpn_nodes", "metrics")
