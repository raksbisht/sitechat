"""
Crawls a website and brings the stored pages in line with it.
"""
from typing import Dict, List

from loguru import logger

from app.config import settings
from app.core.url_guard import is_page_of_site, page_key
from app.database import get_mongodb, get_vector_store
from app.services.crawler import CrawlerService
from app.services.indexer import IndexerService


async def run_crawl_job(
    job_id: str,
    url: str,
    max_pages: int,
    include_patterns: List[str] = None,
    exclude_patterns: List[str] = None
) -> None:
    """
    Crawl a website, index its pages, and record the outcome on the crawl job.
    
    Pages stored by an earlier crawl are updated or, if the website no longer
    has them, removed.
    """
    mongodb = await get_mongodb()
    crawler = CrawlerService()
    
    try:
        pages = await crawler.crawl(
            start_url=url,
            max_pages=max_pages,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            job_id=job_id
        )
        
        if not pages:
            # The whole site may be down, so the stored pages stay.
            error = _no_pages_error(crawler.errors)
            await mongodb.update_crawl_job(job_id, status="failed", error=error)
            logger.warning(f"Crawl job {job_id} found no pages at {url}: {error}")
            return
        
        indexer = IndexerService()
        stats = await indexer.index_pages(pages, job_id=job_id)
        
        # An earlier crawl may have stored a page twice, with and without the final slash.
        crawled = {page["url"] for page in pages}
        crawled_keys = {page_key(page_url) for page_url in crawled}
        for page_url in get_vector_store().get_urls():
            if page_key(page_url) in crawled_keys and page_url not in crawled:
                await indexer.delete_page_index(page_url)
        
        others = await _stored_pages_not_visited(url, crawler)
        await indexer.index_pages(await crawler.recheck(others, include_patterns, exclude_patterns))
        
        stored = get_vector_store().get_urls()
        gone = [page_url for page_url in crawler.gone_urls if page_url in stored]
        for page_url in gone:
            await indexer.delete_page_index(page_url)
        
        await mongodb.update_crawl_job(
            job_id,
            status="completed",
            pages_crawled=len(pages),
            pages_indexed=stats["indexed_pages"]
        )
        logger.info(f"Crawl job {job_id} completed for {url}: {stats}, removed {len(gone)} deleted pages")
    
    except Exception as e:
        logger.error(f"Crawl job {job_id} failed: {e}")
        await mongodb.update_crawl_job(job_id, status="failed", error=str(e))


async def _stored_pages_not_visited(site_url: str, crawler: CrawlerService) -> List[str]:
    """
    Return the site's stored pages that this crawl did not reach, for example
    because nothing links to them any more. The least recently crawled come
    first, up to MAX_PAGES of them.
    """
    site_url = site_url.rstrip("/")
    urls = [
        url for url in get_vector_store().get_urls()
        if is_page_of_site(url, site_url) and url not in crawler.visited_urls
    ]
    mongodb = await get_mongodb()
    last_crawled: Dict = await mongodb.get_last_crawled(urls)
    urls.sort(key=lambda url: (url in last_crawled, last_crawled.get(url)))
    return urls[:settings.MAX_PAGES]


def _no_pages_error(errors: List[str]) -> str:
    """Explain to the site owner why a crawl found nothing."""
    text = " ".join(errors).lower()
    if "bot protection" in text or "rate limited" in text:
        return "Site has bot protection - cannot crawl automatically"
    if "forbidden" in text:
        return "Site is blocking crawlers (403 Forbidden)"
    if errors:
        return f"No pages found: {errors[0]}"
    return "No pages found"
