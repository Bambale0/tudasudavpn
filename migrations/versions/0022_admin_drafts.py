import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0022_admin_drafts"
down_revision = "0021_node_metrics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_input_drafts",
        sa.Column("actor_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("step", sa.String(16), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.Column("prompt_id", sa.BigInteger()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast')",
            name="ck_admin_draft_kind",
        ),
    )


def downgrade() -> None:
    op.drop_table("admin_input_drafts")
