#!/usr/bin/env python3
"""
Preparer Annotations & Workflow Update Endpoint.
Method:   POST

Handles:
  1. `workflow_update`: updating `lifecycle_stage` (Intake, Ready_For_Prep, In_Prep, Review)
     and/or `assigned_preparer` (note: transitioning to `Filed_Archived` must go through
     `uberapp_archive.py` so the historical SharePoint HTML snapshot is generated).
  2. `item_update`: upserting `is_verified`, `manual_status`, and `preparer_note` in
     `preparer_annotations` keyed by `slot:<index>` or `extra:<rel_path>` (including
     `manual_status='Matched'` / `null` to promote or demote extra uploads),
     recomputing materialized `client_reconciliations` summary counts, and
     auto-promoting `Intake` -> `Ready_For_Prep` if an override or promotion clears blockers.

Requires non-empty `actor` initials/name for audit attribution and blocks edits with
409 Conflict if `lifecycle_stage == 'Filed_Archived'`.
"""

import re
import sqlite3

from uber_core import (
    PROMOTED_EXTRA_STATUS,
    VALID_LIFECYCLE_STAGES,
    VALID_MANUAL_STATUSES,
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    read_cgi_json_body,
    recompute_effective_reconciliation_stats,
    sanitize_actor,
    send_error,
    send_json,
    utc_now_iso,
)

ITEM_KEY_PATTERN = re.compile(r"^(?:slot:\d+|extra:.+)$")


def _sync_effective_stats_and_stage(
    conn: sqlite3.Connection,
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

    tier, _ = result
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
    if not isinstance(wf_update, dict) and not isinstance(item_update, dict):
        send_error("Request must include 'workflow_update' and/or 'item_update'.", status_code=400)
        return

    now_iso = utc_now_iso()
    auto_promoted = False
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
                            "Use uberapp_archive.py to freeze and archive a filed return.",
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

            if isinstance(item_update, dict):
                item_key = str(item_update.get("item_key") or "").strip()
                if not item_key or not ITEM_KEY_PATTERN.match(item_key):
                    send_error(
                        "Invalid or missing 'item_key' (must match 'slot:<index>' or 'extra:<path>').",
                        status_code=400,
                    )
                    return

                is_extra_key = item_key.startswith("extra:")

                existing = conn.execute(
                    """
                    SELECT is_verified, manual_status, preparer_note
                    FROM preparer_annotations
                    WHERE qbo_id = ? AND tax_year = ? AND item_key = ?
                    """,
                    (qbo_id, tax_year, item_key),
                ).fetchone()

                if "manual_status" in item_update:
                    raw_ms = item_update["manual_status"]
                    if raw_ms is None or str(raw_ms).strip() == "":
                        manual_status = None
                    else:
                        manual_status = str(raw_ms).strip()
                        allowed_statuses = (
                            {PROMOTED_EXTRA_STATUS}
                            if is_extra_key
                            else VALID_MANUAL_STATUSES
                        )
                        if manual_status not in allowed_statuses:
                            send_error(
                                f"Invalid manual_status '{manual_status}' for '{item_key}'.",
                                status_code=400,
                            )
                            return
                else:
                    manual_status = existing["manual_status"] if existing else None

                if "is_verified" in item_update and item_update["is_verified"] is not None:
                    is_verified = 1 if bool(item_update["is_verified"]) else 0
                elif (
                    is_extra_key
                    and "manual_status" in item_update
                    and manual_status == PROMOTED_EXTRA_STATUS
                ):
                    # Promoting an upload to the checklist marks it verified by default
                    is_verified = 1
                else:
                    is_verified = int(existing["is_verified"]) if existing else 0

                if "preparer_note" in item_update:
                    preparer_note = str(item_update["preparer_note"] or "").strip()[:2000]
                else:
                    preparer_note = existing["preparer_note"] if existing else ""

                conn.execute(
                    """
                    INSERT INTO preparer_annotations
                        (qbo_id, tax_year, item_key, is_verified, manual_status,
                         preparer_note, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(qbo_id, tax_year, item_key) DO UPDATE SET
                        is_verified = excluded.is_verified,
                        manual_status = excluded.manual_status,
                        preparer_note = excluded.preparer_note,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qbo_id,
                        tax_year,
                        item_key,
                        is_verified,
                        manual_status,
                        preparer_note,
                        actor,
                        now_iso,
                    ),
                )

                if "manual_status" in item_update:
                    auto_promoted = _sync_effective_stats_and_stage(
                        conn,
                        qbo_id,
                        tax_year,
                        now_iso,
                        allow_stage_promote=not explicit_stage_set,
                    )
    finally:
        conn.close()

    send_json(
        {
            "ok": True,
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "updated_by": actor,
            "updated_at": now_iso,
            "auto_promoted_stage": "Ready_For_Prep" if auto_promoted else None,
        },
        status_code=200,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)