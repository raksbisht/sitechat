"""
After a re-crawl, chat must only know what the website says now.

These tests crawl a real local web server into a real FAISS store.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document

from app.config import settings
from app.database.vector_store import VectorStore
from app.services.site_crawl import run_crawl_job
from tests.unit.test_site_scoped_answers import WordEmbeddings


def text(words):
    return f"{words}. " + "Filler text so that the page is long enough to be worth storing. " * 3


@pytest.fixture
def store(tmp_path):
    vs = VectorStore()
    vs.index_path = str(tmp_path / "index")
    vs.embeddings = WordEmbeddings()
    vs.vector_store = FAISS.from_texts(["Initial document"], vs.embeddings, metadatas=[{"source": "init"}])
    vs._initialized = True
    return vs


@pytest.fixture
async def website():
    """A local website: `pages` maps a path to (body text, linked paths), `status` overrides the response code."""
    pages, status = {}, {}

    async def handle(request):
        code = status.get(request.path, 200 if request.path in pages else 404)
        body, links = pages.get(request.path, ("", []))
        anchors = "".join(f'<a href="{link}">link</a>' for link in links)
        return web.Response(status=code, text=f"<main>{body}{anchors}</main>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", pages=pages, status=status)
    await runner.cleanup()


@pytest.fixture
def mongodb():
    crawled = {}
    db = SimpleNamespace(pages=crawled, update_crawl_job=AsyncMock())

    async def save_page(url, **_):
        crawled[url] = len(crawled)

    async def delete_page(url):
        return crawled.pop(url, None) is not None

    async def get_last_crawled(urls):
        return {url: crawled[url] for url in urls if url in crawled}

    db.save_page, db.delete_page, db.get_last_crawled = save_page, delete_page, get_last_crawled
    return db


@pytest.fixture
def crawl(store, mongodb, website):
    """Crawl the website and return the outcome recorded on the job."""
    async def run(url=None, max_pages=50, **patterns):
        mongodb.update_crawl_job.reset_mock()
        await run_crawl_job("job", url or website.url, max_pages, **patterns)
        return mongodb.update_crawl_job.await_args.kwargs

    get_db = AsyncMock(return_value=mongodb)
    with patch("app.services.site_crawl.get_mongodb", get_db), \
         patch("app.services.indexer.get_mongodb", get_db), \
         patch("app.services.crawler.get_mongodb", get_db), \
         patch("app.services.site_crawl.get_vector_store", return_value=store), \
         patch("app.services.indexer.get_vector_store", return_value=store), \
         patch.object(settings, "CRAWL_ALLOWED_PRIVATE_HOSTS", "127.0.0.1"), \
         patch.object(settings, "CRAWL_DELAY", 0):
        yield run


def known(store):
    """Everything in the store as one string."""
    docs = [store.vector_store.docstore.search(i) for i in store.vector_store.index_to_docstore_id.values()]
    assert store.vector_store.index.ntotal == len(docs)
    return " ".join(doc.page_content for doc in docs)


async def test_a_changed_page_replaces_its_old_version(crawl, store, website):
    website.pages["/"] = (text("Croissant 3.25"), [])
    await crawl()
    website.pages["/"] = (text("Croissant 3.95"), [])
    result = await crawl()

    assert "3.95" in known(store) and "3.25" not in known(store)
    assert result == {"status": "completed", "pages_crawled": 1, "pages_indexed": 1}


async def test_the_change_survives_a_restart(crawl, store, website):
    website.pages["/"] = (text("Croissant 3.25"), [])
    await crawl()
    website.pages["/"] = (text("Croissant 3.95"), [])
    await crawl()

    store.vector_store = FAISS.load_local(
        store.index_path, store.embeddings, allow_dangerous_deserialization=True
    )
    assert "3.95" in known(store) and "3.25" not in known(store)


@pytest.mark.parametrize("still_linked", [True, False])
@pytest.mark.parametrize("code", [404, 410])
async def test_a_deleted_page_is_forgotten(crawl, store, mongodb, website, still_linked, code):
    website.pages.update({"/": (text("Home"), ["/sale"]), "/sale": (text("Coupon SUNNY"), [])})
    await crawl()
    assert "SUNNY" in known(store)

    del website.pages["/sale"]
    website.status["/sale"] = code
    website.pages["/"] = (text("Home"), ["/sale"] if still_linked else [])
    await crawl()
    assert "SUNNY" not in known(store) and "Home" in known(store)
    assert f"{website.url}/sale" not in mongodb.pages


async def test_pages_beyond_the_page_limit_are_kept_and_updated(crawl, store, website):
    website.pages.update({"/": (text("Home"), ["/prices"]), "/prices": (text("Croissant 3.25"), [])})
    await crawl()
    website.pages["/prices"] = (text("Croissant 3.95"), [])
    await crawl(max_pages=1)
    assert "3.95" in known(store) and "3.25" not in known(store)


@pytest.mark.parametrize("code", [403, 429, 500, 503])
async def test_a_page_with_a_temporary_problem_is_kept(crawl, store, website, code):
    website.pages.update({"/": (text("Home"), ["/prices"]), "/prices": (text("Croissant 3.25"), [])})
    await crawl()
    website.status["/prices"] = code
    await crawl()
    assert "3.25" in known(store)


@pytest.mark.parametrize("code", [404, 503])
async def test_nothing_is_removed_when_the_whole_website_is_down(crawl, store, website, code):
    website.pages["/"] = (text("Home"), [])
    await crawl()
    website.status["/"] = code
    result = await crawl()
    assert result["status"] == "failed" and "Home" in known(store)


async def test_a_page_left_out_by_the_patterns_is_kept_until_it_is_deleted(crawl, store, website):
    website.pages.update({"/": (text("Home"), ["/news"]), "/news": (text("Old news"), [])})
    await crawl()
    website.pages["/news"] = (text("Fresh news"), [])
    await crawl(exclude_patterns=["/news"])
    assert "Old news" in known(store)
    del website.pages["/news"]
    await crawl(exclude_patterns=["/news"])
    assert "Old news" not in known(store)


async def test_include_patterns_still_follow_the_start_pages_links(crawl, store, website):
    website.pages.update({"/": (text("Home"), ["/blog/1", "/about"]), "/blog/1": (text("Post"), []),
                          "/about": (text("About"), [])})
    result = await crawl(include_patterns=["/blog/*"])
    assert result["status"] == "completed" and result["pages_indexed"] == 1
    assert "Post" in known(store) and "Home" not in known(store) and "About" not in known(store)


async def test_other_sites_and_uploaded_documents_are_not_touched(crawl, store, website):
    website.pages["/shop"] = (text("Shop"), [])
    others = [f"{website.url}/shopping", "http://other.example/", "doc://site/1"]
    store.add_documents([Document(page_content=url, metadata={"url": url}) for url in others])
    await crawl(url=f"{website.url}/shop")
    assert all(url in known(store) for url in others)


def test_deleting_needs_an_exact_match(store):
    store.add_documents([
        Document(page_content="one", metadata={"url": "doc://a/1"}),
        Document(page_content="ten", metadata={"url": "doc://a/10"}),
    ])
    assert store.delete_by_metadata({"url": "doc://a/1"}) == 1
    assert store.delete_by_metadata({"url": "doc://a/1"}) == 0
    assert "ten" in known(store) and "one" not in known(store)
    with pytest.raises(ValueError):
        store.delete_by_metadata({})


async def test_only_pages_below_the_entered_address_are_crawled(crawl, store, website):
    website.pages.update({
        "/about": (text("About us"), ["/about/team", "/shop", "/about-old"]),
        "/about/team": (text("Our team"), ["/"]),
        "/shop": (text("SHOP"), []), "/about-old": (text("OLD"), []), "/": (text("HOME"), []),
    })
    result = await crawl(f"{website.url}/about")

    assert result["pages_crawled"] == 2
    assert "Our team" in known(store)
    assert not any(word in known(store) for word in ("SHOP", "OLD", "HOME"))


async def test_a_page_is_stored_once_with_or_without_the_final_slash(crawl, store, website):
    website.pages.update({"/": (text("Home"), ["/", "/menu", "/menu/"]), "/menu": (text("Menu"), []), "/menu/": (text("Menu"), [])})
    result = await crawl()

    assert result["pages_crawled"] == 2
    assert len(store.get_urls()) == 2


async def test_a_page_stored_twice_by_an_earlier_crawl_is_cleaned_up(crawl, store, mongodb, website):
    website.pages["/"] = (text("Old home"), [])
    await crawl(f"{website.url}/")
    website.pages["/"] = (text("New home"), ["/"])
    await crawl(website.url)

    assert store.get_urls() == {website.url} == set(mongodb.pages)
    assert "Old home" not in known(store)
