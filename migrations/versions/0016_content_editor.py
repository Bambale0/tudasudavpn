import sqlalchemy as sa
from alembic import op

revision = "0016_content_editor"
down_revision = "0015_support_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bot_content_items",
        sa.Column("key", sa.String(32), primary_key=True),
        sa.Column("value", sa.Text()),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_bot_content_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM bot_content_items)")):
        raise RuntimeError("Published bot content must be retained")
    op.drop_table("bot_content_items")
