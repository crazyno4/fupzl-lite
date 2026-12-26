"""Opt-in mutual-like support for configured target users.

Public logs and returned artifact events use aliases only. Raw usernames,
post ids, topic ids, slugs, titles, and URLs are intentionally not included in
artifacts produced by this module.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Event

from litefupzl.discourse.http_bypass import (
    fetch_user_actions_via_http,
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
_MAX_CANDIDATES_INSPECTED_PER_TARGET = 30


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
) -> list[MutualLikeCandidate]:
    """Fetch recent replies and topic first-post candidates for one target."""
    reference_now = _as_utc(now or datetime.now(timezone.utc))
    cutoff = reference_now - timedelta(days=LOOKBACK_DAYS)
    candidates: list[MutualLikeCandidate] = []
    seen_posts: set[int] = set()
    seen_topic_first_posts: set[int] = set()

    for action_filter, kind in (
        (USER_ACTION_FILTER_REPLIES, "reply"),
        (USER_ACTION_FILTER_TOPICS, "topic"),
    ):
        offset = 0
        for _page in range(_MAX_USER_ACTION_PAGES):
            if stop_event is not None and stop_event.is_set():
                break
            if request_gate is not None and not request_gate():
                break
            actions = fetch_user_actions_via_http(
                cookies,
                base_url,
                username,
                action_filter=action_filter,
                offset=offset,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
            )
            if not actions:
                break

            oldest_seen: datetime | None = None
            reached_candidate_limit = False
            for action in actions:
                created_at = _parse_action_datetime(action.get("created_at"))
                if created_at is None:
                    continue
                oldest_seen = created_at if oldest_seen is None else min(oldest_seen, created_at)
                if created_at < cutoff:
                    continue

                topic_id = _safe_int(action.get("topic_id"))
                if topic_id is None:
                    continue
                post_id = _safe_int(action.get("post_id"))
                if kind == "reply" and post_id is not None:
                    if post_id in seen_posts:
                        continue
                    seen_posts.add(post_id)
                if kind == "topic":
                    # Some Discourse payloads omit post_id for topic actions.
                    # Deduplicate topic first-posts by topic id in that case.
                    dedupe_key = post_id if post_id is not None else topic_id
                    if dedupe_key in seen_topic_first_posts:
                        continue
                    seen_topic_first_posts.add(dedupe_key)
                    if post_id is not None and post_id in seen_posts:
                        continue
                    if post_id is not None:
                        seen_posts.add(post_id)

                candidates.append(
                    MutualLikeCandidate(
                        target_alias=target_alias,
                        candidate_alias="",
                        kind=kind,
                        created_at=created_at,
                        post_id=post_id,
                        topic_id=topic_id,
                        topic_slug=str(action.get("slug") or "topic"),
                    )
                )
                if max_candidates is not None and len(candidates) >= max_candidates:
                    reached_candidate_limit = True
                    break

            if reached_candidate_limit or len(actions) < _PAGE_SIZE or (oldest_seen is not None and oldest_seen < cutoff):
                break
            offset += _PAGE_SIZE

    candidates.sort(key=lambda item: item.created_at)
    return [
        MutualLikeCandidate(
            target_alias=candidate.target_alias,
            candidate_alias=f"candidate-{index:04d}",
            kind=candidate.kind,
            created_at=candidate.created_at,
            post_id=candidate.post_id,
            topic_id=candidate.topic_id,
            topic_slug=candidate.topic_slug,
        )
        for index, candidate in enumerate(candidates, start=1)
    ]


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

    def request_gate() -> bool:
        nonlocal last_request_at
        if stop_event is not None and stop_event.is_set():
            return False
        if deadline is not None and time.monotonic() >= deadline:
            return False
        if last_request_at is not None and request_interval_seconds > 0:
            wait_seconds = request_interval_seconds - (time.monotonic() - last_request_at)
            if wait_seconds > 0:
                if stop_event is None:
                    time.sleep(wait_seconds)
                elif stop_event.wait(wait_seconds):
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    return False
        last_request_at = time.monotonic()
        return True

    for target_index, username in enumerate(usernames, start=1):
        if stop_event is not None and stop_event.is_set():
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        if actor_username and username.casefold() == actor_username.casefold():
            continue

        target_alias = f"target-{target_index:03d}"
        try:
            candidates = collect_candidates_for_target(
                cookies,
                base_url,
                username,
                target_alias=target_alias,
                now=reference_now,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
                **({"stop_event": stop_event} if stop_event is not None else {}),
                request_gate=request_gate,
                max_candidates=max_candidates_per_target,
            )
        except Exception as exc:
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
                preparation.stopped = True
                preparation.warning_code = "MUTUAL_LIKE_RATE_LIMITED" if status == 429 else "MUTUAL_LIKE_WARNING"
                artifact["stopped"] = True
                return preparation
            preparation.warning_code = preparation.warning_code or "MUTUAL_LIKE_WARNING"
            continue

        prepared_for_target = 0
        for candidate in candidates:
            if prepared_for_target >= quota:
                break
            if stop_event is not None and stop_event.is_set():
                return preparation
            if deadline is not None and time.monotonic() >= deadline:
                return preparation
            if not request_gate():
                return preparation
            state = get_post_like_state_via_http(
                cookies,
                base_url,
                topic_id=candidate.topic_id,
                topic_slug=candidate.topic_slug,
                post_id=candidate.post_id,
                kind=candidate.kind,
                actor_username=actor_username,
                user_agent=user_agent,
                **({"http_session": http_session} if http_session is not None else {}),
            )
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
                artifact["stopped"] = True
                preparation.stopped = True
                preparation.warning_code = "MUTUAL_LIKE_RATE_LIMITED" if artifact["skip_reason"] == "rate_limited" else "MUTUAL_LIKE_WARNING"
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
            prepared_for_target += 1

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
    user_agent: str | None = None,
    http_session=None,
) -> PostLikeState:
    """Inspect topic detail and return whether a candidate post is likeable."""
    try:
        data = get_topic_detail_via_http(
            cookies,
            base_url,
            topic_id,
            slug=topic_slug,
            user_agent=user_agent,
            **({"http_session": http_session} if http_session is not None else {}),
        )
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
        )

    posts = data.get("post_stream", {}).get("posts", [])
    if not isinstance(posts, list):
        return PostLikeState(already_liked=False, likeable=False, status_code=200, resolved_post_id=post_id)

    target_post = _find_target_post(posts, post_id=post_id, kind=kind)
    if not target_post:
        return PostLikeState(already_liked=False, likeable=False, status_code=200, resolved_post_id=post_id)

    resolved_post_id = _safe_int(target_post.get("id")) or post_id
    author = str(target_post.get("username") or "")
    if actor_username and author and author.casefold() == actor_username.casefold():
        return PostLikeState(already_liked=False, likeable=False, status_code=200, resolved_post_id=resolved_post_id)

    for action in target_post.get("actions_summary", []) or []:
        if action.get("id") != 2:
            continue
        return PostLikeState(
            already_liked=bool(action.get("acted")),
            likeable=bool(action.get("can_act")) and not bool(action.get("acted")),
            status_code=200,
            resolved_post_id=resolved_post_id,
        )
    return PostLikeState(already_liked=False, likeable=False, status_code=200, resolved_post_id=resolved_post_id)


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
    if post_id is not None:
        for post in posts:
            if _safe_int(post.get("id")) == post_id:
                return post
    if kind == "topic" and posts:
        return posts[0]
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
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _status_from_exception(exc: Exception) -> int:
    match = re.search(r"HTTP\s+(\d{3})", str(exc))
    if not match:
        return 0
    return int(match.group(1))


def _is_challenge_exception(exc: Exception) -> bool:
    lowered = str(exc).lower()
    return (
        "cloudflare" in lowered
        or "cf-challenge" in lowered
        or "cf-turnstile" in lowered
        or "just a moment" in lowered
    )
