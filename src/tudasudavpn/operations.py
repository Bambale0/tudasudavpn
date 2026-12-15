"""Read-only operational triage, with no credential or provider payload access."""

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tudasudavpn.bot_store import key_reissues
from tudasudavpn.broadcasts import campaigns, recipients
from tudasudavpn.control_store import nodes
from tudasudavpn.manual_grants import grants
from tudasudavpn.notices import jobs
from tudasudavpn.payments import orders, outbox, refund_observations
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


QUEUE_LABELS = {
    "payment": "Проверка оплаты",
    "paid": "Оплаченная выдача",
    "refund": "Обработка возврата",
    "refund_ack": "Подтверждение отзыва после возврата",
    "grant": "Ручная выдача / бонус",
    "trial": "Пробный доступ",
    "reissue": "Перевыпуск ключа",
    "notice": "Сервисные уведомления",
    "broadcast": "Рассылка (получатели)",
}


@dataclass(frozen=True)
class QueueSnapshot:
    kind: str
    waiting: int
    due: int
    prepared: int
    oldest_seconds: int | None


def queue_source():
    """One statement/snapshot; count unresolved work, not historical terminal records."""
    now = sa.func.now()

    def queue(kind, source, started, condition, due, prepared=sa.false()):
        return sa.select(
            sa.literal(kind).label("kind"),
            sa.func.count().label("waiting"),
            sa.func.count().filter(due).label("due"),
            sa.func.count().filter(prepared).label("prepared"),
            sa.cast(
                sa.extract("epoch", now - sa.func.min(started)), sa.BigInteger,
            ).label("oldest_seconds"),
        ).select_from(source).where(condition)

    paid_source = orders.join(outbox)
    review_free = outbox.c.review_reason.is_(None)
    paid = orders.c.status == "paid"
    outstanding_refund = sa.and_(
        paid, orders.c.refunded_kopecks > 0, outbox.c.refund_reconciled_at.is_(None),
    )
    refund_at = sa.select(sa.func.max(refund_observations.c.observed_at)).where(
        refund_observations.c.order_id == orders.c.id,
    ).correlate(orders).scalar_subquery()
    refund_started = sa.func.coalesce(refund_at, outbox.c.created_at)

    def entitlement(kind, table, started, extra=sa.true()):
        return queue(
            kind, table, started,
            sa.and_(table.c.processed_at.is_(None), table.c.review_reason.is_(None), extra),
            table.c.next_attempt <= now, table.c.node_revision.is_not(None),
        )

    refund_nodes = paid_source.outerjoin(nodes, outbox.c.refund_node_id == nodes.c.id)
    return sa.union_all(
        queue("payment", orders, orders.c.created_at,
              orders.c.status.in_(("creating", "pending")), orders.c.next_check <= now),
        queue("paid", paid_source, sa.func.coalesce(orders.c.paid_at, outbox.c.created_at),
              sa.and_(paid, orders.c.refunded_kopecks == 0,
                      outbox.c.processed_at.is_(None), review_free),
              outbox.c.next_attempt <= now, outbox.c.node_revision.is_not(None)),
        queue("refund", paid_source, refund_started,
              sa.and_(outstanding_refund, review_free), outbox.c.next_attempt <= now),
        queue("refund_ack", refund_nodes, outbox.c.refund_reconciled_at,
              sa.and_(outbox.c.refund_reconciled_at.is_not(None),
                      outbox.c.refund_node_revision.is_not(None),
                      sa.or_(nodes.c.id.is_(None),
                             nodes.c.applied_revision < outbox.c.refund_node_revision)),
              sa.false(), sa.true()),
        entitlement("grant", grants, grants.c.confirmed_at,
                    sa.and_(grants.c.confirmed_at.is_not(None), grants.c.canceled_at.is_(None))),
        entitlement("trial", trials, trials.c.created_at),
        entitlement("reissue", key_reissues, key_reissues.c.created_at),
        queue("notice", jobs, jobs.c.created_at, jobs.c.status.in_(("pending", "sending")),
              sa.and_(jobs.c.status == "pending", jobs.c.next_attempt <= now),
              jobs.c.status == "sending"),
        queue("broadcast", campaigns.join(recipients), campaigns.c.confirmed_at,
              sa.and_(campaigns.c.status == "queued",
                      recipients.c.status.in_(("pending", "sending"))),
              sa.and_(recipients.c.status == "pending", recipients.c.next_attempt <= now),
              recipients.c.status == "sending"),
    ).subquery()


def queue_text(row: QueueSnapshot) -> str:
    age = "—"
    if row.oldest_seconds is not None:
        hours, seconds = divmod(row.oldest_seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        age = f"{hours} ч {minutes} мин" if hours else f"{minutes} мин {seconds} с"
    return (
        f"{QUEUE_LABELS[row.kind]}: {row.waiting}\n"
        f"  По расписанию: {row.due} · начато: {row.prepared} · старшая: {age}"
    )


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


    async def queues(self) -> tuple[QueueSnapshot, ...]:
        source = queue_source()
        async with self.engine.connect() as db:
            rows = (await db.execute(sa.select(source))).mappings().all()
        result = {
            row["kind"]: QueueSnapshot(
                row["kind"], row["waiting"], row["due"], row["prepared"],
                None if row["oldest_seconds"] is None else max(0, row["oldest_seconds"]),
            )
            for row in rows
        }
        return tuple(result[kind] for kind in QUEUE_LABELS)


async def report():
    engine = create_async_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        rows = await Operations(engine).queues()
        return [asdict(row) for row in rows]
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only queue snapshot (JSON)")
    parser.parse_args()
    try:
        print(json.dumps({"queues": asyncio.run(report())}))
    except Exception:
        # Never emit DSNs, query parameters or raw database exception text.
        raise SystemExit("Queue snapshot unavailable") from None


if __name__ == "__main__":
    main()
