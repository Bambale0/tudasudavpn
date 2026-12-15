from alembic import op

revision = "0023_admin_access_drafts"
down_revision = "0022_admin_drafts"
branch_labels = None
depends_on = None

OLD = "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast')"
NEW = "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast','grant','node_edit')"


def upgrade() -> None:
    op.drop_constraint("ck_admin_draft_kind", "admin_input_drafts", type_="check")
    op.create_check_constraint("ck_admin_draft_kind", "admin_input_drafts", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM admin_input_drafts WHERE kind IN ('grant','node_edit')")
    op.drop_constraint("ck_admin_draft_kind", "admin_input_drafts", type_="check")
    op.create_check_constraint("ck_admin_draft_kind", "admin_input_drafts", OLD)
