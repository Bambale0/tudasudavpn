from alembic import op

revision = "0026_customer_expense_drafts"
down_revision = "0025_service_drafts"
branch_labels = None
depends_on = None

OLD = (
    "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast','grant','node_edit',"
    "'promo_new','promo_state','ref_rule','notice','trial_rule','content','ticket_reply')"
)
NEW = (
    "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast','grant','node_edit',"
    "'promo_new','promo_state','ref_rule','notice','trial_rule','content','ticket_reply',"
    "'customer_open','customer_reply','expense')"
)


def upgrade() -> None:
    op.drop_constraint("ck_admin_draft_kind", "admin_input_drafts", type_="check")
    op.create_check_constraint("ck_admin_draft_kind", "admin_input_drafts", NEW)


def downgrade() -> None:
    op.execute(
        "DELETE FROM admin_input_drafts WHERE kind IN ('customer_open','customer_reply','expense')"
    )
    op.drop_constraint("ck_admin_draft_kind", "admin_input_drafts", type_="check")
    op.create_check_constraint("ck_admin_draft_kind", "admin_input_drafts", OLD)
