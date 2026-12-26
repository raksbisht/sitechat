"""
Security utilities and middleware for the SiteChat application.
"""
import ipaddress
import re
import secrets
import html
from typing import Optional
from fastapi import Request, HTTPException, status
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from loguru import logger

from app.config import settings


# ===========================================
# Security Headers Middleware
# ===========================================

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to all responses."""
    
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        
        if settings.ENABLE_SECURITY_HEADERS:
            # Prevent clickjacking
            response.headers["X-Frame-Options"] = "DENY"
            
            # Prevent MIME type sniffing
            response.headers["X-Content-Type-Options"] = "nosniff"
            
            # Enable XSS protection
            response.headers["X-XSS-Protection"] = "1; mode=block"
            
            # Referrer policy
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            
            # Permissions policy
            response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
            
            # Content-Security-Policy for HTML pages: set CONTENT_SECURITY_POLICY in .env (see .env.example).
            if not request.url.path.startswith("/api/"):
                csp = settings.content_security_policy_non_api
                if csp:
                    response.headers["Content-Security-Policy"] = csp
            
            # Strict Transport Security (only in production with HTTPS)
            if settings.is_production:
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        
        return response


# ===========================================
# Request Validation Middleware
# ===========================================

class RequestValidationMiddleware(BaseHTTPMiddleware):
    """Validate and sanitize incoming requests."""
    
    MAX_CONTENT_LENGTH = 10 * 1024 * 1024  # 10MB
    
    async def dispatch(self, request: Request, call_next):
        # Check content length
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > self.MAX_CONTENT_LENGTH:
            return JSONResponse(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                content={"detail": "Request body too large"}
            )
        
        # Block suspicious user agents (basic bot protection)
        user_agent = request.headers.get("user-agent", "").lower()
        blocked_agents = ["sqlmap", "nikto", "nessus", "nmap"]
        if any(agent in user_agent for agent in blocked_agents):
            logger.warning(f"Blocked suspicious user agent: {user_agent} from {request.client.host}")
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Access denied"}
            )
        
        return await call_next(request)


# ===========================================
# CORS
# ===========================================

# What the widget loads and calls from a customer's website.
_WIDGET_PATHS = re.compile(
    r"/widget/.+"
    r"|/api/chat(/stream|/feedback)?"
    r"|/api/widget/[^/]+/triggers(/event)?"
    r"|/api/sites/[^/]+/(config|quick-prompts|business-hours|handoff/availability)"
    r"|/api/leads(/check/[^/]+/[^/]+)?"
    r"|/api/handoff(/[^/]+/(messages|abandon))?"
)


class WidgetCORSMiddleware:
    """
    CORS that lets the widget run on any website, so that adding a site needs no server change.
    
    Origins in CORS_ORIGINS can use the whole API. Other origins can only make the
    widget's own requests, which need no login, and never with cookies or a token.
    """
    
    def __init__(self, app, **cors_options):
        self.default = CORSMiddleware(app, **cors_options)
        self.widget = CORSMiddleware(
            app,
            allow_origins=["*"],
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )
    
    async def __call__(self, scope, receive, send):
        handler = self.default
        if scope["type"] == "http" and _WIDGET_PATHS.fullmatch(scope["path"]):
            origin = Headers(scope=scope).get("origin")
            if not origin or not self.default.is_allowed_origin(origin):
                handler = self.widget
        await handler(scope, receive, send)


# ===========================================
# Input Validation & Sanitization
# ===========================================

def sanitize_html(text: str) -> str:
    """Escape HTML characters to prevent XSS."""
    if not text:
        return text
    return html.escape(text)


def sanitize_input(text: str, max_length: int = 10000) -> str:
    """Sanitize user input."""
    if not text:
        return text
    
    # Truncate to max length
    text = text[:max_length]
    
    # Remove null bytes
    text = text.replace("\x00", "")
    
    # Normalize whitespace
    text = " ".join(text.split())
    
    return text


def validate_email(email: str) -> bool:
    """Validate email format."""
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(pattern, email))


WEAK_PASSWORDS = {
    "password", "12345678", "qwerty", "admin123", "letmein",
    "welcome", "password1", "123456789", "admin", "changeme",
}


def validate_password(password: str) -> tuple[bool, str]:
    """
    Validate password meets security requirements.
    Returns (is_valid, error_message)
    """
    if len(password) < settings.MIN_PASSWORD_LENGTH:
        return False, f"Password must be at least {settings.MIN_PASSWORD_LENGTH} characters"
    
    if settings.REQUIRE_PASSWORD_COMPLEXITY:
        if not re.search(r"[A-Z]", password):
            return False, "Password must contain at least one uppercase letter"
        if not re.search(r"[a-z]", password):
            return False, "Password must contain at least one lowercase letter"
        if not re.search(r"\d", password):
            return False, "Password must contain at least one digit"
    
    if password.lower() in WEAK_PASSWORDS:
        return False, "Password is too common. Please choose a stronger password"
    
    return True, ""


def generate_secure_token(length: int = 32) -> str:
    """Generate a cryptographically secure random token."""
    return secrets.token_urlsafe(length)


def generate_secure_secret(length: int = 64) -> str:
    """Generate a secure secret key."""
    return secrets.token_hex(length)


# ===========================================
# Security Checks
# ===========================================

def check_security_configuration() -> list[str]:
    """
    Check security configuration and return warnings.
    Call this at startup to alert about insecure settings.
    """
    warnings = []
    
    # Check JWT secret
    if not settings.is_jwt_secret_secure:
        warnings.append(
            "SECURITY WARNING: JWT_SECRET is using an insecure default. "
            "Set a strong secret (at least 32 characters) in production!"
        )
    
    # Check debug mode in production
    if settings.ENVIRONMENT == "production" and settings.DEBUG:
        warnings.append(
            "SECURITY WARNING: DEBUG=true in production environment. "
            "Set DEBUG=false for production!"
        )
    
    # Check CORS configuration
    if settings.CORS_ORIGINS == "*" and settings.is_production:
        warnings.append(
            "SECURITY WARNING: CORS allows all origins (*) in production. "
            "Restrict CORS_ORIGINS to specific domains!"
        )
    
    # Check admin password
    if settings.ADMIN_PASSWORD and settings.ADMIN_PASSWORD in ["admin123", "password", "admin"]:
        warnings.append(
            "SECURITY WARNING: Default admin password is weak. "
            "Set a strong ADMIN_PASSWORD or leave it empty to disable auto-creation!"
        )
    
    return warnings


def log_security_warnings():
    """Log security warnings at startup."""
    warnings = check_security_configuration()
    
    if warnings:
        logger.warning("=" * 60)
        logger.warning("SECURITY CONFIGURATION WARNINGS")
        logger.warning("=" * 60)
        for warning in warnings:
            logger.warning(warning)
        logger.warning("=" * 60)
    else:
        logger.info("Security configuration check passed")


# ===========================================
# Rate Limiting Helpers
# ===========================================

def _is_trusted_proxy(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in settings.trusted_proxy_networks)


def get_client_ip(request: Request) -> str:
    """
    Get the visitor's IP address.
    
    Anyone can send an X-Forwarded-For header, so it only counts when the request comes
    from a trusted proxy. Each proxy adds the address it was called from at the end, so
    the last address that is not itself a trusted proxy is the visitor's.
    """
    address = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(address):
        return address
    
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    if not forwarded:
        return request.headers.get("x-real-ip") or address
    for hop in reversed(forwarded):
        if not _is_trusted_proxy(hop):
            return hop
    return forwarded[0]


# ===========================================
# Widget Domain Validation
# ===========================================

def extract_domain_from_url(url: str) -> Optional[str]:
    """Extract domain from a URL or Referer/Origin header."""
    if not url:
        return None
    
    # Remove protocol
    if "://" in url:
        url = url.split("://", 1)[1]
    
    # Remove path, port, and query string
    domain = url.split("/")[0].split(":")[0].split("?")[0]
    
    return domain.lower() if domain else None


def match_domain_pattern(domain: str, pattern: str) -> bool:
    """
    Check if a domain matches a pattern.
    Supports wildcards like *.example.com
    """
    if not domain or not pattern:
        return False
    
    domain = domain.lower()
    pattern = extract_domain_from_url(pattern) or ""
    
    # Exact match
    if domain == pattern:
        return True
    
    # Wildcard match (*.example.com)
    if pattern.startswith("*."):
        # Get the base domain from pattern
        base_pattern = pattern[2:]  # Remove "*."
        
        # Check if domain ends with .base_pattern or equals base_pattern
        if domain == base_pattern:
            return True
        if domain.endswith("." + base_pattern):
            return True
    
    return False


def validate_widget_domain(
    request: Request,
    allowed_domains: list[str],
    enforce_validation: bool = False,
    require_referrer: bool = False
) -> tuple[bool, Optional[str]]:
    """
    Validate that a widget request comes from an allowed domain.
    
    Args:
        request: The incoming request
        allowed_domains: List of allowed domain patterns
        enforce_validation: If True, reject requests from non-whitelisted domains
        require_referrer: If True, require a valid Referer or Origin header
    
    Returns:
        (is_valid, error_message)
    """
    # Get origin or referer
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    
    # Extract domain
    request_domain = extract_domain_from_url(origin) or extract_domain_from_url(referer)
    
    # If no domain found and referrer is required
    if not request_domain:
        if require_referrer:
            return False, "Missing Origin or Referer header"
        # If not required and no domains configured, allow
        if not allowed_domains or not enforce_validation:
            return True, None
        return False, "Could not determine request origin"
    
    # If no domains configured, allow all
    if not allowed_domains:
        return True, None
    
    # Check against allowed domains
    for pattern in allowed_domains:
        if match_domain_pattern(request_domain, pattern):
            return True, None
    
    # Domain not in whitelist
    if enforce_validation:
        logger.warning(f"Widget request from unauthorized domain: {request_domain}")
        return False, f"Domain not authorized: {request_domain}"
    
    # Log warning but allow (soft enforcement)
    logger.info(f"Widget request from non-whitelisted domain: {request_domain}")
    return True, None


def get_request_origin(request: Request) -> Optional[str]:
    """Get the origin domain of a request."""
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    return extract_domain_from_url(origin) or extract_domain_from_url(referer)


# ===========================================
# SRI Hash Generation
# ===========================================

import hashlib
import base64


def generate_sri_hash(content: bytes, algorithm: str = "sha384") -> str:
    """
    Generate a Subresource Integrity (SRI) hash for content.
    
    Args:
        content: The file content as bytes
        algorithm: Hash algorithm (sha256, sha384, or sha512)
    
    Returns:
        SRI hash string like "sha384-abc123..."
    """
    if algorithm == "sha256":
        hash_func = hashlib.sha256
    elif algorithm == "sha384":
        hash_func = hashlib.sha384
    elif algorithm == "sha512":
        hash_func = hashlib.sha512
    else:
        raise ValueError(f"Unsupported algorithm: {algorithm}")
    
    digest = hash_func(content).digest()
    b64_hash = base64.b64encode(digest).decode("utf-8")
    
    return f"{algorithm}-{b64_hash}"


def generate_sri_hash_for_file(file_path: str, algorithm: str = "sha384") -> str:
    """Generate SRI hash for a file."""
    with open(file_path, "rb") as f:
        content = f.read()
    return generate_sri_hash(content, algorithm)
