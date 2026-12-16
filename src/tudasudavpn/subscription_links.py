"""Stable, revocable bearer URLs serving the current acknowledged VPN profile."""

import base64
import os
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import urlsplit

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, Response
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tudasudavpn.bot_store import active_subscription, metadata, subscriptions, users
from tudasudavpn.config import branded_vless_uri, decrypt_vless_config
from tudasudavpn.content import Content
from tudasudavpn.payments import https_url

links = sa.Table(
    "vpn_subscription_links", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("token_digest", sa.LargeBinary(32), nullable=False, unique=True),
    sa.Column("encrypted_token", sa.LargeBinary(), nullable=False),
    sa.Column("revision", sa.BigInteger(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("octet_length(token_digest) = 32", name="ck_subscription_link_digest"),
    sa.CheckConstraint("revision > 0", name="ck_subscription_link_revision"),
)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
RESPONSE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class LinkConflict(Exception):
    """Subscription unavailable or link revision stale."""


@dataclass(frozen=True)
class SubscriptionLink:
    url: str = field(repr=False)
    revision: int


class SubscriptionLinks:
    def __init__(self, engine: AsyncEngine, cipher: Fernet, origin: str):
        parsed = urlsplit(https_url(origin))
        # Telegram's copy button accepts at most 256 characters.
        if origin != f"https://{parsed.netloc}" or len(origin) > 180:
            raise ValueError("VPN_SUBSCRIPTION_ORIGIN must be a short HTTPS origin")
        self.engine = engine
        self.cipher = cipher
        self.origin = origin

    async def get_or_issue(
        self, user_id: int, *, rotate_revision: int | None = None,
    ) -> SubscriptionLink:
        async with self.engine.begin() as db:
            user = (await db.execute(sa.select(users.c.blocked).where(
                users.c.id == user_id,
            ).with_for_update())).one_or_none()
            if user is None or user.blocked:
                raise LinkConflict
            current = (await db.execute(sa.select(links).where(
                links.c.user_id == user_id,
            ))).mappings().one_or_none()
            if current is None:
                available = await db.scalar(sa.select(sa.exists(sa.select(1).where(
                    subscriptions.c.user_id == user_id, active_subscription(),
                    subscriptions.c.encrypted_config.is_not(None),
                ))))
                if rotate_revision is not None or not available:
                    raise LinkConflict
            elif rotate_revision is None:
                try:
                    token = self.cipher.decrypt(bytes(current["encrypted_token"])).decode("ascii")
                except (InvalidToken, UnicodeDecodeError):
                    raise LinkConflict from None
                if not TOKEN.fullmatch(token) or sha256(token.encode()).digest() != bytes(
                    current["token_digest"],
                ):
                    raise LinkConflict
                return SubscriptionLink(f"{self.origin}/v1/subscriptions/{token}",
                                        current["revision"])
            elif current["revision"] != rotate_revision:
                raise LinkConflict
            token = secrets.token_urlsafe(32)
            raw_token = token.encode("ascii")
            revision = 1 if current is None else current["revision"] + 1
            values = {
                "token_digest": sha256(raw_token).digest(),
                "encrypted_token": self.cipher.encrypt(raw_token),
                "revision": revision,
            }
            if current is None:
                await db.execute(links.insert().values(user_id=user_id, **values))
            else:
                await db.execute(links.update().where(links.c.user_id == user_id).values(
                    updated_at=sa.func.now(), **values,
                ))
        return SubscriptionLink(f"{self.origin}/v1/subscriptions/{token}", revision)


def create_app(engine: AsyncEngine, config_cipher: Fernet) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/v1/subscriptions/{token}")
    async def subscription(token: str) -> Response:
        if TOKEN.fullmatch(token):
            async with engine.connect() as db:
                row = (await db.execute(sa.select(
                    subscriptions.c.encrypted_config, subscriptions.c.expires_at,
                ).select_from(subscriptions.join(
                    links, links.c.user_id == subscriptions.c.user_id,
                )).where(
                    links.c.token_digest == sha256(token.encode("ascii")).digest(),
                    active_subscription(),
                ))).one_or_none()
            uri = decrypt_vless_config(config_cipher, row.encrypted_config) if row else None
            if row is not None and uri is not None:
                title = await Content(engine).profile_title()
                branded = branded_vless_uri(uri, title).encode("ascii")
                header = "base64:" + base64.b64encode(title.encode("utf-8")).decode("ascii")
                return Response(
                    base64.b64encode(branded + b"\n"), media_type="text/plain",
                    headers={
                        **RESPONSE_HEADERS, "profile-title": header,
                        "profile-update-interval": "1",
                        "subscription-userinfo": (
                            "upload=0; download=0; total=0; "
                            f"expire={int(row.expires_at.timestamp())}"
                        ),
                    },
                )
        return Response(status_code=404, headers=RESPONSE_HEADERS)

    return app


def app_factory() -> FastAPI:
    if not os.environ.get("VPN_SUBSCRIPTION_ORIGIN"):
        raise RuntimeError("VPN subscription publishing is disabled")
    engine = create_async_engine(
        os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True,
    )
    return create_app(engine, Fernet(os.environ["VPN_CONFIG_KEY"]))
