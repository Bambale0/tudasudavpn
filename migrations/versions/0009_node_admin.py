import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009_node_admin"
down_revision = "0008_manual_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vpn_nodes", sa.Column("label", sa.String(80)))
    op.add_column("vpn_nodes", sa.Column("capacity", sa.Integer()))
    op.add_column("vpn_nodes", sa.Column(
        "maintenance", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("vpn_nodes", sa.Column(
        "admin_revision", sa.BigInteger(), nullable=False, server_default="1",
    ))
    op.create_check_constraint("ck_node_capacity", "vpn_nodes", "capacity > 0")
    op.create_check_constraint("ck_node_admin_revision", "vpn_nodes", "admin_revision > 0")
    op.create_table(
        "node_settings_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("node_id", sa.Uuid(), sa.ForeignKey("vpn_nodes.id"), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("details", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("node_id", "revision", name="uq_node_settings_revision"),
    )
    op.create_index("ix_node_settings_node", "node_settings_events", ["node_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM node_settings_events)"
    )).scalar():
        raise RuntimeError("Cannot discard node configuration audit")
    op.drop_table("node_settings_events")
    op.drop_constraint("ck_node_admin_revision", "vpn_nodes", type_="check")
    op.drop_constraint("ck_node_capacity", "vpn_nodes", type_="check")
    for name in ("admin_revision", "maintenance", "capacity", "label"):
        op.drop_column("vpn_nodes", name)
