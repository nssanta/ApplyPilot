"""Stage 1 regressions for the HH scanner: salary inheritance, enrichment queue,
pagination and the daily-cycle default source set.

The enrichment cases use real ``payload_json`` rows copied from the production
HH table (public fields only: title, area, salary, experience, work format and
publication time; no employer names, chats or personal data). They keep the test
grounded in the real temporary-snippet shape rather than a hand-built mock.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from applypilot import parser
from applypilot.campaigns import run_campaign
from applypilot.config import AppConfig, effective_search, merge_policy_salary
from applypilot.daily_run import _sources
from applypilot.parser import enrich_items
from applypilot.scoring import prioritize_for_enrichment

ROOT = Path(__file__).resolve().parents[1]
CALIBRATED = ROOT / "private/config/search-ai-hh-calibrated.toml"


# ---------------------------------------------------------------------------
# [salary] inheritance from operating-policy.toml
# ---------------------------------------------------------------------------


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_salary_is_inherited_from_operating_policy_when_search_omits_it(tmp_path):
    _write(tmp_path, "private/config/operating-policy.toml", """
[salary]
currency = "RUR"
from = 80000
open_range_min = 75000
missing = "include"
policy = "possible"
""")
    search_path = _write(tmp_path, "private/config/search.toml", """
queries = ["Python LLM"]
max_pages = 5
""")
    config = AppConfig(tmp_path, tmp_path / "data", tmp_path / "profile.toml", search_path)

    salary = config.load_search()["salary"]

    assert salary["from"] == 80000
    assert salary["currency"] == "RUR"
    assert salary["missing"] == "include"
    # Extra policy-only fields survive so screening thresholds are not lost.
    assert salary["open_range_min"] == 75000


def test_explicit_search_salary_wins_field_by_field_over_policy(tmp_path):
    _write(tmp_path, "private/config/operating-policy.toml", """
[salary]
currency = "RUR"
from = 80000
missing = "include"
""")
    search_path = _write(tmp_path, "private/config/search.toml", """
queries = ["Python"]
[salary]
from = 150000
currency = "USD"
""")
    config = AppConfig(tmp_path, tmp_path / "data", tmp_path / "profile.toml", search_path)

    salary = config.load_search()["salary"]

    assert salary["from"] == 150000  # explicit value is not overridden
    assert salary["currency"] == "USD"
    assert salary["missing"] == "include"  # still inherited from policy


def test_merge_policy_salary_defaults_are_stable():
    assert merge_policy_salary({}, None) == {}
    merged = merge_policy_salary({"queries": ["x"]}, {"from": 90000})
    assert merged["salary"]["from"] == 90000
    assert merged["salary"]["currency"] == "RUR"
    assert merged["queries"] == ["x"]


# ---------------------------------------------------------------------------
# prioritize_for_enrichment on real HH provisional payloads
# ---------------------------------------------------------------------------

# Real HH provisional cards (``description_status="provisional"`` with an empty
# body). Technical roles must reach the detail queue; obvious non-IT junk must
# not spend detail budget.
REAL_KEEP = [
    {"id": "138478077", "name": "Data Scientist (ML / AI Agents / LangGraph)",
     "description_status": "provisional", "experience": "between3And6",
     "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-14T13:55:03.827+03:00", "area": "Москва", "description": ""},
    {"id": "137637713",
     "name": "AI Automation Engineer / AI-оркестратор/ Инженер по AI - автоматизации",
     "description_status": "provisional",
     "salary": {"currency": "RUR", "from": None, "to": 100000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-09-22T12:32:53.365+03:00", "area": "Москва", "description": ""},
    {"id": "138393519", "name": "Senior ML Engineer (banking)",
     "description_status": "provisional", "experience": "moreThan6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-12T16:59:01.338+03:00", "area": "Москва", "description": ""},
    {"id": "137622470", "name": "Junior Python-разработчик",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 60000, "to": 90000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-09-22T09:27:24.127+03:00", "area": "Ростов-на-Дону", "description": ""},
    {"id": "138423765", "name": "Fullstack-разработчик (автоматизация бизнеса)",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 50000, "to": 50000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-13T12:43:07.484+03:00", "area": "Тула", "description": ""},
    {"id": "135721860", "name": "Инженер по машинному обучению",
     "description_status": "provisional", "experience": "between1And3",
     "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-20T09:48:39.178+03:00", "area": "Москва", "description": ""},
    {"id": "139861238",
     "name": "Junior AI Product Engineer (Agentic AI)/Программист мультиагентных систем",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 50000, "to": 60000},
     "experience": "noExperience", "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-25T20:26:03.207+03:00", "area": "Москва", "description": ""},
    {"id": "138556114",
     "name": "Старший разработчик по машинному обучению [xOps, МТС Веб Сервисы]",
     "description_status": "provisional", "experience": "between3And6",
     "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-16T14:01:25.934+03:00", "area": "Москва", "description": ""},
    {"id": "137921242",
     "name": "Разработчик AI-автоматизации (Python, LLM), разработчик чат-ботов",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 2000, "to": 50000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-09-29T17:16:32.807+03:00", "area": "Гусь-Хрустальный", "description": ""},
    {"id": "136305513", "name": "Ведущий разработчик AI-агентов (.NET fullstack)",
     "description_status": "provisional", "experience": "moreThan6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-23T12:05:05.573+03:00", "area": "Москва", "description": ""},
    {"id": "138410511", "name": "Младший AI-разработчик сайтов / специалист по Claude Code",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 50000, "to": 60000},
     "experience": "noExperience", "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-09T09:30:42.991+03:00", "area": "Москва", "description": ""},
    {"id": "138523598", "name": "Специалист/инженер по искусственному интеллекту",
     "description_status": "provisional",
     "salary": {"currency": "RUR", "from": 100000, "to": 200000},
     "experience": "noExperience", "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-15T15:28:44.098+03:00", "area": "Москва", "description": ""},
    {"id": "138726112", "name": "Разработчик полного цикла (корпоративные приложения и ИИ)",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 200000, "to": None},
     "experience": "moreThan6", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-21T21:39:17.534+03:00", "area": "Москва", "description": ""},
]

REAL_NOISE = [
    {"id": "138183195", "name": "Агент по недвижимости (новостройки бизнес - премиум класса)",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 650000, "to": None},
     "experience": "between1And3", "work_format": ["on_site", "remote"], "is_remote": True,
     "published": "2026-11-02T16:31:15.855+03:00", "area": "Москва", "description": ""},
    {"id": "138022001", "name": "Link builder", "description_status": "provisional",
     "experience": "between3And6", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-25T16:28:41.184+03:00", "area": "Москва", "description": ""},
    {"id": "138504014", "name": "CMO AI-native B2B", "description_status": "provisional",
     "salary": {"currency": "RUR", "from": 300000, "to": None}, "experience": "between3And6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-15T09:48:48.776+03:00", "area": "Москва", "description": ""},
    {"id": "138419159", "name": "Специалист по договорной работе",
     "description_status": "provisional", "experience": "between1And3",
     "work_format": ["on_site", "remote", "hybrid"], "is_remote": True,
     "published": "2026-10-13T11:36:54.324+03:00", "area": "Екатеринбург", "description": ""},
    {"id": "138385175", "name": "Менеджер по продажам / Амбассадор",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 150000, "to": 300000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-12T14:45:28.547+03:00", "area": "Москва", "description": ""},
    {"id": "138223154", "name": "Специалист по Яндекс.Директ / Директолог",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 120000, "to": 150000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-31T15:17:54.958+03:00", "area": "Москва", "description": ""},
    {"id": "138184502", "name": "Координатор производства детских AI-книг",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 50000, "to": 70000},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-02T16:58:45.572+03:00", "area": "Нижний Новгород", "description": ""},
    {"id": "138592158", "name": "Ведущий специалист по управлению клиническими данными",
     "description_status": "provisional", "experience": "between1And3",
     "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-19T09:18:42.457+03:00", "area": "Москва", "description": ""},
    {"id": "138618045", "name": "Специалист по мониторингу платёжного трафика",
     "description_status": "provisional", "experience": "between1And3",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-19T15:10:53.184+03:00", "area": "Москва", "description": ""},
    {"id": "137902425", "name": "Senior IT Sourcer", "description_status": "provisional",
     "salary": {"currency": "RUR", "from": 90000, "to": 130000}, "experience": "between3And6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-26T11:41:53.617+03:00", "area": "Москва", "description": ""},
    {"id": "137704733", "name": "Тестировщик ПО (QA Engineer)", "description_status": "provisional",
     "experience": "between3And6", "work_format": ["on_site", "remote", "hybrid"],
     "is_remote": True, "published": "2026-10-20T14:39:45.746+03:00",
     "area": "Москва", "description": ""},
    {"id": "138254748", "name": "Программист 1С", "description_status": "provisional",
     "salary": {"currency": "RUR", "from": None, "to": 300000}, "experience": "between3And6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-26T11:54:47.476+03:00", "area": "Москва", "description": ""},
    {"id": "138599982", "name": "Бизнес-аналитик", "description_status": "provisional",
     "experience": "between3And6", "work_format": ["remote", "hybrid"], "is_remote": True,
     "published": "2026-10-19T11:14:49.679+03:00", "area": "Москва", "description": ""},
    {"id": "138627757", "name": "Менеджер по продажам ИИ-решения (B2B)",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 150000, "to": None},
     "experience": "between1And3", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-19T19:01:07.795+03:00", "area": "Санкт-Петербург", "description": ""},
    {"id": "138167799", "name": "IT-копирайтер (B2B SaaS)", "description_status": "provisional",
     "experience": "between3And6", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-27T12:05:40.414+03:00", "area": "Москва", "description": ""},
    {"id": "137808554", "name": "ИИ инженер / Технический маркетолог",
     "description_status": "provisional", "salary": {"currency": "RUR", "from": 150000, "to": 200000},
     "experience": "between3And6", "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-22T18:28:09.681+03:00", "area": "Москва", "description": ""},
    {"id": "137771485", "name": "Юрист-бизнес-партнер AI-native (Legal BP AI)",
     "description_status": "provisional", "experience": "moreThan6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-10-21T22:59:04.930+03:00", "area": "Москва", "description": ""},
    {"id": "134087538", "name": "Social Creative Producer (SMM)",
     "description_status": "provisional", "experience": "between1And3",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-29T11:10:36.179+03:00", "area": "Москва", "description": ""},
    {"id": "138530538", "name": "Арт-директор (AI в дизайне)",
     "description_status": "provisional", "experience": "between3And6",
     "work_format": ["remote"], "is_remote": True,
     "published": "2026-11-11T18:21:09.898+03:00", "area": "Москва", "description": ""},
]


def _calibrated_profile() -> dict:
    if not CALIBRATED.is_file():
        pytest.skip("private calibrated search config is not present")
    config = AppConfig(ROOT, ROOT / "private/data", ROOT / "private/config/profile-ai.toml",
                       CALIBRATED)
    search = effective_search(config.load_search())
    return {**config.load_profile(), "search": search, "rescore": True}


def test_real_provisional_technical_cards_reach_the_enrichment_queue():
    profile = _calibrated_profile()

    selected = prioritize_for_enrichment(REAL_KEEP, profile, limit=1000)
    selected_ids = {candidate.id for candidate in selected}

    expected = {item["id"] for item in REAL_KEEP}
    assert selected_ids == expected, sorted(expected - selected_ids)


def test_real_provisional_junk_does_not_spend_detail_budget():
    profile = _calibrated_profile()

    selected = prioritize_for_enrichment(REAL_NOISE, profile, limit=1000)
    selected_ids = {candidate.id for candidate in selected}

    # Every card here is an obvious non-target role; none should be enriched.
    assert selected_ids == set(), sorted(selected_ids)


def test_mixed_real_payload_queue_keeps_technical_and_drops_junk():
    profile = _calibrated_profile()
    items = [*REAL_KEEP, *REAL_NOISE]

    selected = prioritize_for_enrichment(items, profile, limit=1000)
    selected_ids = {candidate.id for candidate in selected}

    assert len(items) >= 20  # the test set is broad enough to be meaningful
    assert {item["id"] for item in REAL_KEEP} <= selected_ids
    assert not ({item["id"] for item in REAL_NOISE} & selected_ids)


def test_provisional_item_with_only_title_killers_is_not_dropped():
    """The old bug: title-only role killers emptied the queue (9/600)."""
    profile = {
        "search": {
            "required_role_terms": ["engineer", "developer"],
            "title_role_terms": ["ai", "llm"],
            "role_terms": ["python"],
        },
        "rescore": True,
    }
    item = {"id": "9", "name": "Python Automation Specialist",
            "description": "", "description_status": "provisional"}

    assert [candidate.id for candidate in prioritize_for_enrichment([item], profile)] == ["9"]


def test_coarse_prefilter_keeps_short_noise_words_inside_real_titles():
    """``lead``/``owner``/``доступ`` must match words, not prefixes."""
    profile = {
        "search": {
            "required_role_terms": ["engineer", "developer", "разработчик"],
            "title_role_terms": ["ai"],
            "role_terms": ["python", "backend", "api"],
        },
        "rescore": True,
    }
    items = [
        {"id": "access", "name": "Python-разработчик API для доступа к данным",
         "description": "", "description_status": "provisional"},
        {"id": "ownership",
         "name": "Backend Developer (ownership of billing services)",
         "description": "", "description_status": "provisional"},
        {"id": "leading", "name": "AI Engineer, leading model evaluation",
         "description": "", "description_status": "provisional"},
    ]

    selected = prioritize_for_enrichment(items, profile, limit=1000)

    assert {candidate.id for candidate in selected} == {"access", "ownership", "leading"}


# ---------------------------------------------------------------------------
# HH pagination: drain to max_pages / end of listing
# ---------------------------------------------------------------------------


class _HhResponse:
    def __init__(self, state: dict) -> None:
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self.text = (
            '<template id="HH-Lux-InitialState">' + json.dumps(state) + "</template>"
        )


class _HhClient:
    """Fake HH list endpoint: returns ``per_page`` rows per page up to ``total``."""

    def __init__(self, per_page: int, total: int | None, tracker: list[int]) -> None:
        self.per_page = per_page
        self.total = total
        self.tracker = tracker

    def get(self, _url: str, params: dict | None = None, **_kwargs) -> _HhResponse:
        page = int((params or {}).get("page", 0))
        self.tracker.append(page)
        count = self.per_page
        if self.total is not None:
            count = max(0, min(self.per_page, self.total - page * self.per_page))
        vacancies = [
            {"vacancyId": f"p{page}-{index}", "name": "Python Backend Developer",
             "employer": {"visibleName": "Acme"}, "area": {"name": "Москва"},
             "publicationTime": "2026-11-30T10:00:00+03:00"}
            for index in range(count)
        ]
        state = {"vacancySearchResult": {"vacancies": vacancies}}
        if self.total is not None:
            state["vacancySearchResult"]["totalResults"] = self.total
        return _HhResponse(state)

    def close(self) -> None:
        pass


class _HhPageSequenceClient:
    """Fake HH endpoint with an explicit item count for each page."""

    def __init__(self, page_counts: list[int], total: int | None,
                 tracker: list[int]) -> None:
        self.page_counts = page_counts
        self.total = total
        self.tracker = tracker

    def get(self, _url: str, params: dict | None = None, **_kwargs) -> _HhResponse:
        page = int((params or {}).get("page", 0))
        self.tracker.append(page)
        count = self.page_counts[page] if page < len(self.page_counts) else 0
        vacancies = [
            {"vacancyId": f"p{page}-{index}", "name": "Python Backend Developer",
             "employer": {"visibleName": "Acme"}, "area": {"name": "Москва"},
             "publicationTime": "2026-11-30T10:00:00+03:00"}
            for index in range(count)
        ]
        state = {"vacancySearchResult": {"vacancies": vacancies}}
        if self.total is not None:
            state["vacancySearchResult"]["totalResults"] = self.total
        return _HhResponse(state)

    def close(self) -> None:
        pass


def _run_paginated_scan(monkeypatch, tmp_path, per_page, total, max_pages=5,
                        page_counts=None):
    tracker: list[int] = []
    client = (_HhPageSequenceClient(page_counts, total, tracker)
              if page_counts is not None else _HhClient(per_page, total, tracker))
    monkeypatch.setattr(parser.requests, "Session", lambda: client)
    monkeypatch.setattr(parser.time, "sleep", lambda *_args: None)
    config = AppConfig(tmp_path, tmp_path / "data", tmp_path / "profile.toml",
                       tmp_path / "search.toml")
    config.data_dir.mkdir(parents=True, exist_ok=True)
    profile = {"account": "default", "professional": {"skills": ["python"]},
               "resume": "Python"}
    search = {
        "queries": ["Python Backend"], "areas": [113], "max_pages": max_pages,
        "request_budget": 600, "details_limit": 0, "days": 30, "only_remote": True,
        "sort_mode": "newest", "allow_description_role_match": True,
        "salary": {"from": 0, "missing": "include"},
    }
    result = run_campaign(config, "backend", profile, search, days=30, sort_mode="newest")
    return tracker, result


def test_hh_pagination_reads_every_page_up_to_max_pages(monkeypatch, tmp_path):
    tracker, result = _run_paginated_scan(monkeypatch, tmp_path, per_page=50, total=300)

    assert sorted(tracker) == [0, 1, 2, 3, 4]
    assert result["summary"]["items"] == 250
    # The listing still has data behind the window, so truncation is honest.
    assert result["status"] == "truncated"
    assert result["covered_query_count"] == 1
    assert result["uncovered_queries"] == []


def test_hh_pagination_with_small_pages_does_not_stop_after_page_one(monkeypatch, tmp_path):
    """HH may serve fewer than 50 items per page; that must not end the scan."""
    tracker, result = _run_paginated_scan(monkeypatch, tmp_path, per_page=20, total=300)

    assert sorted(tracker) == [0, 1, 2, 3, 4]
    assert result["summary"]["items"] == 100


def test_hh_pagination_no_false_truncation_when_listing_is_drained(monkeypatch, tmp_path):
    # Two pages of 20 exactly cover the 40 results: completion is not truncation.
    tracker, result = _run_paginated_scan(monkeypatch, tmp_path, per_page=20, total=40)

    assert tracker == [0, 1]
    assert result["summary"]["items"] == 40
    assert result["status"] == "ok"


def test_hh_pagination_single_page_listing_is_not_truncated(monkeypatch, tmp_path):
    tracker, result = _run_paginated_scan(monkeypatch, tmp_path, per_page=50, total=50)

    assert tracker == [0]
    assert result["status"] == "ok"
    assert result["summary"]["items"] == 50


def test_scan_many_uses_observed_page_size_not_a_hardcoded_50(monkeypatch):
    calls: list[int] = []

    def fake_scan(_query, _area, page, *_args, **_kwargs):
        calls.append(page)
        rows = [{"id": f"{page}-{index}"} for index in range(20)]
        return parser.ScanResult(rows, "ok", "hh.ru", total=100)

    monkeypatch.setattr(parser, "scan", fake_scan)
    _items, segments = parser.scan_many(["Python"], [113], max_pages=5, pause_seconds=0)

    assert calls == [0, 1, 2, 3, 4]
    assert segments[0].pages == 5
    assert segments[0].status == "ok"  # 5 pages of 20 exactly drained 100


def test_hh_pagination_does_not_stop_on_a_short_page_before_total(monkeypatch, tmp_path):
    """HH returned 48 after 50, but totalResults still had 633 rows."""
    tracker, result = _run_paginated_scan(
        monkeypatch, tmp_path, per_page=50, total=633,
        max_pages=5, page_counts=[50, 50, 50, 48, 50],
    )

    assert tracker == [0, 1, 2, 3, 4]
    assert result["summary"]["items"] == 248
    assert result["status"] == "truncated"
    assert all(segment["status"] == "truncated" for segment in result["segments"])


def test_hh_pagination_short_final_page_that_reaches_total_is_ok(monkeypatch, tmp_path):
    tracker, result = _run_paginated_scan(
        monkeypatch, tmp_path, per_page=50, total=148,
        max_pages=5, page_counts=[50, 50, 48],
    )

    assert tracker == [0, 1, 2]
    assert result["summary"]["items"] == 148
    assert result["status"] == "ok"
    assert all(segment["status"] == "ok" for segment in result["segments"])


# ---------------------------------------------------------------------------
# Enrichment stops carefully on 403 / 429 / captcha
# ---------------------------------------------------------------------------


class _StatusResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.text = text


class _StatusClient:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.calls = 0

    def get(self, _url: str, **_kwargs) -> _StatusResponse:
        self.calls += 1
        return _StatusResponse(self.status_code, self.text)


@pytest.mark.parametrize(
    ("status", "expected_calls"),
    [(403, 1), (429, 2)],  # 403 stops at once; 429 gets one backoff retry, then stops
)
def test_enrichment_stops_after_access_block(status, expected_calls):
    client = _StatusClient(status)
    items = [{"id": str(index), "url": f"https://hh.ru/vacancy/{index}"}
             for index in range(1, 6)]

    enrich_items(items, limit=5, session=client)

    # The block is not hammered across every card: the rest are marked blocked.
    assert client.calls == expected_calls
    assert items[0]["description_status"] == f"http_{status}"
    assert all(item["description_status"] == "blocked" for item in items[1:])


def test_enrichment_stops_on_captcha_response():
    client = _StatusClient(200, "<html>Подтвердите, что вы не робот</html>")
    items = [{"id": "1", "url": "https://hh.ru/vacancy/1"},
             {"id": "2", "url": "https://hh.ru/vacancy/2"}]

    _items, errors = enrich_items(items, limit=2, session=client)

    assert client.calls == 1
    assert items[0]["description_status"] == "captcha"
    assert items[1]["description_status"] == "blocked"
    assert any("captcha" in error for error in errors)


def test_hh_i18n_captcha_bootstrap_does_not_hide_a_real_description():
    """Live HH pages embed ``error.signup.captcha.invalid`` in the bootstrap."""
    html = """
    <!doctype html><html><head><title>Python-разработчик — hh.ru</title></head><body>
    <template id="HH-Lux-InitialState">{"i18n":
      {"error.signup.captcha.invalid": "Подтвердите, что вы не робот"},
      "vacancyId": 138000001}</template>
    <script>window.__I18N__ = {"error.signup.captcha.invalid":
      "Подтвердите, что вы не робот"};</script>
    <h1 data-qa="vacancy-title">Python-разработчик</h1>
    <div data-qa="vacancy-description">Разрабатывать сервисы на Python и FastAPI,
      проектировать API и интеграции с внешними системами.</div>
    </body></html>
    """
    client = _StatusClient(200, html)
    items = [{"id": "1", "url": "https://hh.ru/vacancy/1"},
             {"id": "2", "url": "https://hh.ru/vacancy/2"}]

    _items, errors = enrich_items(items, limit=2, session=client)

    assert items[0]["description_status"] == "ok"
    assert "FastAPI" in items[0]["description"]
    assert items[1]["description_status"] == "ok"  # the pass is not cut short
    assert client.calls == 2
    assert not any("captcha" in error for error in errors)


def test_enrichment_marks_a_real_captcha_stub_without_description():
    html = """
    <html><head><title>Доступ ограничен</title></head><body>
    <h1>Подтвердите, что вы не робот</h1>
    <form action="/captcha" method="post"></form>
    </body></html>
    """
    client = _StatusClient(200, html)
    items = [{"id": "1", "url": "https://hh.ru/vacancy/1"},
             {"id": "2", "url": "https://hh.ru/vacancy/2"}]

    _items, errors = enrich_items(items, limit=2, session=client)

    assert client.calls == 1
    assert items[0]["description_status"] == "captcha"
    assert items[1]["description_status"] == "blocked"
    assert any("captcha" in error for error in errors)


# ---------------------------------------------------------------------------
# Default source set for the daily cycle
# ---------------------------------------------------------------------------


def test_daily_cycle_defaults_exclude_dead_sources_but_keep_manual_ones():
    from applypilot.multisource import DEFAULT_SOURCES, DISABLED_DEFAULT_SOURCES

    defaults = _sources([])

    assert set(DEFAULT_SOURCES) <= set(defaults)
    assert "hh.ru" in defaults
    for dead in DISABLED_DEFAULT_SOURCES:
        assert dead not in defaults


def test_daily_cycle_accepts_an_explicit_dead_source():
    assert _sources(["yandex.ru/jobs"]) == ["yandex.ru/jobs"]
    assert _sources(["dreamjob.ru"]) == ["dreamjob.ru"]
