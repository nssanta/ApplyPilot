"""Multi-source discovery, scoring, persistence and safe queue planning.

The module deliberately keeps source discovery read-only.  It writes normalized
observations and review scores to the central SQLite database, but it never
submits an application.  Non-HH application forms remain ``needs_live_validation``
until a real authenticated UI has been inspected.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import tomllib
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from .campaigns import _review_problems, _salary_confidence
from .config import AppConfig, search_groups
from .direct_network import hh_proxy
from .parser import ScanSegment
from .providers import ProviderRegistry, default_registry
from .providers.base import SourceCapabilities
from .queue_actions import next_action
from .scoring import (
    auto_apply_title_eligible,
    evaluate_search_filter,
    normalize_salary,
    route_resume,
    score_vacancy,
)
from .storage import AUTO_APPROVAL_REASON, Store, needs_manual_reapproval

SOURCE_LABELS = {
    "hh.ru": "HH.ru",
    "career.habr.com": "Habr Career",
    "getmatch.ru": "Getmatch",
    "geekjob.ru": "GeekJob",
    "yandex.ru/jobs": "Карьера Яндекса",
    "dreamjob.ru": "DreamJob (HH mirror)",
}
# Default cycle only.  ``yandex.ru/jobs`` is kept out because anonymous
# listing requests are regularly answered with a CAPTCHA/403, and ApplyPilot
# never solves a CAPTCHA.  ``dreamjob.ru`` is a read-only HH mirror: scanning it
# duplicates HH and cannot create a second application channel.  Both stay
# registered and remain reachable with an explicit ``--source`` argument.
DISABLED_DEFAULT_SOURCES = frozenset({"yandex.ru/jobs", "dreamjob.ru"})
DEFAULT_SOURCES = [source for source in SOURCE_LABELS if source not in DISABLED_DEFAULT_SOURCES]

# Discovery priority only, not a rejection filter: after AI/LLM/agent roles
# are fetched, subsequent incremental runs also cover every other linked job.
GETMATCH_AI_TITLE_HINT = re.compile(
    r"(?i)(?:\bllm\b|\bai\b|\brag\b|\bgpt\b|\bnlp\b|"
    r"agent|агент|генератив|нейросет|разработчик\s+ии|инженер\s+ии)"
)


class CampaignFatalError(RuntimeError):
    """A database or contract failure that must stop the whole campaign."""


TRANSIENT_ERROR_MARKERS = (
    "network error", "timeout", "timed out", "connection", "temporarily",
    "http 500", "http 502", "http 503", "http 504", "http 429",
    "rate limited", "request budget reached",
)
# Description states a later pass may still fill. ``provisional`` is the HH
# search snippet; the ``http_*``/``blocked``/``captcha``/``invalid_redirect``
# values are transient rate-limit/network outcomes, not a final "no
# description". Leaving the transient ones out of the retry set silently drops
# those cards forever after one throttled pass.
DESCRIPTION_RETRY_STATUSES = frozenset({
    "missing", "provisional", "network_error", "parse_error",
    "blocked", "http_403", "http_429", "captcha", "invalid_redirect",
})
BLOCK_ERROR_MARKERS = (
    "captcha", "капч", "auth", "login", "unauthorized", "session lost",
    "session unavailable", "access limited", "blocked", "forbidden",
    "http 403", "platform block",
)


def classify_source_error(value: object) -> str:
    """Classifies an error note without turning a block into a retry loop."""
    text = str(value or "").casefold()
    if any(marker in text for marker in BLOCK_ERROR_MARKERS):
        return "blocked"
    if any(marker in text for marker in TRANSIENT_ERROR_MARKERS):
        return "transient"
    return "failed"


def source_slug(source: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", source.casefold()).strip("-") or "source"


def resolve_source_account(config: AppConfig, profile: Mapping[str, Any], source: str) -> str:
    """Resolves an explicit per-source account, falling back to the track account.

    The private file is intentionally small and contains labels, never cookies:
    ``[accounts] "career.habr.com" = "habr-primary"``.  DreamJob normally shares
    the HH identity because it is a mirror, not a second application channel.
    """
    paths = (
        config.root / "private/config/sources.toml",
        config.root / "config/sources.toml",
        config.root / "sources.toml",
    )
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        accounts = data.get("accounts", data)
        if isinstance(accounts, dict) and source in accounts:
            value = str(accounts[source] or "").strip()
            if value:
                return value
    default = str(profile.get("account") or "default").strip() or "default"
    return default


def review_lane(filter_status: str, score_decision: str, *, applied: bool = False,
                description_status: str = "") -> str:
    """Separates a strong-but-unverified vacancy from a true rejection.

    ``GOOD_UNKNOWN`` is the important lane: the role/stack score passed, but a
    non-ranking condition (salary, publication date, remote proof) is missing.
    It remains reviewable and is never counted as a confirmed FIT.
    """
    if applied:
        return "APPLIED"
    if "reject" in {str(filter_status), str(score_decision)}:
        return "SKIP"
    if filter_status == "pass" and score_decision == "pass":
        return "FIT"
    if score_decision == "pass" and filter_status == "unknown":
        return "GOOD_UNKNOWN"
    if score_decision == "maybe" and filter_status in {"pass", "unknown"}:
        return "NEEDS_ENRICHMENT"
    if description_status in {"missing", "provisional"}:
        return "NEEDS_ENRICHMENT"
    return "MANUAL_REVIEW"


def lane_reasons(item: Mapping[str, Any], lane: str) -> list[str]:
    reasons = [str(value) for value in item.get("filter_reasons", []) if str(value).strip()]
    problems = [str(value) for value in item.get("problems", []) if str(value).strip()]
    if lane == "FIT":
        return ["role_and_conditions_verified"]
    if lane == "GOOD_UNKNOWN":
        return list(dict.fromkeys(reasons + problems + ["manual_condition_check"]))
    if lane == "NEEDS_ENRICHMENT":
        return list(dict.fromkeys(reasons + problems + ["needs_description"]))
    if lane == "SKIP":
        return list(dict.fromkeys(reasons + problems + ["rejected"]))
    return list(dict.fromkeys(reasons + problems + ["manual_review"]))


def _fixture_defaults(source: str) -> tuple[str, str]:
    return {
        "career.habr.com": ("habr_list.html", "habr_detail.html"),
        "geekjob.ru": ("geekjob_list.html", "geekjob_detail.html"),
        "getmatch.ru": ("getmatch_active_llm.html", ""),
        "yandex.ru/jobs": ("yandex_genai_remote_list.html", ""),
        "dreamjob.ru": ("dreamjob_hh_mirror.html", ""),
    }.get(source, ("", ""))


def _provider_filters(source: str, *, queries: list[str], pages: int,
                      request_budget: int, details_limit: int,
                      primary_role_terms: Iterable[str] = (),
                      start_page: int = 1,
                      until_complete: bool = False,
                      fixture_dir: str | Path | None = None,
                      fixture_path: str | Path | None = None,
                      detail_fixture_path: str | Path | None = None,
                      remote: bool | None = None, date_from: str = "",
                      pass_seconds: float = 0) -> dict[str, Any]:
    filters: dict[str, Any] = {
        "queries": queries,
        "primary_role_terms": list(primary_role_terms),
        "pages": max(1, int(pages)),
        "request_budget": max(1, int(request_budget)),
        "details_limit": max(0, int(details_limit)),
        "start_page": max(1, int(start_page)),
        "until_complete": bool(until_complete),
        "remote": bool(remote) if remote is not None else False,
        "date_from": date_from,
        "pause_seconds": 1.0,
    }
    if pass_seconds and pass_seconds > 0:
        filters["deadline"] = time.monotonic() + float(pass_seconds)
    if fixture_dir:
        root = Path(fixture_dir)
        filters["fixture_dir"] = str(root)
        list_name, detail_name = _fixture_defaults(source)
        if fixture_path:
            filters["fixture_path"] = str(fixture_path)
        elif list_name and (root / list_name).is_file():
            filters["fixture_path"] = str(root / list_name)
        if detail_fixture_path:
            filters["detail_fixture_path"] = str(detail_fixture_path)
        elif detail_name and (root / detail_name).is_file():
            filters["detail_fixture_path"] = str(root / detail_name)
        # Getmatch discovers through the public sitemap, not through a
        # server-rendered catalog.  A saved sitemap must win over the
        # single-detail fallback.
        sitemap_fixture = root / "getmatch_sitemap_sample.xml"
        if source == "getmatch.ru" and sitemap_fixture.is_file():
            filters["sitemap_fixture_path"] = str(sitemap_fixture)
    elif fixture_path:
        filters["fixture_path"] = str(fixture_path)
        if detail_fixture_path:
            filters["detail_fixture_path"] = str(detail_fixture_path)
    return filters


def _segment_status(segments: Iterable[ScanSegment], item_count: int) -> str:
    statuses = {str(segment.status).casefold() for segment in segments}
    if "blocked" in statuses or "captcha" in statuses:
        return "blocked"
    if "failed" in statuses:
        return "partial" if item_count else "failed"
    if "partial" in statuses:
        return "partial"
    if "truncated" in statuses:
        return "truncated"
    return "ok" if item_count else "empty_verified"


def _cacheable_description(source: str, row: Mapping[str, Any]) -> bool:
    """A cached body may replace a detail fetch only when it is complete.

    Getmatch used to persist a 120-190 character SEO snippet as the
    description. Reusing it would keep the card permanently truncated, so a
    short Getmatch body is re-fetched with the fixed DOM parser. A cached body
    without an employer is likewise re-fetched once to recover the company.
    """
    description = str(row.get("description") or "").strip()
    if row.get("description_status") != "ok" or not description:
        return False
    if not str(row.get("company") or "").strip():
        return False
    return not (source == "getmatch.ru" and len(description) < 350)


def _commit_deferred_cursors(filters: Mapping[str, Any]) -> list[str]:
    """Promotes provider cursors only after cards were committed to SQLite."""
    committed: list[str] = []
    for key in ("state_path", "telegram_state_path"):
        value = str(filters.get(key) or "")
        if not value:
            continue
        path = Path(value)
        pending = path.with_name(path.name + ".pending")
        if not pending.is_file():
            continue
        try:
            os.replace(pending, path)
            committed.append(str(path))
        except OSError:
            continue
    return committed


def _stamp_source_first_seen(items: list[dict[str, Any]], path: Path) -> None:
    """First-seen namespace is per source; IDs from different sites cannot collide."""
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(registry, dict):
            registry = {}
    except (OSError, json.JSONDecodeError):
        registry = {}
    today = datetime.now(UTC).date().isoformat()
    changed = False
    for item in items:
        native_id = str(item.get("id") or item.get("native_id") or "")
        if not native_id:
            continue
        first_seen = str(registry.get(native_id) or "")
        if not first_seen:
            first_seen = today
            registry[native_id] = first_seen
            changed = True
        item["first_seen"] = first_seen
        item["is_new"] = first_seen == today
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(registry, fh, ensure_ascii=False, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def _save_source_snapshot(config: AppConfig, source: str, campaign_id: str, items: list[dict[str, Any]],
                          segments: list[ScanSegment], status: str, errors: list[str],
                          metadata: Mapping[str, Any], *, account: str = "default",
                          track: str = "default") -> Path:
    directory = config.snapshots_dir / "providers" / source_slug(source) / source_slug(account) / source_slug(track)
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{timestamp}-{campaign_id[:8]}.json"
    payload = {
        "schema_version": 4,
        "source": source,
        "status": status,
        "items": items,
        "segments": [
            {"query": s.query, "area": s.area, "pages": s.pages, "status": s.status,
             "items": s.items, "error": s.error, "requests": s.requests}
            for s in segments
        ],
        "errors": errors,
        "metadata": dict(metadata),
    }
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temp, path)
    if status in {"ok", "empty_verified"}:
        pointer = directory / "last_successful.json"
        pointer_temp = directory / ".last_successful.tmp"
        pointer_temp.write_text(path.name, encoding="utf-8")
        os.replace(pointer_temp, pointer)
    return path


def _prepare_scored_items(items: list[dict[str, Any]], *, source: str, profile: dict[str, Any],
                          search: dict[str, Any], cutoff: datetime, track_resume: str,
                          track: str = "default") -> list[dict[str, Any]]:
    groups = search_groups(search)
    group = groups[0] if groups else dict(search)
    result: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        native_id = str(item.get("id") or item.get("native_id") or "").strip()
        if not native_id:
            continue
        item["id"] = native_id
        item["source"] = source
        if item.get("archived") or str(item.get("source_status") or "").casefold() in {
            "archived", "removed", "closed",
        }:
            continue
        if (item.get("remote_text") and not item.get("is_remote")
                and str(item.get("remote_confidence") or "unknown") == "unknown"):
            # Re-evaluate only card/site evidence. A missing badge or plain
            # city remains unknown; remote is never inferred from the target
            # search alone.
            from .providers.base import remote_info

            remote = remote_info(item["remote_text"])
            item.update({
                "is_remote": bool(remote["is_remote"]),
                "remote_confidence": remote["remote_confidence"],
                "remote_reason": remote["remote_reason"],
                "work_format": remote["work_format"],
            })
        item["salary"] = normalize_salary(item.get("salary"), search.get("salary") or {})
        scoring_profile = {**profile, "search": search, "rescore": True}
        candidate = score_vacancy(item, scoring_profile)
        item.update(candidate.to_dict())
        item["source"] = source
        item["fit_score"] = candidate.score
        item["score_decision"] = candidate.decision
        item["score"] = candidate.score
        # HH chooses the resume per vacancy title; other sources match their
        # own resume names, so they keep the fixed track resume.
        # A source with its own resume names (one GeekJob resume, for example)
        # can name it in [resumes] under the source key.
        source_resume = str((profile.get("resumes") or {}).get(source) or "").strip()
        item["resume"] = (route_resume(track_resume, candidate.resume, profile)
                          if source == "hh.ru" else source_resume or track_resume or candidate.resume)
        filter_result = evaluate_search_filter(item, group)
        filter_status = filter_result.status
        filter_reasons = list(filter_result.reasons)
        professional = profile.get("professional")
        skills = professional.get("skills", []) if isinstance(professional, dict) else []
        item["auto_apply_eligible"] = auto_apply_title_eligible(item, group, skills)
        if not item["auto_apply_eligible"]:
            item["auto_apply_reason"] = "title_requires_manual_role_review"
        salary_cfg = group.get("salary") or {}
        try:
            salary_threshold = int(salary_cfg.get("from", 0) or 0)
        except (TypeError, ValueError):
            salary_threshold = 0
        if (filter_status == "pass" and salary_threshold > 0 and not item.get("salary")
                and str(salary_cfg.get("missing", "include")) == "include"):
            filter_status = "unknown"
            filter_reasons.append("salary:unpublished_not_verified")
        published = str(item.get("published") or "").strip()
        if published:
            try:
                published_at = datetime.fromisoformat(published)
                if published_at.tzinfo is None:
                    published_at = published_at.replace(tzinfo=UTC)
                if published_at.astimezone(UTC) < cutoff:
                    filter_status = "reject"
                    filter_reasons.append("publication:outside_requested_window")
            except ValueError:
                filter_status = "unknown" if filter_status == "pass" else filter_status
                filter_reasons.append("publication:time_not_verified")
        else:
            if filter_status == "pass":
                filter_status = "unknown"
            filter_reasons.append("publication:time_not_verified")
        title = str(item.get("name") or "")
        description = str(item.get("description") or "")
        configured_guards = (
            ("exclude_title_patterns", title, "role:configured_title_exclusion", True),
            ("exclude_description_patterns", description,
             "description:configured_exclusion", False),
            ("exclude_location_patterns", description, "geo:configured_exclusion", False),
        )
        for setting, text, reason, reject_score in configured_guards:
            if any(re.search(pattern, text, re.IGNORECASE)
                   for pattern in group.get(setting, []) or []):
                filter_status = "reject"
                filter_reasons.append(reason)
                if reject_score:
                    item["score_decision"] = "reject"
        item["filter_status"] = filter_status
        item["filter_reasons"] = list(dict.fromkeys(filter_reasons))
        item["filter_fields"] = list(filter_result.fields)
        item["published_window_status"] = "unknown" if not published else (
            "outside_window" if filter_status == "reject" and "publication:outside_requested_window" in filter_reasons
            else "within_window"
        )
        item["problems"] = _review_problems(item, group)
        item["salary_confidence"] = _salary_confidence(item, group)
        lane = review_lane(
            str(item.get("filter_status") or "unknown"),
            str(item.get("score_decision") or "unknown"),
            applied=str(item.get("application_state") or "") in {
                "APPLIED_CONFIRMED", "ALREADY_APPLIED", "UNKNOWN",
            },
            description_status=str(item.get("description_status") or ""),
        )
        item["review_lane"] = lane
        item["lane_reasons"] = lane_reasons(item, lane)
        result.append(item)
    return result


def scan_source(config: AppConfig, track: str, profile: dict[str, Any], search: dict[str, Any],
                source: str, *, pages: int | None = None, request_budget: int | None = None,
                details_limit: int | None = None, limit: int = 100, start_page: int = 1,
                until_complete: bool = False, pass_seconds: float = 0,
                hh_start_pages: dict[str, int | None] | None = None,
                fixture_dir: str | Path | None = None,
                fixture_path: str | Path | None = None,
                detail_fixture_path: str | Path | None = None,
                telegram_hints: bool = False,
                registry: ProviderRegistry | None = None) -> dict[str, Any]:
    """Runs one provider and persists its normalized/scored observations.

    Exceptions are converted into a failed source result so a caller scanning
    several sources can continue with the remaining providers.
    """
    if not 1 <= int(limit) <= 100:
        raise ValueError("limit must be between 1 and 100")
    fixture_mode = bool(fixture_dir or fixture_path or detail_fixture_path)
    if source == "hh.ru":
        if fixture_mode:
            return {
                "source": source, "status": "skipped", "account": resolve_source_account(config, profile, source),
                "track": track, "items": 0, "fixture": True,
                "errors": ["HH requires a live scan; saved fixtures are not a substitute"],
            }
        # HH keeps its verified campaign pipeline: approvals, UNKNOWN state,
        # resume selection and the legacy attempts ledger must not be reimplemented.
        try:
            from .campaigns import run_campaign
            result = run_campaign(
                config, track, profile, search,
                days=max(1, min(365, int(search.get("days", 3) or 3))),
                pages=pages, request_budget=request_budget,
                details_limit=details_limit, limit=limit,
                sort_mode=str(search.get("sort_mode") or "newest"),
                track_resume=str(profile.get("resume") or ""),
                start_pages=hh_start_pages,
                pass_seconds=pass_seconds,
            )
            summary = result.get("summary") or {}
            return {
                "campaign_id": result.get("campaign_id", ""), "source": source,
                "status": result.get("status", "failed"), "account": result.get("account", ""),
                "track": track, "fixture": False,
                "items": int(summary.get("items", 0) or 0),
                "segments": int(result.get("segment_count", 0) or 0),
                "query_count": int(result.get("query_count", 0) or 0),
                "covered_query_count": int(result.get("covered_query_count", 0) or 0),
                "uncovered_queries": list(result.get("uncovered_queries") or []),
                "segments_detail": list(result.get("segments") or []),
                "errors": list(result.get("segment_errors") or []),
                "snapshot": result.get("snapshot", ""), "summary": summary,
                "top": result.get("top", []), "score_counts": result.get("score_counts", {}),
                "candidate_ids": result.get("candidate_ids", []),
                "legacy_hh": True,
            }
        except CampaignFatalError:
            raise
        except sqlite3.Error as exc:
            raise CampaignFatalError(
                f"database failure while scanning hh.ru: {type(exc).__name__}: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - one source must not stop the rest
            return {
                "source": source, "status": "failed", "account": resolve_source_account(config, profile, source),
                "track": track, "items": 0, "fixture": False,
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
    registry = registry or default_registry()
    try:
        provider = registry.get(source)
    except KeyError as exc:
        return {"source": source, "status": "failed", "error": str(exc), "items": 0}
    capabilities = getattr(provider, "capabilities", SourceCapabilities())
    if not capabilities.discover:
        return {"source": source, "status": "skipped", "error": "discovery not supported",
                "items": 0}
    groups = search_groups(search)
    group = groups[0] if groups else dict(search)
    queries = [str(value).strip() for value in group.get("queries", []) if str(value).strip()]
    effective_pages = int(pages if pages is not None else group.get("max_pages", 1))
    effective_budget = int(request_budget if request_budget is not None else group.get("request_budget", 100))
    effective_details = int(details_limit if details_limit is not None else group.get("details_limit", 100))
    if not 1 <= effective_pages <= 100:
        raise ValueError("pages must be between 1 and 100")
    if not 1 <= effective_budget <= 10000:
        raise ValueError("request_budget must be between 1 and 10000")
    if not 0 <= effective_details <= 5000:
        raise ValueError("details_limit must be between 0 and 5000")
    started = datetime.now(UTC)
    cutoff = started - timedelta(days=int(group.get("days", 7) or 7))
    campaign_id = uuid.uuid4().hex
    account = resolve_source_account(config, profile, source)
    store = Store(config.db_path)
    safe_config = {
        "track": track, "source": source, "queries": queries,
        "pages": effective_pages, "request_budget": effective_budget,
        "details_limit": effective_details, "limit": int(limit),
        "start_page": max(1, int(start_page)),
        "fixture": bool(fixture_dir or fixture_path),
    }
    store.start_campaign(campaign_id, account, track, safe_config, source=source)
    try:
        filters = _provider_filters(
            source, queries=queries, pages=effective_pages,
            request_budget=effective_budget, details_limit=effective_details,
            primary_role_terms=group.get("primary_role_terms", []),
            start_page=start_page,
            until_complete=until_complete,
            fixture_dir=fixture_dir, fixture_path=fixture_path,
            detail_fixture_path=detail_fixture_path,
            remote=group.get("only_remote"), date_from=cutoff.date().isoformat(),
            pass_seconds=pass_seconds,
        )
        # A live provider may need a reference time to resolve a day+month
        # publication label (GeekJob) and a small backoff for transient 5xx.
        # Fixture scans keep both disabled so tests stay deterministic/offline.
        filters["reference_date"] = started.isoformat()
        filters["fetch_retries"] = 0 if fixture_mode else 2
        filters["retry_delay"] = 0.0 if fixture_mode else 2.0
        if source in {"career.habr.com", "getmatch.ru", "geekjob.ru"} and not fixture_mode:
            cached: dict[str, dict[str, Any]] = {}
            cache_cutoff = datetime.now(UTC) - timedelta(days=30)
            for old in store.list_campaign_vacancies(account, track, "all", 5000, source=source):
                if not _cacheable_description(source, old):
                    continue
                try:
                    checked = datetime.fromisoformat(str(old.get("last_checked_at") or ""))
                    if checked.tzinfo is None:
                        checked = checked.replace(tzinfo=UTC)
                    if checked.astimezone(UTC) < cache_cutoff:
                        continue
                except ValueError:
                    continue
                cached[str(old.get("id") or "")] = old
            filters["known_descriptions"] = cached
        if source == "getmatch.ru" and not fixture_mode:
            # Namespace incremental sitemap cursor per source and account.
            # Telegram-specific scans use explicit URLs, not the sitemap.
            scope = json.dumps({
                "queries": sorted(queries),
                "primary_role_terms": sorted(str(value) for value in group.get("primary_role_terms", [])),
            }, ensure_ascii=False, sort_keys=True)
            scope_id = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]
            filters["state_path"] = str(
                config.data_dir / "providers" / source_slug(source)
                / source_slug(account) / f"sitemap_seen-{scope_id}.json"
            )
            if telegram_hints:
                filters["telegram_state_path"] = str(
                    config.data_dir / "providers" / source_slug(source)
                    / source_slug(account) / f"telegram_seen-{scope_id}.json"
                )
                filters["include_sitemap"] = True
            # The provider may know a URL was read before the normalized card is
            # committed. Keep the cursor in a pending file and promote it only
            # after save_campaign_items succeeds. A crash re-reads the page,
            # which is safe; it must never skip an unsaved card.
            filters["defer_cursor_persist"] = True
        # The user already owns these messages. Extract public job IDs only:
        # no bot commands are interpreted, no callbacks are executed.
        if telegram_hints and source == "getmatch.ru" and not fixture_mode:
            candidates: list[tuple[int, str]] = []
            seen_ids: set[str] = set()
            for message in store.telegram_messages(account, 1000):
                # Role title is only an ordering hint. Full on-site text and
                # ai_core scoring remain the eligibility source of truth.
                headline = str(message.get("text") or "").splitlines()[0][:220]
                priority = 0 if GETMATCH_AI_TITLE_HINT.search(headline) else 1
                for ref in message.get("vacancy_refs", []):
                    native_id = str(ref.get("id") or "").strip()
                    if (ref.get("source") != source or not native_id.isdecimal()
                            or native_id in seen_ids):
                        continue
                    seen_ids.add(native_id)
                    candidates.append(
                        (priority, f"https://getmatch.ru/vacancies/{native_id}")
                    )
            if candidates:
                # Python's stable sort preserves newest-first within each tier.
                filters["detail_urls"] = [
                    url for _, url in sorted(candidates, key=lambda item: item[0])
                ]
                # GetMatchProvider routes these links through telegram_state_path.
                # Keep state_path on the independent sitemap cursor so the
                # two discovery channels cannot advance or suppress each other.
        scan_session = None
        proxy_context = None
        if not fixture_mode and source == "hh.ru":
            proxy_context = hh_proxy()
            proxy_url = proxy_context.__enter__()
            scan_session = requests.Session()
            if proxy_url:
                scan_session.trust_env = False
                scan_session.proxies.update({"http": proxy_url, "https": proxy_url})
            filters["session"] = scan_session
        elif not fixture_mode and source in {"career.habr.com", "getmatch.ru", "geekjob.ru"}:
            # A provider pass can make hundreds of list/detail GETs. Reuse its
            # connection pool instead of paying a new TCP/TLS setup per URL.
            scan_session = requests.Session()
            filters["session"] = scan_session
        archived_ids: list[str] = []
        filters["archived_sink"] = archived_ids
        try:
            discovered = provider.discover(filters)
        except KeyboardInterrupt:
            # Ctrl-C must not leave a permanent `running` campaign row. The
            # provider cursor is the resume point; the partially fetched page
            # is deliberately retried on the next invocation.
            store.fail_campaign(campaign_id, "scan interrupted by user; resume is safe")
            raise
        finally:
            if scan_session is not None:
                scan_session.close()
            if proxy_context is not None:
                proxy_context.__exit__(None, None, None)
        if hasattr(discovered, "items"):
            raw_items = list(discovered.items)
            segments = list(discovered.segments)
            provider_error = str(getattr(discovered, "error", "") or "")
        else:
            raw_items, segments = discovered
            provider_error = ""
        normalized: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                continue
            try:
                item = provider.normalize(raw) if hasattr(provider, "normalize") else dict(raw)
            except Exception:  # noqa: BLE001 - a bad card must not erase the page result
                item = dict(raw)
            item["source"] = source
            normalized.append(item)
        items = _prepare_scored_items(
            normalized, source=source, profile=profile, search=search,
            cutoff=cutoff, track_resume=str(profile.get("resume") or ""),
            track=track,
        )
        _stamp_source_first_seen(
            items, config.data_dir / "seen" / source_slug(source) / f"{source_slug(account)}.json",
        )
        errors = [f"{s.query}: {s.error}" for s in segments if s.error]
        if provider_error:
            errors.append(provider_error)
        status = _segment_status(segments, len(items))
        if provider_error and status == "empty_verified":
            status = "failed"
        snapshot = _save_source_snapshot(
            config, source, campaign_id, items, segments, status, errors,
            {"campaign_id": campaign_id, "track": track, "source": source,
             "fixture": bool(fixture_dir or fixture_path), "observed_at": started.isoformat()},
            account=account, track=track,
        )
        summary = store.save_campaign_items(
            campaign_id, account, track, items, status=status,
            snapshot_path=str(snapshot), error="\n".join(errors), error_count=len(errors),
            source=source,
        )
        committed_cursors = _commit_deferred_cursors(filters)
        archived_closed = store.mark_source_archived(
            account, source, archived_ids, f"{source}: vacancy is archived on the site",
        ) if archived_ids else 0
        telegram_linked = 0
        if telegram_hints and source == "getmatch.ru" and not fixture_mode:
            # Re-attach the saved bot message metadata after scanner enrichment.
            from .telegram_import import import_telegram_vacancies

            imported = import_telegram_vacancies(
                store, account=account, ledger_account=account,
                track=track, limit=1000, create_missing=False,
            )
            telegram_linked = imported["linked_count"]
        top = store.list_campaign_vacancies(account, track, "top", min(10, max(1, limit)), source=source)
        return {
            "campaign_id": campaign_id, "source": source, "status": status,
            "account": account, "track": track, "fixture": bool(fixture_dir or fixture_path),
            "items": len(items), "segments": len(segments), "errors": errors,
            "snapshot": str(snapshot), "summary": summary, "top": top,
            "archived_closed": archived_closed,
            "telegram_links": telegram_linked,
            "cursor_committed": committed_cursors,
            "candidate_ids": [str(item.get("id") or "") for item in items if item.get("id")],
            "start_page": max(1, int(start_page)),
        }
    except CampaignFatalError:
        raise
    except sqlite3.Error as exc:
        raise CampaignFatalError(
            f"database failure while scanning {source}: {type(exc).__name__}: {exc}"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - source failures are isolated by contract
        message = f"{type(exc).__name__}: {exc}"
        try:
            store.fail_campaign(campaign_id, message)
        except sqlite3.Error as db_exc:
            raise CampaignFatalError(
                f"database failure while recording {source} scan failure: "
                f"{type(db_exc).__name__}: {db_exc}"
            ) from db_exc
        return {"campaign_id": campaign_id, "source": source, "status": "failed",
                "account": account, "track": track, "items": 0, "errors": [message],
                "fixture": bool(fixture_dir or fixture_path)}


def _scan_sources_impl(config: AppConfig, track: str, profile: dict[str, Any], search: dict[str, Any],
                       sources: Iterable[str] | None = None, *, until_complete: bool = False,
                       resume: bool = False, max_passes: int = 30,
                       pass_seconds: float = 0, **kwargs: Any) -> dict[str, Any]:
    """Scan all configured query groups and continue bounded provider passes."""
    registry = kwargs.pop("registry", None) or default_registry()
    selected = list(dict.fromkeys(str(source) for source in (sources or DEFAULT_SOURCES)))
    if not 1 <= int(max_passes) <= 100:
        raise ValueError("max_passes must be between 1 and 100")
    drain = bool(until_complete or resume)
    base_kwargs = dict(kwargs)
    base_kwargs["pass_seconds"] = max(0.0, float(pass_seconds or 0))
    groups = search_groups(search) or [dict(search)]
    results = []
    for source in selected:
        source_groups: list[dict[str, Any]] = []
        source_account = resolve_source_account(config, profile, source)
        for group in groups:
            group_search = dict(group)
            group_name = str(group_search.get("group_name") or "default")
            scope = json.dumps({
                "source": source, "track": track, "group": group_name,
                "days": group_search.get("days"), "remote": group_search.get("only_remote"),
                "areas": group_search.get("areas"), "salary": group_search.get("salary"),
                "scan_scope": search.get("scan_scope", ""),
                "queries": sorted(str(v) for v in group_search.get("queries", [])),
                "primary_role_terms": sorted(str(v) for v in group_search.get("primary_role_terms", [])),
            }, ensure_ascii=False, sort_keys=True)
            scope_id = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]
            cursor_path = (
                config.data_dir / "providers" / source_slug(source) / source_slug(source_account)
                / f"scan-{source_slug(track)}-{scope_id}.json"
            )
            group_kwargs = dict(base_kwargs)
            if drain and group_kwargs.get("pages") is None:
                # A pass uses the configured page window (normally one page).
                # Continuation advances the cursor between bounded passes;
                # replacing this with 50/100 pages multiplies the work by all
                # search terms and can turn a scan into an hours-long crawl.
                group_kwargs["pages"] = max(1, int(
                    group_search.get("max_pages", search.get("max_pages", 1)) or 1
                ))
            if drain:
                # Use the profile's per-pass budgets. The former generic
                # 10,000 requests / 1,000 detail pages ignored settings and
                # caused slow providers to dominate the whole scan.
                if group_kwargs.get("request_budget") is None:
                    group_kwargs["request_budget"] = int(
                        group_search.get("request_budget", search.get("request_budget", 100))
                        or 100
                    )
                if group_kwargs.get("details_limit") is None:
                    group_kwargs["details_limit"] = int(
                        group_search.get("details_limit", search.get("details_limit", 100))
                        or 100
                    )
            start_page = 1
            hh_page_cursor: dict[str, int | None] = {}
            if resume and source == "hh.ru":
                try:
                    saved = json.loads(cursor_path.read_text(encoding="utf-8"))
                    raw_cursor = saved.get("next_pages", {})
                    if isinstance(raw_cursor, dict):
                        hh_page_cursor = {
                            str(key): (None if value is None else max(0, int(value)))
                            for key, value in raw_cursor.items()
                        }
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    pass
            if source == "hh.ru" and drain:
                # Materialize every segment before the first pass. If the
                # request budget runs out halfway through the query matrix,
                # segments that have not been requested yet must remain at
                # page zero instead of disappearing from the cursor map.
                from .sources import HhSearchAdapter

                sort_mode = str(group_search.get("sort_mode", search.get("sort_mode", "newest")))
                orders = ("publication_time", "relevance") if sort_mode == "balanced" else (
                    "publication_time",) if sort_mode == "newest" else ("relevance",)
                group_queries = [
                    str(value).strip() for value in group_search.get("queries", []) if str(value).strip()
                ]
                group_areas = [
                    int(value) for value in group_search.get("areas", search.get("areas", [113]))
                ]
                for query in group_queries:
                    for area in group_areas:
                        for order in orders:
                            hh_page_cursor.setdefault(
                                HhSearchAdapter.page_key(query, area, order), 0,
                            )
            if resume and source in {"career.habr.com", "geekjob.ru"}:
                try:
                    saved = json.loads(cursor_path.read_text(encoding="utf-8"))
                    start_page = max(1, int(saved.get("next_page", 1)))
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    pass
            passes: list[dict[str, Any]] = []
            hh_cursor_complete = False
            hh_covered_queries: set[str] = set()
            pass_limit = max_passes if drain and source in {
                "hh.ru", "getmatch.ru", "career.habr.com", "geekjob.ru",
            } else 1
            for _pass in range(pass_limit):
                pass_search = dict(group_search)
                previous_hh_cursor = dict(hh_page_cursor)
                result = scan_source(
                    config, track, profile, pass_search, source,
                    registry=registry, **{
                        **group_kwargs, "start_page": start_page,
                        "until_complete": drain,
                        "hh_start_pages": hh_page_cursor if source == "hh.ru" and drain else None,
                    },
                )
                passes.append(result)
                status = str(result.get("status") or "failed")
                errors = [str(value) for value in result.get("errors", [])]

                if source == "hh.ru" and drain:
                    from .sources import HhSearchAdapter

                    for segment in result.get("segments_detail", []):
                        query_name = str(segment.get("query") or "").strip()
                        if (query_name and int(segment.get("pages") or 0) > 0
                                and int(segment.get("requests") or 0) > 0):
                            hh_covered_queries.add(query_name)
                        key = HhSearchAdapter.page_key(
                            query_name, int(segment.get("area") or 0),
                            str(segment.get("order_by") or "relevance"),
                        )
                        current = hh_page_cursor.get(key, 0)
                        if current is None:
                            continue
                        segment_pages = max(0, int(segment.get("pages") or 0))
                        segment_status = str(segment.get("status") or "failed")
                        segment_error = str(segment.get("error") or "")
                        if not segment_pages:
                            continue
                        if segment_status == "truncated" and not segment_error:
                            hh_page_cursor[key] = int(current) + segment_pages
                        elif segment_status in {"ok", "empty"}:
                            hh_page_cursor[key] = None

                    pending_hh_pages = any(value is not None for value in hh_page_cursor.values())
                    if pending_hh_pages:
                        try:
                            cursor_path.parent.mkdir(parents=True, exist_ok=True)
                            temporary = cursor_path.with_name(f".{cursor_path.name}.tmp")
                            temporary.write_text(json.dumps({
                                "track": track, "source": source, "scope": scope_id,
                                "next_pages": hh_page_cursor,
                                "updated_at": datetime.now(UTC).isoformat(),
                            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                            os.chmod(temporary, 0o600)
                            temporary.replace(cursor_path)
                        except OSError as exc:
                            result["errors"] = [*errors, f"resume cursor save failed: {exc}"]
                            break
                    else:
                        cursor_path.unlink(missing_ok=True)
                        hh_cursor_complete = True

                if not drain or status not in {"partial", "truncated", "blocked"}:
                    if source in {"career.habr.com", "geekjob.ru"} and status in {"ok", "empty_verified"}:
                        cursor_path.unlink(missing_ok=True)
                    break
                if status == "blocked" or result.get("blocked"):
                    break
                if source == "hh.ru":
                    pending_hh_pages = any(value is not None for value in hh_page_cursor.values())
                    if not pending_hh_pages or hh_page_cursor == previous_hh_cursor:
                        break
                    continue
                if source == "getmatch.ru":
                    if not int(result.get("items") or 0):
                        break
                    continue
                page_window = any("maximum page window reached" in value for value in errors)
                detail_window = any("detail limit reached" in value for value in errors)
                if source in {"career.habr.com", "geekjob.ru"} and (page_window or detail_window):
                    if page_window and not detail_window:
                        page_window = group_kwargs.get("pages")
                        if page_window is None:
                            page_window = 100 if source == "hh.ru" else 50
                        start_page += max(1, int(page_window))
                    try:
                        cursor_path.parent.mkdir(parents=True, exist_ok=True)
                        temporary = cursor_path.with_name(f".{cursor_path.name}.tmp")
                        temporary.write_text(json.dumps({
                            "track": track, "source": source, "scope": scope_id,
                            "next_page": start_page, "updated_at": datetime.now(UTC).isoformat(),
                        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        os.chmod(temporary, 0o600)
                        temporary.replace(cursor_path)
                    except OSError as exc:
                        result["errors"] = [*errors, f"resume cursor save failed: {exc}"]
                        break
                    continue
                break
            candidate_ids = list(dict.fromkeys(
                str(value) for row in passes for value in row.get("candidate_ids", []) if str(value)
            ))
            totals: dict[str, int] = {}
            for row in passes:
                for key, value in (row.get("summary") or {}).items():
                    if isinstance(value, int):
                        totals[key] = totals.get(key, 0) + value
            final = passes[-1] if passes else {"status": "failed", "errors": ["no scan pass ran"]}
            pass_errors = [
                f"pass {index + 1}: {error}"
                for index, row in enumerate(passes) for error in row.get("errors", [])
            ]
            group_result = dict(final)
            group_result.update({
                "group": group_name, "status": final.get("status", "failed"),
                "items": len(candidate_ids), "candidate_ids": candidate_ids,
                "passes": len(passes),
                "pass_campaign_ids": [row.get("campaign_id", "") for row in passes],
                "summary": totals, "errors": pass_errors,
            })
            if source == "hh.ru":
                group_queries = [
                    str(value).strip() for value in group_search.get("queries", [])
                    if str(value).strip()
                ]
                query_count = len(group_queries)
                group_result["query_count"] = query_count
                remaining_pages: list[dict[str, Any]] = []
                if drain:
                    all_segments = [
                        segment for pass_result in passes
                        for segment in pass_result.get("segments_detail", [])
                    ]
                    group_result["segments_detail"] = all_segments
                    from .sources import HhSearchAdapter

                    for key, page in hh_page_cursor.items():
                        if page is None:
                            continue
                        try:
                            query_name, area_value, order_value = json.loads(key)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            continue
                        remaining_pages.append({
                            "query": str(query_name), "area": int(area_value),
                            "order_by": str(order_value), "page": int(page),
                        })
                    group_result["remaining_pages"] = remaining_pages[:300]
                if hh_cursor_complete:
                    # The legacy HH runner reports coverage within one bounded
                    # pass. The final pass may contain only the last unfinished
                    # query, so its local `uncovered_queries` is not a campaign
                    # coverage result. The cursor is removed only after every
                    # query/area/sort segment reached a terminal page.
                    residual_errors = [
                        error for error in pass_errors
                        if not any(marker in error.casefold() for marker in (
                            "request budget reached", "maximum page window reached",
                        ))
                    ]
                    failed_pass = any(
                        str(pass_result.get("status") or "").casefold()
                        in {"failed", "blocked", "partial"}
                        for pass_result in passes
                    )
                    complete_status = "partial" if failed_pass or residual_errors else (
                        "ok" if candidate_ids else "empty_verified"
                    )
                    group_result.update({
                        "status": complete_status,
                        "coverage_complete": True,
                        "covered_query_count": query_count,
                        "uncovered_queries": [],
                        "errors": residual_errors,
                    })
                else:
                    group_result["covered_query_count"] = len(hh_covered_queries)
                    group_result["uncovered_queries"] = sorted(
                        set(group_queries) - hh_covered_queries
                    )
            source_groups.append(group_result)

        candidate_ids = list(dict.fromkeys(
            str(value) for row in source_groups for value in row.get("candidate_ids", []) if str(value)
        ))
        statuses = {str(row.get("status") or "failed") for row in source_groups}
        status = next((value for value in ("blocked", "failed", "partial", "truncated")
                       if value in statuses),
                      "empty_verified" if statuses == {"empty_verified"} else "ok")
        summary: dict[str, int] = {}
        for row in source_groups:
            for key, value in (row.get("summary") or {}).items():
                if isinstance(value, int):
                    summary[key] = summary.get(key, 0) + value
        if summary:
            summary["items"] = len(candidate_ids)
        results.append({
            "source": source, "status": status, "account": source_account,
            "track": track, "items": len(candidate_ids), "candidate_ids": candidate_ids,
            "groups": len(source_groups),
            "passes": sum(int(row.get("passes", 1)) for row in source_groups),
            "query_count": sum(int(row.get("query_count", 0) or 0) for row in source_groups),
            "covered_query_count": sum(
                int(row.get("covered_query_count", 0) or 0) for row in source_groups
            ),
            "coverage_complete": bool(source == "hh.ru" and drain and source_groups)
            and all(row.get("coverage_complete") is True for row in source_groups),
            "segments_detail": [
                segment for row in source_groups for segment in row.get("segments_detail", [])
            ] if source == "hh.ru" and drain else [],
            "remaining_pages": [
                page for row in source_groups for page in row.get("remaining_pages", [])
            ] if source == "hh.ru" and drain else [],
            "uncovered_queries": list(dict.fromkeys(
                str(value) for row in source_groups for value in row.get("uncovered_queries", [])
            )),
            "campaign_ids": [value for row in source_groups
                             for value in row.get("pass_campaign_ids", [row.get("campaign_id", "")])],
            "summary": summary,
            "errors": [f"{row.get('group', 'default')}: {error}"
                       for row in source_groups for error in row.get("errors", [])],
            "partial": status in {"partial", "truncated", "blocked", "failed"},
        })
    counts: dict[str, int] = {}
    for result in results:
        status = str(result.get("status") or "failed")
        counts[status] = counts.get(status, 0) + 1
    return {
        "track": track,
        "account": str(profile.get("account") or "default"),
        "accounts": {row["source"]: row.get("account", "") for row in results},
        "sources": results,
        "counts": counts,
        "ok": sum(int(result.get("items") or 0) for result in results),
        "until_complete": drain,
        "failed_sources": [r["source"] for r in results if r.get("status") in {"failed", "blocked"}],
        "partial_sources": [r["source"] for r in results
                             if r.get("status") in {"partial", "truncated", "blocked", "failed"}],
    }


def scan_sources(config: AppConfig, track: str, profile: dict[str, Any], search: dict[str, Any],
                 sources: Iterable[str] | None = None, *, until_complete: bool = False,
                 resume: bool = False, max_passes: int = 30, pass_seconds: float = 0,
                 source_retries: int = 2, retry_delay: float = 5.0,
                 **kwargs: Any) -> dict[str, Any]:
    """Isolates each source, retries only transient failures, and aggregates.

    One provider exception, CAPTCHA or broken page must not erase the results
    of the other platforms. Database/contract failures still stop the campaign.
    """
    registry = kwargs.pop("registry", None)
    selected = list(dict.fromkeys(str(source) for source in (sources or DEFAULT_SOURCES)))
    retries = max(0, min(5, int(source_retries)))
    delay = max(0.0, min(60.0, float(retry_delay)))
    results: list[dict[str, Any]] = []
    for source in selected:
        result: dict[str, Any] | None = None
        for attempt in range(1, retries + 2):
            try:
                one = _scan_sources_impl(
                    config, track, profile, search, sources=[source],
                    until_complete=until_complete, resume=resume,
                    max_passes=max_passes, pass_seconds=pass_seconds,
                    registry=registry, **kwargs,
                )
                rows = list(one.get("sources") or [])
                result = rows[0] if rows else {
                    "source": source, "status": "failed", "items": 0,
                    "errors": ["scanner returned no source result"],
                }
            except KeyboardInterrupt:
                raise
            except CampaignFatalError:
                raise
            except Exception as exc:  # noqa: BLE001 - source boundary isolation
                message = f"{type(exc).__name__}: {exc}"
                kind = classify_source_error(message)
                result = {
                    "source": source, "status": "blocked" if kind == "blocked" else "failed",
                    "account": resolve_source_account(config, profile, source),
                    "track": track, "items": 0, "errors": [message],
                    "transient_failed": kind == "transient",
                }
            status = str(result.get("status") or "failed")
            error_text = " ".join(str(value) for value in result.get("errors", []))
            kind = classify_source_error(f"{status} {error_text}")
            retry = (
                status == "failed" and kind == "transient" and attempt <= retries
                and not result.get("blocked")
            )
            result["scan_attempts"] = attempt
            if not retry:
                break
            if delay:
                time.sleep(delay)
            result = None
        assert result is not None
        results.append(result)

    counts: dict[str, int] = {}
    for result in results:
        status = str(result.get("status") or "failed")
        counts[status] = counts.get(status, 0) + 1
    return {
        "track": track,
        "account": str(profile.get("account") or "default"),
        "accounts": {row["source"]: row.get("account", "") for row in results},
        "sources": results,
        "counts": counts,
        "ok": sum(int(result.get("items") or 0) for result in results),
        "until_complete": bool(until_complete or resume),
        "failed_sources": [r["source"] for r in results if r.get("status") in {"failed", "blocked"}],
        "partial_sources": [r["source"] for r in results
                             if r.get("status") in {"partial", "truncated", "blocked", "failed"}],
    }


def approve_scanned_fits(
    store: Store, account: str, track: str, source: str, vacancy_ids: Iterable[str],
    *, search: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Approve fully described FIT rows and explicitly allowed soft unknowns.

    Missing salary is allowed only when the search profile says ``missing=include``.
    An unknown publication date is not treated as stale when the active listing was
    found in the current scan. Remote, currency, experience and personal checks stay hard.
    """
    wanted = {str(value).strip() for value in vacancy_ids if str(value).strip()}
    rows = store.list_campaign_vacancies(account, track, "all", 5000, source=source)
    groups = {
        str(group.get("group_name") or "default"): group
        for group in search_groups(search or {})
    }
    eligible: list[str] = []
    rejected: dict[str, str] = {}
    for row in rows:
        vacancy_id = str(row.get("id") or "")
        if vacancy_id not in wanted:
            continue
        group = groups.get(str(row.get("search_group") or "default"), search or {})
        reasons = {str(value) for value in row.get("filter_reasons", [])}
        soft_unknowns: set[str] = set()
        if "publication:time_not_verified" in reasons and int(group.get("days", 0) or 0) > 0:
            soft_unknowns.add("publication:time_not_verified")
        salary_cfg = group.get("salary") or {}
        if ("salary:unpublished_not_verified" in reasons
                and str(salary_cfg.get("missing", "include")) == "include"):
            soft_unknowns.add("salary:unpublished_not_verified")
        allowed_unknown_reasons = soft_unknowns | {
            "remote:verified", "work_format:matching", "experience:matching",
            "salary:matching", "salary:missing_allowed", "salary:gross_net_unknown",
        }
        soft_unknown_ok = bool(soft_unknowns) and reasons <= allowed_unknown_reasons
        problems = {str(value) for value in row.get("problems", [])}
        if soft_unknown_ok and "salary:unpublished_not_verified" in soft_unknowns:
            problems.discard("salary:unpublished")
        reason = ""
        # Never overwrite a human review or repeat an existing approval.
        # The owner must explicitly reset a decision to UNREVIEWED first.
        review_state = str(row.get("review_state") or "UNREVIEWED").upper()
        if review_state != "UNREVIEWED":
            reason = f"existing review state is {review_state}"
        elif (row.get("score_decision") != "pass"
                or (row.get("filter_status") != "pass" and not soft_unknown_ok)):
            reason = "role or search conditions are not fully verified"
        elif row.get("review_lane") != "FIT" and not (
            soft_unknown_ok and row.get("review_lane") == "GOOD_UNKNOWN"
        ):
            reason = "not in the FIT review lane"
        elif row.get("auto_apply_eligible") is False:
            reason = "title requires manual role review"
        elif row.get("description_status") != "ok" or not str(row.get("description") or "").strip():
            reason = "full vacancy description is missing"
        elif problems:
            reason = "; ".join(sorted(problems))[:240]
        elif row.get("channel_type") == "external_ats" or row.get("application_channel_type") == "external_ats":
            reason = "external ATS requires separate review"
        elif row.get("applied_before") or row.get("channel_duplicate"):
            reason = "application channel is already used or reserved"
        elif row.get("application_state") not in {"NOT_STARTED", "FAILED_BEFORE_SUBMIT", "READY_TO_APPLY"}:
            reason = f"application state is {row.get('application_state')}"
        if reason:
            rejected[vacancy_id] = reason
        else:
            eligible.append(vacancy_id)
    updated = 0
    for offset in range(0, len(eligible), 100):
        chunk = eligible[offset:offset + 100]
        updated += store.set_review_state_batch(
            account, source, chunk, "APPROVED",
            reason=AUTO_APPROVAL_REASON,
            track=track,
        )
    return {
        "source": source, "requested": len(wanted), "eligible": len(eligible),
        "approved": updated, "blocked": rejected,
    }


def queue_plan(store: Store, account: str, track: str, source: str, limit: int = 100,
               registry: ProviderRegistry | None = None,
               *, verified_driver: bool = False, scan_id: str | None = None,
               vacancy_ids: Iterable[str] | None = None) -> dict[str, Any]:
    """Builds a dry-run plan; it never reserves, writes an event or clicks submit."""
    registry = registry or default_registry()
    wanted = ({str(value).strip() for value in vacancy_ids if str(value).strip()}
              if vacancy_ids is not None else None)
    # A source plan is read-only and must include every human-approved row,
    # including native forms that have no HH cover-letter workflow state yet.
    # Fetch beyond the requested batch size before filtering. Otherwise an
    # already-applied high-score row can consume the 100-row window and hide a
    # lower-score READY_TO_APPLY vacancy that should be sent this run.
    eligible = []
    for row in store.list_campaign_vacancies(
        account, track, "approved", 5000, source=source, scan_id=scan_id,
    ):
        vacancy_id = str(row.get("id") or "")
        decision = str(row.get("decision") or "").upper()
        if wanted is not None and vacancy_id not in wanted:
            continue
        if needs_manual_reapproval(row) or row.get("applied_before"):
            continue
        if decision in {"REVIEW", "REJECT", "BLOCKED"}:
            continue
        if decision == "APPLY":
            # Explicit owner approvals survive a stale score or an old
            # publication window; preflight and channel guards still apply.
            eligible.append(row)
            continue
        if (row.get("score_decision") == "pass"
                and row.get("filter_status") in {"pass", "unknown"}):
            eligible.append(row)
    # Keep scoring order *within* each group, but inspect ready work before
    # unfinished forms/letters when the batch limit is reached.  Also collapse
    # repeated employer+title postings so one role cannot consume two sends.
    eligible.sort(key=lambda row: row.get("application_state") != "READY_TO_APPLY")
    deduped: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    for row in eligible:
        group_key = str(row.get("job_group_key") or "")
        if group_key and group_key in seen_groups:
            continue
        if group_key:
            seen_groups.add(group_key)
        deduped.append(row)
    rows = deduped[:min(100, max(1, int(limit)))]
    planned: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    try:
        capabilities = getattr(registry.get(source), "capabilities", SourceCapabilities())
    except KeyError:
        capabilities = SourceCapabilities(discover=False, apply=False, apply_status="unavailable")
    for row in rows:
        vacancy_id = str(row.get("id") or "")
        channel_key = row.get("channel_key") or f"{source}:{vacancy_id}"
        action = next_action(row)
        item = {
            "id": vacancy_id, "source": source, "track": track,
            "name": row.get("name", ""), "company": row.get("company", ""),
            "url": row.get("url", ""), "score": row.get("score", 0),
            "channel_key": channel_key,
            "application_state": row.get("application_state", ""),
            "application_url": row.get("application_url", ""),
            "channel_type": row.get("channel_type", ""),
            "review_state": row.get("review_state", ""),
            "score_decision": row.get("score_decision", ""),
            "filter_status": row.get("filter_status", ""),
            "resume": row.get("resume", ""),
            "next_action": action["next_action"],
            "action_reason": action["action_reason"],
        }
        # Re-read the live ledger at planning time.  The duplicate flag stored
        # during the scan can be stale after an HH sync or a manual decision.
        conflict = store.channel_conflict(
            account, source, vacancy_id, channel_key,
            mirror_source=str(row.get("mirror_source") or ""),
            mirror_native_id=str(row.get("mirror_native_id") or ""),
        )
        reason = ""
        cross_duplicate = store.cross_source_attempt_conflict(
            source, vacancy_id, str(row.get("name") or ""),
            str(row.get("description") or ""),
        ) if not conflict else None
        if conflict:
            if conflict.get("kind") == "same_run":
                reason = f"reservation_exists:{conflict.get('run_id', '')}"
            elif conflict.get("kind") == "reserved":
                reason = (f"channel_reserved:{conflict.get('source')}:"
                          f"{conflict.get('vacancy_id')}")
            elif conflict.get("kind") == "applied_or_quarantined":
                reason = (f"channel_duplicate:{conflict.get('source')}:"
                          f"{conflict.get('vacancy_id')}")
            else:
                reason = f"channel_conflict:{conflict.get('kind')}"
        elif cross_duplicate:
            reason = (f"cross_source_duplicate:{cross_duplicate['source']}:"
                      f"{cross_duplicate['vacancy_id']}")
        elif row.get("application_state") in {"APPLIED_CONFIRMED", "ALREADY_APPLIED", "UNKNOWN"}:
            reason = f"application_state:{row.get('application_state')}"
        elif row.get("application_state") in {"NEEDS_FORM", "NEEDS_LETTER", "NEEDS_MANUAL"}:
            reason = f"needs_workflow:{row.get('application_state')}"
        elif source == "hh.ru" and row.get("application_state") != "READY_TO_APPLY":
            # Approval is not proof that the HH form, letter and resume are ready.
            reason = f"not_ready:{row.get('application_state')}"
        elif source != "hh.ru" and not capabilities.apply and not verified_driver:
            reason = f"needs_live_validation:{capabilities.apply_status}"
        elif row.get("channel_type") == "external_ats":
            reason = "external_ats_manual_review"
        elif not capabilities.apply and source != "hh.ru" and not verified_driver:
            reason = "apply_not_available"
        if reason:
            blocked.append({**item, "action": "blocked", "reason": reason,
                            "next_action": action["next_action"] if action["next_action"] != "send"
                            else "review",
                            "action_reason": action["action_reason"]})
        else:
            planned.append({**item, "action": "would_apply", "reason": "dry_run",
                            "next_action": "send"})
    return {
        "account": account, "track": track, "source": source,
        "mode": "dry_run", "candidate_count": len(rows),
        "planned_count": len(planned), "blocked_count": len(blocked),
        "planned": planned, "blocked": blocked,
        "apply_status": ("verified_driver" if verified_driver else capabilities.apply_status),
    }


def source_status(config: AppConfig, track: str, account: str | None = None,
                  registry: ProviderRegistry | None = None) -> dict[str, Any]:
    registry = registry or default_registry()
    profile = config.load_profile()
    store = Store(config.db_path)
    rows = []
    for entry in registry.catalogue():
        source = entry["source"]
        source_account = account or resolve_source_account(config, profile, source)
        queue = store.list_campaign_vacancies(source_account, track, "all", 5000, source=source)
        approved = sum(1 for row in queue if row.get("review_state") == "APPROVED")
        reviewable = sum(1 for row in queue if row.get("review_lane") in {
            "FIT", "GOOD_UNKNOWN", "NEEDS_ENRICHMENT", "MANUAL_REVIEW",
        })
        rows.append({
            **entry, "account": source_account, "queue": len(queue),
            "approved": approved, "reviewable": reviewable,
        })
    return {"account": account or str(profile.get("account") or "default"),
            "track": track, "sources": rows}


def refresh_queue(config: AppConfig, track: str, profile: dict[str, Any],
                  search: dict[str, Any], source: str, *, details_limit: int = 0,
                  persist: bool = True,
                  vacancy_ids: Iterable[str] | None = None) -> dict[str, Any]:
    """Rescore cached cards using current criteria; optionally drain missing descriptions.

    save_campaign_items preserves review decisions and application ledgers. A refresh
    is an observation, not a new discovery or permission to retry an application.
    """
    from .parser import enrich_items
    from .scoring import prioritize_for_enrichment

    store = Store(config.db_path)
    account = resolve_source_account(config, profile, source)
    rows = store.list_campaign_vacancies(account, track, "all", None, source=source)
    if vacancy_ids is not None:
        wanted = {str(value) for value in vacancy_ids}
        rows = [row for row in rows if str(row.get("id")) in wanted]
    terminal = {"APPLIED_CONFIRMED", "ALREADY_APPLIED", "UNKNOWN"}
    rows = [row for row in rows if row.get("global_application_state") not in terminal
            and row.get("review_state") not in {"SKIP", "DEFERRED", "MAYBE"}]
    pending = [row for row in rows if not row.get("description")
               or row.get("description_status") in DESCRIPTION_RETRY_STATUSES]
    ranking_profile = {**profile, "search": search, "rescore": True}
    prioritized = prioritize_for_enrichment(pending, ranking_profile, len(pending))
    pending_ids = {row.id for row in prioritized}
    timestamp = datetime.now(UTC).isoformat()
    deferred_ids = {row["id"] for row in pending
                    if str(row.get("description_retry_after") or "") > timestamp}
    retryable = [row for row in prioritized if row.id not in deferred_ids]
    selected_ids = {row.id for row in retryable[:max(0, details_limit)]}
    selected = [dict(row) for row in pending if row["id"] in selected_ids]
    errors = []
    if persist and selected:
        if source == "hh.ru":
            with hh_proxy() as proxy_url, requests.Session() as http:
                if proxy_url:
                    http.trust_env = False
                    http.proxies.update({"http": proxy_url, "https": proxy_url})
                enriched, errors = enrich_items(
                    selected, len(selected), session=http, pause_seconds=1.0,
                )
            updates = {row["id"]: row for row in enriched}
        else:
            provider = default_registry().get(source)
            updates = {}
            for row in selected:
                try:
                    fresh = provider.inspect(row["id"], {
                        "timeout": 20,
                        "reference_date": datetime.now(UTC).isoformat(),
                        "fetch_retries": 2,
                        "retry_delay": 2.0,
                    })
                    if fresh and fresh.get("archived"):
                        # A live detail page that now renders the archive banner
                        # must leave READY_TO_APPLY instead of being refreshed
                        # as if it were still accepting responses. A dry run
                        # reports the flag but never writes.
                        if persist:
                            store.mark_source_archived(
                                account, source, [row["id"]],
                                f"{source}: vacancy is archived on the site",
                            )
                            try:
                                store.set_review_state(
                                    account, source, row["id"], "SKIP",
                                    reason=f"{source} live inspection: vacancy is archived",
                                    track=track,
                                )
                            except ValueError:
                                pass
                        updates[row["id"]] = {
                            **row, "archived": True, "source_status": "archived",
                        }
                    elif fresh and fresh.get("description"):
                        updates[row["id"]] = {**row, **fresh, "description_status": "ok"}
                    else:
                        errors.append(f"{row['id']}: description unavailable")
                except (requests.RequestException, ValueError, OSError) as exc:
                    errors.append(f"{row['id']}: {type(exc).__name__}")
        for row in selected:
            fresh = updates.get(row["id"], row)
            if (fresh.get("archived")
                    or (fresh.get("description") and fresh.get("description_status") == "ok")):
                fresh["description_retry_after"] = ""
                fresh["enrichment_error"] = ""
            else:
                fresh["description_retry_after"] = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
                fresh["enrichment_error"] = "description unavailable; retry after cooldown"
                deferred_ids.add(row["id"])
            updates[row["id"]] = fresh
        rows = [{**row, **updates.get(row["id"], {})} for row in rows]
    cutoff = datetime.now(UTC) - timedelta(days=int(search.get("days", 30)))
    items = _prepare_scored_items(rows, source=source, profile=profile, search=search,
                                  cutoff=cutoff, track_resume=str(profile.get("resume") or ""), track=track)
    # Definite title mismatches can be rejected from the title alone. A lack of
    # description must not turn a potentially matching card into a final reject.
    outstanding = sum(item["id"] in pending_ids and item["id"] not in deferred_ids and (
        not item.get("description") or item.get("description_status") != "ok") for item in items)
    if persist and items:
        refresh_id = uuid.uuid4().hex
        store.start_campaign(refresh_id, account, track, {"operation": "queue_refresh"}, source=source)
        store.save_campaign_items(refresh_id, account, track, items, status="partial" if errors else "ok",
                                  snapshot_path="", source=source, error="; ".join(errors),
                                  error_count=len(errors))
    return {"rescored": len(items), "needs_description": outstanding,
            "description_deferred": len(pending_ids & deferred_ids),
            "detail_attempts": len(selected), "errors": errors}


def _recalc_row_to_item(row: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild the scanner-shaped item from a stored track row + payload."""
    try:
        item = json.loads(row.get("payload_json") or "{}")
    except (TypeError, ValueError):
        item = {}
    if not isinstance(item, dict):
        item = {}
    for key, value in (
        ("reasons", "reasons_json"), ("problems", "problems_json"),
        ("filter_reasons", "filter_reasons_json"),
    ):
        try:
            item[key] = json.loads(row.get(value) or "[]")
        except (TypeError, ValueError):
            item[key] = []
    item.update({
        "id": row.get("vacancy_id"), "source": row.get("source"),
        "name": row.get("title"), "company": row.get("company"), "url": row.get("url"),
        "score": row.get("score"), "score_decision": row.get("score_decision"),
        "filter_status": row.get("filter_status"), "resume": row.get("resume"),
        "review_state": row.get("review_state"), "review_reason": row.get("review_reason"),
        "review_notes": row.get("review_notes"),
        "application_state": row.get("application_state"),
        "global_application_state": row.get("application_state"),
        "application_note": row.get("application_note"),
        "decision": row.get("decision"), "decision_reason": row.get("decision_reason"),
        "job_group_key": row.get("group_key") or item.get("job_group_key", ""),
        "channel_key": row.get("channel_key") or item.get("application_channel", ""),
        "channel_type": row.get("channel_type") or item.get("application_channel_type", ""),
    })
    return item


def recalculate_track(
    store: Store,
    track: str,
    *,
    search: Mapping[str, Any],
    profile: Mapping[str, Any],
    policy: Mapping[str, Any] | None = None,
    sources: Iterable[str] | None = None,
    accounts: Mapping[str, str] | None = None,
    apply_changes: bool = True,
) -> dict[str, Any]:
    """Recompute every stored track row with the current scanner/decision code.

    ``apply_changes=False`` is a strict read-only dry run: it never opens a
    write transaction and never touches the database.  The return value is a
    detailed diff (transition matrix, unblocked counts, sample transitions)
    plus the list of concrete updates an applying run would persist.
    """
    from collections import Counter

    from .decision import recalculate_decision

    kwargs: dict[str, Any] = {}
    if sources is not None:
        kwargs["sources"] = list(sources)
    if accounts is not None:
        kwargs["accounts"] = dict(accounts)
    rows = store.recalculation_rows(track, **kwargs)
    days = int(search.get("days", 30) or 30)
    cutoff = datetime.now(UTC) - timedelta(days=days)

    transitions: Counter[tuple[str, str]] = Counter()
    examples_apply: list[dict[str, Any]] = []
    examples_review: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    metrics: dict[str, dict[str, int]] = {
        "stuck_approved_ready_reject": {"total": 0, "unblocked": 0, "moved_to_review": 0},
        "stale_salary_possible_below": {"total": 0, "opened": 0},
        "needs_manual_reapproval": {"total": 0, "resolved": 0},
    }

    def _salary_top(payload_raw: Any) -> int:
        try:
            payload = json.loads(payload_raw or "{}")
        except (TypeError, ValueError):
            return 0
        salary = payload.get("salary") if isinstance(payload, dict) else None
        if not isinstance(salary, dict):
            return 0
        values = []
        for key in ("from", "to"):
            try:
                if salary.get(key) is not None:
                    values.append(int(salary[key]))
            except (TypeError, ValueError):
                continue
        return max(values or [0])

    def _sample(bucket: list[dict[str, Any]], row: Mapping[str, Any],
                decision: str, reason: str) -> None:
        if len(bucket) >= 10:
            return
        bucket.append({
            "track": track, "source": row.get("source"),
            "id": str(row.get("vacancy_id") or ""),
            "title": str(row.get("title") or "")[:120],
            "old_decision": str(row.get("decision") or "") or "(empty)",
            "new_decision": decision,
            "reason": reason[:160],
            "score": int(row.get("score") or 0),
        })

    for row in rows:
        item = _recalc_row_to_item(row)
        source = str(row.get("source") or "")
        fresh = _prepare_scored_items(
            [item], source=source, profile=dict(profile), search=dict(search),
            cutoff=cutoff, track_resume=str(profile.get("resume") or ""), track=track,
        )[0]
        decision = recalculate_decision(
            row, fresh, search=search, profile=profile, policy=policy,
        )
        old_decision = str(row.get("decision") or "").upper()
        old_review = str(row.get("review_state") or "UNREVIEWED").upper()
        new_decision = decision.action
        new_review = old_review
        if old_review == "APPROVED":
            # Keep an approval only when the fresh verdict is still sendable or
            # the block is a terminal channel/workflow fact.  A negative
            # relevance verdict demotes a stale approval to UNREVIEWED so the
            # row returns to review instead of staying stuck.
            if (new_decision in {"APPLIED", "APPLY", "BLOCKED"}
                    or decision.reason_code == "approved_awaiting_recalculate"):
                new_review = "APPROVED"
            else:
                new_review = "UNREVIEWED"
        transitions[(old_decision or "(empty)", new_decision)] += 1
        if old_decision == "REJECT" and new_decision == "APPLY":
            _sample(examples_apply, row, new_decision, decision.reason)
        elif old_decision == "REJECT" and new_decision == "REVIEW":
            _sample(examples_review, row, new_decision, decision.reason)

        app_state = str(row.get("application_state") or "").upper()
        if (old_review == "APPROVED" and app_state == "READY_TO_APPLY"
                and old_decision == "REJECT"):
            metrics["stuck_approved_ready_reject"]["total"] += 1
            if new_decision in {"APPLY", "APPLIED"}:
                metrics["stuck_approved_ready_reject"]["unblocked"] += 1
            else:
                metrics["stuck_approved_ready_reject"]["moved_to_review"] += 1
        try:
            old_reasons = json.loads(row.get("filter_reasons_json") or "[]")
        except (TypeError, ValueError):
            old_reasons = []
        if ("salary:possible_below_threshold" in old_reasons
                and _salary_top(row.get("payload_json")) >= 80000):
            metrics["stale_salary_possible_below"]["total"] += 1
            if "salary:possible_below_threshold" not in fresh.get("filter_reasons", []):
                metrics["stale_salary_possible_below"]["opened"] += 1
        if (old_review == "APPROVED"
                and str(row.get("review_reason") or "") == AUTO_APPROVAL_REASON
                and old_decision != "APPLY"):
            # Match doctor's definition: the payload's auto_apply_eligible is
            # not exactly 1 (i.e. it is missing/false/null).
            payload_eligible = item.get("auto_apply_eligible")
            eligible_flag = 1 if payload_eligible is True or payload_eligible == 1 else 0
            if eligible_flag != 1:
                metrics["needs_manual_reapproval"]["total"] += 1
                if new_decision == "APPLY" or new_review != "APPROVED":
                    metrics["needs_manual_reapproval"]["resolved"] += 1

        updates.append({
            "account": row.get("account"), "source": source,
            "vacancy_id": str(row.get("vacancy_id") or ""), "track": track,
            "score": int(fresh.get("score") or 0),
            "score_decision": str(fresh.get("score_decision") or "unknown"),
            "filter_status": str(fresh.get("filter_status") or "unknown"),
            "reasons": list(fresh.get("reasons") or []),
            "problems": list(fresh.get("problems") or []),
            "filter_reasons": list(fresh.get("filter_reasons") or []),
            "review_state": new_review,
            # A demoted stale approval no longer carries its old auto-approval
            # reason; the fresh decision's reason becomes the useful audit trail.
            "review_reason": (
                str(row.get("review_reason") or "")
                if new_review == "APPROVED"
                else decision.reason_code + (
                    f": {decision.reason}" if decision.reason else "")
            ),
            "decision": new_decision,
            "decision_reason": decision.reason_code + (
                f": {decision.reason}" if decision.reason else ""),
            "old_decision": old_decision,
            "old_review_state": old_review,
        })

    written = store.apply_recalculation(updates) if apply_changes else 0
    return {
        "track": track,
        "rows": len(rows),
        "written": written,
        "dry_run": not apply_changes,
        "transitions": {f"{old} -> {new}": n for (old, new), n in transitions.most_common()},
        "examples_reject_to_apply": examples_apply,
        "examples_reject_to_review": examples_review,
        "metrics": metrics,
        "updates": updates,
    }
