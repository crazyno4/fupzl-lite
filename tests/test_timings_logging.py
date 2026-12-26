import pytest


def test_topics_timings_event_preserves_browser_and_status():
    from litefupzl.oneshot.logging import PublicRecorder
    from litefupzl.oneshot.timings import record_topics_timing_status

    recorder = PublicRecorder("output/test-timings")

    record_topics_timing_status(
        recorder,
        slot_alias="slot-001",
        browser_name="patchright-chromium",
        status_code=429,
    )

    event = recorder.timeline[-1]
    assert event.step == "topics-timings"
    assert event.status == "observed"
    assert event.browser_core == "patchright-chromium"
    assert event.url_category == "/topics/timings"
    assert event.status_code == 429
    assert event.ts


class _Response:
    def __init__(self, status: int, post_data: str | None, *, method: str = "POST"):
        self.url = "https://linux.do/topics/timings"
        self.status = status
        self.request = type("Request", (), {"post_data": post_data, "method": method})()


@pytest.mark.asyncio
async def test_topic_timings_tracker_requires_matching_http_200():
    from litefupzl.oneshot.timings import TopicTimingsTracker

    tracker = TopicTimingsTracker()
    tracker.prepare(42)
    tracker.observe_response(_Response(204, "topic_id=42&topic_time=1000"))
    tracker.observe_response(_Response(200, "topic_id=41&topic_time=1000"))

    assert await tracker.wait_for_confirmation(42, timeout_seconds=0) is False

    tracker.observe_response(_Response(200, "topic_id=42&topic_time=1000&timings%5B1%5D=1000"))

    assert await tracker.wait_for_confirmation(42, timeout_seconds=0) is True
    assert tracker.response_count == 3
    assert tracker.success_count == 2
    assert tracker.rejection_count == 0


@pytest.mark.parametrize("status", [200, 404])
def test_topic_timings_tracker_ignores_get_responses(status):
    from litefupzl.oneshot.timings import TopicTimingsTracker

    tracker = TopicTimingsTracker()
    tracker.prepare(42)

    tracker.observe_response(_Response(status, "topic_id=42", method="GET"))

    assert tracker.response_count == 0
    assert tracker.success_count == 0
    assert tracker.rejection_count == 0
    assert tracker.is_confirmed(42) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404])
async def test_topic_timings_observer_ignores_get_responses(status):
    from types import SimpleNamespace

    from litefupzl.oneshot.logging import PublicRecorder
    from litefupzl.oneshot.timings import TopicTimingsTracker, attach_topics_timing_observer

    callbacks = {}
    page = SimpleNamespace(on=lambda event, callback: callbacks.update({event: callback}))
    recorder = PublicRecorder("output/test-timings")
    tracker = TopicTimingsTracker()
    drain = attach_topics_timing_observer(page, recorder, "slot-001", "chrome", tracker=tracker)

    callbacks["response"](_Response(status, "topic_id=42", method="GET"))
    await drain()

    assert recorder.timeline == []
    assert tracker.response_count == 0
    assert tracker.success_count == 0
    assert tracker.rejection_count == 0


@pytest.mark.asyncio
async def test_timings_failure_diagnostics_classify_csrf_without_exposing_content():
    from types import SimpleNamespace

    from litefupzl.oneshot.logging import PublicRecorder
    from litefupzl.oneshot.timings import TopicTimingsTracker, attach_topics_timing_observer

    callbacks = {}
    page = SimpleNamespace(on=lambda event, callback: callbacks.update({event: callback}))
    recorder = PublicRecorder("output/test-timings")
    tracker = TopicTimingsTracker()
    drain = attach_topics_timing_observer(page, recorder, "slot-001", "camoufox", tracker=tracker)

    class Response(_Response):
        async def all_headers(self):
            return {"content-type": "text/plain", "set-cookie": "_forum_session=synthetic-private"}

        async def text(self):
            return "BAD CSRF TOKEN synthetic-private"

    async def request_headers():
        return {"X-CSRF-Token": "synthetic-csrf", "Cookie": "_t=synthetic-cookie"}

    response = Response(403, "topic_id=42")
    response.request.all_headers = request_headers
    callbacks["response"](response)
    callbacks["response"](response)
    await drain()

    details = [event for event in recorder.timeline if event.step == "topics-timings-failure"]
    assert len(details) == 1
    assert details[0].code == "CSRF_REJECTED_CSRF_HEADER_PRESENT"
    assert tracker.response_count == tracker.rejection_count == 2
    assert tracker.success_count == 0
    assert "synthetic" not in repr(recorder.timeline)


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({"cf-mitigated": "challenge"}, "redacted", "CF_CHALLENGE"),
        ({}, "You need to be logged in", "LOGIN_REQUIRED"),
        ({}, '{"error_type":"invalid_access"}', "REQUEST_REJECTED"),
    ],
)
def test_timings_rejection_reasons_use_fixed_codes(headers, body, expected):
    from litefupzl.oneshot.timings import _timings_failure_reason

    assert _timings_failure_reason(headers, body) == expected


def test_artifact_only_events_are_not_printed_to_public_log(capsys):
    from litefupzl.oneshot.logging import PublicRecorder, configure_public_logger

    recorder = PublicRecorder("output/test-artifact-only")

    with configure_public_logger():
        recorder.emit(
            "slot-001",
            "login-proof",
            "ok",
            code="SECURITY_PREFERENCES_OK",
            public=False,
        )
        recorder.emit("slot-001", "login-check", "ok")

    captured = capsys.readouterr()
    assert "login-check ok" in captured.err
    assert "login-proof" not in captured.err
    assert "SECURITY_PREFERENCES_OK" not in captured.err
    assert [event.step for event in recorder.timeline] == ["login-proof", "login-check"]
    assert recorder.timeline[0].public is False
    assert recorder.timeline[1].public is True


def test_public_logger_outputs_each_public_event_once(capsys):
    import sys

    from loguru import logger

    from litefupzl.oneshot.logging import PublicRecorder, configure_public_logger

    recorder = PublicRecorder("output/test-public-once")
    preexisting_handler = logger.add(sys.stderr, level="INFO", format="PREEXISTING {message}")

    try:
        with configure_public_logger():
            recorder.emit("system", "config", "loaded")
    finally:
        try:
            logger.remove(preexisting_handler)
        except ValueError:
            pass

    captured = capsys.readouterr()
    assert captured.err.count("system config loaded") == 1
    assert "PREEXISTING" not in captured.err


@pytest.mark.parametrize(
    ("login_ok", "read_ok", "timings_success_count", "warning_codes"),
    [
        pytest.param(False, True, 1, [], id="login-unconfirmed"),
        pytest.param(True, False, 1, ["READ_FAILED"], id="reading-failed"),
        pytest.param(True, False, 0, ["NEW_TOPIC_TARGET_UNMET"], id="no-reading-before-budget"),
        pytest.param(True, True, 0, [], id="no-timings-confirmation"),
    ],
)
@pytest.mark.parametrize("status", ["success", "warning"])
def test_run_summary_requires_authenticated_timing_confirmed_read(
    login_ok, read_ok, timings_success_count, warning_codes, status
):
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult

    slot = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at="2026-12-26T00:00:00+00:00",
        status=status,
        login_ok=login_ok,
        read_ok=read_ok,
        timings_success_count=timings_success_count,
        cookie_refresh_ok=True,
        warning_codes=warning_codes,
    )
    result = RunResult(started_at=slot.started_at, slot_results=[slot])

    tally_run_result(result)

    assert result.final_status == "runtime_error"


@pytest.mark.parametrize("cookie_refresh_ok", [False, True])
@pytest.mark.parametrize("warning_codes", [[], ["NEW_TOPIC_TARGET_UNMET"]])
def test_run_summary_accepts_confirmed_read_with_nonfatal_quota_warning(
    cookie_refresh_ok, warning_codes
):
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult, SlotStatus

    slot = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at="2026-12-26T00:00:00+00:00",
        status=SlotStatus.WARNING,
        login_ok=True,
        read_ok=True,
        timings_success_count=1,
        cookie_refresh_ok=cookie_refresh_ok,
        warning_codes=warning_codes,
    )
    result = RunResult(started_at=slot.started_at, slot_results=[slot])

    tally_run_result(result)

    assert result.final_status == "success"


@pytest.mark.parametrize(
    ("failed_status", "expected_status"),
    [
        ("runtime_error", "runtime_error"),
        ("cf_blocked", "cf_blocked"),
        ("cookie_invalid", "auth_failed"),
        ("account_blocked", "auth_failed"),
    ],
)
@pytest.mark.parametrize("failed_slot_first", [False, True])
def test_run_summary_preserves_failure_alongside_successful_slot(
    failed_status, expected_status, failed_slot_first
):
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult, SlotStatus

    successful = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at="2026-12-26T00:00:00+00:00",
        status=SlotStatus.SUCCESS,
        login_ok=True,
        read_ok=True,
        timings_success_count=1,
    )
    failed = SlotResult(
        slot_index=2,
        slot_alias="slot-002",
        started_at=successful.started_at,
        status=failed_status,
    )
    slots = [failed, successful] if failed_slot_first else [successful, failed]
    result = RunResult(started_at=successful.started_at, slot_results=slots)

    tally_run_result(result)

    assert result.final_status == expected_status
    assert result.total_slots == 2
    assert result.success_slots == 1


def test_run_summary_rejects_failed_timings_even_without_warning_code():
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult, SlotStatus

    slot = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at="2026-12-26T00:00:00+00:00",
        status=SlotStatus.SUCCESS,
        login_ok=True,
        read_ok=True,
        timings_success_count=1,
        timings_rejection_count=1,
    )
    result = RunResult(started_at=slot.started_at, slot_results=[slot])

    tally_run_result(result)

    assert result.final_status == "runtime_error"


def test_run_summary_without_slots_is_runtime_error():
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult

    result = RunResult(started_at="2026-12-26T00:00:00+00:00")

    tally_run_result(result)

    assert result.final_status == "runtime_error"


@pytest.mark.parametrize(("unresolved", "expected"), [(0, "success"), (1, "runtime_error"), (None, "runtime_error")])
def test_run_summary_distinguishes_recovered_rate_limit_from_historical_rejections(unresolved, expected):
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult, SlotStatus

    slot = SlotResult(
        slot_index=1, slot_alias="slot-001", started_at="2026-12-26T00:00:00+00:00",
        status=SlotStatus.WARNING, login_ok=True, read_ok=True, timings_success_count=1,
        timings_rejection_count=1, timings_rate_limited_count=1,
        timings_recovered_rate_limit_count=int(unresolved == 0),
        timings_unresolved_rejection_count=unresolved, warning_codes=["TIMINGS_RATE_LIMITED"],
    )
    result = RunResult(started_at=slot.started_at, slot_results=[slot])

    tally_run_result(result)

    assert result.final_status == expected


def test_run_summary_rejects_unconfirmed_request_even_without_warning_code():
    from litefupzl.oneshot.logging import tally_run_result
    from litefupzl.oneshot.models import RunResult, SlotResult, SlotStatus

    slot = SlotResult(
        slot_index=1, slot_alias="slot-001", started_at="synthetic",
        status=SlotStatus.SUCCESS, login_ok=True, read_ok=True, timings_success_count=1,
        timings_unconfirmed_count=1,
    )
    result = RunResult(started_at=slot.started_at, slot_results=[slot])

    tally_run_result(result)

    assert result.final_status == "runtime_error"
