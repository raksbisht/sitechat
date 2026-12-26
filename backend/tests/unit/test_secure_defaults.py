"""Settings that must be safe when an operator does not set them."""
from unittest.mock import patch

import pytest

from app.config import Settings, settings
from app.providers.database import MockDatabaseProvider
from app.services.auth import AuthService


@pytest.fixture
def make_settings(monkeypatch):
    for name in ("CONTENT_SECURITY_POLICY", "CORS_ORIGIN_REGEX", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    return lambda **values: Settings(_env_file=None, **values)


def test_content_security_policy_is_on_by_default(make_settings):
    policy = make_settings().content_security_policy_non_api

    assert policy and "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    # The dashboard loads Chart.js from this host.
    assert "https://cdn.jsdelivr.net" in policy


def test_content_security_policy_can_be_turned_off(make_settings):
    assert make_settings(CONTENT_SECURITY_POLICY="").content_security_policy_non_api is None


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_loopback_origins_are_not_trusted_when_deployed(make_settings, environment):
    assert make_settings(ENVIRONMENT=environment).cors_origin_regex is None


def test_loopback_origins_work_in_development(make_settings):
    assert "127" in make_settings(ENVIRONMENT="development").cors_origin_regex


def test_loopback_origins_can_be_configured(make_settings):
    configured = make_settings(ENVIRONMENT="production", CORS_ORIGIN_REGEX="^https://x$")
    assert configured.cors_origin_regex == "^https://x$"
    assert make_settings(ENVIRONMENT="development", CORS_ORIGIN_REGEX="").cors_origin_regex is None


@pytest.mark.parametrize("default_email_role", [None, "user"])
async def test_existing_admin_with_another_email_prevents_a_second_admin(default_email_role):
    db = MockDatabaseProvider()
    await db.create_user({"email": "old@sitechat.in", "name": "Old", "role": "admin", "must_change_password": False})
    if default_email_role:
        await db.create_user({"email": "new@example.com", "name": "N", "role": default_email_role})
    before = len(db._users)

    with patch.object(settings, "ADMIN_EMAIL", "new@example.com"), \
         patch.object(settings, "ADMIN_PASSWORD", "Str0ng!Passw0rd"):
        await AuthService(db).ensure_admin_exists()

    assert len(db._users) == before


async def test_first_admin_is_still_created():
    db = MockDatabaseProvider()
    with patch.object(settings, "ADMIN_EMAIL", "new@example.com"), \
         patch.object(settings, "ADMIN_PASSWORD", "Str0ng!Passw0rd"):
        await AuthService(db).ensure_admin_exists()

    assert [u["email"] for u in db._users.values()] == ["new@example.com"]
