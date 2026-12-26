"""
Applies a site's Security settings to requests from its chat widget.

Browsers always say which website a request comes from, so this keeps other websites
from using a site's widget. A program that is not a browser can claim any origin.
"""
from typing import Optional
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from limits import RateLimitItemPerMinute
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from app.config import settings
from app.core.security import validate_widget_domain
from app.models.schemas import SiteSecurityConfig

_session_limiter = MovingWindowRateLimiter(MemoryStorage())


def _is_own_page(request: Request) -> bool:
    """Whether the request comes from this app's own pages, such as the dashboard's live preview."""
    page = request.headers.get("origin") or request.headers.get("referer") or ""
    host = urlsplit(page).netloc.lower()
    return bool(host) and host in (request.headers.get("host", "").lower(), urlsplit(settings.SITE_URL).netloc.lower())


async def check_widget_origin(request: Request, mongodb, site_id: Optional[str]) -> Optional[SiteSecurityConfig]:
    """
    Refuse a widget request from a website that the site's settings do not allow.
    
    Returns the site's security settings, or None if there is no such site.
    """
    site = await mongodb.get_site(site_id) if site_id else None
    if not site:
        return None
    security = SiteSecurityConfig(**((site.get("config") or {}).get("security") or {}))
    if not _is_own_page(request):
        allowed, error = validate_widget_domain(
            request,
            security.allowed_domains,
            enforce_validation=security.enforce_domain_validation,
            require_referrer=security.require_referrer,
        )
        if not allowed:
            raise HTTPException(status_code=403, detail=error)
    return security


async def check_widget_chat(request: Request, mongodb, site_id: Optional[str], session_id: str) -> None:
    """Like check_widget_origin, and also limits how many messages one chat may send per minute."""
    security = await check_widget_origin(request, mongodb, site_id)
    if security and not _session_limiter.hit(
        RateLimitItemPerMinute(security.rate_limit_per_session), site_id, session_id
    ):
        raise HTTPException(status_code=429, detail="Too many messages. Please wait a minute and try again.")
