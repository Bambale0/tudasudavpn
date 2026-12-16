import asyncio
import base64
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import metadata, subscriptions, users
from tudasudavpn.content import PROFILE_TITLE, Content
from tudasudavpn.subscription_links import LinkConflict, SubscriptionLinks, create_app, links


def test_stable_link_reissue_expiry_rotation_and_block():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"sub_link_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        config_cipher = Fernet(Fernet.generate_key())
        origin = "https://vpn.example.invalid"
        service = SubscriptionLinks(isolated, Fernet(Fernet.generate_key()), origin)
        app = create_app(isolated, config_cipher)
        current = b"vless://synthetic-one@vpn.example.invalid:443?security=reality#Old"
        replacement = b"vless://synthetic-two@vpn.example.invalid:443"
        expiry = datetime.now(timezone.utc) + timedelta(days=1)
        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(metadata.create_all)
                await db.execute(users.insert(), [{"id": 101}, {"id": 102}])
                await db.execute(subscriptions.insert().values(
                    user_id=101, plan_name="Example", expires_at=expiry,
                    encrypted_config=config_cipher.encrypt(current),
                ))
            with pytest.raises(LinkConflict):
                await service.get_or_issue(102)
            first, same = await asyncio.gather(service.get_or_issue(101), service.get_or_issue(101))
            assert first == same
            token = urlsplit(first.url).path.split("/")[-1].encode()
            async with isolated.connect() as db:
                row = (await db.execute(sa.select(links))).mappings().one()
                assert len(row["token_digest"]) == 32
                assert token not in bytes(row["encrypted_token"])
            async with httpx.AsyncClient(
                base_url=origin, transport=httpx.ASGITransport(app=app),
            ) as client:
                response = await client.get(first.url)
                assert response.status_code == 200
                assert "no-store" in response.headers["cache-control"]
                uri = base64.b64decode(response.content).decode("ascii").strip()
                assert uri.partition("#")[0] == current.decode().partition("#")[0]
                assert unquote(urlsplit(uri).fragment) == PROFILE_TITLE
                assert response.headers["profile-title"].startswith("base64:")
                title = base64.b64decode(response.headers["profile-title"][7:]).decode()
                assert title == PROFILE_TITLE
                assert response.headers["subscription-userinfo"] == (
                    f"upload=0; download=0; total=0; expire={int(expiry.timestamp())}"
                )
                assert response.headers["profile-update-interval"] == "1"
                async with isolated.begin() as db:
                    await db.execute(subscriptions.update().values(encrypted_config=None))
                assert (await client.get(first.url)).status_code == 404
                async with isolated.begin() as db:
                    await db.execute(subscriptions.update().values(
                        encrypted_config=config_cipher.encrypt(replacement),
                        expires_at=expiry + timedelta(days=30),
                    ))
                response = await client.get(first.url)
                uri = base64.b64decode(response.content).decode("ascii").strip()
                assert uri.partition("#")[0] == replacement.decode()
                assert unquote(urlsplit(uri).fragment) == PROFILE_TITLE
                renewed = expiry + timedelta(days=30)
                assert response.headers["subscription-userinfo"] == (
                    f"upload=0; download=0; total=0; expire={int(renewed.timestamp())}"
                )
                assert response.headers["profile-update-interval"] == "1"
                # The same link and key retain their identity when display copy changes.
                await Content(isolated).set(999, "profile_title", 0, "New title 🇩🇪")
                response = await client.get(first.url)
                uri = base64.b64decode(response.content).decode("ascii").strip()
                assert uri.partition("#")[0] == replacement.decode()
                assert unquote(urlsplit(uri).fragment) == "New title 🇩🇪"
                assert base64.b64decode(response.headers["profile-title"][7:]).decode() == (
                    "New title 🇩🇪"
                )
                await Content(isolated).set(999, "profile_title", 1, None)
                assert await Content(isolated).profile_title() == PROFILE_TITLE
                rotated = await service.get_or_issue(101, rotate_revision=first.revision)
                assert rotated.url != first.url
                with pytest.raises(LinkConflict):
                    await service.get_or_issue(101, rotate_revision=first.revision)
                assert (await client.get(first.url)).status_code == 404
                assert (await client.get(rotated.url)).status_code == 200
                async with isolated.begin() as db:
                    await db.execute(subscriptions.update().values(expires_at=sa.func.now()))
                assert (await client.get(rotated.url)).status_code == 404
                async with isolated.begin() as db:
                    await db.execute(subscriptions.update().values(expires_at=expiry))
                    await db.execute(users.update().where(users.c.id == 101).values(blocked=True))
                assert (await client.get(rotated.url)).status_code == 404
        finally:
            async with engine.begin() as db:
                await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            await engine.dispose()

    asyncio.run(scenario())
