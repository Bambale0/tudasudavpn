import sqlalchemy as sa
from alembic import op

revision = "0012_service_notices"
down_revision = "0011_payment_refunds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    rules = op.create_table(
        "service_notice_rules",
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("offset_hours", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("enabled_since", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_by", sa.BigInteger()),
        sa.CheckConstraint(
            "kind IN ('payment','ready','reminder','expired')", name="ck_service_notice_kind",
        ),
        sa.CheckConstraint(
            "offset_hours BETWEEN 0 AND 720 AND (kind <> 'reminder' OR offset_hours > 0)",
            name="ck_service_notice_offset",
        ),
    )
    op.bulk_insert(rules, [
        {"kind": "payment", "offset_hours": 0, "body": "Оплата тарифа «{plan}» подтверждена."},
        {"kind": "ready", "offset_hours": 0, "body": "VPN готов. Подписка действует до {expiry}."},
        {"kind": "reminder", "offset_hours": 72, "body": "Подписка «{plan}» истекает {expiry}."},
        {"kind": "expired", "offset_hours": 0, "body": "Срок подписки «{plan}» истёк {expiry}."},
    ])
    op.create_table(
        "service_notice_jobs",
        sa.Column("kind", sa.String(16), sa.ForeignKey("service_notice_rules.kind"),
                  primary_key=True),
        sa.Column("event_key", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("telegram_users.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("plan_name", sa.String(100), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.CheckConstraint(
            "status IN ('pending','sending','sent','failed','skipped','unknown')",
            name="ck_service_notice_status",
        ),
    )
    op.create_index("ix_service_notice_due", "service_notice_jobs", ["status", "next_attempt"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM service_notice_jobs)")):
        raise RuntimeError("Service notice delivery history must be retained")
    op.drop_table("service_notice_jobs")
    op.drop_table("service_notice_rules")
