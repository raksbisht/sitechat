"""
Only the routes the widget and public pages need may be used without logging in.
"""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.providers.database import MockDatabaseProvider
from app.routes.analytics import site_query

# Adding a route here makes it public. Think twice.
PUBLIC_ROUTES = {
    ("GET", "/"), ("GET", "/app"), ("GET", "/dashboard"), ("GET", "/demo"),
    ("GET", "/landing-neo"), ("GET", "/login"), ("GET", "/api"),
    ("GET", "/api/admin/health"),
    ("POST", "/api/auth/login"),
    ("GET", "/api/platform/whitelabel"),
    ("GET", "/api/documents/supported-types"),
    # Widget
    ("POST", "/api/chat"), ("POST", "/api/chat/stream"), ("POST", "/api/chat/feedback"),
    ("GET", "/api/sites/{site_id}/config"), ("GET", "/api/sites/{site_id}/quick-prompts"),
    ("GET", "/api/widget/{site_id}/triggers"), ("POST", "/api/widget/{site_id}/triggers/event"),
    ("POST", "/api/leads"), ("GET", "/api/leads/check/{site_id}/{session_id}"),
    ("GET", "/api/embed/status/{site_id}"), ("GET", "/api/embed/script/{site_id}"),
    ("GET", "/api/embed/security/{site_id}"),
    # Widget during a human handoff: the handoff ID is the credential
    ("POST", "/api/handoff"), ("GET", "/api/handoff/{handoff_id}"),
    ("GET", "/api/handoff/{handoff_id}/messages"), ("POST", "/api/handoff/{handoff_id}/messages"),
    ("POST", "/api/handoff/{handoff_id}/abandon"), ("GET", "/api/handoff/{handoff_id}/stream"),
    ("GET", "/api/sites/{site_id}/handoff/availability"), ("GET", "/api/sites/{site_id}/business-hours"),
    # Checks a token in the query string itself, because EventSource cannot send headers
    ("GET", "/api/handoff/queue/stream"),
}

OWNER = {"_id": "owner", "role": "user"}
OTHER = {"_id": "other", "role": "user"}
AGENT = {"_id": "ag", "role": "agent", "assigned_site_ids": ["s1"]}
OTHER_AGENT = {"_id": "ag2", "role": "agent", "assigned_site_ids": ["s2"]}
ADMIN = {"_id": "a", "role": "admin"}

ADMIN_ROUTES = [
    ("GET", "/api/admin/stats"), ("GET", "/api/admin/config"),
    ("POST", "/api/admin/clear-cache"), ("DELETE", "/api/admin/clear-all"),
    ("GET", "/api/chat/sessions"),
]
QA = "/api/sites/s1/qa"
QA_ROUTES = [
    ("GET", QA), ("POST", QA), ("GET", f"{QA}/stats"), ("GET", f"{QA}/q1"), ("PUT", f"{QA}/q1"),
    ("DELETE", f"{QA}/q1"), ("POST", f"{QA}/q1/toggle"), ("POST", f"{QA}/from-conversation"),
]
NOW = datetime(2026, 1, 1)
PAIR = {"id": "q1", "site_id": "s1", "question": "Q?", "answer": "A", "created_by": "owner",
        "created_at": NOW, "updated_at": NOW}


def walk(routes):
    """Every API route, including those in included routers."""
    for route in routes:
        if hasattr(route, "dependant"):
            yield route
        elif hasattr(route, "original_router"):
            yield from walk(route.original_router.routes)


def dependency_names(dependant):
    for dep in dependant.dependencies:
        yield getattr(dep.call, "__name__", "")
        yield from dependency_names(dep)


@pytest.fixture
def db():
    db = MockDatabaseProvider()
    db.seed_site({"site_id": "s1", "url": "https://one.example", "user_id": "owner"})
    db.seed_site({"site_id": "s2", "url": "https://two.example", "user_id": "other"})
    db.seed_conversation({"session_id": "c1", "site_id": "s1", "messages": [
        {"role": "user", "content": "Hi", "timestamp": NOW},
    ]})
    for name in ("get_qa_pair", "update_qa_pair", "create_qa_pair"):
        setattr(db, name, AsyncMock(return_value=PAIR))
    db.delete_qa_pair = AsyncMock(return_value=True)
    db.get_qa_pairs = AsyncMock(return_value=([], 0))
    db.get_qa_stats = AsyncMock(return_value={})
    db.db = MagicMock()
    return db


@pytest.fixture
def client_as(db):
    from app.main import app
    from app.routes.auth import require_auth

    async def get_db():
        return db

    def make(user):
        if user is None:
            app.dependency_overrides.pop(require_auth, None)
        else:
            app.dependency_overrides[require_auth] = lambda: user
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    with patch("app.routes.qa.get_mongodb", get_db), patch("app.routes.auth.get_mongodb", get_db), \
         patch("app.routes.triggers.get_mongodb", get_db), patch("app.routes.handoff.get_mongodb", get_db), \
         patch("app.routes.sites.get_mongodb", get_db), patch("app.routes.chat.get_mongodb", get_db), \
         patch("app.routes.admin.get_mongodb", get_db), patch("app.routes.analytics.get_mongodb", get_db), \
         patch("app.routes.qa.get_rag_engine"), patch("app.routes.admin.get_vector_store"):
        yield make
    app.dependency_overrides.clear()


def test_only_listed_routes_are_public():
    from app.main import app
    routes = list(walk(app.routes))
    assert len(routes) > 80
    public = {
        (method, route.path) for route in routes for method in route.methods
        if "require_auth" not in dependency_names(route.dependant)
    }
    assert public == PUBLIC_ROUTES


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
async def test_admin_routes_refuse_everyone_else(client_as, db, method, path):
    assert (await client_as(None).request(method, path)).status_code == 401
    for user in (OWNER, AGENT):
        assert (await client_as(user).request(method, path)).status_code == 403
    db.db.conversations.delete_many.assert_not_called()


@pytest.mark.parametrize("method,path", QA_ROUTES)
async def test_qa_routes_are_limited_to_the_site(client_as, db, method, path):
    assert (await client_as(None).request(method, path, json={})).status_code == 401
    for user in (OTHER, OTHER_AGENT):
        assert (await client_as(user).request(method, path, json={})).status_code == 403
    db.create_qa_pair.assert_not_called()
    db.update_qa_pair.assert_not_called()
    db.delete_qa_pair.assert_not_called()


TRIGGERS = "/api/sites/s1/triggers"
TRIGGER = {"name": "T", "message": "Hi", "conditions": [{"type": "time", "value": 5, "operator": "gte"}]}
TRIGGER_CHANGES = [
    ("POST", TRIGGERS, TRIGGER), ("PUT", f"{TRIGGERS}/cooldown?cooldown_ms=10000", None),
    ("PUT", f"{TRIGGERS}/t1", {"message": "New"}), ("DELETE", f"{TRIGGERS}/t1", None),
    ("POST", f"{TRIGGERS}/reorder", {"trigger_ids": ["t1"]}), ("POST", f"{TRIGGERS}/defaults", None),
]


@pytest.mark.parametrize("method,path,body", TRIGGER_CHANGES)
async def test_only_owner_and_admin_change_triggers(client_as, db, method, path, body):
    for user in (OTHER, AGENT, OTHER_AGENT):
        assert (await client_as(user).request(method, path, json=body)).status_code == 403
    before = await db.get_site_triggers("s1")
    assert before["triggers"] == []
    created = await client_as(OWNER).post(TRIGGERS, json=TRIGGER)
    assert created.status_code == 200
    response = await client_as(OWNER).request(method, path.replace("t1", created.json()["id"]), json=body)
    assert response.status_code == 200


@pytest.mark.parametrize("path", [TRIGGERS, "/api/analytics/triggers/s1"])
async def test_triggers_are_shown_to_site_members_only(client_as, path):
    for user in (OTHER, OTHER_AGENT):
        assert (await client_as(user).get(path)).status_code == 403
    assert (await client_as(AGENT).get(path)).status_code == 200


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/handoff/h1/full", None),
    ("PUT", "/api/handoff/h1/status", {"status": "resolved"}),
    ("POST", "/api/handoff/h1/agent-message", {"content": "Hi"}),
])
async def test_agents_cannot_use_a_colleagues_handoff(client_as, db, method, path, body):
    db.get_handoff_session = AsyncMock(return_value={
        "handoff_id": "h1", "site_id": "s1", "status": "active", "assigned_agent_id": "colleague"})
    db.update_handoff_status = db.add_handoff_message = AsyncMock(return_value={"status": "active"})
    assert (await client_as(AGENT).request(method, path, json=body)).status_code == 403
    db.update_handoff_status.assert_not_called()
    for user in (OWNER, ADMIN):
        assert (await client_as(user).request(method, path, json=body)).status_code == 200


async def test_handoff_status_must_be_known(client_as, db):
    db.get_handoff_session = AsyncMock(return_value={"handoff_id": "h1", "site_id": "s1", "status": "active"})
    response = await client_as(OWNER).put("/api/handoff/h1/status", json={"status": "banana"})
    assert response.status_code == 422


async def test_public_site_config_leaves_out_private_settings(client_as, db):
    await db.update_site("s1", {"config": {
        "appearance": {"chat_title": "Shop"}, "behavior": {"system_prompt": "SECRET"},
        "security": {"allowed_domains": ["one.example"]}}})
    for user in (None, OTHER):
        with patch("app.services.auth.AuthService.get_user_by_token", AsyncMock(return_value=user)):
            response = await client_as(None).get("/api/sites/s1/config", headers={"Authorization": "Bearer x"})
        assert response.json()["appearance"]["chat_title"] == "Shop"
        assert "SECRET" not in response.text and "one.example" not in response.text
    with patch("app.services.auth.AuthService.get_user_by_token", AsyncMock(return_value=OWNER)):
        response = await client_as(None).get("/api/sites/s1/config", headers={"Authorization": "Bearer x"})
    assert "SECRET" in response.text and "one.example" in response.text


@pytest.mark.parametrize("user", [OWNER, AGENT, ADMIN])
async def test_site_members_can_edit_qa(client_as, user):
    client = client_as(user)
    assert (await client.get(QA)).status_code == 200
    assert (await client.put(f"{QA}/q1", json={"answer": "New"})).status_code == 200


async def test_qa_cannot_be_made_from_another_sites_conversation(client_as, db):
    db.seed_conversation({"session_id": "c2", "site_id": "s2", "messages": [
        {"role": "user", "content": "Secret?"}, {"role": "assistant", "content": "Yes"},
    ]})
    body = {"session_id": "c2", "message_index": 1}
    r = await client_as(OWNER).post(f"{QA}/from-conversation", json=body)
    assert r.status_code == 404


async def test_chat_history_is_limited_to_the_site(client_as):
    path = "/api/chat/history/c1"
    assert (await client_as(None).get(path)).status_code == 401
    assert (await client_as(None).delete(path)).status_code == 401
    assert (await client_as(OTHER).get(path)).status_code == 403
    assert (await client_as(OTHER).delete(path)).status_code == 403
    assert (await client_as(AGENT).delete(path)).status_code == 403
    assert (await client_as(OWNER).get(path)).status_code == 200


@pytest.mark.parametrize("user,expected", [
    (ADMIN, {}),
    (OWNER, {"site_id": {"$in": ["s1"]}}),
    (AGENT, {"site_id": {"$in": ["s1"]}}),
    ({"_id": "new", "role": "user"}, {"site_id": {"$in": []}}),
])
async def test_analytics_cover_only_the_callers_sites(db, user, expected):
    with patch("app.routes.analytics.get_mongodb", AsyncMock(return_value=db)):
        assert await site_query(site_id=None, user=user) == expected


async def test_analytics_refuse_another_owners_site(client_as):
    path = "/api/analytics/overview?site_id=s1"
    assert (await client_as(None).get(path)).status_code == 401
    assert (await client_as(OTHER).get(path)).status_code == 403
