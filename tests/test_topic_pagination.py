from types import SimpleNamespace

import pytest


def _latest_payload(*topics: dict) -> dict:
    return {"topic_list": {"topics": list(topics)}}


def _topic(topic_id: int, *, unread_posts: int = 0, unseen: bool = False) -> dict:
    return {
        "id": topic_id,
        "title": f"redacted-{topic_id}",
        "slug": f"topic-{topic_id}",
        "unread_posts": unread_posts,
        "unseen": unseen,
        "closed": False,
        "archived": False,
        "tags": [],
        "category_id": 1,
    }


@pytest.mark.parametrize(
    ("duration_minutes", "expected_pages"),
    [
        (1, 1),
        (5, 1),
        (6, 2),
        (40, 8),
    ],
)
def test_latest_page_count_ceil_duration_by_five(duration_minutes, expected_pages):
    from litefupzl.oneshot.session import _latest_page_count_for_duration

    assert _latest_page_count_for_duration(duration_minutes) == expected_pages


def test_latest_topics_pages_fetches_first_n_pages_and_keeps_unread_filter(monkeypatch):
    from litefupzl.discourse import http_bypass

    observed_urls = []
    payloads = {
        "https://linux.do/latest.json": _latest_payload(
            _topic(100, unread_posts=1),
            _topic(101, unread_posts=0, unseen=False),
        ),
        "https://linux.do/latest.json?page=1": _latest_payload(
            _topic(102, unread_posts=0, unseen=True),
            _topic(100, unread_posts=2, unseen=True),
        ),
        "https://linux.do/latest.json?page=2": _latest_payload(
            _topic(103, unread_posts=3),
        ),
    }

    def fake_fetch_json(cookies, url, *, referer=None, user_agent=None):
        observed_urls.append(url)
        assert cookies == [{"name": "_t", "value": "redacted"}]
        assert referer == "https://linux.do"
        assert user_agent == "test-agent"
        return payloads[url]

    monkeypatch.setattr(http_bypass, "fetch_json", fake_fetch_json)

    topics = http_bypass.get_latest_topics_pages_via_http(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        pages=3,
        user_agent="test-agent",
    )

    assert observed_urls == [
        "https://linux.do/latest.json",
        "https://linux.do/latest.json?page=1",
        "https://linux.do/latest.json?page=2",
    ]
    assert [topic.id for topic in topics] == [100, 102, 103]
    assert topics[0].unseen is True
    assert topics[0].unread_posts == 2


def test_latest_topics_pages_extends_for_explicit_unseen_and_skips_filtered_empty_page(monkeypatch):
    from litefupzl.discourse import http_bypass

    observed_urls = []
    payloads = {
        "https://linux.do/latest.json": _latest_payload(_topic(200, unread_posts=1, unseen=False)),
        "https://linux.do/latest.json?page=1": {
            "topic_list": {
                "topics": [
                    {
                        "id": 201,
                        "title": "filtered",
                        "slug": "filtered",
                        "closed": False,
                        "archived": False,
                        "tags": [],
                    }
                ]
            }
        },
        "https://linux.do/latest.json?page=2": _latest_payload(
            _topic(202, unseen=True),
            _topic(203, unseen=True),
        ),
    }

    def fake_fetch_json(_cookies, url, *, referer=None, user_agent=None):
        observed_urls.append(url)
        return payloads[url]

    monkeypatch.setattr(http_bypass, "fetch_json", fake_fetch_json)

    topics = http_bypass.get_latest_topics_pages_via_http(
        [{"name": "_t", "value": "redacted"}],
        "https://linux.do",
        pages=2,
        max_pages=3,
        minimum_unseen_topics=2,
    )

    assert observed_urls == list(payloads)
    assert [topic.id for topic in topics] == [200, 202, 203]
    assert [topic.id for topic in topics if topic.unseen] == [202, 203]


@pytest.mark.asyncio
async def test_build_topic_queue_uses_minimum_pages_target_and_prioritizes_unseen(monkeypatch):
    from litefupzl.oneshot import session

    captured = {}

    def fake_get_latest_topics_pages_via_http(
        cookies,
        base_url,
        *,
        pages,
        max_pages=None,
        minimum_unseen_topics=0,
        user_agent=None,
    ):
        captured["cookies"] = cookies
        captured["base_url"] = base_url
        captured["pages"] = pages
        captured["max_pages"] = max_pages
        captured["minimum_unseen_topics"] = minimum_unseen_topics
        captured["user_agent"] = user_agent
        return [
            session.Topic(
                id=1,
                title="seen",
                slug="seen",
                url="https://linux.do/t/seen/1",
                unread_posts=1,
                unseen=False,
                closed=False,
                archived=False,
                tags=[],
                category_id=1,
            ),
            session.Topic(
                id=2,
                title="new",
                slug="new",
                url="https://linux.do/t/new/2",
                unread_posts=0,
                unseen=True,
                closed=False,
                archived=False,
                tags=[],
                category_id=1,
            ),
        ]

    monkeypatch.setattr(session, "get_latest_topics_pages_via_http", fake_get_latest_topics_pages_via_http)

    config = SimpleNamespace(
        duration_minutes=6,
        topic_prefetch_pages=7,
        topic_prefetch_max_pages=10,
        new_topic_target_per_run=9,
    )
    result = await session._build_topic_queue([{"name": "_t", "value": "redacted"}], config, user_agent="test-agent")

    assert [topic.id for topic in result] == [2, 1]
    assert captured == {
        "cookies": [{"name": "_t", "value": "redacted"}],
        "base_url": "https://linux.do",
        "pages": 7,
        "max_pages": 10,
        "minimum_unseen_topics": 9,
        "user_agent": "test-agent",
    }


def test_topic_prefetch_page_range_keeps_duration_depth_within_configured_bounds():
    from litefupzl.oneshot.session import _topic_prefetch_page_range

    assert _topic_prefetch_page_range(
        SimpleNamespace(duration_minutes=6, topic_prefetch_pages=7, topic_prefetch_max_pages=10)
    ) == (7, 10)
    assert _topic_prefetch_page_range(
        SimpleNamespace(duration_minutes=40, topic_prefetch_pages=7, topic_prefetch_max_pages=10)
    ) == (8, 10)
    assert _topic_prefetch_page_range(
        SimpleNamespace(duration_minutes=120, topic_prefetch_pages=7, topic_prefetch_max_pages=10)
    ) == (10, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("refill", [False, True])
async def test_topic_queue_uses_same_browser_json_fallback_after_http_failure(monkeypatch, refill):
    from litefupzl.oneshot import session

    json_page = object()
    observed_urls = []
    payloads = [
        _latest_payload(_topic(100, unread_posts=1)),
        _latest_payload(_topic(100, unread_posts=2, unseen=True), _topic(101, unseen=True)),
    ]

    def blocked_http(*args, **kwargs):
        raise RuntimeError("HTTP 403")

    async def browser_fetch(page, url):
        assert page is json_page
        observed_urls.append(url)
        return payloads[len(observed_urls) - 1]

    monkeypatch.setattr(session, "get_latest_topics_pages_via_http", blocked_http)
    monkeypatch.setattr(session, "fetch_json_via_browser", browser_fetch)
    config = SimpleNamespace(duration_minutes=1, topic_prefetch_pages=2, topic_prefetch_max_pages=3, new_topic_target_per_run=2)
    overrides = {"pages": 1, "max_pages": 1, "minimum_unseen_topics": 0} if refill else {}

    topics = await session._build_topic_queue([], config, json_page=json_page, **overrides)

    assert observed_urls[0] == "https://linux.do/latest.json"
    if refill:
        assert len(observed_urls) == 1
        assert [topic.id for topic in topics] == [100]
    else:
        assert observed_urls[1] == "https://linux.do/latest.json?page=1"
        assert [topic.id for topic in topics] == [100, 101]
        assert topics[0].unseen is True
        assert topics[0].unread_posts == 2


@pytest.mark.asyncio
async def test_browser_topic_fallback_propagates_the_first_page_failure(monkeypatch):
    from litefupzl.oneshot import session

    def blocked_http(*args, **kwargs):
        raise RuntimeError("HTTP 403")

    async def blocked_browser(*args, **kwargs):
        raise RuntimeError("browser challenge failed")

    monkeypatch.setattr(session, "get_latest_topics_pages_via_http", blocked_http)
    monkeypatch.setattr(session, "fetch_json_via_browser", blocked_browser)
    config = SimpleNamespace(duration_minutes=1)

    with pytest.raises(RuntimeError, match="browser challenge failed"):
        await session._build_topic_queue([], config, json_page=object())


@pytest.mark.parametrize("cancel_before_start", [False, True])
def test_http_pagination_stops_before_issuing_another_page(monkeypatch, cancel_before_start):
    from threading import Event

    from litefupzl.discourse import http_bypass

    stop_event = Event()
    requested = []

    def fetch(_cookies, url, **kwargs):
        requested.append(url)
        stop_event.set()
        return _latest_payload(_topic(42, unseen=True))

    monkeypatch.setattr(http_bypass, "fetch_json", fetch)
    if cancel_before_start:
        stop_event.set()
    topics = http_bypass.get_latest_topics_pages_via_http(
        [], "https://linux.do", pages=7, stop_event=stop_event,
    )

    assert requested == ([] if cancel_before_start else ["https://linux.do/latest.json"])
    assert [topic.id for topic in topics] == ([] if cancel_before_start else [42])


@pytest.mark.asyncio
async def test_cancelled_browser_topic_fallback_starts_no_more_pages(monkeypatch):
    import asyncio

    from litefupzl.oneshot import session

    started = asyncio.Event()
    requested = []

    def blocked_http(*args, **kwargs):
        raise RuntimeError("HTTP 403")

    async def fetch(_page, url):
        requested.append(url)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session, "get_latest_topics_pages_via_http", blocked_http)
    monkeypatch.setattr(session, "fetch_json_via_browser", fetch)
    task = asyncio.create_task(session._build_topic_queue([], SimpleNamespace(duration_minutes=1), json_page=object()))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert requested == ["https://linux.do/latest.json"]
