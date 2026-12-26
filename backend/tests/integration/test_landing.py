"""Marketing landing and dashboard route serving."""

from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.core.security import generate_sri_hash_for_file
from app.routes import embed


@pytest.mark.asyncio
async def test_root_serves_marketing_landing(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert "data-sitechat-landing" in r.text
    assert "landing.css" in r.text
    assert "__SITE_URL__" not in r.text
    assert "__SITE_HOST__" not in r.text


@pytest.mark.asyncio
async def test_app_serves_dashboard(client):
    r = await client.get("/app")
    assert r.status_code == 200
    assert "data-sitechat-dashboard" in r.text
    assert "styles.css" in r.text
    assert "__SITE_URL__" not in r.text


@pytest.mark.asyncio
async def test_dashboard_alias_serves_dashboard(client):
    r = await client.get("/dashboard")
    assert r.status_code == 200
    assert "data-sitechat-dashboard" in r.text
    assert "__SITE_URL__" not in r.text


@pytest.fixture
def admin_email(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "ops@company.test")
    return settings.ADMIN_EMAIL


@pytest.mark.parametrize("environment,host", [
    ("production", "localhost"),
    ("development", "chat.company.test"),
])
async def test_login_page_does_not_reveal_admin_email(client, monkeypatch, admin_email, environment, host):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    r = await client.get("/login", headers={"host": host})
    assert r.status_code == 200
    assert admin_email not in r.text
    assert "Admin123!" not in r.text
    assert "__ADMIN_EMAIL__" not in r.text


async def test_login_page_shows_demo_login_in_local_development(client, monkeypatch, admin_email):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    r = await client.get("/login", headers={"host": "localhost:8000"})
    assert admin_email in r.text


def test_widget_hash_follows_the_file(tmp_path, monkeypatch):
    widget = tmp_path / "chatbot.js"
    widget.write_text("one")
    monkeypatch.setattr(embed, "_widget_path", lambda: str(widget))
    monkeypatch.setattr(embed, "_sri_hash_cache", {})
    first = embed.get_widget_sri_hash()
    assert embed.get_widget_sri_hash() == first

    widget.write_text("two, rebuilt")

    assert embed.get_widget_sri_hash() == generate_sri_hash_for_file(str(widget)) != first


async def test_landing_hides_demo_chat_without_its_site(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert "__sitechatEmbed" not in r.text
    assert "#live-demo" not in r.text
    assert "demo-chat" not in r.text
    assert "</html>" in r.text


async def test_landing_demo_chat_uses_the_configured_site(client, mock_database, monkeypatch):
    monkeypatch.setattr(settings, "LANDING_DEMO_SITE_ID", "mysite")
    mock_database.seed_site({"site_id": "mysite", "url": "https://example.com"})
    r = await client.get("/")
    assert "var siteId = 'mysite';" in r.text
    assert "__DEMO_SITE_ID__" not in r.text


async def test_landing_loads_when_the_database_is_down(client, monkeypatch):
    monkeypatch.setattr("app.main.get_mongodb", AsyncMock(side_effect=ConnectionError("down")))
    r = await client.get("/")
    assert r.status_code == 200
    assert "__sitechatEmbed" not in r.text


async def test_landing_pins_the_current_widget_file(client, mock_database):
    mock_database.seed_site({"site_id": settings.LANDING_DEMO_SITE_ID, "url": "https://sitechat.in"})
    r = await client.get("/")
    assert "__WIDGET_SRI__" not in r.text
    assert embed.get_widget_sri_hash() in r.text
