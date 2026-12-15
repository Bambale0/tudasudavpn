import sqlalchemy as sa
from alembic import op

revision = "0017_key_reissues"
down_revision = "0016_content_editor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vpn_key_reissues",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("node_revision", sa.BigInteger(), nullable=False),
        sa.Column("access_revision", sa.BigInteger(), nullable=False),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("processed_at", sa.DateTime(timezone=True)),
        sa.Column("review_reason", sa.String(64)),
    )
    op.create_index("uq_pending_key_reissue", "vpn_key_reissues", ["user_id"], unique=True,
                    postgresql_where=sa.text("processed_at IS NULL AND review_reason IS NULL"))
    op.create_index("ix_key_reissue_due", "vpn_key_reissues", ["next_attempt", "id"],
                    postgresql_where=sa.text("processed_at IS NULL AND review_reason IS NULL"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM vpn_key_reissues)")):
        raise RuntimeError("VPN key reissue history must be retained")
    op.drop_table("vpn_key_reissues")
