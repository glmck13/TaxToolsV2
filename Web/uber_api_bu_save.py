#!/usr/bin/env python3
"""
Declarative Backup Detail (BU) Recipe Save / Delete Endpoint.
Method:   POST

Request JSON Body (action="upsert", default):
  {
    "action": "upsert",                        // optional; "upsert" (default) or "delete"
    "qbo_id": "272",
    "tax_year": "2026",
    "item_key": "slot:0",                      // 'slot:<idx>' or 'extra:<rel_path>[#p<page>]'
    "rel_path": "2026/W2_DHS.pdf",
    "actor": "JAD",                            // required preparer initials/name
    "bookmark_title": "1. W-2 - DHS",          // optional; preserves existing or defaults from filename
    "is_included": 1,                          // optional 0 or 1 (default: 1)
    "ta_disposition": "Include",               // optional; atomically updates preparer_annotations
    "doc_class": "AA",                         // optional; atomically updates preparer_annotations & bu_recipes
    "source_sha256": "...",                    // optional; hydrated from file_extractions if omitted
    "source_sp_unique_id": "...",              // optional; hydrated from file_extractions if omitted
    "recipe": { ... }                          // required on upsert; validated via normalize_recipe_dict()
  }

Request JSON Body (action="delete"):
  {
    "action": "delete",
    "qbo_id": "272",
    "tax_year": "2026",
    "item_key": "slot:0",
    "rel_path": "2026/W2_DHS.pdf",
    "actor": "JAD"
  }

Behavior:
  1. Verifies client is enrolled in `engaged_clients` and not locked in `Filed_Archived`.
  2. Validates `item_key`, `rel_path`, `actor`, `recipe_json`, and optional `ta_disposition`/`doc_class`.
  3. Hydrates `source_sha256` and `source_sp_unique_id` from `file_extractions` when available.
  4. Atomically upserts `(qbo_id, tax_year, item_key, rel_path)` in `bu_recipes` and, when
     `ta_disposition` or `doc_class` is provided, updates `preparer_annotations` and
     recomputes materialized `client_reconciliations` summary counts.
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional

from uber_bu_engine import (
    RecipeExecutionError,
    normalize_recipe_dict,
)
from uber_core import (
    VALID_TA_DISPOSITIONS,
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
    utc_now_iso,
)


def _fetch_included_count(conn, qbo_id: str, tax_year: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM bu_recipes
        WHERE qbo_id = ? AND tax_year = ? AND is_included = 1
        """,
        (qbo_id, tax_year),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def main() -> None:
    try:
        payload = read_cgi_json_body()
    except PermissionError as exc:
        send_error(str(exc), status_code=405)
        return
    except Exception as exc:
        send_error(f"Invalid JSON payload: {exc}", status_code=400)
        return

    action = str(payload.get("action") or "upsert").strip().lower()
    if action not in ("upsert", "delete"):
        send_error(f"Invalid action '{action}'. Expected 'upsert' or 'delete'.", status_code=400)
        return

    qbo_id = str(payload.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required 'qbo_id'.", status_code=400)
        return

    item_key = str(payload.get("item_key") or "").strip()
    if not is_valid_item_key(item_key):
        send_error(
            "Invalid or missing 'item_key' (must match 'slot:<index>' or 'extra:<rel_path>[#p<page>]').",
            status_code=400,
        )
        return

    rel_path = str(payload.get("rel_path") or "").strip()
    if not rel_path:
        send_error("Missing required 'rel_path'.", status_code=400)
        return

    actor = sanitize_actor(payload.get("actor"))
    if not actor:
        send_error("Missing required 'actor' (preparer initials/name).", status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()

    has_disp = "ta_disposition" in payload
    ta_disposition: Optional[str] = None
    if has_disp:
        raw_disp = payload.get("ta_disposition")
        if raw_disp is None or str(raw_disp).strip() == "":
            ta_disposition = "Review"
        else:
            ta_disposition = str(raw_disp).strip()
            if ta_disposition not in VALID_TA_DISPOSITIONS:
                send_error(f"Invalid ta_disposition '{ta_disposition}'.", status_code=400)
                return

    has_doc_class = "doc_class" in payload
    doc_class: Optional[str] = None
    if has_doc_class:
        raw_cls = payload.get("doc_class")
        if raw_cls is None or str(raw_cls).strip() == "":
            doc_class = None
        else:
            doc_class = normalize_doc_class(raw_cls)
            if doc_class is None:
                send_error(f"Invalid doc_class '{raw_cls}'.", status_code=400)
                return

    normalized_recipe: Optional[Dict[str, Any]] = None
    if action == "upsert":
        raw_recipe = payload.get("recipe")
        if not isinstance(raw_recipe, dict):
            send_error("Missing or invalid 'recipe' object for upsert.", status_code=400)
            return
        try:
            normalized_recipe = normalize_recipe_dict(raw_recipe)
        except RecipeExecutionError as exc:
            send_error(str(exc), status_code=400)
            return

    conn = connect_db()
    try:
        engaged = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged:
            send_error(
                f"Client QBO ID '{qbo_id}' is not enrolled for tax year {tax_year}.",
                status_code=404,
            )
            return

        wf = conn.execute(
            "SELECT lifecycle_stage FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
            (qbo_id, tax_year),
        ).fetchone()
        if wf and wf["lifecycle_stage"] == "Filed_Archived":
            send_error(
                "Client is currently in 'Filed_Archived' stage. Reopen workflow before modifying BU recipes.",
                status_code=409,
            )
            return

        if action == "delete":
            now_iso = utc_now_iso()
            with conn:
                cur = conn.execute(
                    """
                    DELETE FROM bu_recipes
                    WHERE qbo_id = ? AND tax_year = ? AND item_key = ? AND rel_path = ?
                    """,
                    (qbo_id, tax_year, item_key, rel_path),
                )
                deleted = cur.rowcount

                remaining = conn.execute(
                    """
                    SELECT 1
                    FROM bu_recipes
                    WHERE qbo_id = ? AND tax_year = ? AND item_key = ? AND is_included = 1
                    LIMIT 1
                    """,
                    (qbo_id, tax_year, item_key),
                ).fetchone()
                if remaining is None:
                    conn.execute(
                        """
                        UPDATE preparer_annotations
                        SET bu_included = 0, updated_by = ?, updated_at = ?
                        WHERE qbo_id = ? AND tax_year = ? AND item_key = ? AND bu_included != 0
                        """,
                        (actor, now_iso, qbo_id, tax_year, item_key),
                    )
            bu_count = _fetch_included_count(conn, qbo_id, tax_year)
            send_json(
                {
                    "ok": True,
                    "action": "delete",
                    "deleted": deleted,
                    "qbo_id": qbo_id,
                    "tax_year": tax_year,
                    "item_key": item_key,
                    "rel_path": rel_path,
                    "bu_included_count": bu_count,
                }
            )
            return

        # action == "upsert"
        assert normalized_recipe is not None
        existing = conn.execute(
            """
            SELECT source_sha256, source_sp_unique_id, is_included, bookmark_title
            FROM bu_recipes
            WHERE qbo_id = ? AND tax_year = ? AND item_key = ? AND rel_path = ?
            """,
            (qbo_id, tax_year, item_key, rel_path),
        ).fetchone()

        container_path = rel_path.split(" -> ", 1)[0].strip()
        file_row = conn.execute(
            """
            SELECT sha256, sp_unique_id
            FROM file_extractions
            WHERE qbo_id = ? AND tax_year = ? AND rel_path = ?
            """,
            (qbo_id, tax_year, rel_path),
        ).fetchone()
        if not file_row and container_path != rel_path:
            file_row = conn.execute(
                """
                SELECT sha256, sp_unique_id
                FROM file_extractions
                WHERE qbo_id = ? AND tax_year = ? AND rel_path = ?
                """,
                (qbo_id, tax_year, container_path),
            ).fetchone()

        hint_sha = str(payload.get("source_sha256") or "").strip()
        hint_uid = normalize_sp_unique_id(payload.get("source_sp_unique_id"))

        final_sha = (
            (file_row["sha256"] if file_row and file_row["sha256"] else "")
            or hint_sha
            or (existing["source_sha256"] if existing else "")
        )
        final_uid = (
            normalize_sp_unique_id(file_row["sp_unique_id"]) if file_row and file_row["sp_unique_id"] else None
        ) or hint_uid or (
            normalize_sp_unique_id(existing["source_sp_unique_id"]) if existing else None
        )

        if "is_included" in payload and payload["is_included"] is not None:
            raw_inc = payload["is_included"]
            if raw_inc in (0, 1, True, False):
                final_included = 1 if raw_inc else 0
            else:
                send_error("'is_included' must be 0 or 1.", status_code=400)
                return
        elif existing is not None:
            final_included = int(existing["is_included"])
        else:
            final_included = 1

        raw_title = str(payload.get("bookmark_title") or "").strip()
        if raw_title:
            final_title = raw_title[:140]
        elif existing is not None and existing["bookmark_title"]:
            final_title = existing["bookmark_title"]
        else:
            final_title = Path(container_path or rel_path).stem[:140]

        recipe_json_str = json.dumps(normalized_recipe, ensure_ascii=False)
        now = utc_now_iso()

        existing_ann = conn.execute(
            """
            SELECT ta_disposition, ta_note, doc_class, bu_included, manual_checklist_num
            FROM preparer_annotations
            WHERE qbo_id = ? AND tax_year = ? AND item_key = ?
            """,
            (qbo_id, tax_year, item_key),
        ).fetchone()

        final_disp = (
            ta_disposition
            if has_disp
            else (existing_ann["ta_disposition"] if existing_ann else "Review")
        )
        final_doc_class = (
            doc_class
            if has_doc_class
            else (normalize_doc_class(existing_ann["doc_class"]) if existing_ann else None)
        )

        with conn:
            conn.execute(
                """
                INSERT INTO bu_recipes (
                    qbo_id, tax_year, item_key, rel_path, doc_class,
                    source_sha256, source_sp_unique_id,
                    is_included, bookmark_title,
                    recipe_json, updated_by, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year, item_key, rel_path) DO UPDATE SET
                    doc_class = CASE
                        WHEN ? THEN excluded.doc_class
                        ELSE bu_recipes.doc_class
                    END,
                    source_sha256 = excluded.source_sha256,
                    source_sp_unique_id = excluded.source_sp_unique_id,
                    is_included = excluded.is_included,
                    bookmark_title = excluded.bookmark_title,
                    recipe_json = excluded.recipe_json,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (
                    qbo_id,
                    tax_year,
                    item_key,
                    rel_path,
                    final_doc_class,
                    final_sha,
                    final_uid,
                    final_included,
                    final_title,
                    recipe_json_str,
                    actor,
                    now,
                    1 if has_doc_class else 0,
                ),
            )

            if has_disp or has_doc_class:
                ann_note = existing_ann["ta_note"] if existing_ann else ""
                ann_bu_inc = int(existing_ann["bu_included"]) if existing_ann else final_included
                ann_manual_num = existing_ann["manual_checklist_num"] if existing_ann else None
                conn.execute(
                    """
                    INSERT INTO preparer_annotations
                        (qbo_id, tax_year, item_key, ta_disposition, ta_note,
                         doc_class, bu_included, manual_checklist_num, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(qbo_id, tax_year, item_key) DO UPDATE SET
                        ta_disposition = excluded.ta_disposition,
                        doc_class = excluded.doc_class,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qbo_id,
                        tax_year,
                        item_key,
                        final_disp,
                        ann_note,
                        final_doc_class,
                        ann_bu_inc,
                        ann_manual_num,
                        actor,
                        now,
                    ),
                )
                if has_disp:
                    recompute_effective_reconciliation_stats(conn, qbo_id, tax_year)

        bu_count = _fetch_included_count(conn, qbo_id, tax_year)
        send_json(
            {
                "ok": True,
                "action": "upsert",
                "bu_included_count": bu_count,
                "recipe_row": {
                    "qbo_id": qbo_id,
                    "tax_year": tax_year,
                    "item_key": item_key,
                    "rel_path": rel_path,
                    "source_sha256": final_sha,
                    "source_sp_unique_id": final_uid,
                    "is_included": final_included,
                    "bookmark_title": final_title,
                    "ta_disposition": final_disp,
                    "doc_class": final_doc_class,
                    "recipe": normalized_recipe,
                    "updated_by": actor,
                    "updated_at": now,
                },
            }
        )
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
