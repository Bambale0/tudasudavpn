import sqlalchemy as sa
from alembic import op

revision = "0014_finance"
down_revision = "0013_trials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "operating_expenses",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("incurred_on", sa.Date(), nullable=False),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("description", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("amount_kopecks > 0", name="ck_expense_amount"),
        sa.UniqueConstraint("actor_id", "message_id", name="uq_expense_request"),
    )
    op.create_index("ix_operating_expenses_incurred_on", "operating_expenses", ["incurred_on"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM operating_expenses)")):
        raise RuntimeError("Operating expense history must be retained")
    op.drop_table("operating_expenses")
