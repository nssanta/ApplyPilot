"""Archive detection and real response-control regressions for Habr and GeekJob.

The DOM strings are trimmed copies of the live pages: Habr's archived vacancy
renders ``.section-box.archived-section`` and a live vacancy exposes a plain
``button type="button"`` (not a submit input), while GeekJob renders
``.ui.warning.message`` with ``Архивная вакансия``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from applypilot.dispatch import ApplyOutcome, dispatch_apply
from applypilot.geekjob_apply import apply_geekjob_page, inspect_geekjob_page
from applypilot.habr_apply import apply_habr_page, inspect_habr_page
from applypilot.providers.geekjob import GeekJobProvider
from applypilot.providers.habr import HabrProvider
from applypilot.storage import Store

HABR_ID = "1000170622"
HABR_URL = f"https://career.habr.com/vacancies/{HABR_ID}"
HABR_ARCHIVE_ID = "1000168944"
HABR_ARCHIVE_URL = f"https://career.habr.com/vacancies/{HABR_ARCHIVE_ID}"
GEEK_ID = "6adf3c130278f603b90ea9e2"
GEEK_URL = f"https://geekjob.ru/vacancy/{GEEK_ID}"

HABR_LIVE_HTML = f"""<!doctype html><html lang="ru"><body>
<h1 class="page-title__title">Middle Backend-разработчик (Python/Django)</h1>
<div class="vacancy-header">Middle Backend-разработчик (Python/Django)
  <span>Можно удалённо</span><span>Москва</span></div>
<div class="vacancy-description__text">Django, Python, Linux, integrations.</div>
<div data-vacancy-favorite-for="{HABR_ID}"></div>
<div class="create-vacancy-response__apply">
  <button type="button">Откликнуться</button>
</div>
<script>
  const button = document.querySelector('.create-vacancy-response__apply button');
  button.addEventListener('click', async () => {{
    await fetch('/api/frontend/vacancies/{HABR_ID}/responses', {{method: 'POST'}});
    const notice = document.createElement('div');
    notice.textContent = 'Отклик отправлен';
    document.body.appendChild(notice);
  }});
</script>
</body></html>"""

HABR_ARCHIVE_HTML = f"""<!doctype html><html lang="ru"><body>
<div class="section-box archived-section">
  <div class="no-content__title">Вакансия в архиве</div>
  <div class="no-content__description">
    Работодатель перенес эту вакансию в архив, поэтому вы не можете ее посмотреть
  </div>
</div>
<div data-vacancy-favorite-for="{HABR_ARCHIVE_ID}"></div>
</body></html>"""

GEEK_ARCHIVE_HTML = """<!doctype html><html lang="ru"><body>
<article class="row vacancy">
  <div class="ui warning message">
    <div class="header">⚠︎ Архивная вакансия</div>
    Эта вакансия была перемещена в архив. Возможно она уже не актуальна и рекрутер
    больше не принимает отклики на эту вакансию.
  </div>
  <h1>Senior Agentic AI Engineer</h1>
  <h5 class="company-name">Vallettasoftware</h5>
  <div class="location"></div>
  <div class="jobinfo"><span class="jobformat">Удаленная работа</span>
    <span class="salary"></span></div>
  <div class="description"><div id="vacancy-description">Agentic systems.</div></div>
  <a href="#scroll2respondbox" class="btn btn-small respondbtn">Откликнуться</a>
</article></body></html>"""

GEEK_LIVE_FORM_HTML = """<!doctype html><html lang="ru"><body>
<article class="row vacancy">
  <h1>Senior Agentic AI Engineer</h1>
  <h5 class="company-name">Vallettasoftware</h5>
  <div class="jobinfo"><span class="jobformat">Удаленная работа</span>
    <span class="salary"></span></div>
  <div class="description"><div id="vacancy-description">Agentic systems.</div></div>
  <a href="#scroll2respondbox" class="btn btn-small respondbtn">Откликнуться</a>
</article>
<form>
  <label for="mycvlist">Выберите резюме</label>
  <select id="mycvlist"><option>Example AI Engineer</option></select>
  <label for="respond-text">Измените сопроводительный текст</label>
  <textarea id="respond-text" required></textarea>
  <button type="submit">Откликнуться на вакансию</button>
</form></body></html>"""

HABR_ROW = {
    "source": "career.habr.com",
    "id": HABR_ID,
    "url": HABR_URL,
    "name": "Middle Backend-разработчик (Python/Django)",
    "company": "ТЛ Групп",
    "review_state": "APPROVED",
    "application_state": "READY_TO_APPLY",
    "channel_key": f"career.habr.com:{HABR_ID}",
    "channel_type": "native_form",
}
GEEK_ROW = {
    "source": "geekjob.ru",
    "id": GEEK_ID,
    "url": GEEK_URL,
    "name": "Senior Agentic AI Engineer",
    "company": "Vallettasoftware",
    "review_state": "APPROVED",
    "application_state": "READY_TO_APPLY",
    "resume": "Example AI Engineer",
}
LETTER = (
    "Здравствуйте! Разрабатываю AI/LLM-сервисы на Python, интегрирую API "
    "и агентные инструменты. Буду рад обсудить задачу."
)


def _archive_detail_file(path: Path, native_id: str, url: str, html: str) -> None:
    path.write_text(f"<!-- URL: {url} ; saved fixture -->\n{html}", encoding="utf-8")


def test_habr_provider_reports_archive_and_suppresses_garbage_title() -> None:
    detail = HabrProvider().parse_detail(HABR_ARCHIVE_HTML, url=HABR_ARCHIVE_URL)
    assert detail["archived"] is True
    assert detail["source_status"] == "archived"
    assert detail["native_id"] == HABR_ARCHIVE_ID
    assert detail["name"] == ""


def test_habr_discovery_reports_archived_detail_to_sink(tmp_path: Path) -> None:
    (tmp_path / "habr_list.html").write_text(
        '<div class="vacancy-card">'
        f'<a class="vacancy-card__title-link" href="/vacancies/{HABR_ARCHIVE_ID}">Old role</a>'
        '<div class="vacancy-card__company"><a href="/companies/x">Example</a></div>'
        "</div>",
        encoding="utf-8",
    )
    _archive_detail_file(
        tmp_path / "habr_detail.html", HABR_ARCHIVE_ID, HABR_ARCHIVE_URL, HABR_ARCHIVE_HTML,
    )
    sink: list[str] = []
    items, _segments = HabrProvider().discover({
        "fixture_dir": str(tmp_path), "queries": ["python"], "max_pages": 1,
        "archived_sink": sink,
    })
    assert items == []
    assert sink == [HABR_ARCHIVE_ID]


def test_geekjob_provider_reports_archive_and_disables_respond_button() -> None:
    detail = GeekJobProvider().parse_detail(GEEK_ARCHIVE_HTML, url=GEEK_URL)
    assert detail["archived"] is True
    assert detail["source_status"] == "archived"
    assert detail["native_id"] == GEEK_ID
    assert detail["respond_button"] is False


def test_geekjob_discovery_reports_archived_detail_to_sink(tmp_path: Path) -> None:
    (tmp_path / "geekjob_list.html").write_text(
        '<ul><li class="collection-item">'
        f'<p class="vacancy-name"><a class="title" href="/vacancy/{GEEK_ID}">'
        "Senior Agentic AI Engineer</a></p>"
        f'<div class="info"><a href="/vacancy/{GEEK_ID}">Москва</a></div>'
        "</li></ul>",
        encoding="utf-8",
    )
    _archive_detail_file(tmp_path / "geekjob_detail.html", GEEK_ID, GEEK_URL, GEEK_ARCHIVE_HTML)
    sink: list[str] = []
    items, _segments = GeekJobProvider().discover({
        "fixture_dir": str(tmp_path), "max_pages": 1, "archived_sink": sink,
    })
    assert items == []
    assert sink == [GEEK_ID]


playwright_api = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_api.sync_playwright


@pytest.fixture()
def browser():
    with sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(channel="chrome", headless=True)
        except playwright_api.Error:
            try:
                instance = playwright.chromium.launch(headless=True)
            except playwright_api.Error as exc:
                pytest.skip(f"no browser available: {exc}")
        yield instance
        instance.close()


def _habr_page(browser, *, archived: bool, prior: bool = False):
    context = browser.new_context(locale="ru-RU")
    page = context.new_page()
    state = {"applied": prior, "posts": 0, "clicks": 0}

    def serve(route):
        request = route.request
        path = request.url.split("career.habr.com", 1)[-1].split("?", 1)[0]
        if request.method == "POST" and path == f"/api/frontend/vacancies/{HABR_ID}/responses":
            state["posts"] += 1
            route.fulfill(status=200, body="{}", content_type="application/json")
            state["applied"] = True
            return
        if path == "/responses":
            anchor = (
                f'<a href="/vacancies/{HABR_ID}">response</a>'
                if state["applied"] else "<p>Нет откликов</p>"
            )
            route.fulfill(status=200, body=f"<html><body>{anchor}</body></html>",
                          content_type="text/html; charset=utf-8")
            return
        if path == f"/vacancies/{HABR_ID}":
            route.fulfill(
                status=200, body=HABR_ARCHIVE_HTML if archived else HABR_LIVE_HTML,
                content_type="text/html; charset=utf-8",
            )
            return
        route.fulfill(status=404, body="not found", content_type="text/plain")

    page.route("**/*", serve)
    return context, page, state


def _geek_page(browser, html: str):
    context = browser.new_context(locale="ru-RU")
    page = context.new_page()
    state = {"posts": 0}

    def serve(route):
        request = route.request
        path = request.url.split("geekjob.ru", 1)[-1].split("?", 1)[0]
        if request.method == "POST":
            state["posts"] += 1
            route.fulfill(status=200, body='{"ok":true}', content_type="application/json")
            return
        if path == "/responses":
            route.fulfill(status=200, body="<html><body>Нет откликов</body></html>",
                          content_type="text/html; charset=utf-8")
            return
        if path == f"/vacancy/{GEEK_ID}":
            route.fulfill(status=200, body=html, content_type="text/html; charset=utf-8")
            return
        route.fulfill(status=404, body="not found", content_type="text/plain")

    page.route("**/*", serve)
    return context, page, state


def test_live_habr_button_type_button_is_a_native_form(browser) -> None:
    context, page, _state = _habr_page(browser, archived=False)
    try:
        result = inspect_habr_page(page, HABR_ROW)
        assert result["status"] == "native_ready_for_approval"
        assert result["native_submit"] is True
    finally:
        context.close()


def test_habr_apply_uses_plain_button_and_receipt(browser) -> None:
    context, page, state = _habr_page(browser, archived=False)
    try:
        outcome = apply_habr_page(page, HABR_ROW)
        assert outcome.status == "success"
        assert state["posts"] == 1
        assert outcome.receipt["verified_history"] is True
    finally:
        context.close()


def test_archived_habr_page_is_classified_and_never_clicked(browser) -> None:
    context, page, state = _habr_page(browser, archived=True)
    try:
        inspected = inspect_habr_page(page, HABR_ROW)
        assert inspected["status"] == "archived"
        outcome = apply_habr_page(page, HABR_ROW)
        assert outcome.status == "needs_manual"
        assert "archived" in outcome.note.casefold()
        assert state["posts"] == 0
    finally:
        context.close()


def test_archived_geekjob_page_wins_over_rendered_form(browser) -> None:
    context, page, state = _geek_page(browser, GEEK_ARCHIVE_HTML)
    try:
        inspected = inspect_geekjob_page(page, GEEK_ROW)
        assert inspected["status"] == "archived"
        outcome = apply_geekjob_page(page, GEEK_ROW, LETTER)
        assert outcome.status == "needs_manual"
        assert "archived" in outcome.note.casefold()
        assert state["posts"] == 0
    finally:
        context.close()


def test_live_geekjob_native_form_still_works(browser) -> None:
    context, page, _state = _geek_page(browser, GEEK_LIVE_FORM_HTML)
    try:
        result = inspect_geekjob_page(page, GEEK_ROW)
        assert result["status"] == "native_form"
        assert result["selected_resume"] == "Example AI Engineer"
    finally:
        context.close()


class _ArchivedDriver:
    submit_verified = True

    def preflight(self, row):
        return ApplyOutcome(
            "needs_manual", "Habr source preflight: vacancy is archived on the site",
        )

    def apply(self, row):
        raise AssertionError("an archived vacancy must never reach apply")


def test_dispatch_closes_archived_preflight_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.sqlite3")
    stamp = "2026-10-22T00:00:00+00:00"
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO vacancies
            (account,source,vacancy_id,title,company,url,application_state,
             created_at,first_seen_at,last_seen_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("habr-primary", "career.habr.com", HABR_ARCHIVE_ID,
             "Full-Stack разработчик - Most AI", "Most AI", HABR_ARCHIVE_URL,
             "READY_TO_APPLY", stamp, stamp, stamp, stamp),
        )
        conn.execute(
            """INSERT INTO vacancy_track_scores
            (account,source,vacancy_id,track,score,score_decision,filter_status,
             review_state,decision,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("habr-primary", "career.habr.com", HABR_ARCHIVE_ID, "ai_core",
             88, "pass", "pass", "APPROVED", "APPLY", stamp),
        )
    result = dispatch_apply(
        store, "default", "ai_core", ["career.habr.com"], 10,
        allow_live=True, drivers={"career.habr.com": _ArchivedDriver()},
        accounts={"career.habr.com": "habr-primary"}, run_id="archive-close",
    )
    assert result["summary"] == {"needs_manual": 1}
    row = store.list_campaign_vacancies(
        "habr-primary", "ai_core", "all", 10, source="career.habr.com",
    )[0]
    assert row["application_state"] == "NEEDS_MANUAL"
    assert row["review_state"] == "SKIP"
