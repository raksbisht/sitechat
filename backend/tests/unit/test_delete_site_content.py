"""
Deleting a site removes its own content from the search index, and nothing else.
"""
from unittest.mock import AsyncMock, MagicMock, patch

from app.routes.sites import _delete_site_content


async def deleted_urls(site_id, site_url, indexed, remaining):
    db, indexer, store = AsyncMock(), AsyncMock(), MagicMock()
    db.db.sites.distinct.return_value = remaining
    store.get_urls.return_value = indexed
    with patch("app.routes.sites.get_indexer_service", return_value=indexer), \
         patch("app.routes.sites.get_vector_store", return_value=store):
        await _delete_site_content(db, site_id, site_url)
    return {call.args[0] for call in indexer.delete_page_index.await_args_list}


async def test_pages_and_documents_are_removed():
    indexed = {
        "https://shop.example", "https://shop.example/menu", "doc://s1/a",
        "https://shop.example.evil.example/", "https://other.example/", "doc://s2/b",
    }
    assert await deleted_urls("s1", "https://shop.example/", indexed, ["https://other.example"]) == {
        "https://shop.example", "https://shop.example/menu", "doc://s1/a",
    }


async def test_pages_of_an_overlapping_site_are_kept():
    indexed = {"https://shop.example/menu", "https://shop.example/blog/post"}
    assert await deleted_urls("s1", "https://shop.example", indexed, ["https://shop.example/blog"]) == {
        "https://shop.example/menu",
    }
