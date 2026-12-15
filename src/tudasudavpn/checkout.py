"""Independent storefront that redirects to a YooKassa-hosted payment page."""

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
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from itsdangerous import BadData, URLSafeTimedSerializer
from joserfc.errors import JoseError
from sqlalchemy.dialects.postgresql import insert
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from tudasudavpn.bot_store import plans, users
from tudasudavpn.payments import (
    Billing,
    OrderConflict,
    PaymentError,
    billing_from_env,
    https_url,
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


def create_app(billing: Billing, settings: CheckoutSettings, login) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware, secret_key=settings.session_key, session_cookie="__Host-vpn-checkout",
        max_age=3600, same_site="lax", https_only=True,
    )
    intents = URLSafeTimedSerializer(settings.session_key, salt="tudasudavpn-order-intent-v1")
    logout_csrf = URLSafeTimedSerializer(settings.session_key, salt="tudasudavpn-logout-v1")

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

    @app.get("/", response_class=HTMLResponse)
    def catalog(request: Request) -> HTMLResponse:
        if "user_id" not in request.session:
            return page("Доступ к VPN", '<p><a href="/auth/telegram">Войти через Telegram</a></p>')
        with billing.engine.connect() as db:
            allowed = can_purchase(db, request.session["user_id"])
            available = db.execute(sa.select(
                plans.c.id, plans.c.revision, plans.c.name, plans.c.duration_days,
                plans.c.price_kopecks,
            ).where(plans.c.published, plans.c.price_kopecks > 0).order_by(plans.c.id)).all()
            recent = db.execute(sa.select(orders.c.id, orders.c.plan_name).where(
                orders.c.user_id == request.session["user_id"],
            ).order_by(orders.c.created_at.desc(), orders.c.id.desc()).limit(5)).all()
        cards = []
        for plan in available if allowed else ():
            intent = intents.dumps([
                request.session["nonce"], str(uuid4()), plan.id, plan.revision,
            ])
            amount = plan.price_kopecks
            cards.append(
                f'<article><h2>{escape(plan.name)}</h2>'
                f'<p>{plan.duration_days} дн. · {amount // 100}.{amount % 100:02d} ₽</p>'
                f'<form method="post" action="/orders">'
                f'<input type="hidden" name="intent" value="{escape(intent)}">'
                f'<label>Промокод (если есть) <input name="promo_code" maxlength="32"></label><br>'
                f'<button type="submit">Перейти к оплате в ЮKassa</button></form></article>'
            )
        catalog_text = "".join(cards) or "<p>Доступных тарифов пока нет.</p>"
        if not allowed:
            catalog_text = "<p>Создание заказов для этого аккаунта недоступно.</p>"
        if recent:
            items = "".join(
                f'<li><a href="/orders/{row.id}">{escape(row.plan_name)}</a></li>' for row in recent
            )
            catalog_text += f"<h2>Последние заказы</h2><ul>{items}</ul>"
        logout = escape(logout_csrf.dumps(request.session["nonce"]))
        return page(
            "Тарифы", '<p>Тестовая оплата через ЮKassa</p>' + catalog_text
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
            return page("Вход не выполнен", '<p><a href="/">Попробовать ещё раз</a></p>',
                        status_code=400)
        user_id = (token.get("userinfo") or {}).get("id")
        if type(user_id) is not int or not 1 <= user_id <= 2**63 - 1:
            raise HTTPException(403, "Telegram account ID unavailable")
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
            raise HTTPException(403, "Invalid logout request")
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    @app.post("/orders")
    def start_order(
        request: Request, intent: str = Form(max_length=1024),
        promo_code: str | None = Form(default=None, max_length=32),
    ):
        if "user_id" not in request.session:
            raise HTTPException(401, "Telegram login required")
        try:
            nonce, raw_id, plan_id, revision = intents.loads(intent, max_age=INTENT_TTL)
            if not secrets.compare_digest(nonce, request.session["nonce"]):
                raise ValueError
            order_id = UUID(raw_id)
        except (BadData, TypeError, ValueError):
            raise HTTPException(403, "Invalid order intent") from None
        location = f"/orders/{order_id}"
        with billing.engine.connect() as db:
            if not can_purchase(db, request.session["user_id"]):
                raise HTTPException(403, "Customer unavailable")
        try:
            billing.create_order(
                order_id, request.session["user_id"], plan_id, revision,
                f"{settings.origin}{location}", promo_code=promo_code or None,
            )
        except OrderConflict:
            return page(
                "Заказ недоступен",
                '<p>Проверьте тариф и промокод.</p><p><a href="/">Посмотреть тарифы</a></p>',
                status_code=409,
            )
        try:
            order = billing.reconcile(order_id)
        except PaymentError:
            return RedirectResponse(location, status_code=303)
        if order["status"] == "pending" and order["checkout_url"]:
            return RedirectResponse(order["checkout_url"], status_code=303)
        return RedirectResponse(location, status_code=303)

    @app.get("/orders/{order_id}", response_class=HTMLResponse)
    def view_order(request: Request, order_id: UUID):
        if "user_id" not in request.session:
            return page("Заказ", '<p><a href="/auth/telegram">Войти через Telegram</a></p>',
                        status_code=401)
        order = billing.order(order_id)
        if order is None or order["user_id"] != request.session["user_id"]:
            raise HTTPException(404, "Order not found")
        status = {
            "creating": "Заказ создаётся. Обновите страницу через несколько секунд.",
            "pending": "Ожидаем подтверждения оплаты от ЮKassa.",
            "paid": "Оплата подтверждена. Статус VPN-доступа доступен в Telegram-боте.",
            "canceled": "Платёж отменён.",
            "review": "Заказ проверяется.",
        }[order["status"]]
        if order["refunded_kopecks"] == order["amount_kopecks"]:
            status = "Платёж полностью возвращён."
        elif order["refunded_kopecks"]:
            status = "Часть платежа возвращена. Доступ проверяется."
        content = f'<p>{escape(order["plan_name"])}</p><p>{status}</p>'
        if order["promo_code"]:
            discount = order["discount_kopecks"]
            content += (f'<p>Скидка {discount // 100}.{discount % 100:02d} ₽. '
                        f'Бонусные дни {order["promo_bonus_days"]}.</p>')
        with billing.engine.connect() as db:
            allowed = can_purchase(db, request.session["user_id"])
        if allowed and order["status"] == "pending" and order["checkout_url"]:
            content += f'<p><a href="{escape(order["checkout_url"])}">Открыть ЮKassa</a></p>'
        return page("Заказ", content)

    return app


def app_factory() -> FastAPI:
    settings = CheckoutSettings(
        os.environ["CHECKOUT_ORIGIN"], os.environ["CHECKOUT_SESSION_KEY"],
        os.environ["TELEGRAM_LOGIN_CLIENT_ID"], os.environ["TELEGRAM_LOGIN_CLIENT_SECRET"],
    )
    return create_app(billing_from_env(), settings, telegram_login(settings))
