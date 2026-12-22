"""Environment loading for litefupzl oneshot mode."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from litefupzl.config.defaults import SESSION_DURATION_MINUTES
from litefupzl.oneshot.env_schema import CFProbeEnvConfig, OneShotEnvConfig
from litefupzl.oneshot.redaction import install_sensitive_output_guard
from litefupzl.utils import normalize_cookie_string

_ENV_FILE_CANDIDATES = (".env.local", ".env")
DEFAULT_ONESHOT_DURATION_MINUTES = SESSION_DURATION_MINUTES
DEFAULT_MONTHLY_TOPIC_TARGET = 500
DEFAULT_SCHEDULE_RUNS_PER_DAY = 2
DEFAULT_TOPIC_PREFETCH_PAGES = 7
DEFAULT_TOPIC_PREFETCH_MAX_PAGES = 10
_SENSITIVE_PROCESS_ENV_KEYS = (
    "LITEFUPZL_COOKIES_JSON",
    "FUCKPZL_ONESHOT_COOKIES_JSON",
    "LITEFUPZL_ACTIONS_ADMIN_TOKEN",
    "FUCKPZL_ACTIONS_ADMIN_TOKEN",
)


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value and len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def _load_repo_env_files() -> None:
    for filename in _ENV_FILE_CANDIDATES:
        path = Path(filename)
        if not path.exists():
            continue
        for key, value in _parse_env_file(path).items():
            os.environ.setdefault(key, value)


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


def _parse_cookie_env_value(key: str, raw: str) -> list[str]:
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


def _load_cookie_strings(primary_key: str, alias_keys: tuple[str, ...] = ()) -> list[str]:
    for key in (primary_key, *alias_keys):
        raw = os.environ.get(key)
        if not raw:
            continue
        return _parse_cookie_env_value(key, raw)
    raise ValueError(f"Missing required environment variable: {primary_key}")


def _load_optional_json_array(primary_key: str, alias_keys: tuple[str, ...] = ()) -> list[str]:
    """Load an optional JSON string array, returning [] when absent or malformed.

    Mutual-like is intentionally opt-in and fail-closed: a malformed target list
    disables the feature instead of failing the read flow.
    """
    for key in (primary_key, *alias_keys):
        raw = os.environ.get(key)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed]
    return []


def _load_int(primary_key: str, default: int, alias_keys: tuple[str, ...] = ()) -> int:
    for key in (primary_key, *alias_keys):
        raw = os.environ.get(key)
        if raw is None or raw == "":
            continue
        return int(raw)
    return default


def _load_bool(primary_key: str, default: bool, alias_keys: tuple[str, ...] = ()) -> bool:
    for key in (primary_key, *alias_keys):
        raw = os.environ.get(key)
        if raw is None or raw == "":
            continue
        return raw.lower() in ("1", "true", "yes")
    return default


def _cookie_refresh_enabled_from_env() -> bool:
    return _load_bool(
        "LITEFUPZL_COOKIE_REFRESH_ENABLED",
        True,
        alias_keys=("FUCKPZL_ONESHOT_COOKIE_REFRESH_ENABLED",),
    )


def _install_guard_and_scrub_sensitive_process_env() -> None:
    install_sensitive_output_guard()
    for sensitive_key in _SENSITIVE_PROCESS_ENV_KEYS:
        os.environ.pop(sensitive_key, None)


def load_oneshot_env() -> OneShotEnvConfig:
    """Load oneshot config from environment variables only."""
    _load_repo_env_files()

    cookies = [
        normalize_cookie_string(cookie)
        for cookie in _load_cookie_strings("LITEFUPZL_COOKIES_JSON", alias_keys=("FUCKPZL_ONESHOT_COOKIES_JSON",))
    ]
    actions_admin_token = os.environ.get("LITEFUPZL_ACTIONS_ADMIN_TOKEN") or os.environ.get(
        "FUCKPZL_ACTIONS_ADMIN_TOKEN"
    )
    # Register literal redaction before removing credentials from the inherited
    # environment. Browser child processes receive cookies through Playwright,
    # not through process-wide environment variables, and never inherit the PAT.
    _install_guard_and_scrub_sensitive_process_env()

    config = {
        "site": os.environ.get("LITEFUPZL_SITE") or os.environ.get("FUCKPZL_ONESHOT_SITE", "linux.do"),
        "cookies": cookies,
        "duration_minutes": _load_int(
            "LITEFUPZL_DURATION_MINUTES",
            DEFAULT_ONESHOT_DURATION_MINUTES,
            alias_keys=("FUCKPZL_ONESHOT_DURATION_MINUTES", "RUN_TIME_LIMIT_MINUTES"),
        ),
        "headless": _load_bool("LITEFUPZL_HEADLESS", True, alias_keys=("FUCKPZL_ONESHOT_HEADLESS",)),
        "output_dir": os.environ.get("LITEFUPZL_OUTPUT_DIR") or os.environ.get("FUCKPZL_ONESHOT_OUTPUT_DIR", "output/litefupzl"),
        "browser_name": os.environ.get("LITEFUPZL_BROWSER") or os.environ.get("FUCKPZL_ONESHOT_BROWSER") or "camoufox",
        "proxy_server": os.environ.get("LITEFUPZL_PROXY_SERVER") or os.environ.get("FUCKPZL_ONESHOT_PROXY_SERVER") or None,
        "virtual_display": _load_bool("LITEFUPZL_VIRTUAL_DISPLAY", True, alias_keys=("FUCKPZL_ONESHOT_VIRTUAL_DISPLAY",)),
        "cookie_refresh_enabled": _cookie_refresh_enabled_from_env(),
        "actions_admin_token": actions_admin_token,
        "mutual_like_users": _load_optional_json_array("LITEFUPZL_MUTUAL_LIKE_USERS_JSON"),
        "monthly_topic_target": _load_int(
            "LITEFUPZL_MONTHLY_TOPIC_TARGET",
            DEFAULT_MONTHLY_TOPIC_TARGET,
            alias_keys=("FUCKPZL_ONESHOT_MONTHLY_TOPIC_TARGET",),
        ),
        "schedule_runs_per_day": _load_int(
            "LITEFUPZL_SCHEDULE_RUNS_PER_DAY",
            DEFAULT_SCHEDULE_RUNS_PER_DAY,
            alias_keys=("FUCKPZL_ONESHOT_SCHEDULE_RUNS_PER_DAY",),
        ),
        "topic_prefetch_pages": _load_int(
            "LITEFUPZL_TOPIC_PREFETCH_PAGES",
            DEFAULT_TOPIC_PREFETCH_PAGES,
            alias_keys=("FUCKPZL_ONESHOT_TOPIC_PREFETCH_PAGES",),
        ),
        "topic_prefetch_max_pages": _load_int(
            "LITEFUPZL_TOPIC_PREFETCH_MAX_PAGES",
            DEFAULT_TOPIC_PREFETCH_MAX_PAGES,
            alias_keys=("FUCKPZL_ONESHOT_TOPIC_PREFETCH_MAX_PAGES",),
        ),
    }
    return OneShotEnvConfig.model_validate(config)


def load_cf_probe_env() -> CFProbeEnvConfig:
    """Load browser settings without requiring or retaining production cookies."""
    _load_repo_env_files()
    config = {
        "headless": _load_bool("LITEFUPZL_HEADLESS", True, alias_keys=("FUCKPZL_ONESHOT_HEADLESS",)),
        "output_dir": os.environ.get("LITEFUPZL_OUTPUT_DIR")
        or os.environ.get("FUCKPZL_ONESHOT_OUTPUT_DIR", "output/litefupzl"),
        "browser_name": os.environ.get("LITEFUPZL_BROWSER")
        or os.environ.get("FUCKPZL_ONESHOT_BROWSER")
        or "camoufox",
        "proxy_server": os.environ.get("LITEFUPZL_PROXY_SERVER")
        or os.environ.get("FUCKPZL_ONESHOT_PROXY_SERVER")
        or None,
        "virtual_display": _load_bool(
            "LITEFUPZL_VIRTUAL_DISPLAY",
            True,
            alias_keys=("FUCKPZL_ONESHOT_VIRTUAL_DISPLAY",),
        ),
    }
    _install_guard_and_scrub_sensitive_process_env()
    return CFProbeEnvConfig.model_validate(config)
