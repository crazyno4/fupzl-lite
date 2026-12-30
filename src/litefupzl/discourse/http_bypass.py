"""HTTP fallbacks for Cloudflare-sensitive Linux.do endpoints."""

from __future__ import annotations

import html as html_lib
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from http.cookiejar import Cookie
from threading import Event
from urllib.parse import quote, urlencode, urlsplit

from curl_cffi import requests

from litefupzl.discourse.models import Topic, UserInfo

_DEFAULT_IMPERSONATE = "firefox"
_SESSION_CURRENT_JSON_URL = "https://linux.do/session/current.json"
_NOTIFICATIONS_JSON_URL = "https://linux.do/notifications.json?recent=true&limit=1"
_CSRF_URL = "https://linux.do/session/csrf"
_POST_ACTIONS_URL = "https://linux.do/post_actions"
_JSON_ACCEPT = "application/json, text/javascript, */*; q=0.01"
_HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
_ALREADY_ACTED_MARKERS = (
    "已经执行了此操作",
    "already performed this action",
    "already taken this action",
)


@dataclass(frozen=True)
class PostActionResult:
    ok: bool
    already_acted: bool
    status_code: int
    detail: str = ""
    cancelled: bool = False


class HttpStatusError(RuntimeError):
    """Retain public-safe response metadata for bounded read-only retries."""

    def __init__(
        self,
        status_code: int,
        *,
        retry_after_seconds: float | None = None,
        rate_limit_scope: str = "unknown",
        challenge_blocked: bool = False,
    ) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.rate_limit_scope = rate_limit_scope
        self.challenge_blocked = challenge_blocked


def _http_status_error(response) -> HttpStatusError:
    headers = {name.lower(): str(value) for name, value in response.headers.items()}
    challenge_blocked = headers.get("cf-mitigated", "").lower() == "challenge" or _is_cf_blocked_text(response.text)
    retry_after_seconds = None
    rate_limit_scope = "unknown"
    if response.status_code == 429:
        retry_after = headers.get("retry-after", "").strip()
        try:
            if retry_after.isascii() and retry_after.isdigit():
                retry_after_seconds = float(retry_after)
            else:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                retry_after_seconds = max(0.0, retry_at.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            pass

        try:
            payload = response.json()
        except ValueError:
            payload = None
        error_code = headers.get("discourse-rate-limit-error-code", "")
        if re.fullmatch(r"(?:ip|user|health_check)(?:_assets)?_(?:10|60)_secs_limit", error_code):
            rate_limit_scope = "global"
        elif isinstance(payload, dict) and payload.get("error_type") == "rate_limit" and not error_code:
            rate_limit_scope = "endpoint"

    return HttpStatusError(
        response.status_code,
        retry_after_seconds=retry_after_seconds,
        rate_limit_scope=rate_limit_scope,
        challenge_blocked=challenge_blocked,
    )


def _clean_user_agent(user_agent: str | None) -> str | None:
    if not user_agent:
        return None
    cleaned = str(user_agent).strip()
    return cleaned or None


def _impersonate_for_user_agent(user_agent: str | None) -> str:
    """Keep curl_cffi's TLS/browser family aligned with the active browser."""
    lowered = (user_agent or "").lower()
    if "firefox" in lowered:
        return "firefox"
    if "safari" in lowered and "chrome" not in lowered and "chromium" not in lowered:
        return "safari"
    if "chrome" in lowered or "chromium" in lowered:
        return "chrome"
    return _DEFAULT_IMPERSONATE


def _base_headers(accept: str, *, referer: str | None = None, user_agent: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    cleaned_user_agent = _clean_user_agent(user_agent)
    if cleaned_user_agent:
        headers["User-Agent"] = cleaned_user_agent
    if referer:
        headers["Referer"] = referer
        headers["Origin"] = "https://linux.do"
    return headers


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, AttributeError):
        return None


def _normalize_tags(raw_tags) -> list[str]:
    tags: list[str] = []
    for raw_tag in raw_tags or []:
        if isinstance(raw_tag, str):
            tags.append(raw_tag)
        elif isinstance(raw_tag, dict):
            tag_name = raw_tag.get("name") or raw_tag.get("slug")
            if tag_name:
                tags.append(str(tag_name))
    return tags


def _parse_topic(raw: dict, base_url: str) -> Topic:
    raw_tags = _normalize_tags(raw.get("tags", []))
    return Topic(
        id=raw["id"],
        title=raw.get("title", ""),
        slug=raw.get("slug", "") or "topic",
        url=f"{base_url}/t/{raw.get('slug', '') or 'topic'}/{raw['id']}",
        unread_posts=raw.get("unread_posts", 0) or 0,
        unseen=raw.get("unseen") is True,
        closed=raw.get("closed", False),
        archived=raw.get("archived", False),
        tags=raw_tags,
        category_id=raw.get("category_id", 0) or 0,
    )


def _extract_topics(data: dict, base_url: str, *, unread_only: bool) -> list[Topic]:
    raw_topics = data.get("topic_list", {}).get("topics", [])
    topics = [_parse_topic(raw, base_url) for raw in raw_topics]
    if unread_only:
        topics = [topic for topic in topics if topic.unread_posts > 0 or topic.unseen]
    return topics


def _build_session(
    cookies: list[dict],
    *,
    accept: str,
    referer: str | None = None,
    user_agent: str | None = None,
) -> requests.Session:
    session = requests.Session()
    session.headers.update(_base_headers(accept, referer=referer, user_agent=user_agent))

    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if not name or value is None:
            continue
        session.cookies.set(
            name,
            value,
            domain=cookie.get("domain") or "linux.do",
            path=cookie.get("path") or "/",
        )
    return session


def create_authenticated_session(
    cookies: list[dict], *, user_agent: str | None = None
) -> requests.Session:
    """Create one reusable HTTP session from the live browser cookie jar."""
    session = requests.Session()
    session.headers.update(_base_headers(_JSON_ACCEPT, user_agent=user_agent))
    sync_cookies_from_browser(session, cookies)
    return session


def _cookie_domain_matches_linux_do(domain: str | None) -> bool:
    normalized = (domain or "").lstrip(".").casefold()
    return normalized == "linux.do" or normalized.endswith(".linux.do")


def _cookie_expiration(cookie: dict) -> int | None:
    raw_expires = cookie.get("expires")
    if raw_expires is None:
        return None
    try:
        expires = float(raw_expires)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(expires) or expires < 0:
        return None
    return int(expires)


def _http_cookie_from_browser(cookie: dict) -> Cookie:
    domain = str(cookie.get("domain") or "linux.do")
    domain_specified = domain.startswith(".")
    if not domain_specified:
        domain = domain.lstrip(".")
    expires = _cookie_expiration(cookie)
    rest = {}
    same_site = cookie.get("sameSite")
    if same_site:
        rest["SameSite"] = same_site
    if cookie.get("httpOnly"):
        rest["HttpOnly"] = None
    return Cookie(
        version=0,
        name=str(cookie["name"]),
        value=str(cookie["value"]),
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=domain_specified,
        domain_initial_dot=domain.startswith("."),
        path=str(cookie.get("path") or "/"),
        path_specified=True,
        secure=bool(cookie.get("secure", False)),
        expires=expires,
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest=rest,
        rfc2109=False,
    )


def _clear_cookies(jar, predicate) -> None:
    for cookie in list(jar):
        if predicate(cookie):
            jar.clear(cookie.domain, cookie.path, cookie.name)


def _request_preserving_login_cookie(session, method: str, url: str, **kwargs):
    """Keep a validated browser `_t` when a different HTTP client gets rejected."""
    login_cookies = [
        cookie
        for cookie in session.cookies.jar
        if cookie.name == "_t" and _cookie_domain_matches_linux_do(cookie.domain)
    ]
    response = getattr(session, method)(url, **kwargs)
    if response.status_code >= 400 and login_cookies:
        _clear_cookies(
            session.cookies.jar,
            lambda cookie: cookie.name == "_t" and _cookie_domain_matches_linux_do(cookie.domain),
        )
        for cookie in login_cookies:
            if not cookie.is_expired():
                session.cookies.jar.set_cookie(cookie)
    return response


def _cookie_applies_to_host(cookie: Cookie, hostname: str) -> bool:
    domain = (cookie.domain or "").lstrip(".").casefold()
    host = hostname.casefold()
    if not domain:
        return not cookie.domain_specified
    if cookie.domain_specified:
        return host == domain or host.endswith(f".{domain}")
    return host == domain


def _cookie_scope_domain(cookie: Cookie, request_host: str) -> tuple[str, bool]:
    return (cookie.domain or request_host).lstrip(".").casefold(), bool(cookie.domain_specified)


def _response_login_cookie_attributes(response, value: str) -> tuple[bool, str | None] | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    get_list = getattr(headers, "get_list", None)
    raw_headers = get_list("Set-Cookie") if callable(get_list) else []
    if not raw_headers:
        raw_value = headers.get("Set-Cookie")
        raw_headers = [raw_value] if raw_value else []
    for raw_header in raw_headers:
        parsed = SimpleCookie()
        try:
            parsed.load(raw_header)
        except (TypeError, ValueError):
            continue
        morsel = parsed.get("_t")
        if morsel is not None and morsel.value == value:
            same_site = {
                "strict": "Strict",
                "lax": "Lax",
                "none": "None",
            }.get(morsel["samesite"].casefold())
            return bool(morsel["httponly"]), same_site
    return None


def _normalize_login_cookie_after_response(session: requests.Session, response) -> None:
    """Apply root-path `_t` updates for this host without touching other scopes."""
    status_code = getattr(response, "status_code", None)
    if status_code is not None and status_code >= 400:
        return
    response_jar = getattr(getattr(response, "cookies", None), "jar", None)
    if response_jar is None:
        return
    hostname = urlsplit(str(getattr(response, "url", ""))).hostname
    if not hostname:
        return
    normalized_host = hostname.casefold()
    if normalized_host.endswith(".linux.do"):
        return
    updated = [
        cookie
        for cookie in response_jar
        if cookie.name == "_t"
        and cookie.path == "/"
        and _cookie_applies_to_host(cookie, hostname)
    ]
    if not updated:
        return
    latest_update = updated[-1]
    scope_domain = _cookie_scope_domain(latest_update, hostname)
    updated_values = {cookie.value for cookie in updated if cookie.value}
    latest = next(
        (
            cookie
            for cookie in reversed(list(session.cookies.jar))
            if cookie.name == "_t"
            and cookie.path == "/"
            and cookie.value in updated_values
            and _cookie_applies_to_host(cookie, hostname)
            and _cookie_scope_domain(cookie, hostname) == scope_domain
        ),
        None,
    )
    if latest is not None:
        attributes = _response_login_cookie_attributes(response, latest.value)
        if attributes is not None:
            http_only, same_site = attributes
            if http_only:
                latest._rest["HttpOnly"] = None
            else:
                latest._rest.pop("HttpOnly", None)
                latest._rest.pop("http_only", None)
            if same_site:
                latest._rest["SameSite"] = same_site
            else:
                latest._rest.pop("SameSite", None)
                latest._rest.pop("samesite", None)
    _clear_cookies(
        session.cookies.jar,
        lambda cookie: cookie.name == "_t"
        and cookie.path == "/"
        and _cookie_applies_to_host(cookie, hostname)
        and _cookie_scope_domain(cookie, hostname) == scope_domain,
    )
    if latest is not None and not latest.is_expired():
        session.cookies.jar.set_cookie(latest)


def sync_cookies_from_browser(session: requests.Session, cookies: list[dict]) -> None:
    """Replace Linux.do cookies in the HTTP jar with the live browser values."""
    _clear_cookies(session.cookies.jar, lambda cookie: _cookie_domain_matches_linux_do(cookie.domain))
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if (
            not name
            or value is None
            or (name == "_t" and not str(value).strip())
            or not _cookie_domain_matches_linux_do(cookie.get("domain"))
        ):
            continue
        session.cookies.jar.set_cookie(_http_cookie_from_browser(cookie))


def cookies_for_browser(session: requests.Session) -> list[dict]:
    """Return Linux.do cookies in the shape accepted by Playwright."""
    session.cookies.jar.clear_expired_cookies()
    result: list[dict] = []
    for cookie in session.cookies.jar:
        if not _cookie_domain_matches_linux_do(cookie.domain):
            continue
        item = {
            "name": cookie.name,
            "value": cookie.value,
            "domain": ("." if cookie.domain_specified else "") + cookie.domain.lstrip("."),
            "path": cookie.path,
            "secure": cookie.secure,
            "httpOnly": any(
                key.casefold().replace("_", "") == "httponly"
                for key in cookie._rest
            ),
        }
        if cookie.expires is not None:
            item["expires"] = cookie.expires
        same_site = next(
            (
                value
                for key, value in cookie._rest.items()
                if key.casefold().replace("_", "") == "samesite"
            ),
            None,
        )
        if same_site:
            item["sameSite"] = same_site
        result.append(item)
    return result


def current_login_cookie(session: requests.Session) -> dict | None:
    """Return the current site-root `_t` cookie with its original scope."""
    candidates = [
        cookie
        for cookie in cookies_for_browser(session)
        if cookie["name"] == "_t"
        and cookie.get("path") == "/"
        and (cookie.get("domain") or "linux.do").lstrip(".").casefold() == "linux.do"
        and cookie.get("value")
    ]
    if len(candidates) != 1:
        return None
    return candidates[0]


def _session_for_request(
    cookies: list[dict],
    *,
    accept: str,
    referer: str | None,
    user_agent: str | None,
    http_session: requests.Session | None,
) -> requests.Session:
    if http_session is None:
        return _build_session(cookies, accept=accept, referer=referer, user_agent=user_agent)
    http_session.headers.update(_base_headers(accept, referer=referer, user_agent=user_agent))
    return http_session


def _http_session_kwargs(http_session: requests.Session | None) -> dict[str, requests.Session]:
    return {"http_session": http_session} if http_session is not None else {}


def _extract_error_text(body: str) -> str:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list):
            return " ".join(str(item) for item in errors)
    return body


def _get_csrf_token(session: requests.Session) -> str | None:
    response = _request_preserving_login_cookie(
        session,
        "get",
        _CSRF_URL,
        impersonate=_impersonate_for_user_agent(session.headers.get("User-Agent")),
        timeout=20,
        headers={
            **session.headers,
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    _normalize_login_cookie_after_response(session, response)
    if response.status_code != 200:
        return None
    try:
        return response.json().get("csrf")
    except ValueError:
        return None


def like_post_via_post_actions(
    cookies: list[dict],
    post_id: int,
    *,
    topic_url: str,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    stop_event: Event | None = None,
) -> PostActionResult:
    """Submit a standard Discourse like request via /post_actions."""
    session = _session_for_request(
        cookies,
        accept=_JSON_ACCEPT,
        referer=topic_url,
        user_agent=user_agent,
        http_session=http_session,
    )
    cancelled_result = PostActionResult(
        ok=False, already_acted=False, status_code=0, detail="cancelled", cancelled=True,
    )
    if stop_event is not None and stop_event.is_set():
        return cancelled_result
    csrf_token = _get_csrf_token(session)
    if stop_event is not None and stop_event.is_set():
        return cancelled_result
    if not csrf_token:
        return PostActionResult(ok=False, already_acted=False, status_code=403, detail="csrf unavailable")

    response = _request_preserving_login_cookie(
        session,
        "post",
        _POST_ACTIONS_URL,
        impersonate=_impersonate_for_user_agent(session.headers.get("User-Agent")),
        timeout=20,
        data={
            "id": post_id,
            "post_action_type_id": 2,
            "flag_topic": "false",
        },
        headers={
            **session.headers,
            "X-CSRF-Token": csrf_token,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
    )
    _normalize_login_cookie_after_response(session, response)
    detail = response.text[:500]
    if response.status_code == 200:
        return PostActionResult(ok=True, already_acted=False, status_code=200, detail=detail)

    error_text = _extract_error_text(detail)
    if response.status_code == 403 and any(marker in error_text for marker in _ALREADY_ACTED_MARKERS):
        return PostActionResult(ok=True, already_acted=True, status_code=403, detail=error_text)

    return PostActionResult(ok=False, already_acted=False, status_code=response.status_code, detail=error_text)


def fetch_json(
    cookies: list[dict],
    url: str,
    *,
    referer: str | None = None,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> dict:
    """Fetch a JSON endpoint via curl_cffi using authenticated cookies."""
    session = _session_for_request(
        cookies,
        accept=_JSON_ACCEPT,
        referer=referer,
        user_agent=user_agent,
        http_session=http_session,
    )
    for attempt in range(3):
        response = _request_preserving_login_cookie(
            session,
            "get",
            url,
            impersonate=_impersonate_for_user_agent(user_agent),
            timeout=20,
        )
        _normalize_login_cookie_after_response(session, response)
        if response.status_code == 200:
            break
        error = _http_status_error(response)
        if (
            error.status_code != 429
            or error.challenge_blocked
            or attempt >= 2
            or on_rate_limit is None
            or not on_rate_limit(error)
        ):
            raise error
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError(f"Invalid JSON from {url}") from exc


def fetch_html(
    cookies: list[dict],
    url: str,
    *,
    referer: str | None = None,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> str:
    """Fetch an HTML endpoint via curl_cffi using authenticated cookies."""
    session = _session_for_request(
        cookies,
        accept=_HTML_ACCEPT,
        referer=referer,
        user_agent=user_agent,
        http_session=http_session,
    )
    response = _request_preserving_login_cookie(
        session,
        "get",
        url,
        impersonate=_impersonate_for_user_agent(user_agent),
        timeout=20,
    )
    _normalize_login_cookie_after_response(session, response)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} for {url}")
    return response.text


def is_cookie_authenticated_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> bool:
    """Check whether the provided cookie authenticates successfully in this environment."""
    return probe_cookie_login_state_via_http(
        cookies, base_url, user_agent=user_agent, **_http_session_kwargs(http_session)
    ) == "ok"


def _extract_current_user_from_payload(text: str) -> dict | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    user = payload.get("current_user") or payload.get("currentUser") or payload.get("user")
    if isinstance(user, dict) and (user.get("username") or user.get("id")):
        return user
    return None


def _is_cf_blocked_text(text: str) -> bool:
    lowered = text[:500].lower()
    return "just a moment" in lowered or "cf-challenge" in lowered or "cf-turnstile-response" in lowered or "cloudflare" in lowered


def _is_rate_limited_text(text: str) -> bool:
    lowered = text[:500].lower()
    return "rate limit" in lowered or "too many requests" in lowered or lowered.strip() == "{}"


def _has_authenticated_shell_marker(html: str) -> bool:
    lowered = html.lower()
    return 'id="current-user"' in lowered or 'toggle-current-user' in lowered


def _is_valid_json_payload(text: str) -> bool:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, (dict, list))


def probe_cookie_login_state_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> str:
    """Classify current cookie state as ok / cf_blocked / rate_limited / cookie_invalid."""
    try:
        home_html = fetch_html(
            cookies,
            f"{base_url}/",
            referer=base_url,
            user_agent=user_agent,
            **_http_session_kwargs(http_session),
        )
        if _is_cf_blocked_text(home_html):
            return "cf_blocked"
        if _is_rate_limited_text(home_html):
            return "rate_limited"
    except Exception:
        pass

    session = _session_for_request(
        cookies,
        accept=_JSON_ACCEPT,
        referer=base_url,
        user_agent=user_agent,
        http_session=http_session,
    )
    try:
        response = _request_preserving_login_cookie(
            session,
            "get",
            _SESSION_CURRENT_JSON_URL,
            impersonate=_impersonate_for_user_agent(user_agent),
            timeout=20,
        )
        _normalize_login_cookie_after_response(session, response)
        if response.status_code == 200:
            if _extract_current_user_from_payload(response.text) is not None:
                return "ok"
            if _is_rate_limited_text(response.text):
                return "rate_limited"
            if _is_cf_blocked_text(response.text):
                return "cf_blocked"
        if response.status_code == 429:
            return "rate_limited"
        if response.status_code == 403:
            if _is_cf_blocked_text(response.text):
                return "cf_blocked"
            if _is_rate_limited_text(response.text):
                return "rate_limited"
    except Exception:
        pass

    try:
        response = _request_preserving_login_cookie(
            session,
            "get",
            _NOTIFICATIONS_JSON_URL,
            impersonate=_impersonate_for_user_agent(user_agent),
            timeout=20,
        )
        _normalize_login_cookie_after_response(session, response)
        if response.status_code == 200:
            if _is_valid_json_payload(response.text):
                return "ok"
            if _is_rate_limited_text(response.text):
                return "rate_limited"
            if _is_cf_blocked_text(response.text):
                return "cf_blocked"
            return "cookie_invalid"
        if response.status_code == 429:
            return "rate_limited"
        if response.status_code in {403, 429}:
            if _is_cf_blocked_text(response.text):
                return "cf_blocked"
    except Exception:
        pass

    try:
        html = fetch_html(
            cookies,
            f"{base_url}/notifications",
            referer=base_url,
            user_agent=user_agent,
            http_session=session,
        )
    except Exception:
        return "cookie_invalid"
    if _is_rate_limited_text(html):
        return "rate_limited"
    if _has_authenticated_shell_marker(html) and _extract_username_from_html(html) is not None:
        return "ok"
    if _is_cf_blocked_text(html):
        return "cf_blocked"
    return "cookie_invalid"


def _extract_username_from_html(html: str) -> str | None:
    """Extract the current username from server-rendered HTML / embedded preload data."""
    if not html:
        return None

    unescaped = html_lib.unescape(html)
    current_user_idx = unescaped.find('currentUser":"{')
    if current_user_idx >= 0:
        current_user_slice = unescaped[current_user_idx: current_user_idx + 1000]
        marker = r'\"username\":\"'
        marker_idx = current_user_slice.find(marker)
        if marker_idx >= 0:
            tail = current_user_slice[marker_idx + len(marker):]
            username = tail.split(r'\"', 1)[0]
            if username:
                return username

    patterns = (
        r'"username":"([A-Za-z0-9_\-]+)"',
        r'/u/([A-Za-z0-9_\-]+)/',
        r'/user_avatar/[^/]+/([A-Za-z0-9_\-]+)/',
    )
    for source in (unescaped, html):
        for pattern in patterns:
            match = re.search(pattern, source)
            if match:
                return match.group(1)
    return None


def extract_current_username_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> str | None:
    """Extract the current authenticated username from server-rendered HTML."""
    session = _session_for_request(
        cookies,
        accept=_JSON_ACCEPT,
        referer=base_url,
        user_agent=user_agent,
        http_session=http_session,
    )
    try:
        response = _request_preserving_login_cookie(
            session,
            "get",
            _SESSION_CURRENT_JSON_URL,
            impersonate=_impersonate_for_user_agent(user_agent),
            timeout=20,
        )
        _normalize_login_cookie_after_response(session, response)
        if response.status_code == 200:
            user = _extract_current_user_from_payload(response.text)
            username = user.get("username") if isinstance(user, dict) else None
            if username:
                return str(username)
    except Exception:
        pass

    try:
        html = fetch_html(
            cookies,
            f"{base_url}/notifications",
            referer=base_url,
            user_agent=user_agent,
            http_session=session,
        )
    except Exception:
        return None

    if not _has_authenticated_shell_marker(html):
        return None
    return _extract_username_from_html(html)


def get_user_info_via_http(
    cookies: list[dict],
    base_url: str,
    username: str,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> UserInfo:
    """Fetch user info without relying on browser JSON navigation."""
    url = f"{base_url}/u/{quote(username, safe='')}.json"
    data = fetch_json(
        cookies,
        url,
        referer=base_url,
        user_agent=user_agent,
        **_http_session_kwargs(http_session),
    )
    user = data.get("user", {})
    return UserInfo(
        username=user.get("username", username),
        trust_level=user.get("trust_level", 0) or 0,
        suspended_till=_parse_datetime(user.get("suspended_till")),
        silenced_till=_parse_datetime(user.get("silenced_till")),
    )


def get_latest_topics_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
) -> list[Topic]:
    """Fetch latest unread/unseen topics via curl_cffi."""
    data = fetch_json(
        cookies,
        f"{base_url}/latest.json",
        referer=base_url,
        user_agent=user_agent,
        **_http_session_kwargs(http_session),
    )
    return _extract_topics(data, base_url, unread_only=True)


def get_latest_topics_pages_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    pages: int,
    max_pages: int | None = None,
    minimum_unseen_topics: int = 0,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    stop_event: Event | None = None,
) -> list[Topic]:
    """Fetch, deduplicate, and optionally extend latest-topic pages."""
    initial_pages = max(1, int(pages))
    page_limit = max(initial_pages, int(max_pages or initial_pages))
    topics: list[Topic] = []
    topics_by_id: dict[int, Topic] = {}

    for page in range(page_limit):
        if stop_event is not None and stop_event.is_set():
            break
        url = f"{base_url}/latest.json" if page == 0 else f"{base_url}/latest.json?page={page}"
        try:
            data = fetch_json(
                cookies,
                url,
                referer=base_url,
                user_agent=user_agent,
                **_http_session_kwargs(http_session),
            )
        except Exception:
            if page == 0:
                raise
            break

        raw_topics = data.get("topic_list", {}).get("topics", [])
        if not raw_topics:
            break
        for topic in _extract_topics(data, base_url, unread_only=True):
            existing = topics_by_id.get(topic.id)
            if existing is not None:
                if topic.unseen is True:
                    existing.unseen = True
                existing.unread_posts = max(existing.unread_posts, topic.unread_posts)
                for tag in topic.tags:
                    if tag not in existing.tags:
                        existing.tags.append(tag)
                continue
            topics_by_id[topic.id] = topic
            topics.append(topic)

        fetched_pages = page + 1
        unseen_count = sum(1 for topic in topics if topic.unseen is True)
        if fetched_pages >= initial_pages and unseen_count >= minimum_unseen_topics:
            break

    return topics


def fetch_user_actions_via_http(
    cookies: list[dict],
    base_url: str,
    username: str,
    *,
    action_filter: str,
    offset: int = 0,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> list[dict]:
    """Fetch one page of a user's Discourse action feed."""
    query = urlencode(
        {
            "offset": str(offset),
            "username": username,
            "filter": str(action_filter),
        }
    )
    data = fetch_json(
        cookies,
        f"{base_url}/user_actions.json?{query}",
        referer=base_url,
        user_agent=user_agent,
        **_http_session_kwargs(http_session),
        **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
    )
    actions = data.get("user_actions", [])
    return actions if isinstance(actions, list) else []


def get_post_detail_via_http(
    cookies: list[dict],
    base_url: str,
    post_id: int,
    *,
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> dict:
    """Fetch one exact post using the authenticated HTTP session."""
    return fetch_json(
        cookies,
        f"{base_url}/posts/{post_id}.json",
        referer=base_url,
        user_agent=user_agent,
        **_http_session_kwargs(http_session),
        **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
    )


def get_topic_detail_via_http(
    cookies: list[dict],
    base_url: str,
    topic_id: int,
    *,
    slug: str = "topic",
    user_agent: str | None = None,
    http_session: requests.Session | None = None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> dict:
    """Fetch topic detail JSON via curl_cffi."""
    topic_slug = slug or "topic"
    url = f"{base_url}/t/{quote(topic_slug, safe='')}/{topic_id}.json"
    referer = f"{base_url}/t/{quote(topic_slug, safe='')}/{topic_id}"
    return fetch_json(
        cookies,
        url,
        referer=referer,
        user_agent=user_agent,
        **_http_session_kwargs(http_session),
        **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
    )
