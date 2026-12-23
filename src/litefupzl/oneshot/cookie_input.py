"""Shared parsing rules for the LITEFUPZL_COOKIES_JSON environment value.

Both the env loader and the redaction guard import this module so a cookie
value accepted at load time is guaranteed to be registered as a sensitive
literal at redaction time.
"""

from __future__ import annotations

import json
import re

_COOKIE_HEADER_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+=(.*)$")
_BARE_COOKIE_SPLIT_RE = re.compile(r"[\s,|]+")


def _parse_raw_cookie_lines(key: str, text: str) -> list[str]:
    cookies: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        header_match = _COOKIE_HEADER_RE.match(line)
        if header_match and (header_match.group(1).strip("=") or line.startswith("_t=")):
            cookies.append(line)
            continue
        tokens = [token for token in _BARE_COOKIE_SPLIT_RE.split(line) if token]
        cookies.extend(f"_t={token}" for token in tokens)
    if not cookies:
        raise ValueError(f"{key} must be valid JSON array or cookie string")
    return cookies


def parse_cookie_env_value(key: str, raw: str) -> list[str]:
    """Accept JSON cookie strings/arrays, cookie headers, or bare `_t` values."""
    text = raw.strip()
    if not text:
        raise ValueError(f"{key} must be valid JSON array or cookie string")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        if text[0] in "[{":
            raise ValueError(f"{key} must be valid JSON array or cookie string") from None
        return _parse_raw_cookie_lines(key, text)
    if isinstance(parsed, str):
        return _parse_raw_cookie_lines(key, parsed)
    if isinstance(parsed, list):
        cookies: list[str] = []
        for item in parsed:
            value = str(item).strip()
            if value:
                cookies.extend(_parse_raw_cookie_lines(key, value))
        return cookies
    raise ValueError(f"{key} must be a JSON array or cookie string")
