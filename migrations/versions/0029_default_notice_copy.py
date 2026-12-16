import sqlalchemy as sa
from alembic import op

revision = "0029_default_notice_copy"
down_revision = "0028_support_notice"
branch_labels = None
depends_on = None

MESSAGES = {
    "payment": (
        "Оплата тарифа «{plan}» подтверждена.",
        "Оплата тарифа «{plan}» подтверждена. Откройте «Моя подписка», "
        "чтобы проверить, готов ли VPN-доступ.",
    ),
    "ready": (
        "VPN готов. Подписка действует до {expiry}.",
        "Ваш VPN готов! Подписка действует до {expiry}. "
        "Ключ и QR-код ждут вас в разделе «Моя подписка».",
    ),
    "reminder": (
        "Подписка «{plan}» истекает {expiry}.",
        "Напоминаем, что подписка «{plan}» действует до {expiry}. "
        "Если хотите продлить доступ, посмотрите варианты в разделе «Тарифы».",
    ),
    "expired": (
        "Срок подписки «{plan}» истёк {expiry}.",
        "Подписка «{plan}» закончилась {expiry}. Чтобы снова подключиться, "
        "выберите подходящий вариант в разделе «Тарифы».",
    ),
    "support_reply": (
        "Поддержка ответила на ваше обращение. Откройте переписку в боте.",
        "Мы ответили на ваше обращение. Откройте «Поддержка» → «Мои обращения», "
        "чтобы прочитать ответ или дополнить вопрос.",
    ),
}


def replace_default(kind: str, current: str, replacement: str) -> None:
    op.execute(sa.text(
        "UPDATE service_notice_rules SET body = :replacement, revision = revision + 1 "
        "WHERE kind = :kind AND body = :current AND updated_by IS NULL"
    ).bindparams(kind=kind, current=current, replacement=replacement))


def upgrade() -> None:
    for kind, (current, replacement) in MESSAGES.items():
        replace_default(kind, current, replacement)


def downgrade() -> None:
    for kind, (original, current) in MESSAGES.items():
        replace_default(kind, current, original)
