import sqlalchemy as sa
from alembic import op

revision = "0002_node_token_revocation"
down_revision = "0001_nodes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("vpn_nodes", "token_digest", existing_type=sa.LargeBinary(32), nullable=True)


def downgrade() -> None:
    # Do not silently restore access to revoked nodes.
    op.alter_column("vpn_nodes", "token_digest", existing_type=sa.LargeBinary(32), nullable=False)
