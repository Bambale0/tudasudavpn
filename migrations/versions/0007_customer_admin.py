import sqlalchemy as sa
from alembic import op

revision = "0007_customer_admin"
down_revision = "0006_fulfillment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telegram_users", sa.Column(
        "blocked", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("telegram_users", sa.Column(
        "access_revision", sa.BigInteger(), nullable=False, server_default="1",
    ))
    op.create_check_constraint(
        "ck_telegram_access_revision", "telegram_users", "access_revision > 0",
    )
    op.create_table(
        "customer_access_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("access_revision", sa.BigInteger(), nullable=False),
        sa.Column("node_id", sa.Uuid()),
        sa.Column("node_revision", sa.BigInteger()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "access_revision", name="uq_customer_access_revision"),
    )
    op.create_index("ix_customer_access_user", "customer_access_events", ["user_id", "id"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM customer_access_events)")).scalar():
        raise RuntimeError("Cannot discard customer access audit")
    op.drop_table("customer_access_events")
    op.drop_constraint("ck_telegram_access_revision", "telegram_users", type_="check")
    op.drop_column("telegram_users", "access_revision")
    op.drop_column("telegram_users", "blocked")
