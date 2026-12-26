"""Public-safe /topics/timings status logging helpers."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from litefupzl.oneshot.logging import PublicRecorder

TIMINGS_URL_CATEGORY = "/topics/timings"
_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 65.0
_RATE_LIMIT_MAX_CONSECUTIVE_RETRIES = 2
_TIMINGS_DRAIN_TIMEOUT_SECONDS = 1.0


def _retry_after_seconds(value: str | None, *, now: float | None = None) -> float:
    """Honor Retry-After delta seconds and HTTP dates without shortening waits."""
    text = str(value or "").strip()
    if text.isascii() and text.isdigit():
        try:
            return float(text)
        except (ValueError, OverflowError):
            return math.inf
    try:
        instant = parsedate_to_datetime(text)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return max(0.0, instant.timestamp() - (time.time() if now is None else now))
    except (TypeError, ValueError, OverflowError):
        return _RATE_LIMIT_DEFAULT_WAIT_SECONDS


@dataclass
class _RateLimitState:
    count: int
    not_before: float
    attempts: int = 0
    first_retry_request: int | None = None


def _is_topics_timing_response(response) -> bool:
    parsed = urlsplit(response.url)
    request = getattr(response, "request", None)
    return (
        parsed.hostname == "linux.do"
        and parsed.path == TIMINGS_URL_CATEGORY
        and getattr(request, "method", None) == "POST"
    )


def _timings_failure_reason(headers: dict[str, str], body: str) -> str:
    """Classify a response using fixed codes without retaining response content."""
    lowered = body.lower()
    csrf_errors = ("bad csrf", "invalid csrf", "csrf token verification failed", "invalid authenticity token")
    if any(marker in lowered for marker in csrf_errors):
        return "CSRF_REJECTED"
    if headers.get("cf-mitigated", "").lower() == "challenge" or any(
        marker in lowered for marker in ("cf-chl-", "just a moment", "cf-challenge")
    ):
        return "CF_CHALLENGE"
    if "not_logged_in" in lowered or "you need to be logged in" in lowered:
        return "LOGIN_REQUIRED"
    return "REQUEST_REJECTED"


class TopicTimingsTracker:
    """Track successful timings responses by submitted topic id."""

    def __init__(self) -> None:
        self._confirmed_topic_ids: set[int] = set()
        self._events: dict[int, asyncio.Event] = {}
        self.response_count = 0
        self.success_count = 0
        self.rejection_count = 0
        self.rate_limited_count = 0
        self.recovered_rate_limit_count = 0
        self.unconfirmed_count = 0
        self._rate_limits: dict[int | None, _RateLimitState] = {}
        self._rate_limit_event = asyncio.Event()
        self._request_sequence = 0
        self._requests: dict[object, int] = {}
        self._pending_requests: set[object] = set()
        self._requests_settled = asyncio.Event()
        self._requests_settled.set()

    @property
    def has_pending_rate_limit(self) -> bool:
        return bool(self._rate_limits)

    @property
    def rate_limit_pause_requested(self) -> bool:
        return self._rate_limit_event.is_set()

    @property
    def pending_rate_limit_topics(self) -> tuple[int | None, ...]:
        return tuple(self._rate_limits)

    @property
    def rate_limit_not_before(self) -> float:
        return max((state.not_before for state in self._rate_limits.values()), default=0.0)

    @property
    def unresolved_rejection_count(self) -> int:
        return self.rejection_count - self.recovered_rate_limit_count

    def observe_request(self, request) -> None:
        if getattr(request, "method", None) != "POST":
            return
        address = urlsplit(request.url)
        if address.hostname == "linux.do" and address.path == TIMINGS_URL_CATEGORY:
            self._request_sequence += 1
            self._requests[request] = self._request_sequence
            self._pending_requests.add(request)
            self._requests_settled.clear()

    def forget_request(self, request) -> None:
        if request in self._pending_requests:
            self.unconfirmed_count += 1
        self._finish_request(request)

    def observe_request_finished(self, request) -> None:
        if request in self._requests:
            # A completed request without an observed response has no usable
            # HTTP result and cannot prove that reading was accepted.
            self.unconfirmed_count += 1
        self._finish_request(request)

    def _finish_request(self, request) -> None:
        self._requests.pop(request, None)
        self._pending_requests.discard(request)
        if not self._pending_requests:
            self._requests_settled.set()

    async def wait_for_settlement(self, *, timeout_seconds: float) -> bool:
        if not self._pending_requests:
            return True
        try:
            await asyncio.wait_for(self._requests_settled.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return False
        return True

    def mark_unsettled_requests(self) -> None:
        self.unconfirmed_count += len(self._pending_requests)
        self._pending_requests.clear()
        self._requests.clear()
        self._requests_settled.set()

    def begin_rate_limit_retry(self, topic_id: int) -> bool:
        state = self._rate_limits.get(topic_id)
        if state is None or time.monotonic() < self.rate_limit_not_before:
            return False
        if state.attempts >= _RATE_LIMIT_MAX_CONSECUTIVE_RETRIES:
            return False
        state.attempts += 1
        state.first_retry_request = self._request_sequence + 1
        self._rate_limit_event.clear()
        return True

    async def wait_for_rate_limit(self) -> None:
        await self._rate_limit_event.wait()

    def prepare(self, topic_id: int) -> None:
        self._events.setdefault(topic_id, asyncio.Event())

    def is_confirmed(self, topic_id: int) -> bool:
        return topic_id in self._confirmed_topic_ids and topic_id not in self._rate_limits

    def observe_response(self, response) -> None:
        try:
            if not _is_topics_timing_response(response):
                return
            status = int(response.status)
            sequence = self._requests.pop(response.request, None)
            topic_id = _topic_id_from_response(response)
            self.response_count += 1
            if status >= 400:
                self.rejection_count += 1
            if status == 429:
                self.rate_limited_count += 1
                headers = getattr(response, "headers", {})
                retry_after = headers.get("retry-after") if isinstance(headers, dict) else None
                not_before = time.monotonic() + _retry_after_seconds(retry_after)
                state = self._rate_limits.get(topic_id)
                if state is None:
                    self._rate_limits[topic_id] = _RateLimitState(count=1, not_before=not_before)
                else:
                    state.count += 1
                    state.not_before = max(state.not_before, not_before)
                    state.first_retry_request = None
                if topic_id in self._events:
                    self._events[topic_id].clear()
                self._rate_limit_event.set()
            if status != 200:
                return
            self.success_count += 1
            if topic_id is None:
                return
            state = self._rate_limits.get(topic_id)
            if state is not None:
                if (
                    state.first_retry_request is None
                    or sequence is None
                    or sequence < state.first_retry_request
                    or time.monotonic() < state.not_before
                ):
                    return
                self.recovered_rate_limit_count += state.count
                del self._rate_limits[topic_id]
            self._confirmed_topic_ids.add(topic_id)
            event = self._events.get(topic_id)
            if event is not None:
                event.set()
        except Exception:
            return

    async def wait_for_confirmation(self, topic_id: int, *, timeout_seconds: float) -> bool:
        if self.is_confirmed(topic_id):
            return True
        if timeout_seconds <= 0:
            return False
        event = self._events.setdefault(topic_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return False
        return self.is_confirmed(topic_id)


def _topic_id_from_response(response) -> int | None:
    request = getattr(response, "request", None)
    post_data = getattr(request, "post_data", None)
    if callable(post_data):
        post_data = post_data()
    if not isinstance(post_data, str) or not post_data:
        return None
    values = parse_qs(post_data).get("topic_id")
    if not values:
        return None
    try:
        return int(values[0])
    except (TypeError, ValueError):
        return None


def record_topics_timing_status(
    recorder: PublicRecorder,
    *,
    slot_alias: str,
    browser_name: str,
    status_code: int | None,
) -> None:
    """Record a redacted per-browser /topics/timings status observation."""
    recorder.emit(
        slot_alias,
        "topics-timings",
        "observed",
        code=f"HTTP_{status_code}" if status_code is not None else "HTTP_UNKNOWN",
        browser_core=browser_name,
        url_category=TIMINGS_URL_CATEGORY,
        status_code=status_code,
    )


def attach_topics_timing_observer(
    page,
    recorder: PublicRecorder,
    slot_alias: str,
    browser_name: str,
    *,
    tracker: TopicTimingsTracker | None = None,
) -> Callable[[], Awaitable[None]] | None:
    """Attach a Playwright response listener for public-safe /topics/timings statuses."""
    if getattr(page, "_litefupzl_topic_timings_observer_attached", False):
        return getattr(page, "_litefupzl_drain_timings_observations", None)
    setattr(page, "_litefupzl_topic_timings_observer_attached", True)
    pending: set[asyncio.Task] = set()
    diagnosed_statuses: set[int] = set()

    async def record_failure(response) -> None:
        try:
            headers = {name.lower(): value for name, value in (await response.all_headers()).items()}
            if response.status == 429:
                reason = "RATE_LIMITED"
            else:
                body = await response.text()
                reason = _timings_failure_reason(headers, body)
            request_headers = await response.request.all_headers()
            csrf_present = any(name.lower() == "x-csrf-token" and value for name, value in request_headers.items())
            code = f"{reason}_CSRF_HEADER_{'PRESENT' if csrf_present else 'MISSING'}"
        except Exception:
            code = "RESPONSE_DETAILS_UNAVAILABLE"
        recorder.emit(
            slot_alias,
            "topics-timings-failure",
            "observed",
            level="warning",
            code=code,
            browser_core=browser_name,
            url_category=TIMINGS_URL_CATEGORY,
            status_code=response.status,
        )

    def on_response(response) -> None:
        if not _is_topics_timing_response(response):
            return
        if tracker is not None:
            tracker.observe_response(response)
        record_topics_timing_status(
            recorder,
            slot_alias=slot_alias,
            browser_name=browser_name,
            status_code=response.status,
        )
        if response.status >= 400 and response.status not in diagnosed_statuses:
            diagnosed_statuses.add(response.status)
            task = asyncio.create_task(record_failure(response))
            pending.add(task)
            task.add_done_callback(pending.discard)

    async def drain_observations() -> None:
        if tracker is not None:
            await tracker.wait_for_settlement(timeout_seconds=_TIMINGS_DRAIN_TIMEOUT_SECONDS)
            tracker.mark_unsettled_requests()
        try:
            page.remove_listener("response", on_response)
            if tracker is not None:
                page.remove_listener("request", tracker.observe_request)
                page.remove_listener("requestfailed", tracker.forget_request)
                page.remove_listener("requestfinished", tracker.observe_request_finished)
        except Exception:
            pass
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10)
            except TimeoutError:
                pass

    setattr(page, "_litefupzl_drain_timings_observations", drain_observations)
    page.on("response", on_response)
    if tracker is not None:
        page.on("request", tracker.observe_request)
        page.on("requestfailed", tracker.forget_request)
        page.on("requestfinished", tracker.observe_request_finished)
    return drain_observations
