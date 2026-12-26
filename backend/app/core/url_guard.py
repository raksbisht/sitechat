"""
Destination checks for server-side requests to user-supplied URLs (SSRF protection).

A URL is checked in two places, and both are needed:
- `check_url` rejects bad schemes, embedded credentials and literal IP addresses.
  aiohttp skips the resolver for literal IPs, so they can only be caught here.
- `PublicOnlyResolver` drops non-public addresses when the connection is made. The
  addresses it returns are the ones connected to, so a hostname cannot pass a check
  and then resolve to something else (DNS rebinding).

Callers must turn off automatic redirects and run `check_url` on every hop.
"""
import ipaddress
import socket
from typing import Any, Dict, List, Union

from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver
from yarl import URL

from app.config import settings

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# Public-range address that Azure routes to an internal platform endpoint.
_BLOCKED_PUBLIC_IPS = {ipaddress.ip_address("168.63.129.16")}
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


class BlockedUrlError(ValueError):
    """The URL points somewhere the server must not fetch from."""


def _embedded_ipv4(ip: IPAddress) -> List[ipaddress.IPv4Address]:
    """IPv4 addresses that an IPv6 address may be translated to."""
    if ip.version == 4:
        return []
    found = [ip.ipv4_mapped, ip.sixtofour, *(ip.teredo or ())]
    if ip in _NAT64_PREFIX:
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return [v4 for v4 in found if v4 is not None]


def is_public_ip(ip: IPAddress) -> bool:
    """True if the address is on the public internet."""
    embedded = _embedded_ipv4(ip)
    if embedded:
        return all(is_public_ip(v4) for v4 in embedded)
    return ip.is_global and not ip.is_multicast and ip not in _BLOCKED_PUBLIC_IPS


def _is_allowed_private_host(host: str) -> bool:
    return host.lower().rstrip(".") in settings.crawl_allowed_private_hosts


def check_url(url: Union[str, URL]) -> URL:
    """Return the parsed URL, or raise BlockedUrlError if it must not be fetched."""
    try:
        # Parse with yarl because aiohttp does: both must agree on what the host is.
        parsed = URL(url)
        host = parsed.host
    except (ValueError, TypeError) as e:
        raise BlockedUrlError("URL is not valid") from e

    if parsed.scheme not in ("http", "https") or not host:
        raise BlockedUrlError("URL must start with http:// or https://")
    if parsed.user is not None or parsed.password is not None:
        raise BlockedUrlError("URL must not contain a username or password")
    if _is_allowed_private_host(host):
        return parsed

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if ":" in host or host.replace(".", "").isdigit():
            raise BlockedUrlError("URL is not valid") from None
        return parsed  # A hostname: PublicOnlyResolver checks it on connect.

    if not is_public_ip(ip):
        raise BlockedUrlError("URL points to a private or reserved address")
    return parsed


class PublicOnlyResolver(AbstractResolver):
    """DNS resolver that never returns private or reserved addresses."""

    def __init__(self) -> None:
        self._resolver = ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> List[Dict[str, Any]]:
        results = await self._resolver.resolve(host, port, family)
        if _is_allowed_private_host(host):
            return results
        public = [r for r in results if is_public_ip(ipaddress.ip_address(r["host"]))]
        if not public:
            raise BlockedUrlError("URL points to a private or reserved address")
        return public

    async def close(self) -> None:
        await self._resolver.close()


def is_page_of_site(url: str, site_url: str) -> bool:
    """Whether a URL is the site's own URL or lies below it."""
    # Require a boundary, so https://shop.example does not match https://shop.example.evil.test
    return bool(site_url) and (url == site_url or url.startswith((f"{site_url}/", f"{site_url}?", f"{site_url}#")))


def page_key(url: str) -> str:
    """The same for addresses of one page that differ only in the final slash."""
    path, _, query = url.partition("#")[0].partition("?")
    return f"{path.rstrip('/')}?{query}" if query else path.rstrip("/")
