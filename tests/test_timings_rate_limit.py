import asyncio
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from litefupzl.oneshot.timings import TopicTimingsTracker, _retry_after_seconds


class _Response:
    def __init__(self, topic_id, *, status=200, retry_after=None, method="POST", post_data=None):
        self.url = "https://linux.do/topics/timings"
        self.status = status
        self.headers = {} if retry_after is None else {"retry-after": retry_after}
        self.request = type("Request", (), {})()
        self.request.url = self.url
        self.request.method = method
        self.request.post_data = (
            post_data if post_data is not None else
            ("" if topic_id is None else f"topic_id={topic_id}&topic_time=1000")
        )

    async def all_headers(self):
        return self.headers

    async def text(self):
        return "request rejected"


class _Recorder:
    def __init__(self):
        self.events = []

    def emit(self, slot, step, status, **kwargs):
        self.events.append({"slot": slot, "step": step, "status": status, **kwargs})


@pytest.fixture
def clock(monkeypatch):
    from litefupzl.oneshot import session, timings

    state = SimpleNamespace(now=100.0)
    fake_time = SimpleNamespace(monotonic=lambda: state.now, time=lambda: 1_000.0)
    monkeypatch.setattr(timings, "time", fake_time)
    monkeypatch.setattr(session, "time", fake_time)
    return state


@pytest.mark.parametrize(
    ("header", "expected"),
    [("25", 25.0), ("0", 0.0), (" 7 ", 7.0), (None, 65.0), ("invalid", 65.0), ("-1", 65.0), ("9" * 400, float("inf"))],
)
def test_retry_after_seconds_honors_delta_and_defaults(header, expected):
    assert _retry_after_seconds(header) == expected


def test_retry_after_seconds_honors_http_date():
    header = format_datetime(datetime.fromtimestamp(1_070, tz=timezone.utc), usegmt=True)
    assert _retry_after_seconds(header, now=1_000) == 70.0
    assert _retry_after_seconds(header, now=1_100) == 0.0


@pytest.mark.parametrize(
    ("duration_seconds", "expected_deadline"),
    [(60.0, 160.0), (600.0, 460.0), (2_400.0, 2_260.0)],
)
def test_foreground_deadline_reserves_cookie_checkpoint_tail(duration_seconds, expected_deadline):
    from litefupzl.oneshot.session import _foreground_deadline

    assert _foreground_deadline(100.0, duration_seconds) == expected_deadline


def _observe(tracker, response):
    tracker.observe_request(response.request)
    tracker.observe_response(response)
    tracker.observe_request_finished(response.request)


def test_recovery_requires_fresh_same_topic_post_after_cooldown(clock):
    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42))
    old_response = _Response(42)
    tracker.observe_request(old_response.request)
    _observe(tracker, _Response(42, status=429, retry_after="10"))

    assert not tracker.is_confirmed(42)
    assert not tracker.begin_rate_limit_retry(42)
    clock.now += 10
    assert tracker.begin_rate_limit_retry(42)
    tracker.observe_response(old_response)
    _observe(tracker, _Response(41))
    _observe(tracker, _Response(42, method="GET"))
    assert tracker.has_pending_rate_limit
    assert tracker.recovered_rate_limit_count == 0

    _observe(tracker, _Response(42))
    assert tracker.is_confirmed(42)
    assert not tracker.has_pending_rate_limit
    assert tracker.response_count == 5
    assert tracker.success_count == 4
    assert tracker.rejection_count == tracker.rate_limited_count == tracker.recovered_rate_limit_count == 1
    assert tracker.unresolved_rejection_count == 0


def test_concurrent_rate_limits_extend_wait_and_preserve_each_topic(clock):
    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429, retry_after="10"))
    clock.now += 2
    _observe(tracker, _Response(43, status=429, retry_after="20"))
    _observe(tracker, _Response(42, status=429, retry_after="5"))

    assert tracker.rate_limit_not_before == 122
    clock.now = 115
    assert not tracker.begin_rate_limit_retry(42)
    clock.now = 122
    assert tracker.begin_rate_limit_retry(42)
    _observe(tracker, _Response(42))
    assert tracker.recovered_rate_limit_count == 2
    assert tracker.pending_rate_limit_topics == (43,)
    assert tracker.unresolved_rejection_count == 1
    assert tracker.begin_rate_limit_retry(43)
    _observe(tracker, _Response(43))
    assert tracker.recovered_rate_limit_count == 3
    assert tracker.rejection_count == 3
    assert tracker.unresolved_rejection_count == 0


def test_repeated_429_invalidates_retry_requests_and_recovery_resets_attempts(clock):
    tracker = TopicTimingsTracker()
    for _ in range(3):
        _observe(tracker, _Response(42, status=429, retry_after="0"))
        assert tracker.begin_rate_limit_retry(42)
        pending = _Response(42)
        tracker.observe_request(pending.request)
        _observe(tracker, _Response(42, status=429, retry_after="0"))
        tracker.observe_response(pending)
        assert tracker.has_pending_rate_limit
        assert tracker.begin_rate_limit_retry(42)
        _observe(tracker, _Response(42))
        assert not tracker.has_pending_rate_limit
    assert tracker.recovered_rate_limit_count == 6


def test_hard_403_survives_429_recovery(clock):
    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=403))
    _observe(tracker, _Response(42, status=429, retry_after="0"))
    assert tracker.begin_rate_limit_retry(42)
    _observe(tracker, _Response(42))
    assert tracker.rejection_count == 2
    assert tracker.recovered_rate_limit_count == 1
    assert tracker.unresolved_rejection_count == 1


@pytest.mark.parametrize(
    ("post_data", "topic_id", "post_number"),
    [
        ("topic_id=42&timings%5B9%5D=800&timings%5B4%5D=1200", 42, 4),
        (b"topic_id=42&timings%5B7%5D=1000", 42, 7),
        ('{"topic_id":42,"timings":{"12":1000,"8":2000}}', 42, 8),
        ("topic_id=42&timings%5B0%5D=100&timings%5B-2%5D=100&timings%5B6%5D=0", 42, 1),
        ("topic_id=42&timings%5B2%5D=NaN&timings%5B3%5D=Infinity&timings%5B5%5D=-100", 42, 1),
        ("topic_id=42&timings%5B3%5D=100&timings%5B3%5D=200", 42, 1),
        ('{"topic_id":42,"timings":[1,2]}', 42, 1),
        ('{"topic_id":true,"timings":{"1":1000}}', None, 1),
        ('{"topic_id":42,"timings":{"1":true,"7":1000}}', 42, 7),
        ("topic_id=42&topic_id=43&timings%5B2%5D=1000", None, 1),
        ("topic_id=0&timings%5B2%5D=1000", None, 1),
        ("topic_id=-42&timings%5B2%5D=1000", None, 1),
        ("topic_id=42&timings%5B9223372036854775808%5D=1000", 42, 1),
        ('{"topic_id":', None, 1),
    ],
)
def test_recovery_anchor_uses_only_valid_observed_frontend_identifiers(clock, post_data, topic_id, post_number):
    tracker = TopicTimingsTracker()
    response = _Response(42, status=429, retry_after="0", post_data=post_data)
    _observe(tracker, response)

    assert tracker.pending_rate_limit_topics == (topic_id,)
    assert tracker.rate_limit_post_number(42) == post_number
    assert tracker.rate_limited_count == tracker.unresolved_rejection_count == 1


def test_unavailable_request_data_still_records_rejected_response(clock):
    tracker = TopicTimingsTracker()
    response = _Response(42, status=429, retry_after="0")

    def unavailable():
        raise RuntimeError("post data is unavailable")

    response.request.post_data = unavailable
    _observe(tracker, response)
    assert tracker.pending_rate_limit_topics == (None,)
    assert tracker.rate_limited_count == tracker.unresolved_rejection_count == 1


def test_repeated_429_preserves_earliest_rejected_post_and_header_wait(clock):
    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429, retry_after="3", post_data="topic_id=42&timings%5B9%5D=1000"))
    response = _Response(42, status=429, post_data="topic_id=42&timings%5B5%5D=2000")
    response.headers = {"Retry-After": "11"}
    _observe(tracker, response)
    assert tracker.rate_limit_post_number(42) == 5
    assert tracker.rate_limit_not_before == 111


@pytest.mark.asyncio
async def test_cooldown_stays_blank_then_reloads_actual_failed_topic(monkeypatch, clock):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(41, status=429, retry_after="3"))
    page = SimpleNamespace(url="https://linux.do/t/current/42")
    navigations = []
    real_sleep = asyncio.sleep

    async def goto(_page, url):
        navigations.append(url)
        page.url = url

    async def cooldown_sleep(seconds):
        assert page.url == "about:blank"
        clock.now += seconds
        await real_sleep(0)

    async def read(_page, url, deadline):
        assert clock.now >= 103
        assert url == "https://linux.do/t/failed/41/1"
        navigations.append(url)
        _observe(tracker, _Response(41))
        return True, None

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session.asyncio, "sleep", cooldown_sleep)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    assert await session._recover_timings_rate_limits(
        page, tracker, topic_urls={41: "https://linux.do/t/failed/41"}, deadline=200,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert navigations == ["about:blank", "https://linux.do/t/failed/41/1"]
    assert tracker.recovered_rate_limit_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("topic_id", [None, 99])
async def test_unknown_rate_limited_topic_stops_without_site_navigation(monkeypatch, clock, topic_id):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(topic_id, status=429, retry_after="0"))
    navigations = []

    async def goto(_page, url):
        navigations.append(url)

    monkeypatch.setattr(session, "safe_goto", goto)
    assert not await session._recover_timings_rate_limits(
        object(), tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=200,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert navigations == ["about:blank"]
    assert tracker.unresolved_rejection_count == 1


@pytest.mark.asyncio
async def test_recovery_attempt_limit_leaves_page_blank(monkeypatch, clock):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429, retry_after="0"))
    page = SimpleNamespace(url="https://linux.do/t/topic/42")
    attempts = []

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        attempts.append(url)
        page.url = url
        _observe(tracker, _Response(42, status=429, retry_after="0"))
        return True, None

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    assert not await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=200,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert len(attempts) == 2
    assert page.url == "about:blank"
    assert tracker.unresolved_rejection_count == 3


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://linux.do/t/topic/42", "https://linux.do/t/topic/42/8"),
        ("https://linux.do/t/topic/42/93?test=1#post_93", "https://linux.do/t/topic/42/8"),
        ("https://linux.do/t/topic/43", None),
        ("https://example.com/t/topic/42", None),
        ("https://linux.do:123/t/topic/42", None),
        ("https://private@linux.do/t/topic/42", None),
        ("https://linux.do/latest", None),
    ],
)
def test_recovery_url_stays_on_observed_topic(url, expected):
    from litefupzl.oneshot import session

    assert session._timings_recovery_url(url, topic_id=42, post_number=8) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_seconds", [12, 250])
async def test_recovery_revisits_partially_read_post_and_flushes_on_normal_exit(monkeypatch, clock, remaining_seconds):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42))
    _observe(tracker, _Response(42, status=429, retry_after="0", post_data="topic_id=42&timings%5B17%5D=2000"))
    page = SimpleNamespace(url="https://linux.do/t/topic/42/99")
    events = []

    async def goto(_page, url):
        events.append(url)
        page.url = url

    async def read(_page, url, deadline):
        assert deadline <= clock.now + remaining_seconds
        assert url == "https://linux.do/t/topic/42/17"
        page.url = url
        events.append("read-observed-post")
        clock.now += 3
        # Reading an already accepted post does not get the unread rush flush.
        assert tracker.has_pending_rate_limit
        return True, None

    async def click(**kwargs):
        events.append("home-click")
        page.url = "https://linux.do/"
        _observe(tracker, _Response(43))
        assert tracker.has_pending_rate_limit
        _observe(tracker, _Response(42))

    page.query_selector = AsyncMock(return_value=SimpleNamespace(
        get_attribute=AsyncMock(side_effect=lambda name: "/" if name == "href" else None), click=click,
    ))
    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    assert await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=clock.now + remaining_seconds,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert events == ["about:blank", "read-observed-post", "home-click"]
    assert tracker.recovered_rate_limit_count == 1
    assert tracker.success_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header_href", "header_target"), [(None, None), ("https://external.invalid/", None), ("/", "_blank")],
)
async def test_recovery_waits_for_normal_periodic_flush_after_read_posts(
    monkeypatch, clock, header_href, header_target,
):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42))
    _observe(tracker, _Response(42, status=429, retry_after="0"))
    page = SimpleNamespace(url="about:blank")
    home = None if header_href is None else SimpleNamespace(
        get_attribute=AsyncMock(side_effect=lambda name: header_href if name == "href" else header_target), click=AsyncMock(),
    )
    page.query_selector = AsyncMock(return_value=home)

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        page.url = url
        return True, None

    async def confirmation(topic_id, *, timeout_seconds):
        assert page.url == "https://linux.do/t/topic/42/1"
        assert timeout_seconds >= 61
        clock.now += 61
        _observe(tracker, _Response(42))
        return True

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    monkeypatch.setattr(tracker, "wait_for_confirmation", confirmation)
    assert await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=300,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    if home is not None:
        home.click.assert_not_awaited()
    assert clock.now == 161


@pytest.mark.asyncio
async def test_no_response_recovery_retries_twice_with_real_post_then_stops(monkeypatch, clock):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42))
    _observe(tracker, _Response(42, status=429, retry_after="0", post_data="topic_id=42&timings%5B6%5D=2000"))
    page = SimpleNamespace(url="about:blank", query_selector=AsyncMock(return_value=None))
    attempts = []

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        attempts.append(url)
        page.url = url
        _observe(tracker, _Response(43))
        return True, None

    async def confirmation(topic_id, *, timeout_seconds):
        assert timeout_seconds == 100
        clock.now += timeout_seconds
        return False

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    monkeypatch.setattr(tracker, "wait_for_confirmation", confirmation)
    assert not await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=400,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert attempts == ["https://linux.do/t/topic/42/6"] * 2
    assert page.url == "about:blank"
    assert tracker.recovered_rate_limit_count == 0
    assert tracker.unresolved_rejection_count == 1


@pytest.mark.asyncio
async def test_recovery_confirmation_uses_slot_deadline(monkeypatch, clock):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429, retry_after="0"))
    page = SimpleNamespace(url="about:blank", query_selector=AsyncMock(return_value=None))

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        assert deadline == 112
        page.url = url
        clock.now += 2
        return True, None

    async def confirmation(topic_id, *, timeout_seconds):
        assert timeout_seconds == 10
        clock.now += timeout_seconds
        return False

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    monkeypatch.setattr(tracker, "wait_for_confirmation", confirmation)
    assert not await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=112,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert clock.now == 112
    assert page.url == "about:blank"


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_inflight", [False, True])
async def test_home_navigation_without_post_returns_to_actual_reading(monkeypatch, clock, unrelated_inflight):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42))
    _observe(tracker, _Response(42, status=429, retry_after="0", post_data="topic_id=42&timings%5B6%5D=2000"))
    page = SimpleNamespace(url="about:blank")
    reads = []
    waits = []
    unrelated = _Response(43)

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        reads.append(url)
        page.url = url
        clock.now += 3
        return True, None

    async def click(**kwargs):
        page.url = "https://linux.do/"
        if unrelated_inflight:
            tracker.observe_request(unrelated.request)

    async def settlement(*, timeout_seconds):
        assert tracker.has_pending_requests
        tracker.observe_response(unrelated)
        tracker.observe_request_finished(unrelated.request)
        return True

    async def confirmation(topic_id, *, timeout_seconds):
        waits.append(timeout_seconds)
        if len(waits) == 1:
            assert page.url == "https://linux.do/"
            clock.now += timeout_seconds
            return False
        assert page.url == "https://linux.do/t/topic/42/6"
        assert timeout_seconds >= 61
        clock.now += 61
        _observe(tracker, _Response(42))
        return True

    page.query_selector = AsyncMock(return_value=SimpleNamespace(
        get_attribute=AsyncMock(side_effect=lambda name: "/" if name == "href" else None), click=click,
    ))
    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    monkeypatch.setattr(tracker, "wait_for_confirmation", confirmation)
    monkeypatch.setattr(tracker, "wait_for_settlement", settlement)
    assert await session._recover_timings_rate_limits(
        page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=300,
        recorder=_Recorder(), slot_alias="slot-001",
    )
    assert reads == ["https://linux.do/t/topic/42/6"] * 2
    assert waits[0] == 5
    assert tracker.recovered_rate_limit_count == 1


@pytest.mark.asyncio
async def test_cancelled_recovery_confirmation_propagates(monkeypatch, clock):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429, retry_after="0"))
    page = SimpleNamespace(url="about:blank", query_selector=AsyncMock(return_value=None))

    async def goto(_page, url):
        page.url = url

    async def read(_page, url, deadline):
        page.url = url
        return True, None

    async def confirmation(topic_id, *, timeout_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_read_topic_before_deadline", read)
    monkeypatch.setattr(tracker, "wait_for_confirmation", confirmation)
    with pytest.raises(asyncio.CancelledError):
        await session._recover_timings_rate_limits(
            page, tracker, topic_urls={42: "https://linux.do/t/topic/42"}, deadline=300,
            recorder=_Recorder(), slot_alias="slot-001",
        )
    assert tracker.recovered_rate_limit_count == 0
    assert tracker.unresolved_rejection_count == 1


@pytest.mark.asyncio
async def test_pending_pause_prevents_operation_start(monkeypatch):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    _observe(tracker, _Response(42, status=429))
    operations = []

    async def work():
        operations.append("new-site-request")

    async def goto(_page, url):
        operations.append(url)

    monkeypatch.setattr(session, "safe_goto", goto)
    with pytest.raises(session._TimingsRateLimitPause):
        await session._run_until_timings_rate_limit(work(), tracker, page=object())
    assert operations == ["about:blank"]


@pytest.mark.asyncio
async def test_rate_limit_diagnostic_is_distinct_from_challenge():
    from litefupzl.oneshot.logging import PublicRecorder
    from litefupzl.oneshot.timings import attach_topics_timing_observer

    callbacks = {}
    page = SimpleNamespace(on=lambda event, callback: callbacks.update({event: callback}))
    recorder = PublicRecorder("output/test-rate-limit")
    tracker = TopicTimingsTracker()
    drain = attach_topics_timing_observer(page, recorder, "slot-001", "chrome", tracker=tracker)
    response = _Response(42, status=429, retry_after="65")
    response.request.all_headers = AsyncMock(return_value={"x-csrf-token": "synthetic-secret"})
    response.text = AsyncMock(return_value="just a moment synthetic-secret")

    callbacks["request"](response.request)
    callbacks["response"](response)
    await drain()

    details = [event for event in recorder.timeline if event.step == "topics-timings-failure"]
    assert details[0].code == "RATE_LIMITED_CSRF_HEADER_PRESENT"
    response.text.assert_not_awaited()
    assert tracker.has_pending_rate_limit
    assert "synthetic-secret" not in repr(recorder.timeline)


@pytest.mark.asyncio
async def test_pause_parks_page_before_cancelled_worker_drains(monkeypatch):
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    events = []
    page_parked = asyncio.Event()

    async def work():
        _observe(tracker, _Response(42, status=429))
        try:
            await asyncio.Event().wait()
        finally:
            await page_parked.wait()
            events.append("cookie-worker-drained")

    async def goto(_page, url):
        events.append(url)
        page_parked.set()

    monkeypatch.setattr(session, "safe_goto", goto)
    with pytest.raises(session._TimingsRateLimitPause):
        await asyncio.wait_for(
            session._run_until_timings_rate_limit(work(), tracker, page=object()), timeout=1,
        )
    assert events == ["about:blank", "cookie-worker-drained"]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_phase", ["cookies", "add_cookies"])
async def test_pause_preserves_cookie_import_after_worker_cancellation(monkeypatch, blocked_phase):
    from litefupzl.discourse import http_bypass
    from litefupzl.oneshot import session

    tracker = TopicTimingsTracker()
    loop = asyncio.get_running_loop()
    worker_started = asyncio.Event()
    cookie_sync_started = asyncio.Event()
    helper_cleanup_started = asyncio.Event()
    original_gather = asyncio.gather
    state = SimpleNamespace(
        cookies=[{"name": "_t", "value": "initial", "domain": "linux.do", "path": "/"}],
        work_task=None, cookie_reads=0, cookie_sync_completed=False, cancelled_by_second_cancel=False,
    )

    async def wait_for_cleanup():
        cookie_sync_started.set()
        try:
            await helper_cleanup_started.wait()
        except asyncio.CancelledError:
            state.cancelled_by_second_cancel = True
            raise

    async def cookies():
        state.cookie_reads += 1
        if state.cookie_reads == 1:
            state.work_task = asyncio.current_task()
        elif blocked_phase == "cookies":
            await wait_for_cleanup()
        return [dict(cookie) for cookie in state.cookies]

    async def add_cookies(updates):
        if blocked_phase == "add_cookies":
            await wait_for_cleanup()
        state.cookies = updates
        state.cookie_sync_completed = True

    def http_work(*, http_session, stop_event):
        loop.call_soon_threadsafe(worker_started.set)
        assert stop_event.wait(2)
        http_session.cookies.jar.set_cookie(http_bypass._http_cookie_from_browser(
            {"name": "_t", "value": "rotated", "domain": "linux.do", "path": "/"},
        ))

    async def reject_timings():
        await worker_started.wait()
        _observe(tracker, _Response(42, status=429))

    async def goto(_page, url):
        assert url == "about:blank"
        await cookie_sync_started.wait()

    def gather(*tasks, **kwargs):
        if state.work_task in tasks:
            helper_cleanup_started.set()
        return original_gather(*tasks, **kwargs)

    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session.asyncio, "gather", gather)
    context = SimpleNamespace(cookies=cookies, add_cookies=add_cookies)
    http_session = http_bypass.create_authenticated_session(state.cookies)
    rejection = asyncio.create_task(reject_timings())
    try:
        with pytest.raises(session._TimingsRateLimitPause):
            await asyncio.wait_for(session._run_until_timings_rate_limit(
                session._run_http_with_cookie_sync(
                    context, http_session, http_work, cooperative_cancel=True,
                ),
                tracker,
                page=object(),
            ), timeout=3)
        await rejection
        assert cookie_sync_started.is_set()
        assert state.cookie_sync_completed
        assert not state.cancelled_by_second_cancel
        assert state.cookies[0]["value"] == "rotated"
    finally:
        rejection.cancel()
        await original_gather(rejection, return_exceptions=True)
        http_session.close()


@pytest.fixture
def slot_runtime(monkeypatch, clock):
    from litefupzl.discourse.models import Topic
    from litefupzl.oneshot import session, timings
    from litefupzl.oneshot.models import SlotConfig

    callbacks = {}
    page = SimpleNamespace(url="about:blank")
    page.close = AsyncMock()
    page.on = lambda event, callback: callbacks.update({event: callback})
    page.remove_listener = lambda event, callback: callbacks.pop(event, None)
    context = SimpleNamespace(close=AsyncMock())
    controller = SimpleNamespace(stop=AsyncMock())
    state = SimpleNamespace(
        page=page, context=context, now=clock, navigations=[], response_batches=[(429,)],
        retry_after="65", waited=0, cancel_during_backoff=False, finalized_result=None,
        callbacks=callbacks,
        controller=controller, result=None,
    )
    config = SimpleNamespace(
        browser_name="chrome", cookie_refresh_enabled=True, mutual_like_users=[],
        new_topic_target_per_run=1, duration_minutes=10,
    )
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=synthetic", duration_minutes=10)
    topic = Topic(
        id=42, title="redacted", slug="topic", url="https://linux.do/t/topic/42", unread_posts=1,
        unseen=True, closed=False, archived=False, tags=[], category_id=1,
    )
    monkeypatch.setattr(session, "_create_browser_context", AsyncMock(return_value=(
        controller, context, page, SimpleNamespace(close=AsyncMock()),
    )))
    monkeypatch.setattr(session, "_prewarm_and_replace_login_page", AsyncMock(return_value=(page, True)))
    monkeypatch.setattr(session, "_get_browser_user_agent", AsyncMock(return_value="test-agent"))
    monkeypatch.setattr(session, "_ensure_logged_in", AsyncMock(return_value="ok"))
    monkeypatch.setattr(session, "_extract_username", AsyncMock(return_value="redacted-user"))
    monkeypatch.setattr(session, "_probe_security_preferences_via_browser", AsyncMock(return_value="ok"))
    monkeypatch.setattr(session, "_probe_security_preferences_device_list_via_browser", AsyncMock(return_value="ok"))
    monkeypatch.setattr(session, "create_authenticated_session", lambda *args, **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(session, "get_user_info_via_http", lambda *args, **kwargs: SimpleNamespace(suspended_till=None, silenced_till=None))
    monkeypatch.setattr(session, "_build_topic_queue", AsyncMock(side_effect=[[topic], []]))
    monkeypatch.setattr(session, "random_delay", AsyncMock())
    monkeypatch.setattr(session, "_read_topic_to_bottom", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SETTLE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(session, "_ONESHOT_COOKIE_FINALIZE_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(timings, "_TIMINGS_DRAIN_TIMEOUT_SECONDS", 0.01)

    async def http_call(_context, _http_session, function, *args, **kwargs):
        return function(*args, **kwargs)

    async def goto(_page, url):
        state.navigations.append(url)
        page.url = url
        if url == "about:blank":
            return
        statuses = state.response_batches.pop(0) if state.response_batches else (200,)
        for status in statuses:
            response = _Response(42, status=status, retry_after=state.retry_after)
            callbacks["request"](response.request)
            callbacks["response"](response)
            callbacks["requestfinished"](response.request)

    real_sleep = asyncio.sleep

    async def sleep(seconds, result=None):
        if seconds > 0:
            assert page.url == "about:blank"
            if state.cancel_during_backoff:
                raise asyncio.CancelledError
            state.waited += seconds
            clock.now += seconds
        await real_sleep(0)
        return result

    async def finalize(_context, _slot, _config, result, _recorder):
        state.finalized_result = result
        result.cookie_refresh_ok = True
        return True

    monkeypatch.setattr(session, "_run_http_with_cookie_sync", http_call)
    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session.asyncio, "sleep", sleep)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", finalize)
    original_finish = session._finish_result

    def finish(result):
        state.result = result
        return original_finish(result)

    monkeypatch.setattr(session, "_finish_result", finish)
    state.slot = slot
    state.config = config
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("hard_403", [False, True])
async def test_slot_recovers_real_429_but_preserves_hard_failure(slot_runtime, hard_403):
    from litefupzl.oneshot import session

    state = slot_runtime
    if hard_403:
        state.response_batches = [(403, 429)]
    result = await session.run_slot_session(state.slot, state.config, _Recorder())

    assert state.waited >= 65
    assert result.timings_rate_limited_count == result.timings_recovered_rate_limit_count == 1
    assert result.timings_rejection_count == (2 if hard_403 else 1)
    assert result.timings_unresolved_rejection_count == int(hard_403)
    assert result.read_ok is (not hard_403)
    assert result.read_same_context_ok is (not hard_403)
    assert result.new_topics_confirmed == 1
    assert result.cookie_refresh_ok
    assert ("TIMINGS_REJECTED" in result.warning_codes) is hard_403
    state.context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_global_http_limit_cancels_foreground_read_and_parks_page(monkeypatch):
    from litefupzl.oneshot import session

    pause_event = asyncio.Event()
    navigations = []
    operation_started = asyncio.Event()
    operation_cancelled = asyncio.Event()

    async def read():
        operation_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            operation_cancelled.set()

    async def goto(page, url):
        navigations.append(url)

    monkeypatch.setattr(session, "safe_goto", goto)
    task = asyncio.create_task(session._run_until_mutual_like_global_rate_limit(
        read(), pause_event, page=object(),
    ))
    await asyncio.wait_for(operation_started.wait(), timeout=1)
    pause_event.set()

    with pytest.raises(session._MutualLikeGlobalRateLimitPause):
        await asyncio.wait_for(task, timeout=1)

    assert operation_cancelled.is_set()
    assert navigations == ["about:blank"]


@pytest.mark.asyncio
async def test_global_http_limit_does_not_discard_completed_read(monkeypatch):
    from litefupzl.oneshot import session

    pause_event = asyncio.Event()
    navigations = []

    async def goto(page, url):
        navigations.append(url)

    monkeypatch.setattr(session, "safe_goto", goto)
    completed_read = asyncio.create_task(asyncio.sleep(0, result=(True, None)))
    await completed_read
    pause_event.set()

    read_result = await session._run_until_mutual_like_global_rate_limit(
        completed_read, pause_event, page=object(),
    )

    assert read_result == (True, None)
    assert navigations == []


@pytest.mark.asyncio
async def test_slot_recovers_429_after_multiple_accepted_posts_and_keeps_same_page(slot_runtime, monkeypatch):
    from litefupzl.oneshot import session

    state = slot_runtime
    state.response_batches = [(200,)]
    state.page.bring_to_front = AsyncMock()
    reads = []
    emitted_failure = False

    async def read(page, **kwargs):
        nonlocal emitted_failure
        assert page is state.page
        reads.append(page.url)
        if not emitted_failure:
            emitted_failure = True
            for _ in range(10):
                response = _Response(42)
                state.callbacks["request"](response.request)
                state.callbacks["response"](response)
                state.callbacks["requestfinished"](response.request)
            response = _Response(42, status=429, retry_after="3", post_data="topic_id=42&timings%5B17%5D=1000")
            state.callbacks["request"](response.request)
            state.callbacks["response"](response)
            state.callbacks["requestfinished"](response.request)
        return True, None

    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    result = await session.run_slot_session(state.slot, state.config, _Recorder())

    assert state.waited == 3
    assert "https://linux.do/t/topic/42/17" in state.navigations
    assert result.timings_success_count >= 12
    assert result.timings_rate_limited_count == result.timings_recovered_rate_limit_count == 1
    assert result.timings_unresolved_rejection_count == 0
    assert result.read_ok
    assert result.cookie_refresh_ok
    state.page.bring_to_front.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_time", [120.0, 390.0])
async def test_mid_read_429_stops_and_resumes_prefetch_with_fresh_deadline(
    slot_runtime, monkeypatch, failure_time,
):
    from litefupzl.actions.mutual_like import MutualLikePreparation, MutualLikeResult
    from litefupzl.discourse.models import Topic
    from litefupzl.oneshot import session

    state = slot_runtime
    state.config.mutual_like_users = ["alice"]
    state.response_batches = [(200,)]
    preparations = []
    executions = []
    prefetch_drained = False
    failure_emitted = False
    prefetch_resumed = False
    real_sleep = asyncio.sleep
    fixture_goto = session.safe_goto
    fixture_sleep = session.asyncio.sleep
    topics = [
        Topic(
            id=topic_id, title="redacted", slug="topic", url=f"https://linux.do/t/topic/{topic_id}",
            unread_posts=1, unseen=True, closed=False, archived=False, tags=[], category_id=1,
        )
        for topic_id in (42, 43, 44)
    ]
    monkeypatch.setattr(session, "_build_topic_queue", AsyncMock(side_effect=[topics, []]))

    async def prefetch(**kwargs):
        nonlocal prefetch_drained, prefetch_resumed
        preparations.append(kwargs)
        if len(preparations) == 1:
            while not kwargs["stop_event"].is_set():
                await real_sleep(0)
            # Cookie cleanup must drain before any browser recovery request.
            await real_sleep(0)
            prefetch_drained = True
            return MutualLikePreparation(enabled=True, target_count=1, stopped=True)
        assert prefetch_drained
        assert not kwargs["stop_event"].is_set()
        assert kwargs["stop_event"] is not preparations[0]["stop_event"]
        assert kwargs["deadline"] > state.now.now
        prefetch_resumed = True
        return MutualLikePreparation(enabled=True, target_count=1, quota_per_target=1)

    async def execute(**kwargs):
        assert prefetch_resumed
        assert not kwargs["stop_event"].is_set()
        executions.append(kwargs)
        return MutualLikeResult(enabled=True, target_count=1, quota_per_target=1, liked_count=1)

    async def read(page, **kwargs):
        nonlocal failure_emitted
        if not failure_emitted:
            while not preparations:
                await real_sleep(0)
            failure_emitted = True
            state.now.now = failure_time
            response = _Response(42, status=429, retry_after="3", post_data="topic_id=42&timings%5B7%5D=2000")
            state.callbacks["request"](response.request)
            state.callbacks["response"](response)
            state.callbacks["requestfinished"](response.request)
            assert preparations[0]["stop_event"].is_set()
        elif len(preparations) > 1:
            state.now.now = max(state.now.now, 401.0)
            await real_sleep(0)
        return True, None

    async def goto(page, url):
        if failure_emitted and url != "about:blank":
            assert prefetch_drained
        await fixture_goto(page, url)

    async def sleep(seconds, result=None):
        if seconds > 0:
            assert prefetch_drained
        return await fixture_sleep(seconds, result)

    monkeypatch.setattr(session, "_prefetch_mutual_like_candidates", prefetch)
    monkeypatch.setattr(session, "_execute_prefetched_mutual_likes", execute)
    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session.asyncio, "sleep", sleep)
    recorder = _Recorder()
    result = await asyncio.wait_for(session.run_slot_session(state.slot, state.config, recorder), timeout=2)

    assert len(preparations) == 2
    assert len(executions) == 1
    assert preparations[0]["deadline"] == 390
    assert preparations[1]["deadline"] == (390 if failure_time == 120 else 421.5)
    assert result.timings_recovered_rate_limit_count == 1
    assert result.mutual_like_liked_count == 1
    assert result.cookie_refresh_ok


@pytest.mark.asyncio
async def test_midpoint_rate_limited_prefetch_gets_one_second_half_retry(slot_runtime, monkeypatch):
    from litefupzl.actions.mutual_like import MutualLikePreparation, MutualLikeResult
    from litefupzl.discourse.models import Topic
    from litefupzl.oneshot import session

    state = slot_runtime
    state.config.mutual_like_users = ["alice"]
    state.response_batches = [(200,)]
    topic = Topic(
        id=42, title="redacted", slug="topic", url="https://linux.do/t/topic/42", unread_posts=1,
        unseen=True, closed=False, archived=False, tags=[], category_id=1,
    )
    preparations = []
    executions = []

    async def prefetch(**kwargs):
        preparations.append(kwargs)
        if len(preparations) == 1:
            return MutualLikePreparation(
                enabled=True,
                target_count=1,
                quota_per_target=1,
                warning_code="MUTUAL_LIKE_RATE_LIMITED",
            )
        assert kwargs["deadline"] > state.now.now
        return MutualLikePreparation(enabled=True, target_count=1, quota_per_target=1)

    async def execute(**kwargs):
        executions.append(kwargs)
        return MutualLikeResult(enabled=True, target_count=1, quota_per_target=1, liked_count=1)

    async def read(_page, **_kwargs):
        state.now.now = 401.0
        return True, None

    monkeypatch.setattr(session, "_build_topic_queue", AsyncMock(side_effect=[[topic], []]))
    monkeypatch.setattr(session, "_prefetch_mutual_like_candidates", prefetch)
    monkeypatch.setattr(session, "_execute_prefetched_mutual_likes", execute)
    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    recorder = _Recorder()
    result = await asyncio.wait_for(session.run_slot_session(state.slot, state.config, recorder), timeout=2)

    assert len(preparations) == 2
    assert len(executions) == 1
    assert result.mutual_like_liked_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["65", "9" * 400])
async def test_insufficient_slot_budget_preserves_failure_and_finalizes_cookie(slot_runtime, retry_after):
    from litefupzl.oneshot import session

    state = slot_runtime
    state.slot.duration_minutes = 1
    state.retry_after = retry_after
    result = await session.run_slot_session(state.slot, state.config, _Recorder())

    assert state.waited == 0
    assert state.page.url == "about:blank"
    assert state.navigations.count("https://linux.do/t/topic/42") == 1
    assert result.timings_recovered_rate_limit_count == 0
    assert result.timings_unresolved_rejection_count == 1
    assert result.read_ok is False
    assert result.cookie_refresh_ok
    state.context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_cooldown_still_finalizes_cookie_and_closes_browser(slot_runtime):
    from litefupzl.oneshot import session

    state = slot_runtime
    state.cancel_during_backoff = True
    with pytest.raises(asyncio.CancelledError):
        await session.run_slot_session(state.slot, state.config, _Recorder())

    assert state.page.url == "about:blank"
    assert state.finalized_result.cookie_refresh_ok
    assert state.finalized_result.timings_unresolved_rejection_count == 1
    state.context.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("late_status", [403, 429])
@pytest.mark.parametrize("delivery_phase", ["grace", "cookie-refresh", "context-close"])
async def test_slot_counts_rejections_arriving_during_shutdown(
    slot_runtime, monkeypatch, late_status, delivery_phase,
):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    state = slot_runtime
    state.response_batches = [(200,)]
    response = _Response(42, status=late_status, retry_after="65")
    shutdown_started = asyncio.Event()
    original_stop = session._stop_timings_before_cookie_refresh
    deliveries = []

    def deliver():
        assert "response" in state.callbacks
        if delivery_phase == "cookie-refresh":
            state.callbacks["request"](response.request)
        state.callbacks["response"](response)
        state.callbacks["requestfinished"](response.request)
        deliveries.append(delivery_phase)

    async def read(_page, **kwargs):
        if delivery_phase != "cookie-refresh":
            state.callbacks["request"](response.request)
        return True, None

    async def stop(page, tracker):
        shutdown_started.set()
        return await original_stop(page, tracker)

    async def finish_during_grace():
        await shutdown_started.wait()
        deliver()

    async def finalize(_context, _slot, _config, result, _recorder):
        if delivery_phase == "cookie-refresh":
            deliver()
        result.cookie_refresh_ok = True
        return True

    async def close():
        if delivery_phase == "context-close":
            deliver()

    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    monkeypatch.setattr(session, "_stop_timings_before_cookie_refresh", stop)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", finalize)
    state.context.close.side_effect = close
    delivery = asyncio.create_task(finish_during_grace()) if delivery_phase == "grace" else None
    try:
        result = await session.run_slot_session(state.slot, state.config, _Recorder())
        if delivery is not None:
            await delivery
    finally:
        if delivery is not None:
            await asyncio.gather(delivery, return_exceptions=True)
    aggregate = RunResult(started_at="synthetic", slot_results=[result])
    tally_run_result(aggregate)

    assert deliveries == [delivery_phase]
    assert result.timings_response_count == 2
    assert result.timings_success_count == 1
    assert result.timings_rejection_count == result.timings_unresolved_rejection_count == 1
    assert result.timings_rate_limited_count == int(late_status == 429)
    assert result.read_ok is False
    assert result.cookie_refresh_ok is (delivery_phase != "context-close")
    assert aggregate.final_status == "runtime_error"
    assert state.callbacks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["200", "requestfailed", "body-failed", "never-responded"])
async def test_slot_settles_final_request_before_cookie_snapshot(slot_runtime, monkeypatch, completion):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    state = slot_runtime
    state.response_batches = [(200,)]
    response = _Response(42)
    shutdown_started = asyncio.Event()
    original_stop = session._stop_timings_before_cookie_refresh
    cookie_state = {"live": "initial", "persisted": None}
    delivered = []

    async def read(_page, **kwargs):
        state.callbacks["request"](response.request)
        return True, None

    async def stop(page, tracker):
        shutdown_started.set()
        return await original_stop(page, tracker)

    async def finish():
        await shutdown_started.wait()
        assert state.page.url != "about:blank"
        if completion == "200":
            state.callbacks["response"](response)
            cookie_state["live"] = "rotated-final"
            state.callbacks["requestfinished"](response.request)
        elif completion == "body-failed":
            state.callbacks["response"](response)
            state.callbacks["requestfailed"](response.request)
        else:
            state.callbacks["requestfailed"](response.request)
        delivered.append(completion)

    async def finalize(_context, _slot, _config, result, _recorder):
        assert state.page.url == "about:blank"
        cookie_state["persisted"] = cookie_state["live"]
        result.cookie_refresh_ok = True
        return True

    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    monkeypatch.setattr(session, "_stop_timings_before_cookie_refresh", stop)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", finalize)
    delivery = asyncio.create_task(finish()) if completion != "never-responded" else None
    try:
        result = await asyncio.wait_for(
            session.run_slot_session(state.slot, state.config, _Recorder()), timeout=1,
        )
        if delivery is not None:
            await delivery
    finally:
        if delivery is not None:
            await asyncio.gather(delivery, return_exceptions=True)
    aggregate = RunResult(started_at="synthetic", slot_results=[result])
    tally_run_result(aggregate)

    assert result.timings_rejection_count == 0
    assert result.cookie_refresh_ok is (completion != "never-responded")
    assert state.callbacks == {}
    if completion == "200":
        assert delivered == ["200"]
        assert result.timings_success_count == 2
        assert result.timings_unconfirmed_count == 0
        assert cookie_state["persisted"] == "rotated-final"
        assert aggregate.final_status == "success"
        state.page.close.assert_not_awaited()
    else:
        assert result.timings_unconfirmed_count == 1
        assert "TIMINGS_UNCONFIRMED" in result.warning_codes
        assert aggregate.final_status == "runtime_error"
    if completion == "never-responded":
        assert state.finalized_result is None
        assert "COOKIE_STATE_UNCERTAIN" in result.warning_codes
        assert "COOKIE_REFRESH_FAILED" in result.warning_codes


@pytest.mark.asyncio
async def test_slot_waits_for_delayed_keepalive_after_page_close_before_cookie_snapshot(slot_runtime, monkeypatch):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    state = slot_runtime
    state.response_batches = [(200,)]
    response = _Response(42)
    cookie_state = {"live": "initial", "persisted": None}

    async def read(_page, **kwargs):
        state.callbacks["request"](response.request)
        return True, None

    def finish_keepalive():
        cookie_state["live"] = "rotated-after-page-close"
        state.callbacks["response"](response)
        state.callbacks["requestfinished"](response.request)

    async def close_page():
        asyncio.get_running_loop().call_later(0.05, finish_keepalive)

    async def finalize(_context, _slot, _config, result, _recorder):
        cookie_state["persisted"] = cookie_state["live"]
        result.cookie_refresh_ok = True
        return True

    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", finalize)
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SETTLE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_STOP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS", 0.2)
    state.page.close.side_effect = close_page

    result = await asyncio.wait_for(
        session.run_slot_session(state.slot, state.config, _Recorder()), timeout=1,
    )
    aggregate = RunResult(started_at="synthetic", slot_results=[result])
    tally_run_result(aggregate)

    assert result.cookie_refresh_ok is True
    assert result.timings_unconfirmed_count == 0
    assert cookie_state["persisted"] == "rotated-after-page-close"
    assert aggregate.final_status == "success"
    state.page.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_phase", ["settle", "blank", "page-close", "cookie-finalize"])
@pytest.mark.parametrize("cancel_twice", [False, True])
async def test_external_cancellation_waits_for_cookie_checkpoint_and_resource_shutdown(
    slot_runtime, monkeypatch, cancel_phase, cancel_twice,
):
    from litefupzl.oneshot import session

    state = slot_runtime
    state.response_batches = [(200,)]
    phase_started = asyncio.Event()
    release_phase = asyncio.Event()
    cancellation_observed = asyncio.Event()
    phase_completed = []
    protected_cancelled = []
    actual_shield = asyncio.shield
    original_stop = session._stop_timings_before_cookie_refresh
    original_goto = session.safe_goto

    async def block_phase():
        phase_started.set()
        try:
            await release_phase.wait()
            phase_completed.append(cancel_phase)
        except asyncio.CancelledError:
            protected_cancelled.append(cancel_phase)
            raise

    async def stop(page, tracker):
        if cancel_phase == "settle":
            await block_phase()
        if cancel_phase == "page-close":
            original_settle = tracker.wait_for_settlement
            settle_calls = 0

            async def settle(*, timeout_seconds):
                nonlocal settle_calls
                settle_calls += 1
                if settle_calls == 2:
                    return False
                return await original_settle(timeout_seconds=timeout_seconds)

            tracker.wait_for_settlement = settle
        return await original_stop(page, tracker)

    async def goto(page, url):
        if url == "about:blank" and cancel_phase == "blank":
            await block_phase()
        return await original_goto(page, url)

    async def close_page():
        if cancel_phase == "page-close":
            await block_phase()

    async def finalize(_context, _slot, _config, result, _recorder):
        if cancel_phase == "cookie-finalize":
            await block_phase()
        state.finalized_result = result
        result.cookie_refresh_ok = True
        return True

    async def shield(task):
        try:
            return await actual_shield(task)
        except asyncio.CancelledError:
            cancellation_observed.set()
            raise

    monkeypatch.setattr(session, "_stop_timings_before_cookie_refresh", stop)
    monkeypatch.setattr(session, "safe_goto", goto)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", finalize)
    monkeypatch.setattr(session.asyncio, "shield", shield)
    state.page.close.side_effect = close_page
    task = asyncio.create_task(session.run_slot_session(state.slot, state.config, _Recorder()))
    try:
        await asyncio.wait_for(phase_started.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(cancellation_observed.wait(), timeout=1)
        assert not task.done()
        if cancel_twice:
            cancellation_observed.clear()
            task.cancel()
            await asyncio.wait_for(cancellation_observed.wait(), timeout=1)
            assert not task.done()
        release_phase.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        release_phase.set()
        await asyncio.gather(task, return_exceptions=True)

    assert phase_completed == [cancel_phase]
    assert protected_cancelled == []
    assert state.finalized_result is not None
    assert state.finalized_result.cookie_refresh_ok
    assert state.result.timings_response_count == state.result.timings_success_count == 1
    assert state.result.timings_unconfirmed_count == 0
    assert state.callbacks == {}
    state.context.close.assert_awaited_once()
    state.controller.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_mutual_like_prefetch_runs_before_midpoint_and_read_loop_continues(
    slot_runtime, monkeypatch,
):
    from litefupzl.oneshot import session
    from litefupzl.actions.mutual_like import MutualLikeResult

    state = slot_runtime
    state.config.mutual_like_users = ["alice"]
    state.config.duration_minutes = 1.0
    state.slot.duration_minutes = 1.0
    state.response_batches = [(200,)]
    from litefupzl.discourse.models import Topic

    queue_id = [42]

    async def build_queue(*args, **kwargs):
        current_id = queue_id[0]
        queue_id[0] += 1
        return [
            Topic(
                id=current_id,
                title="redacted",
                slug="topic",
                url=f"https://linux.do/t/topic/{current_id}",
                unread_posts=1,
                unseen=True,
                closed=False,
                archived=False,
                tags=[],
                category_id=1,
            )
        ]

    prefetch_started = []
    read_count = []
    events = []

    async def prefetch(**kwargs):
        events.append("prefetch")
        prefetch_started.append(session.time.monotonic())
        from litefupzl.actions.mutual_like import MutualLikePreparation

        return MutualLikePreparation(enabled=True, target_count=1, quota_per_target=1)

    async def execute(**kwargs):
        events.append("execute")
        return MutualLikeResult(enabled=True, target_count=1, quota_per_target=1, liked_count=1)

    monkeypatch.setattr(session, "_build_topic_queue", build_queue)
    monkeypatch.setattr(session, "_prefetch_mutual_like_candidates", prefetch)
    monkeypatch.setattr(session, "_execute_prefetched_mutual_likes", execute)
    monkeypatch.setattr(session, "_read_topic_to_bottom", AsyncMock(side_effect=lambda *args, **kwargs: (read_count.append(1) or (True, None))))

    clock_value = [100.0]

    def monotonic():
        clock_value[0] += 0.02
        return clock_value[0]

    monkeypatch.setattr(session.time, "monotonic", monotonic)
    result = await asyncio.wait_for(session.run_slot_session(state.slot, state.config, _Recorder()), timeout=2)

    assert prefetch_started
    assert prefetch_started[0] < 100.0 + (state.slot.duration_minutes * 60 / 2)
    assert read_count
    assert events == ["prefetch", "execute"]
    assert result.mutual_like_liked_count == 1


@pytest.mark.asyncio
async def test_unsettled_keepalive_never_writes_early_cookie_snapshot(slot_runtime, monkeypatch):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    state = slot_runtime
    state.response_batches = [(200,)]
    monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS", 0.05)
    response = _Response(42)
    live_cookie = {"value": "initial"}
    writer = AsyncMock()

    async def read(_page, **kwargs):
        state.callbacks["request"](response.request)
        return True, None

    async def close():
        live_cookie["value"] = "rotated-after-page-close"
        state.callbacks["response"](response)
        state.callbacks["requestfinished"](response.request)

    monkeypatch.setattr(session, "_read_topic_to_bottom", read)
    monkeypatch.setattr(session, "_finalize_cookie_refresh", writer)
    state.context.close.side_effect = close
    result = await asyncio.wait_for(session.run_slot_session(state.slot, state.config, _Recorder()), timeout=2)
    aggregate = RunResult(started_at="synthetic", slot_results=[result])
    tally_run_result(aggregate)

    writer.assert_not_awaited()
    assert live_cookie["value"] == "rotated-after-page-close"
    assert result.cookie_refresh_ok is False
    assert result.timings_success_count == result.timings_response_count == 2
    assert "COOKIE_STATE_UNCERTAIN" in result.warning_codes
    assert "COOKIE_REFRESH_FAILED" in result.warning_codes
    assert aggregate.final_status == "runtime_error"
    state.context.close.assert_awaited_once()
    state.controller.stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_phase", ["shutdown", "cookie-finalize"])
async def test_cleanup_step_timeout_still_closes_resources_and_updates_counts(slot_runtime, monkeypatch, blocked_phase):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    state = slot_runtime
    state.response_batches = [(200,)]

    async def never_finishes(*args):
        await asyncio.Event().wait()

    if blocked_phase == "shutdown":
        monkeypatch.setattr(session, "_stop_timings_before_cookie_refresh", never_finishes)
        monkeypatch.setattr(session, "_ONESHOT_TIMINGS_SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    else:
        monkeypatch.setattr(session, "_finalize_cookie_refresh", never_finishes)
        monkeypatch.setattr(session, "_ONESHOT_COOKIE_FINALIZE_TIMEOUT_SECONDS", 0.01)

    result = await asyncio.wait_for(session.run_slot_session(state.slot, state.config, _Recorder()), timeout=2)
    aggregate = RunResult(started_at="synthetic", slot_results=[result])
    tally_run_result(aggregate)

    assert result.timings_success_count == result.timings_response_count == 1
    assert result.cookie_refresh_ok is False
    assert "COOKIE_REFRESH_FAILED" in result.warning_codes
    assert aggregate.final_status == "runtime_error"
    assert state.callbacks == {}
    state.context.close.assert_awaited_once()
    state.controller.stop.assert_awaited_once()
