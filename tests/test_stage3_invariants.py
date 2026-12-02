"""Stage 3: the APPROVED invariant and the full-DB ``recalculate`` command.

The owner rule: ``sweep``/``scan`` re-derive *relevance*, but they must never
``buried`` a vacancy a human (or the engine) already approved.  The only legal
ways out of ``APPROVED`` are terminal facts --- a confirmed/already-attempted
channel, an owner ``SKIP``, a genuinely archived/closed listing, or a workflow
stop.  ``recalculate`` is the explicit re-vetting step that clears stale
automatic approvals instead of leaving them invisible forever.
"""

from __future__ import annotations

import json
from pathlib import Path

from applypilot import cli
from applypilot.config import AppConfig
from applypilot.decision import (
    DECISION_ACTIONS,
    decide_row,
    enforce_approved_invariant,
    recalculate_decision,
    sweep_track_decisions,
)
from applypilot.multisource import recalculate_track
from applypilot.storage import AUTO_APPROVAL_REASON, Store


def _config(tmp_path: Path) -> AppConfig:
    config_dir = tmp_path / "private/config"
    config_dir.mkdir(parents=True)
    (config_dir / "profile.toml").write_text(
        '[resumes]\ndefault="AI Engineer"\nai_agent="AI Engineer"\n'
        'account="default"\nreviewed=true\nenglish_level="A2"\n'
        "has_degree=false\nexperience_years=6\n"
        "[limits]\nper_run=100\nper_day=0\n",
        encoding="utf-8",
    )
    (config_dir / "search.toml").write_text(
        'queries=["AI Engineer"]\ndays=30\nmin_score=0\n'
        'auto_apply_title_terms=["ai","python","llm"]\n'
        '[salary]\nfrom=80000\nmissing="include"\n',
        encoding="utf-8",
    )
    (config_dir / "operating-policy.toml").write_text(
        '[salary]\ncurrency="RUR"\nfrom=80000\nopen_range_min=75000\n'
        'missing="include"\npolicy="possible"\n'
        '[policy]\nlive_apply=true\nauto_approve=true\n'
        'allow_missing_salary=true\nallow_unknown_publication=true\n'
        'active_tracks=["ai","backend"]\n',
        encoding="utf-8",
    )
    (config_dir / "tracks.toml").write_text(
        "[[track]]\n"
        'key="ai"\nlabel="AI"\ntype="ai"\nenabled=true\n'
        'profile="private/config/profile.toml"\n'
        'search="private/config/search.toml"\n'
        'resume="AI Engineer"\n'
        "\n"
        "[[track]]\n"
        'key="backend"\nlabel="Backend"\ntype="general"\nenabled=true\n'
        'profile="private/config/profile.toml"\n'
        'search="private/config/search.toml"\n'
        'resume="Backend"\n',
        encoding="utf-8",
    )
    return AppConfig(tmp_path, tmp_path / "private/data",
                     config_dir / "profile.toml", config_dir / "search.toml")


def _vacancy(vacancy_id: str, **overrides):
    item = {
        "id": vacancy_id,
        "name": "AI/LLM Engineer",
        "company": "Example",
        "url": f"https://hh.ru/vacancy/{vacancy_id}",
        "description": "Build Python LLM agents, RAG services and FastAPI APIs.",
        "description_status": "ok",
        "score": 80,
        "score_decision": "pass",
        "filter_status": "pass",
        "reasons": ["keyword:python", "keyword:llm"],
        "problems": [],
        "filter_reasons": [],
        "is_remote": True,
        "resume": "AI Engineer",
        "salary": {"from": 180000, "to": 220000, "currency": "RUR"},
    }
    item.update(overrides)
    return item


def _seed(config: AppConfig, items: list[dict], track: str = "ai") -> Store:
    store = Store(config.db_path)
    store.start_campaign("seed", "default", track, {"source": "hh.ru"}, source="hh.ru")
    store.save_campaign_items(
        "seed", "default", track, items, status="ok",
        snapshot_path="snap.json", source="hh.ru",
    )
    return store


# --------------------------------------------------------------------------- #
# 1. The invariant: sweep never demotes an approved row.
# --------------------------------------------------------------------------- #

def test_sweep_never_demotes_approved_after_filters_tighten(tmp_path: Path) -> None:
    """A later, stricter filter/title config must not bury an approval."""
    config = _config(tmp_path)
    store = _seed(config, [
        _vacancy("approved", name="AI Engineer"),
        _vacancy("fullstack", name="Fullstack AI Engineer"),
    ])
    store.set_review_state(
        "default", "hh.ru", "approved", "APPROVED",
        reason="Operator checked the card", track="ai",
    )
    store.set_review_state(
        "default", "hh.ru", "fullstack", "APPROVED",
        reason="Operator checked the card", track="ai",
    )
    # Re-run with a narrower title gate that now rejects both cards.
    strict_search = {
        "days": 1,
        "auto_apply_title_terms": ["never-matches-anything"],
        "exclude_titles": ["engineer"],
        "salary": {"from": 999999, "missing": "include"},
    }
    result = sweep_track_decisions(
        store, "default", "ai", "hh.ru",
        search=strict_search,
        profile={"experience_years": 6},
        approve_clean=False,
    )
    rows = {row["id"]: row for row in store.list_campaign_vacancies("default", "ai", "all", 10)}
    for vacancy_id in ("approved", "fullstack"):
        assert rows[vacancy_id]["review_state"] == "APPROVED", vacancy_id
        assert rows[vacancy_id]["decision"] not in {"REJECT", "REVIEW"}, vacancy_id
        assert rows[vacancy_id]["decision"] in {"APPLY", "APPLIED", "BLOCKED"}, vacancy_id
    # No approved row was silently re-approved or demoted by the sweep.
    assert result["approved"] == 0


def test_sweep_keeps_approved_ready_row_sendable_under_hard_filters(tmp_path: Path) -> None:
    """README_APPROVED, education/provisional/auto_apply_eligible=0 changes."""
    config = _config(tmp_path)
    store = _seed(config, [
        _vacancy("edu", problems=["education:requirement_check"],
                 description="Требования: высшее образование, Python, LLM."),
        _vacancy("prov", description_status="provisional", description=""),
        _vacancy("noauto", auto_apply_eligible=False),
    ])
    for vacancy_id in ("edu", "prov", "noauto"):
        store.set_review_state(
            "default", "hh.ru", vacancy_id, "APPROVED",
            reason="Operator reviewed manually", track="ai",
        )
    sweep_track_decisions(
        store, "default", "ai", "hh.ru",
        search={"days": 30, "auto_apply_title_terms": ["never"]},
        profile={"english_level": "A2", "has_degree": False, "experience_years": 6},
        approve_clean=False,
    )
    rows = {row["id"]: row for row in store.list_campaign_vacancies("default", "ai", "all", 10)}
    for vacancy_id in ("edu", "prov", "noauto"):
        assert rows[vacancy_id]["review_state"] == "APPROVED", vacancy_id
        assert rows[vacancy_id]["decision"] != "REVIEW", vacancy_id
        assert rows[vacancy_id]["decision"] != "REJECT", vacancy_id


def test_enforce_invariant_only_allows_terminal_transitions() -> None:
    row = {"review_state": "APPROVED", "application_state": "READY_TO_APPLY",
           "global_application_state": "READY_TO_APPLY", "decision": "REJECT",
           "review_reason": "Operator checked"}
    # A relevance demotion is converted into a kept/preserved decision.
    demoted = enforce_approved_invariant(
        decide_row({**row, "name": "AI Engineer", "description": "Python LLM",
                    "description_status": "ok", "score": 80, "score_decision": "pass",
                    "filter_status": "pass", "auto_apply_title_terms": ["nope"]},
                   search={"days": 1, "auto_apply_title_terms": ["nope"]}),
        row, search={"days": 1},
    )
    assert demoted.action not in {"REJECT", "REVIEW"}
    # A confirmed channel is terminal APPLIED.
    applied = enforce_approved_invariant(
        decide_row({**row, "name": "AI Engineer", "description": "Python LLM",
                    "description_status": "ok", "score": 80, "score_decision": "pass",
                    "filter_status": "pass"}),
        {**row, "global_application_state": "APPLIED_CONFIRMED"},
    )
    assert applied.action == "APPLIED"
    assert applied.reason_code == "already_attempted"


def test_sweep_still_records_terminal_applied_state(tmp_path: Path) -> None:
    """An already-confirmed channel is allowed to become APPLIED."""
    config = _config(tmp_path)
    store = _seed(config, [_vacancy("done")])
    store.set_review_state(
        "default", "hh.ru", "done", "APPROVED", reason="Operator", track="ai",
    )
    store.record(_vacancy("done"), "success", account="default")
    result = sweep_track_decisions(
        store, "default", "ai", "hh.ru",
        search={"days": 30}, profile={}, approve_clean=False,
    )
    rows = {row["id"]: row for row in store.list_campaign_vacancies("default", "ai", "all", 10)}
    assert rows["done"]["application_state"] == "APPLIED_CONFIRMED"
    assert rows["done"]["decision"] == "APPLIED"
    assert result["counts"].get("APPLIED", 0) == 1


# --------------------------------------------------------------------------- #
# 2. recalculate: dry-run is read-only, apply clears the stuck rows.
# --------------------------------------------------------------------------- #

def _db_snapshot(db_path: Path) -> bytes:
    return db_path.read_bytes()


def test_recalculate_dry_run_is_strictly_read_only(tmp_path: Path) -> None:
    config = _config(tmp_path)
    # A stale auto-approved row that a rescan rejects: the exact stuck shape.
    store = _seed(config, [
        _vacancy("stuck", score=0, score_decision="reject", filter_status="reject",
                 salary={"from": 80000, "to": 90000, "currency": "RUR"}),
        _vacancy("clean"),
    ])
    store.set_review_state(
        "default", "hh.ru", "stuck", "APPROVED",
        reason=AUTO_APPROVAL_REASON, track="ai", allow_relevance_override=True,
    )
    store.set_track_decision(
        "default", "hh.ru", "stuck", "ai", "REJECT",
        "score_or_filter_reject: stale",
    )
    before = _db_snapshot(config.db_path)
    search = config.load_search()
    profile = config.load_profile()
    profile["search"] = search
    result = recalculate_track(
        store, "ai", search=search, profile=profile,
        policy=config.load_policy(), accounts={"hh.ru": "default"},
        apply_changes=False,
    )
    after = _db_snapshot(config.db_path)
    assert before == after, "recalculate --dry-run must not write to the database"
    assert result["written"] == 0
    assert result["rows"] == 2
    assert result["metrics"]["stuck_approved_ready_reject"]["total"] >= 1


def test_recalculate_apply_clears_stuck_and_doctor_shows_zero(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = _seed(config, [
        _vacancy("stuck", score=0, score_decision="reject", filter_status="reject",
                 salary={"from": 80000, "to": 90000, "currency": "RUR"}),
        _vacancy("clean"),
    ])
    store.set_review_state(
        "default", "hh.ru", "stuck", "APPROVED",
        reason=AUTO_APPROVAL_REASON, track="ai", allow_relevance_override=True,
    )
    store.set_track_decision(
        "default", "hh.ru", "stuck", "ai", "REJECT",
        "score_or_filter_reject: stale",
    )
    # Before: doctor sees one stuck approved+ready+reject.
    from applypilot.doctor import build_report

    before = build_report(config.db_path)["stuck_approved"]
    assert before["approved_ready_reject_without_attempts"] == 1

    search = config.load_search()
    profile = config.load_profile()
    profile["search"] = search
    recalculate_track(
        store, "ai", search=search, profile=profile,
        policy=config.load_policy(), accounts={"hh.ru": "default"},
        apply_changes=True,
    )
    after = build_report(config.db_path)["stuck_approved"]
    assert after["approved_ready_reject_without_attempts"] == 0


def test_recalculate_opens_stale_salary_reject(tmp_path: Path) -> None:
    """A salary reject whose range reaches the 80k floor is re-opened."""
    config = _config(tmp_path)
    store = _seed(config, [_vacancy(
        "salary", name="Python Backend AI Engineer",
        salary={"from": 90000, "to": 120000, "currency": "RUR"},
        filter_status="reject", score_decision="pass", score=70,
        filter_reasons=["salary:possible_below_threshold"],
    )])
    store.set_track_decision(
        "default", "hh.ru", "salary", "ai", "REJECT",
        "score_or_filter_reject: stale salary floor",
    )
    search = config.load_search()
    profile = config.load_profile()
    profile["search"] = search
    result = recalculate_track(
        store, "ai", search=search, profile=profile,
        policy=config.load_policy(), accounts={"hh.ru": "default"},
        apply_changes=True,
    )
    assert result["metrics"]["stale_salary_possible_below"]["opened"] >= 1
    row = {r["id"]: r for r in store.list_campaign_vacancies("default", "ai", "all", 10)}["salary"]
    assert "salary:possible_below_threshold" not in row["filter_reasons"]


def test_recalculate_cli_dry_run_does_not_change_db(
    tmp_path: Path, capsys, monkeypatch,
) -> None:
    config = _config(tmp_path)
    store = _seed(config, [_vacancy("stuck", score=0, score_decision="reject",
                                   filter_status="reject")])
    store.set_review_state(
        "default", "hh.ru", "stuck", "APPROVED",
        reason=AUTO_APPROVAL_REASON, track="ai", allow_relevance_override=True,
    )
    before = _db_snapshot(config.db_path)
    # Isolate the project root so tracks/policy/accounts come from tmp_path,
    # not from the developer's real private config.
    monkeypatch.chdir(tmp_path)
    code = cli.main(["recalculate", "--dry-run", "--json"])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert payload["planned_updates"] >= 1
    assert _db_snapshot(config.db_path) == before


def test_recalculate_decision_keeps_owner_approval_and_blocks_confirmation() -> None:
    fresh = _vacancy("x", score=70)
    owner_row = {"review_state": "APPROVED", "review_reason": "Operator checked",
                 "application_state": "READY_TO_APPLY",
                 "global_application_state": "READY_TO_APPLY"}
    kept = recalculate_decision(
        owner_row, fresh, search={"days": 1, "auto_apply_title_terms": ["nope"]},
    )
    assert kept.action == "APPLY"
    applied = recalculate_decision(
        {**owner_row, "global_application_state": "APPLIED_CONFIRMED"}, fresh,
    )
    assert applied.action == "APPLIED"


def test_recalculate_decision_demotes_stale_automatic_approval() -> None:
    fresh = _vacancy("x", score=0, score_decision="reject", filter_status="reject")
    stale = {"review_state": "APPROVED", "review_reason": AUTO_APPROVAL_REASON,
             "application_state": "READY_TO_APPLY",
             "global_application_state": "READY_TO_APPLY", "decision": "REJECT"}
    decision = recalculate_decision(stale, fresh, search={"days": 1})
    assert decision.action == "REJECT"
    assert decision.action in DECISION_ACTIONS
