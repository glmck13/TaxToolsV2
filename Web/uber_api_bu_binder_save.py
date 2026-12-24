#!/usr/bin/env python3
"""
Master Backup Detail (BU) Binder Recipe Save / Clear Endpoint.
Method:   POST

Request JSON Body (action="upsert", default):
  {
    "action": "upsert",          // optional; "upsert" (default) or "delete"
    "qbo_id": "272",
    "tax_year": "2026",
    "actor": "JAD",              // required preparer initials/name
    "ordered_items": [
      {"item_key": "slot:0", "rel_path": "2026/W2_DHS.pdf", "preferred_name": "W2_DHS.pdf"}
    ],
    "binder_note": "Reviewer note for TOC cover sheet."
  }

Request JSON Body (action="delete"):
  {
    "action": "delete",
    "qbo_id": "272",
    "tax_year": "2026",
    "actor": "JAD"
  }
"""

import json
from typing import Any, Dict, List, Set, Tuple

from uber_core import (
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    is_valid_item_key,
    read_cgi_json_body,
    sanitize_actor,
    send_error,
    send_json,
    utc_now_iso,
)


def _normalize_ordered_items(raw_items: Any) -> Tuple[List[Dict[str, Any]], str]:
    if raw_items is None:
        return [], ""
    if not isinstance(raw_items, list):
        return [], "'ordered_items' must be a list of {item_key, rel_path} objects."

    normalized: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            return [], f"ordered_items[{idx}] must be an object."
        item_key = str(entry.get("item_key") or "").strip()
        rel_path = str(entry.get("rel_path") or "").strip()
        if not is_valid_item_key(item_key):
            return [], f"ordered_items[{idx}] has invalid 'item_key'."
        if not rel_path:
            return [], f"ordered_items[{idx}] is missing 'rel_path'."
        pair = (item_key, rel_path)
        if pair in seen:
            continue
        seen.add(pair)

        item: Dict[str, Any] = {"item_key": item_key, "rel_path": rel_path}
        pref = str(entry.get("preferred_name") or "").strip()
        if pref:
            item["preferred_name"] = pref
        normalized.append(item)

    return normalized, ""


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

    actor = sanitize_actor(payload.get("actor"))
    if not actor:
        send_error("Missing required 'actor' (preparer initials/name).", status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()

    ordered_items: List[Dict[str, Any]] = []
    binder_note = ""
    if action == "upsert":
        ordered_items, err = _normalize_ordered_items(payload.get("ordered_items"))
        if err:
            send_error(err, status_code=400)
            return
        raw_note = payload.get("binder_note")
        binder_note = ("" if raw_note is None else str(raw_note)).strip()[:2000]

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
                "Client is currently in 'Filed_Archived' stage. Reopen workflow before modifying BU binder recipes.",
                status_code=409,
            )
            return

        if action == "delete":
            with conn:
                cur = conn.execute(
                    "DELETE FROM bu_binder_recipes WHERE qbo_id = ? AND tax_year = ?",
                    (qbo_id, tax_year),
                )
                deleted = cur.rowcount
            send_json(
                {
                    "ok": True,
                    "action": "delete",
                    "deleted": deleted,
                    "qbo_id": qbo_id,
                    "tax_year": tax_year,
                    "bu_binder_recipe": None,
                }
            )
            return

        now = utc_now_iso()
        ordered_json = json.dumps(ordered_items, ensure_ascii=False)
        with conn:
            conn.execute(
                """
                INSERT INTO bu_binder_recipes (
                    qbo_id, tax_year, ordered_items_json, binder_note, updated_by, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year) DO UPDATE SET
                    ordered_items_json = excluded.ordered_items_json,
                    binder_note = excluded.binder_note,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (qbo_id, tax_year, ordered_json, binder_note, actor, now),
            )

        send_json(
            {
                "ok": True,
                "action": "upsert",
                "qbo_id": qbo_id,
                "tax_year": tax_year,
                "bu_binder_recipe": {
                    "qbo_id": qbo_id,
                    "tax_year": tax_year,
                    "ordered_items": ordered_items,
                    "binder_note": binder_note,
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
