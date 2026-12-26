"""Public-safe /topics/timings status logging helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

from litefupzl.oneshot.logging import PublicRecorder

TIMINGS_URL_CATEGORY = "/topics/timings"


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

    def prepare(self, topic_id: int) -> None:
        self._events.setdefault(topic_id, asyncio.Event())

    def is_confirmed(self, topic_id: int) -> bool:
        return topic_id in self._confirmed_topic_ids

    def observe_response(self, response) -> None:
        try:
            if not _is_topics_timing_response(response):
                return
            status = int(response.status)
            self.response_count += 1
            if status >= 400:
                self.rejection_count += 1
            if status != 200:
                return
            self.success_count += 1
            topic_id = _topic_id_from_response(response)
            if topic_id is None:
                return
            self._confirmed_topic_ids.add(topic_id)
            event = self._events.get(topic_id)
            if event is not None:
                event.set()
        except Exception:
            return

    async def wait_for_confirmation(self, topic_id: int, *, timeout_seconds: float) -> bool:
        if topic_id in self._confirmed_topic_ids:
            return True
        if timeout_seconds <= 0:
            return False
        event = self._events.setdefault(topic_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return False
        return topic_id in self._confirmed_topic_ids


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
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10)
            except TimeoutError:
                pass

    setattr(page, "_litefupzl_drain_timings_observations", drain_observations)
    page.on("response", on_response)
    return drain_observations
