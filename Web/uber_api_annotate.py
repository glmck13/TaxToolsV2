#!/usr/bin/env python3
"""
Preparer Annotations, Workflow & Virtual File Alias Update Endpoint.
Method:   POST

Handles:
  1. `workflow_update`: updating `lifecycle_stage` (Intake, Ready_For_Prep, In_Prep, Review),
     `assigned_preparer`, and/or `readiness_status` (note: transitioning to `Filed_Archived`
     must go through `uber_api_archive.py` so the historical SharePoint HTML snapshot is generated).
  2. `item_update`: upserting `ta_disposition`, `ta_note`, `doc_class`, `bu_included`, and
     optional `manual_checklist_num` in `preparer_annotations` keyed by `slot:<index>` or
     `extra:<rel_path>[#p<page>]`, recomputing materialized `client_reconciliations`
     summary counts, and auto-promoting `Intake` -> `Ready_For_Prep` if a disposition
     change clears blockers.
  3. `alias_update`: persisting explicit `alias_mode` (`auto_ai` | `manual` | `original`)
     and optional `manual_name` in `file_aliases` keyed by `(qbo_id, tax_year, sp_unique_id)`.

Requires non-empty `actor` initials/name for audit attribution and blocks edits with
409 Conflict if `lifecycle_stage == 'Filed_Archived'`.
"""

import re
from typing import Any, Dict, Optional

from uber_core import (
    VALID_ALIAS_MODES,
    VALID_LIFECYCLE_STAGES,
    VALID_READINESS_STATUSES,
    VALID_TA_DISPOSITIONS,
    ai_tier_to_seed_status,
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    is_valid_item_key,
    normalize_doc_class,
    normalize_sp_unique_id,
    read_cgi_json_body,
    recompute_effective_reconciliation_stats,
    sanitize_actor,
    send_error,
    send_json,
    set_file_alias,
    utc_now_iso,
)

DIGITS_PATTERN = re.compile(r"^\d+$")


def _parse_manual_checklist_num(raw_val: object) -> Optional[int]:
    if raw_val is None:
        return None
    if isinstance(raw_val, bool):
        raise ValueError("manual_checklist_num must be a positive integer or null.")
    if isinstance(raw_val, int):
        if raw_val <= 0:
            raise ValueError("manual_checklist_num must be a positive integer.")
        return raw_val
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            return None
        if not DIGITS_PATTERN.match(stripped):
            raise ValueError("manual_checklist_num must be a positive integer.")
        parsed = int(stripped)
        if parsed <= 0:
            raise ValueError("manual_checklist_num must be a positive integer.")
        return parsed
    raise ValueError("manual_checklist_num must be a positive integer or null.")


def _sync_effective_stats_and_stage(
    conn: Any,
    qbo_id: str,
    tax_year: str,
    now_iso: str,
    allow_stage_promote: bool,
) -> bool:
    """
    Recomputes and persists materialized `client_reconciliations` summary counts
    from `preparer_annotations`, and promotes `lifecycle_stage` from 'Intake' to
    'Ready_For_Prep' if `allow_stage_promote` is True and effective readiness is
    'Ready' or 'Prep_Startable'.
    """
    result = recompute_effective_reconciliation_stats(conn, qbo_id, tax_year)
    if result is None or not allow_stage_promote:
        return False

    tier = result[0]
    if tier in ("Ready", "Prep_Startable"):
        cur = conn.execute(
            """
            UPDATE client_workflow
            SET lifecycle_stage = 'Ready_For_Prep', updated_at = ?
            WHERE qbo_id = ? AND tax_year = ? AND lifecycle_stage = 'Intake'
            """,
            (now_iso, qbo_id, tax_year),
        )
        return cur.rowcount > 0
    return False


def main() -> None:
    try:
        payload = read_cgi_json_body()
    except PermissionError as e:
        send_error(str(e), status_code=405)
        return
    except Exception as e:
        send_error(f"Invalid JSON payload: {e}", status_code=400)
        return

    qbo_id = str(payload.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required 'qbo_id'.", status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()
    actor = sanitize_actor(payload.get("actor"))
    if not actor:
        send_error(
            "Preparer initials/name ('actor') are required before saving annotations or workflow updates.",
            status_code=400,
        )
        return

    wf_update = payload.get("workflow_update")
    item_update = payload.get("item_update")
    alias_update = payload.get("alias_update")
    if (
        not isinstance(wf_update, dict)
        and not isinstance(item_update, dict)
        and not isinstance(alias_update, dict)
    ):
        send_error(
            "Request must include 'workflow_update', 'item_update', and/or 'alias_update'.",
            status_code=400,
        )
        return

    now_iso = utc_now_iso()
    auto_promoted = False
    alias_state: Optional[Dict[str, Any]] = None
    conn = connect_db()
    try:
        with conn:
            if not get_engaged_client(conn, qbo_id, tax_year):
                send_error(
                    f"Client QBO ID '{qbo_id}' does not have an imported signed engagement for tax year {tax_year}.",
                    status_code=404,
                )
                return

            wf_row = conn.execute(
                "SELECT lifecycle_stage FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
                (qbo_id, tax_year),
            ).fetchone()

            if wf_row and wf_row["lifecycle_stage"] == "Filed_Archived":
                send_error(
                    "This return is locked in 'Filed_Archived' state and cannot be modified.",
                    status_code=409,
                )
                return

            explicit_stage_set = False
            if isinstance(wf_update, dict):
                if "lifecycle_stage" in wf_update and wf_update["lifecycle_stage"] is not None:
                    new_stage = str(wf_update["lifecycle_stage"]).strip()
                    if new_stage == "Filed_Archived":
                        send_error(
                            "Use uber_api_archive.py to freeze and archive a filed return.",
                            status_code=400,
                        )
                        return
                    if new_stage not in VALID_LIFECYCLE_STAGES:
                        send_error(f"Invalid lifecycle_stage '{new_stage}'.", status_code=400)
                        return
                    conn.execute(
                        """
                        UPDATE client_workflow
                        SET lifecycle_stage = ?, updated_at = ?
                        WHERE qbo_id = ? AND tax_year = ?
                        """,
                        (new_stage, now_iso, qbo_id, tax_year),
                    )
                    explicit_stage_set = True

                if "assigned_preparer" in wf_update:
                    raw_prep = wf_update["assigned_preparer"]
                    clean_prep = sanitize_actor(raw_prep) if raw_prep else None
                    conn.execute(
                        """
                        UPDATE client_workflow
                        SET assigned_preparer = ?, updated_at = ?
                        WHERE qbo_id = ? AND tax_year = ?
                        """,
                        (clean_prep, now_iso, qbo_id, tax_year),
                    )

                if "readiness_status" in wf_update:
                    raw_status = wf_update["readiness_status"]
                    if raw_status is None or str(raw_status).strip() == "":
                        recon_row = conn.execute(
                            """
                            SELECT readiness_tier
                            FROM client_reconciliations
                            WHERE qbo_id = ? AND tax_year = ?
                            """,
                            (qbo_id, tax_year),
                        ).fetchone()
                        fallback_status = (
                            ai_tier_to_seed_status(recon_row["readiness_tier"])
                            if recon_row
                            else "Incomplete"
                        )
                        conn.execute(
                            """
                            UPDATE client_workflow
                            SET readiness_status = ?,
                                readiness_override_by = NULL,
                                readiness_override_at = NULL,
                                updated_at = ?
                            WHERE qbo_id = ? AND tax_year = ?
                            """,
                            (fallback_status, now_iso, qbo_id, tax_year),
                        )
                    else:
                        new_status = str(raw_status).strip()
                        if new_status not in VALID_READINESS_STATUSES:
                            send_error(
                                f"Invalid readiness_status '{new_status}'.",
                                status_code=400,
                            )
                            return
                        conn.execute(
                            """
                            UPDATE client_workflow
                            SET readiness_status = ?,
                                readiness_override_by = ?,
                                readiness_override_at = ?,
                                updated_at = ?
                            WHERE qbo_id = ? AND tax_year = ?
                            """,
                            (new_status, actor, now_iso, now_iso, qbo_id, tax_year),
                        )

            if isinstance(item_update, dict):
                item_key = str(item_update.get("item_key") or "").strip()
                if not item_key or not is_valid_item_key(item_key):
                    send_error(
                        "Invalid or missing 'item_key' (must match 'slot:<index>' or 'extra:<path>[#p<page>]').",
                        status_code=400,
                    )
                    return

                existing = conn.execute(
                    """
                    SELECT ta_disposition, ta_note, doc_class, bu_included, manual_checklist_num
                    FROM preparer_annotations
                    WHERE qbo_id = ? AND tax_year = ? AND item_key = ?
                    """,
                    (qbo_id, tax_year, item_key),
                ).fetchone()

                if "ta_disposition" in item_update:
                    raw_disp = item_update["ta_disposition"]
                    if raw_disp is None or str(raw_disp).strip() == "":
                        ta_disposition = "Review"
                    else:
                        ta_disposition = str(raw_disp).strip()
                        if ta_disposition not in VALID_TA_DISPOSITIONS:
                            send_error(
                                f"Invalid ta_disposition '{ta_disposition}' for '{item_key}'.",
                                status_code=400,
                            )
                            return
                else:
                    ta_disposition = existing["ta_disposition"] if existing else "Review"

                if "ta_note" in item_update:
                    ta_note = str(item_update["ta_note"] or "").strip()[:2000]
                else:
                    ta_note = existing["ta_note"] if existing else ""

                if "doc_class" in item_update:
                    raw_cls = item_update["doc_class"]
                    if raw_cls is None or str(raw_cls).strip() == "":
                        doc_class = None
                    else:
                        doc_class = normalize_doc_class(raw_cls)
                        if doc_class is None:
                            send_error(
                                f"Invalid doc_class '{raw_cls}' for '{item_key}'.",
                                status_code=400,
                            )
                            return
                else:
                    doc_class = normalize_doc_class(existing["doc_class"]) if existing else None

                if "bu_included" in item_update and item_update["bu_included"] is not None:
                    bu_included = 1 if bool(item_update["bu_included"]) else 0
                else:
                    bu_included = int(existing["bu_included"]) if existing else 0

                if "manual_checklist_num" in item_update:
                    try:
                        manual_checklist_num = _parse_manual_checklist_num(
                            item_update["manual_checklist_num"]
                        )
                    except ValueError as e:
                        send_error(str(e), status_code=400)
                        return
                    if item_key.startswith("slot:") and manual_checklist_num is not None:
                        send_error(
                            "manual_checklist_num cannot be set on checklist slot items.",
                            status_code=400,
                        )
                        return
                else:
                    manual_checklist_num = (
                        existing["manual_checklist_num"] if existing else None
                    )

                conn.execute(
                    """
                    INSERT INTO preparer_annotations
                        (qbo_id, tax_year, item_key, ta_disposition, ta_note,
                         doc_class, bu_included, manual_checklist_num, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(qbo_id, tax_year, item_key) DO UPDATE SET
                        ta_disposition = excluded.ta_disposition,
                        ta_note = excluded.ta_note,
                        doc_class = excluded.doc_class,
                        bu_included = excluded.bu_included,
                        manual_checklist_num = excluded.manual_checklist_num,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qbo_id,
                        tax_year,
                        item_key,
                        ta_disposition,
                        ta_note,
                        doc_class,
                        bu_included,
                        manual_checklist_num,
                        actor,
                        now_iso,
                    ),
                )

                auto_promoted = _sync_effective_stats_and_stage(
                    conn,
                    qbo_id,
                    tax_year,
                    now_iso,
                    allow_stage_promote=(
                        not explicit_stage_set and "ta_disposition" in item_update
                    ),
                )

            if isinstance(alias_update, dict):
                sp_unique_id = normalize_sp_unique_id(alias_update.get("sp_unique_id"))
                if not sp_unique_id:
                    send_error("Missing required 'sp_unique_id' for alias_update.", status_code=400)
                    return

                raw_mode = alias_update.get("alias_mode")
                alias_mode = "auto_ai" if raw_mode is None else str(raw_mode).strip()
                if alias_mode not in VALID_ALIAS_MODES:
                    send_error(
                        f"Invalid alias_mode '{alias_mode}' for alias_update.",
                        status_code=400,
                    )
                    return

                if alias_mode == "manual":
                    raw_name = (
                        alias_update["manual_name"]
                        if "manual_name" in alias_update
                        else alias_update.get("display_name")
                    )
                    clean_name = "" if raw_name is None else str(raw_name).strip()
                    if not clean_name:
                        send_error(
                            "A non-empty virtual display name is required for alias_mode 'manual'.",
                            status_code=400,
                        )
                        return
                    display_name_arg: Optional[str] = clean_name
                else:
                    display_name_arg = None

                try:
                    saved_alias = set_file_alias(
                        conn,
                        qbo_id,
                        tax_year,
                        sp_unique_id,
                        alias_mode,
                        actor,
                        display_name=display_name_arg,
                    )
                except ValueError as e:
                    send_error(str(e), status_code=400)
                    return

                alias_state = {
                    "sp_unique_id": sp_unique_id,
                    **saved_alias,
                }
    finally:
        conn.close()

    resp = {
        "ok": True,
        "qbo_id": qbo_id,
        "tax_year": tax_year,
        "updated_by": actor,
        "updated_at": now_iso,
        "auto_promoted_stage": "Ready_For_Prep" if auto_promoted else None,
    }
    if alias_state is not None:
        resp["alias_state"] = alias_state

    send_json(resp, status_code=200)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
