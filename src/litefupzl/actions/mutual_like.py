"""Opt-in mutual-like support for configured target users.

Public logs and returned artifact events use aliases only. Raw usernames,
post ids, topic ids, slugs, titles, and URLs are intentionally not included in
artifacts produced by this module.
"""

from __future__ import annotations

import math
import re
import time
from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from threading import Event

from litefupzl.discourse.http_bypass import (
    HttpStatusError,
    fetch_user_actions_via_http,
    get_post_detail_via_http,
    get_topic_detail_via_http,
    like_post_via_post_actions,
)
from litefupzl.oneshot.models import utc_now_iso

USER_ACTION_FILTER_TOPICS = "4"
USER_ACTION_FILTER_REPLIES = "5"
MAX_LIKES_PER_SLOT = 25
LOOKBACK_DAYS = 30
_PAGE_SIZE = 30
_MAX_USER_ACTION_PAGES = 20
_BLOCKING_STATUS_CODES = {403, 429}
_HTTP_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 65.0
_MAX_CANDIDATES_INSPECTED_PER_TARGET = 2 * _PAGE_SIZE * _MAX_USER_ACTION_PAGES


@dataclass(frozen=True)
class MutualLikeCandidate:
    target_alias: str
    candidate_alias: str
    kind: str
    created_at: datetime
    post_id: int | None
    topic_id: int
    topic_slug: str


@dataclass(frozen=True)
class PostLikeState:
    already_liked: bool
    likeable: bool
    status_code: int
    resolved_post_id: int | None = None
    rate_limited: bool = False
    challenge_blocked: bool = False
    retryable_rate_limit: bool = False


@dataclass(frozen=True)
class PreparedMutualLikeCandidate:
    candidate: MutualLikeCandidate
    state: PostLikeState
    artifact_index: int


@dataclass
class MutualLikePreparation:
    enabled: bool
    target_count: int = 0
    quota_per_target: int = 0
    prepared_candidates: list[PreparedMutualLikeCandidate] = field(default_factory=list)
    stopped: bool = False
    warning_code: str | None = None
    artifacts: list[dict] = field(default_factory=list)


@dataclass
class MutualLikeResult:
    enabled: bool
    target_count: int = 0
    quota_per_target: int = 0
    liked_count: int = 0
    stopped: bool = False
    warning_code: str | None = None
    artifacts: list[dict] = field(default_factory=list)


def per_target_quota(usernames: list[str]) -> int:
    """Return the per-target like quota for one slot."""
    count = len(usernames)
    if count <= 0:
        return 0
    return MAX_LIKES_PER_SLOT // count


def collect_candidates_for_target(
    cookies: list[dict],
    base_url: str,
    username: str,
    *,
    target_alias: str,
    now: datetime | None = None,
    user_agent: str | None = None,
    http_session=None,
    stop_event: Event | None = None,
    request_gate=None,
    max_candidates: int | None = None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> list[MutualLikeCandidate]:
    """Fetch recent replies and topic first-post candidates for one target."""
    if max_candidates is not None and max_candidates <= 0:
        return []

    candidates: list[MutualLikeCandidate] = []
    for page in _iter_candidate_pages_for_target(
        cookies,
        base_url,
        username,
        target_alias=target_alias,
        now=now,
        user_agent=user_agent,
        http_session=http_session,
        stop_event=stop_event,
        request_gate=request_gate,
        on_rate_limit=on_rate_limit,
    ):
        candidates.extend(page)
        if max_candidates is not None and len(candidates) >= max_candidates:
            candidates = candidates[:max_candidates]
            break

    candidates.sort(key=lambda item: item.created_at)
    return [
        replace(candidate, candidate_alias=f"candidate-{index:04d}")
        for index, candidate in enumerate(candidates, start=1)
    ]


def _iter_candidate_pages_for_target(
    cookies: list[dict],
    base_url: str,
    username: str,
    *,
    target_alias: str,
    now: datetime | None = None,
    user_agent: str | None = None,
    http_session=None,
    stop_event: Event | None = None,
    request_gate=None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
) -> Generator[list[MutualLikeCandidate], None, str | None]:
    """Yield bounded pages with replies and topic first-posts interleaved."""
    reference_now = _as_utc(now or datetime.now(timezone.utc))
    cutoff = reference_now - timedelta(days=LOOKBACK_DAYS)
    seen_posts: set[int] = set()
    seen_topic_first_posts: set[int] = set()
    candidate_index = 0
    active_feeds = [
        (USER_ACTION_FILTER_REPLIES, "reply"),
        (USER_ACTION_FILTER_TOPICS, "topic"),
    ]

    for page_index in range(_MAX_USER_ACTION_PAGES):
        pages: list[list[MutualLikeCandidate]] = []
        for action_filter, kind in list(active_feeds):
            if stop_event is not None and stop_event.is_set():
                return
            if request_gate is not None and not request_gate():
                return
            actions = fetch_user_actions_via_http(
                cookies,
                base_url,
                username,
                action_filter=action_filter,
                offset=page_index * _PAGE_SIZE,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
                **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
            )
            if not actions:
                active_feeds.remove((action_filter, kind))
                continue

            page_candidates: list[MutualLikeCandidate] = []
            oldest_seen: datetime | None = None
            for action in actions:
                if not isinstance(action, dict):
                    continue
                created_at = _parse_action_datetime(action.get("created_at"))
                if created_at is None:
                    continue
                oldest_seen = created_at if oldest_seen is None else min(oldest_seen, created_at)
                if created_at < cutoff or created_at > reference_now:
                    continue

                topic_id = _safe_int(action.get("topic_id"))
                if topic_id is None:
                    continue
                post_id = _safe_int(action.get("post_id"))
                if post_id is None and (kind == "reply" or action.get("post_id") is not None):
                    continue
                if post_id is not None and post_id in seen_posts:
                    continue
                if kind == "topic":
                    # Some Discourse payloads omit post_id for topic actions.
                    if topic_id in seen_topic_first_posts:
                        continue
                    seen_topic_first_posts.add(topic_id)
                if post_id is not None:
                    seen_posts.add(post_id)

                candidate_index += 1
                page_candidates.append(
                    MutualLikeCandidate(
                        target_alias=target_alias,
                        candidate_alias=f"candidate-{candidate_index:04d}",
                        kind=kind,
                        created_at=created_at,
                        post_id=post_id,
                        topic_id=topic_id,
                        topic_slug=str(action.get("slug") or "topic"),
                    )
                )
            page_candidates.sort(key=lambda item: item.created_at)
            pages.append(page_candidates)
            if len(actions) < _PAGE_SIZE or (oldest_seen is not None and oldest_seen < cutoff):
                active_feeds.remove((action_filter, kind))

        candidates: list[MutualLikeCandidate] = []
        for index in range(max((len(page) for page in pages), default=0)):
            for page in pages:
                if index < len(page):
                    candidates.append(page[index])
        yield candidates
        if not active_feeds:
            return
    return "page_limit"


def prepare_mutual_like_candidates(
    cookies: list[dict],
    base_url: str,
    target_usernames: list[str],
    *,
    actor_username: str | None,
    slot_alias: str,
    user_agent: str | None = None,
    now: datetime | None = None,
    http_session=None,
    stop_event: Event | None = None,
    deadline: float | None = None,
    request_interval_seconds: float = 0.0,
    max_candidates_per_target: int = _MAX_CANDIDATES_INSPECTED_PER_TARGET,
    on_rate_limit: Callable[[float], bool] | None = None,
) -> MutualLikePreparation:
    """Discover and inspect bounded candidates without sending likes.

    The caller can run this phase ahead of the like phase. Requests are kept in
    one synchronous worker, with an optional interval and deadline between
    requests, so a browser read loop can continue without an HTTP burst.
    """
    usernames = _normalize_usernames(target_usernames)
    quota = per_target_quota(usernames)
    preparation = MutualLikePreparation(
        enabled=bool(usernames),
        target_count=len(usernames),
        quota_per_target=quota,
    )
    if not usernames or quota <= 0:
        return preparation

    reference_now = _as_utc(now or datetime.now(timezone.utc))
    last_request_at: float | None = None
    scan_stop_reason: str | None = None

    def record_incomplete_scan(target_alias: str | None, reason: str) -> None:
        preparation.warning_code = preparation.warning_code or "MUTUAL_LIKE_WARNING"
        if reason == "cancelled":
            preparation.stopped = True
        preparation.artifacts.append({
            "ts": utc_now_iso(),
            "slot": slot_alias,
            "target_alias": target_alias,
            "candidate_alias": None,
            "kind": None,
            "phase": "candidate_scan",
            "status_code": None,
            "skip_reason": reason,
            "already_liked": False,
            "rate_limited": False,
            "stopped": reason == "cancelled",
        })

    def request_gate() -> bool:
        nonlocal last_request_at, scan_stop_reason
        if stop_event is not None and stop_event.is_set():
            scan_stop_reason = "cancelled"
            return False
        if deadline is not None and time.monotonic() >= deadline:
            scan_stop_reason = "deadline"
            return False
        if last_request_at is not None and request_interval_seconds > 0:
            wait_seconds = request_interval_seconds - (time.monotonic() - last_request_at)
            if wait_seconds > 0:
                if deadline is not None:
                    wait_seconds = min(wait_seconds, max(0.0, deadline - time.monotonic()))
                if stop_event is None:
                    time.sleep(wait_seconds)
                elif stop_event.wait(wait_seconds):
                    scan_stop_reason = "cancelled"
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    scan_stop_reason = "deadline"
                    return False
        last_request_at = time.monotonic()
        return True

    def retry_read_after_rate_limit(error: HttpStatusError) -> bool:
        nonlocal scan_stop_reason
        if error.challenge_blocked:
            return False
        delay = error.retry_after_seconds
        if delay is None or not math.isfinite(delay) or delay < 0:
            delay = _HTTP_RATE_LIMIT_DEFAULT_WAIT_SECONDS
        retry_at = time.monotonic() + delay
        if stop_event is not None and stop_event.is_set():
            scan_stop_reason = "cancelled"
            return False
        if error.rate_limit_scope != "endpoint":
            if on_rate_limit is None:
                return False
            try:
                if not on_rate_limit(delay):
                    if stop_event is not None and stop_event.is_set():
                        scan_stop_reason = "cancelled"
                    return False
            except Exception:
                return False
        if deadline is not None and retry_at >= deadline:
            return False
        while time.monotonic() < retry_at:
            wait_seconds = min(60.0, retry_at - time.monotonic())
            if stop_event is None:
                time.sleep(wait_seconds)
            elif stop_event.wait(wait_seconds):
                scan_stop_reason = "cancelled"
                return False
        return request_gate()

    targets = deque()
    candidate_queues: dict[str, deque[MutualLikeCandidate]] = {}
    prepared_counts: dict[str, int] = {}
    inspected_counts: dict[str, int] = {}
    for target_index, username in enumerate(usernames, start=1):
        if actor_username and username.casefold() == actor_username.casefold():
            continue
        target_alias = f"target-{target_index:03d}"
        pages = _iter_candidate_pages_for_target(
            cookies,
            base_url,
            username,
            target_alias=target_alias,
            now=reference_now,
            user_agent=user_agent,
            http_session=http_session,
            stop_event=stop_event,
            request_gate=request_gate,
            on_rate_limit=retry_read_after_rate_limit,
        )
        targets.append((username, target_alias, iter(pages)))
        candidate_queues[target_alias] = deque()
        prepared_counts[target_alias] = 0
        inspected_counts[target_alias] = 0

    while targets:
        if stop_event is not None and stop_event.is_set():
            record_incomplete_scan(None, "cancelled")
            break
        if deadline is not None and time.monotonic() >= deadline:
            record_incomplete_scan(None, "deadline")
            break
        username, target_alias, pages = targets.popleft()
        if prepared_counts[target_alias] >= quota:
            continue
        if inspected_counts[target_alias] >= max_candidates_per_target:
            record_incomplete_scan(target_alias, "candidate_limit")
            continue

        try:
            pending = candidate_queues[target_alias]
            if not pending:
                pending.extend(next(pages))
        except StopIteration as exc:
            if stop_event is not None and stop_event.is_set():
                record_incomplete_scan(target_alias, "cancelled")
                return preparation
            if deadline is not None and time.monotonic() >= deadline:
                record_incomplete_scan(target_alias, "deadline")
                return preparation
            if scan_stop_reason is not None:
                record_incomplete_scan(target_alias, scan_stop_reason)
                return preparation
            if exc.value == "page_limit":
                record_incomplete_scan(target_alias, "page_limit")
            continue
        except Exception as exc:
            if scan_stop_reason is not None:
                record_incomplete_scan(target_alias, scan_stop_reason)
                return preparation
            status = _status_from_exception(exc)
            is_challenge = _is_challenge_exception(exc)
            artifact = {
                "ts": utc_now_iso(),
                "slot": slot_alias,
                "target_alias": target_alias,
                "candidate_alias": None,
                "kind": None,
                "phase": "user_actions",
                "status_code": status,
                "skip_reason": "challenge" if is_challenge else "rate_limited" if status == 429 else "blocked" if status == 403 else "fetch_failed",
                "already_liked": False,
                "rate_limited": status == 429,
            }
            preparation.artifacts.append(artifact)
            if status in _BLOCKING_STATUS_CODES or is_challenge:
                preparation.warning_code = "MUTUAL_LIKE_RATE_LIMITED" if status == 429 else "MUTUAL_LIKE_WARNING"
                # A typed read-only 429 has already exhausted its bounded
                # same-request retries. Preserve candidates prepared before
                # the limit so the like phase can execute them, while ending
                # discovery at the exact blocked offset. Forbidden responses,
                # challenges, and untyped failures remain terminal.
                resumable_read_limit = (
                    status == 429
                    and isinstance(exc, HttpStatusError)
                    and not is_challenge
                    and on_rate_limit is not None
                )
                if not resumable_read_limit:
                    preparation.stopped = True
                artifact["stopped"] = not resumable_read_limit
                return preparation
            preparation.warning_code = preparation.warning_code or "MUTUAL_LIKE_WARNING"
            continue

        targets.append((username, target_alias, pages))
        if not pending:
            continue
        if stop_event is not None and stop_event.is_set():
            record_incomplete_scan(target_alias, "cancelled")
            return preparation
        if deadline is not None and time.monotonic() >= deadline:
            record_incomplete_scan(target_alias, "deadline")
            return preparation
        candidate = pending.popleft()
        state = get_post_like_state_via_http(
            cookies,
            base_url,
            topic_id=candidate.topic_id,
            topic_slug=candidate.topic_slug,
            post_id=candidate.post_id,
            kind=candidate.kind,
            actor_username=actor_username,
            expected_username=username,
            user_agent=user_agent,
            request_gate=request_gate,
            on_rate_limit=retry_read_after_rate_limit,
            resume_on_rate_limit=on_rate_limit is not None,
            **({"http_session": http_session} if http_session is not None else {}),
        )
        if scan_stop_reason is not None:
            record_incomplete_scan(target_alias, scan_stop_reason)
            return preparation
        inspected_counts[target_alias] += 1
        artifact = _base_artifact(slot_alias, candidate)
        artifact.update(
            {
                "phase": "topic_detail",
                "status_code": state.status_code,
                "already_liked": state.already_liked,
                "rate_limited": state.rate_limited,
            }
        )
        preparation.artifacts.append(artifact)
        if state.status_code in _BLOCKING_STATUS_CODES or state.rate_limited or state.challenge_blocked:
            artifact["skip_reason"] = "challenge" if state.challenge_blocked else "rate_limited" if state.status_code == 429 or state.rate_limited else "blocked"
            preparation.warning_code = "MUTUAL_LIKE_RATE_LIMITED" if artifact["skip_reason"] == "rate_limited" else "MUTUAL_LIKE_WARNING"
            if not state.retryable_rate_limit:
                artifact["stopped"] = True
                preparation.stopped = True
            else:
                artifact["stopped"] = False
            return preparation
        if state.already_liked:
            artifact["skip_reason"] = "already_liked"
            continue
        if not state.likeable or (state.resolved_post_id or candidate.post_id) is None:
            artifact["skip_reason"] = "not_likeable"
            continue
        preparation.prepared_candidates.append(
            PreparedMutualLikeCandidate(
                candidate,
                state,
                len(preparation.artifacts) - 1,
            )
        )
        prepared_counts[target_alias] += 1

    return preparation


def execute_prepared_mutual_likes(
    cookies: list[dict],
    base_url: str,
    preparation: MutualLikePreparation,
    *,
    actor_username: str | None,
    slot_alias: str,
    user_agent: str | None = None,
    http_session=None,
    stop_event: Event | None = None,
    request_interval_seconds: float = 0.0,
) -> MutualLikeResult:
    """Send likes for a completed preparation while respecting its quota."""
    result = MutualLikeResult(
        enabled=preparation.enabled,
        target_count=preparation.target_count,
        quota_per_target=preparation.quota_per_target,
        stopped=preparation.stopped,
        warning_code=preparation.warning_code,
        artifacts=list(preparation.artifacts),
    )
    if preparation.stopped:
        return result

    liked_by_target: dict[str, int] = {}
    last_like_at: float | None = None
    for prepared in preparation.prepared_candidates:
        if stop_event is not None and stop_event.is_set():
            result.stopped = True
            return result
        if result.liked_count >= MAX_LIKES_PER_SLOT:
            break
        candidate = prepared.candidate
        target_count = liked_by_target.get(candidate.target_alias, 0)
        if target_count >= preparation.quota_per_target:
            continue
        post_id = prepared.state.resolved_post_id or candidate.post_id
        if post_id is None:
            continue
        if last_like_at is not None and request_interval_seconds > 0:
            wait_seconds = request_interval_seconds - (time.monotonic() - last_like_at)
            if wait_seconds > 0:
                if stop_event is None:
                    time.sleep(wait_seconds)
                elif stop_event.wait(wait_seconds):
                    result.stopped = True
                    return result
        if stop_event is not None and stop_event.is_set():
            result.stopped = True
            return result
        last_like_at = time.monotonic()
        topic_url = f"{base_url}/t/{candidate.topic_slug}/{candidate.topic_id}"
        action_result = like_post_via_post_actions(
            cookies,
            post_id=post_id,
            topic_url=topic_url,
            user_agent=user_agent,
            **({"http_session": http_session} if http_session is not None else {}),
            **({"stop_event": stop_event} if stop_event is not None else {}),
        )
        artifact = preparation.artifacts[prepared.artifact_index]
        artifact.update(
            {
                "phase": "post_actions",
                "status_code": action_result.status_code,
                "already_liked": action_result.already_acted,
                "rate_limited": action_result.status_code == 429,
            }
        )
        if action_result.cancelled:
            artifact["skip_reason"] = "cancelled"
            artifact["stopped"] = True
            result.stopped = True
            del result.artifacts[prepared.artifact_index + 1 :]
            return result
        if action_result.ok:
            artifact["skip_reason"] = "already_liked" if action_result.already_acted else None
            if not action_result.already_acted:
                liked_by_target[candidate.target_alias] = target_count + 1
                result.liked_count += 1
            continue
        artifact["skip_reason"] = "rate_limited" if action_result.status_code == 429 else "blocked" if action_result.status_code == 403 else "post_action_failed"
        if action_result.status_code in _BLOCKING_STATUS_CODES:
            artifact["stopped"] = True
            result.stopped = True
            result.warning_code = "MUTUAL_LIKE_RATE_LIMITED" if action_result.status_code == 429 else "MUTUAL_LIKE_WARNING"
            del result.artifacts[prepared.artifact_index + 1 :]
            return result
    return result


def get_post_like_state_via_http(
    cookies: list[dict],
    base_url: str,
    *,
    topic_id: int,
    topic_slug: str,
    post_id: int | None,
    kind: str,
    actor_username: str | None = None,
    expected_username: str | None = None,
    user_agent: str | None = None,
    http_session=None,
    request_gate=None,
    on_rate_limit: Callable[[HttpStatusError], bool] | None = None,
    resume_on_rate_limit: bool = False,
) -> PostLikeState:
    """Inspect the exact candidate and verify its identity before liking."""
    unavailable = PostLikeState(already_liked=False, likeable=False, status_code=200)
    if kind not in {"topic", "reply"} or _safe_int(topic_id) is None:
        return unavailable
    if post_id is not None and _safe_int(post_id) is None:
        return unavailable
    if post_id is None and kind != "topic":
        return unavailable
    if request_gate is not None and not request_gate():
        return replace(unavailable, status_code=0)

    try:
        if post_id is not None:
            target_post = get_post_detail_via_http(
                cookies,
                base_url,
                post_id,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
                **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
            )
        else:
            data = get_topic_detail_via_http(
                cookies,
                base_url,
                topic_id,
                slug=topic_slug,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
                **({"on_rate_limit": on_rate_limit} if on_rate_limit is not None else {}),
            )
            if not isinstance(data, dict) or _safe_int(data.get("id")) != topic_id:
                return unavailable
            post_stream = data.get("post_stream")
            if not isinstance(post_stream, dict):
                return unavailable
            posts = post_stream.get("posts")
            if not isinstance(posts, list):
                return unavailable
            target_post = _find_target_post(posts, post_id=None, kind=kind)
    except Exception as exc:
        status = _status_from_exception(exc)
        is_challenge = _is_challenge_exception(exc)
        return PostLikeState(
            already_liked=False,
            likeable=False,
            status_code=status,
            resolved_post_id=post_id,
            rate_limited=status == 429,
            challenge_blocked=is_challenge,
            retryable_rate_limit=(
                isinstance(exc, HttpStatusError)
                and status == 429
                and not is_challenge
                and resume_on_rate_limit
            ),
        )

    if not isinstance(target_post, dict):
        return unavailable
    resolved_post_id = _safe_int(target_post.get("id"))
    if resolved_post_id is None or (post_id is not None and resolved_post_id != post_id):
        return unavailable
    if _safe_int(target_post.get("topic_id")) != topic_id:
        return unavailable
    post_number = _safe_int(target_post.get("post_number"))
    if post_number is None or (kind == "topic") != (post_number == 1):
        return unavailable
    author = target_post.get("username")
    if not isinstance(author, str) or not author.strip():
        return unavailable
    if expected_username is not None and author.casefold() != expected_username.casefold():
        return unavailable
    if actor_username and author.casefold() == actor_username.casefold():
        return unavailable

    actions = target_post.get("actions_summary")
    if not isinstance(actions, list):
        return unavailable
    like_actions = [action for action in actions if isinstance(action, dict) and _safe_int(action.get("id")) == 2]
    if len(like_actions) != 1:
        return unavailable
    action = like_actions[0]
    return PostLikeState(
        already_liked=action.get("acted") is True,
        likeable=action.get("can_act") is True and action.get("acted", False) is False,
        status_code=200,
        resolved_post_id=resolved_post_id,
    )


def run_mutual_like_pass(
    cookies: list[dict],
    base_url: str,
    target_usernames: list[str],
    *,
    actor_username: str | None,
    recorder=None,
    slot_alias: str,
    user_agent: str | None = None,
    now: datetime | None = None,
    http_session=None,
    stop_event: Event | None = None,
) -> MutualLikeResult:
    """Run one bounded mutual-like pass for a single slot."""
    preparation = prepare_mutual_like_candidates(
        cookies,
        base_url,
        target_usernames,
        actor_username=actor_username,
        slot_alias=slot_alias,
        user_agent=user_agent,
        now=now,
        http_session=http_session,
        stop_event=stop_event,
    )
    return execute_prepared_mutual_likes(
        cookies,
        base_url,
        preparation,
        actor_username=actor_username,
        slot_alias=slot_alias,
        user_agent=user_agent,
        http_session=http_session,
        stop_event=stop_event,
    )


def _normalize_usernames(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        username = str(value).strip()
        if not username:
            continue
        key = username.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(username)
    return cleaned


def _base_artifact(slot_alias: str, candidate: MutualLikeCandidate) -> dict:
    return {
        "ts": utc_now_iso(),
        "slot": slot_alias,
        "target_alias": candidate.target_alias,
        "candidate_alias": candidate.candidate_alias,
        "kind": candidate.kind,
        "phase": "candidate",
        "status_code": None,
        "skip_reason": None,
        "already_liked": False,
        "rate_limited": False,
    }


def _find_target_post(posts: list[dict], *, post_id: int | None, kind: str) -> dict | None:
    for post in posts:
        if not isinstance(post, dict):
            continue
        if post_id is not None:
            if _safe_int(post.get("id")) == post_id:
                return post
        elif kind == "topic" and _safe_int(post.get("post_number")) == 1:
            return post
    return None


def _parse_action_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        return _as_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _safe_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _status_from_exception(exc: Exception) -> int:
    match = re.search(r"HTTP\s+(\d{3})", str(exc))
    if not match:
        return 0
    return int(match.group(1))


def _is_challenge_exception(exc: Exception) -> bool:
    if getattr(exc, "challenge_blocked", False):
        return True
    lowered = str(exc).lower()
    return (
        "cloudflare" in lowered
        or "cf-challenge" in lowered
        or "cf-turnstile" in lowered
        or "just a moment" in lowered
    )
