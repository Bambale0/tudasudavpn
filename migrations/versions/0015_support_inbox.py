import sqlalchemy as sa
from alembic import op

revision = "0015_support_inbox"
down_revision = "0014_finance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "support_tickets",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("closed_by", sa.BigInteger()),
    )
    op.create_index("ix_support_user_recent", "support_tickets", ["user_id", "updated_at", "id"])
    op.create_index("ix_support_open_recent", "support_tickets", ["updated_at", "id"],
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.create_index("uq_support_open_user", "support_tickets", ["user_id"], unique=True,
                    postgresql_where=sa.text("closed_at IS NULL"))
    op.create_table(
        "support_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("ticket_id", sa.BigInteger(), sa.ForeignKey("support_tickets.id"),
                  nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("source_message_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("actor_id", "source_message_id", name="uq_support_message_request"),
        sa.CheckConstraint(
            "kind IN ('initial','customer','admin')", name="ck_support_message_kind",
        ),
    )
    op.create_index("ix_support_messages_ticket", "support_messages", ["ticket_id", "id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM support_tickets)")):
        raise RuntimeError("Support ticket history must be retained")
    op.drop_table("support_messages")
    op.drop_table("support_tickets")
