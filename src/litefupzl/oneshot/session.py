"""Per-slot execution for litefupzl oneshot mode."""

from __future__ import annotations

import asyncio
import math
import os
import platform
import shutil
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from threading import Event
from urllib.parse import quote, urlsplit

from playwright.async_api import async_playwright

from litefupzl.actions.mutual_like import (
    MutualLikePreparation,
    MutualLikeResult,
    execute_prepared_mutual_likes,
    prepare_mutual_like_candidates,
    run_mutual_like_pass,
)
from litefupzl.actions.read import human_like_scroll
from litefupzl.browser.fingerprint import build_context_options
from litefupzl.browser.navigation import (
    fetch_json_via_browser,
    handle_cf_challenge,
    is_cf_challenge,
    prime_cf_challenge,
    random_delay,
    safe_goto,
    safe_reload,
)
from litefupzl.discourse import selectors
from litefupzl.discourse.http_bypass import (
    _extract_topics,
    cookies_for_browser,
    create_authenticated_session,
    extract_current_username_via_http,
    get_latest_topics_pages_via_http,
    get_user_info_via_http,
    probe_cookie_login_state_via_http,
    sync_cookies_from_browser,
)
from litefupzl.discourse.models import Topic
from litefupzl.exceptions import SessionFatalError
from litefupzl.oneshot.github_sync import CookieRefreshError, refresh_slot_cookie_secret_from_context
from litefupzl.oneshot.logging import PublicRecorder
from litefupzl.oneshot.models import SlotConfig, SlotResult, SlotStatus, WarningCode, utc_now_iso
from litefupzl.oneshot.timings import TopicTimingsTracker, attach_topics_timing_observer
from litefupzl.utils import parse_cookies

_BASE_URL = "https://linux.do"
_LOGIN_PROBE_URL = "https://linux.do/notifications"
_HOME_PROBE_URL = "https://linux.do/"
_ONESHOT_TOPIC_READ_SAFETY_TIMEOUT_SECONDS = 180
_ONESHOT_BOTTOM_DWELL_SECONDS_RANGE = (5.0, 7.0)
_ONESHOT_LOGIN_RATE_LIMIT_RETRY_SECONDS = 65
_ONESHOT_LOGIN_RATE_LIMIT_MAX_RETRIES = 2
_TOPIC_POST_SELECTOR = ".topic-post, article[data-post-id]"
_ONESHOT_TOPIC_POST_WAIT_TIMEOUT_MS = 12_000
_ONESHOT_TOPIC_POST_RELOAD_WAIT_TIMEOUT_MS = 8_000
_ONESHOT_TOPIC_POST_RECOVERY_WAIT_TIMEOUT_MS = 3_000
_ONESHOT_TOPIC_POST_RATE_LIMIT_BACKOFF_MS = (55_000, 70_000)
_ONESHOT_BROWSER_STARTUP_TIMEOUT_SECONDS = 120
_ONESHOT_LOGIN_TIMEOUT_SECONDS = 420
_ONESHOT_BROWSER_SESSION_PROBE_TIMEOUT_SECONDS = 12
_ONESHOT_TOPIC_TIMINGS_CONFIRM_TIMEOUT_SECONDS = 5
_ONESHOT_TIMINGS_SETTLE_TIMEOUT_SECONDS = 5.0
_ONESHOT_TIMINGS_STOP_TIMEOUT_SECONDS = 3.0
_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS = 40.0
_ONESHOT_TIMINGS_RECOVERY_ATTEMPT_SECONDS = 100.0
_ONESHOT_COOKIE_FINALIZE_TIMEOUT_SECONDS = 90.0
# Keep enough time after the last foreground read for a complete rate-limit
# recovery attempt, request shutdown, and durable Cookie checkpoint. A slot
# shorter than this still receives a small active window below.
_ONESHOT_END_OF_SLOT_RESERVE_SECONDS = (
    _ONESHOT_TIMINGS_RECOVERY_ATTEMPT_SECONDS
    + _ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS
    + _ONESHOT_COOKIE_FINALIZE_TIMEOUT_SECONDS
    + 10.0
)
_ONESHOT_MIN_ACTIVE_RUNTIME_SECONDS = 60.0
_ONESHOT_MUTUAL_LIKE_PREFETCH_RESERVE_SECONDS = 10.0
_ONESHOT_MUTUAL_LIKE_REQUEST_INTERVAL_SECONDS = 1.0
_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS = 20.0
_ONESHOT_VOLATILE_COOKIE_NAMES = {"_forum_session", "cf_clearance"}
_LOGIN_PROBE_PHASES = {
    "bootstrap", "bootstrap-cf-retry", "bootstrap-rate-limit", "rate-limit-cf-retry",
    "home", "home-cf-retry", "home-rate-limit", "home-rate-limit-cf-retry",
    "login-page", "login-page-cf-retry", "login-page-rate-limit",
    "login-page-rate-limit-cf-retry", "http-only", "http", "http-rate-limit",
    "http-rate-limit-cf-retry", "cookie-rejected", "identity", "security",
}
_LOGIN_PROBE_STATES = {
    "ok", "cf_blocked", "rate_limited", "cookie_invalid", "proof_failed",
    "browser_driver_crashed", "unknown", "missing", "empty", "ambiguous",
}
_BROWSER_DRIVER_FAILURE_MARKERS = (
    "connection closed while reading from the driver",
    "pipe closed by peer",
    "playwright connection closed",
    "target page, context or browser has been closed",
    "browser has been closed",
    "driver process exited",
    "driver process has exited",
    "transport closed",
)
_CHROMIUM_STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {
  get: () => undefined,
});
"""


class _CamoufoxController:
    """Small adapter so Camoufox fits the existing Playwright lifecycle."""

    def __init__(self, manager):
        self._manager = manager

    async def stop(self) -> None:
        await self._manager.__aexit__(None, None, None)


class _CompositeController:
    """Stop a browser/playwright controller and its optional virtual display."""

    def __init__(self, controller, virtual_display=None):
        self._controller = controller
        self._virtual_display = virtual_display

    async def stop(self) -> None:
        try:
            await self._controller.stop()
        finally:
            if self._virtual_display is not None:
                self._virtual_display.stop()


def _is_browser_driver_failure(exc: BaseException) -> bool:
    """Identify Playwright transport/process failures without matching timeouts."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__.lower()
        message = str(current).lower()
        if name in {"targetclosederror", "browserclosederror"}:
            return True
        if any(marker in message for marker in _BROWSER_DRIVER_FAILURE_MARKERS):
            return True
        current = current.__cause__ or current.__context__
    return False


def _mark_browser_driver_failure(page, exc: BaseException) -> bool:
    if not _is_browser_driver_failure(exc):
        return False
    try:
        setattr(page, "_litefupzl_browser_driver_crashed", True)
    except Exception:
        pass
    return True


def _browser_driver_failed(page) -> bool:
    try:
        return bool(getattr(page, "_litefupzl_browser_driver_crashed", False))
    except Exception:
        return False


def _cookie_invalid_or_driver_crash(page) -> str:
    return "browser_driver_crashed" if _browser_driver_failed(page) else "cookie_invalid"


async def _browser_driver_usable(page) -> bool:
    if _browser_driver_failed(page):
        return False
    try:
        await page.title()
    except Exception as exc:
        if _mark_browser_driver_failure(page, exc):
            return False
    return True


def _new_topic_target(config) -> int:
    return max(0, int(getattr(config, "new_topic_target_per_run", 0)))


def _foreground_deadline(slot_start: float, duration_seconds: float) -> float:
    """Reserve a deterministic tail for rate limits and Cookie persistence."""
    if duration_seconds <= _ONESHOT_MIN_ACTIVE_RUNTIME_SECONDS:
        return slot_start + duration_seconds
    reserve = min(
        _ONESHOT_END_OF_SLOT_RESERVE_SECONDS,
        duration_seconds - _ONESHOT_MIN_ACTIVE_RUNTIME_SECONDS,
    )
    return slot_start + duration_seconds - reserve


def _is_countable_new_topic(topic: Topic) -> bool:
    """Only topics explicitly marked unseen are eligible for the hard target."""
    return topic.unseen is True


def _topic_time_budget_seconds(
    *,
    remaining_seconds: float,
    remaining_new_topics: int,
    is_countable_new_topic: bool,
) -> float:
    if remaining_seconds <= 0:
        return 0.0
    if is_countable_new_topic and remaining_new_topics > 0:
        return max(1.0, remaining_seconds / remaining_new_topics)
    return remaining_seconds


def _merge_topic_metadata(existing: Topic, incoming: Topic) -> None:
    if incoming.unseen is True:
        existing.unseen = True
    existing.unread_posts = max(existing.unread_posts, incoming.unread_posts)
    for tag in incoming.tags:
        if tag not in existing.tags:
            existing.tags.append(tag)


def _append_unique_topics(topic_list: list[Topic], candidates: list[Topic]) -> None:
    by_id = {topic.id: topic for topic in topic_list}
    for topic in candidates:
        existing = by_id.get(topic.id)
        if existing is not None:
            _merge_topic_metadata(existing, topic)
            continue
        topic_list.append(topic)
        by_id[topic.id] = topic


def _record_new_topic_target_status(result: SlotResult, recorder: PublicRecorder, slot_alias: str) -> None:
    result.new_topic_target_met = result.new_topics_confirmed >= result.new_topic_target
    if not result.new_topic_target_met:
        result.warning_codes.append(WarningCode.NEW_TOPIC_TARGET_UNMET.value)
        recorder.emit(
            slot_alias,
            "new-topic-target",
            "warning",
            level="warning",
            code=WarningCode.NEW_TOPIC_TARGET_UNMET.value,
        )
        return
    recorder.emit(
        slot_alias,
        "new-topic-target",
        "met",
        code=f"COUNT_{result.new_topics_confirmed}",
    )


def _reconcile_confirmed_new_topics(
    *,
    eligible_topic_ids: set[int],
    counted_topic_ids: set[int],
    tracker: TopicTimingsTracker,
    result: SlotResult,
    recorder: PublicRecorder,
) -> None:
    """Count delayed HTTP-200 timing confirmations exactly once."""
    for topic_id in sorted(eligible_topic_ids - counted_topic_ids):
        if not tracker.is_confirmed(topic_id):
            continue
        counted_topic_ids.add(topic_id)
        result.new_topics_confirmed = len(counted_topic_ids)
        recorder.emit(
            result.slot_alias,
            "new-topic",
            "confirmed",
            code=f"COUNT_{result.new_topics_confirmed}_OF_{result.new_topic_target}",
        )


def _mark_cookie_refresh_failure(result: SlotResult) -> None:
    result.warning_codes.append(WarningCode.COOKIE_REFRESH_FAILED.value)
    if result.status is SlotStatus.SUCCESS:
        result.status = SlotStatus.WARNING


def _mark_browser_driver_crash(
    result: SlotResult,
    recorder: PublicRecorder,
    slot_alias: str,
) -> None:
    result.status = SlotStatus.RUNTIME_ERROR
    result.warning_codes.append(WarningCode.BROWSER_DRIVER_CRASH.value)
    recorder.emit(
        slot_alias,
        "browser-driver",
        "crashed",
        level="error",
        code=WarningCode.BROWSER_DRIVER_CRASH.value,
    )


class _TimingsRateLimitPause(Exception):
    """Interrupt active work while the same browser is rate-limited."""


class _MutualLikeGlobalRateLimitPause(Exception):
    """Interrupt foreground reading while a shared API rate limit is active."""


async def _run_until_mutual_like_global_rate_limit(operation, pause_event: asyncio.Event, *, page):
    work = asyncio.ensure_future(operation)
    pause = asyncio.create_task(pause_event.wait())
    try:
        if not pause_event.is_set():
            await asyncio.wait({work, pause}, return_when=asyncio.FIRST_COMPLETED)
        if pause_event.is_set() and not work.done():
            work.cancel()
            await asyncio.wait_for(safe_goto(page, "about:blank"), timeout=10)
            raise _MutualLikeGlobalRateLimitPause
        return await work
    finally:
        for task in (work, pause):
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(work, pause, return_exceptions=True)


async def _run_until_timings_rate_limit(operation, tracker: TopicTimingsTracker, *, page):
    work = asyncio.ensure_future(operation)
    rate_limit = asyncio.create_task(tracker.wait_for_rate_limit())
    try:
        if not tracker.rate_limit_pause_requested:
            await asyncio.wait({work, rate_limit}, return_when=asyncio.FIRST_COMPLETED)
        if tracker.rate_limit_pause_requested:
            # Stop the document while a cancelled HTTP worker drains and syncs
            # durable cookie rotations. Waiting for that worker first would
            # leave the frontend issuing periodic requests during the cooldown.
            work.cancel()
            await asyncio.wait_for(safe_goto(page, "about:blank"), timeout=10)
            raise _TimingsRateLimitPause
        return await work
    finally:
        for task in (work, rate_limit):
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(work, rate_limit, return_exceptions=True)


async def _read_topic_before_deadline(page, url: str, deadline: float) -> tuple[bool, str | None]:
    stage = "navigate"
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        await asyncio.wait_for(safe_goto(page, url), timeout=remaining)
        bring_to_front = getattr(page, "bring_to_front", None)
        if callable(bring_to_front):
            await asyncio.wait_for(bring_to_front(), timeout=max(0.0, deadline - time.monotonic()))
        stage = "dwell"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        await asyncio.wait_for(random_delay(800, 1800), timeout=remaining)
        stage = "read"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return await asyncio.wait_for(
            _read_topic_to_bottom(page, remaining_seconds=max(1, int(remaining))),
            timeout=remaining,
        )
    except SessionFatalError:
        raise
    except TimeoutError:
        return False, "READ_FAILED_TOPIC_BUDGET_EXHAUSTED"
    except Exception:
        return False, (
            "READ_FAILED_NAVIGATE_EXCEPTION" if stage == "navigate" else "READ_FAILED_SCROLL_EXCEPTION"
        )


async def _recover_timings_rate_limits(
    page,
    tracker: TopicTimingsTracker,
    *,
    topic_urls: dict[int, str],
    deadline: float,
    recorder: PublicRecorder,
    slot_alias: str,
) -> bool:
    """Park the document, honor the server wait, then confirm a fresh natural POST."""
    while tracker.has_pending_rate_limit:
        recorder.emit(slot_alias, "timings-rate-limit", "backoff", code="HTTP_429")
        # A Python sleep leaves Discourse's periodic XHR active. An empty page
        # stops those timers while this context retains its cookies and listener.
        await asyncio.wait_for(safe_goto(page, "about:blank"), timeout=10)
        while True:
            if any(topic_id not in topic_urls for topic_id in tracker.pending_rate_limit_topics):
                recorder.emit(slot_alias, "timings-rate-limit", "failed", code="TOPIC_PROOF_MISSING")
                return False
            now = time.monotonic()
            delay = max(0.0, tracker.rate_limit_not_before - now)
            if delay >= deadline - now or now >= deadline:
                recorder.emit(slot_alias, "timings-rate-limit", "failed", code="BACKOFF_EXCEEDS_BUDGET")
                return False
            if delay <= 0:
                break
            await asyncio.sleep(min(1.0, delay))
        topic_id = tracker.pending_rate_limit_topics[0]
        if not tracker.begin_rate_limit_retry(topic_id):
            recorder.emit(slot_alias, "timings-rate-limit", "failed", code="RECOVERY_ATTEMPTS_EXHAUSTED")
            return False
        recorder.emit(slot_alias, "timings-rate-limit", "resumed", code="NATURAL_POST_REQUIRED")
        recovered_before = tracker.recovered_rate_limit_count
        # An explicit post URL avoids reopening a previously accepted topic at
        # its remembered end. The number comes from the rejected frontend POST.
        retry_url = _timings_recovery_url(
            topic_urls[topic_id], topic_id=topic_id, post_number=tracker.rate_limit_post_number(topic_id),
        )
        if retry_url is None:
            recorder.emit(slot_alias, "timings-rate-limit", "failed", code="TOPIC_PROOF_MISSING")
            return False
        retry_deadline = min(deadline, time.monotonic() + _ONESHOT_TIMINGS_RECOVERY_ATTEMPT_SECONDS)
        try:
            await _run_until_timings_rate_limit(
                _read_topic_before_deadline(page, retry_url, min(retry_deadline, time.monotonic() + 20)),
                tracker,
                page=page,
            )
            if not tracker.is_confirmed(topic_id):
                await _run_until_timings_rate_limit(
                    _wait_for_recovery_timing(page, tracker, topic_id, retry_deadline),
                    tracker, page=page,
                )
        except _TimingsRateLimitPause:
            continue
        if tracker.recovered_rate_limit_count > recovered_before:
            recorder.emit(
                slot_alias, "timings-rate-limit", "recovered",
                code=f"COUNT_{tracker.recovered_rate_limit_count}",
            )
    return True


def _timings_recovery_url(topic_url: str, *, topic_id: int, post_number: int) -> str | None:
    try:
        if type(post_number) is not int or not 0 < post_number < 2**63:
            return None
        parsed = urlsplit(topic_url)
        parts = parsed.path.rstrip("/").split("/")
        if (
            parsed.scheme != "https" or parsed.hostname != "linux.do"
            or parsed.username is not None or parsed.password is not None or parsed.port not in {None, 443}
            or len(parts) not in {4, 5} or parts[1] != "t" or parts[3] != str(topic_id)
            or not parts[2]
        ):
            return None
        return f"{_BASE_URL}{'/'.join(parts[:4])}/{post_number}"
    except ValueError:
        return None


async def _wait_for_recovery_timing(page, tracker: TopicTimingsTracker, topic_id: int, deadline: float) -> None:
    """Use the frontend's topic-exit flush or its regular minute-long flush."""
    reading_url = page.url
    home_clicked = False
    try:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            return
        home = await asyncio.wait_for(page.query_selector(".d-header .title a[href]"), timeout=min(3.0, remaining))
        if home is not None:
            href = await asyncio.wait_for(
                home.get_attribute("href"), timeout=min(3.0, max(0.0, deadline - time.monotonic())),
            )
            # Only click the site's existing home link. Discourse handles this
            # as a route transition, whose deactivate hook flushes measured
            # onscreen time even when the posts were already marked read.
            target = await asyncio.wait_for(
                home.get_attribute("target"), timeout=min(3.0, max(0.0, deadline - time.monotonic())),
            )
            if href in {"/", _BASE_URL, f"{_BASE_URL}/"} and target in {None, "", "_self"}:
                home_clicked = True
                await asyncio.wait_for(
                    home.click(timeout=5_000), timeout=min(5.0, max(0.0, deadline - time.monotonic())),
                )
    except Exception:
        # Themes can replace the header. Stay on the actual reading page and
        # allow the regular >60 second flush to submit its own measured data.
        pass
    if home_clicked and not tracker.is_confirmed(topic_id):
        if await tracker.wait_for_confirmation(
            topic_id, timeout_seconds=min(5.0, max(0.0, deadline - time.monotonic())),
        ):
            return
        # A themed home link may navigate the whole document. Return to actual
        # reading if it produced no usable timing. Preserve in-flight requests
        # so a slow response can settle and rotate cookies before navigation.
        if tracker.has_pending_requests:
            await tracker.wait_for_settlement(timeout_seconds=max(0.0, deadline - time.monotonic()))
        if tracker.is_confirmed(topic_id):
            return
        if not tracker.has_pending_requests and not tracker.rate_limit_pause_requested:
            fallback_url = _timings_recovery_url(
                reading_url, topic_id=topic_id, post_number=tracker.rate_limit_post_number(topic_id),
            )
            if fallback_url is not None:
                await _read_topic_before_deadline(page, fallback_url, min(deadline, time.monotonic() + 5))
    await tracker.wait_for_confirmation(
        topic_id, timeout_seconds=max(0.0, deadline - time.monotonic()),
    )


async def _stop_timings_before_cookie_refresh(page, tracker: TopicTimingsTracker) -> bool:
    """Let the final POST finish, then stop the document before reading cookies."""
    shutdown_deadline = time.monotonic() + _ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS

    def remaining_seconds() -> float:
        return max(0.0, shutdown_deadline - time.monotonic())

    await tracker.wait_for_settlement(
        timeout_seconds=min(_ONESHOT_TIMINGS_SETTLE_TIMEOUT_SECONDS, remaining_seconds()),
    )
    try:
        await asyncio.wait_for(
            safe_goto(page, "about:blank"),
            timeout=min(10.0, remaining_seconds()),
        )
    except Exception:
        try:
            await asyncio.wait_for(page.close(), timeout=min(10.0, remaining_seconds()))
        except Exception:
            return False
        return await tracker.wait_for_settlement(timeout_seconds=remaining_seconds())
    if await tracker.wait_for_settlement(
        timeout_seconds=min(_ONESHOT_TIMINGS_STOP_TIMEOUT_SECONDS, remaining_seconds()),
    ):
        return True
    # Navigation can leave a keepalive request outstanding. Close its source
    # page, then use the remaining shutdown budget for the final response and
    # requestfinished events before taking the Cookie snapshot.
    try:
        await asyncio.wait_for(page.close(), timeout=min(10.0, remaining_seconds()))
    except Exception:
        return False
    return await tracker.wait_for_settlement(timeout_seconds=remaining_seconds())


async def run_slot_session(slot: SlotConfig, config, recorder: PublicRecorder) -> SlotResult:
    """Execute one cookie slot in oneshot mode."""
    new_topic_target = _new_topic_target(config)
    result = SlotResult(
        slot_index=slot.slot_index,
        slot_alias=slot.slot_alias,
        started_at=utc_now_iso(),
        new_topic_target=new_topic_target,
        new_topic_target_met=new_topic_target == 0,
    )
    recorder.emit(slot.slot_alias, "slot", "started")
    slot_cookies = _normalize_cookie_dicts(slot.cookie)

    temp_profile = Path(tempfile.mkdtemp(prefix=f"litefupzl-{slot.slot_alias}-"))
    pw = context = main_page = json_page = None
    http_session = None
    http_lock = asyncio.Lock()
    timings_tracker = None
    drain_timings_observations = None
    slot_start = time.monotonic()
    duration_seconds = slot.duration_minutes * 60
    # ``deadline`` is the foreground work deadline. The slot's final tail is
    # deliberately kept available for browser shutdown and Cookie persistence.
    deadline = _foreground_deadline(slot_start, duration_seconds)
    mutual_like_prefetch_task: asyncio.Task | None = None
    mutual_like_prefetch_stop = Event()
    mutual_like_prefetch_result: MutualLikePreparation | None = None
    mutual_like_task: asyncio.Task | None = None
    mutual_like_stop = Event()
    mutual_like_result_recorded = False
    mutual_like_users: list[str] = []
    mutual_like_prefetch_interrupted = False
    mutual_like_recovery_started = False
    prefetch_deadline = slot_start + (duration_seconds / 2) - _ONESHOT_MUTUAL_LIKE_PREFETCH_RESERVE_SECONDS
    mutual_like_global_pause_until = 0.0
    mutual_like_global_pause_event = asyncio.Event()
    event_loop = asyncio.get_running_loop()

    def stop_background_requests() -> None:
        nonlocal mutual_like_prefetch_interrupted
        if mutual_like_prefetch_task is not None and not mutual_like_prefetch_task.done():
            mutual_like_prefetch_interrupted = True
        mutual_like_prefetch_stop.set()
        mutual_like_stop.set()

    def handle_mutual_like_global_rate_limit(delay_seconds: float) -> bool:
        """Coordinate a read-only HTTP limit with the foreground browser loop."""
        nonlocal mutual_like_global_pause_until
        if delay_seconds < 0 or not math.isfinite(delay_seconds):
            return False
        mutual_like_global_pause_until = max(
            mutual_like_global_pause_until,
            time.monotonic() + delay_seconds,
        )
        recorder.emit(slot.slot_alias, "mutual-like-prefetch", "backoff", code="HTTP_429")
        event_loop.call_soon_threadsafe(mutual_like_global_pause_event.set)
        return True

    def start_mutual_like_prefetch(task_deadline: float | None = None) -> asyncio.Task:
        recorder.emit(
            slot.slot_alias, "mutual-like-prefetch", "started",
            code=f"target_count={len(mutual_like_users)}",
        )
        return asyncio.create_task(
            _prefetch_mutual_like_candidates(
                slot_cookies=slot_cookies, config=config, actor_username=username,
                user_agent=browser_user_agent, browser_context=context,
                http_session=http_session, http_lock=http_lock, stop_event=mutual_like_prefetch_stop,
                deadline=prefetch_deadline if task_deadline is None else task_deadline,
                on_rate_limit=handle_mutual_like_global_rate_limit,
            )
        )

    async def maybe_start_mutual_like_pass() -> bool:
        """Start or record the midpoint like phase when its trigger is due."""
        nonlocal mutual_like_prefetch_task, mutual_like_prefetch_stop
        nonlocal mutual_like_prefetch_result, mutual_like_task, mutual_like_stop
        nonlocal mutual_like_result_recorded, mutual_like_recovery_started
        if (
            mutual_like_recovery_started
            and mutual_like_prefetch_task is not None
            and not mutual_like_prefetch_task.done()
        ):
            return False
        if (
            mutual_like_result_recorded
            or mutual_like_task is not None
            or not mutual_like_users
            or time.monotonic() < slot_start + (duration_seconds / 2)
            or (mutual_like_prefetch_task is not None and time.monotonic() < prefetch_deadline)
        ):
            return False
        if mutual_like_prefetch_task is not None:
            await _finish_mutual_like_task(
                mutual_like_prefetch_task,
                mutual_like_prefetch_stop,
                timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
            )
            try:
                mutual_like_prefetch_result = mutual_like_prefetch_task.result()
            except BaseException:
                mutual_like_prefetch_result = MutualLikePreparation(
                    enabled=True,
                    target_count=len(mutual_like_users),
                    stopped=True,
                    warning_code="MUTUAL_LIKE_WARNING",
                )
            mutual_like_prefetch_task = None
        if mutual_like_prefetch_result is None:
            mutual_like_prefetch_result = MutualLikePreparation(
                enabled=True,
                target_count=len(mutual_like_users),
                stopped=True,
                warning_code="MUTUAL_LIKE_WARNING",
            )
        if (
            not mutual_like_recovery_started
            and not mutual_like_prefetch_result.prepared_candidates
            and mutual_like_prefetch_result.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
            and time.monotonic() < deadline
        ):
            # A detail request can hit its Retry-After window exactly as the
            # prefetch half ends. Give the same bounded worker a single
            # second-half retry window instead of discarding the scan.
            mutual_like_recovery_started = True
            mutual_like_prefetch_stop = Event()
            mutual_like_prefetch_result = None
            mutual_like_prefetch_task = start_mutual_like_prefetch(deadline)
            recorder.emit(
                slot.slot_alias,
                "mutual-like-prefetch",
                "retry",
                code="MIDPOINT_RATE_LIMIT_RECOVERY",
            )
            return True
        if mutual_like_prefetch_result.stopped:
            completed_like_result = MutualLikeResult(
                enabled=mutual_like_prefetch_result.enabled,
                target_count=mutual_like_prefetch_result.target_count,
                quota_per_target=mutual_like_prefetch_result.quota_per_target,
                stopped=True,
                warning_code=mutual_like_prefetch_result.warning_code,
                artifacts=list(mutual_like_prefetch_result.artifacts),
            )
            _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
            mutual_like_result_recorded = True
            return True
        mutual_like_stop = Event()
        mutual_like_task = asyncio.create_task(
            _execute_prefetched_mutual_likes(
                slot_cookies=slot_cookies,
                preparation=mutual_like_prefetch_result,
                actor_username=username,
                user_agent=browser_user_agent,
                browser_context=context,
                http_session=http_session,
                http_lock=http_lock,
                stop_event=mutual_like_stop,
                slot_alias=slot.slot_alias,
            )
        )
        recorder.emit(slot.slot_alias, "mutual-like", "started", code="PREFETCHED_QUEUE")
        return True

    try:
        pw, context, main_page, json_page = await asyncio.wait_for(
            _create_browser_context(
                temp_profile=temp_profile,
                config=config,
            ),
            timeout=_ONESHOT_BROWSER_STARTUP_TIMEOUT_SECONDS,
        )
        recorder.emit(slot.slot_alias, "browser", "ready")
        recorder.emit(slot.slot_alias, "login-check", "started")
        main_page, _ = await _prewarm_and_replace_login_page(
            context,
            main_page,
            recorder=recorder,
            slot_alias=slot.slot_alias,
        )
        timings_tracker = TopicTimingsTracker()
        drain_timings_observations = attach_topics_timing_observer(
            main_page,
            recorder,
            slot.slot_alias,
            config.browser_name,
            tracker=timings_tracker,
            on_rate_limit=stop_background_requests,
        )
        browser_user_agent = await _get_browser_user_agent(main_page)
        http_session = create_authenticated_session(
            slot_cookies,
            user_agent=browser_user_agent,
        )
        ua_summary = _summarize_user_agent(browser_user_agent)
        result.browser_user_agent_linux_like = ua_summary["linux_like"]
        result.browser_user_agent_windows_like = ua_summary["windows_like"]

        try:
            # The login helper may inject credentials immediately. A later
            # driver crash cannot prove that the server left the token intact.
            result.cookie_injection_started = True
            login_state = await asyncio.wait_for(
                _ensure_logged_in(
                    main_page,
                    context,
                    slot.cookie,
                    slot_cookies=slot_cookies,
                    recorder=recorder,
                    slot_alias=slot.slot_alias,
                    http_session=http_session,
                    user_agent=browser_user_agent,
                ),
                timeout=_ONESHOT_LOGIN_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            if _browser_driver_failed(main_page):
                _mark_browser_driver_crash(result, recorder, slot.slot_alias)
                return _finish_result(result)
            result.status = SlotStatus.RUNTIME_ERROR
            result.warning_codes.append(WarningCode.RUNTIME_WARNING.value)
            recorder.emit(slot.slot_alias, "login-check", "warning", level="warning", code="LOGIN_TIMEOUT")
            return _finish_result(result)
        if login_state == "browser_driver_crashed":
            _mark_browser_driver_crash(result, recorder, slot.slot_alias)
            return _finish_result(result)
        if login_state == "cookie_invalid":
            result.status = SlotStatus.COOKIE_INVALID
            recorder.emit(slot.slot_alias, "login-check", "failed", level="error", code="COOKIE_INVALID")
            return _finish_result(result)
        if login_state == "cf_blocked":
            result.status = SlotStatus.CF_BLOCKED
            result.cf_seen = True
            result.warning_codes.append(WarningCode.CF_BLOCKED.value)
            recorder.emit(slot.slot_alias, "login-check", "warning", level="warning", code="CF_BLOCKED")
            return _finish_result(result)
        if login_state != "ok":
            result.status = SlotStatus.RUNTIME_ERROR
            result.warning_codes.append(WarningCode.RUNTIME_WARNING.value)
            recorder.emit(slot.slot_alias, "login-check", "warning", level="warning", code="LOGIN_CHECK_INCONCLUSIVE")
            return _finish_result(result)

        username = await _extract_username(main_page)
        if username is None:
            username = await _run_http_with_cookie_sync(
                context,
                http_session,
                extract_current_username_via_http,
                slot_cookies,
                _BASE_URL,
                user_agent=browser_user_agent,
            )
        if username is None:
            result.status = SlotStatus.COOKIE_INVALID
            _emit_login_probe(recorder, slot.slot_alias, "identity", "missing")
            recorder.emit(slot.slot_alias, "identity", "failed", level="error", code="COOKIE_INVALID", public=False)
            recorder.emit(slot.slot_alias, "login-check", "failed", level="error", code="COOKIE_INVALID")
            return _finish_result(result)

        result.username_observed = True
        recorder.emit(slot.slot_alias, "identity", "ok", code="USERNAME_PRESENT", public=False)

        security_state = await _probe_security_preferences_via_browser(main_page, username)
        _emit_login_probe(recorder, slot.slot_alias, "security", security_state)
        if security_state == "cf_blocked":
            result.status = SlotStatus.CF_BLOCKED
            result.cf_seen = True
            result.warning_codes.append(WarningCode.CF_BLOCKED.value)
            recorder.emit(slot.slot_alias, "login-proof", "failed", level="error", code="CF_BLOCKED", public=False)
            recorder.emit(slot.slot_alias, "login-check", "warning", level="warning", code="CF_BLOCKED")
            return _finish_result(result)
        if security_state != "ok":
            result.status = SlotStatus.COOKIE_INVALID
            recorder.emit(
                slot.slot_alias,
                "login-proof",
                "failed",
                level="error",
                code=f"SECURITY_PREFERENCES_{security_state.upper()}",
                public=False,
            )
            recorder.emit(slot.slot_alias, "login-check", "failed", level="error", code="LOGIN_CHECK_FAILED")
            return _finish_result(result)
        result.security_preferences_ok = True
        recorder.emit(slot.slot_alias, "login-proof", "ok", code="SECURITY_PREFERENCES_OK", public=False)

        device_probe_result = await _probe_security_preferences_device_list_via_browser(
            main_page,
            username,
        )
        device_state, device_proof = _normalize_security_device_probe_result(
            device_probe_result
        )
        result.current_device_row_count = int(
            device_proof.get("current_device_row_count") or 0
        )
        result.current_device_platform_linux_like = bool(
            device_proof.get("current_device_platform_linux_like")
        )
        result.current_device_platform_windows_like = bool(
            device_proof.get("current_device_platform_windows_like")
        )
        result.current_device_platform_macos_like = bool(
            device_proof.get("current_device_platform_macos_like")
        )
        result.current_device_platform_android_like = bool(
            device_proof.get("current_device_platform_android_like")
        )
        result.current_device_platform_unknown = bool(
            device_proof.get("current_device_platform_unknown")
        )
        result.current_device_browser_firefox_like = bool(
            device_proof.get("current_device_browser_firefox_like")
        )
        result.current_device_browser_chromium_like = bool(
            device_proof.get("current_device_browser_chromium_like")
        )
        result.current_device_browser_webkit_like = bool(
            device_proof.get("current_device_browser_webkit_like")
        )
        result.current_device_browser_unknown = bool(
            device_proof.get("current_device_browser_unknown")
        )
        if device_state == "cf_blocked":
            result.status = SlotStatus.CF_BLOCKED
            result.cf_seen = True
            result.warning_codes.append(WarningCode.CF_BLOCKED.value)
            recorder.emit(slot.slot_alias, "login-device-proof", "failed", level="error", code="CF_BLOCKED", public=False)
            recorder.emit(slot.slot_alias, "login-check", "warning", level="warning", code="CF_BLOCKED")
            return _finish_result(result)
        if device_state == "cookie_invalid":
            result.status = SlotStatus.COOKIE_INVALID
            recorder.emit(
                slot.slot_alias,
                "login-device-proof",
                "failed",
                level="error",
                code="CURRENT_SESSION_DEVICE_COOKIE_INVALID",
                public=False,
            )
            recorder.emit(slot.slot_alias, "login-check", "failed", level="error", code="LOGIN_CHECK_FAILED")
            return _finish_result(result)
        if device_state != "ok":
            result.warning_codes.append(WarningCode.LOGIN_DEVICE_PROOF_INCONCLUSIVE.value)
            device_code = {
                "missing": "CURRENT_SESSION_DEVICE_MISSING",
                "ambiguous": "CURRENT_SESSION_DEVICE_AMBIGUOUS",
            }.get(device_state, "CURRENT_SESSION_DEVICE_INCONCLUSIVE")
            recorder.emit(
                slot.slot_alias,
                "login-device-proof",
                "warning",
                level="warning",
                code=device_code,
                public=False,
            )
            recorder.emit(
                slot.slot_alias,
                "login-check",
                "warning",
                level="warning",
                code=WarningCode.LOGIN_DEVICE_PROOF_INCONCLUSIVE.value,
            )
        else:
            result.security_device_ok = True
            result.security_current_device_ok = True
            # Deprecated compatibility field: it is observation-only and no
            # longer determines login success under Camoufox spoofing.
            result.active_linux_device_ok = result.current_device_platform_linux_like

        result.login_ok = True
        result.same_context_login_proof_ok = True
        if device_state == "ok":
            recorder.emit(slot.slot_alias, "login-device-proof", "ok", code="CURRENT_SESSION_DEVICE_OK", public=False)
        recorder.emit(slot.slot_alias, "login-check", "ok")

        try:
            user_info = await _run_http_with_cookie_sync(
                context,
                http_session,
                get_user_info_via_http,
                slot_cookies,
                _BASE_URL,
                username,
                user_agent=browser_user_agent,
            )
        except Exception:
            user_info = None
            result.warning_codes.append(WarningCode.USER_INFO_UNAVAILABLE.value)
            recorder.emit(slot.slot_alias, "user-info", "warning", level="warning", code=WarningCode.USER_INFO_UNAVAILABLE.value)

        if user_info and (user_info.suspended_till is not None or user_info.silenced_till is not None):
            result.status = SlotStatus.ACCOUNT_BLOCKED
            recorder.emit(slot.slot_alias, "account-check", "failed", level="error", code="ACCOUNT_BLOCKED")
            return _finish_result(result)

        try:
            topic_list = await _build_topic_queue(
                slot_cookies,
                config,
                user_agent=browser_user_agent,
                browser_context=context,
                http_session=http_session,
                http_lock=http_lock,
                json_page=json_page,
            )
        except Exception:
            topic_list = []

        if not topic_list:
            result.warning_codes.append(WarningCode.TOPIC_FETCH_FAILED.value)
            if result.new_topic_target > 0:
                result.warning_codes.append(WarningCode.NEW_TOPIC_POOL_EXHAUSTED.value)
                recorder.emit(
                    slot.slot_alias,
                    "new-topic-pool",
                    "warning",
                    level="warning",
                    code=WarningCode.NEW_TOPIC_POOL_EXHAUSTED.value,
                )
            _record_new_topic_target_status(result, recorder, slot.slot_alias)
            result.status = SlotStatus.WARNING
            recorder.emit(slot.slot_alias, "topic-list", "warning", level="warning", code=WarningCode.TOPIC_FETCH_FAILED.value)
            return _finish_result(result)

        unseen_topic_count = sum(1 for topic in topic_list if _is_countable_new_topic(topic))
        if unseen_topic_count < result.new_topic_target:
            result.warning_codes.append(WarningCode.NEW_TOPIC_POOL_EXHAUSTED.value)
            recorder.emit(
                slot.slot_alias,
                "new-topic-pool",
                "warning",
                level="warning",
                code=WarningCode.NEW_TOPIC_POOL_EXHAUSTED.value,
            )

        mutual_like_users = list(getattr(config, "mutual_like_users", []) or [])
        if mutual_like_users:
            prefetch_deadline = min(deadline, prefetch_deadline)
            mutual_like_prefetch_task = start_mutual_like_prefetch()

        visited: set[int] = set()
        countable_new_topic_ids: set[int] = set()
        counted_new_topic_ids: set[int] = set()
        topic_index = 0
        read_warning_seen = False
        last_read_failure_code: str | None = None
        topic_urls = {topic.id: topic.url for topic in topic_list}

        while time.monotonic() < deadline:
            if mutual_like_global_pause_until > time.monotonic():
                mutual_like_global_pause_event.clear()
                await asyncio.wait_for(safe_goto(main_page, "about:blank"), timeout=10)
                while True:
                    remaining_pause = mutual_like_global_pause_until - time.monotonic()
                    if remaining_pause <= 0:
                        break
                    remaining_slot = deadline - time.monotonic()
                    if remaining_slot <= 0:
                        break
                    await asyncio.sleep(min(1.0, remaining_pause, remaining_slot))
                if time.monotonic() >= deadline:
                    break
            else:
                mutual_like_global_pause_event.clear()
            if mutual_like_prefetch_task is not None and mutual_like_prefetch_task.done():
                try:
                    mutual_like_prefetch_result = mutual_like_prefetch_task.result()
                except BaseException:
                    mutual_like_prefetch_result = MutualLikePreparation(
                        enabled=True,
                        target_count=len(mutual_like_users),
                        stopped=True,
                        warning_code="MUTUAL_LIKE_WARNING",
                    )
                recorder.emit(
                    slot.slot_alias,
                    "mutual-like-prefetch",
                    "finished",
                    code=f"candidates={len(mutual_like_prefetch_result.prepared_candidates)}",
                )
                mutual_like_prefetch_task = None

            if mutual_like_task is not None and mutual_like_task.done() and not mutual_like_result_recorded:
                try:
                    completed_like_result = mutual_like_task.result()
                except BaseException:
                    completed_like_result = MutualLikeResult(
                        enabled=True,
                        target_count=len(mutual_like_users),
                        stopped=True,
                        warning_code="MUTUAL_LIKE_WARNING",
                    )
                _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
                mutual_like_result_recorded = True
                mutual_like_task = None

            if timings_tracker.has_pending_rate_limit:
                # The response listener stops the cooperative workers at once.
                # Park the document before awaiting their cookie-sync cleanup.
                stop_background_requests()
                await asyncio.wait_for(safe_goto(main_page, "about:blank"), timeout=10)
                restart_prefetch = (
                    mutual_like_prefetch_interrupted
                    and bool(mutual_like_users)
                    and not mutual_like_result_recorded
                    and mutual_like_task is None
                )
                if mutual_like_task is not None:
                    await _finish_mutual_like_task(
                        mutual_like_task,
                        mutual_like_stop,
                        timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                    )
                    if not mutual_like_task.done():
                        recorder.emit(slot.slot_alias, "timings-rate-limit", "failed", code="BACKGROUND_STOP_TIMEOUT")
                        break
                    try:
                        completed_like_result = mutual_like_task.result()
                    except BaseException:
                        completed_like_result = MutualLikeResult(
                            enabled=True,
                            target_count=len(mutual_like_users),
                            stopped=True,
                            warning_code="MUTUAL_LIKE_WARNING",
                        )
                    _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
                    mutual_like_result_recorded = True
                    mutual_like_task = None
                if mutual_like_prefetch_task is not None:
                    await _finish_mutual_like_task(
                        mutual_like_prefetch_task,
                        mutual_like_prefetch_stop,
                        timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                    )
                    if not mutual_like_prefetch_task.done():
                        recorder.emit(slot.slot_alias, "timings-rate-limit", "failed", code="BACKGROUND_STOP_TIMEOUT")
                        break
                    try:
                        mutual_like_prefetch_result = mutual_like_prefetch_task.result()
                    except BaseException:
                        mutual_like_prefetch_result = MutualLikePreparation(
                            enabled=True,
                            target_count=len(mutual_like_users),
                            stopped=True,
                            warning_code="MUTUAL_LIKE_WARNING",
                        )
                    mutual_like_prefetch_task = None
                if mutual_like_prefetch_result is not None and any(
                    artifact.get("status_code") in {403, 429} or artifact.get("skip_reason") == "challenge"
                    for artifact in mutual_like_prefetch_result.artifacts
                ):
                    restart_prefetch = False
                recovered = await _recover_timings_rate_limits(
                    main_page, timings_tracker, topic_urls=topic_urls, deadline=deadline,
                    recorder=recorder, slot_alias=slot.slot_alias,
                )
                if not recovered:
                    break
                mutual_like_prefetch_interrupted = False
                if restart_prefetch:
                    now = time.monotonic()
                    if now >= prefetch_deadline:
                        remaining = deadline - now - _ONESHOT_MUTUAL_LIKE_PREFETCH_RESERVE_SECONDS
                        prefetch_deadline = now + max(0.0, remaining / 2)
                    if now < prefetch_deadline:
                        mutual_like_prefetch_stop = Event()
                        mutual_like_prefetch_result = None
                        mutual_like_prefetch_task = start_mutual_like_prefetch()
            _reconcile_confirmed_new_topics(
                eligible_topic_ids=countable_new_topic_ids,
                counted_topic_ids=counted_new_topic_ids,
                tracker=timings_tracker,
                result=result,
                recorder=recorder,
            )
            if topic_index >= len(topic_list):
                if mutual_like_prefetch_task is not None:
                    await _finish_mutual_like_task(
                        mutual_like_prefetch_task,
                        mutual_like_prefetch_stop,
                        timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                    )
                    if mutual_like_prefetch_task.done():
                        try:
                            mutual_like_prefetch_result = mutual_like_prefetch_task.result()
                        except BaseException:
                            mutual_like_prefetch_result = MutualLikePreparation(
                                enabled=True,
                                target_count=len(mutual_like_users),
                                stopped=True,
                                warning_code="MUTUAL_LIKE_WARNING",
                            )
                        mutual_like_prefetch_task = None
                if mutual_like_task is not None:
                    await _finish_mutual_like_task(
                        mutual_like_task,
                        mutual_like_stop,
                        timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                    )
                    try:
                        completed_like_result = mutual_like_task.result()
                    except BaseException:
                        completed_like_result = MutualLikeResult(
                            enabled=True,
                            target_count=len(mutual_like_users),
                            stopped=True,
                            warning_code="MUTUAL_LIKE_WARNING",
                        )
                    _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
                    mutual_like_result_recorded = True
                    mutual_like_task = None
                try:
                    remaining_target = max(
                        0,
                        result.new_topic_target - result.new_topics_confirmed,
                    )
                    initial_pages, max_pages = _topic_prefetch_page_range(config)
                    refill = await _run_until_mutual_like_global_rate_limit(
                        _run_until_timings_rate_limit(
                            _build_topic_queue(
                                slot_cookies,
                                config,
                                pages=initial_pages if remaining_target else 1,
                                max_pages=max_pages if remaining_target else 1,
                                minimum_unseen_topics=remaining_target,
                                user_agent=browser_user_agent,
                                browser_context=context,
                                http_session=http_session,
                                http_lock=http_lock,
                                json_page=json_page,
                            ),
                            timings_tracker,
                            page=main_page,
                        ),
                        mutual_like_global_pause_event,
                        page=main_page,
                    )
                    refill.sort(key=lambda topic: not _is_countable_new_topic(topic))
                    _append_unique_topics(topic_list, refill)
                    topic_urls.update((topic.id, topic.url) for topic in refill)
                except _TimingsRateLimitPause:
                    continue
                except _MutualLikeGlobalRateLimitPause:
                    continue
                except Exception:
                    result.warning_codes.append(WarningCode.TOPIC_FETCH_FAILED.value)
                    recorder.emit(slot.slot_alias, "topic-refill", "warning", level="warning", code=WarningCode.TOPIC_FETCH_FAILED.value)
                    break

            if topic_index >= len(topic_list):
                if (
                    mutual_like_recovery_started
                    and mutual_like_prefetch_task is not None
                    and not mutual_like_prefetch_task.done()
                ):
                    await asyncio.sleep(0)
                    continue
                if await maybe_start_mutual_like_pass():
                    continue
                break

            topic = topic_list[topic_index]
            topic_index += 1

            if topic.id in visited:
                continue
            visited.add(topic.id)

            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                break

            is_countable_new_topic = _is_countable_new_topic(topic)
            if is_countable_new_topic:
                countable_new_topic_ids.add(topic.id)
            remaining_new_topics = max(
                0,
                result.new_topic_target - result.new_topics_confirmed,
            )
            topic_budget_seconds = _topic_time_budget_seconds(
                remaining_seconds=remaining,
                remaining_new_topics=remaining_new_topics,
                is_countable_new_topic=is_countable_new_topic,
            )
            topic_deadline = min(deadline, time.monotonic() + topic_budget_seconds)

            timings_tracker.prepare(topic.id)
            try:
                read_completed, read_failure_code = await _run_until_mutual_like_global_rate_limit(
                    _run_until_timings_rate_limit(
                        _read_topic_before_deadline(main_page, topic.url, topic_deadline),
                        timings_tracker, page=main_page,
                    ),
                    mutual_like_global_pause_event,
                    page=main_page,
                )
                if read_completed:
                    result.read_ok = True
                    result.read_same_context_ok = result.same_context_login_proof_ok
                    recorder.emit(slot.slot_alias, "read", "ok")
                else:
                    read_warning_seen = True
                    last_read_failure_code = read_failure_code or WarningCode.READ_FAILED.value
            except _TimingsRateLimitPause:
                # Re-enter through the slot-level recovery path so prefetch and
                # execution are drained before any retry or cooldown sleep.
                visited.discard(topic.id)
                topic_index -= 1
                continue
            except _MutualLikeGlobalRateLimitPause:
                visited.discard(topic.id)
                topic_index -= 1
                continue
            except SessionFatalError:
                result.cf_seen = True
                result.warning_codes.append(WarningCode.CF_BLOCKED.value)
                recorder.emit(slot.slot_alias, "navigate", "warning", level="warning", code=WarningCode.CF_BLOCKED.value)
            except TimeoutError:
                read_warning_seen = True
                last_read_failure_code = "READ_FAILED_TOPIC_BUDGET_EXHAUSTED"
            except Exception:
                read_warning_seen = True
                last_read_failure_code = "READ_FAILED_SCROLL_EXCEPTION"
            finally:
                _reconcile_confirmed_new_topics(
                    eligible_topic_ids=countable_new_topic_ids,
                    counted_topic_ids=counted_new_topic_ids,
                    tracker=timings_tracker,
                    result=result,
                    recorder=recorder,
                )
                target_still_missing = result.new_topics_confirmed < result.new_topic_target
                if is_countable_new_topic and target_still_missing and not timings_tracker.has_pending_rate_limit:
                    confirmation_timeout = min(
                        _ONESHOT_TOPIC_TIMINGS_CONFIRM_TIMEOUT_SECONDS,
                        max(0.0, topic_deadline - time.monotonic()),
                    )
                    try:
                        timings_confirmed = await _run_until_timings_rate_limit(
                            timings_tracker.wait_for_confirmation(topic.id, timeout_seconds=confirmation_timeout),
                            timings_tracker,
                            page=main_page,
                        )
                    except _TimingsRateLimitPause:
                        timings_confirmed = False
                else:
                    # Once the hard minimum is met, keep reading without adding
                    # a five-second confirmation stall to every later topic.
                    timings_confirmed = timings_tracker.is_confirmed(topic.id)
                _reconcile_confirmed_new_topics(
                    eligible_topic_ids=countable_new_topic_ids,
                    counted_topic_ids=counted_new_topic_ids,
                    tracker=timings_tracker,
                    result=result,
                    recorder=recorder,
                )
                if is_countable_new_topic and target_still_missing and not timings_confirmed:
                    recorder.emit(
                        slot.slot_alias,
                        "new-topic",
                        "unconfirmed",
                        level="warning",
                        code="TIMINGS_NOT_CONFIRMED",
                    )

            if timings_tracker.has_pending_rate_limit:
                continue
            await maybe_start_mutual_like_pass()

        if mutual_like_prefetch_task is not None:
            await _finish_mutual_like_task(
                mutual_like_prefetch_task,
                mutual_like_prefetch_stop,
                timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
            )
            if mutual_like_prefetch_task.done():
                try:
                    mutual_like_prefetch_result = mutual_like_prefetch_task.result()
                except BaseException:
                    mutual_like_prefetch_result = MutualLikePreparation(
                        enabled=True,
                        target_count=len(mutual_like_users),
                        stopped=True,
                        warning_code="MUTUAL_LIKE_WARNING",
                    )
                mutual_like_prefetch_task = None
        if mutual_like_task is not None:
            await _finish_mutual_like_task(
                mutual_like_task,
                mutual_like_stop,
                timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
            )
            try:
                completed_like_result = mutual_like_task.result()
            except BaseException:
                completed_like_result = MutualLikeResult(
                    enabled=True,
                    target_count=len(mutual_like_users),
                    stopped=True,
                    warning_code="MUTUAL_LIKE_WARNING",
                )
            _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
            mutual_like_result_recorded = True
            mutual_like_task = None
        if mutual_like_prefetch_result is not None and not mutual_like_result_recorded:
            _record_mutual_like_result(
                result,
                MutualLikeResult(
                    enabled=mutual_like_prefetch_result.enabled,
                    target_count=mutual_like_prefetch_result.target_count,
                    quota_per_target=mutual_like_prefetch_result.quota_per_target,
                    stopped=mutual_like_prefetch_result.stopped,
                    warning_code=mutual_like_prefetch_result.warning_code,
                    artifacts=list(mutual_like_prefetch_result.artifacts),
                ),
                recorder,
                slot.slot_alias,
            )
            mutual_like_result_recorded = True

        _reconcile_confirmed_new_topics(
            eligible_topic_ids=countable_new_topic_ids,
            counted_topic_ids=counted_new_topic_ids,
            tracker=timings_tracker,
            result=result,
            recorder=recorder,
        )
        _record_new_topic_target_status(result, recorder, slot.slot_alias)

        if read_warning_seen and not result.read_ok:
            result.warning_codes.append(WarningCode.READ_FAILED.value)
            recorder.emit(
                slot.slot_alias,
                "read",
                "warning",
                level="warning",
                code=last_read_failure_code or WarningCode.READ_FAILED.value,
            )

        if result.read_ok:
            result.status = SlotStatus.WARNING if result.warning_codes else SlotStatus.SUCCESS
        elif result.cf_seen:
            result.status = SlotStatus.CF_BLOCKED
        else:
            result.status = SlotStatus.WARNING if result.warning_codes else SlotStatus.RUNTIME_ERROR

        recorder.emit(slot.slot_alias, "slot", result.status.value)
        return _finish_result(result)

    except SessionFatalError:
        result.cf_seen = True
        result.warning_codes.append(WarningCode.CF_BLOCKED.value)
        result.status = SlotStatus.CF_BLOCKED
        recorder.emit(slot.slot_alias, "slot", "warning", level="warning", code=WarningCode.CF_BLOCKED.value)
        return _finish_result(result)
    except Exception as exc:
        if _is_browser_driver_failure(exc) or (main_page is not None and _browser_driver_failed(main_page)):
            _mark_browser_driver_crash(result, recorder, slot.slot_alias)
        else:
            result.warning_codes.append(WarningCode.RUNTIME_WARNING.value)
            result.status = SlotStatus.RUNTIME_ERROR
            recorder.emit(slot.slot_alias, "slot", "failed", level="error", code="RUNTIME_ERROR")
        return _finish_result(result)
    finally:
        async def finalize_slot() -> None:
            nonlocal mutual_like_prefetch_task, mutual_like_task, mutual_like_result_recorded, mutual_like_prefetch_result
            if mutual_like_prefetch_task is not None:
                await _finish_mutual_like_task(
                    mutual_like_prefetch_task,
                    mutual_like_prefetch_stop,
                    timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                )
                if mutual_like_prefetch_task.done():
                    try:
                        mutual_like_prefetch_result = mutual_like_prefetch_task.result()
                    except BaseException:
                        mutual_like_prefetch_result = MutualLikePreparation(
                            enabled=True,
                            target_count=len(mutual_like_users),
                            stopped=True,
                            warning_code="MUTUAL_LIKE_WARNING",
                        )
                    mutual_like_prefetch_task = None
            if mutual_like_task is not None:
                await _finish_mutual_like_task(
                    mutual_like_task,
                    mutual_like_stop,
                    timeout_seconds=_ONESHOT_MUTUAL_LIKE_STOP_TIMEOUT_SECONDS,
                )
                try:
                    completed_like_result = mutual_like_task.result()
                except BaseException:
                    completed_like_result = MutualLikeResult(
                        enabled=True,
                        target_count=len(mutual_like_users),
                        stopped=True,
                        warning_code="MUTUAL_LIKE_WARNING",
                    )
                _record_mutual_like_result(result, completed_like_result, recorder, slot.slot_alias)
                mutual_like_result_recorded = True
                mutual_like_task = None
            if mutual_like_prefetch_result is not None and not mutual_like_result_recorded:
                _record_mutual_like_result(
                    result,
                    MutualLikeResult(
                        enabled=mutual_like_prefetch_result.enabled,
                        target_count=mutual_like_prefetch_result.target_count,
                        quota_per_target=mutual_like_prefetch_result.quota_per_target,
                        stopped=mutual_like_prefetch_result.stopped,
                        warning_code=mutual_like_prefetch_result.warning_code,
                        artifacts=list(mutual_like_prefetch_result.artifacts),
                    ),
                    recorder,
                    slot.slot_alias,
                )
                mutual_like_result_recorded = True
            timings_stopped = True
            if timings_tracker is not None and main_page is not None:
                try:
                    timings_stopped = await asyncio.wait_for(
                        _stop_timings_before_cookie_refresh(main_page, timings_tracker),
                        timeout=_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS + 1.0,
                    )
                except Exception:
                    timings_stopped = False
            if json_page is not None:
                try:
                    await asyncio.wait_for(json_page.close(), timeout=10)
                except Exception:
                    timings_stopped = False
            if context is not None and result.login_ok:
                if not timings_stopped:
                    # A keepalive request can rotate cookies after its source
                    # page closes. Preserve the existing Secret while the
                    # browser's final authenticated state remains unsettled.
                    result.cookie_refresh_ok = False
                    result.warning_codes.append(WarningCode.COOKIE_STATE_UNCERTAIN.value)
                    _mark_cookie_refresh_failure(result)
                    recorder.emit(
                        slot.slot_alias, "cookie-refresh", "warning", level="warning",
                        code="COOKIE_REFRESH_STATE_UNCERTAIN",
                    )
                else:
                    try:
                        await asyncio.wait_for(
                            _finalize_cookie_refresh(context, slot, config, result, recorder),
                            timeout=_ONESHOT_COOKIE_FINALIZE_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        _mark_cookie_refresh_failure(result)
                        recorder.emit(
                            slot.slot_alias, "cookie-refresh", "warning", level="warning",
                            code="COOKIE_REFRESH_FINALIZE_TIMEOUT",
                        )
            if http_session is not None:
                try:
                    http_session.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=10)
                except Exception:
                    timings_stopped = False
            if pw is not None:
                try:
                    await asyncio.wait_for(pw.stop(), timeout=10)
                except Exception:
                    pass
            # Retain network listeners through the final cookie write and context
            # close. A response arriving in either operation still belongs to this
            # run, even when earlier POSTs had already returned HTTP 200.
            if drain_timings_observations is not None:
                await drain_timings_observations()
            if timings_tracker is not None:
                result.timings_response_count = timings_tracker.response_count
                result.timings_success_count = timings_tracker.success_count
                result.timings_rejection_count = timings_tracker.rejection_count
                result.timings_rate_limited_count = timings_tracker.rate_limited_count
                result.timings_recovered_rate_limit_count = timings_tracker.recovered_rate_limit_count
                result.timings_unresolved_rejection_count = timings_tracker.unresolved_rejection_count
                result.timings_unconfirmed_count = timings_tracker.unconfirmed_count
                if timings_tracker.rate_limited_count > 0:
                    result.warning_codes.append(WarningCode.TIMINGS_RATE_LIMITED.value)
                    if result.status == SlotStatus.SUCCESS:
                        result.status = SlotStatus.WARNING
                if timings_tracker.unconfirmed_count > 0 or not timings_stopped:
                    result.read_ok = False
                    result.read_same_context_ok = False
                    result.warning_codes.append(WarningCode.TIMINGS_UNCONFIRMED.value)
                    if result.status == SlotStatus.SUCCESS:
                        result.status = SlotStatus.WARNING
                    recorder.emit(
                        slot.slot_alias, "topics-timings", "failed", level="error",
                        code=WarningCode.TIMINGS_UNCONFIRMED.value,
                    )
                if timings_tracker.unresolved_rejection_count > 0:
                    result.read_ok = False
                    result.read_same_context_ok = False
                    result.warning_codes.append(WarningCode.TIMINGS_REJECTED.value)
                    if result.status == SlotStatus.SUCCESS:
                        result.status = SlotStatus.WARNING
                    recorder.emit(
                        slot.slot_alias, "topics-timings", "failed", level="error",
                        code=WarningCode.TIMINGS_REJECTED.value,
                    )
            shutil.rmtree(temp_profile, ignore_errors=True)
            _finish_result(result)

        cleanup = asyncio.create_task(finalize_slot())
        cancelled_error = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled_error = exc
        cleanup.result()
        if cancelled_error is not None:
            raise cancelled_error


async def _create_browser_context(*, temp_profile: Path, config):
    virtual_display = _start_virtual_display_if_needed(config)
    if config.browser_name == "camoufox":
        controller, context, main_page, json_page = await _create_camoufox_context(
            config=config,
            virtual_display_active=virtual_display is not None,
        )
        if virtual_display is not None:
            controller = _CompositeController(controller, virtual_display)
        return controller, context, main_page, json_page

    if config.browser_name in {"patchright-chromium", "chrome"}:
        from patchright.async_api import async_playwright as async_patchright

        pw = await async_patchright().start()
        browser_type = pw.chromium
        browser_name = "chromium"
        add_chromium_stealth_script = False
        add_chromium_launch_args = False
    else:
        pw = await async_playwright().start()
        browser_type = getattr(pw, config.browser_name)
        browser_name = config.browser_name
        add_chromium_stealth_script = browser_name == "chromium"
        add_chromium_launch_args = browser_name == "chromium"
    ctx_options = build_context_options(config.fingerprint)

    launch_kwargs = dict(
        headless=_effective_headless(config, virtual_display_active=virtual_display is not None),
    )
    proxy_options = _build_proxy_options(config)
    if proxy_options:
        launch_kwargs["proxy"] = proxy_options
    if browser_name == "firefox":
        launch_kwargs["firefox_user_prefs"] = {"devtools.jsonview.enabled": False}
    elif add_chromium_launch_args:
        launch_kwargs["ignore_default_args"] = ["--enable-automation"]
        launch_kwargs["args"] = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
        ]

    if config.browser_name == "chrome":
        context = await browser_type.launch_persistent_context(
            str(temp_profile),
            channel="chrome",
            no_viewport=True,
            **launch_kwargs,
        )
    else:
        browser = await browser_type.launch(**launch_kwargs)
        context = await browser.new_context(
            viewport=ctx_options["viewport"],
            locale=ctx_options["locale"],
            timezone_id=_oneshot_timezone_id(),
        )
    if add_chromium_stealth_script:
        await context.add_init_script(_CHROMIUM_STEALTH_INIT_SCRIPT)
    if config.browser_name == "chrome" and context.pages:
        main_page = context.pages[0]
    else:
        main_page = await context.new_page()
    json_page = await context.new_page()
    if virtual_display is not None:
        pw = _CompositeController(pw, virtual_display)
    return pw, context, main_page, json_page


async def _create_camoufox_context(*, config, virtual_display_active: bool = False):
    from camoufox.async_api import AsyncCamoufox

    ctx_options = build_context_options(config.fingerprint)
    viewport = ctx_options["viewport"]
    manager_kwargs = dict(
        headless=_effective_headless(config, virtual_display_active=virtual_display_active),
        locale=[ctx_options["locale"], "zh-CN", "zh", "en-US", "en"],
        window=(viewport["width"], viewport["height"]),
        humanize=True,
        block_webrtc=True,
        disable_coop=True,
        firefox_user_prefs={"devtools.jsonview.enabled": False},
        i_know_what_im_doing=True,
    )
    proxy_options = _build_proxy_options(config)
    if proxy_options:
        manager_kwargs["proxy"] = proxy_options
    manager = AsyncCamoufox(**manager_kwargs)
    browser = await manager.__aenter__()
    # Camoufox already applies its generated viewport, locale, and timezone at
    # launch. Sending Playwright's default viewport payload again is both
    # fingerprint-inconsistent and incompatible with current Camoufox builds.
    context = await browser.new_context(no_viewport=True)
    main_page = await context.new_page()
    json_page = await context.new_page()
    return _CamoufoxController(manager), context, main_page, json_page


def _build_proxy_options(config) -> dict | None:
    proxy_server = getattr(config, "proxy_server", None)
    if not proxy_server:
        return None
    return {"server": proxy_server}


def _effective_headless(config, *, virtual_display_active: bool) -> bool:
    if (
        platform.system() == "Linux"
        and not getattr(config, "headless", True)
        and getattr(config, "virtual_display", True)
    ):
        return not virtual_display_active
    return bool(getattr(config, "headless", True))


def _oneshot_timezone_id() -> str:
    return "Asia/Shanghai"


async def _get_browser_user_agent(page) -> str | None:
    try:
        user_agent = await page.evaluate("() => navigator.userAgent")
    except Exception:
        return None
    return user_agent if isinstance(user_agent, str) and user_agent.strip() else None


def _summarize_user_agent(user_agent: str | None) -> dict[str, bool]:
    lowered = (user_agent or "").lower()
    firefox_like = "firefox" in lowered
    chromium_like = "chrome" in lowered or "chromium" in lowered
    webkit_like = "safari" in lowered or "webkit" in lowered
    return {
        "present": bool(lowered),
        "linux_like": "linux" in lowered or "x11" in lowered,
        "windows_like": "windows" in lowered or "win64" in lowered or "win32" in lowered,
        "macos_like": "macintosh" in lowered or "mac os" in lowered,
        "android_like": "android" in lowered,
        "firefox_like": firefox_like,
        "chromium_like": chromium_like,
        "webkit_like": webkit_like,
        "browser_unknown": not (firefox_like or chromium_like or webkit_like),
    }


def _start_virtual_display_if_needed(config):
    if getattr(config, "headless", True):
        return None
    if not getattr(config, "virtual_display", True):
        return None
    if platform.system() != "Linux":
        return None

    viewport = build_context_options(config.fingerprint)["viewport"]
    try:
        from pyvirtualdisplay import Display
    except Exception:
        return None

    display = Display(
        visible=False,
        size=(viewport["width"], viewport["height"]),
        color_depth=24,
    )
    display.start()
    return display


async def _prewarm_and_replace_login_page(
    context,
    prewarm_page,
    *,
    recorder: PublicRecorder | None = None,
    slot_alias: str | None = None,
):
    """Warm CF anonymously, then discard all challenge-frame page state."""
    if recorder is not None and slot_alias is not None:
        recorder.emit(slot_alias, "login-prewarm", "started")
    try:
        prewarm_ready = await asyncio.wait_for(
            prime_cf_challenge(prewarm_page, _BASE_URL, timeout_seconds=60),
            timeout=120,
        )
    except TimeoutError:
        prewarm_ready = False
        if recorder is not None and slot_alias is not None:
            recorder.emit(
                slot_alias, "login-prewarm", "warning", level="warning",
                code="CF_PREWARM_TIMEOUT",
            )
    finally:
        if recorder is not None and slot_alias is not None:
            recorder.emit(slot_alias, "login-prewarm", "finished")

    try:
        await prewarm_page.close()
        login_page = await context.new_page()
    except Exception as exc:
        _mark_browser_driver_failure(prewarm_page, exc)
        raise
    _attach_session_current_observer(login_page)
    return login_page, prewarm_ready


async def _probe_cookie_login_state_http(
    context,
    http_session,
    function,
    cookies,
    base_url,
    *,
    user_agent: str | None = None,
) -> str:
    kwargs = {"user_agent": user_agent} if user_agent is not None else {}
    if context is not None and http_session is not None:
        return await _run_http_with_cookie_sync(
            context,
            http_session,
            function,
            cookies,
            base_url,
            **kwargs,
        )
    return await asyncio.to_thread(function, cookies, base_url, **kwargs)


async def _ensure_logged_in(
    main_page,
    context,
    cookie_string: str,
    *,
    slot_cookies: list[dict] | None = None,
    recorder: PublicRecorder | None = None,
    slot_alias: str | None = None,
    http_session=None,
    user_agent: str | None = None,
) -> str:
    slot_cookies = slot_cookies or _normalize_cookie_dicts(cookie_string)
    _attach_session_current_observer(main_page)

    browser_state = await _bootstrap_cookie_session(
        main_page,
        context,
        slot_cookies,
        recorder=recorder,
        slot_alias=slot_alias,
    )
    browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
    if browser_state == "browser_driver_crashed":
        return browser_state
    _emit_login_probe(recorder, slot_alias, "bootstrap", browser_state)
    if browser_state == "proof_failed":
        browser_state = "cookie_invalid"
    if await _browser_rejected_login_cookie(
        main_page, browser_state, recorder=recorder, slot_alias=slot_alias
    ):
        return _cookie_invalid_or_driver_crash(main_page)
    if browser_state == "ok":
        return "ok"
    if browser_state == "cf_blocked":
        browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
        _emit_login_probe(recorder, slot_alias, "bootstrap-cf-retry", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            return "cf_blocked"
    if browser_state == "rate_limited":
        browser_state = await _retry_browser_login_after_rate_limit(main_page)
        browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
        _emit_login_probe(recorder, slot_alias, "bootstrap-rate-limit", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
            _emit_login_probe(recorder, slot_alias, "rate-limit-cf-retry", browser_state)
            if browser_state == "proof_failed":
                browser_state = "cookie_invalid"
            if await _browser_rejected_login_cookie(
                main_page, browser_state, recorder=recorder, slot_alias=slot_alias
            ):
                return _cookie_invalid_or_driver_crash(main_page)
            if browser_state == "ok":
                return "ok"
            if browser_state == "cf_blocked":
                return "cf_blocked"

    try:
        await safe_goto(main_page, _HOME_PROBE_URL, timeout=90_000)
    except Exception:
        pass

    browser_state = await _wait_for_browser_login(main_page, timeout_seconds=35)
    browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
    if browser_state == "browser_driver_crashed":
        return browser_state
    _emit_login_probe(recorder, slot_alias, "home", browser_state)
    if browser_state == "proof_failed":
        browser_state = "cookie_invalid"
    if await _browser_rejected_login_cookie(
        main_page, browser_state, recorder=recorder, slot_alias=slot_alias
    ):
        return _cookie_invalid_or_driver_crash(main_page)
    if browser_state == "ok":
        return "ok"
    if browser_state == "cf_blocked":
        browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
        _emit_login_probe(recorder, slot_alias, "home-cf-retry", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            return "cf_blocked"
    if browser_state == "rate_limited":
        browser_state = await _retry_browser_login_after_rate_limit(main_page)
        browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
        _emit_login_probe(recorder, slot_alias, "home-rate-limit", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
            _emit_login_probe(recorder, slot_alias, "home-rate-limit-cf-retry", browser_state)
            if browser_state == "proof_failed":
                browser_state = "cookie_invalid"
            if await _browser_rejected_login_cookie(
                main_page, browser_state, recorder=recorder, slot_alias=slot_alias
            ):
                return _cookie_invalid_or_driver_crash(main_page)
            if browser_state == "ok":
                return "ok"
            if browser_state == "cf_blocked":
                return "cf_blocked"

    try:
        await safe_goto(main_page, _LOGIN_PROBE_URL, timeout=90_000)
    except Exception:
        pass

    browser_state = await _wait_for_browser_login(main_page, timeout_seconds=25)
    browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
    if browser_state == "browser_driver_crashed":
        return browser_state
    _emit_login_probe(recorder, slot_alias, "login-page", browser_state)
    if browser_state == "proof_failed":
        browser_state = "cookie_invalid"
    if await _browser_rejected_login_cookie(
        main_page, browser_state, recorder=recorder, slot_alias=slot_alias
    ):
        return _cookie_invalid_or_driver_crash(main_page)
    if browser_state == "ok":
        return "ok"
    if browser_state == "cf_blocked":
        browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
        _emit_login_probe(recorder, slot_alias, "login-page-cf-retry", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            return "cf_blocked"
    if browser_state == "rate_limited":
        browser_state = await _retry_browser_login_after_rate_limit(main_page)
        browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
        _emit_login_probe(recorder, slot_alias, "login-page-rate-limit", browser_state)
        if browser_state == "proof_failed":
            browser_state = "cookie_invalid"
        if await _browser_rejected_login_cookie(
            main_page, browser_state, recorder=recorder, slot_alias=slot_alias
        ):
            return _cookie_invalid_or_driver_crash(main_page)
        if browser_state == "ok":
            return "ok"
        if browser_state == "cf_blocked":
            browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
            _emit_login_probe(recorder, slot_alias, "login-page-rate-limit-cf-retry", browser_state)
            if browser_state == "proof_failed":
                browser_state = "cookie_invalid"
            if await _browser_rejected_login_cookie(
                main_page, browser_state, recorder=recorder, slot_alias=slot_alias
            ):
                return _cookie_invalid_or_driver_crash(main_page)
            if browser_state == "ok":
                return "ok"
            if browser_state == "cf_blocked":
                return "cf_blocked"

    try:
        http_state = await _probe_cookie_login_state_http(
            context,
            http_session,
            probe_cookie_login_state_via_http,
            slot_cookies,
            _BASE_URL,
            user_agent=user_agent,
        )
    except Exception:
        http_state = "cookie_invalid"
    if http_state == "ok":
        # HTTP-only success is not enough for oneshot: the later read must run
        # in this same Playwright page/context after browser-auth proof.
        _emit_login_probe(recorder, slot_alias, "http-only", http_state)
        return _cookie_invalid_or_driver_crash(main_page)
    _emit_login_probe(recorder, slot_alias, "http", http_state)

    if http_state == "rate_limited":
        for _ in range(_ONESHOT_LOGIN_RATE_LIMIT_MAX_RETRIES):
            await asyncio.sleep(_ONESHOT_LOGIN_RATE_LIMIT_RETRY_SECONDS)
            try:
                await safe_goto(main_page, _HOME_PROBE_URL, timeout=90_000)
            except Exception:
                pass
            browser_state = await _wait_for_browser_login(main_page, timeout_seconds=12)
            browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
            _emit_login_probe(recorder, slot_alias, "http-rate-limit", browser_state)
            if browser_state == "proof_failed":
                browser_state = "cookie_invalid"
            if await _browser_rejected_login_cookie(
                main_page, browser_state, recorder=recorder, slot_alias=slot_alias
            ):
                return _cookie_invalid_or_driver_crash(main_page)
            if browser_state == "ok":
                return "ok"
            if browser_state == "cf_blocked":
                browser_state = await _retry_browser_login_after_cf_block(main_page, slot_cookies)
                _emit_login_probe(recorder, slot_alias, "http-rate-limit-cf-retry", browser_state)
                if browser_state == "proof_failed":
                    browser_state = "cookie_invalid"
                if await _browser_rejected_login_cookie(
                    main_page, browser_state, recorder=recorder, slot_alias=slot_alias
                ):
                    return _cookie_invalid_or_driver_crash(main_page)
                if browser_state == "ok":
                    return "ok"
                if browser_state == "cf_blocked":
                    return "cf_blocked"
            http_state = await _probe_cookie_login_state_http(
                context,
                http_session,
                probe_cookie_login_state_via_http,
                slot_cookies,
                _BASE_URL,
                user_agent=user_agent,
            )
            if http_state == "ok":
                _emit_login_probe(recorder, slot_alias, "http-only", http_state)
                return _cookie_invalid_or_driver_crash(main_page)
            if http_state != "rate_limited":
                _emit_login_probe(recorder, slot_alias, "http", http_state)
                break

    if http_state == "cf_blocked":
        primed = await prime_cf_challenge(main_page, _BASE_URL, timeout_seconds=60)
        if primed:
            try:
                await safe_goto(main_page, _LOGIN_PROBE_URL, timeout=90_000)
            except Exception:
                pass
            browser_state = await _wait_for_browser_login(main_page, timeout_seconds=20)
            browser_state = await _require_authenticated_login_proof(main_page, slot_cookies, browser_state)
            if browser_state == "proof_failed":
                browser_state = "cookie_invalid"
            if browser_state == "ok":
                return "ok"
            http_state = await _probe_cookie_login_state_http(
                context,
                http_session,
                probe_cookie_login_state_via_http,
                slot_cookies,
                _BASE_URL,
                user_agent=user_agent,
            )
            if http_state == "ok":
                _emit_login_probe(recorder, slot_alias, "http-only", http_state)
                return _cookie_invalid_or_driver_crash(main_page)
        return "cf_blocked"

    return _cookie_invalid_or_driver_crash(main_page)


async def _browser_rejected_login_cookie(
    page,
    state: str,
    *,
    recorder: PublicRecorder | None = None,
    slot_alias: str | None = None,
) -> bool:
    """Return True when the browser has proof that the supplied login cookie was cleared."""
    if state != "cookie_invalid":
        return False
    rejected = not await _browser_has_login_cookie(page)
    if rejected:
        _emit_login_probe(recorder, slot_alias, "cookie-rejected", "missing")
    return rejected


def _emit_login_probe(
    recorder: PublicRecorder | None,
    slot_alias: str | None,
    phase: str,
    state: str,
) -> None:
    if recorder is None or slot_alias is None or phase not in _LOGIN_PROBE_PHASES:
        return
    safe_state = state if state in _LOGIN_PROBE_STATES else "unknown"
    recorder.emit(slot_alias, f"login-{phase}", "observed", code=safe_state.upper())


async def _retry_browser_login_after_cf_block(page, slot_cookies: list[dict]) -> str:
    """Give a challenged browser context one more proof-preserving recovery pass."""
    primed = await prime_cf_challenge(page, _BASE_URL, timeout_seconds=60)
    if not primed:
        return "cf_blocked"
    try:
        await safe_goto(page, _HOME_PROBE_URL, timeout=90_000)
    except Exception:
        pass
    browser_state = await _wait_for_browser_login(page, timeout_seconds=25)
    return await _require_authenticated_login_proof(page, slot_cookies, browser_state)


async def _check_logged_in(page) -> bool:
    return await _classify_browser_login_state(page) == "ok"


async def _require_authenticated_login_proof(page, _slot_cookies: list[dict], candidate_state: str) -> str:
    """Require same-browser auth proof without trusting spoofable platform labels."""
    if candidate_state == "browser_driver_crashed" or _browser_driver_failed(page):
        return "browser_driver_crashed"
    if candidate_state != "ok":
        return candidate_state

    username = await _extract_username(page)
    if _browser_driver_failed(page):
        return "browser_driver_crashed"
    if not username:
        if not await _browser_driver_usable(page):
            return "browser_driver_crashed"
        return "proof_failed"

    browser_security_state = await _probe_security_preferences_via_browser(page, username)
    if _browser_driver_failed(page):
        return "browser_driver_crashed"
    if browser_security_state in {"cf_blocked", "rate_limited"}:
        return browser_security_state
    if browser_security_state != "ok":
        if not await _browser_driver_usable(page):
            return "browser_driver_crashed"
        return "proof_failed"

    device_probe_result = await _probe_security_preferences_device_list_via_browser(
        page,
        username,
    )
    browser_device_state, _ = _normalize_security_device_probe_result(
        device_probe_result
    )
    if _browser_driver_failed(page):
        return "browser_driver_crashed"
    if browser_device_state == "ok":
        return "ok"
    if browser_device_state in {"cf_blocked", "rate_limited"}:
        return browser_device_state
    if browser_device_state in {"unknown", "missing", "ambiguous"}:
        if not await _browser_driver_usable(page):
            return "browser_driver_crashed"
        return "ok"

    return "proof_failed"


async def _bootstrap_cookie_session(
    page,
    context,
    slot_cookies: list[dict],
    *,
    recorder: PublicRecorder | None = None,
    slot_alias: str | None = None,
) -> str:
    if recorder is not None and slot_alias is not None:
        recorder.emit(slot_alias, "login-cookie-injection", "started")
    try:
        await context.add_cookies(slot_cookies)
    except Exception as exc:
        if _mark_browser_driver_failure(page, exc):
            return "browser_driver_crashed"
        return "unknown"
    if recorder is not None and slot_alias is not None:
        recorder.emit(slot_alias, "login-cookie-injection", "finished")
        await _record_login_cookie_presence(context, recorder, slot_alias, "AFTER_INJECTION")

    if recorder is not None and slot_alias is not None:
        recorder.emit(slot_alias, "login-auth-navigation", "started")
    response_observer = _attach_login_cookie_response_observer(page, recorder, slot_alias)
    try:
        try:
            await safe_goto(page, _HOME_PROBE_URL, timeout=90_000)
        except Exception as exc:
            if _mark_browser_driver_failure(page, exc):
                return "browser_driver_crashed"
        if recorder is not None and slot_alias is not None:
            recorder.emit(slot_alias, "login-auth-navigation", "finished")
            await _record_login_cookie_presence(context, recorder, slot_alias, "AFTER_NAVIGATION")

        state = await _wait_for_browser_login(page, timeout_seconds=20)
        if recorder is not None and slot_alias is not None:
            await _record_login_cookie_presence(context, recorder, slot_alias, "AFTER_LOGIN_PROBE")
        return state
    finally:
        if response_observer is not None:
            await response_observer()


def _login_cookie_response_code(
    status: int,
    request_headers: dict,
    response_headers,
    *,
    response_url: str | None = None,
) -> str:
    cookie_header = next(
        (value for key, value in request_headers.items() if str(key).casefold() == "cookie"),
        "",
    )
    cookie_sent = any(
        separator and name.strip() == "_t"
        for part in str(cookie_header).split(";")
        for name, separator, _value in (part.strip().partition("="),)
    )

    if isinstance(response_headers, dict):
        header_pairs = [
            (name, value)
            for name, values in response_headers.items()
            for value in (values if isinstance(values, (list, tuple)) else [values])
        ]
    else:
        header_pairs = [
            (header.get("name", ""), header.get("value", ""))
            for header in response_headers
            if isinstance(header, dict)
        ]

    parsed_url = urlsplit(str(response_url or ""))
    response_host = (parsed_url.hostname or "").casefold()
    request_path = parsed_url.path or "/"
    last_slash = request_path.rfind("/")
    default_path = request_path[:last_slash] if last_slash > 0 else "/"
    latest_by_scope = {}
    for name, header in header_pairs:
        if str(name).casefold() != "set-cookie":
            continue
        parser = SimpleCookie()
        try:
            parser.load(header)
        except (CookieError, TypeError, ValueError):
            continue
        morsel = parser.get("_t")
        if morsel is None:
            continue

        domain = morsel["domain"] or ""
        normalized_domain = (domain or response_host).lstrip(".").casefold()
        path = morsel["path"] or default_path
        is_root_scope = path == "/" and normalized_domain == "linux.do"
        scope = (normalized_domain, path, bool(domain))

        expired = not morsel.value
        max_age = morsel["max-age"]
        if max_age:
            try:
                expired = expired or int(max_age) <= 0
            except ValueError:
                pass
        expires = morsel["expires"]
        if expires:
            try:
                expiration_time = parsedate_to_datetime(expires)
                if expiration_time.tzinfo is None:
                    expiration_time = expiration_time.replace(tzinfo=timezone.utc)
                expired = expired or expiration_time <= datetime.now(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                pass

        action = "DELETE" if expired else "SET"
        scope_name = "ROOT" if is_root_scope else "OTHER_SCOPE"
        latest_by_scope[scope] = f"{action}_T_{scope_name}"

    response_cookie = "+".join(sorted(set(latest_by_scope.values()))) or "NO_SET_T"
    try:
        status_code = int(status)
    except (TypeError, ValueError, OverflowError):
        status_code = 0
    status_label = str(status_code) if 100 <= status_code <= 599 else "UNKNOWN"
    request_cookie = "SENT" if cookie_sent else "ABSENT"
    return f"HTTP_{status_label}_REQ_T_{request_cookie}_{response_cookie}"


def _attach_login_cookie_response_observer(page, recorder, slot_alias):
    if recorder is None or slot_alias is None:
        return None

    pending_tasks = set()
    observer_active = True

    async def record_response(response) -> None:
        try:
            parsed = urlsplit(response.url)
            if (parsed.hostname or "").casefold() not in {"linux.do", "www.linux.do"}:
                return
            categories = {
                "/": "HOME",
                "/session/current.json": "SESSION",
                "/notifications": "NOTIFICATIONS",
            }
            category = categories.get(parsed.path)
            if category is None:
                return
            status_code = int(response.status)
            if not 100 <= status_code <= 599:
                return
            request_headers = await response.request.all_headers()
            response_headers = await response.headers_array()
            code = _login_cookie_response_code(
                status_code,
                request_headers,
                response_headers,
                response_url=response.url,
            )
            recorder.emit(
                slot_alias,
                "login-http-observation",
                "observed",
                code=f"{category}_{code}",
                status_code=status_code,
            )
        except Exception:
            return

    def on_response(response) -> None:
        if not observer_active:
            return
        coroutine = record_response(response)
        try:
            task = asyncio.create_task(coroutine)
        except RuntimeError:
            coroutine.close()
            return
        pending_tasks.add(task)

    async def stop_observing() -> None:
        nonlocal observer_active
        observer_active = False
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass
        while pending_tasks:
            tasks = tuple(pending_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
            pending_tasks.difference_update(tasks)

    try:
        page.on("response", on_response)
    except Exception:
        return None
    return stop_observing


async def _record_login_cookie_presence(context, recorder, slot_alias, checkpoint: str) -> None:
    try:
        cookies = await context.cookies([_BASE_URL])
        present = any(
            cookie.get("name") == "_t"
            and str(cookie.get("value") or "").strip()
            and (cookie.get("domain") or "").lstrip(".").casefold() == "linux.do"
            and cookie.get("path", "/") == "/"
            for cookie in cookies
        )
        state = "PRESENT" if present else "MISSING"
    except Exception:
        state = "INCONCLUSIVE"
    checkpoints = {"AFTER_INJECTION", "AFTER_NAVIGATION", "AFTER_LOGIN_PROBE"}
    safe_checkpoint = checkpoint if checkpoint in checkpoints else "UNKNOWN"
    try:
        recorder.emit(slot_alias, "login-cookie-state", "observed", code=f"{safe_checkpoint}_{state}")
    except Exception:
        return


async def _wait_for_browser_login(page, *, timeout_seconds: int) -> str:
    deadline = time.monotonic() + timeout_seconds
    challenge_attempted = False
    last_state = "unknown"
    cookie_invalid_since: float | None = None
    min_cookie_invalid_seconds = min(8.0, max(1.0, timeout_seconds * 0.5))

    while time.monotonic() < deadline:
        state = await _classify_browser_login_state(page)
        last_state = state
        if state == "browser_driver_crashed":
            return state
        if state == "ok":
            return state
        if state == "cookie_invalid":
            now = time.monotonic()
            if cookie_invalid_since is None:
                cookie_invalid_since = now
            if now - cookie_invalid_since >= min_cookie_invalid_seconds:
                return state
            await random_delay(1000, 1800)
            continue
        cookie_invalid_since = None

        if state == "cf_blocked":
            if challenge_attempted:
                return "cf_blocked"
            challenge_attempted = True
            try:
                await handle_cf_challenge(page, timeout_seconds=30)
            except SessionFatalError:
                return "cf_blocked"
            continue

        if state == "rate_limited":
            await random_delay(5_000, 8_000)
            continue

        await random_delay(1000, 1800)

    return last_state


async def _classify_browser_login_state(page) -> str:
    try:
        if await is_cf_challenge(page):
            return "cf_blocked"

        current_user = await page.query_selector(selectors.CURRENT_USER)
        if current_user is not None:
            return "ok"

        header_avatar = await page.query_selector(
            "#current-user img.avatar, "
            "#current-user a[href*='/u/'], "
            ".d-header-icons img.avatar, "
            ".header-dropdown-toggle img.avatar"
        )
        auth_buttons = await page.query_selector(
            "span.auth-buttons, .auth-buttons, .login-button"
        )

        if header_avatar is not None and auth_buttons is None:
            return "ok"
        if auth_buttons is not None:
            has_login_cookie = await _browser_has_login_cookie(page)
            if _has_recent_session_current_rate_limit(page):
                return "rate_limited" if has_login_cookie else "cookie_invalid"
            browser_session_state = await _probe_current_session_via_browser(page)
            if browser_session_state in {"ok", "rate_limited", "cf_blocked"}:
                if browser_session_state == "rate_limited" and not has_login_cookie:
                    return "cookie_invalid"
                return browser_session_state
            return "unknown" if has_login_cookie else "cookie_invalid"
    except Exception as exc:
        if _mark_browser_driver_failure(page, exc):
            return "browser_driver_crashed"
        return "unknown"

    return "unknown"


async def _browser_has_login_cookie(page) -> bool:
    try:
        cookies = await page.context.cookies([_BASE_URL])
    except Exception as exc:
        _mark_browser_driver_failure(page, exc)
        return True
    return any(cookie.get("name") == "_t" for cookie in cookies)


def _attach_session_current_observer(page) -> None:
    """Passively observe Discourse current-session 429s without extra requests."""
    if getattr(page, "_litefupzl_session_observer_attached", False):
        return
    setattr(page, "_litefupzl_session_observer_attached", True)
    setattr(page, "_litefupzl_session_current_statuses", [])

    def on_response(response) -> None:
        try:
            if "/session/current.json" not in response.url:
                return
            statuses = getattr(page, "_litefupzl_session_current_statuses", [])
            statuses.append((time.monotonic(), int(response.status)))
            del statuses[:-20]
            setattr(page, "_litefupzl_session_current_statuses", statuses)
        except Exception:
            return

    try:
        page.on("response", on_response)
    except Exception:
        return


def _attach_topic_timings_observer(page, recorder: PublicRecorder, slot_alias: str) -> None:
    """Passively record /topics/timings response status codes during read flow."""
    if getattr(page, "_litefupzl_topic_timings_observer_attached", False):
        return
    setattr(page, "_litefupzl_topic_timings_observer_attached", True)

    def on_response(response) -> None:
        try:
            if "/topics/timings" not in response.url:
                return
            if not getattr(page, "_litefupzl_topic_timings_active", False):
                return
            recorder.emit(slot_alias, "topics-timings", "observed", code=f"HTTP_{int(response.status)}")
        except Exception:
            return

    try:
        page.on("response", on_response)
    except Exception:
        return


def _has_recent_session_current_rate_limit(page, *, window_seconds: int = 180) -> bool:
    now = time.monotonic()
    try:
        statuses = getattr(page, "_litefupzl_session_current_statuses", [])
    except Exception:
        return False
    return any(
        status == 429 and now - observed_at <= window_seconds
        for observed_at, status in statuses
    )


async def _retry_browser_login_after_rate_limit(page) -> str:
    """Back off when the browser itself observed Discourse session 429s."""
    last_state = "rate_limited"
    for _ in range(_ONESHOT_LOGIN_RATE_LIMIT_MAX_RETRIES):
        await asyncio.sleep(_ONESHOT_LOGIN_RATE_LIMIT_RETRY_SECONDS)
        try:
            await safe_reload(page, timeout=90_000)
        except Exception:
            try:
                await safe_goto(page, _HOME_PROBE_URL, timeout=90_000)
            except Exception:
                pass
        state = await _wait_for_browser_login(page, timeout_seconds=35)
        last_state = state
        if state in {"ok", "cf_blocked", "cookie_invalid"}:
            return state
    return last_state


async def _probe_current_session_via_browser(page) -> str:
    """Classify auth state using Discourse's current-session endpoint.

    This is intentionally used only from the already-open browser context so it
    carries the same cookies, clearance state, user agent, and WARP path as the
    page being read. It returns only coarse state and never exposes identity.
    """
    try:
        result = await asyncio.wait_for(
            page.evaluate(
                """async () => {
                    const response = await fetch("/session/current.json", {
                        method: "GET",
                        credentials: "same-origin",
                        headers: {
                            "Accept": "application/json, text/javascript, */*; q=0.01",
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    });
                    const text = await response.text();
                    const lowered = text.slice(0, 800).toLowerCase();
                    let payload = null;
                    try {
                        payload = JSON.parse(text);
                    } catch (_) {
                        payload = null;
                    }
                    const user = payload && (
                        payload.current_user ||
                        payload.currentUser ||
                        payload.user
                    );
                    return {
                        status: response.status,
                        hasUser: !!(user && (user.username || user.id)),
                        cfLike: lowered.includes("cloudflare") ||
                            lowered.includes("just a moment") ||
                            lowered.includes("cf-challenge") ||
                            lowered.includes("cf-turnstile"),
                    };
                }"""
            ),
            timeout=_ONESHOT_BROWSER_SESSION_PROBE_TIMEOUT_SECONDS,
        )
    except (TimeoutError, Exception):
        return "unknown"

    status = result.get("status") if isinstance(result, dict) else None
    if status == 200 and result.get("hasUser"):
        return "ok"
    if status == 429:
        return "rate_limited"
    if status == 403 and result.get("cfLike"):
        return "cf_blocked"
    if status == 200:
        return "cookie_invalid"
    return "unknown"


async def _probe_notifications_via_browser(page) -> str:
    """Verify the browser can fetch authenticated notifications JSON."""
    try:
        result = await asyncio.wait_for(
            page.evaluate(
                """async () => {
                    const response = await fetch("/notifications.json?recent=true&limit=1", {
                        method: "GET",
                        credentials: "same-origin",
                        headers: {
                            "Accept": "application/json, text/javascript, */*; q=0.01",
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    });
                    const text = await response.text();
                    const lowered = text.slice(0, 800).toLowerCase();
                    let validJson = false;
                    try {
                        const payload = JSON.parse(text);
                        validJson = Array.isArray(payload) || (!!payload && typeof payload === "object");
                    } catch (_) {
                        validJson = false;
                    }
                    return {
                        status: response.status,
                        validJson,
                        cfLike: lowered.includes("cloudflare") ||
                            lowered.includes("just a moment") ||
                            lowered.includes("cf-challenge") ||
                            lowered.includes("cf-turnstile"),
                        rateLimitedLike: lowered.includes("rate limit") ||
                            lowered.includes("too many requests") ||
                            lowered.includes("请求过多") ||
                            lowered.includes("访问过于频繁"),
                        loggedOutLike: lowered.includes("login-button") ||
                            lowered.includes("auth-buttons") ||
                            lowered.includes("登录"),
                    };
                }"""
            ),
            timeout=_ONESHOT_BROWSER_SESSION_PROBE_TIMEOUT_SECONDS,
        )
    except (TimeoutError, Exception):
        return "unknown"

    status = result.get("status") if isinstance(result, dict) else None
    if status == 200 and result.get("validJson") and not result.get("loggedOutLike"):
        return "ok"
    if status == 429 or result.get("rateLimitedLike"):
        return "rate_limited"
    if status == 403 and result.get("cfLike"):
        return "cf_blocked"
    if status == 200:
        return "cookie_invalid"
    return "unknown"


async def _probe_private_preferences_via_browser(page) -> str:
    """Verify the browser can reach a logged-in-only account preferences page."""
    try:
        result = await asyncio.wait_for(
            page.evaluate(
                """async () => {
                    const response = await fetch("/my/preferences/account", {
                        method: "GET",
                        credentials: "same-origin",
                        headers: {
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    });
                    const text = await response.text();
                    const lowered = text.slice(0, 1600).toLowerCase();
                    const finalUrl = response.url || "";
                    return {
                        status: response.status,
                        finalUrl,
                        hasPrivatePreferencesPath: finalUrl.includes("/preferences/account"),
                        cfLike: lowered.includes("cloudflare") ||
                            lowered.includes("just a moment") ||
                            lowered.includes("cf-challenge") ||
                            lowered.includes("cf-turnstile"),
                        rateLimitedLike: lowered.includes("rate limit") ||
                            lowered.includes("too many requests") ||
                            lowered.includes("请求过多") ||
                            lowered.includes("访问过于频繁"),
                        loggedOutLike: lowered.includes("login-button") ||
                            lowered.includes("auth-buttons") ||
                            lowered.includes("您需要登录") ||
                            lowered.includes("you need to log in"),
                    };
                }"""
            ),
            timeout=_ONESHOT_BROWSER_SESSION_PROBE_TIMEOUT_SECONDS,
        )
    except (TimeoutError, Exception):
        return "unknown"

    status = result.get("status") if isinstance(result, dict) else None
    if status == 200 and result.get("hasPrivatePreferencesPath") and not result.get("loggedOutLike"):
        return "ok"
    if status == 429 or result.get("rateLimitedLike"):
        return "rate_limited"
    if status == 403 and result.get("cfLike"):
        return "cf_blocked"
    if status == 200:
        return "cookie_invalid"
    return "unknown"


async def _probe_security_preferences_via_browser(page, username: str) -> str:
    """Verify the browser can fetch the current user's security preferences page."""
    if not username:
        return "cookie_invalid"
    try:
        result = await asyncio.wait_for(
            page.evaluate(
                """async (username) => {
                    const encodedUsername = encodeURIComponent(username);
                    const response = await fetch(`/u/${encodedUsername}/preferences/security`, {
                        method: "GET",
                        credentials: "same-origin",
                        headers: {
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    });
                    const text = await response.text();
                    const lowered = text.slice(0, 1600).toLowerCase();
                    const finalUrl = response.url || "";
                    return {
                        status: response.status,
                        hasSecurityPreferencesPath: finalUrl.includes("/preferences/security"),
                        usernamePathOk: finalUrl.includes(`/u/${encodedUsername}/`) ||
                            finalUrl.includes(`/u/${username}/`),
                        cfLike: lowered.includes("cloudflare") ||
                            lowered.includes("just a moment") ||
                            lowered.includes("cf-challenge") ||
                            lowered.includes("cf-turnstile"),
                        rateLimitedLike: lowered.includes("rate limit") ||
                            lowered.includes("too many requests") ||
                            lowered.includes("请求过多") ||
                            lowered.includes("访问过于频繁"),
                        loggedOutLike: lowered.includes("login-button") ||
                            lowered.includes("auth-buttons") ||
                            lowered.includes("您需要登录") ||
                            lowered.includes("you need to log in"),
                    };
                }""",
                username,
            ),
            timeout=_ONESHOT_BROWSER_SESSION_PROBE_TIMEOUT_SECONDS,
        )
    except (TimeoutError, Exception):
        return "unknown"

    status = result.get("status") if isinstance(result, dict) else None
    if (
        status == 200
        and result.get("hasSecurityPreferencesPath")
        and result.get("usernamePathOk")
        and not result.get("loggedOutLike")
    ):
        return "ok"
    if status == 429 or result.get("rateLimitedLike"):
        return "rate_limited"
    if status == 403 and result.get("cfLike"):
        return "cf_blocked"
    if status == 200:
        return "cookie_invalid"
    return "unknown"


async def _probe_security_preferences_device_list_via_browser(page, username: str):
    """Identify the current session row structurally, independent of spoofed OS labels."""
    try:
        await safe_goto(
            page,
            f"{_BASE_URL}/u/{quote(username, safe='')}/preferences/security",
            timeout=90_000,
        )
        await random_delay(1200, 2200)
        proof = await _extract_security_device_proof(page, username)
    except SessionFatalError:
        return "cf_blocked", {}
    except (TimeoutError, Exception):
        return "unknown", {}

    return _classify_security_device_proof(proof), proof


def _normalize_security_device_probe_result(value) -> tuple[str, dict]:
    """Accept the state/proof pair and legacy state-only test doubles."""
    if isinstance(value, tuple) and len(value) == 2:
        state, proof = value
        return str(state), proof if isinstance(proof, dict) else {}
    return str(value), {}


def _classify_security_device_proof(proof: dict) -> str:
    if proof.get("cf_like"):
        return "cf_blocked"
    if proof.get("rate_limited_like"):
        return "rate_limited"
    if proof.get("logged_out_like"):
        return "cookie_invalid"
    if not (
        proof.get("security_preferences_path")
        and proof.get("username_path_ok")
        and proof.get("auth_tokens_section_present")
    ):
        return "unknown"
    device_row_count = max(0, int(proof.get("device_row_count") or 0))
    current_row_count = max(0, int(proof.get("current_device_row_count") or 0))
    if device_row_count == 0 or current_row_count == 0:
        return "missing"
    if current_row_count > 1:
        return "ambiguous"
    return "ok"


def _sanitize_security_device_proof(proof: dict) -> dict:
    """Keep only coarse flags/counts; discard device, UA, IP, and location text."""
    boolean_fields = (
        "security_preferences_path",
        "username_path_ok",
        "auth_tokens_section_present",
        "current_device_platform_linux_like",
        "current_device_platform_windows_like",
        "current_device_platform_macos_like",
        "current_device_platform_android_like",
        "current_device_platform_unknown",
        "current_device_browser_firefox_like",
        "current_device_browser_chromium_like",
        "current_device_browser_webkit_like",
        "current_device_browser_unknown",
        "logged_out_like",
        "cf_like",
        "rate_limited_like",
    )
    count_fields = (
        "device_row_count",
        "current_device_row_count",
        "linux_row_count",
        "linux_active_like_count",
    )
    row_boolean_fields = (
        "has_dropdown",
        "current_candidate",
        "platform_linux_like",
        "platform_windows_like",
        "platform_macos_like",
        "platform_android_like",
        "platform_unknown",
        "browser_firefox_like",
        "browser_chromium_like",
        "browser_webkit_like",
        "browser_unknown",
    )

    sanitized = {field: proof.get(field) is True for field in boolean_fields}
    for field in count_fields:
        try:
            sanitized[field] = max(0, int(proof.get(field) or 0))
        except (TypeError, ValueError):
            sanitized[field] = 0
    rows = proof.get("row_summaries")
    sanitized["row_summaries"] = [
        {field: row.get(field) is True for field in row_boolean_fields}
        for row in (rows if isinstance(rows, list) else [])[:8]
        if isinstance(row, dict)
    ]
    error = proof.get("error")
    if isinstance(error, str) and error.startswith("EXTRACT_SECURITY_DEVICE_PROOF_"):
        sanitized["error"] = error
    return sanitized


async def _extract_security_device_proof(page, username: str) -> dict:
    """Return redacted proof about rendered security-page device rows."""
    try:
        proof = await page.evaluate(
            """(username) => {
                const encodedUsername = encodeURIComponent(username);
                const text = ((document.body && document.body.innerText) || "").toLowerCase();
                const url = window.location.href || "";
                const rowSelectors = [
                    "[data-setting-name='user-auth-tokens'] .auth-token",
                    ".pref-auth-tokens .auth-token",
                    ".auth-token"
                ];
                const rows = Array.from(document.querySelectorAll(rowSelectors.join(",")));
                const rowSummaries = rows.map((row) => {
                    const rowText = ((row.innerText || row.textContent || "")).toLowerCase();
                    const hasDropdown = !!row.querySelector(".auth-token-dropdown");
                    const platformLinux = rowText.includes("gnu/linux") || rowText.includes("linux");
                    const platformWindows = rowText.includes("windows");
                    const platformMacos = rowText.includes("mac os") || rowText.includes("macos") || rowText.includes("os x");
                    const platformAndroid = rowText.includes("android");
                    const browserFirefox = rowText.includes("firefox");
                    const browserChromium = rowText.includes("chrome") || rowText.includes("chromium");
                    const browserWebkit = rowText.includes("safari") || rowText.includes("webkit");
                    return {
                        has_dropdown: hasDropdown,
                        current_candidate: !hasDropdown,
                        platform_linux_like: platformLinux,
                        platform_windows_like: platformWindows,
                        platform_macos_like: platformMacos,
                        platform_android_like: platformAndroid,
                        platform_unknown: !(platformLinux || platformWindows || platformMacos || platformAndroid),
                        browser_firefox_like: browserFirefox,
                        browser_chromium_like: browserChromium,
                        browser_webkit_like: browserWebkit,
                        browser_unknown: !(browserFirefox || browserChromium || browserWebkit)
                    };
                });
                const currentRows = rowSummaries.filter((row) => row.current_candidate);
                const currentHas = (field) => currentRows.some((row) => row[field]);
                return {
                    security_preferences_path: url.includes("/preferences/security"),
                    username_path_ok: url.includes(`/u/${encodedUsername}/`) || url.includes(`/u/${username}/`),
                    auth_tokens_section_present: !!document.querySelector("[data-setting-name='user-auth-tokens'], .pref-auth-tokens, .auth-token"),
                    device_row_count: rows.length,
                    current_device_row_count: currentRows.length,
                    current_device_platform_linux_like: currentHas("platform_linux_like"),
                    current_device_platform_windows_like: currentHas("platform_windows_like"),
                    current_device_platform_macos_like: currentHas("platform_macos_like"),
                    current_device_platform_android_like: currentHas("platform_android_like"),
                    current_device_platform_unknown: currentHas("platform_unknown"),
                    current_device_browser_firefox_like: currentHas("browser_firefox_like"),
                    current_device_browser_chromium_like: currentHas("browser_chromium_like"),
                    current_device_browser_webkit_like: currentHas("browser_webkit_like"),
                    current_device_browser_unknown: currentHas("browser_unknown"),
                    linux_row_count: rowSummaries.filter((row) => row.platform_linux_like).length,
                    linux_active_like_count: currentRows.filter((row) => row.platform_linux_like).length,
                    row_summaries: rowSummaries.slice(0, 8),
                    logged_out_like: text.includes("login-button") ||
                        text.includes("auth-buttons") ||
                        text.includes("您需要登录") ||
                        text.includes("you need to log in"),
                    cf_like: text.includes("cloudflare") ||
                        text.includes("just a moment") ||
                        text.includes("cf-challenge") ||
                        text.includes("cf-turnstile"),
                    rate_limited_like: text.includes("rate limit") ||
                        text.includes("too many requests") ||
                        text.includes("请求过多") ||
                        text.includes("访问过于频繁")
                };
            }""",
            username,
        )
    except Exception:
        return {"error": "EXTRACT_SECURITY_DEVICE_PROOF_FAILED"}
    if not isinstance(proof, dict):
        return {"error": "EXTRACT_SECURITY_DEVICE_PROOF_INVALID"}
    return _sanitize_security_device_proof(proof)


async def _extract_username_from_current_session(page) -> str | None:
    try:
        username = await page.evaluate(
            """async () => {
                const response = await fetch("/session/current.json", {
                    method: "GET",
                    credentials: "same-origin",
                    headers: {
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                });
                if (response.status !== 200) {
                    return null;
                }
                const payload = await response.json();
                const user = payload.current_user || payload.currentUser || payload.user;
                return user && user.username ? user.username : null;
            }"""
        )
    except Exception:
        return None
    return str(username) if username else None


async def _extract_username(page) -> str | None:
    username = await _extract_username_from_current_session(page)
    if username:
        return username

    try:
        avatar = await page.query_selector(selectors.CURRENT_USER_AVATAR)
        if avatar is None:
            avatar = await page.query_selector("#current-user img.avatar")
        if avatar is None:
            return None

        href = await avatar.get_attribute("href")
        if href:
            return href.rstrip("/").split("/")[-1]

        src = await avatar.get_attribute("src")
        if src and "/user_avatar/" in src:
            parts = src.split("/user_avatar/", 1)[-1].split("/")
            if len(parts) >= 2 and parts[1]:
                return parts[1]
    except Exception:
        return None
    return None


def _is_linux_do_cookie(cookie: dict) -> bool:
    domain = str(cookie.get("domain") or "").lstrip(".").casefold()
    return domain == "linux.do" or domain.endswith(".linux.do")


def _cookie_jar_identity(cookie: dict) -> tuple[str, str, bool, str] | None:
    name = cookie.get("name")
    domain = str(cookie.get("domain") or urlsplit(cookie.get("url") or "").hostname or "")
    if not name or not domain:
        return None
    return (
        str(name),
        domain.lstrip(".").casefold(),
        domain.startswith("."),
        str(cookie.get("path") or "/"),
    )


def _cookie_jar_state(cookie: dict) -> tuple[object, ...]:
    return tuple(
        cookie.get(key)
        for key in ("value", "secure", "httpOnly", "sameSite", "expires")
    )


async def _sync_http_cookies_to_browser(
    context,
    http_session,
    browser_baseline: list[dict] | None = None,
) -> None:
    """Merge durable login rotations while preserving the browser's CSRF session."""
    existing = await context.cookies()
    baseline = browser_baseline if browser_baseline is not None else existing
    baseline_by_id = {
        identity: cookie
        for cookie in baseline
        if cookie.get("name") == "_t" and _is_linux_do_cookie(cookie) and (identity := _cookie_jar_identity(cookie))
    }
    browser_by_id = {
        identity: cookie
        for cookie in existing
        if cookie.get("name") == "_t" and _is_linux_do_cookie(cookie) and (identity := _cookie_jar_identity(cookie))
    }
    merged_by_id = {
        identity: cookie
        for cookie in cookies_for_browser(http_session)
        if cookie.get("name") == "_t" and (identity := _cookie_jar_identity(cookie))
    }
    changed_by_browser = {
        identity
        for identity in baseline_by_id.keys() | browser_by_id.keys()
        if (
            baseline_by_id.get(identity) is None
            or browser_by_id.get(identity) is None
            or _cookie_jar_state(baseline_by_id[identity]) != _cookie_jar_state(browser_by_id[identity])
        )
    }
    for identity in changed_by_browser:
        if identity in browser_by_id:
            merged_by_id[identity] = browser_by_id[identity]
        else:
            merged_by_id.pop(identity, None)

    for identity, cookie in baseline_by_id.items():
        if identity not in changed_by_browser and identity not in merged_by_id:
            merged_by_id[identity] = cookie

    # The page's cached CSRF token belongs to its browser-issued _forum_session.
    # HTTP helpers may issue a separate session or challenge cookie. Import only
    # durable _t rotations, and update them without briefly clearing live cookies.
    updates = [
        cookie
        for identity, cookie in merged_by_id.items()
        if (
            identity not in browser_by_id
            or _cookie_jar_state(cookie) != _cookie_jar_state(browser_by_id[identity])
        )
    ]
    if updates:
        await context.add_cookies(updates)


async def _run_http_with_cookie_sync(
    context,
    http_session,
    function,
    *args,
    cooperative_cancel: bool = False,
    lock: asyncio.Lock | None = None,
    stop_event: Event | None = None,
    **kwargs,
):
    """Run an HTTP helper with live browser cookies and propagate rotations back."""
    if lock is not None:
        async with lock:
            return await _run_http_with_cookie_sync(
                context,
                http_session,
                function,
                *args,
                cooperative_cancel=cooperative_cancel,
                stop_event=stop_event,
                **kwargs,
            )
    browser_baseline = await context.cookies()
    sync_cookies_from_browser(http_session, browser_baseline)
    worker_stop_event = stop_event
    if cooperative_cancel and worker_stop_event is None:
        worker_stop_event = Event()
    if worker_stop_event is not None:
        kwargs["stop_event"] = worker_stop_event
    worker = asyncio.create_task(
        asyncio.to_thread(function, *args, http_session=http_session, **kwargs)
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled_error:
        if worker_stop_event is not None:
            worker_stop_event.set()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        # Finish the worker and preserve cancellation only after its jar is stable.
        raise cancelled_error
    finally:
        await _sync_http_cookies_to_browser(context, http_session, browser_baseline)


async def _build_topic_queue(
    slot_cookies: list[dict],
    config,
    *,
    user_agent: str | None = None,
    browser_context=None,
    http_session=None,
    http_lock: asyncio.Lock | None = None,
    json_page=None,
    pages: int | None = None,
    max_pages: int | None = None,
    minimum_unseen_topics: int | None = None,
) -> list[Topic]:
    """Build a read-only topic queue from latest unread/unseen topics."""
    initial_pages, configured_max_pages = _topic_prefetch_page_range(config)
    args = (
        slot_cookies,
        _BASE_URL,
    )
    kwargs = {
        "pages": pages if pages is not None else initial_pages,
        "max_pages": max_pages if max_pages is not None else configured_max_pages,
        "minimum_unseen_topics": (
            minimum_unseen_topics if minimum_unseen_topics is not None else _new_topic_target(config)
        ),
        "user_agent": user_agent,
    }
    try:
        if browser_context is not None and http_session is not None:
            topics = await _run_http_with_cookie_sync(
                browser_context,
                http_session,
                get_latest_topics_pages_via_http,
                *args,
                cooperative_cancel=True,
                lock=http_lock,
                **kwargs,
            )
        else:
            topics = await asyncio.to_thread(get_latest_topics_pages_via_http, *args, **kwargs)
    except Exception:
        if json_page is None:
            raise
        topics = []
        for page in range(max(kwargs["pages"], kwargs["max_pages"])):
            url = f"{_BASE_URL}/latest.json" if page == 0 else f"{_BASE_URL}/latest.json?page={page}"
            try:
                data = await fetch_json_via_browser(json_page, url)
            except Exception:
                if page == 0:
                    raise
                break
            if not data.get("topic_list", {}).get("topics"):
                break
            _append_unique_topics(topics, _extract_topics(data, _BASE_URL, unread_only=True))
            unseen_count = sum(1 for topic in topics if _is_countable_new_topic(topic))
            if page + 1 >= kwargs["pages"] and unseen_count >= kwargs["minimum_unseen_topics"]:
                break
    topics.sort(key=lambda topic: not _is_countable_new_topic(topic))
    return topics


def _latest_page_count_for_duration(duration_minutes: int) -> int:
    """Map a slot duration to the number of latest.json pages to inspect."""
    return max(1, (int(duration_minutes) + 4) // 5)


def _topic_prefetch_page_range(config) -> tuple[int, int]:
    """Preserve duration-based depth while enforcing the 7-to-10 page defaults."""
    minimum_pages = max(1, int(getattr(config, "topic_prefetch_pages", 7)))
    maximum_pages = max(minimum_pages, int(getattr(config, "topic_prefetch_max_pages", 10)))
    duration_pages = _latest_page_count_for_duration(int(getattr(config, "duration_minutes", 40)))
    initial_pages = min(maximum_pages, max(minimum_pages, duration_pages))
    return initial_pages, maximum_pages


def _should_run_mutual_like_pass(
    *,
    mutual_like_done: bool,
    mutual_like_enabled: bool,
    slot_start: float,
    duration_seconds: float,
    now: float,
) -> bool:
    """Return whether the once-per-slot mutual-like pass should run now."""
    if mutual_like_done or not mutual_like_enabled:
        return False
    return now >= slot_start + (duration_seconds / 2)


async def _run_midpoint_mutual_like_pass(
    *,
    slot_cookies: list[dict],
    config,
    result: SlotResult,
    recorder: PublicRecorder,
    slot_alias: str,
    actor_username: str | None,
    user_agent: str | None = None,
    browser_context=None,
    http_session=None,
) -> MutualLikeResult:
    """Run the opt-in mutual-like pass and record only redacted events."""
    args = (
        slot_cookies,
        _BASE_URL,
        list(getattr(config, "mutual_like_users", []) or []),
    )
    kwargs = {
        "actor_username": actor_username,
        "recorder": recorder,
        "slot_alias": slot_alias,
        "user_agent": user_agent,
    }
    if browser_context is not None and http_session is not None:
        like_result = await _run_http_with_cookie_sync(
            browser_context,
            http_session,
            run_mutual_like_pass,
            *args,
            cooperative_cancel=True,
            **kwargs,
        )
    else:
        like_result = await asyncio.to_thread(run_mutual_like_pass, *args, **kwargs)

    _record_mutual_like_result(result, like_result, recorder, slot_alias)
    return like_result


def _record_mutual_like_result(
    result: SlotResult,
    like_result: MutualLikeResult,
    recorder: PublicRecorder,
    slot_alias: str,
) -> None:
    result.mutual_like_enabled = like_result.enabled
    result.mutual_like_target_count = like_result.target_count
    result.mutual_like_liked_count = like_result.liked_count

    for artifact in like_result.artifacts:
        if hasattr(recorder, "record_mutual_like_artifact"):
            recorder.record_mutual_like_artifact(artifact)
        recorder.emit(
            slot_alias,
            "mutual-like-detail",
            str(artifact.get("phase") or "observed"),
            code=str(artifact.get("skip_reason") or "OK"),
            status_code=artifact.get("status_code"),
            public=False,
        )

    if like_result.warning_code:
        if like_result.warning_code not in result.warning_codes:
            result.warning_codes.append(like_result.warning_code)
        if result.status == SlotStatus.SUCCESS:
            result.status = SlotStatus.WARNING
        stopped_artifact = next(
            (item for item in reversed(like_result.artifacts) if item.get("stopped")),
            None,
        )
        phase_code = (
            f" phase={stopped_artifact.get('phase')} status_code={stopped_artifact.get('status_code')}"
            if stopped_artifact is not None
            else ""
        )
        recorder.emit(
            slot_alias,
            "mutual-like",
            "warning",
            level="warning",
            code=f"enabled={str(like_result.enabled).lower()} target_count={like_result.target_count} liked={like_result.liked_count}{phase_code}",
        )
    elif not like_result.enabled or like_result.quota_per_target <= 0:
        recorder.emit(
            slot_alias,
            "mutual-like",
            "skipped",
            code=f"enabled={str(like_result.enabled).lower()} target_count={like_result.target_count} liked={like_result.liked_count}",
        )
    else:
        recorder.emit(
            slot_alias,
            "mutual-like",
            "ok",
            code=f"enabled=true target_count={like_result.target_count} liked={like_result.liked_count}",
        )


async def _prefetch_mutual_like_candidates(
    *,
    slot_cookies: list[dict],
    config,
    actor_username: str,
    user_agent: str,
    browser_context,
    http_session,
    http_lock: asyncio.Lock,
    stop_event: Event,
    deadline: float,
    slot_alias: str,
    on_rate_limit=None,
) -> MutualLikePreparation:
    """Prefetch bounded mutual-like candidates in one throttled HTTP worker."""
    return await _run_http_with_cookie_sync(
        browser_context,
        http_session,
        prepare_mutual_like_candidates,
        slot_cookies,
        _BASE_URL,
        list(getattr(config, "mutual_like_users", []) or []),
        actor_username=actor_username,
        slot_alias=slot_alias,
        user_agent=user_agent,
        deadline=deadline,
        request_interval_seconds=_ONESHOT_MUTUAL_LIKE_REQUEST_INTERVAL_SECONDS,
        cooperative_cancel=True,
        lock=http_lock,
        stop_event=stop_event,
        on_rate_limit=on_rate_limit,
    )


async def _execute_prefetched_mutual_likes(
    *,
    slot_cookies: list[dict],
    preparation: MutualLikePreparation,
    actor_username: str,
    user_agent: str,
    browser_context,
    http_session,
    http_lock: asyncio.Lock,
    stop_event: Event,
    slot_alias: str,
) -> MutualLikeResult:
    """Execute the prepared like queue through the serialized HTTP worker."""
    return await _run_http_with_cookie_sync(
        browser_context,
        http_session,
        execute_prepared_mutual_likes,
        slot_cookies,
        _BASE_URL,
        preparation,
        actor_username=actor_username,
        slot_alias=slot_alias,
        user_agent=user_agent,
        request_interval_seconds=_ONESHOT_MUTUAL_LIKE_REQUEST_INTERVAL_SECONDS,
        cooperative_cancel=True,
        lock=http_lock,
        stop_event=stop_event,
    )


async def _finish_mutual_like_task(
    task: asyncio.Task | None,
    stop_event: Event | None,
    *,
    timeout_seconds: float,
) -> object | None:
    """Stop and drain a background mutual-like task without leaking its worker."""
    if task is None:
        return None
    if not task.done() and stop_event is not None:
        stop_event.set()
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        if not task.done():
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            return None
    except (asyncio.CancelledError, Exception):
        return None
    return None


def _finish_result(result: SlotResult) -> SlotResult:
    result.finished_at = utc_now_iso()
    result.warning_codes = list(dict.fromkeys(result.warning_codes))
    return result


def _normalize_cookie_dicts(cookie_string: str) -> list[dict]:
    cookies = [
        cookie
        for cookie in parse_cookies(cookie_string)
        if cookie.get("name") not in _ONESHOT_VOLATILE_COOKIE_NAMES
    ]
    for cookie in cookies:
        cookie["domain"] = "linux.do"
        cookie["path"] = "/"
    return cookies


async def _page_has_topic_posts(page) -> bool:
    return bool(await page.query_selector(_TOPIC_POST_SELECTOR))


async def _wait_for_topic_posts(page, *, timeout_ms: int) -> bool:
    try:
        await page.wait_for_selector(_TOPIC_POST_SELECTOR, state="attached", timeout=timeout_ms)
    except Exception:
        return await _page_has_topic_posts(page)
    return True


async def _is_rate_limited_topic_page(page) -> bool:
    try:
        text = await page.evaluate(
            """() => ((document.body && document.body.innerText) || '').toLowerCase()"""
        )
    except Exception:
        return False

    markers = (
        "rate limit",
        "too many requests",
        "请求过多",
        "访问过于频繁",
        "429",
    )
    return any(marker in text for marker in markers)


async def _ensure_topic_posts_ready(page) -> tuple[bool, str | None]:
    if await _page_has_topic_posts(page):
        return True, None
    if await _wait_for_topic_posts(page, timeout_ms=_ONESHOT_TOPIC_POST_WAIT_TIMEOUT_MS):
        return True, None

    if await is_cf_challenge(page):
        raise SessionFatalError("Cloudflare challenge encountered while waiting for topic posts")

    rate_limited = await _is_rate_limited_topic_page(page)
    if rate_limited:
        await random_delay(*_ONESHOT_TOPIC_POST_RATE_LIMIT_BACKOFF_MS)
    else:
        await random_delay(1_000, 2_000)

    await safe_reload(page, timeout=90_000)
    await random_delay(800, 1500)

    if await is_cf_challenge(page):
        raise SessionFatalError("Cloudflare challenge encountered after reloading topic page")

    if await _page_has_topic_posts(page):
        return True, None
    if await _wait_for_topic_posts(page, timeout_ms=_ONESHOT_TOPIC_POST_RELOAD_WAIT_TIMEOUT_MS):
        return True, None
    if rate_limited or await _is_rate_limited_topic_page(page):
        return False, "READ_FAILED_RATE_LIMITED_BEFORE_SCROLL"
    return False, "READ_FAILED_POSTS_NOT_READY"


async def _read_topic_to_bottom(page, *, remaining_seconds: int) -> tuple[bool, str | None]:
    max_attempts = 2
    for attempt in range(max_attempts):
        ready, failure_code = await _ensure_topic_posts_ready(page)
        if not ready:
            return False, failure_code

        try:
            await human_like_scroll(
                page,
                max_duration_seconds=None,
                safety_timeout_seconds=min(
                    _ONESHOT_TOPIC_READ_SAFETY_TIMEOUT_SECONDS,
                    remaining_seconds,
                ),
                bottom_dwell_seconds_range=_ONESHOT_BOTTOM_DWELL_SECONDS_RANGE,
            )
        except Exception:
            if attempt >= max_attempts - 1:
                return False, "READ_FAILED_SCROLL_EXCEPTION"
            await random_delay(2_000, 4_000)
            await safe_reload(page, timeout=90_000)
            await random_delay(800, 1500)
            continue

        if await _page_has_topic_posts(page):
            return True, None
        if await _wait_for_topic_posts(page, timeout_ms=_ONESHOT_TOPIC_POST_RECOVERY_WAIT_TIMEOUT_MS):
            return True, None
        if await is_cf_challenge(page):
            raise SessionFatalError("Cloudflare challenge encountered after topic scroll")
        rate_limited = await _is_rate_limited_topic_page(page)
        failure_code = "READ_FAILED_RATE_LIMITED_AFTER_SCROLL" if rate_limited else "READ_FAILED_POSTS_MISSING_AFTER_SCROLL"
        if attempt >= max_attempts - 1:
            return False, failure_code
        if rate_limited:
            await random_delay(*_ONESHOT_TOPIC_POST_RATE_LIMIT_BACKOFF_MS)
        else:
            await random_delay(1_000, 2_000)
        await safe_reload(page, timeout=90_000)
        await random_delay(800, 1500)
    return False, "READ_FAILED_UNKNOWN"


async def _maybe_refresh_cookie_secret(context, slot: SlotConfig, config) -> bool:
    if not getattr(config, "cookie_refresh_enabled", False):
        return False

    admin_token = getattr(config, "actions_admin_token", None) or os.environ.get(
        "LITEFUPZL_ACTIONS_ADMIN_TOKEN"
    ) or os.environ.get("FUCKPZL_ACTIONS_ADMIN_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        raise CookieRefreshError("COOKIE_REFRESH_CONFIG_MISSING")
    if not admin_token:
        raise CookieRefreshError("COOKIE_REFRESH_CONFIG_MISSING")

    api_url = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    return await refresh_slot_cookie_secret_from_context(
        context,
        original_cookie_string=slot.cookie,
        cookie_strings=config.cookies,
        slot_index=slot.slot_index,
        admin_token=admin_token,
        repository=repository,
        api_url=api_url,
        base_url=_BASE_URL,
    )


async def _finalize_cookie_refresh(
    context,
    slot: SlotConfig,
    config,
    result: SlotResult,
    recorder: PublicRecorder,
) -> bool:
    """Persist the final same-context durable cookie before browser teardown.

    Do not update the repository Secret immediately after login. The live
    browser may continue using or rotating its authenticated token during the
    read loop. Persisting only the final same-context value avoids replacing a
    known-good Secret with an early candidate that has not survived the full
    session.
    """
    if not getattr(config, "cookie_refresh_enabled", False):
        recorder.emit(slot.slot_alias, "cookie-refresh", "skipped", code="DISABLED")
        return True
    try:
        refreshed = await _maybe_refresh_cookie_secret(context, slot, config)
    except Exception as exc:
        _mark_cookie_refresh_failure(result)
        recorder.emit(
            slot.slot_alias,
            "cookie-refresh",
            "warning",
            level="warning",
            code=getattr(exc, "safe_code", f"COOKIE_REFRESH_{type(exc).__name__.upper()}"),
        )
        return False
    if refreshed:
        result.cookie_refresh_ok = True
        slot.cookie = config.cookies[slot.slot_index - 1]
        status = "ok"
    else:
        status = "unchanged"
    code = (
        "COOKIE_REFRESH_LOGIN_COOKIE_PRESENT"
        if any(cookie.get("name") == "_t" for cookie in parse_cookies(slot.cookie))
        else None
    )
    recorder.emit(slot.slot_alias, "cookie-refresh", status, code=code)
    return True
