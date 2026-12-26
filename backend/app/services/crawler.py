"""
Web crawler service for scraping websites.
"""
import asyncio
import re
from contextlib import asynccontextmanager
from typing import List, Dict, Set, Optional
from urllib.parse import urljoin, urlparse
import aiohttp
from bs4 import BeautifulSoup
from loguru import logger

from app.config import settings
from app.core.url_guard import BlockedUrlError, PublicOnlyResolver, check_url, is_page_of_site, page_key
from app.database import get_mongodb

MAX_REDIRECTS = 10
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
GONE_STATUSES = (404, 410)


class CrawlerService:
    """Service for crawling websites and extracting content."""
    
    def __init__(self):
        self.visited_urls: Set[str] = set()
        self.pages: List[Dict] = []
        self.errors: List[str] = []
        self.gone_urls: Set[str] = set()
        self.job_id: Optional[str] = None
    
    async def crawl(
        self,
        start_url: str,
        max_pages: int = None,
        include_patterns: List[str] = None,
        exclude_patterns: List[str] = None,
        job_id: str = None
    ) -> List[Dict]:
        """
        Crawl a website starting from the given URL.
        
        Only the start URL and pages below it are crawled, because chat answers for a
        site use no other pages.
        
        Args:
            start_url: The starting URL to crawl
            max_pages: Maximum number of pages to crawl
            include_patterns: URL patterns to include (regex)
            exclude_patterns: URL patterns to exclude (regex)
            job_id: Crawl job ID for progress tracking
        
        Returns:
            List of crawled pages with content
        """
        self.visited_urls = set()
        self.pages = []
        self.errors = []
        self.gone_urls = set()
        self.job_id = job_id
        
        max_pages = max_pages or settings.MAX_PAGES
        include_patterns = include_patterns or []
        exclude_patterns = exclude_patterns or []
        
        # Compile regex patterns
        include_regex = [re.compile(p) for p in include_patterns] if include_patterns else None
        exclude_regex = [re.compile(p) for p in exclude_patterns] if exclude_patterns else None
        
        # Parse base domain
        parsed_start = urlparse(start_url)
        base_domain = f"{parsed_start.scheme}://{parsed_start.netloc}"
        
        site_url = start_url.rstrip("/")
        
        # Queue for BFS crawling
        queue = [start_url]
        fetched_keys: Set[str] = set()
        
        async with self._session() as session:
            while queue and len(self.pages) < max_pages:
                # Get next URL
                url = queue.pop(0)
                
                if url in self.visited_urls or page_key(url) in fetched_keys:
                    continue
                
                # Check patterns. The start page is fetched either way, for its links.
                wanted = self._should_crawl(url, include_regex, exclude_regex)
                if not wanted and url != start_url:
                    continue
                
                self.visited_urls.add(url)
                
                try:
                    # Fetch page
                    page_data = await self._fetch_page(session, url)
                    
                    if page_data:
                        fetched_keys.add(page_key(url))
                        if wanted:
                            self.pages.append(page_data)
                        
                        # Extract links and add to queue
                        links = self._extract_links(page_data["html"], base_domain, url)
                        for link in links:
                            if link not in self.visited_urls and is_page_of_site(link, site_url):
                                queue.append(link)
                        
                        logger.info(f"Crawled: {url} ({len(self.pages)}/{max_pages})")
                    
                    await self._report_progress()
                    
                    # Respect crawl delay
                    await asyncio.sleep(settings.CRAWL_DELAY)
                    
                except Exception as e:
                    error_msg = f"Error crawling {url}: {str(e)}"
                    self.errors.append(error_msg)
                    logger.error(error_msg)
        
        logger.info(f"Crawl complete. Total pages: {len(self.pages)}")
        return self.pages
    
    async def recheck(
        self,
        urls: List[str],
        include_patterns: List[str] = None,
        exclude_patterns: List[str] = None
    ) -> List[Dict]:
        """
        Fetch pages that an earlier crawl found and this one did not reach.
        
        Returns the pages that still exist and match the patterns. Pages the
        website no longer has are added to `gone_urls`.
        """
        include_regex = [re.compile(p) for p in include_patterns or []]
        exclude_regex = [re.compile(p) for p in exclude_patterns or []]
        pages = []
        
        async with self._session() as session:
            for url in urls:
                if url in self.visited_urls:
                    continue
                self.visited_urls.add(url)
                page_data = await self._fetch_page(session, url)
                if page_data and self._should_crawl(url, include_regex, exclude_regex):
                    pages.append(page_data)
                await self._report_progress()
                await asyncio.sleep(settings.CRAWL_DELAY)
        
        return pages
    
    async def _report_progress(self) -> None:
        """Record on the job how many pages were crawled, and that the crawl is still running."""
        if self.job_id:
            mongodb = await get_mongodb()
            await mongodb.update_crawl_job(self.job_id, pages_crawled=len(self.pages))
    
    def _session(self) -> aiohttp.ClientSession:
        """Open a session that can only connect to public addresses."""
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": "SiteChat-Crawler/1.0"},
            connector=aiohttp.TCPConnector(resolver=PublicOnlyResolver())
        )
    
    @asynccontextmanager
    async def _get(self, session: aiohttp.ClientSession, url: str):
        """GET a URL, following redirects by hand so that every hop is checked."""
        target = check_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            async with session.get(target, allow_redirects=False) as response:
                location = response.headers.get("Location")
                if response.status not in REDIRECT_STATUSES or not location:
                    yield response
                    return
            target = check_url(urljoin(str(target), location))
        raise aiohttp.ClientError("Too many redirects")
    
    async def _fetch_page(
        self,
        session: aiohttp.ClientSession,
        url: str
    ) -> Optional[Dict]:
        """Fetch a single page and extract content."""
        try:
            async with self._get(session, url) as response:
                if response.status == 403:
                    logger.warning(f"Access forbidden (403) for {url} - site may be blocking crawlers")
                    self.errors.append(f"Access forbidden: {url}")
                    return None
                elif response.status == 429:
                    logger.warning(f"Rate limited (429) for {url} - site has bot protection")
                    self.errors.append(f"Bot protection/rate limited: {url}")
                    return None
                elif response.status in GONE_STATUSES:
                    logger.info(f"HTTP {response.status} for {url} - page no longer exists")
                    self.gone_urls.add(url)
                    return None
                elif response.status != 200:
                    logger.debug(f"HTTP {response.status} for {url}")
                    return None
                
                content_type = response.headers.get("content-type", "")
                if "text/html" not in content_type:
                    return None
                
                html = await response.text()
                
                # Parse HTML
                soup = BeautifulSoup(html, "html.parser")
                
                # Remove unwanted elements
                for element in soup.find_all(["script", "style", "nav", "footer", "header", "aside"]):
                    element.decompose()
                
                # Extract title
                title = ""
                if soup.title:
                    title = soup.title.string or ""
                elif soup.find("h1"):
                    title = soup.find("h1").get_text(strip=True)
                
                # Extract main content
                main_content = soup.find("main") or soup.find("article") or soup.find("body")
                
                if main_content:
                    # Get text content
                    text = main_content.get_text(separator="\n", strip=True)
                    # Clean up whitespace
                    text = re.sub(r'\n{3,}', '\n\n', text)
                    text = re.sub(r' {2,}', ' ', text)
                else:
                    text = soup.get_text(separator="\n", strip=True)
                
                # Skip pages with very little content
                if len(text) < 100:
                    return None
                
                return {
                    "url": url,
                    "title": title.strip(),
                    "content": text,
                    "html": html,
                    "metadata": {
                        "content_length": len(text),
                        "word_count": len(text.split())
                    }
                }
                
        except BlockedUrlError as e:
            logger.warning(f"Refused to fetch {url}: {e}")
            self.errors.append(f"{e}: {url}")
            return None
        except Exception as e:
            logger.error(f"Error fetching {url}: {e}")
            return None
    
    def _extract_links(self, html: str, base_domain: str, current_url: str) -> List[str]:
        """Extract links from HTML."""
        soup = BeautifulSoup(html, "html.parser")
        links = []
        
        for anchor in soup.find_all("a", href=True):
            href = anchor["href"]
            
            # Skip empty, javascript, and anchor links
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            
            # Make absolute URL
            absolute_url = urljoin(current_url, href)
            parsed = urlparse(absolute_url)
            
            # Only include links from same domain
            if f"{parsed.scheme}://{parsed.netloc}" != base_domain:
                continue
            
            # Remove fragments
            clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            if parsed.query:
                clean_url += f"?{parsed.query}"
            
            # Skip file downloads
            if any(clean_url.lower().endswith(ext) for ext in [".pdf", ".jpg", ".png", ".gif", ".zip", ".mp4"]):
                continue
            
            links.append(clean_url)
        
        return list(set(links))
    
    def _should_crawl(
        self,
        url: str,
        include_regex: List[re.Pattern] = None,
        exclude_regex: List[re.Pattern] = None
    ) -> bool:
        """Check if URL should be crawled based on patterns."""
        # Check exclude patterns first
        if exclude_regex:
            for pattern in exclude_regex:
                if pattern.search(url):
                    return False
        
        # If include patterns specified, URL must match at least one
        if include_regex:
            return any(pattern.search(url) for pattern in include_regex)
        
        return True
    
    def get_stats(self) -> Dict:
        """Get crawl statistics."""
        return {
            "pages_crawled": len(self.pages),
            "urls_visited": len(self.visited_urls),
            "errors": len(self.errors),
            "error_messages": self.errors[:10]  # First 10 errors
        }
