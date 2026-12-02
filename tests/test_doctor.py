from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from applypilot.cli import main
from applypilot.doctor import build_report, format_report, run_doctor
from applypilot.storage import AUTO_APPROVAL_REASON, Store


def _insert_vacancy(
    conn,
    *,
    source: str,
    vacancy_id: str,
    title: str,
    company: str,
    description_status: str,
    application_state: str,
    auto_apply_eligible: bool,
    timestamp: str,
) -> None:
    payload = {
        "description_status": description_status,
        "auto_apply_eligible": auto_apply_eligible,
    }
    conn.execute(
        """
        INSERT INTO vacancies
        (account, source, vacancy_id, title, company, url, content_hash, payload_json,
         application_state, created_at, first_seen_at, last_seen_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "default", source, vacancy_id, title, company, "", "",
            json.dumps(payload, ensure_ascii=False), application_state,
            timestamp, timestamp, timestamp, timestamp,
        ),
    )


def _insert_score(
    conn,
    *,
    source: str,
    vacancy_id: str,
    track: str,
    review_state: str,
    decision: str,
    review_reason: str = "",
    decision_reason: str = "",
    filter_reasons: list[str] | None = None,
    timestamp: str,
) -> None:
    conn.execute(
        """
        INSERT INTO vacancy_track_scores
        (account, source, vacancy_id, track, review_state, review_reason, decision,
         decision_reason, decision_at, filter_reasons_json, last_seen_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "default", source, vacancy_id, track, review_state, review_reason, decision,
            decision_reason, "", json.dumps(filter_reasons or []), timestamp,
        ),
    )


def _insert_attempt(
    conn,
    *,
    vacancy_id: str,
    company: str,
    name: str,
    status: str,
    run_id: str,
    timestamp: str,
) -> None:
    conn.execute(
        """
        INSERT INTO attempts
        (account, vacancy_id, name, company, url, score, resume, status, note, run_id,
         created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "default", vacancy_id, name, company, "", 0, "", status, "", run_id,
            timestamp, timestamp,
        ),
    )


def _insert_negotiation(conn, *, vacancy_id: str, status: str, timestamp: str) -> None:
    conn.execute(
        """
        INSERT INTO negotiation_statuses
        (account, vacancy_id, status, updated_at, fetched_at)
        VALUES (?,?,?,?,?)
        """,
        ("default", vacancy_id, status, timestamp, timestamp),
    )


def _insert_campaign_run(
    conn,
    *,
    campaign_id: str,
    source: str,
    status: str,
    error_count: int,
    matched_count: int,
    started_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO campaign_runs
        (campaign_id, account, source, track, status, config_json, error_count,
         matched_count, started_at)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            campaign_id, "default", source, "ai", status, "{}", error_count,
            matched_count, started_at,
        ),
    )


def _insert_execution(
    conn,
    *,
    execution_id: str,
    sources: list[str],
    status: str,
    created_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO execution_campaigns
        (execution_id, spec_json, status, created_at, updated_at)
        VALUES (?,?,?,?,?)
        """,
        (
            execution_id, json.dumps({"sources": sources}), status,
            created_at, created_at,
        ),
    )


def _populate(conn) -> None:
    now = datetime.now(UTC)
    timestamp = now.isoformat()
    old = (now - timedelta(days=10)).isoformat()
    yesterday = (now - timedelta(days=1)).isoformat()

    _insert_vacancy(
        conn, source="hh.ru", vacancy_id="1", title="Backend", company="Acme",
        description_status="ok", application_state="APPLIED_CONFIRMED",
        auto_apply_eligible=True, timestamp=timestamp,
    )
    _insert_vacancy(
        conn, source="hh.ru", vacancy_id="2", title="Backend", company="Acme",
        description_status="missing", application_state="READY_TO_APPLY",
        auto_apply_eligible=False, timestamp=timestamp,
    )
    _insert_vacancy(
        conn, source="hh.ru", vacancy_id="3", title="ML", company="",
        description_status="provisional", application_state="READY_TO_APPLY",
        auto_apply_eligible=False, timestamp=timestamp,
    )
    _insert_vacancy(
        conn, source="hh.ru", vacancy_id="4", title="Data", company="Beta",
        description_status="ok", application_state="READY_TO_APPLY",
        auto_apply_eligible=False, timestamp=timestamp,
    )
    _insert_vacancy(
        conn, source="career.habr.com", vacancy_id="h1", title="Go", company="Gamma",
        description_status="snippet", application_state="NOT_STARTED",
        auto_apply_eligible=False, timestamp=timestamp,
    )
    _insert_vacancy(
        conn, source="career.habr.com", vacancy_id="h2", title="Ops", company="   ",
        description_status="ok", application_state="NOT_STARTED",
        auto_apply_eligible=False, timestamp=timestamp,
    )

    _insert_score(
        conn, source="hh.ru", vacancy_id="1", track="ai", review_state="APPROVED",
        decision="APPLIED", timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="2", track="ai", review_state="APPROVED",
        decision="REJECT", review_reason=AUTO_APPROVAL_REASON,
        decision_reason="stuck", timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="3", track="ai", review_state="APPROVED",
        decision="BLOCKED", timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="4", track="ai", review_state="APPROVED",
        decision="REVIEW", timestamp=timestamp,
    )
    _insert_score(
        conn, source="career.habr.com", vacancy_id="h1", track="ai",
        review_state="APPROVED", decision="REJECT", review_reason="manual",
        decision_reason="stuck", timestamp=timestamp,
    )
    _insert_score(
        conn, source="career.habr.com", vacancy_id="h2", track="ai",
        review_state="SKIP", decision="REJECT", decision_reason="beta",
        timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="1", track="backend", review_state="UNREVIEWED",
        decision="REJECT", decision_reason="alpha",
        filter_reasons=["remote:not_verified", "salary:open_range_too_low"],
        timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="2", track="backend", review_state="UNREVIEWED",
        decision="REJECT", decision_reason="alpha", filter_reasons=["remote:not_verified"],
        timestamp=timestamp,
    )
    _insert_score(
        conn, source="hh.ru", vacancy_id="3", track="backend", review_state="UNREVIEWED",
        decision="REJECT", decision_reason="beta",
        filter_reasons=["education:requirement_check"], timestamp=timestamp,
    )
    _insert_score(
        conn, source="career.habr.com", vacancy_id="h1", track="go",
        review_state="UNREVIEWED", decision="REJECT", decision_reason="alpha",
        filter_reasons=["language:english_requirement_check",
                        "salary:possible_below_threshold"],
        timestamp=timestamp,
    )

    _insert_attempt(
        conn, vacancy_id="101", company="Acme", name="Backend", status="success",
        run_id="run-a", timestamp=timestamp,
    )
    _insert_attempt(
        conn, vacancy_id="102", company="Acme", name="Backend", status="success",
        run_id="run-b", timestamp=timestamp,
    )
    _insert_attempt(
        conn, vacancy_id="103", company="Delta", name="QA", status="success",
        run_id="legacy-import:x:1", timestamp=timestamp,
    )
    _insert_attempt(
        conn, vacancy_id="104", company="Delta", name="QA", status="success",
        run_id="legacy-import:x:2", timestamp=timestamp,
    )
    _insert_attempt(
        conn, vacancy_id="105", company="Acme", name="Backend", status="success",
        run_id="legacy-import:x:3", timestamp=timestamp,
    )
    _insert_attempt(
        conn, vacancy_id="106", company="Acme", name="Backend",
        status="failed_before_submit", run_id="run-c", timestamp=timestamp,
    )

    _insert_negotiation(conn, vacancy_id="101", status="not_viewed", timestamp=timestamp)
    _insert_negotiation(conn, vacancy_id="102", status="viewed", timestamp=timestamp)
    _insert_negotiation(conn, vacancy_id="999", status="discard", timestamp=timestamp)

    _insert_campaign_run(
        conn, campaign_id="c1", source="hh.ru", status="ok", error_count=2,
        matched_count=10, started_at=timestamp,
    )
    _insert_campaign_run(
        conn, campaign_id="c2", source="hh.ru", status="partial", error_count=1,
        matched_count=5, started_at=timestamp,
    )
    _insert_campaign_run(
        conn, campaign_id="c3", source="career.habr.com", status="truncated",
        error_count=3, matched_count=0, started_at=timestamp,
    )
    _insert_campaign_run(
        conn, campaign_id="c4", source="career.habr.com", status="failed",
        error_count=0, matched_count=0, started_at=timestamp,
    )
    _insert_campaign_run(
        conn, campaign_id="c5", source="hh.ru", status="ok", error_count=0,
        matched_count=0, started_at=old,
    )

    _insert_execution(
        conn, execution_id="e1", sources=["hh.ru"], status="scan_complete",
        created_at=timestamp,
    )
    _insert_execution(
        conn, execution_id="e2", sources=["hh.ru", "career.habr.com"],
        status="scan_partial", created_at=yesterday,
    )
    _insert_execution(
        conn, execution_id="e3", sources=["career.habr.com"], status="technical_budget",
        created_at=old,
    )


@pytest.fixture()
def report_db(tmp_path):
    db_path = tmp_path / "state.sqlite3"
    store = Store(db_path)
    conn = store.connect()
    try:
        _populate(conn)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _report(db_path):
    return build_report(db_path)


def test_descriptions_section(report_db):
    descriptions = _report(report_db)["descriptions"]
    assert descriptions["total"] == 6
    assert descriptions["full_description"] == 3
    assert descriptions["provisional"] == 1
    assert descriptions["missing"] == 1
    assert descriptions["provisional_missing"] == 2
    assert descriptions["full_pct"] == 50.0
    assert descriptions["by_source"]["hh.ru"] == {
        "total": 4,
        "full_description": 2,
        "provisional": 1,
        "missing": 1,
        "provisional_missing": 2,
        "full_pct": 50.0,
    }
    assert descriptions["by_source"]["career.habr.com"]["total"] == 2
    assert descriptions["by_source"]["career.habr.com"]["full_description"] == 1
    assert descriptions["by_source"]["career.habr.com"]["full_pct"] == 50.0


def test_pagination_section(report_db):
    pagination = _report(report_db)["pagination"]
    campaign_7d = pagination["campaign_runs"]["7d"]
    campaign_all = pagination["campaign_runs"]["all"]
    assert campaign_7d["hh.ru"] == {
        "total": 2, "ok": 1, "truncated": 0, "partial": 1, "failed": 0, "other": 0,
    }
    assert campaign_all["hh.ru"]["total"] == 3
    assert campaign_all["hh.ru"]["ok"] == 2
    assert campaign_7d["career.habr.com"]["truncated"] == 1
    assert campaign_7d["career.habr.com"]["failed"] == 1

    execution_7d = pagination["execution_campaigns"]["7d"]
    execution_all = pagination["execution_campaigns"]["all"]
    assert execution_7d["hh.ru"] == {
        "total": 2, "ok": 1, "truncated": 0, "partial": 1, "failed": 0, "other": 0,
    }
    assert execution_7d["career.habr.com"] == {
        "total": 1, "ok": 0, "truncated": 0, "partial": 1, "failed": 0, "other": 0,
    }
    assert execution_all["career.habr.com"]["total"] == 2
    assert execution_all["career.habr.com"]["truncated"] == 1


def test_reject_reasons_section(report_db):
    reject = _report(report_db)["reject_reasons"]
    top = {item["reason"]: item["count"] for item in reject["top"]}
    assert top == {"alpha": 3, "beta": 2, "stuck": 2}
    assert reject["filter_reasons"] == {
        "remote:not_verified": 2,
        "education:requirement_check": 1,
        "salary:possible_below_threshold": 1,
        "salary:open_range_too_low": 1,
        "language:english_requirement_check": 1,
    }


def test_stuck_approved_section(report_db):
    stuck = _report(report_db)["stuck_approved"]
    assert stuck["approved_with_non_apply_decision"] == 4
    assert stuck["approved_ready_reject_without_attempts"] == 1
    assert stuck["needs_manual_reapproval"] == 1


def test_duplicate_applies_section(report_db):
    duplicates = _report(report_db)["duplicate_applies"]
    assert duplicates["all"]["groups"] == 2
    assert duplicates["all"]["extra_applies"] == 3
    assert duplicates["all"]["top"][0] == {
        "company": "Acme",
        "title": "Backend",
        "count": 3,
        "vacancy_ids": ["101", "102", "105"],
    }
    assert duplicates["live"]["groups"] == 1
    assert duplicates["live"]["extra_applies"] == 1
    assert duplicates["live"]["top"][0]["vacancy_ids"] == ["101", "102"]


def test_empty_company_section(report_db):
    company = _report(report_db)["empty_company"]
    assert company["total"] == 6
    assert company["empty_company"] == 2
    assert company["empty_pct"] == 33.3
    assert company["by_source"]["hh.ru"] == {
        "total": 4, "empty_company": 1, "empty_pct": 25.0,
    }
    assert company["by_source"]["career.habr.com"] == {
        "total": 2, "empty_company": 1, "empty_pct": 50.0,
    }


def test_source_errors_section(report_db):
    by_source = _report(report_db)["source_errors"]["by_source"]
    assert by_source["hh.ru"] == {
        "runs": 3,
        "ok": 2,
        "partial": 1,
        "truncated": 0,
        "failed": 0,
        "total_errors": 3,
        "total_matched": 15,
    }
    assert by_source["career.habr.com"] == {
        "runs": 2,
        "ok": 0,
        "partial": 0,
        "truncated": 1,
        "failed": 1,
        "total_errors": 3,
        "total_matched": 0,
    }


def test_unsynced_negotiations_section(report_db):
    negotiations = _report(report_db)["unsynced_negotiations"]
    assert negotiations["live_hh_applications"] == 3
    assert negotiations["synced_count"] == 2
    assert negotiations["unsynced_count"] == 1
    assert negotiations["unsynced_pct"] == 33.3
    assert negotiations["negotiation_statuses_total"] == 3
    assert negotiations["negotiation_statuses"] == {
        "not_viewed": 1,
        "viewed": 1,
        "discard": 1,
        "interview": 0,
        "other": 0,
    }


def test_format_report_contains_every_section(report_db):
    text = format_report(_report(report_db))
    for heading in (
        "== descriptions",
        "== pagination",
        "== reject_reasons",
        "== stuck_approved",
        "== duplicate_applies",
        "== empty_company",
        "== source_errors",
        "== unsynced_negotiations",
    ):
        assert heading in text


def test_cli_json_output(report_db, tmp_path, capsys):
    code = main([
        "--data-dir", str(tmp_path / "data"),
        "doctor", "--db", str(report_db), "--json",
    ])
    captured = capsys.readouterr()
    assert code == 0
    report = json.loads(captured.out)
    assert report["descriptions"]["total"] == 6
    assert report["unsynced_negotiations"]["unsynced_count"] == 1
    assert report["stuck_approved"]["needs_manual_reapproval"] == 1
    assert captured.err  # install summary is kept off the JSON stream


def test_cli_save_report(report_db, tmp_path):
    save_path = tmp_path / "reports" / "doctor.json"
    code = main([
        "--data-dir", str(tmp_path / "data"),
        "doctor", "--db", str(report_db), "--save", str(save_path),
    ])
    assert code == 0
    report = json.loads(save_path.read_text(encoding="utf-8"))
    assert report["pagination"]["window_days"] == 7
    assert report["duplicate_applies"]["all"]["extra_applies"] == 3


def test_missing_database_returns_error(tmp_path, capsys):
    missing = tmp_path / "missing.sqlite3"
    code = run_doctor(missing, as_json=True)
    captured = capsys.readouterr()
    assert code == 2
    assert "database not found" in captured.err
    assert not missing.exists()


def test_readonly_report_does_not_touch_database(report_db):
    before = report_db.stat().st_mtime_ns
    build_report(report_db)
    after = report_db.stat().st_mtime_ns
    assert before == after
