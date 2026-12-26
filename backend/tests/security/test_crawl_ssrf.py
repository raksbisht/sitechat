"""
The crawler must not reach internal services, and crawl routes must require login.
"""
import socket
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.core.url_guard import BlockedUrlError, PublicOnlyResolver, check_url
from app.providers.database import MockDatabaseProvider
from app.routes.embed import generate_site_id
from app.services.crawler import MAX_REDIRECTS, CrawlerService

PAGE = "<html><head><title>T</title></head><body><main>" + "Internal secret. " * 20 + "</main></body></html>"


def dns(*ips):
    """Make every hostname resolve to these addresses."""
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {"hostname": host, "host": ip, "port": port, "proto": 0, "flags": 0,
             "family": socket.AF_INET6 if ":" in ip else socket.AF_INET}
            for ip in ips
        ]
    return patch("aiohttp.resolver.ThreadedResolver.resolve", resolve)


@pytest.fixture
def allow_private(monkeypatch):
    return lambda hosts: monkeypatch.setattr(settings, "CRAWL_ALLOWED_PRIVATE_HOSTS", hosts)


# ==================== check_url ====================

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://127.0.0.1:8080/",
    "http://127.0.0.1./",
    "http://127.1/",
    "http://2130706433/",
    "http://0.0.0.0/",
    "http://10.0.0.5/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://100.100.100.200/",
    "http://169.254.169.254/latest/meta-data/",
    "http://168.63.129.16/",
    "http://224.0.0.1/",
    "http://[::1]/",
    "http://[::]/",
    "http://[fe80::1]/",
    "http://[fd00:ec2::254]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[64:ff9b::7f00:1]/",
    "http://[2002:7f00:1::]/",
    "http://shop.example@evil.example/",
    "http://user:pass@example.com/",
    "file:///etc/passwd",
    "ftp://example.com/",
    "gopher://example.com/",
    "example.com",
    "not a url",
    "",
])
def test_check_url_blocks(url):
    with pytest.raises(BlockedUrlError):
        check_url(url)


@pytest.mark.parametrize("url", [
    "https://example.com/page?q=1",
    "http://example.com:8080/",
    "http://8.8.8.8/",
    "http://[2606:4700:4700::1111]/",
])
def test_check_url_allows_public(url):
    assert check_url(url).host


def test_allowlist_only_exempts_listed_hosts(allow_private):
    allow_private("10.0.0.5, Intranet.example")
    assert check_url("http://10.0.0.5/")
    with pytest.raises(BlockedUrlError):
        check_url("http://10.0.0.6/")


# ==================== DNS ====================

async def test_resolver_blocks_private_and_keeps_public():
    resolver = PublicOnlyResolver()
    with dns("127.0.0.1", "::1"):
        with pytest.raises(BlockedUrlError):
            await resolver.resolve("rebind.example")
    with dns("10.0.0.5", "8.8.8.8"):
        assert [r["host"] for r in await resolver.resolve("mixed.example")] == ["8.8.8.8"]


# ==================== Crawler against a real local server ====================

@pytest.fixture
async def internal_server():
    """A local server. Yields (port, list of paths requested)."""
    hits = []

    async def handle(request):
        hits.append(request.path)
        if request.path.startswith("/to/"):
            raise web.HTTPFound(request.query["url"])
        if request.path == "/loop":
            raise web.HTTPFound("/loop")
        return web.Response(text=PAGE, content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield site._server.sockets[0].getsockname()[1], hits
    await runner.cleanup()


async def crawl(url):
    crawler = CrawlerService()
    with patch("app.services.crawler.settings.CRAWL_DELAY", 0):
        pages = await crawler.crawl(url, max_pages=1)
    return pages, crawler.errors


async def test_crawl_refuses_literal_private_address(internal_server):
    port, hits = internal_server
    pages, errors = await crawl(f"http://127.0.0.1:{port}/")
    assert pages == [] and hits == []
    assert "private or reserved" in errors[0]


async def test_crawl_refuses_hostname_resolving_to_private_address(internal_server):
    port, hits = internal_server
    with dns("127.0.0.1"):
        pages, errors = await crawl(f"http://rebind.example:{port}/")
    assert pages == [] and hits == []
    assert "private or reserved" in errors[0]


async def test_crawl_refuses_redirect_to_private_address(internal_server, allow_private):
    port, hits = internal_server
    # "public.example" stands in for a public host that redirects inwards.
    allow_private("public.example")
    for target in (f"http://127.0.0.1:{port}/secret", f"http://rebind.example:{port}/secret"):
        hits.clear()
        with dns("127.0.0.1"):
            pages, errors = await crawl(f"http://public.example:{port}/to/x?url={target}")
        assert pages == [] and hits == ["/to/x"]
        assert "private or reserved" in errors[0]


async def test_crawl_follows_permitted_redirects(internal_server, allow_private):
    port, hits = internal_server
    allow_private("public.example")
    with dns("127.0.0.1"):
        pages, _ = await crawl(f"http://public.example:{port}/to/x?url=/final")
    assert len(pages) == 1 and hits == ["/to/x", "/final"]


async def test_crawl_stops_redirect_loops(internal_server, allow_private):
    port, hits = internal_server
    allow_private("public.example")
    with dns("127.0.0.1"):
        pages, _ = await crawl(f"http://public.example:{port}/loop")
    assert pages == [] and len(hits) == MAX_REDIRECTS + 1


# ==================== Route access ====================

START_CRAWL = ("POST", "/api/crawl")
ADMIN_CRAWL_ROUTES = [
    ("GET", "/api/crawl/status/abc"),
    ("GET", "/api/crawl/latest"),
    ("POST", "/api/crawl/reindex"),
    ("GET", "/api/crawl/pages"),
    ("DELETE", "/api/crawl/pages/http://example.com/"),
]
SITE_VIEW_ROUTES = [
    ("GET", "/api/sites/s1/crawl-schedule"),
    ("GET", "/api/sites/s1/crawl-history"),
    ("GET", "/api/sites/s1/crawl-status"),
]
SITE_MANAGE_ROUTES = [
    ("PUT", "/api/sites/s1/crawl-schedule"),
    ("POST", "/api/sites/s1/crawl-now"),
]


@pytest.fixture
async def client_as():
    """Build a client logged in as the given user, or logged out for None."""
    from app.main import app
    from app.routes.auth import require_auth

    db = MockDatabaseProvider()
    db.seed_site({"site_id": "s1", "url": "https://example.com", "user_id": "owner"})
    # As created by /api/embed/setup, where the ID comes from the URL.
    site_id = generate_site_id("https://example.com")
    db.seed_site({"site_id": site_id, "url": "https://example.com", "user_id": "owner"})
    # MockDatabaseProvider does not implement the crawl schedule methods.
    db.get_crawl_schedule = AsyncMock(return_value=None)
    db.update_crawl_schedule = AsyncMock()
    db.get_running_crawl_job = AsyncMock(return_value=None)
    db.get_crawl_history = AsyncMock(return_value=[])
    db.create_scheduled_crawl_job = AsyncMock(return_value="job1")
    with patch("app.routes.crawl.get_mongodb", AsyncMock(return_value=db)), \
         patch("app.routes.schedule.get_mongodb", AsyncMock(return_value=db)), \
         patch("app.routes.crawl._crawl_and_index", AsyncMock()) as run_crawl, \
         patch("app.routes.schedule._run_crawl_background", AsyncMock()):
        def build(user):
            app.dependency_overrides.clear()
            if user:
                app.dependency_overrides[require_auth] = lambda: user
            client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
            client.run_crawl = run_crawl
            return client
        yield build
        app.dependency_overrides.clear()


async def call(client, method, path):
    body = {"url": "https://example.com"} if path == "/api/crawl" else {}
    return (await client.request(method, path, json=body)).status_code


@pytest.mark.parametrize("method,path", [START_CRAWL] + ADMIN_CRAWL_ROUTES + SITE_VIEW_ROUTES + SITE_MANAGE_ROUTES)
async def test_crawl_routes_require_login(client_as, method, path):
    client = client_as(None)
    assert await call(client, method, path) == 401
    client.run_crawl.assert_not_called()


@pytest.mark.parametrize("method,path", ADMIN_CRAWL_ROUTES)
async def test_global_crawl_routes_are_admin_only(client_as, method, path):
    assert await call(client_as({"_id": "owner", "role": "user"}), method, path) == 403


async def test_owner_can_crawl_only_their_own_site(client_as):
    client = client_as({"_id": "owner", "role": "user"})
    assert await call(client, *START_CRAWL) == 200
    client.run_crawl.assert_called_once()
    r = await client.post("/api/crawl", json={"url": "https://example.com/other"})
    assert r.status_code == 403
    client.run_crawl.assert_called_once()


@pytest.mark.parametrize("user", [
    {"_id": "other", "role": "user"},
    {"_id": "ag", "role": "agent", "assigned_site_ids": [generate_site_id("https://example.com")]},
])
async def test_others_cannot_start_a_crawl(client_as, user):
    client = client_as(user)
    assert await call(client, *START_CRAWL) == 403
    client.run_crawl.assert_not_called()


async def test_admin_can_crawl_public_but_not_private_url(client_as):
    client = client_as({"_id": "a", "role": "admin"})
    assert await call(client, "POST", "/api/crawl") == 200
    client.run_crawl.assert_called_once()
    r = await client.post("/api/crawl", json={"url": "http://169.254.169.254/"})
    assert r.status_code == 400
    client.run_crawl.assert_called_once()


@pytest.mark.parametrize("method,path", SITE_VIEW_ROUTES + SITE_MANAGE_ROUTES)
async def test_site_crawl_routes_check_ownership(client_as, method, path):
    assert await call(client_as({"_id": "other", "role": "user"}), method, path) == 403
    assert await call(client_as({"_id": "owner", "role": "user"}), method, path) == 200


async def test_agents_can_view_but_not_start_crawls(client_as):
    agent = {"_id": "ag", "role": "agent", "assigned_site_ids": ["s1"]}
    for route in SITE_VIEW_ROUTES:
        assert await call(client_as(agent), *route) == 200
    for route in SITE_MANAGE_ROUTES:
        assert await call(client_as(agent), *route) == 403
