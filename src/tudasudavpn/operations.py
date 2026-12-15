"""Read-only operational triage, with no credential or provider payload access."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import key_reissues
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders, outbox
from tudasudavpn.trials import trials

KINDS = {
    "payment": "Заказ / возврат",
    "grant": "Ручная выдача / бонус",
    "trial": "Пробный доступ",
    "reissue": "Перевыпуск ключа",
}
REASONS = {
    "provider_review": "Требуется сверка платежа с провайдером",
    "payment_not_verified": "Оплата не подтверждена провайдером",
    "customer_blocked": "Клиент заблокирован",
    "customer_access_epoch_changed": "Заказ создан до отзыва доступа",
    "partial_refund": "Частичный возврат",
    "refund_access_requires_review": "Нужна сверка доступа после возврата",
    "referral_payment_requires_review": "Нужна сверка оплаты реферала",
    "customer_access_changed": "Доступ изменился после создания заявки",
    "trial_customer_access_changed": "Право на пробный доступ изменилось",
    "existing_subscription_requires_review": "Состояние прежней подписки требует сверки",
    "node_assignment_changed": "Назначение VPN-узла изменилось",
    "assigned_key_missing": "Назначенный ключ отсутствует",
    "assigned_key_changed": "Назначенный ключ изменился",
    "target_credential_changed": "Целевой ключ изменился",
    "target_credential_changed_or_expired": "Целевой ключ изменился или истёк",
    "subscription_key_mismatch": "Подписка и ключ не совпадают",
    "assignment_without_subscription": "Назначение без подписки",
    "invalid_subscription_duration": "Недопустимый срок подписки",
}


def review_source():
    payment = sa.select(
        sa.literal("payment").label("kind"),
        sa.cast(orders.c.id, sa.String).label("reference"),
        orders.c.user_id.label("user_id"),
        sa.func.coalesce(outbox.c.review_reason, "provider_review").label("reason"),
        orders.c.created_at.label("created_at"),
    ).select_from(orders.outerjoin(outbox)).where(
        sa.or_(orders.c.status == "review", outbox.c.review_reason.is_not(None)),
    )

    def entitlement(table, kind, reference):
        return sa.select(
            sa.literal(kind).label("kind"), sa.cast(reference, sa.String).label("reference"),
            table.c.user_id.label("user_id"), table.c.review_reason.label("reason"),
            table.c.created_at.label("created_at"),
        ).where(table.c.processed_at.is_(None), table.c.review_reason.is_not(None))

    return sa.union_all(
        payment,
        entitlement(grants, "grant", grants.c.id).where(grants.c.canceled_at.is_(None)),
        entitlement(trials, "trial", trials.c.user_id),
        entitlement(key_reissues, "reissue", key_reissues.c.id),
    ).subquery()


class Operations:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def reviews(self, offset: int = 0, limit: int = 8):
        if not 0 <= offset <= 10**10 or not 1 <= limit <= 100:
            raise ValueError("Invalid review page")
        source = review_source()
        async with self.engine.connect() as db:
            rows = (await db.execute(sa.select(source).order_by(
                source.c.created_at.desc(), source.c.kind, source.c.reference,
            ).offset(offset).limit(limit))).mappings().all()
        return rows
