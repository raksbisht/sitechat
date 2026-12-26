"""
The widget works on any website, and other websites get nothing beyond it.
"""
import pytest
from httpx import ASGITransport, AsyncClient

SHOP = "https://shop.example"
DASHBOARD = "http://localhost:3000"


@pytest.fixture
def client():
    from app.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def preflight(client, path, method, origin, headers="content-type"):
    return await client.options(path, headers={
        "Origin": origin,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": headers,
    })


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/chat"),
    ("POST", "/api/chat/feedback"),
    ("GET", "/api/sites/s1/config"),
    ("GET", "/api/widget/s1/triggers"),
    ("POST", "/api/widget/s1/triggers/event"),
    ("POST", "/api/leads"),
    ("GET", "/api/leads/check/s1/c1"),
    ("GET", "/api/sites/s1/handoff/availability"),
    ("POST", "/api/handoff"),
    ("POST", "/api/handoff/h1/messages"),
    ("POST", "/api/handoff/h1/abandon"),
])
async def test_widget_requests_work_from_any_website(client, method, path):
    r = await preflight(client, path, method, SHOP)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers


async def test_widget_script_can_be_loaded_with_an_integrity_hash(client):
    r = await client.get("/widget/chatbot.js", headers={"Origin": SHOP})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("method,path,headers", [
    ("PUT", "/api/sites/s1/config", "content-type"),
    ("GET", "/api/sites/s1/config", "authorization"),
    ("GET", "/api/sites", "authorization"),
    ("GET", "/api/chat/history/c1", "authorization"),
    ("GET", "/api/sites/s1/leads", "authorization"),
    ("POST", "/api/handoff/h1/agent-message", "content-type"),
    ("DELETE", "/api/admin/clear-all", "authorization"),
])
async def test_other_websites_cannot_use_the_rest(client, method, path, headers):
    assert (await preflight(client, path, method, SHOP, headers)).status_code == 400


async def test_configured_origins_can_use_the_whole_api(client):
    r = await preflight(client, "/api/sites/s1/config", "PUT", DASHBOARD, "authorization")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == DASHBOARD
