import sqlalchemy as sa
from alembic import op

revision = "0028_support_notice"
down_revision = "0027_order_access_epoch"
branch_labels = None
depends_on = None

OLD = "kind IN ('payment','ready','reminder','expired')"
NEW = "kind IN ('payment','ready','reminder','expired','support_reply')"


def upgrade() -> None:
    op.drop_constraint("ck_service_notice_kind", "service_notice_rules", type_="check")
    op.create_check_constraint("ck_service_notice_kind", "service_notice_rules", NEW)
    op.execute(sa.text(
        "INSERT INTO service_notice_rules (kind,offset_hours,body) "
        "VALUES ('support_reply',0,:body)"
    ).bindparams(body="Поддержка ответила на ваше обращение. Откройте переписку в боте."))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM service_notice_jobs WHERE kind='support_reply')"
    )):
        raise RuntimeError("Support notice delivery history must be retained")
    op.execute("DELETE FROM service_notice_rules WHERE kind='support_reply'")
    op.drop_constraint("ck_service_notice_kind", "service_notice_rules", type_="check")
    op.create_check_constraint("ck_service_notice_kind", "service_notice_rules", OLD)
