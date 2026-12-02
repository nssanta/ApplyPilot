"""Stage 4: clicker dedupe and complete HH negotiations sync."""
from __future__ import annotations

import json

from applypilot import negotiations
from applypilot.negotiations import sync_statuses
from applypilot.storage import Store


def _item(vacancy_id: str, name: str, company: str) -> dict:
    return {
        "id": vacancy_id,
        "name": name,
        "company": company,
        "url": f"https://hh.ru/vacancy/{vacancy_id}",
        "resume": "AI Engineer",
    }


# --- clicker dedupe ---------------------------------------------------------


def test_same_vacancy_id_cannot_be_reserved_twice(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    item = _item("1", "Python-разработчик", "Acme")

    assert store.reserve(item, "run", per_run=100, per_day=0)[0]
    assert store.reserve(item, "run", per_run=100, per_day=0) == (
        False, "already handled (submitting)",
    )

    store.record(item, "success", run_id="run")
    allowed, reason = store.reserve(item, "next", per_run=100, per_day=0)
    assert allowed is False
    assert "already handled" in reason


def test_duplicate_company_role_with_another_vacancy_is_blocked(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    first = _item("1", "Python-разработчик", "Северсталь. IT & Digital")
    assert store.reserve(first, "run", per_run=100, per_day=0)[0]
    store.record(first, "success", run_id="run")

    duplicate = _item("2", "python разработчик", "северсталь it digital")
    allowed, reason = store.reserve(duplicate, "run", per_run=100, per_day=0)

    assert allowed is False
    assert reason == "duplicate_company_role"


def test_third_application_to_the_same_company_is_blocked(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    first = _item("1", "Backend Engineer", "Acme")
    second = _item("2", "Data Engineer", "Acme")
    third = _item("3", "ML Engineer", "Acme")

    assert store.reserve(first, "run", per_run=100, per_day=0)[0]
    store.record(first, "success", run_id="run")
    assert store.reserve(second, "run", per_run=100, per_day=0)[0]
    store.record(second, "success", run_id="run")

    allowed, reason = store.reserve(third, "run", per_run=100, per_day=0)

    assert allowed is False
    assert reason == "company_30d_limit"


def test_different_companies_are_not_blocked(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    first = _item("1", "Python-разработчик", "Acme")
    second = _item("2", "Python-разработчик", "Globex")

    assert store.reserve(first, "run", per_run=100, per_day=0)[0]
    store.record(first, "success", run_id="run")
    assert store.reserve(second, "run", per_run=100, per_day=0)[0]


def test_vacancy_present_in_negotiation_history_is_blocked(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    store.replace_negotiation_statuses(
        [{"vacancy_id": "77", "status": "viewed", "company": "Acme", "name": "Role"}],
        "account",
    )

    allowed, reason = store.reserve(
        _item("77", "Role", "Acme"), "run", per_run=100, per_day=0, account="account",
    )

    assert allowed is False
    assert "negotiation" in reason


# --- full negotiations sync -------------------------------------------------


class _Response:
    def __init__(self, state, status_code: int = 200, reason: str = "OK"):
        self.status_code = status_code
        self.reason = reason
        self.text = _state_html(state) if state is not None else "<html>error</html>"


class _Cookies:
    def set(self, *_args, **_kwargs):
        return None


class _PagedSession:
    def __init__(self, pages):
        self.cookies = _Cookies()
        self.pages = pages
        self.calls: list[dict] = []

    def get(self, _url, params=None, **_kwargs):
        self.calls.append(dict(params or {}))
        page = int((params or {}).get("page", 0))
        return _Response(self.pages.get(page, _state([], next_disabled=True)))

    def close(self):
        return None


def _state_html(state) -> str:
    return (
        '<template id="HH-Lux-InitialState">'
        + json.dumps(state, ensure_ascii=False)
        + "</template>"
    )


def _topic(vacancy_id: str, state: str = "RESPONSE", company: str = "Acme",
           name: str = "Role", archived: bool = False) -> dict:
    topic = {
        "vacancyId": vacancy_id,
        "lastState": state,
        "vacancyName": name,
        "companyName": company,
        "lastModified": "2026-01-15T10:00:00+03:00",
    }
    if archived:
        topic["archived"] = True
    return topic


def _state(topic_list, total=None, next_disabled=None) -> dict:
    payload: dict = {"topicList": topic_list}
    if total is not None:
        payload["total"] = total
    if next_disabled is not None:
        payload["paging"] = {"next": {"disabled": next_disabled}}
    return {"applicantNegotiations": payload}


def _state_path(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"cookies": []}', encoding="utf-8")
    return path


def test_sync_walks_every_page_including_archived_rows(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite3")
    pages = {
        0: _state([_topic("1"), _topic("2")], total=4, next_disabled=False),
        1: _state(
            [
                _topic("3", state="DISCARD", archived=True),
                _topic("4", state="INVITATION"),
            ],
            total=4,
            next_disabled=True,
        ),
    }
    session = _PagedSession(pages)
    monkeypatch.setattr(negotiations.requests, "Session", lambda: session)
    monkeypatch.setattr(negotiations.time, "sleep", lambda *_args, **_kwargs: None)

    rows = sync_statuses(_state_path(tmp_path), store, "account")

    assert {row["vacancy_id"] for row in rows} == {"1", "2", "3", "4"}
    assert [call["page"] for call in session.calls] == [0, 1]
    assert {call["filter"] for call in session.calls} == {"active_and_archived"}

    with store.connect() as conn:
        synced = {
            row["vacancy_id"]: row["status"]
            for row in conn.execute(
                "SELECT vacancy_id,status FROM negotiation_statuses WHERE account=?",
                ("account",),
            )
        }
    assert synced == {
        "1": "not_viewed",
        "2": "not_viewed",
        "3": "discard",
        "4": "invitation",
    }
    assert store.latest_sync("account")["status"] == "ok"


def test_sync_follows_empty_terminal_page_without_total_hint(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite3")
    pages = {
        0: _state([_topic("1")]),
        1: _state([_topic("2")]),
        2: _state([]),
    }
    session = _PagedSession(pages)
    monkeypatch.setattr(negotiations.requests, "Session", lambda: session)
    monkeypatch.setattr(negotiations.time, "sleep", lambda *_args, **_kwargs: None)

    rows = sync_statuses(_state_path(tmp_path), store, "account")

    assert [row["vacancy_id"] for row in rows] == ["1", "2"]
    assert [call["page"] for call in session.calls] == [0, 1, 2]
    with store.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM negotiation_statuses WHERE account=?", ("account",)
        ).fetchone()[0] == 2
    assert store.latest_sync("account")["status"] == "ok"
