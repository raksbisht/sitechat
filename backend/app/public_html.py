"""
Inject deployment settings into static HTML placeholders.
Templates use __SITE_URL__, __SITE_HOST__, __WIDGET_SRI__ and __DEMO_SITE_ID__ (only inside the
demo-chat blocks of the landing page) and __ADMIN_EMAIL__ (only inside the demo-login block of
the login page).
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Optional
from urllib.parse import urlparse

from app.config import settings

_DEMO_LOGIN_BLOCK = re.compile(r"[ \t]*<!-- demo-login:start.*?<!-- demo-login:end -->\n?", re.DOTALL)
_DEMO_CHAT_BLOCK = re.compile(r"[ \t]*<!-- demo-chat:start.*?<!-- demo-chat:end -->\n?", re.DOTALL)


def apply_public_html_placeholders(
    html: str,
    *,
    widget_sri: Optional[str] = None,
    demo_site_id: Optional[str] = None,
    show_demo_login: bool = False,
) -> str:
    base = (settings.SITE_URL or "").rstrip("/") or "http://localhost:8000"
    parsed = urlparse(base)
    host = parsed.netloc or "localhost"
    html = html.replace("__SITE_URL__", base)
    html = html.replace("__SITE_HOST__", host)
    if show_demo_login:
        html = html.replace("__ADMIN_EMAIL__", html_lib.escape(settings.ADMIN_EMAIL))
    else:
        html = _DEMO_LOGIN_BLOCK.sub("", html)
    if demo_site_id:
        html = html.replace("__DEMO_SITE_ID__", demo_site_id)
    else:
        html = _DEMO_CHAT_BLOCK.sub("", html)
    html = html.replace("__WIDGET_SRI__", widget_sri or "")
    return html
