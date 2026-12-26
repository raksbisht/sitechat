"""
Client addresses behind proxies, and when a login session ends.
"""
from unittest.mock import AsyncMock, patch

import pytest
from starlette.requests import Request

from app.core.security import get_client_ip
from app.providers.database import MockDatabaseProvider
from app.routes.handoff import _get_user_from_token
from app.services.auth import AuthService, ProfileUpdate, SiteOwnerUpdate, create_user_token


def client_ip(peer, **headers):
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return get_client_ip(Request({"type": "http", "client": (peer, 1), "headers": raw}))


def test_a_visitor_cannot_choose_their_address():
    assert client_ip("203.0.113.9", x_forwarded_for="1.2.3.4", x_real_ip="1.2.3.4") == "203.0.113.9"
    # The proxy adds the real address after whatever the visitor sent.
    assert client_ip("172.18.0.2", x_forwarded_for="1.2.3.4, 203.0.113.9") == "203.0.113.9"
    assert client_ip("10.0.0.1", x_forwarded_for="1.2.3.4, 203.0.113.9, 10.0.0.7") == "203.0.113.9"


def test_address_behind_a_proxy():
    assert client_ip("127.0.0.1", x_forwarded_for="203.0.113.9") == "203.0.113.9"
    assert client_ip("127.0.0.1", x_real_ip="203.0.113.9") == "203.0.113.9"
    assert client_ip("127.0.0.1") == "127.0.0.1"


@pytest.fixture
def db():
    db = MockDatabaseProvider()
    db.seed_user({"user_id": "u1", "email": "o@example.com", "name": "Owner", "role": "user"})
    return db


async def test_password_reset_ends_sessions(db):
    auth = AuthService(db)
    old = create_user_token(await db.get_user_by_id("u1"))
    assert await auth.get_user_by_token(old)

    user_id = (await auth.get_user_by_token(old))["_id"]
    updated = await auth.update_site_owner(user_id, SiteOwnerUpdate(password="Another!Pass1"))
    assert await auth.get_user_by_token(old) is None
    assert await auth.get_user_by_token(create_user_token(updated))


async def test_renaming_keeps_sessions(db):
    auth = AuthService(db)
    token = create_user_token(await db.get_user_by_id("u1"))
    await auth.update_profile("u1", ProfileUpdate(name="New Name"))
    assert await auth.get_user_by_token(token)


async def test_queue_stream_needs_the_new_admin_password(db):
    db.seed_user({"user_id": "a1", "email": "a@example.com", "name": "A", "role": "admin", "must_change_password": True})
    token = create_user_token(await db.get_user_by_id("a1"))
    with patch("app.routes.handoff.get_mongodb", AsyncMock(return_value=db)):
        assert await _get_user_from_token(token) is None
