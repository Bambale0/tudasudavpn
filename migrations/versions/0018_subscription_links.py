import sqlalchemy as sa
from alembic import op

revision = "0018_subscription_links"
down_revision = "0017_key_reissues"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "vpn_subscription_links",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("token_digest", sa.LargeBinary(32), nullable=False, unique=True),
        sa.Column("encrypted_token", sa.LargeBinary(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("octet_length(token_digest) = 32", name="ck_subscription_link_digest"),
        sa.CheckConstraint("revision > 0", name="ck_subscription_link_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM vpn_subscription_links)")):
        raise RuntimeError("Active subscription link records must be retained")
    op.drop_table("vpn_subscription_links")
