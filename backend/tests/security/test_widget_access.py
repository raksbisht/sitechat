"""
A site's Security settings are applied to its widget's requests.
"""
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.core.widget_access import check_widget_chat, check_widget_origin


def request(**headers):
    headers = {"host": "chat.example", **headers}
    return Request({"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]})


def site(**security):
    db = AsyncMock()
    db.get_site.return_value = {"site_id": "s1", "config": {"security": security}}
    return db


ENFORCED = {"allowed_domains": ["shop.example", "*.shop.example", "localhost:3000"], "enforce_domain_validation": True}


@pytest.mark.parametrize("headers", [
    {"origin": "https://shop.example"}, {"origin": "https://www.shop.example"},
    {"referer": "https://shop.example/cart"}, {"origin": "http://localhost:3000"},
    {"origin": "https://chat.example"},  # The dashboard's own preview
])
async def test_allowed_websites(headers):
    await check_widget_origin(request(**headers), site(**ENFORCED), "s1")


@pytest.mark.parametrize("headers", [
    {"origin": "https://evil.example"}, {"origin": "https://shop.example.evil.example"},
    {"origin": "https://evil.example", "referer": "https://shop.example/"}, {"origin": "null"}, {},
])
async def test_other_websites_are_refused(headers):
    with pytest.raises(HTTPException) as e:
        await check_widget_origin(request(**headers), site(**ENFORCED), "s1")
    assert e.value.status_code == 403


async def test_domains_only_count_when_enforced():
    db = site(allowed_domains=["shop.example"])
    await check_widget_origin(request(origin="https://evil.example"), db, "s1")
    await check_widget_origin(request(), db, "s1")


async def test_missing_referrer_is_refused_when_required():
    db = site(require_referrer=True)
    await check_widget_origin(request(origin="https://any.example"), db, "s1")
    with pytest.raises(HTTPException):
        await check_widget_origin(request(), db, "s1")


async def test_each_chat_has_its_own_message_limit():
    db = site(rate_limit_per_session=2)
    for _ in range(2):
        await check_widget_chat(request(), db, "s1", "limit-a")
    with pytest.raises(HTTPException) as e:
        await check_widget_chat(request(), db, "s1", "limit-a")
    assert e.value.status_code == 429
    await check_widget_chat(request(), db, "s1", "limit-b")
