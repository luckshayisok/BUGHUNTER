"""Recognise a site telling the audit to slow down or go away.

A 429 reply or a bot-protection challenge says something about the audit, not about the page: people
opening the same page see it normally. Such replies are never reported as bugs, and the audit backs
off instead of trying to get around them.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Mapping
from urllib.parse import urlsplit

MAX_RETRY_AFTER_S = 120.0  # a site asking for a longer break than this isn't asked again
LIMIT_ERROR = "the site limited the audit"


def is_limit_reply(status: int | None, headers: Mapping[str, str]) -> bool:
    """429 Too Many Requests, or a Cloudflare challenge page (any status, marked by its header)."""
    return status == 429 or headers.get("cf-mitigated", "").strip().lower() == "challenge"


def is_protection_url(url: str) -> bool:
    """Cloudflare's own addresses: decoy pages for crawlers, challenges, and hidden email addresses.

    They aren't part of the site, and its script turns the email ones back into mailto: links.
    """
    try:
        return "/cdn-cgi/" in urlsplit(url).path.lower() + "/"
    except ValueError:
        return False


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    """The wait a Retry-After header asks for (it holds seconds or a date), or None without a usable one."""
    value = headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


class SiteLimited(Exception):
    """The site limited a page opened in the browser. Carries the reply's headers."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        super().__init__(LIMIT_ERROR)
        self.headers = headers
