"""Independent authenticated storefront with a single selected payment provider."""

import os
import secrets
from dataclasses import dataclass, field
from html import escape
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, Form, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from joserfc.errors import JoseError
from sqlalchemy.dialects.postgresql import insert
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from tudasudavpn.bot_store import plans, users
from tudasudavpn.config import parse_admin_ids
from tudasudavpn.lava_billing import LavaBilling
from tudasudavpn.payment_registry import billing_registry_from_env
from tudasudavpn.payments import (
    Billing,
    PaymentError,
    billing_from_env,
    https_url,
    new_order_provider,
    orders,
)

TELEGRAM_ISSUER = "https://oauth.telegram.org"
INTENT_TTL = 15 * 60


@dataclass(frozen=True)
class CheckoutSettings:
    origin: str
    session_key: str = field(repr=False)
    telegram_client_id: str
    telegram_client_secret: str = field(repr=False)
    admin_ids: frozenset[int] = frozenset()
    admin_smoke_only: bool = False

    def __post_init__(self):
        parsed = urlsplit(https_url(self.origin))
        if self.origin != f"https://{parsed.netloc}":
            raise ValueError("CHECKOUT_ORIGIN must be an HTTPS origin")
        if (len(self.session_key) < 43 or not self.telegram_client_id.isascii()
                or not self.telegram_client_id.isdecimal() or not self.telegram_client_secret):
            raise ValueError("Checkout session secret and Telegram login credentials are required")


def telegram_login(settings: CheckoutSettings):
    oauth = OAuth()
    return oauth.register(
        "telegram",
        client_id=settings.telegram_client_id,
        client_secret=settings.telegram_client_secret,
        authorize_url=f"{TELEGRAM_ISSUER}/auth",
        access_token_url=f"{TELEGRAM_ISSUER}/token",
        issuer=TELEGRAM_ISSUER,
        jwks_uri=f"{TELEGRAM_ISSUER}/.well-known/jwks.json",
        id_token_signing_alg_values_supported=["RS256"],
        client_kwargs={
            "scope": "openid profile", "code_challenge_method": "S256",
            "token_endpoint_auth_method": "client_secret_basic",
            "timeout": 12, "trust_env": False, "follow_redirects": False,
        },
    )


def page(title: str, content: str, *, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f'<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)} · tuda suda VPN</title>'
        f'<link rel="stylesheet" href="/checkout.css"></head><body>'
        f'<main><a href="/">tuda suda VPN</a><h1>{escape(title)}</h1>'
        f'{content}</main></body></html>',
        status_code=status_code,
    )


def create_app(billing: Billing, settings: CheckoutSettings, login, *, lookup=None) -> FastAPI:
    lookup = lookup if lookup is not None else billing
    lava = isinstance(billing, LavaBilling)
    provider_label = "Lava.top" if lava else "ЮKassa"
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware, secret_key=settings.session_key, session_cookie="__Host-vpn-checkout",
        max_age=3600, same_site="lax", https_only=True,
    )
    intents = URLSafeTimedSerializer(settings.session_key, salt="tudasudavpn-order-intent-v1")
    logout_csrf = URLSafeTimedSerializer(settings.session_key, salt="tudasudavpn-logout-v1")
    check_csrf = URLSafeTimedSerializer(settings.session_key, salt="tudasudavpn-check-v1")

    def can_purchase(db, user_id: int) -> bool:
        return db.scalar(sa.select(users.c.blocked).where(users.c.id == user_id)) is False

    @app.middleware("http")
    async def protect_pages(request: Request, call_next):
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'"
            ),
        })
        return response

    @app.get("/checkout.css")
    def styles() -> Response:
        return Response(
            "html{color-scheme:light dark;font:100%/1.6 system-ui,sans-serif}"
            "body{margin:0;padding:clamp(1.25rem,6vw,4rem)}main{max-width:38rem;margin:auto}"
            "article{border:1px solid GrayText;border-radius:.75rem;padding:1rem;"
            "margin:1rem 0}article h2{margin:0}button{font:inherit;padding:.45rem 1rem}"
            "a:focus-visible,button:focus-visible{outline:2px solid Highlight}",
            media_type="text/css",
        )

    @app.exception_handler(StarletteHTTPException)
    async def unavailable_page(_request: Request, error: StarletteHTTPException):
        response = page(
            "Страница недоступна",
            '<p>Проверьте адрес или вернитесь к списку тарифов.</p>'
            '<p><a href="/">Посмотреть тарифы</a></p>',
            status_code=error.status_code,
        )
        response.headers.update(error.headers or {})
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_form(_request: Request, _error: RequestValidationError):
        return page(
            "Не удалось открыть страницу",
            '<p>Проверьте ссылку или вернитесь к тарифам и отправьте форму ещё раз. '
            'Если вы вводили промокод, проверьте, что в нём не больше 32 символов.</p>'
            '<p><a href="/">Вернуться к тарифам</a></p>',
            status_code=422,
        )

    @app.get("/", response_class=HTMLResponse)
    def catalog(request: Request) -> HTMLResponse:
        if "user_id" not in request.session:
            return page(
                "Подписка tuda suda VPN",
                '<p>Войдите через тот же аккаунт Telegram, который используете в боте. '
                'Так после оплаты подписка появится в разделе «Моя подписка».</p>'
                '<p><a href="/auth/telegram">Войти через Telegram</a></p>',
            )
        with billing.engine.connect() as db:
            allowed = can_purchase(db, request.session["user_id"])
            admin_access = lava and request.session['user_id'] in settings.admin_ids
            visibility = sa.true() if admin_access else ~plans.c.admin_only
            if settings.admin_smoke_only:
                visibility = plans.c.admin_only if admin_access else sa.false()
            available = db.execute(sa.select(
                plans.c.id, plans.c.revision, plans.c.name, plans.c.duration_days,
                plans.c.price_kopecks,
            ).where(plans.c.published, plans.c.price_kopecks > 0, visibility)
                .order_by(plans.c.id)).all()
            recent = db.execute(sa.select(orders.c.id, orders.c.plan_name).where(
                orders.c.user_id == request.session["user_id"], lookup.scope(),
            ).order_by(orders.c.created_at.desc(), orders.c.id.desc()).limit(5)).all()
        saved_email = ""
        if lava and allowed and available:
            try:
                saved_email = billing.saved_email(request.session["user_id"]) or ""
            except PaymentError:
                pass
        cards = []
        for plan in available if allowed else ():
            intent = intents.dumps([
                request.session["nonce"], str(uuid4()), plan.id, plan.revision,
                billing.test_mode, billing.shop_id, billing.provider_name,
            ])
            amount = plan.price_kopecks
            email_field = (
                '<label>Email для оплаты <input name="email" type="email" '
                f'maxlength="254" required autocomplete="email" value="{escape(saved_email)}">'
                '</label><br><small>Email сохранится для следующих покупок.</small><br>'
                if lava else ""
            )
            methods = ""
            if lava:
                methods = (
                    '<fieldset><legend>Способ оплаты</legend>'
                    '<label><input type="radio" name="payment_method" value="CARD" required> '
                    'Банковская карта</label><br>'
                    '<label><input type="radio" name="payment_method" value="SBP" required> '
                    'СБП</label>'
                )
                monthly_offer = billing.monthly_option(
                    plan.id, plan.revision, admin_access=admin_access,
                )
                if monthly_offer is not None:
                    methods += (
                        '<br><label><input type="radio" name="payment_method" value="MONTHLY"> '
                        f'Автопродление картой: {amount // 100}.{amount % 100:02d} ₽/мес.'
                        '</label><br><label><input type="checkbox" '
                        'name="monthly_consent" value="1"> '
                        'Согласен на ежемесячные списания до отключения автопродления. '
                        'Оплаченный доступ сохраняется после отключения. '
                        'Промокоды для автопродления не применяются.</label>'
                    )
                methods += "</fieldset>"
            cards.append(
                f'<article><h2>{escape(plan.name)}</h2>'
                f'<p>{plan.duration_days} дн. · {amount // 100}.{amount % 100:02d} ₽</p>'
                f'<form method="post" action="/orders">'
                f'<input type="hidden" name="intent" value="{escape(intent)}">'
                f'<label>Промокод, если есть <input name="promo_code" maxlength="32"></label><br>'
                + email_field + methods
                + f'<button type="submit">Перейти к оплате в {provider_label}'
                '</button></form></article>'
            )
        catalog_text = "".join(cards) or (
            "<p>Доступных тарифов пока нет. Загляните позже или создайте обращение в боте.</p>"
        )
        if not allowed:
            catalog_text = ("<p>Для этого аккаунта пока нельзя создать заказ. Если нужна помощь, "
                            "откройте «Поддержку» в Telegram-боте.</p>")
        if lava:
            contract = billing.monthly_status(request.session["user_id"])
            if contract is not None:
                catalog_text += (
                    '<p><a href="/orders/' + str(contract["order_id"]) +
                    '">Управление автопродлением</a></p>'
                )
        if recent:
            items = "".join(
                f'<li><a href="/orders/{row.id}">{escape(row.plan_name)}</a></li>' for row in recent
            )
            catalog_text += f"<h2>Последние заказы</h2><ul>{items}</ul>"
        logout = escape(logout_csrf.dumps(request.session["nonce"]))
        mode = "Тестовая оплата" if billing.test_mode else "Оплата"
        return page(
            "Тарифы", f'<p><strong>{mode} через {provider_label}.</strong></p>'
            f'<p>Выберите тариф. Промокод можно добавить перед переходом в {provider_label}. '
            'Статус созданного заказа доступен в списке ниже.</p>' + catalog_text
            + f'<form method="post" action="/logout"><input type="hidden" name="token" '
            f'value="{logout}"><button type="submit">Выйти</button></form>',
        )

    @app.get("/auth/telegram")
    async def begin_login(request: Request):
        if "user_id" in request.session:
            return RedirectResponse("/", status_code=303)
        request.session.clear()
        return await login.authorize_redirect(request, f"{settings.origin}/auth/telegram/callback")

    def register_customer(user_id: int) -> None:
        with billing.engine.begin() as db:
            db.execute(insert(users).values(id=user_id).on_conflict_do_nothing(
                index_elements=[users.c.id],
            ))

    @app.get("/auth/telegram/callback")
    async def finish_login(request: Request):
        try:
            token = await login.authorize_access_token(request)
        except (OAuthError, JoseError, httpx.HTTPError, ValueError):
            request.session.clear()
            return page(
                "Не удалось войти",
                '<p>Попробуйте ещё раз и подтвердите вход в Telegram. '
                'Используйте аккаунт, с которого обращаетесь к боту.</p>'
                '<p><a href="/">Вернуться ко входу</a></p>',
                status_code=400,
            )
        user_id = (token.get("userinfo") or {}).get("id")
        if type(user_id) is not int or not 1 <= user_id <= 2**63 - 1:
            return page(
                "Не удалось войти",
                '<p>Попробуйте снова войти через Telegram.</p>'
                '<p><a href="/">Вернуться ко входу</a></p>',
                status_code=403,
            )
        await run_in_threadpool(register_customer, user_id)
        request.session.clear()
        request.session.update(user_id=user_id, nonce=secrets.token_urlsafe(32))
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request, token: str = Form(max_length=1024)):
        try:
            valid = logout_csrf.loads(token, max_age=3600) == request.session.get("nonce")
        except BadData:
            valid = False
        if not valid:
            return page(
                "Не удалось выйти",
                '<p>Откройте список тарифов заново и нажмите «Выйти».</p>'
                '<p><a href="/">Вернуться к тарифам</a></p>',
                status_code=403,
            )
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    @app.post("/orders")
    def start_order(
        request: Request, intent: str = Form(max_length=1024),
        promo_code: str | None = Form(default=None, max_length=32),
        email: str | None = Form(default=None, max_length=254),
        payment_method: str | None = Form(default=None, max_length=7),
        monthly_consent: str | None = Form(default=None, max_length=1),
    ):
        if "user_id" not in request.session:
            return page(
                "Войдите, чтобы создать заказ",
                '<p>Для оформления подписки войдите через Telegram и снова выберите тариф.</p>'
                '<p><a href="/auth/telegram">Войти через Telegram</a></p>',
                status_code=401,
            )
        try:
            nonce, raw_id, plan_id, revision, test_mode, shop_id, provider = intents.loads(
                intent, max_age=INTENT_TTL,
            )
            if (not secrets.compare_digest(nonce, request.session["nonce"])
                    or test_mode is not billing.test_mode or shop_id != billing.shop_id
                    or provider != billing.provider_name):
                raise ValueError
            order_id = UUID(raw_id)
        except (BadData, TypeError, ValueError):
            return page(
                "Не удалось создать заказ",
                '<p>Откройте тарифы заново и ещё раз выберите нужную подписку.</p>'
                '<p><a href="/">Вернуться к тарифам</a></p>',
                status_code=403,
            )
        if lava:
            if payment_method not in ("CARD", "SBP", "MONTHLY"):
                return page("Выберите карту или СБП", '<p><a href="/">К тарифам</a></p>',
                            status_code=422)
            if payment_method == "MONTHLY" and (monthly_consent != "1" or promo_code):
                return page("Подтвердите автопродление без промокода",
                            '<p><a href="/">К тарифам</a></p>', status_code=422)
            try:
                billing.client.validate_email(email)
            except ValueError:
                return page("Укажите корректный email", '<p><a href="/">К тарифам</a></p>',
                            status_code=422)
        location = f"/orders/{order_id}"
        with billing.engine.connect() as db:
            if not can_purchase(db, request.session["user_id"]):
                return page(
                    "Создание заказа недоступно",
                    '<p>Если вам нужна помощь, создайте обращение в Telegram-боте.</p>'
                    '<p><a href="/">Вернуться к тарифам</a></p>',
                    status_code=403,
                )
        try:
            admin_access = lava and request.session["user_id"] in settings.admin_ids
            if lava and payment_method == "MONTHLY":
                billing.create_monthly_order(
                    order_id, request.session["user_id"], plan_id, revision,
                    f"{settings.origin}{location}", admin_access=admin_access,
                    admin_only_required=settings.admin_smoke_only,
                )
            else:
                billing.create_order(
                    order_id, request.session["user_id"], plan_id, revision,
                    f"{settings.origin}{location}", promo_code=promo_code or None,
                    admin_access=admin_access, admin_only_required=settings.admin_smoke_only,
                    lava_payment_method=payment_method if lava else None,
                )
        except PaymentError:
            return page(
                "Заказ недоступен",
                '<p>Откройте актуальный список тарифов и выберите подписку заново. '
                'Если вы вводили промокод, проверьте его написание и условия.</p>'
                '<p><a href="/">Посмотреть тарифы</a></p>',
                status_code=409,
            )
        try:
            order = (
                billing.start_invoice(
                    order_id, email, admin_access=request.session["user_id"] in settings.admin_ids,
                    admin_only_required=settings.admin_smoke_only,
                ) if lava else billing.reconcile(order_id)
            )
        except PaymentError:
            return RedirectResponse(location, status_code=303)
        if order["status"] == "pending" and order["checkout_url"]:
            return RedirectResponse(order["checkout_url"], status_code=303)
        return RedirectResponse(location, status_code=303)

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    def view_order(request: Request, order_id: UUID):
        if "user_id" not in request.session:
            return page(
                "Войдите, чтобы посмотреть заказ",
                '<p>Используйте аккаунт Telegram, с которого оформили заказ. '
                'После входа откройте его в списке последних заказов.</p>'
                '<p><a href="/auth/telegram">Войти через Telegram</a></p>',
                status_code=401,
            )
        order = lookup.order(order_id)
        if order is None or order["user_id"] != request.session["user_id"]:
            return page(
                "Заказ недоступен",
                '<p>Проверьте, что вошли с нужного аккаунта, или откройте заказ из списка.</p>'
                '<p><a href="/">К тарифам и заказам</a></p>',
                status_code=404,
            )
        status = {
            "creating": "Заказ создаётся. Обновите страницу через несколько секунд.",
            "pending": "Ожидаем подтверждения оплаты. Если вы уже оплатили, "
                       "подождите немного и обновите страницу.",
            "paid": "Оплата подтверждена. Откройте «Моя подписка» в Telegram-боте. "
                    "Ключ появится там, когда доступ будет готов.",
            "canceled": "Платёж отменён. Если подписка ещё нужна, вернитесь к тарифам "
                        "и оформите новый заказ.",
            "review": "Заказ проверяется. Если нужна помощь, напишите в поддержку "
                      "через Telegram-бота и укажите номер заказа.",
        }[order["status"]]
        if order["refunded_kopecks"] == order["amount_kopecks"]:
            status = ("Платёж полностью возвращён. Актуальный статус доступа можно посмотреть "
                      "в разделе «Моя подписка» в боте.")
        elif order["refunded_kopecks"]:
            status = ("Часть платежа возвращена. Проверяем, как это повлияет на доступ. "
                      "Если у вас есть вопрос о возврате, создайте обращение в боте.")
        amount = order["amount_kopecks"]
        content = (f'<p><strong>{escape(order["plan_name"])}</strong> · '
                   f'{amount // 100}.{amount % 100:02d} ₽</p><p>{status}</p>')
        if order["promo_code"]:
            discount = order["discount_kopecks"]
            content += (f'<p>Скидка {discount // 100}.{discount % 100:02d} ₽. '
                        f'Бонусные дни {order["promo_bonus_days"]}.</p>')
        with billing.engine.connect() as db:
            allowed = can_purchase(db, request.session["user_id"])
        if allowed and order["status"] == "pending" and order["checkout_url"]:
            content += (f'<p><a href="{escape(order["checkout_url"])}">'
                        'Открыть страницу оплаты</a></p>')
        if order["provider_name"] == "lava_top" and order["status"] in ("pending", "review"):
            token = escape(check_csrf.dumps([request.session["nonce"], str(order_id)]))
            content += (
                '<p>Автоматическая проверка каждые 15 секунд в течение 5 минут.</p>'
                f'<form method="post" action="/orders/{order_id}/check">'
                f'<input type="hidden" name="token" value="{token}">'
                '<button type="submit">Проверить оплату</button></form>'
            )
        if lava and order["lava_monthly_offer_id"] is not None:
            parent_id = order["lava_parent_order_id"] or order_id
            contract = billing.monthly_status(request.session["user_id"], parent_id)
            if contract is not None:
                closed = contract["closed_at"] is not None
                pending = contract["cancel_requested_at"] is not None
                auto_status = ("Отключено" if closed else "Ожидает отключения" if pending
                               else "Активно" if contract["last_status"] == "ACTIVE"
                               else "Ожидает оплаты или сверки")
                content += f'<p>Автопродление: {auto_status}</p>'
                if not closed:
                    token = escape(check_csrf.dumps(
                        [request.session["nonce"], "cancel", str(parent_id)],
                    ))
                    content += (
                        f'<form method="post" action="/orders/{parent_id}/cancel-monthly">'
                        f'<input type="hidden" name="token" value="{token}">'
                        '<button type="submit">Отключить будущие списания</button></form>'
                        '<p>Оплаченный срок доступа сохранится.</p>'
                    )
        content += f'<p>Номер заказа <code>{order_id}</code></p>'
        return page("Заказ", content + '<p><a href="/">К тарифам и заказам</a></p>')

    @app.post("/orders/{order_id}/check")
    def check_order(request: Request, order_id: UUID, token: str = Form(max_length=1024)):
        try:
            if ("user_id" not in request.session or check_csrf.loads(token, max_age=3600)
                    != [request.session.get("nonce"), str(order_id)]):
                raise ValueError
        except (BadData, ValueError):
            return page("Заказ недоступен", '<p><a href="/">К тарифам</a></p>',
                        status_code=403)
        order = lookup.order(order_id)
        if (order is None or order["user_id"] != request.session["user_id"]
                or order["provider_name"] != "lava_top"):
            return page("Заказ недоступен", '<p><a href="/">К тарифам</a></p>',
                        status_code=404)
        provider = lookup.for_row(order) if lookup is not billing else billing
        try:
            provider.manual_check(order_id, request.session["user_id"])
        except PaymentError:
            pass
        return RedirectResponse(f"/orders/{order_id}", status_code=303)

    @app.post("/orders/{order_id}/cancel-monthly")
    def cancel_monthly(request: Request, order_id: UUID, token: str = Form(max_length=1024)):
        try:
            if (not lava or "user_id" not in request.session
                    or check_csrf.loads(token, max_age=3600)
                    != [request.session.get("nonce"), "cancel", str(order_id)]):
                raise ValueError
        except (BadData, ValueError):
            return page("Подписка недоступна", '<p><a href="/">К тарифам</a></p>',
                        status_code=403)
        try:
            billing.cancel_monthly(order_id, request.session["user_id"])
        except PaymentError:
            return page("Подписка недоступна", '<p><a href="/">К тарифам</a></p>',
                        status_code=404)
        return RedirectResponse(f"/orders/{order_id}", status_code=303)

    return app


def app_factory() -> FastAPI:
    settings = CheckoutSettings(
        os.environ["CHECKOUT_ORIGIN"], os.environ["CHECKOUT_SESSION_KEY"],
        os.environ["TELEGRAM_LOGIN_CLIENT_ID"], os.environ["TELEGRAM_LOGIN_CLIENT_SECRET"],
        parse_admin_ids(os.environ.get("ADMIN_IDS", "")),
        os.environ.get("LAVA_ADMIN_SMOKE_ONLY") == "1",
    )
    if new_order_provider() == "lava_top":
        registry = billing_registry_from_env()
        lava = next((p for p in registry.providers if p.provider_name == "lava_top"), None)
        if lava is None:
            registry.close()
            raise RuntimeError("Lava checkout is disabled")
        return create_app(lava, settings, telegram_login(settings), lookup=registry)
    return create_app(billing_from_env(), settings, telegram_login(settings))
