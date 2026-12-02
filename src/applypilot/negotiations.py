from __future__ import annotations

import json
import os
import random
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

from .browser import real_user_agent
from .storage import Store


class SyncError(RuntimeError):
    """Read-only синхронизация статусов не смогла получить достоверный snapshot."""


NEGOTIATIONS_URL = "https://hh.ru/applicant/negotiations"
# HH's default view is ``filterInUse: active`` and hides archived responses.
# ``active_and_archived`` returns both, so a complete sync sees every response.
NEGOTIATIONS_FILTER = "active_and_archived"
PAGE_PAUSE_SECONDS = 0.8

STATUS_MAP = {
    "INVITATION": "invitation",
    "DISCARD": "discard",
    "PHONE_INTERVIEW": "phone_interview",
    "INTERVIEW": "interview",
}


def _initial_state(html: str) -> dict[str, Any] | None:
    tag = BeautifulSoup(html, "html.parser").find("template", id="HH-Lux-InitialState")
    if not tag:
        return None
    try:
        return json.loads(tag.decode_contents())
    except json.JSONDecodeError:
        return None


def _cookies(state_path: Path) -> list[dict[str, Any]]:
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return [cookie for cookie in data.get("cookies", []) if cookie.get("name") and cookie.get("value")]


def _parse_topics(state: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(state, Mapping):
        raise SyncError("invalid negotiation state structure")
    negotiations = state.get("applicantNegotiations")
    if not isinstance(negotiations, Mapping):
        raise SyncError("invalid applicantNegotiations structure")
    if "topicList" not in negotiations or not isinstance(negotiations["topicList"], list):
        raise SyncError("invalid topicList structure")
    topics = negotiations["topicList"]
    rows = []
    for topic in topics:
        if not isinstance(topic, Mapping):
            raise SyncError("invalid negotiation topic structure")
        vacancy_id = str(topic.get("vacancyId") or "").strip()
        if not vacancy_id:
            raise SyncError("invalid negotiation topic vacancy id")
        last_state = str(topic.get("lastState") or "")
        status = STATUS_MAP.get(last_state)
        if not status and last_state == "RESPONSE":
            status = "viewed" if topic.get("viewedByOpponent") else "not_viewed"
        resume = ""
        for key in ("resumeTitle", "resumeName", "selectedResume", "resume"):
            value = topic.get(key)
            if isinstance(value, Mapping):
                value = value.get("title") or value.get("name") or value.get("resumeTitle")
            if isinstance(value, str) and value.strip():
                resume = value.strip()
                break
        rows.append({
            "vacancy_id": vacancy_id,
            "id": str(topic.get("id") or ""),
            "status": status or last_state or "unknown",
            "name": str(topic.get("vacancyName") or ""),
            "company": str(topic.get("companyName") or ""),
            "resume": resume,
            "updated_at": str(topic.get("lastModified") or ""),
        })
    return rows


def sync_statuses(state_path: Path, store: Store, account: str = "default",
                  max_pages: int | None = None, timeout: float = 20.0,
                  proxy_url: str | None = None) -> list[dict[str, Any]]:
    """Read HH application statuses without reading or posting chat messages."""
    if proxy_url is None and os.getenv("APPLYPILOT_HH_INTERFACE", "").strip():
        from .direct_network import hh_proxy
        with hh_proxy() as active_proxy:
            return sync_statuses(
                state_path, store, account, max_pages, timeout, proxy_url=active_proxy,
            )
    client: requests.Session | None = None
    try:
        if max_pages is not None and max_pages < 1:
            raise SyncError("max_pages must be positive")
        client = requests.Session()
        if proxy_url:
            client.trust_env = False
            client.proxies.update({"http": proxy_url, "https": proxy_url})
        for cookie in _cookies(state_path):
            client.cookies.set(cookie["name"], cookie["value"], domain=cookie.get("domain", ".hh.ru"),
                              path=cookie.get("path", "/"))
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        page_rows: list[dict[str, Any]] = []
        expected_total = 0
        pages_fetched = 0
        has_next = True
        pagination_stalled = False
        page = 0
        while max_pages is None or pages_fetched < max_pages:
            response = client.get(
                NEGOTIATIONS_URL,
                params={"page": page, "filter": NEGOTIATIONS_FILTER},
                timeout=timeout,
                headers={
                    "User-Agent": real_user_agent(),
                    "Accept-Language": "ru-RU,ru;q=0.9",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            if response.status_code in {403, 429}:
                raise SyncError(f"HTTP {response.status_code}: access limited")
            if response.status_code != 200:
                raise SyncError(f"HTTP {response.status_code}: {response.reason}")
            state = _initial_state(response.text)
            if state is None:
                if "captcha" in response.text.lower():
                    raise SyncError("CAPTCHA detected")
                raise SyncError("HH-Lux-InitialState not found")
            page_rows = _parse_topics(state)
            pages_fetched += 1
            negotiations = state.get("applicantNegotiations")
            negotiations = negotiations if isinstance(negotiations, Mapping) else {}
            total = negotiations.get("total")
            if isinstance(total, int) and total >= 0:
                expected_total = total
            elif isinstance(total, str) and total.isdigit():
                expected_total = int(total)
            paging = negotiations.get("paging")
            if isinstance(paging, Mapping):
                next_page = paging.get("next")
                has_next = bool(
                    isinstance(next_page, Mapping) and not next_page.get("disabled")
                )
            page_ids = tuple(row["vacancy_id"] for row in page_rows)
            if page_ids and page_ids in seen_pages:
                # HH ignored the page parameter: keep what we already read and
                # stop instead of looping or guessing the remaining pages.
                pagination_stalled = True
                break
            seen_pages.add(page_ids)
            for row in page_rows:
                if row["vacancy_id"] not in seen_ids:
                    seen_ids.add(row["vacancy_id"])
                    rows.append(row)
            if not page_rows:
                break
            if isinstance(paging, Mapping) and not has_next:
                break
            page += 1
            if max_pages is None or pages_fetched < max_pages:
                time.sleep(PAGE_PAUSE_SECONDS + random.uniform(0, 0.4))
        truncated = bool(
            pagination_stalled
            or (max_pages is not None and pages_fetched >= max_pages and page_rows and has_next)
            or (expected_total and len(rows) < expected_total)
        )
        snapshot_status = "truncated" if truncated else ("ok" if rows else "empty")
        store.replace_negotiation_statuses(
            rows,
            account,
            complete=not truncated,
            snapshot_status=snapshot_status,
        )
        return rows
    except (requests.RequestException, OSError, json.JSONDecodeError) as exc:
        store.save_sync_snapshot("hh.ru", "network_error", 0, str(exc)[:240], account=account)
        raise SyncError(f"network error: {exc}") from exc
    except SyncError as exc:
        store.save_sync_snapshot("hh.ru", "error", 0, str(exc), account=account)
        raise
    finally:
        if client is not None:
            client.close()


def sync(*_args, **_kwargs) -> str:
    return "use sync_statuses with an authenticated storage state; chat/messages are disabled"