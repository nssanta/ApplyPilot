from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .storage import AUTO_APPROVAL_REASON

KEY_FILTER_REASONS = (
    "remote:not_verified",
    "education:requirement_check",
    "salary:possible_below_threshold",
    "salary:open_range_too_low",
    "language:english_requirement_check",
)

PAGINATION_OK = {"ok", "empty_verified", "target_reached", "scan_complete"}
PAGINATION_TRUNCATED = {"truncated", "technical_budget"}
PAGINATION_PARTIAL = {"partial", "scan_partial"}
PAGINATION_FAILED = {"failed", "platform_blocked", "user_required"}

NEGOTIATION_KEYS = ("not_viewed", "viewed", "discard", "interview")


def _pct(part: int, total: int) -> float:
    return round(part * 100.0 / total, 1) if total else 0.0


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _descriptions(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT source,
               COUNT(*) AS total,
               SUM(CASE WHEN json_extract(payload_json, '$.description_status') = 'ok'
                        THEN 1 ELSE 0 END) AS full_n,
               SUM(CASE WHEN json_extract(payload_json, '$.description_status') = 'provisional'
                        THEN 1 ELSE 0 END) AS provisional_n,
               SUM(CASE WHEN json_extract(payload_json, '$.description_status') = 'missing'
                        THEN 1 ELSE 0 END) AS missing_n
        FROM vacancies
        GROUP BY source
        ORDER BY source
        """
    ).fetchall()
    by_source: dict[str, dict[str, Any]] = {}
    total = full = provisional = missing = 0
    for row in rows:
        source_total = int(row["total"] or 0)
        source_full = int(row["full_n"] or 0)
        source_provisional = int(row["provisional_n"] or 0)
        source_missing = int(row["missing_n"] or 0)
        by_source[str(row["source"])] = {
            "total": source_total,
            "full_description": source_full,
            "provisional": source_provisional,
            "missing": source_missing,
            "provisional_missing": source_provisional + source_missing,
            "full_pct": _pct(source_full, source_total),
        }
        total += source_total
        full += source_full
        provisional += source_provisional
        missing += source_missing
    return {
        "total": total,
        "full_description": full,
        "provisional": provisional,
        "missing": missing,
        "provisional_missing": provisional + missing,
        "full_pct": _pct(full, total),
        "by_source": by_source,
    }


def _empty_run_stats() -> dict[str, int]:
    return {"total": 0, "ok": 0, "truncated": 0, "partial": 0, "failed": 0, "other": 0}


def _classify_run_status(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in PAGINATION_OK:
        return "ok"
    if normalized in PAGINATION_TRUNCATED:
        return "truncated"
    if normalized in PAGINATION_PARTIAL:
        return "partial"
    if normalized in PAGINATION_FAILED:
        return "failed"
    return "other"


def _aggregate_runs(rows: list[tuple[str, str]]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for source, status in rows:
        source = source or "(unknown)"
        stats = result.setdefault(source, _empty_run_stats())
        stats["total"] += 1
        stats[_classify_run_status(status)] += 1
    return dict(sorted(result.items()))


def _pagination(conn: sqlite3.Connection) -> dict[str, Any]:
    cutoff = (datetime.now(UTC) - timedelta(days=7)).isoformat()

    campaign_rows = conn.execute(
        "SELECT source, status, started_at FROM campaign_runs"
    ).fetchall()
    campaign_all = _aggregate_runs(
        [(str(row["source"] or ""), str(row["status"] or "")) for row in campaign_rows]
    )
    campaign_7d = _aggregate_runs([
        (str(row["source"] or ""), str(row["status"] or ""))
        for row in campaign_rows
        if str(row["started_at"] or "") >= cutoff
    ])

    execution_rows = [dict(row) for row in conn.execute(
        "SELECT spec_json, status, created_at FROM execution_campaigns"
    ).fetchall()]
    execution_all_pairs: list[tuple[str, str]] = []
    execution_7d_pairs: list[tuple[str, str]] = []
    for row in execution_rows:
        sources = _execution_sources(row["spec_json"])
        pairs = [(source, str(row["status"] or "")) for source in sources]
        execution_all_pairs.extend(pairs)
        if str(row["created_at"] or "") >= cutoff:
            execution_7d_pairs.extend(pairs)

    return {
        "window_days": 7,
        "campaign_runs": {
            "7d": campaign_7d,
            "all": campaign_all,
        },
        "execution_campaigns": {
            "7d": _aggregate_runs(execution_7d_pairs),
            "all": _aggregate_runs(execution_all_pairs),
        },
    }


def _execution_sources(spec_json: str) -> list[str]:
    try:
        spec = json.loads(spec_json or "{}")
    except (TypeError, ValueError):
        return ["(unknown)"]
    sources = spec.get("sources") if isinstance(spec, dict) else None
    if not isinstance(sources, list) or not sources:
        return ["(unknown)"]
    return [str(source) for source in sources]


def _reject_reasons(conn: sqlite3.Connection) -> dict[str, Any]:
    top = [
        {"reason": str(row["decision_reason"] or ""), "count": int(row["count"] or 0)}
        for row in conn.execute(
            """
            SELECT decision_reason, COUNT(*) AS count
            FROM vacancy_track_scores
            WHERE decision = 'REJECT'
            GROUP BY decision_reason
            ORDER BY count DESC, decision_reason
            LIMIT 20
            """
        ).fetchall()
    ]
    counts = {key: 0 for key in KEY_FILTER_REASONS}
    placeholders = ",".join("?" for _ in KEY_FILTER_REASONS)
    rows = conn.execute(
        f"""
        SELECT value, COUNT(DISTINCT row_id) AS count
        FROM (
            SELECT scores.rowid AS row_id, reasons.value AS value
            FROM vacancy_track_scores AS scores,
                 json_each(CASE WHEN json_valid(scores.filter_reasons_json)
                                THEN scores.filter_reasons_json ELSE '[]' END) AS reasons
            WHERE reasons.value IN ({placeholders})
            UNION ALL
            SELECT scores.rowid AS row_id, probs.value AS value
            FROM vacancy_track_scores AS scores,
                 json_each(CASE WHEN json_valid(scores.problems_json)
                                THEN scores.problems_json ELSE '[]' END) AS probs
            WHERE probs.value IN ({placeholders})
        )
        GROUP BY value
        """,
        (*KEY_FILTER_REASONS, *KEY_FILTER_REASONS),
    ).fetchall()
    for row in rows:
        counts[str(row["value"])] = int(row["count"] or 0)
    return {"top": top, "filter_reasons": counts}


def _stuck_approved(conn: sqlite3.Connection) -> dict[str, Any]:
    approved_non_apply = conn.execute(
        """
        SELECT COUNT(*)
        FROM vacancy_track_scores
        WHERE review_state = 'APPROVED'
          AND decision IN ('REJECT', 'BLOCKED', 'REVIEW')
        """
    ).fetchone()[0]
    ready_reject_without_attempts = conn.execute(
        """
        SELECT COUNT(*)
        FROM vacancy_track_scores AS scores
        JOIN vacancies AS vacancies
          ON vacancies.account = scores.account
         AND vacancies.source = scores.source
         AND vacancies.vacancy_id = scores.vacancy_id
        WHERE scores.review_state = 'APPROVED'
          AND scores.decision = 'REJECT'
          AND vacancies.application_state = 'READY_TO_APPLY'
          AND NOT EXISTS (
              SELECT 1 FROM attempts
              WHERE attempts.account = scores.account
                AND attempts.vacancy_id = scores.vacancy_id
          )
        """
    ).fetchone()[0]
    needs_manual = conn.execute(
        """
        SELECT COUNT(*)
        FROM vacancy_track_scores AS scores
        JOIN vacancies AS vacancies
          ON vacancies.account = scores.account
         AND vacancies.source = scores.source
         AND vacancies.vacancy_id = scores.vacancy_id
        WHERE scores.review_state = 'APPROVED'
          AND scores.review_reason = ?
          AND COALESCE(json_extract(vacancies.payload_json, '$.auto_apply_eligible'), 0) != 1
          AND UPPER(scores.decision) != 'APPLY'
        """,
        (AUTO_APPROVAL_REASON,),
    ).fetchone()[0]
    return {
        "approved_with_non_apply_decision": int(approved_non_apply or 0),
        "approved_ready_reject_without_attempts": int(ready_reject_without_attempts or 0),
        "needs_manual_reapproval": int(needs_manual or 0),
    }


def _duplicate_scope(conn: sqlite3.Connection, *, live: bool) -> dict[str, Any]:
    condition = "status = 'success'"
    if live:
        condition += " AND run_id NOT LIKE 'legacy-import%'"
    rows = conn.execute(
        f"""
        SELECT company, name, COUNT(*) AS count
        FROM attempts
        WHERE {condition}
        GROUP BY company, name
        HAVING COUNT(*) > 1
        ORDER BY count DESC, company, name
        """
    ).fetchall()
    extra = sum(int(row["count"] or 0) - 1 for row in rows)
    top: list[dict[str, Any]] = []
    for row in rows[:5]:
        vacancies = [
            str(item[0])
            for item in conn.execute(
                f"SELECT vacancy_id FROM attempts WHERE {condition} "
                "AND company = ? AND name = ? ORDER BY vacancy_id",
                (row["company"], row["name"]),
            ).fetchall()
        ]
        top.append({
            "company": str(row["company"] or ""),
            "title": str(row["name"] or ""),
            "count": int(row["count"] or 0),
            "vacancy_ids": vacancies,
        })
    return {"groups": len(rows), "extra_applies": extra, "top": top}


def _duplicate_applies(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "all": _duplicate_scope(conn, live=False),
        "live": _duplicate_scope(conn, live=True),
    }


def _empty_company(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT source,
               COUNT(*) AS total,
               SUM(CASE WHEN company IS NULL OR TRIM(company) = '' THEN 1 ELSE 0 END) AS empty_n
        FROM vacancies
        GROUP BY source
        ORDER BY source
        """
    ).fetchall()
    by_source: dict[str, dict[str, Any]] = {}
    total = empty = 0
    for row in rows:
        source_total = int(row["total"] or 0)
        source_empty = int(row["empty_n"] or 0)
        by_source[str(row["source"])] = {
            "total": source_total,
            "empty_company": source_empty,
            "empty_pct": _pct(source_empty, source_total),
        }
        total += source_total
        empty += source_empty
    return {
        "total": total,
        "empty_company": empty,
        "empty_pct": _pct(empty, total),
        "by_source": by_source,
    }


def _source_errors(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT source,
               COUNT(*) AS runs,
               SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
               SUM(CASE WHEN status = 'partial' THEN 1 ELSE 0 END) AS partial,
               SUM(CASE WHEN status = 'truncated' THEN 1 ELSE 0 END) AS truncated,
               SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
               COALESCE(SUM(error_count), 0) AS total_errors,
               COALESCE(SUM(matched_count), 0) AS total_matched
        FROM campaign_runs
        GROUP BY source
        ORDER BY source
        """
    ).fetchall()
    by_source: dict[str, dict[str, int]] = {}
    for row in rows:
        by_source[str(row["source"])] = {
            "runs": int(row["runs"] or 0),
            "ok": int(row["ok"] or 0),
            "partial": int(row["partial"] or 0),
            "truncated": int(row["truncated"] or 0),
            "failed": int(row["failed"] or 0),
            "total_errors": int(row["total_errors"] or 0),
            "total_matched": int(row["total_matched"] or 0),
        }
    return {"by_source": by_source}


def _unsynced_negotiations(conn: sqlite3.Connection) -> dict[str, Any]:
    live_keys = {
        (str(row["account"]), str(row["vacancy_id"]))
        for row in conn.execute(
            """
            SELECT account, vacancy_id
            FROM vacancies
            WHERE source = 'hh.ru' AND application_state = 'APPLIED_CONFIRMED'
            UNION
            SELECT account, vacancy_id
            FROM attempts
            WHERE status = 'success' AND run_id NOT LIKE 'legacy-import%'
            """
        ).fetchall()
    }
    negotiation_keys = {
        (str(row["account"]), str(row["vacancy_id"]))
        for row in conn.execute(
            "SELECT account, vacancy_id FROM negotiation_statuses"
        ).fetchall()
    }
    synced = len(live_keys & negotiation_keys)
    unsynced = len(live_keys) - synced
    breakdown = {
        str(row["status"]): int(row["count"] or 0)
        for row in conn.execute(
            "SELECT status, COUNT(*) AS count FROM negotiation_statuses GROUP BY status"
        ).fetchall()
    }
    statuses = {key: breakdown.pop(key, 0) for key in NEGOTIATION_KEYS}
    statuses["other"] = sum(breakdown.values())
    return {
        "live_hh_applications": len(live_keys),
        "synced_count": synced,
        "unsynced_count": unsynced,
        "unsynced_pct": _pct(unsynced, len(live_keys)),
        "negotiation_statuses_total": len(negotiation_keys),
        "negotiation_statuses": statuses,
    }


def build_report(db_path: Path) -> dict[str, Any]:
    db_path = Path(db_path)
    conn = _connect_readonly(db_path)
    try:
        return {
            "database": str(db_path),
            "descriptions": _descriptions(conn),
            "pagination": _pagination(conn),
            "reject_reasons": _reject_reasons(conn),
            "stuck_approved": _stuck_approved(conn),
            "duplicate_applies": _duplicate_applies(conn),
            "empty_company": _empty_company(conn),
            "source_errors": _source_errors(conn),
            "unsynced_negotiations": _unsynced_negotiations(conn),
        }
    finally:
        conn.close()


def _format_run_stats(stats: dict[str, dict[str, int]]) -> list[str]:
    lines = []
    for source, values in stats.items():
        lines.append(
            f"    {source}: total={values['total']} ok={values['ok']} "
            f"truncated={values['truncated']} partial={values['partial']} "
            f"failed={values['failed']} other={values['other']}"
        )
    if not stats:
        lines.append("    —")
    return lines


def format_report(report: dict[str, Any]) -> str:
    lines = [f"ApplyPilot doctor (read-only): {report.get('database', '')}"]

    descriptions = report["descriptions"]
    lines.append("")
    lines.append("== descriptions")
    lines.append(
        f"  всего: {descriptions['total']} · full description: "
        f"{descriptions['full_description']} ({descriptions['full_pct']}%) · "
        f"provisional/missing: {descriptions['provisional_missing']}"
    )
    for source, values in descriptions["by_source"].items():
        lines.append(
            f"  {source}: total={values['total']} full={values['full_description']} "
            f"({values['full_pct']}%) provisional={values['provisional']} "
            f"missing={values['missing']}"
        )

    pagination = report["pagination"]
    lines.append("")
    lines.append("== pagination")
    for table in ("campaign_runs", "execution_campaigns"):
        for window in ("7d", "all"):
            lines.append(f"  {table} ({window}):")
            lines.extend(_format_run_stats(pagination[table][window]))

    reject = report["reject_reasons"]
    lines.append("")
    lines.append("== reject_reasons")
    lines.append("  top decision_reason (REJECT):")
    if reject["top"]:
        for item in reject["top"]:
            lines.append(f"    {item['count']:>6}  {item['reason']}")
    else:
        lines.append("    —")
    lines.append("  key filter_reasons:")
    for reason, count in reject["filter_reasons"].items():
        lines.append(f"    {count:>6}  {reason}")

    stuck = report["stuck_approved"]
    lines.append("")
    lines.append("== stuck_approved")
    lines.append(
        "  APPROVED + decision in REJECT/BLOCKED/REVIEW: "
        f"{stuck['approved_with_non_apply_decision']}"
    )
    lines.append(
        "  APPROVED + READY_TO_APPLY + REJECT без попыток: "
        f"{stuck['approved_ready_reject_without_attempts']}"
    )
    lines.append(f"  needs_manual_reapproval: {stuck['needs_manual_reapproval']}")

    lines.append("")
    lines.append("== duplicate_applies")
    for scope in ("all", "live"):
        values = report["duplicate_applies"][scope]
        lines.append(
            f"  {scope}: groups={values['groups']} extra_applies={values['extra_applies']}"
        )
        for item in values["top"]:
            ids = ",".join(item["vacancy_ids"][:5])
            lines.append(
                f"    {item['count']}× {item['company']} — {item['title']} ids={ids}"
            )

    company = report["empty_company"]
    lines.append("")
    lines.append("== empty_company")
    lines.append(
        f"  всего: {company['total']} · empty={company['empty_company']} "
        f"({company['empty_pct']}%)"
    )
    for source, values in company["by_source"].items():
        lines.append(
            f"  {source}: total={values['total']} empty={values['empty_company']} "
            f"({values['empty_pct']}%)"
        )

    lines.append("")
    lines.append("== source_errors")
    for source, values in report["source_errors"]["by_source"].items():
        lines.append(
            f"  {source}: runs={values['runs']} ok={values['ok']} "
            f"partial={values['partial']} truncated={values['truncated']} "
            f"failed={values['failed']} errors={values['total_errors']} "
            f"matched={values['total_matched']}"
        )

    negotiations = report["unsynced_negotiations"]
    lines.append("")
    lines.append("== unsynced_negotiations")
    lines.append(
        f"  live HH applications: {negotiations['live_hh_applications']} · "
        f"synced: {negotiations['synced_count']} · "
        f"unsynced: {negotiations['unsynced_count']} ({negotiations['unsynced_pct']}%)"
    )
    lines.append(
        "  negotiation statuses: "
        + " · ".join(
            f"{key}={value}" for key, value in negotiations["negotiation_statuses"].items()
        )
    )
    return "\n".join(lines)


def _online_check() -> dict[str, Any]:
    request = urllib.request.Request(
        "https://hh.ru", headers={"User-Agent": "ApplyPilot/0.1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return {"url": "https://hh.ru", "status": int(response.status)}
    except (urllib.error.URLError, OSError) as exc:
        return {"url": "https://hh.ru", "error": str(exc)[:240]}


def run_doctor(
    db_path: Path,
    *,
    as_json: bool = False,
    save_path: Path | None = None,
    online: bool = False,
) -> int:
    db_path = Path(db_path)
    if not db_path.exists():
        print(f"doctor: database not found: {db_path}", file=sys.stderr)
        return 2
    try:
        report = build_report(db_path)
    except sqlite3.Error as exc:
        print(f"doctor: cannot read database ({str(exc)[:240]})", file=sys.stderr)
        return 2
    if online:
        report["network"] = _online_check()
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if save_path is not None:
        save_path = Path(save_path)
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(payload + "\n", encoding="utf-8")
    if as_json:
        print(payload)
    else:
        print(format_report(report))
        if online:
            network = report["network"]
            print(f"network: {network.get('status', network.get('error', ''))}")
    return 0
