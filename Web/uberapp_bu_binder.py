#!/usr/bin/env python3
"""
Stateless Live Full-Binder Dry-Run Preview Endpoint for Backup Detail (BU).
Methods:  GET, POST

Query / JSON Body Parameters:
  - qbo_id:   Required QBO client ID (e.g. "272")
  - tax_year: Optional tax year (defaults to get_default_tax_year())
  - actor:    Optional preparer initials (defaults to "Preview")

Behavior:
  1. Validates `qbo_id` and `tax_year` against enrolled clients (zero writes to
     SQLite or SharePoint; does not archive or lock the return).
  2. Hydrates `slot_context_by_key` from `client_reconciliations` when available.
  3. Compiles all `is_included = 1` recipes for `(qbo_id, tax_year)` via
     `compile_master_binder()` in memory.
  4. Streams raw `application/pdf` bytes inline with `X-BU-Recipe-Count` and
     `X-BU-Total-Pages` headers.
"""

import json
import os
import re
import sqlite3
import sys
from typing import Any, Dict
from urllib.parse import parse_qs

from uber_core import (
    build_extra_item_key,
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    read_cgi_json_body,
    sanitize_actor,
    send_error,
)
from uber_recipe_engine import compile_master_binder


def _safe_header_filename(raw_name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", raw_name).strip()
    if not cleaned:
        cleaned = "BU_Binder_Preview.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf"
    return cleaned[:120]


def _read_request_params() -> Dict[str, Any]:
    method = (os.environ.get("REQUEST_METHOD") or "GET").upper()
    if method == "POST":
        return read_cgi_json_body()
    qs = parse_qs(os.environ.get("QUERY_STRING") or "", keep_blank_values=False)
    return {k: vals[-1] for k, vals in qs.items() if vals}


def _build_slot_context_map(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
) -> Dict[str, Dict[str, Any]]:
    """
    Maps `item_key` ('slot:<idx>' or 'extra:<rel_path>[#p<page>]') to
    `{"checklist_label": ..., "mined_nuggets": ...}` from `client_reconciliations`.
    """
    ctx_map: Dict[str, Dict[str, Any]] = {}
    row = conn.execute(
        "SELECT reconciliation_json FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    if not row or not row["reconciliation_json"]:
        return ctx_map

    try:
        recon = json.loads(row["reconciliation_json"])
    except Exception:
        return ctx_map

    for slot in recon.get("checklist_results") or []:
        if not isinstance(slot, dict) or "slot_index" not in slot:
            continue
        try:
            idx = int(slot["slot_index"])
        except (TypeError, ValueError):
            continue
        doc_type = str(slot.get("expected_doc_type") or "").strip().upper()
        ctext = str(slot.get("checklist_text") or "").strip()
        label = f"{doc_type}: {ctext}" if doc_type and ctext else (ctext or doc_type or f"Slot {idx + 1}")
        nuggets = slot.get("mined_nuggets") if isinstance(slot.get("mined_nuggets"), list) else []
        ctx_map[f"slot:{idx}"] = {
            "checklist_label": label,
            "mined_nuggets": nuggets,
        }

    for ex in recon.get("extra_or_unmatched_uploads") or []:
        if not isinstance(ex, dict):
            continue
        fp = str(ex.get("file_path") or "").strip()
        if not fp:
            continue
        raw_pg = ex.get("page")
        pg = raw_pg if isinstance(raw_pg, int) and raw_pg > 0 else None
        key = build_extra_item_key(fp, pg)
        label = str(ex.get("detected_summary") or fp).strip()
        nuggets = ex.get("mined_nuggets") if isinstance(ex.get("mined_nuggets"), list) else []
        ctx_map[key] = {
            "checklist_label": label,
            "mined_nuggets": nuggets,
        }

    return ctx_map


def _send_binder_pdf(
    pdf_bytes: bytes,
    filename: str,
    recipe_count: int,
    total_pages: int,
) -> None:
    safe_name = _safe_header_filename(filename)
    sys.stdout.flush()
    out = sys.stdout.buffer
    headers = [
        "Status: 200 OK",
        "Content-Type: application/pdf",
        f"Content-Length: {len(pdf_bytes)}",
        f'Content-Disposition: inline; filename="{safe_name}"',
        f"X-BU-Recipe-Count: {recipe_count}",
        f"X-BU-Total-Pages: {total_pages}",
        "Cache-Control: no-store",
        "",
        "",
    ]
    out.write("\r\n".join(headers).encode("utf-8"))
    out.write(pdf_bytes)
    out.flush()


def main() -> None:
    try:
        params = _read_request_params()
    except PermissionError as exc:
        send_error(str(exc), status_code=405)
        return
    except Exception as exc:
        send_error(f"Invalid request parameters: {exc}", status_code=400)
        return

    qbo_id = str(params.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required 'qbo_id'.", status_code=400)
        return

    tax_year = str(params.get("tax_year") or get_default_tax_year()).strip()
    actor = sanitize_actor(params.get("actor")) or "Preview"

    conn = connect_db()
    try:
        engaged = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged:
            send_error(
                f"Client QBO ID '{qbo_id}' is not enrolled for tax year {tax_year}.",
                status_code=404,
            )
            return

        client_name = (engaged["client_name"] or "").strip() or f"QBO #{qbo_id}"
        sp_folder = (engaged["sp_folder"] or "").strip()
        if not sp_folder:
            send_error(f"Client QBO ID '{qbo_id}' has no mapped SharePoint folder.", status_code=400)
            return

        slot_ctx_map = _build_slot_context_map(conn, qbo_id, tax_year)
        pdf_bytes, meta = compile_master_binder(
            conn=conn,
            qbo_id=qbo_id,
            tax_year=tax_year,
            client_name=client_name,
            sp_folder=sp_folder,
            archived_by=actor,
            slot_context_by_key=slot_ctx_map,
            strict=False,
        )
    finally:
        conn.close()

    if not pdf_bytes or int(meta.get("recipe_count") or 0) == 0:
        send_error(
            f"No included Backup Detail (BU) recipes found for {client_name} ({tax_year}).",
            status_code=404,
        )
        return

    safe_client = re.sub(r"[^A-Za-z0-9._-]+", "_", client_name).strip("_") or f"QBO_{qbo_id}"
    filename = f"BU_Binder_{safe_client}_{tax_year}.pdf"
    _send_binder_pdf(
        pdf_bytes=pdf_bytes,
        filename=filename,
        recipe_count=int(meta.get("recipe_count") or 0),
        total_pages=int(meta.get("total_pages") or 0),
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)