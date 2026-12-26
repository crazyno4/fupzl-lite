import json
import sys
import threading
import time

import pytest


def _command(*lines: str, sleep_seconds: float = 0.0, exit_code: int = 0) -> list[str]:
    source = ["import time"]
    source.extend(f"print({line!r}, flush=True)" for line in lines)
    if sleep_seconds:
        source.append(f"time.sleep({sleep_seconds!r})")
    source.append(f"raise SystemExit({exit_code})")
    return [sys.executable, "-c", ";".join(source)]


@pytest.mark.parametrize("termination_delay", [0.0, 0.6])
def test_watchdog_terminates_descendants_on_timeout(tmp_path, monkeypatch, termination_delay):
    from apps.litefupzl import watchdog

    descendant_ready = tmp_path / "descendant-ready.txt"
    stop_descendant = tmp_path / "stop-descendant.txt"
    stream_closed = threading.Event()
    read_stream = watchdog._reader
    terminate_process_group = watchdog._terminate_process_group

    def observe_stream_closure(stream, events):
        read_stream(stream, events)
        stream_closed.set()

    def terminate_after_delay(process, grace_seconds):
        time.sleep(termination_delay)
        return terminate_process_group(process, grace_seconds)

    monkeypatch.setattr(watchdog, "_reader", observe_stream_closure)
    monkeypatch.setattr(watchdog, "_terminate_process_group", terminate_after_delay)
    child = [
        sys.executable,
        "-c",
        "\n".join(
            [
                "import pathlib,sys,time",
                "pathlib.Path(sys.argv[1]).write_text('ready')",
                "print('slot-001 login-prewarm started', flush=True)",
                "while not pathlib.Path(sys.argv[2]).exists():",
                "    time.sleep(0.01)",
            ]
        ),
        str(descendant_ready),
        str(stop_descendant),
    ]
    parent = [
        sys.executable,
        "-c",
        f"import subprocess,time; subprocess.Popen({child!r}); print('child-started', flush=True); time.sleep(30)",
    ]

    try:
        result = watchdog.run_watchdog(
            command=parent,
            output_dir=tmp_path,
            startup_seconds=3,
            pre_login_seconds=0.15,
            termination_grace_seconds=0.2,
            poll_seconds=0.01,
        )

        assert result == 124
        assert descendant_ready.exists()
        # The descendant inherits stdout and waits for cleanup below. EOF
        # proves it exited, regardless of how long tree termination takes.
        assert stream_closed.wait(timeout=3), "watchdog left a descendant running"
    finally:
        stop_descendant.touch()
        stream_closed.wait(timeout=3)


def test_watchdog_returns_child_exit_and_records_synced_phase(tmp_path, monkeypatch):
    from apps.litefupzl.watchdog import run_watchdog

    monkeypatch.setenv("LITEFUPZL_DURATION_MINUTES", "1")
    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-prewarm started",
            "2026-08-21T00:00:01Z | INFO | slot-001 login-check ok",
            "2026-08-21T00:00:02Z | INFO | slot-001 slot warning",
            "2026-08-21T00:00:02Z | INFO | slot-001 cookie-refresh unchanged",
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=1,
        cookie_sync_seconds=1,
        post_login_grace_seconds=1,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 0
    assert state["phase"] == "authenticated_synced"
    assert state["timed_out"] is False


def test_watchdog_allows_authenticated_read_until_final_cookie_sync(tmp_path, monkeypatch):
    from apps.litefupzl.watchdog import run_watchdog

    monkeypatch.setenv("LITEFUPZL_DURATION_MINUTES", "0.001")
    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-check ok",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=1,
        cookie_sync_seconds=0.05,
        post_login_grace_seconds=0.05,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert state["phase"] == "authenticated_unsynced"
    assert state["timeout_code"] == "COOKIE_STATE_UNCERTAIN_DRIVER_HANG"


def test_watchdog_bounds_final_cookie_sync_after_slot_completion(tmp_path, monkeypatch):
    from apps.litefupzl.watchdog import run_watchdog

    monkeypatch.setenv("LITEFUPZL_DURATION_MINUTES", "1")
    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-check ok",
            "2026-08-21T00:00:01Z | INFO | slot-001 slot warning",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=1,
        cookie_sync_seconds=0.15,
        post_login_grace_seconds=1,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert state["phase"] == "slot_complete"
    assert state["timeout_code"] == "COOKIE_STATE_UNCERTAIN_DRIVER_HANG"


def test_watchdog_hard_kills_pre_auth_driver_hang(tmp_path):
    from apps.litefupzl.watchdog import run_watchdog

    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-prewarm started",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=0.15,
        cookie_sync_seconds=1,
        post_login_grace_seconds=1,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert state["timeout_code"] == "BROWSER_DRIVER_HANG_PRE_AUTH"
    assert state["child_terminated"] is True


def test_watchdog_marks_cookie_state_uncertain_after_injection_hang(tmp_path):
    from apps.litefupzl.watchdog import run_watchdog

    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-cookie-injection started",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=0.15,
        cookie_sync_seconds=1,
        post_login_grace_seconds=1,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert state["timeout_code"] == "COOKIE_STATE_UNCERTAIN_DRIVER_HANG"
    assert state["phase"] == "cookie_injection_started"


def test_watchdog_bounds_cleanup_after_driver_crash(tmp_path):
    from apps.litefupzl.watchdog import run_watchdog

    result = run_watchdog(
        command=_command(
            "2026-08-21T00:00:00Z | INFO | slot-001 login-auth-navigation started",
            "2026-08-21T00:00:01Z | ERROR | slot-001 browser-driver crashed BROWSER_DRIVER_CRASH",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=1,
        pre_login_seconds=1,
        cookie_sync_seconds=1,
        driver_cleanup_seconds=0.15,
        post_login_grace_seconds=1,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert state["phase"] == "driver_crashed_cleanup"
    assert state["timeout_code"] == "COOKIE_STATE_UNCERTAIN_DRIVER_HANG"


@pytest.mark.parametrize("phase", ["started", "finished"])
def test_watchdog_has_independent_hard_limit_before_cookie_injection(tmp_path, phase):
    from apps.litefupzl.watchdog import run_watchdog

    started = time.monotonic()
    result = run_watchdog(
        command=_command(
            f"2026-08-21T00:00:00Z | INFO | slot-001 login-prewarm {phase}",
            sleep_seconds=30,
        ),
        output_dir=tmp_path,
        startup_seconds=3,
        pre_login_seconds=30,
        prewarm_seconds=0.15,
        termination_grace_seconds=0.1,
        poll_seconds=0.01,
    )

    state = json.loads((tmp_path / "watchdog_state.json").read_text())
    assert result == 124
    assert time.monotonic() - started < 3
    assert state["cookie_injection_started"] is False
    assert state["timeout_code"] == "BROWSER_DRIVER_HANG_PRE_AUTH"
