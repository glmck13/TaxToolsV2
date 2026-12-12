#!/usr/bin/env python3
"""
Stateless Live Dry-Run Preview Endpoint for Split-Pane BU Recipe Editor.
Method:   POST

Request JSON Body:
  {
    "qbo_id": "272",
    "tax_year": "2026",
    "item_key": "slot:0",                      // optional; used to hydrate checklist label & mined nuggets
    "rel_path": "2026/W2_DHS.pdf",
    "sp_unique_id": "...",                     // optional rename fallback
    "sha256": "...",                           // optional cache/rename fallback
    "actor": "JAD",                            // optional preparer initials for banner/sticky notes
    "checklist_label": "...",                  // optional override; falls back to reconciliation_json
    "mined_nuggets": [...],                    // optional override; falls back to reconciliation_json
    "recipe": { ... }                          // V1 recipe_json object
  }

Behavior:
  1. Validates `qbo_id`, `rel_path`, and `recipe` (zero writes to SQLite or SharePoint).
  2. Resolves the file on `SP_MOUNT_ROOT` (with rename/move fallback via `file_extractions`).
  3. Hydrates `checklist_label` and `mined_nuggets` from `client_reconciliations` if not supplied.
  4. Executes `normalize_to_pdf()` + `apply_recipe()` in memory via PyMuPDF.
  5. Streams raw `application/pdf` bytes inline with `X-BU-Output-Pages`,
     `X-BU-Source-Pages`, `X-BU-Resolved-Path`, and `X-BU-Sticky-Warnings` headers.
"""

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from uber_core import (
    build_extra_item_key,
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    is_valid_item_key,
    read_cgi_json_body,
    sanitize_actor,
    send_error,
)
from uber_recipe_engine import (
    RecipeExecutionError,
    apply_recipe,
    normalize_recipe_dict,
    normalize_to_pdf,
    parse_page_selection,
    resolve_source_file_path,
)


def _safe_header_filename(raw_name: str) -> str:
    stem_and_ext = Path(raw_name).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", stem_and_ext).strip()
    if not cleaned:
        cleaned = "bu_preview.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{Path(cleaned).stem}.pdf"
    return f"preview_{cleaned}"[:120]


def _safe_header_value(val: str, max_len: int = 300) -> str:
    ascii_clean = val.encode("ascii", errors="replace").decode("ascii")
    return re.sub(r"[\r\n]+", " ", ascii_clean).strip()[:max_len]


def _hydrate_item_context(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    item_key: str,
    rel_path: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Looks up `checklist_label` and `mined_nuggets` from `client_reconciliations`
    for `item_key` ('slot:<idx>' or 'extra:<rel_path>[#p<page>]').
    """
    if not item_key:
        return Path(rel_path).name, []

    row = conn.execute(
        "SELECT reconciliation_json FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    if not row or not row["reconciliation_json"]:
        return Path(rel_path).name, []

    try:
        recon = json.loads(row["reconciliation_json"])
    except Exception:
        return Path(rel_path).name, []

    if item_key.startswith("slot:"):
        try:
            target_idx = int(item_key.split(":", 1)[1])
        except ValueError:
            return Path(rel_path).name, []
        for slot in recon.get("checklist_results") or []:
            if int(slot.get("slot_index", -1)) == target_idx:
                doc_type = str(slot.get("expected_doc_type") or "").strip().upper()
                ctext = str(slot.get("checklist_text") or "").strip()
                label = f"{doc_type}: {ctext}" if doc_type and ctext else (ctext or doc_type or rel_path)
                nuggets = slot.get("mined_nuggets") if isinstance(slot.get("mined_nuggets"), list) else []
                return label, nuggets

    if item_key.startswith("extra:"):
        target_suffix = item_key.split(":", 1)[1]
        for ex in recon.get("extra_or_unmatched_uploads") or []:
            fp = str(ex.get("file_path") or "")
            raw_pg = ex.get("page")
            pg = raw_pg if isinstance(raw_pg, int) and raw_pg > 0 else None
            ex_suffix = build_extra_item_key(fp, pg).split(":", 1)[1]
            if ex_suffix == target_suffix or fp == target_suffix or fp == rel_path:
                label = str(ex.get("detected_summary") or fp or rel_path).strip()
                nuggets = ex.get("mined_nuggets") if isinstance(ex.get("mined_nuggets"), list) else []
                return label, nuggets

    return Path(rel_path).name, []


def _send_preview_pdf(
    pdf_bytes: bytes,
    filename: str,
    source_pages: int,
    output_pages: int,
    resolved_rel_path: str,
    sticky_warning: str,
) -> None:
    safe_name = _safe_header_filename(filename)
    sys.stdout.flush()
    out = sys.stdout.buffer
    headers = [
        "Status: 200 OK",
        "Content-Type: application/pdf",
        f"Content-Length: {len(pdf_bytes)}",
        f'Content-Disposition: inline; filename="{safe_name}"',
        f"X-BU-Source-Pages: {source_pages}",
        f"X-BU-Output-Pages: {output_pages}",
        f"X-BU-Resolved-Path: {_safe_header_value(resolved_rel_path, 260)}",
    ]
    if sticky_warning:
        headers.append(f"X-BU-Sticky-Warnings: {_safe_header_value(sticky_warning, 300)}")
    headers.extend(["Cache-Control: no-store", "", ""])
    out.write("\r\n".join(headers).encode("utf-8"))
    out.write(pdf_bytes)
    out.flush()


def main() -> None:
    try:
        payload = read_cgi_json_body()
    except PermissionError as exc:
        send_error(str(exc), status_code=405)
        return
    except Exception as exc:
        send_error(f"Invalid JSON payload: {exc}", status_code=400)
        return

    qbo_id = str(payload.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required 'qbo_id'.", status_code=400)
        return

    rel_path = str(payload.get("rel_path") or "").strip()
    if not rel_path:
        send_error("Missing required 'rel_path'.", status_code=400)
        return

    item_key = str(payload.get("item_key") or "").strip()
    if item_key and not is_valid_item_key(item_key):
        send_error(
            "Invalid 'item_key' (must match 'slot:<index>' or 'extra:<rel_path>').",
            status_code=400,
        )
        return

    raw_recipe = payload.get("recipe")
    if not isinstance(raw_recipe, dict):
        send_error("Missing or invalid 'recipe' object.", status_code=400)
        return

    try:
        recipe_cfg = normalize_recipe_dict(raw_recipe)
    except RecipeExecutionError as exc:
        send_error(str(exc), status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()
    actor = sanitize_actor(payload.get("actor"))
    hint_unique_id = str(payload.get("sp_unique_id") or "").strip() or None
    hint_sha256 = str(payload.get("sha256") or "").strip() or None

    explicit_label = str(payload.get("checklist_label") or "").strip()
    explicit_nuggets = payload.get("mined_nuggets") if isinstance(payload.get("mined_nuggets"), list) else None

    conn = connect_db()
    try:
        engaged = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged:
            send_error(
                f"Client QBO ID '{qbo_id}' is not enrolled for tax year {tax_year}.",
                status_code=404,
            )
            return

        client_name = (engaged["client_name"] or "").strip()
        sp_folder = (engaged["sp_folder"] or "").strip()
        if not sp_folder:
            send_error(f"Client QBO ID '{qbo_id}' has no mapped SharePoint folder.", status_code=400)
            return

        try:
            abs_path, resolved_rp, live_sha = resolve_source_file_path(
                sp_folder=sp_folder,
                rel_path=rel_path,
                conn=conn,
                qbo_id=qbo_id,
                tax_year=tax_year,
                source_sp_unique_id=hint_unique_id,
                source_sha256=hint_sha256,
            )
        except RecipeExecutionError as exc:
            send_error(str(exc), status_code=404)
            return

        if explicit_label and explicit_nuggets is not None:
            checklist_label = explicit_label
            mined_nuggets = explicit_nuggets
        else:
            db_label, db_nuggets = _hydrate_item_context(
                conn, qbo_id, tax_year, item_key, resolved_rp
            )
            checklist_label = explicit_label or db_label
            mined_nuggets = explicit_nuggets if explicit_nuggets is not None else db_nuggets
    finally:
        conn.close()

    cache_key = live_sha or hint_sha256
    try:
        norm_doc = normalize_to_pdf(abs_path, cache_key=cache_key)
        try:
            source_pages = len(norm_doc)
            selected_pages = parse_page_selection(
                recipe_cfg["pages"],
                total_pages=source_pages,
                include_page_1=recipe_cfg["include_page_1"],
            )
            selected_set = set(selected_pages)
            unselected_note_pages = sorted(
                {
                    int(sn["page"])
                    for sn in recipe_cfg["sticky_notes"]
                    if int(sn["page"]) not in selected_set
                }
            )
            sticky_warning = (
                f"Sticky note(s) on unselected page(s) {', '.join(map(str, unselected_note_pages))} were omitted."
                if unselected_note_pages
                else ""
            )

            exec_ctx = {
                "client_name": client_name,
                "tax_year": tax_year,
                "actor": actor,
                "checklist_label": checklist_label,
                "mined_nuggets": mined_nuggets,
            }
            rendered_doc = apply_recipe(norm_doc, recipe_cfg, context=exec_ctx)
            try:
                output_pages = len(rendered_doc)
                pdf_bytes = rendered_doc.tobytes(deflate=True)
            finally:
                rendered_doc.close()
        finally:
            norm_doc.close()
    except RecipeExecutionError as exc:
        send_error(str(exc), status_code=400)
        return

    _send_preview_pdf(
        pdf_bytes=pdf_bytes,
        filename=abs_path.name,
        source_pages=source_pages,
        output_pages=output_pages,
        resolved_rel_path=resolved_rp,
        sticky_warning=sticky_warning,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)