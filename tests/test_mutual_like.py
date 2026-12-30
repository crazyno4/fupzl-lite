from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from litefupzl.discourse.http_bypass import PostActionResult


def test_cancelled_candidate_collection_stops_before_next_page_and_action_filter(monkeypatch):
    from threading import Event

    from litefupzl.actions import mutual_like

    stop_event = Event()
    requested = []
    now = datetime(2026, 5, 28, tzinfo=timezone.utc)

    def fetch(*args, action_filter, offset, **kwargs):
        requested.append((action_filter, offset))
        stop_event.set()
        return [
            {"post_id": index, "topic_id": 42, "created_at": now.isoformat()}
            for index in range(mutual_like._PAGE_SIZE)
        ]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    result = mutual_like.run_mutual_like_pass(
        [], "https://linux.do", ["redacted"], actor_username="reader", slot_alias="slot-001",
        now=now, stop_event=stop_event,
    )

    assert requested == [(mutual_like.USER_ACTION_FILTER_REPLIES, 0)]
    assert result.liked_count == 0
    assert result.stopped is True
    assert result.artifacts[-1]["skip_reason"] == "cancelled"


def test_candidate_collection_already_cancelled_sends_no_request(monkeypatch):
    from threading import Event
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like

    stop_event = Event()
    stop_event.set()
    fetch = Mock()
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)

    assert mutual_like.collect_candidates_for_target(
        [], "https://linux.do", "redacted", target_alias="target-001", stop_event=stop_event,
    ) == []
    fetch.assert_not_called()


def test_quota_math_per_slot():
    from litefupzl.actions.mutual_like import per_target_quota

    assert per_target_quota([]) == 0
    assert per_target_quota(["alice"]) == 25
    assert per_target_quota(["alice", "bob", "carol"]) == 8
    assert per_target_quota([f"user{i}" for i in range(26)]) == 0


def test_candidate_collection_merges_replies_and_topics_oldest_first(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    observed = []

    def fake_fetch(cookies, base_url, username, *, action_filter, offset, user_agent=None):
        observed.append((username, action_filter, offset, user_agent))
        if action_filter == mutual_like.USER_ACTION_FILTER_REPLIES:
            return [
                {
                    "post_id": 20,
                    "topic_id": 200,
                    "slug": "reply-topic",
                    "created_at": (now - timedelta(days=2)).isoformat(),
                },
                {
                    "post_id": 99,
                    "topic_id": 999,
                    "slug": "old-topic",
                    "created_at": (now - timedelta(days=31)).isoformat(),
                },
            ]
        if action_filter == mutual_like.USER_ACTION_FILTER_TOPICS:
            return [
                {
                    "post_id": 10,
                    "topic_id": 100,
                    "slug": "first-topic",
                    "created_at": (now - timedelta(days=5)).isoformat(),
                },
                {
                    "post_id": 20,
                    "topic_id": 200,
                    "slug": "reply-topic",
                    "created_at": (now - timedelta(days=2)).isoformat(),
                },
            ]
        raise AssertionError(action_filter)

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fake_fetch)

    candidates = mutual_like.collect_candidates_for_target(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        "alice",
        target_alias="target-001",
        now=now,
        user_agent="test-agent",
    )

    assert observed == [
        ("alice", mutual_like.USER_ACTION_FILTER_REPLIES, 0, "test-agent"),
        ("alice", mutual_like.USER_ACTION_FILTER_TOPICS, 0, "test-agent"),
    ]
    assert [(candidate.kind, candidate.post_id) for candidate in candidates] == [
        ("topic", 10),
        ("reply", 20),
    ]


def test_like_pass_skips_already_liked_and_likes_likeable_candidates(monkeypatch, tmp_path):
    from litefupzl.actions import mutual_like
    from litefupzl.oneshot.logging import PublicRecorder

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    candidates = [
        mutual_like.MutualLikeCandidate(
            target_alias="target-001",
            candidate_alias="candidate-0001",
            kind="reply",
            created_at=now,
            post_id=1,
            topic_id=11,
            topic_slug="one",
        ),
        mutual_like.MutualLikeCandidate(
            target_alias="target-001",
            candidate_alias="candidate-0002",
            kind="reply",
            created_at=now,
            post_id=2,
            topic_id=22,
            topic_slug="two",
        ),
    ]

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", lambda *args, **kwargs: iter([candidates]))
    states = {
        1: mutual_like.PostLikeState(already_liked=True, likeable=False, status_code=200),
        2: mutual_like.PostLikeState(already_liked=False, likeable=True, status_code=200),
    }
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", lambda *args, post_id, **kwargs: states[post_id])

    liked_posts = []

    def fake_like(*args, post_id, **kwargs):
        liked_posts.append(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", fake_like)

    recorder = PublicRecorder(tmp_path)
    result = mutual_like.run_mutual_like_pass(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        ["alice"],
        actor_username="reader",
        recorder=recorder,
        slot_alias="slot-001",
        user_agent="test-agent",
        now=now,
    )

    assert result.enabled is True
    assert result.liked_count == 1
    assert liked_posts == [2]
    assert result.artifacts[0]["skip_reason"] == "already_liked"
    assert result.artifacts[1]["phase"] == "post_actions"


def test_like_pass_stops_on_rate_limit_without_raising(monkeypatch, tmp_path):
    from litefupzl.actions import mutual_like
    from litefupzl.oneshot.logging import PublicRecorder

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    candidates = [
        mutual_like.MutualLikeCandidate(
            target_alias="target-001",
            candidate_alias="candidate-0001",
            kind="reply",
            created_at=now,
            post_id=1,
            topic_id=11,
            topic_slug="one",
        ),
        mutual_like.MutualLikeCandidate(
            target_alias="target-001",
            candidate_alias="candidate-0002",
            kind="reply",
            created_at=now,
            post_id=2,
            topic_id=22,
            topic_slug="two",
        ),
    ]

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", lambda *args, **kwargs: iter([candidates]))
    monkeypatch.setattr(
        mutual_like,
        "get_post_like_state_via_http",
        lambda *args, **kwargs: mutual_like.PostLikeState(already_liked=False, likeable=True, status_code=200),
    )
    monkeypatch.setattr(
        mutual_like,
        "like_post_via_post_actions",
        lambda *args, **kwargs: PostActionResult(ok=False, already_acted=False, status_code=429, detail="rate limit"),
    )

    recorder = PublicRecorder(tmp_path)
    result = mutual_like.run_mutual_like_pass(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        ["alice"],
        actor_username="reader",
        recorder=recorder,
        slot_alias="slot-001",
        user_agent="test-agent",
        now=now,
    )

    assert result.liked_count == 0
    assert result.stopped is True
    assert result.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
    assert len(result.artifacts) == 1
    assert result.artifacts[0]["rate_limited"] is True


def test_like_pass_stops_when_candidate_fetch_is_rate_limited(monkeypatch, tmp_path):
    from litefupzl.actions import mutual_like
    from litefupzl.oneshot.logging import PublicRecorder

    def fake_collect(*args, **kwargs):
        raise RuntimeError("HTTP 429 for redacted")
        yield []

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", fake_collect)

    recorder = PublicRecorder(tmp_path)
    result = mutual_like.run_mutual_like_pass(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        ["alice"],
        actor_username="reader",
        recorder=recorder,
        slot_alias="slot-001",
        user_agent="test-agent",
    )

    assert result.stopped is True
    assert result.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
    assert result.artifacts == [
        {
            "ts": result.artifacts[0]["ts"],
            "slot": "slot-001",
            "target_alias": "target-001",
            "candidate_alias": None,
            "kind": None,
            "phase": "user_actions",
            "status_code": 429,
            "skip_reason": "rate_limited",
            "already_liked": False,
            "rate_limited": True,
            "stopped": True,
        }
    ]


def test_like_pass_stops_when_candidate_fetch_hits_challenge(monkeypatch, tmp_path):
    from litefupzl.actions import mutual_like
    from litefupzl.oneshot.logging import PublicRecorder

    def fake_collect(*args, **kwargs):
        raise RuntimeError("Cloudflare challenge detected")
        yield []

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", fake_collect)

    recorder = PublicRecorder(tmp_path)
    result = mutual_like.run_mutual_like_pass(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        ["alice"],
        actor_username="reader",
        recorder=recorder,
        slot_alias="slot-001",
        user_agent="test-agent",
    )

    assert result.stopped is True
    assert result.warning_code == "MUTUAL_LIKE_WARNING"
    assert result.artifacts[0]["phase"] == "user_actions"
    assert result.artifacts[0]["skip_reason"] == "challenge"


def test_public_logs_and_artifacts_do_not_include_sensitive_targets(monkeypatch, tmp_path, capsys):
    from litefupzl.actions import mutual_like
    from litefupzl.oneshot.logging import PublicRecorder, configure_public_logger

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    candidate = mutual_like.MutualLikeCandidate(
        target_alias="target-001",
        candidate_alias="candidate-0001",
        kind="topic",
        created_at=now,
        post_id=123456,
        topic_id=654321,
        topic_slug="sensitive-title",
    )

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", lambda *args, **kwargs: iter([[candidate]]))
    monkeypatch.setattr(
        mutual_like,
        "get_post_like_state_via_http",
        lambda *args, **kwargs: mutual_like.PostLikeState(already_liked=False, likeable=True, status_code=200),
    )
    monkeypatch.setattr(
        mutual_like,
        "like_post_via_post_actions",
        lambda *args, **kwargs: PostActionResult(ok=True, already_acted=False, status_code=200),
    )

    recorder = PublicRecorder(tmp_path)
    with configure_public_logger():
        result = mutual_like.run_mutual_like_pass(
            [{"name": "_t", "value": "redacted"}],
            "https://linux.do",
            ["sensitive_user"],
            actor_username="reader",
            recorder=recorder,
            slot_alias="slot-001",
            user_agent="test-agent",
            now=now,
        )

    output = capsys.readouterr().err
    artifact_text = "\n".join(str(item) for item in result.artifacts)
    combined = output + artifact_text
    assert result.liked_count == 1
    assert "sensitive_user" not in combined
    assert "123456" not in combined
    assert "654321" not in combined
    assert "sensitive-title" not in combined
    assert "target-001" in artifact_text
    assert "candidate-0001" in artifact_text


def test_mutual_like_artifact_file_contains_only_redacted_aliases(tmp_path):
    from litefupzl.oneshot.logging import PublicRecorder
    from litefupzl.oneshot.models import RunResult, utc_now_iso

    recorder = PublicRecorder(tmp_path)
    recorder.record_mutual_like_artifact(
        {
            "slot": "slot-001",
            "target_alias": "target-001",
            "candidate_alias": "candidate-0001",
            "phase": "post_actions",
            "status_code": 200,
            "skip_reason": None,
            "already_liked": False,
            "rate_limited": False,
            "username": "sensitive_user",
            "post_id": 123456,
            "topic_id": 654321,
            "title": "sensitive-title",
        }
    )

    recorder.write_artifacts(RunResult(started_at=utc_now_iso()))

    artifact_text = (tmp_path / "mutual_like_artifacts.jsonl").read_text(encoding="utf-8")
    assert "target-001" in artifact_text
    assert "candidate-0001" in artifact_text
    assert "sensitive_user" not in artifact_text
    assert "123456" not in artifact_text
    assert "654321" not in artifact_text
    assert "sensitive-title" not in artifact_text


def test_candidate_prefetch_and_like_execution_are_separate(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    candidate = mutual_like.MutualLikeCandidate(
        target_alias="target-001",
        candidate_alias="candidate-0001",
        kind="reply",
        created_at=now,
        post_id=10,
        topic_id=20,
        topic_slug="topic",
    )
    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", lambda *args, **kwargs: iter([[candidate]]))
    monkeypatch.setattr(
        mutual_like,
        "get_post_like_state_via_http",
        lambda *args, **kwargs: mutual_like.PostLikeState(
            already_liked=False,
            likeable=True,
            status_code=200,
            resolved_post_id=10,
        ),
    )
    liked_posts = []
    monkeypatch.setattr(
        mutual_like,
        "like_post_via_post_actions",
        lambda *args, post_id, **kwargs: (
            liked_posts.append(post_id)
            or PostActionResult(ok=True, already_acted=False, status_code=200)
        ),
    )

    preparation = mutual_like.prepare_mutual_like_candidates(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        ["alice"],
        actor_username="reader",
        slot_alias="slot-001",
        now=now,
    )

    assert liked_posts == []
    assert len(preparation.prepared_candidates) == 1
    assert preparation.artifacts[0]["phase"] == "topic_detail"

    result = mutual_like.execute_prepared_mutual_likes(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        preparation,
        actor_username="reader",
        slot_alias="slot-001",
    )

    assert liked_posts == [10]
    assert result.liked_count == 1
    assert result.artifacts[0]["phase"] == "post_actions"


def test_candidate_prefetch_honors_deadline_and_does_not_start_likes(monkeypatch):
    from litefupzl.actions import mutual_like

    from threading import Event

    stop_event = Event()
    observed = []

    def fetch(*args, **kwargs):
        observed.append(kwargs["action_filter"])
        stop_event.set()
        return [{"post_id": 1, "topic_id": 2, "created_at": "2026-05-28T00:00:00Z"}]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [],
        "https://linux.do",
        ["alice", "bob"],
        actor_username="reader",
        slot_alias="slot-001",
        stop_event=stop_event,
    )

    assert observed == [mutual_like.USER_ACTION_FILTER_REPLIES]
    assert preparation.prepared_candidates == []


def test_reply_beyond_initial_topic_window_uses_exact_authenticated_post(monkeypatch):
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    cookies = [{"name": "_t", "value": "synthetic"}]
    http_session = object()
    calls = []

    def fetch(received_cookies, url, **kwargs):
        calls.append((received_cookies, url, kwargs))
        return {
            "id": 26708297,
            "topic_id": 3448961,
            "post_number": 45,
            "username": "Alice",
            "actions_summary": [{"id": 2, "can_act": True, "acted": False}],
        }

    topic_detail = Mock()
    gate = Mock(return_value=True)
    monkeypatch.setattr(http_bypass, "fetch_json", fetch)
    monkeypatch.setattr(mutual_like, "get_topic_detail_via_http", topic_detail)
    state = mutual_like.get_post_like_state_via_http(
        cookies,
        "https://forum.example",
        topic_id=3448961,
        topic_slug="topic",
        post_id=26708297,
        kind="reply",
        expected_username="alice",
        actor_username="reader",
        user_agent="test-agent",
        http_session=http_session,
        request_gate=gate,
    )

    assert state.likeable is True
    assert state.already_liked is False
    assert state.resolved_post_id == 26708297
    assert calls == [(cookies, "https://forum.example/posts/26708297.json", {
        "referer": "https://forum.example",
        "user_agent": "test-agent",
        "http_session": http_session,
    })]
    gate.assert_called_once_with()
    topic_detail.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"id": 102},
    {"id": None},
    {"id": True},
    {"topic_id": 999},
    {"topic_id": None},
    {"username": "someone-else"},
    {"username": "reader"},
    {"username": None},
    {"post_number": 1},
    {"post_number": None},
    {"post_number": 2.5},
    {"actions_summary": None},
    {"actions_summary": {}},
    {"actions_summary": [None, "invalid"]},
    {"actions_summary": [{"id": 3, "can_act": True}]},
    {"actions_summary": [{"id": 2, "can_act": True}, {"id": 2, "acted": True}]},
])
def test_post_state_rejects_wrong_or_incomplete_identity_and_actions(monkeypatch, changes):
    from litefupzl.actions import mutual_like

    post = {
        "id": 101,
        "topic_id": 111,
        "post_number": 7,
        "username": "alice",
        "actions_summary": [{"id": 2, "can_act": True}],
    }
    post.update(changes)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", lambda *args, **kwargs: post)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=101,
        kind="reply", expected_username="alice", actor_username="reader",
    )

    assert state.likeable is False
    assert state.resolved_post_id is None


@pytest.mark.parametrize("payload", [None, [], "invalid", {"post": {"id": 101}}])
def test_post_state_handles_unsupported_exact_post_payloads(monkeypatch, payload):
    from litefupzl.actions import mutual_like

    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", lambda *args, **kwargs: payload)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=101,
        kind="reply", expected_username="alice",
    )

    assert state.likeable is False
    assert state.resolved_post_id is None


@pytest.mark.parametrize(("action", "already_liked", "likeable"), [
    ({"id": 2, "can_act": True}, False, True),
    ({"id": 2, "can_act": True, "acted": False}, False, True),
    ({"id": 2, "can_act": True, "acted": True}, True, False),
    ({"id": 2, "acted": True}, True, False),
    ({"id": 2, "can_act": False}, False, False),
    ({"id": 2, "can_act": "true"}, False, False),
    ({"id": 2, "can_act": True, "acted": "false"}, False, False),
    ({"id": 2, "can_act": True, "acted": None}, False, False),
])
def test_post_state_uses_boolean_action_flags(monkeypatch, action, already_liked, likeable):
    from litefupzl.actions import mutual_like

    post = {
        "id": 101, "topic_id": 111, "post_number": 7, "username": "alice",
        "actions_summary": [action],
    }
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", lambda *args, **kwargs: post)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=101,
        kind="reply", expected_username="alice",
    )

    assert state.already_liked is already_liked
    assert state.likeable is likeable


def test_topic_without_post_id_finds_verified_first_post_in_unsorted_stream(monkeypatch):
    from litefupzl.actions import mutual_like

    data = {
        "id": 111,
        "post_stream": {"posts": [
            None,
            {"id": 102, "post_number": 7},
            {
                "id": 101, "topic_id": 111, "post_number": 1, "username": "alice",
                "actions_summary": [{"id": 2, "can_act": True}],
            },
        ]},
    }
    monkeypatch.setattr(mutual_like, "get_topic_detail_via_http", lambda *args, **kwargs: data)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=None,
        kind="topic", expected_username="alice",
    )

    assert state.likeable is True
    assert state.resolved_post_id == 101
    assert mutual_like._find_target_post(data["post_stream"]["posts"], post_id=202, kind="topic") is None


@pytest.mark.parametrize("payload", [
    None, [], {}, {"id": 999}, {"id": 111, "post_stream": None},
    {"id": 111, "post_stream": []}, {"id": 111, "post_stream": {"posts": None}},
    {"id": 111, "post_stream": {"posts": [None, "invalid", {"id": 101, "post_number": 7}]}},
])
def test_topic_without_post_id_rejects_incomplete_streams(monkeypatch, payload):
    from litefupzl.actions import mutual_like

    monkeypatch.setattr(mutual_like, "get_topic_detail_via_http", lambda *args, **kwargs: payload)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=None,
        kind="topic", expected_username="alice",
    )

    assert state.likeable is False
    assert state.resolved_post_id is None


def test_topic_with_explicit_id_never_falls_back_to_another_post(monkeypatch):
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like

    topic_detail = Mock()
    monkeypatch.setattr(mutual_like, "get_topic_detail_via_http", topic_detail)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", lambda *args, **kwargs: {
        "id": 101, "topic_id": 111, "post_number": 1, "username": "alice",
        "actions_summary": [{"id": 2, "can_act": True}],
    })
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=202,
        kind="topic", expected_username="alice",
    )

    assert state.likeable is False
    assert state.resolved_post_id is None
    topic_detail.assert_not_called()


@pytest.mark.parametrize(("post_id", "kind"), [(101, "reply"), (None, "topic")])
@pytest.mark.parametrize(("error", "status_code", "challenge_blocked"), [
    ("HTTP 403 for sensitive-url", 403, False),
    ("HTTP 429 for sensitive-url", 429, False),
    ("Cloudflare challenge detected", 0, True),
])
def test_post_state_propagates_blocking_fetches(monkeypatch, post_id, kind, error, status_code, challenge_blocked):
    from litefupzl.actions import mutual_like

    def fetch(*args, **kwargs):
        raise RuntimeError(error)

    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch)
    monkeypatch.setattr(mutual_like, "get_topic_detail_via_http", fetch)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=post_id,
        kind=kind, expected_username="alice",
    )

    assert state.likeable is False
    assert state.status_code == status_code
    assert state.rate_limited is (status_code == 429)
    assert state.challenge_blocked is challenge_blocked


def test_post_detail_does_not_request_after_gate_cancellation(monkeypatch):
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like

    fetch = Mock()
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch)
    state = mutual_like.get_post_like_state_via_http(
        [], "https://forum.example", topic_id=111, topic_slug="topic", post_id=101,
        kind="reply", request_gate=lambda: False,
    )

    assert state.likeable is False
    assert state.status_code == 0
    fetch.assert_not_called()


def test_preparation_scans_past_already_liked_prefix_in_both_feeds(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    fetched = []
    inspected = []
    liked = []
    pending = {131, 1031}

    def fetch(*args, action_filter, offset, **kwargs):
        fetched.append((action_filter, offset))
        first_id = 100 if action_filter == mutual_like.USER_ACTION_FILTER_REPLIES else 1000
        return [
            {
                "post_id": first_id + index,
                "topic_id": first_id + index,
                "created_at": (now - timedelta(minutes=index)).isoformat(),
            }
            for index in range(offset + 1, min(offset + 31, 32))
        ]

    def state(*args, post_id, expected_username, **kwargs):
        inspected.append((post_id, expected_username))
        return mutual_like.PostLikeState(
            already_liked=post_id not in pending, likeable=post_id in pending,
            status_code=200, resolved_post_id=post_id,
        )

    def like(*args, post_id, **kwargs):
        liked.append(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", state)
    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", like)
    result = mutual_like.run_mutual_like_pass(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now,
    )

    assert fetched == [("5", 0), ("4", 0), ("5", 30), ("4", 30)]
    assert len(inspected) == 62
    assert all(username == "alice" for _, username in inspected)
    assert set(liked) == pending
    assert result.liked_count == 2
    assert sum(artifact["skip_reason"] == "already_liked" for artifact in result.artifacts) == 60


def test_candidate_limit_gives_replies_and_topics_equal_opportunity(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    fetched = []

    def fetch(*args, action_filter, offset, **kwargs):
        fetched.append((action_filter, offset))
        first_id = 100 if action_filter == "5" else 1000
        return [
            {"post_id": first_id + index, "topic_id": first_id + index, "created_at": now.isoformat()}
            for index in range(30)
        ]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    candidates = mutual_like.collect_candidates_for_target(
        [], "https://forum.example", "alice", target_alias="target-001",
        now=now, max_candidates=4,
    )

    assert fetched == [("5", 0), ("4", 0)]
    assert [candidate.kind for candidate in candidates] == ["reply", "topic", "reply", "topic"]
    assert len({candidate.candidate_alias for candidate in candidates}) == 4


def test_preparation_round_robins_targets_before_prolific_history(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    observed = []

    def fetch(cookies, base_url, username, *, action_filter, offset, **kwargs):
        observed.append(("feed", username, action_filter, offset))
        if action_filter == "4":
            return []
        if username == "bob":
            return [{"post_id": 201, "topic_id": 201, "created_at": now.isoformat()}]
        if offset:
            return []
        return [
            {"post_id": index, "topic_id": index, "created_at": now.isoformat()}
            for index in range(1, 31)
        ]

    def state(*args, post_id, expected_username, **kwargs):
        observed.append(("detail", expected_username, post_id))
        return mutual_like.PostLikeState(
            already_liked=expected_username == "alice", likeable=expected_username == "bob",
            status_code=200, resolved_post_id=post_id,
        )

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", state)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice", "bob"], actor_username="reader",
        slot_alias="slot-001", now=now,
    )

    assert [event[1] for event in observed if event[0] == "detail"][:3] == ["alice", "bob", "alice"]
    assert [item.candidate.post_id for item in preparation.prepared_candidates] == [201]
    assert observed.index(("detail", "bob", 201)) < observed.index(("feed", "alice", "5", 30))


@pytest.mark.parametrize("boundary", ["lookback", "page_limit"])
def test_candidate_pagination_respects_each_feed_bound(monkeypatch, boundary):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    requested = []

    def fetch(*args, action_filter, offset, **kwargs):
        requested.append((action_filter, offset))
        age = 31 if boundary == "lookback" else 1
        first_id = (10000 if action_filter == "4" else 1) + offset
        return [
            {
                "post_id": first_id + index, "topic_id": first_id + index,
                "created_at": (now - timedelta(days=age)).isoformat(),
            }
            for index in range(30)
        ]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    candidates = mutual_like.collect_candidates_for_target(
        [], "https://forum.example", "alice", target_alias="target-001", now=now,
    )

    expected_pages = 1 if boundary == "lookback" else 20
    assert requested == [(action_filter, page * 30) for page in range(expected_pages) for action_filter in ("5", "4")]
    assert len(candidates) == (0 if boundary == "lookback" else 1200)


def test_candidate_collection_rejects_malformed_actions_and_deduplicates_topics(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)

    def fetch(*args, action_filter, **kwargs):
        if action_filter == "5":
            return [
                None, "invalid", {},
                {"post_id": 1, "topic_id": 1, "created_at": "invalid"},
                {"post_id": 1, "topic_id": 1, "created_at": (now + timedelta(days=1)).isoformat()},
                {"post_id": None, "topic_id": 1, "created_at": now.isoformat()},
                {"post_id": 0, "topic_id": 1, "created_at": now.isoformat()},
                {"post_id": True, "topic_id": 1, "created_at": now.isoformat()},
                {"post_id": 10, "topic_id": 20, "created_at": now.isoformat()},
                {"post_id": 10, "topic_id": 20, "created_at": now.isoformat()},
            ]
        return [
            {"topic_id": 30, "created_at": now.isoformat()},
            {"post_id": 300, "topic_id": 30, "created_at": now.isoformat()},
            {"post_id": 0, "topic_id": 40, "created_at": now.isoformat()},
        ]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    candidates = mutual_like.collect_candidates_for_target(
        [], "https://forum.example", "alice", target_alias="target-001", now=now,
    )

    assert [(candidate.kind, candidate.post_id, candidate.topic_id) for candidate in candidates] == [
        ("reply", 10, 20), ("topic", None, 30),
    ]


def test_preparation_stops_immediately_when_exact_post_is_rate_limited(monkeypatch):
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    requests = []

    def fetch_actions(cookies, base_url, username, *, action_filter, **kwargs):
        requests.append(("feed", username, action_filter))
        if action_filter == "4":
            return []
        return [{"post_id": 101, "topic_id": 111, "created_at": now.isoformat()}]

    def fetch_post(*args, **kwargs):
        requests.append(("post",))
        raise RuntimeError("HTTP 429 for sensitive-url")

    like = Mock()
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch_actions)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch_post)
    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", like)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice", "bob"], actor_username="reader",
        slot_alias="slot-001", now=now,
    )

    assert preparation.stopped is True
    assert preparation.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
    assert requests == [("feed", "alice", "5"), ("feed", "alice", "4"), ("post",)]
    assert preparation.artifacts[0]["skip_reason"] == "rate_limited"
    assert "sensitive" not in str(preparation.artifacts)
    like.assert_not_called()


def test_exhausted_typed_feed_rate_limit_preserves_prepared_queue(monkeypatch):
    from types import SimpleNamespace

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []

    def request(_session, _method, url, **_kwargs):
        requests.append(url)
        if "/posts/101.json" in url:
            return SimpleNamespace(
                status_code=200, headers={}, text="", json=lambda: {
                    "id": 101, "topic_id": 111, "post_number": 45,
                    "username": "alice", "actions_summary": [{"id": 2, "can_act": True}],
                },
            )
        return SimpleNamespace(
            status_code=429,
            headers={"Retry-After": "0", "Content-Type": "application/json"},
            text="{}", json=lambda: {"error_type": "rate_limit"},
        )

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", lambda *_args: None)
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", lambda *args, **kwargs: [
        {"post_id": 101, "topic_id": 111, "created_at": now.isoformat()},
        {"post_id": 102, "topic_id": 111, "created_at": now.isoformat()},
    ] if kwargs["action_filter"] == "5" else [])

    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now, deadline=200,
        http_session=SimpleNamespace(headers={}), on_rate_limit=lambda _delay: True,
    )

    assert [item.candidate.post_id for item in preparation.prepared_candidates] == [101]
    assert preparation.stopped is False
    assert preparation.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
    assert preparation.artifacts[-1]["stopped"] is False


def test_preparation_paces_feed_and_exact_post_requests(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def fetch_actions(*args, action_filter, **kwargs):
        requests.append(("feed", clock[0]))
        if action_filter == "4":
            return []
        return [
            {"post_id": index, "topic_id": 111, "created_at": now.isoformat()}
            for index in (101, 102)
        ]

    def fetch_post(cookies, base_url, post_id, **kwargs):
        requests.append(("post", clock[0]))
        return {
            "id": post_id, "topic_id": 111, "post_number": 7, "username": "alice",
            "actions_summary": [{"id": 2, "can_act": True}],
        }

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", sleep)
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch_actions)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch_post)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now, request_interval_seconds=2,
    )

    assert requests == [("feed", 100.0), ("feed", 102.0), ("post", 104.0), ("post", 106.0)]
    assert waits == [2, 2, 2]
    assert len(preparation.prepared_candidates) == 2
    assert preparation.warning_code is None


def test_deadline_bounds_waits_and_executes_partial_preparation_with_warning(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []
    waits = []
    liked = []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def fetch_actions(*args, action_filter, **kwargs):
        requests.append(("feed", clock[0]))
        if action_filter == "4":
            return []
        return [
            {"post_id": index, "topic_id": 111, "created_at": now.isoformat()}
            for index in (101, 102)
        ]

    def fetch_post(cookies, base_url, post_id, **kwargs):
        requests.append(("post", clock[0]))
        return {
            "id": post_id, "topic_id": 111, "post_number": 7, "username": "alice",
            "actions_summary": [{"id": 2, "can_act": True}],
        }

    def like(*args, post_id, **kwargs):
        liked.append(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", sleep)
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch_actions)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch_post)
    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", like)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now, request_interval_seconds=2, deadline=105,
    )
    result = mutual_like.execute_prepared_mutual_likes(
        [], "https://forum.example", preparation, actor_username="reader", slot_alias="slot-001",
    )

    assert requests == [("feed", 100.0), ("feed", 102.0), ("post", 104.0)]
    assert waits == [2, 2, 1]
    assert clock[0] == 105
    assert result.warning_code == "MUTUAL_LIKE_WARNING"
    assert result.stopped is False
    assert result.artifacts[-1]["phase"] == "candidate_scan"
    assert result.artifacts[-1]["skip_reason"] == "deadline"
    assert liked == [101]
    assert result.liked_count == 1


def test_deadline_before_preparation_is_recorded_as_incomplete(monkeypatch):
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like

    fetch = Mock()
    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", deadline=100,
    )

    assert preparation.warning_code == "MUTUAL_LIKE_WARNING"
    assert preparation.prepared_candidates == []
    assert preparation.artifacts[-1]["skip_reason"] == "deadline"
    fetch.assert_not_called()


def test_cancellation_during_detail_stops_all_remaining_requests(monkeypatch):
    from threading import Event

    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    stop_event = Event()
    requests = []

    def fetch_actions(cookies, base_url, username, *, action_filter, **kwargs):
        requests.append(("feed", username, action_filter))
        if action_filter == "4":
            return []
        return [
            {"post_id": index, "topic_id": 111, "created_at": now.isoformat()}
            for index in (101, 102)
        ]

    def fetch_post(cookies, base_url, post_id, **kwargs):
        requests.append(("post", post_id))
        stop_event.set()
        return {
            "id": post_id, "topic_id": 111, "post_number": 7, "username": "alice",
            "actions_summary": [{"id": 2, "can_act": True}],
        }

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch_actions)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch_post)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice", "bob"], actor_username="reader",
        slot_alias="slot-001", now=now, stop_event=stop_event,
    )

    assert requests == [("feed", "alice", "5"), ("feed", "alice", "4"), ("post", 101)]
    assert preparation.warning_code == "MUTUAL_LIKE_WARNING"
    assert preparation.artifacts[-1]["skip_reason"] == "cancelled"
    assert preparation.stopped is True


def test_exhausted_scan_limit_warns_without_blocking_partial_queue(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    candidate = mutual_like.MutualLikeCandidate(
        "target-001", "candidate-0001", "reply", now, 101, 111, "topic",
    )
    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", lambda *args, **kwargs: iter([[candidate, candidate]]))
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", lambda *args, **kwargs: mutual_like.PostLikeState(
        already_liked=False, likeable=True, status_code=200, resolved_post_id=101,
    ))
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now, max_candidates_per_target=1,
    )

    assert len(preparation.prepared_candidates) == 1
    assert preparation.stopped is False
    assert preparation.warning_code == "MUTUAL_LIKE_WARNING"
    assert preparation.artifacts[-1]["skip_reason"] == "candidate_limit"


def test_exhausted_feed_page_limit_warns_without_claiming_no_eligible_posts(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    monkeypatch.setattr(mutual_like, "_MAX_USER_ACTION_PAGES", 1)

    def fetch(*args, action_filter, **kwargs):
        first_id = 100 if action_filter == "5" else 1000
        return [
            {"post_id": first_id + index, "topic_id": first_id + index, "created_at": now.isoformat()}
            for index in range(30)
        ]

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch)
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", lambda *args, **kwargs: mutual_like.PostLikeState(
        already_liked=True, likeable=False, status_code=200,
    ))
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader",
        slot_alias="slot-001", now=now,
    )

    assert preparation.prepared_candidates == []
    assert preparation.warning_code == "MUTUAL_LIKE_WARNING"
    assert preparation.artifacts[-1]["skip_reason"] == "page_limit"


@pytest.mark.parametrize("target_count", [1, 3])
def test_preparation_and_execution_preserve_per_target_and_total_quota(monkeypatch, target_count):
    from collections import Counter

    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    liked = []

    def pages(cookies, base_url, username, *, target_alias, **kwargs):
        first_id = int(username.removeprefix("target")) * 100
        yield [
            mutual_like.MutualLikeCandidate(target_alias, f"candidate-{index:04d}", "reply", now, first_id + index, 111, "topic")
            for index in range(1, 31)
        ]

    monkeypatch.setattr(mutual_like, "_iter_candidate_pages_for_target", pages)
    monkeypatch.setattr(mutual_like, "get_post_like_state_via_http", lambda *args, **kwargs: mutual_like.PostLikeState(
        already_liked=False, likeable=True, status_code=200,
    ))

    def like(*args, post_id, **kwargs):
        liked.append(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", like)
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", [f"target{index}" for index in range(1, target_count + 1)],
        actor_username="reader", slot_alias="slot-001", now=now,
    )
    result = mutual_like.execute_prepared_mutual_likes(
        [], "https://forum.example", preparation, actor_username="reader", slot_alias="slot-001",
    )

    quota = 25 // target_count
    assert Counter(item.candidate.target_alias for item in preparation.prepared_candidates) == {
        f"target-{index:03d}": quota for index in range(1, target_count + 1)
    }
    assert len(liked) == result.liked_count == quota * target_count
    assert result.liked_count <= 25
    assert preparation.warning_code is None


def test_repeated_pass_reads_persisted_acted_state_and_sends_no_duplicate_like(monkeypatch):
    from litefupzl.actions import mutual_like

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    acted = set()
    liked = []
    detail_reads = []

    def fetch_actions(*args, action_filter, **kwargs):
        if action_filter == "4":
            return []
        return [{"post_id": 101, "topic_id": 111, "created_at": now.isoformat()}]

    def fetch_post(cookies, base_url, post_id, **kwargs):
        detail_reads.append(post_id)
        action = {"id": 2, "acted": True} if post_id in acted else {"id": 2, "can_act": True}
        return {
            "id": post_id, "topic_id": 111, "post_number": 45, "username": "alice",
            "actions_summary": [action],
        }

    def like(*args, post_id, **kwargs):
        liked.append(post_id)
        acted.add(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    monkeypatch.setattr(mutual_like, "fetch_user_actions_via_http", fetch_actions)
    monkeypatch.setattr(mutual_like, "get_post_detail_via_http", fetch_post)
    monkeypatch.setattr(mutual_like, "like_post_via_post_actions", like)
    results = [
        mutual_like.run_mutual_like_pass(
            [], "https://forum.example", ["alice"], actor_username="reader", slot_alias="slot-001", now=now,
        )
        for _ in range(2)
    ]

    assert [result.liked_count for result in results] == [1, 0]
    assert liked == [101]
    assert detail_reads == [101, 101]
    assert results[1].artifacts[0]["skip_reason"] == "already_liked"


def test_cancelled_post_action_skips_csrf_and_post_requests(monkeypatch):
    from threading import Event
    from unittest.mock import Mock

    from litefupzl.discourse import http_bypass

    stop_event = Event()
    stop_event.set()
    csrf = Mock()
    request = Mock()
    monkeypatch.setattr(http_bypass, "_get_csrf_token", csrf)
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    result = http_bypass.like_post_via_post_actions(
        [], 101, topic_url="https://forum.example/t/topic/111",
        http_session=Mock(headers={}), stop_event=stop_event,
    )

    assert result == PostActionResult(
        ok=False, already_acted=False, status_code=0, detail="cancelled", cancelled=True,
    )
    csrf.assert_not_called()
    request.assert_not_called()


@pytest.mark.parametrize("csrf_payload", [{"csrf": "synthetic-token"}, {}])
def test_cancellation_during_csrf_request_skips_post(monkeypatch, csrf_payload):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.discourse import http_bypass

    stop_event = Event()
    requests = []
    session = SimpleNamespace(headers={})

    def request(received_session, method, url, **kwargs):
        assert received_session is session
        requests.append((method, url))
        stop_event.set()
        return SimpleNamespace(status_code=200, json=lambda: csrf_payload)

    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    result = http_bypass.like_post_via_post_actions(
        [], 101, topic_url="https://forum.example/t/topic/111",
        http_session=session, stop_event=stop_event,
    )

    assert requests == [("get", http_bypass._CSRF_URL)]
    assert result == PostActionResult(
        ok=False, already_acted=False, status_code=0, detail="cancelled", cancelled=True,
    )


def test_post_action_without_stop_event_preserves_csrf_and_like_flow(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.discourse import http_bypass

    requests = []
    session = SimpleNamespace(headers={})

    def request(received_session, method, url, **kwargs):
        assert received_session is session
        requests.append((method, url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {"csrf": "synthetic-token"}, text="{}")

    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    result = http_bypass.like_post_via_post_actions(
        [], 101, topic_url="https://forum.example/t/topic/111", http_session=session,
    )

    assert [(method, url) for method, url, _ in requests] == [
        ("get", http_bypass._CSRF_URL), ("post", http_bypass._POST_ACTIONS_URL),
    ]
    assert requests[1][2]["headers"]["X-CSRF-Token"] == "synthetic-token"
    assert requests[1][2]["data"]["id"] == 101
    assert result.ok is True
    assert result.cancelled is False


@pytest.mark.parametrize("successful_prefix", [0, 1])
def test_execution_stops_on_csrf_cancellation_and_preserves_completed_likes(monkeypatch, successful_prefix):
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    stop_event = Event()
    session = SimpleNamespace(headers={})
    requests = []
    csrf_requests = 0
    candidates = [
        mutual_like.MutualLikeCandidate(
            "target-001", f"candidate-{index:04d}", "reply", now, index, 111, "topic",
        )
        for index in (101, 102, 103)
    ]
    preparation = mutual_like.MutualLikePreparation(
        enabled=True, target_count=1, quota_per_target=25,
        artifacts=[mutual_like._base_artifact("slot-001", candidate) for candidate in candidates],
        prepared_candidates=[
            mutual_like.PreparedMutualLikeCandidate(
                candidate, mutual_like.PostLikeState(False, True, 200, candidate.post_id), index,
            )
            for index, candidate in enumerate(candidates)
        ],
    )

    def request(received_session, method, url, **kwargs):
        nonlocal csrf_requests
        assert received_session is session
        requests.append((method, url))
        if method == "get":
            csrf_requests += 1
            if csrf_requests > successful_prefix:
                stop_event.set()
        return SimpleNamespace(status_code=200, json=lambda: {"csrf": "synthetic-token"}, text="{}")

    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    result = mutual_like.execute_prepared_mutual_likes(
        [], "https://forum.example", preparation, actor_username="reader",
        slot_alias="slot-001", http_session=session, stop_event=stop_event,
    )

    assert [method for method, _ in requests] == ["get", "post"] * successful_prefix + ["get"]
    assert result.stopped is True
    assert result.liked_count == successful_prefix
    assert len(result.artifacts) == successful_prefix + 1
    assert result.artifacts[-1]["phase"] == "post_actions"
    assert result.artifacts[-1]["skip_reason"] == "cancelled"
    assert result.artifacts[-1]["status_code"] == 0
    assert result.artifacts[-1]["stopped"] is True


@pytest.mark.parametrize(("header", "expected"), [
    ("7", 7.0), ("0", 0.0), (" 12 ", 12.0),
    (None, None), ("invalid", None), ("-1", None), ("NaN", None),
    ("9" * 400, float("inf")),
])
def test_http_status_error_retains_retry_after_without_response_content(monkeypatch, header, expected):
    from types import SimpleNamespace

    from litefupzl.discourse import http_bypass

    headers = {} if header is None else {"Retry-After": header}
    response = SimpleNamespace(
        status_code=429, headers=headers, text="sensitive-response-content",
        json=lambda: {"error_type": "rate_limit", "errors": ["sensitive-response-content"]},
    )
    error = http_bypass._http_status_error(response)

    assert isinstance(error, RuntimeError)
    assert error.status_code == 429
    assert error.retry_after_seconds == expected
    assert error.rate_limit_scope == "endpoint"
    assert str(error) == "HTTP 429"
    assert "sensitive" not in repr(vars(error))


def test_http_status_error_honors_retry_after_http_date(monkeypatch):
    from email.utils import format_datetime
    from types import SimpleNamespace

    from litefupzl.discourse import http_bypass

    monkeypatch.setattr(http_bypass.time, "time", lambda: 1000.0)
    response = SimpleNamespace(
        status_code=429, text="", json=lambda: {},
        headers={"Retry-After": format_datetime(datetime.fromtimestamp(1070, tz=timezone.utc), usegmt=True)},
    )

    assert http_bypass._http_status_error(response).retry_after_seconds == 70


@pytest.mark.parametrize(("error_code", "payload", "expected"), [
    ("ip_60_secs_limit", {}, "global"),
    ("user_10_secs_limit", {}, "global"),
    ("user_assets_10_secs_limit", {}, "global"),
    (None, {"error_type": "rate_limit"}, "endpoint"),
    ("unknown-limit", {"error_type": "rate_limit"}, "unknown"),
    (None, {}, "unknown"),
])
def test_http_status_error_distinguishes_global_and_endpoint_limits(error_code, payload, expected):
    from types import SimpleNamespace

    from litefupzl.discourse import http_bypass

    headers = {"rEtRy-AfTeR": "7"}
    if error_code is not None:
        headers["Discourse-Rate-Limit-Error-Code"] = error_code
    error = http_bypass._http_status_error(SimpleNamespace(
        status_code=429, headers=headers, text="", json=lambda: payload,
    ))

    assert error.rate_limit_scope == expected
    assert error.retry_after_seconds == 7


@pytest.mark.parametrize("failure_kind", ["forbidden", "challenge", "exhausted", "no_handler"])
def test_fetch_json_retry_bound_and_terminal_failures(monkeypatch, failure_kind):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.discourse import http_bypass

    status = 403 if failure_kind == "forbidden" else 429
    headers = {"Retry-After": "0"}
    if failure_kind == "challenge":
        headers["cf-mitigated"] = "challenge"
    requests = []

    def request(*args, **kwargs):
        requests.append(1)
        return SimpleNamespace(status_code=status, headers=headers, text="", json=lambda: {})

    handler = Mock(return_value=True)
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    with pytest.raises(http_bypass.HttpStatusError):
        http_bypass.fetch_json(
            [], "https://forum.example/posts/101.json", http_session=SimpleNamespace(headers={}),
            on_rate_limit=None if failure_kind == "no_handler" else handler,
        )

    assert len(requests) == (3 if failure_kind == "exhausted" else 1)
    assert handler.call_count == (2 if failure_kind == "exhausted" else 0)


@pytest.mark.parametrize("limited_request", ["reply_feed", "topic_feed", "post_detail"])
def test_preparation_recovers_read_only_429_without_losing_page_or_prepared_queue(monkeypatch, limited_request):
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []
    rate_limited = False

    def sleep(seconds):
        clock[0] += seconds

    def request(session, method, url, **kwargs):
        nonlocal rate_limited
        assert method == "get"
        parsed = urlsplit(url)
        action_filter = parse_qs(parsed.query).get("filter", [None])[0]
        key = (parsed.path, action_filter)
        requests.append((key, clock[0]))
        is_limited = (
            (limited_request == "reply_feed" and action_filter == "5")
            or (limited_request == "topic_feed" and action_filter == "4")
            or (limited_request == "post_detail" and parsed.path == "/posts/102.json")
        )
        if is_limited and not rate_limited:
            rate_limited = True
            return SimpleNamespace(
                status_code=429, headers={"Retry-After": "7"}, text="",
                json=lambda: {"error_type": "rate_limit"},
            )
        if action_filter == "5":
            payload = {"user_actions": [
                {"post_id": post_id, "topic_id": 111, "created_at": now.isoformat()}
                for post_id in (101, 102)
            ]}
        elif action_filter == "4":
            payload = {"user_actions": []}
        else:
            payload = {
                "id": int(parsed.path.split("/")[-1].removesuffix(".json")),
                "topic_id": 111, "post_number": 45, "username": "alice",
                "actions_summary": [{"id": 2, "can_act": True}],
            }
        return SimpleNamespace(status_code=200, headers={}, text="", json=lambda: payload)

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", sleep)
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader", slot_alias="slot-001",
        now=now, deadline=200, request_interval_seconds=2, http_session=SimpleNamespace(headers={}),
    )

    assert [item.candidate.post_id for item in preparation.prepared_candidates] == [101, 102]
    assert preparation.stopped is False
    assert preparation.warning_code is None
    assert len(requests) == 5
    repeated = [(first, second) for first, second in zip(requests, requests[1:]) if first[0] == second[0]]
    assert len(repeated) == 1
    assert repeated[0][1][1] - repeated[0][0][1] >= 7
    assert all(second[1] - first[1] >= 2 for first, second in zip(requests, requests[1:]))


@pytest.mark.parametrize("use_callback", [False, True])
def test_global_read_limit_requires_browser_pause_callback(monkeypatch, use_callback):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []
    callbacks = []
    browser_paused = [False]

    def pause_browser(delay):
        callbacks.append(delay)
        browser_paused[0] = True
        clock[0] += delay
        return True

    def request(*args, **kwargs):
        requests.append(clock[0])
        if len(requests) == 1:
            return SimpleNamespace(
                status_code=429, headers={"Retry-After": "7", "Discourse-Rate-Limit-Error-Code": "user_60_secs_limit"},
                text="", json=lambda: {},
            )
        assert browser_paused[0] is True
        return SimpleNamespace(status_code=200, headers={}, text="", json=lambda: {"user_actions": []})

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader", slot_alias="slot-001",
        now=now, deadline=200, http_session=SimpleNamespace(headers={}),
        on_rate_limit=pause_browser if use_callback else None,
    )

    assert callbacks == ([7] if use_callback else [])
    assert requests == ([100.0, 107.0, 107.0] if use_callback else [100.0])
    assert preparation.stopped is (not use_callback)


@pytest.mark.parametrize("failure", ["long_retry_after", "malformed_retry_after", "oversized_retry_after", "repeated_429", "cancelled_wait"])
def test_read_retry_failures_remain_bounded_and_preserve_safety(monkeypatch, failure):
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    now = datetime(2026, 5, 28, tzinfo=timezone.utc)
    clock = [100.0]
    requests = []
    waits = []

    class StopEvent:
        cancelled = False

        def is_set(self):
            return self.cancelled

        def wait(self, seconds):
            waits.append(seconds)
            clock[0] += seconds
            self.cancelled = True
            return True

    stop_event = StopEvent() if failure == "cancelled_wait" else None

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def request(session, method, url, **kwargs):
        parsed = urlsplit(url)
        action_filter = parse_qs(parsed.query).get("filter", [None])[0]
        requests.append((parsed.path, clock[0]))
        if action_filter == "5":
            payload = {"user_actions": [
                {"post_id": post_id, "topic_id": 111, "created_at": now.isoformat()}
                for post_id in (101, 102)
            ]}
        elif action_filter == "4":
            payload = {"user_actions": []}
        elif parsed.path == "/posts/101.json":
            payload = {
                "id": 101, "topic_id": 111, "post_number": 45, "username": "alice",
                "actions_summary": [{"id": 2, "can_act": True}],
            }
        else:
            retry_after = {
                "long_retry_after": "200",
                "malformed_retry_after": "invalid",
                "oversized_retry_after": "9" * 400,
            }.get(failure, "7")
            return SimpleNamespace(
                status_code=429, headers={"Retry-After": retry_after}, text="",
                json=lambda: {"error_type": "rate_limit"},
            )
        return SimpleNamespace(status_code=200, headers={}, text="", json=lambda: payload)

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", sleep)
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader", slot_alias="slot-001",
        now=now, deadline=200, http_session=SimpleNamespace(headers={}), stop_event=stop_event,
    )

    assert [item.candidate.post_id for item in preparation.prepared_candidates] == [101]
    assert preparation.stopped is True
    detail_requests = [entry for entry in requests if entry[0] == "/posts/102.json"]
    assert len(detail_requests) == (
        3 if failure == "repeated_429"
        else 2 if failure in {"malformed_retry_after", "oversized_retry_after"}
        else 1
    )
    if failure == "cancelled_wait":
        assert preparation.artifacts[-1]["skip_reason"] == "cancelled"
    else:
        assert preparation.warning_code == "MUTUAL_LIKE_RATE_LIMITED"
        assert preparation.artifacts[-1]["skip_reason"] == "rate_limited"
    assert waits == (
        [7, 7] if failure == "repeated_429"
        else [7] if failure == "cancelled_wait"
        else [60, 5] if failure in {"malformed_retry_after", "oversized_retry_after"}
        else [60] if failure == "cancelled_wait"
        else []
    )


def test_global_read_callback_cannot_retry_before_advertised_wait(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from litefupzl.actions import mutual_like
    from litefupzl.discourse import http_bypass

    clock = [100.0]
    requests = []
    waits = []
    callback = Mock(return_value=True)

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def request(*args, **kwargs):
        requests.append(clock[0])
        if len(requests) == 1:
            return SimpleNamespace(status_code=429, headers={"Retry-After": "7"}, text="", json=lambda: {})
        return SimpleNamespace(status_code=200, headers={}, text="", json=lambda: {"user_actions": []})

    monkeypatch.setattr(mutual_like.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutual_like.time, "sleep", sleep)
    monkeypatch.setattr(http_bypass, "_request_preserving_login_cookie", request)
    monkeypatch.setattr(http_bypass, "_normalize_login_cookie_after_response", Mock())
    preparation = mutual_like.prepare_mutual_like_candidates(
        [], "https://forum.example", ["alice"], actor_username="reader", slot_alias="slot-001",
        http_session=SimpleNamespace(headers={}), deadline=200, on_rate_limit=callback,
    )

    callback.assert_called_once_with(7)
    assert waits == [7]
    assert requests == [100, 107, 107]
    assert preparation.stopped is False
