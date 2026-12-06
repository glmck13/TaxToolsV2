#!/usr/bin/env python3
"""
Firm-Wide Client Triage Roster API Endpoint.
Method:   GET (?tax_year=2026)

Drives the Phase 1 Triage Dashboard exclusively from `engaged_clients`
(clients with signed engagements imported by `uber_ingest_engagements.py`),
joined with `client_workflow`, `client_reconciliations`, and live
`preparer_annotations` overrides & promoted uploads.
"""

import json
import os
from typing import Dict, Set

from uber_core import (
    connect_db,
    evaluate_readiness,
    get_cgi_query_params,
    get_default_tax_year,
    send_error,
    send_json,
    utc_now_iso,
)

PROMOTED_EXTRA_STATUSES = {"Matched"}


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
                r.reconciliation_json,
                r.last_client_upload_at,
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

        ann_rows = conn.execute(
            """
            SELECT qbo_id, item_key, manual_status
            FROM preparer_annotations
            WHERE tax_year = ? AND manual_status IS NOT NULL
            """,
            (tax_year,),
        ).fetchall()
    finally:
        conn.close()

    overrides_by_qbo: Dict[str, Dict[int, str]] = {}
    promoted_by_qbo: Dict[str, Set[str]] = {}
    for a in ann_rows:
        qid = str(a["qbo_id"])
        key = a["item_key"] or ""
        ms = a["manual_status"]
        if key.startswith("slot:"):
            try:
                slot_idx = int(key.split(":", 1)[1])
                overrides_by_qbo.setdefault(qid, {})[slot_idx] = ms
            except (ValueError, IndexError):
                continue
        elif key.startswith("extra:") and ms in PROMOTED_EXTRA_STATUSES:
            promoted_by_qbo.setdefault(qid, set()).add(key.split(":", 1)[1])

    clients = []
    counts = {
        "total_clients": 0,
        "ready": 0,
        "prep_startable": 0,
        "blocked": 0,
        "not_scanned": 0,
        "filed_archived": 0,
        "pending_refreshes": 0,
    }

    for row in rows:
        qid = str(row["qbo_id"])
        stage = row["lifecycle_stage"]
        is_scanned = row["last_scanned_at"] is not None
        tier = row["readiness_tier"] if is_scanned else "Not_Scanned"
        blocker_cnt = int(row["blocker_count"] or 0)
        matched_cnt = int(row["matched_count"] or 0)
        partial_cnt = int(row["partial_count"] or 0)
        missing_cnt = int(row["missing_count"] or 0)
        total_slots = int(row["total_slots"] or 0)
        extra_uploads_cnt = int(row["extra_uploads_count"] or 0)
        checklist_source = "proconnect"

        recon = None
        if is_scanned and row["reconciliation_json"]:
            recon = json.loads(row["reconciliation_json"])
            checklist_source = str(recon.get("checklist_source") or "").strip().lower()

        # Dynamically merge preparer slot overrides and promoted extra uploads
        slot_overrides = overrides_by_qbo.get(qid)
        promoted_extras = promoted_by_qbo.get(qid)
        if recon is not None and (slot_overrides or promoted_extras):
            slots = [dict(s) for s in (recon.get("checklist_results") or [])]
            for s in slots:
                idx = int(s["slot_index"])
                if slot_overrides and idx in slot_overrides:
                    s["effective_status"] = slot_overrides[idx]
                else:
                    s["effective_status"] = s.get("status") or "Missing"

            remaining_extras = []
            for ex in recon.get("extra_or_unmatched_uploads") or []:
                fp = ex.get("file_path") or ""
                if promoted_extras and fp in promoted_extras:
                    slots.append(
                        {
                            "slot_index": len(slots),
                            "expected_doc_type": "other",
                            "checklist_text": ex.get("detected_summary") or fp,
                            "status": "Matched",
                            "effective_status": "Matched",
                            "blocker_severity": "Soft_Deduction",
                            "origin": "manual_promoted",
                        }
                    )
                else:
                    remaining_extras.append(ex)

            tier, blocker_cnt = evaluate_readiness(
                slots,
                remaining_extras,
                checklist_source=checklist_source,
            )
            total_slots = len(slots)
            matched_cnt = sum(
                1 for s in slots if s["effective_status"] in ("Matched", "Waived_NA")
            )
            partial_cnt = sum(1 for s in slots if s["effective_status"] == "Partial")
            missing_cnt = sum(
                1
                for s in slots
                if s["effective_status"]
                in ("Missing", "Wrong_Tax_Year", "Encrypted_Unreadable")
            )
            extra_uploads_cnt = len(remaining_extras)

        ref_pend = bool(row["refresh_pending"])
        pa_pend = bool(row["pa_event_pending"])

        counts["total_clients"] += 1
        if stage == "Filed_Archived":
            counts["filed_archived"] += 1
        elif not is_scanned:
            counts["not_scanned"] += 1
        elif tier == "Ready":
            counts["ready"] += 1
        elif tier == "Prep_Startable":
            counts["prep_startable"] += 1
        else:
            counts["blocked"] += 1

        if ref_pend:
            counts["pending_refreshes"] += 1

        completion_pct = round((matched_cnt / total_slots) * 100.0, 2) if total_slots > 0 else 0.0

        clients.append(
            {
                "qbo_id": qid,
                "client_name": row["client_name"],
                "sp_folder": row["sp_folder"],
                "checklist_source": checklist_source,
                "readiness_tier": tier,
                "lifecycle_stage": stage,
                "assigned_preparer": row["assigned_preparer"],
                "matched_count": matched_cnt,
                "partial_count": partial_cnt,
                "missing_count": missing_cnt,
                "total_slots": total_slots,
                "extra_uploads_count": extra_uploads_cnt,
                "completion_pct": completion_pct,
                "blocker_count": blocker_cnt,
                "refresh_pending": ref_pend,
                "pa_event_pending": pa_pend,
                "last_scanned_at": row["last_scanned_at"],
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