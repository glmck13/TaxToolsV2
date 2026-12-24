#!/usr/bin/env python3
"""
Firm-Wide Client Triage Roster API Endpoint.
Method:   GET (?tax_year=2026)

Drives the Phase 1 Triage Dashboard exclusively from `engaged_clients`
(clients with signed engagements imported by `uber_ingest_engagements.py`),
joined with `client_workflow` and materialized effective readiness metrics
in `client_reconciliations`.
"""

import os

from uber_core import (
    connect_db,
    get_cgi_query_params,
    get_default_tax_year,
    send_error,
    send_json,
    utc_now_iso,
)


def main() -> None:
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    if method != "GET":
        send_error(f"Expected GET, got {method}", status_code=405)
        return

    params = get_cgi_query_params()
    tax_year = str(params.get("tax_year") or get_default_tax_year()).strip()

    conn = connect_db()
    try:
        rows = conn.execute(
            """
            SELECT
                e.qbo_id,
                e.client_name,
                e.sp_folder,
                w.lifecycle_stage,
                w.readiness_status,
                w.readiness_override_by,
                w.readiness_override_at,
                w.assigned_preparer,
                w.refresh_pending,
                w.pa_event_pending,
                w.last_error,
                r.readiness_tier,
                r.blocker_count,
                r.matched_count,
                r.partial_count,
                r.missing_count,
                r.total_slots,
                r.extra_uploads_count,
                r.completion_pct,
                COALESCE(
                    NULLIF(TRIM(json_extract(r.reconciliation_json, '$.checklist_source')), ''),
                    'proconnect'
                ) AS checklist_source,
                r.last_client_upload_at,
                r.last_openai_scan_at,
                r.updated_at AS last_scanned_at
            FROM engaged_clients e
            INNER JOIN client_workflow w
              ON e.qbo_id = w.qbo_id AND e.tax_year = w.tax_year
            LEFT JOIN client_reconciliations r
              ON e.qbo_id = r.qbo_id AND e.tax_year = r.tax_year
            WHERE e.tax_year = ?
            ORDER BY e.client_name COLLATE NOCASE ASC
            """,
            (tax_year,),
        ).fetchall()
    finally:
        conn.close()

    clients = []
    valid_statuses = {"Incomplete", "Ready_For_Prep", "In_Progress", "Done"}
    status_to_count_key = {
        "Incomplete": "incomplete",
        "Ready_For_Prep": "ready_for_prep",
        "In_Progress": "in_progress",
        "Done": "done",
        "Filed_Archived": "filed_archived",
    }

    counts = {
        "total_clients": 0,
        "incomplete": 0,
        "ready_for_prep": 0,
        "in_progress": 0,
        "done": 0,
        "filed_archived": 0,
        "pending_refreshes": 0,
    }

    for row in rows:
        qid = str(row["qbo_id"])
        stage = row["lifecycle_stage"]
        readiness_status = row["readiness_status"]
        is_scanned = row["last_scanned_at"] is not None
        tier = row["readiness_tier"] if is_scanned else "Not_Scanned"
        blocker_cnt = int(row["blocker_count"] or 0)
        matched_cnt = int(row["matched_count"] or 0)
        partial_cnt = int(row["partial_count"] or 0)
        missing_cnt = int(row["missing_count"] or 0)
        total_slots = int(row["total_slots"] or 0)
        extra_uploads_cnt = int(row["extra_uploads_count"] or 0)
        completion_pct = round(float(row["completion_pct"] or 0.0), 2) if is_scanned else 0.0
        checklist_source = (
            str(row["checklist_source"] or "proconnect").strip().lower()
            if is_scanned
            else "proconnect"
        )

        ref_pend = bool(row["refresh_pending"])
        pa_pend = bool(row["pa_event_pending"])

        if stage == "Filed_Archived":
            effective_status = "Filed_Archived"
        elif readiness_status in valid_statuses:
            effective_status = readiness_status
        elif tier == "Ready":
            effective_status = "Ready_For_Prep"
        else:
            effective_status = "Incomplete"

        counts["total_clients"] += 1
        counts[status_to_count_key[effective_status]] += 1
        if ref_pend:
            counts["pending_refreshes"] += 1

        clients.append(
            {
                "qbo_id": qid,
                "client_name": row["client_name"],
                "sp_folder": row["sp_folder"],
                "checklist_source": checklist_source,
                "readiness_tier": tier,
                "readiness_status": readiness_status,
                "readiness_override_by": row["readiness_override_by"],
                "readiness_override_at": row["readiness_override_at"],
                "blocker_count": blocker_cnt,
                "matched_count": matched_cnt,
                "partial_count": partial_cnt,
                "missing_count": missing_cnt,
                "total_slots": total_slots,
                "extra_uploads_count": extra_uploads_cnt,
                "completion_pct": completion_pct,
                "lifecycle_stage": stage,
                "assigned_preparer": row["assigned_preparer"],
                "refresh_pending": ref_pend,
                "pa_event_pending": pa_pend,
                "last_scanned_at": row["last_scanned_at"],
                "last_openai_scan_at": row["last_openai_scan_at"],
                "last_client_upload_at": row["last_client_upload_at"],
                "last_error": row["last_error"],
            }
        )

    tier_order = {"Ready": 1, "Prep_Startable": 2, "Blocked": 3, "Not_Scanned": 4}
    clients.sort(
        key=lambda c: (
            4 if c["lifecycle_stage"] == "Filed_Archived" else 1,
            tier_order.get(c["readiness_tier"], 4),
            (c["client_name"] or "").lower(),
        )
    )

    send_json(
        {
            "ok": True,
            "tax_year": tax_year,
            "generated_at": utc_now_iso(),
            "summary_counts": counts,
            "clients": clients,
        },
        status_code=200,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
