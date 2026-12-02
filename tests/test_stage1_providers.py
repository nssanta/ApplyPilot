"""Stage 1 regression tests on real saved public source pages.

These tests intentionally read the real HTML captures in
``private/research/sources_2026-10-22`` (no network, no cookies) instead of
hand-built mocks, so a selector regression is caught against the actual layout.
A couple of small focused cases cover the live-only English locale and the
transient-retry path that cannot be captured statically.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from applypilot.config import AppConfig
from applypilot.multisource import (
    DEFAULT_SOURCES,
    DISABLED_DEFAULT_SOURCES,
    SOURCE_LABELS,
    scan_source,
)
from applypilot.providers import default_registry
from applypilot.providers.geekjob import GeekJobProvider
from applypilot.providers.geekjob import _fetch as geekjob_fetch
from applypilot.providers.getmatch import GetMatchProvider, _fixture_url
from applypilot.providers.habr import HabrProvider
from applypilot.storage import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "private/research/sources_2026-10-22"
PUBLIC_FIXTURES = ROOT / "tests/fixtures/public"

GETMATCH_SITEMAP = FIXTURES / "getmatch_sitemap_sample.xml"
GETMATCH_DETAILS = (
    FIXTURES / "getmatch_active_llm.html",
    FIXTURES / "getmatch_detail.html",
)
HABR_DETAIL = FIXTURES / "habr_detail.html"
GEEKJOB_DETAIL = FIXTURES / "geekjob_detail.html"

pytestmark = pytest.mark.skipif(
    not all(path.is_file() for path in (
        GETMATCH_SITEMAP, HABR_DETAIL, GEEKJOB_DETAIL, *GETMATCH_DETAILS,
    )),
    reason="real saved public source fixtures are not present",
)


def _sitemap(*urls: str) -> str:
    locations = "".join(f"<url><loc>{url}</loc></url>" for url in urls)
    return (
        "<?xml version='1.0' encoding='utf8'?>"
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{locations}</urlset>"
    )


# ---------------------------------------------------------------------------
# Getmatch: company and full description on real saved pages
# ---------------------------------------------------------------------------


def test_getmatch_real_detail_fixtures_have_company_and_full_description() -> None:
    provider = GetMatchProvider()
    for path in GETMATCH_DETAILS:
        html = path.read_text(encoding="utf-8")
        item = provider._parse_detail(html, _fixture_url(path))
        assert item is not None, path.name
        assert item["company"].strip(), f"{path.name} lost the employer"
        assert item["description_status"] == "ok"
        # A snippet is not a description; the real page carries sections.
        assert len(item["description"]) > 1000, path.name
        assert item["company"] in html or "Компания скрыта" in item["company"]


def test_getmatch_sitemap_fixtures_all_have_company() -> None:
    items, _segments = GetMatchProvider().discover({"fixture_dir": str(FIXTURES)})

    assert {item["native_id"] for item in items} == {"36887", "36789"}
    assert all(item["company"].strip() for item in items)
    assert all(len(item["description"]) > 1000 for item in items)
    assert all(item["description_status"] == "ok" for item in items)


def test_getmatch_english_locale_and_hidden_company_dom_fallbacks() -> None:
    english = """
    <html><body><main>
      <h1>Head of AI</h1>
      <h2>in Pygma.me</h2>
      <div class="b-vacancy-description"><p>Build agents.</p></div>
      <a href="/companies/xyz-pygma-me">Pygma.me</a>
    </main></body></html>
    """
    item = GetMatchProvider()._parse_detail(
        english, "https://getmatch.ru/vacancies/20038-head-of-ai"
    )
    assert item is not None
    assert item["company"] == "Pygma.me"

    hidden = """
    <html><body><main>
      <h1>Product Engineer</h1>
      <div class="b-company-logotype"><img alt="Компания скрыта (Банк)" src="x.png"/></div>
      <h2>О компании<!-- --> <!-- -->Компания скрыта (Банк)</h2>
      <section class="b-vacancy-description"><p>Long text.</p></section>
    </main></body></html>
    """
    item = GetMatchProvider()._parse_detail(
        hidden, "https://getmatch.ru/vacancies/36789-hidden"
    )
    assert item is not None
    assert item["company"] == "Компания скрыта (Банк)"


def test_getmatch_full_dom_description_wins_over_short_json_ld_snippet() -> None:
    snippet = ("We are hiring a backend engineer to build billing services "
               "for a fast-growing fintech platform.")
    full = " ".join(
        ["Полное описание вакансии: проектирование и разработка сервисов."] * 40
    )
    assert len(full) > 2000
    payload = json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Backend Engineer",
        "description": snippet,
        "hiringOrganization": {"name": "Acme"},
        "datePosted": "2026-10-22",
    }, ensure_ascii=False)
    html = f"""
    <html><head><script type="application/ld+json">{payload}</script></head>
    <body><main><h1>Backend Engineer</h1>
    <div class="b-vacancy-description"><p>{full}</p></div>
    </main></body></html>
    """

    item = GetMatchProvider()._parse_detail(
        html, "https://getmatch.ru/vacancies/4242-backend-engineer"
    )

    assert item is not None
    assert item["description_status"] == "ok"
    assert len(item["description"]) >= 2000
    assert snippet not in item["description"]


def test_getmatch_cached_truncated_description_is_not_reused() -> None:
    from applypilot.multisource import _cacheable_description

    row = {"description_status": "ok", "company": "Acme",
           "description": "Short SEO snippet. " * 7}
    assert not _cacheable_description("getmatch.ru", row)
    row["description"] = "Полное описание вакансии. " * 200
    assert _cacheable_description("getmatch.ru", row)
    assert not _cacheable_description("getmatch.ru", {**row, "company": ""})


def test_getmatch_bounded_pass_is_truncated_not_partial() -> None:
    items, segments = GetMatchProvider().discover({
        "sitemap_text": _sitemap(
            "https://getmatch.ru/vacancies/36887-llm-engineer",
            "https://getmatch.ru/vacancies/36789-product-engineer-python",
        ),
        "fixture_dir": str(FIXTURES),
        "details_limit": 1,
    })

    assert len(items) == 1
    # Nothing failed: the pass simply spent its self-imposed details window.
    assert segments[-1].status == "truncated"


# ---------------------------------------------------------------------------
# Habr: full description and company from real pages
# ---------------------------------------------------------------------------


def test_habr_real_detail_fixture_has_full_description_and_company() -> None:
    detail = HabrProvider().inspect(
        "1000168944", {"detail_fixture_path": str(HABR_DETAIL)}
    )

    assert detail["company"] == "Most AI"
    assert detail["description_status"] == "ok"
    assert len(detail["description"]) > 1000
    assert "Most AI" in detail["description"]
    assert detail["salary"] == {
        "from": 180000, "to": 220000, "currency": "RUR",
        "gross": None, "provenance": "published",
    }


def test_habr_real_list_cards_have_company_and_parse_cleanly() -> None:
    items, segments = HabrProvider().discover(
        {"fixture_dir": str(FIXTURES), "queries": ["python"], "max_pages": 1}
    )

    assert len(items) == 8
    assert segments[0].status == "ok"
    assert all(item["company"].strip() for item in items)
    assert all(item["url"].startswith("https://career.habr.com/vacancies/")
               for item in items)


def test_habr_generic_pagination_uses_confirmed_type_all() -> None:
    provider = HabrProvider()
    assert provider._list_url("", 1) == "https://career.habr.com/vacancies"
    # Without type=all the public catalogue re-serves page one.
    assert provider._list_url("", 2) == (
        "https://career.habr.com/vacancies?page=2&type=all"
    )
    assert provider._list_url("python", 2) == (
        "https://career.habr.com/vacancies/skills/python?page=2"
    )


def test_habr_transient_detail_error_is_retried_with_backoff() -> None:
    class _Response:
        def __init__(self, text: str, status_code: int) -> None:
            self.text = text
            self.status_code = status_code
            self.headers: dict[str, str] = {}

    class _FlakySession:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, _url: str, **_kwargs: object) -> _Response:
            self.calls += 1
            if self.calls == 1:
                return _Response("", 503)
            return _Response("<html><body>ok</body></html>", 200)

    from applypilot.providers.habr import _fetch as habr_fetch

    session = _FlakySession()
    text, status, error, used = habr_fetch(
        session, "https://career.habr.com/vacancies/1", 5.0,
        {"fetch_retries": 1, "retry_delay": 0},
    )

    assert text is not None
    assert status == "ok"
    assert error == ""
    assert used == 2
    assert session.calls == 2


# ---------------------------------------------------------------------------
# GeekJob: fields, publication resolution and a real match
# ---------------------------------------------------------------------------


def test_geekjob_real_fixtures_fill_canonical_fields() -> None:
    reference = "2026-12-02T00:00:00+00:00"
    items, segments = GeekJobProvider().discover({
        "fixture_dir": str(FIXTURES),
        "max_pages": 2,
        "reference_date": reference,
    })

    assert len(items) == 16
    assert all(segment.status == "ok" for segment in segments)
    first = items[0]
    assert first["native_id"] == "6ada197365a5c9108200e4b2"
    assert first["name"] == "Sales manager B2B (Латам, Igmaing)"
    assert first["company"] == "Betting Software"
    assert first["salary"] == {
        "from": 2000, "to": 2500, "currency": "USD",
        "gross": None, "provenance": "published",
    }
    assert first["published_display"] == "22 октября"
    assert first["published"] == "2026-10-22T12:00:00+00:00"
    assert first["published_verified"] is True


def test_geekjob_real_detail_fixture_fills_company_and_description() -> None:
    detail = GeekJobProvider().inspect(
        "6ad9f5371c45e275c308e5c8",
        {"detail_fixture_path": str(GEEKJOB_DETAIL),
         "reference_date": "2026-12-02T00:00:00+00:00"},
    )

    assert detail["company"] == "Агентство / HR ресурс Mission Hire"
    assert detail["description_status"] == "ok"
    assert "кроме РФ" in detail["description"]
    assert detail["published"] == "2026-10-22T12:00:00+00:00"
    assert detail["url"] == "https://geekjob.ru/vacancy/6ad9f5371c45e275c308e5c8"


def test_geekjob_day_month_is_not_guessed_without_scan_reference() -> None:
    item = GeekJobProvider().normalize({
        "native_id": "abc123",
        "name": "DevOps engineer",
        "published_display": "22 октября",
    })
    assert item["published"] == ""


def test_geekjob_transient_error_retries_with_backoff() -> None:
    class _Response:
        def __init__(self, text: str, status_code: int) -> None:
            self.text = text
            self.status_code = status_code

    class _FlakySession:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, _url: str, **_kwargs: object) -> _Response:
            self.calls += 1
            return _Response("", 500) if self.calls == 1 else _Response("ok", 200)

    session = _FlakySession()
    text, status, _error, used = geekjob_fetch(
        session, "https://geekjob.ru/vacancy/x", 5.0,
        {"fetch_retries": 1, "retry_delay": 0},
    )
    assert text is not None and status == "ok" and used == 2
    assert session.calls == 2


def test_geekjob_publication_resolution_produces_a_real_match(tmp_path: Path) -> None:
    config = AppConfig(
        tmp_path, tmp_path / "data",
        PUBLIC_FIXTURES / "profile.toml", PUBLIC_FIXTURES / "search.toml",
    )
    search = {
        "queries": ["devops"], "days": 3650, "max_pages": 1, "min_score": 0,
        "role_terms": ["devops"], "only_remote": False,
        "salary": {"from": 0, "missing": "include"},
    }
    result = scan_source(
        config, "ai_core", {"account": "default", "resume": "ML"}, search,
        "geekjob.ru",
        fixture_dir=str(FIXTURES),
        detail_fixture_path=str(GEEKJOB_DETAIL),
    )

    assert result["status"] == "ok"
    # Before the fix every GeekJob row had no publication time, so the scanner
    # kept filter_status=unknown and matched_count was permanently zero.
    assert result["summary"]["matched"] >= 1
    rows = Store(config.db_path).list_campaign_vacancies(
        "default", "ai_core", "all", 100, source="geekjob.ru",
    )
    devops = next(row for row in rows if row["id"] == "6ad9f5371c45e275c308e5c8")
    assert devops["published"].startswith("20")
    assert devops["filter_status"] == "pass"
    assert devops["score_decision"] == "pass"


# ---------------------------------------------------------------------------
# Dead sources: honestly off by default, still manually reachable
# ---------------------------------------------------------------------------


def test_default_cycle_excludes_dead_sources_but_keeps_manual_access() -> None:
    assert DISABLED_DEFAULT_SOURCES == {"yandex.ru/jobs", "dreamjob.ru"}
    assert set(DEFAULT_SOURCES) == {
        "hh.ru", "career.habr.com", "getmatch.ru", "geekjob.ru",
    }
    assert "yandex.ru/jobs" not in DEFAULT_SOURCES
    assert "dreamjob.ru" not in DEFAULT_SOURCES
    # Still labelled and registered: an explicit --source can run them.
    assert "yandex.ru/jobs" in SOURCE_LABELS
    assert "dreamjob.ru" in SOURCE_LABELS
    registry = default_registry()
    assert "yandex.ru/jobs" in registry.sources()
    assert "dreamjob.ru" in registry.sources()


def test_explicit_dead_source_still_scans_from_fixture(tmp_path: Path) -> None:
    config = AppConfig(
        tmp_path, tmp_path / "data",
        PUBLIC_FIXTURES / "profile.toml", PUBLIC_FIXTURES / "search.toml",
    )
    result = scan_source(
        config, "ai_core", {"account": "default", "resume": "ML"},
        {"queries": ["LLM"], "days": 3650}, "yandex.ru/jobs",
        fixture_dir=str(FIXTURES),
    )
    assert result["source"] == "yandex.ru/jobs"
    assert result["status"] in {"ok", "empty_verified", "partial"}
    # And the default multi-source selection never includes it implicitly.
    assert "yandex.ru/jobs" not in DEFAULT_SOURCES
