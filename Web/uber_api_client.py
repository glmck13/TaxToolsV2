#!/usr/bin/env python3
"""
Single-Client "Uber View" API Endpoint.
Method:   GET (?qbo_id=15&tax_year=2026)

Requires an active row in `engaged_clients` for (qbo_id, tax_year) and merges:
  1. Authoritative engaged client metadata (`engaged_clients`)
  2. Latest AI reconciliation JSON (`client_reconciliations`, if scanned)
  3. Immutable SharePoint `listItemUniqueId` URLs (`file_extractions` + `build_smart_sp_url`)
  4. Human workflow flags (`client_workflow`)
  5. TA dispositions, TA notes, doc_class overrides, BU inclusion flags,
     and manual checklist #s (`preparer_annotations`)
  6. Declarative Backup Detail (BU) recipes & freshness status (`bu_recipes`, `bu_binder_recipes`)
"""

import json
import os
import posixpath
import re
import sqlite3
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from uber_core import (
    build_durable_sp_url,
    build_extra_item_key,
    connect_db,
    evaluate_readiness,
    get_cgi_query_params,
    get_default_tax_year,
    get_engaged_client,
    get_file_aliases_map,
    normalize_doc_class,
    normalize_extra_page,
    normalize_http_url,
    normalize_sp_unique_id,
    send_error,
    send_json,
)

ROLLUP_LABEL_MAP = {
    "wages": "Wages",
    "interest": "Interest",
    "ord dividends": "Ord Dividends",
    "qual dividends": "Qual Dividends",
    "cap gain dist": "Cap Gain Dist",
    "gross dist": "Gross Dist",
    "taxable amt": "Taxable Amt",
    "ssa benefits": "SSA Benefits",
    "nonemp comp": "Nonemp Comp",
    "net income": "Net Income",
    "mortgage int": "Mortgage Int",
    "prop tax": "Prop Tax",
    "tuition paid": "Tuition Paid",
    "fed withheld": "Fed Withheld",
    "state withheld": "State Withheld",
}
_CURRENCY_RE = re.compile(
    r"^\(?-?\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\)?$"
)
_FINANCIAL_DOC_CLASSES = {"A", "AA", "B", "C", "D", "E", "F"}


def _ta_to_effective_status(
    ta_disposition: str,
    ai_status: str,
    has_files: bool = True,
) -> str:
    if ta_disposition == "Include":
        return "Matched" if has_files else ai_status
    if ta_disposition == "Exclude":
        return "Ignore"
    return ai_status


def _is_valid_filename(name: str) -> bool:
    clean = (name or "").strip()
    return bool(clean) and "/" not in clean and "\\" not in clean and clean not in (".", "..")


def _resolve_file_alias(
    alias_entry: Optional[Dict[str, Optional[str]]],
    rel_path: str,
    suggested_filename: Optional[str],
) -> Tuple[str, Optional[str], str]:
    """
    Resolves (alias_mode, manual_display_name, resolved_display_name) from explicit
    server-authoritative alias state and the SharePoint file path.
    """
    mode = (alias_entry or {}).get("alias_mode") or "auto_ai"
    raw_manual = (alias_entry or {}).get("display_name") or ""
    manual_name = raw_manual.strip() or None
    base_name = (rel_path or "").split("/")[-1].strip()

    if mode == "manual" and manual_name and _is_valid_filename(manual_name):
        return "manual", manual_name, manual_name

    if mode == "original":
        return "original", None, base_name

    suggestion = (suggested_filename or "").strip()
    can_use_ai = (
        bool(rel_path)
        and " -> " not in rel_path
        and _is_valid_filename(suggestion)
        and suggestion.lower() != base_name.lower()
    )
    resolved = suggestion if can_use_ai else base_name
    return "auto_ai", None, resolved


def _parse_dollar_amount(raw_val: str) -> Optional[float]:
    if not raw_val:
        return None
    s = str(raw_val).strip()
    is_neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    m = _CURRENCY_RE.match(s)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return -val if is_neg else val
    except ValueError:
        return None


def _compute_financial_rollup(merged_slots: List[dict], merged_extras: List[dict]) -> dict:
    totals: Dict[str, float] = {}

    def _accumulate(nuggets: List[dict]) -> None:
        for ng in nuggets or []:
            if not isinstance(ng, dict):
                continue
            canon = ROLLUP_LABEL_MAP.get((ng.get("label") or "").strip().lower())
            if not canon:
                continue
            amt = _parse_dollar_amount(ng.get("value") or "")
            if amt is not None:
                totals[canon] = round(totals.get(canon, 0.0) + amt, 2)

    for slot in merged_slots:
        if slot.get("effective_status") in {"Matched", "Partial"}:
            _accumulate(slot.get("mined_nuggets") or [])

    for ex in merged_extras:
        ann = ex.get("annotation") or {}
        ta_disp = ann.get("ta_disposition") or "Review"
        if ta_disp == "Exclude":
            continue
        eff_class = ex.get("effective_doc_class") or ex.get("doc_class") or ""
        if ta_disp == "Include" or eff_class in _FINANCIAL_DOC_CLASSES:
            _accumulate(ex.get("mined_nuggets") or [])

    ordered_keys = [
        k for k in dict.fromkeys(ROLLUP_LABEL_MAP.values()) if abs(totals.get(k, 0.0)) >= 0.005
    ]
    ordered_totals = {k: totals[k] for k in ordered_keys}
    if not ordered_totals:
        return {"totals": {}, "formatted_summary": ""}

    parts = [
        f"{k} -${abs(v):,.2f}" if v < 0 else f"{k} ${v:,.2f}"
        for k, v in ordered_totals.items()
    ]
    return {
        "totals": ordered_totals,
        "formatted_summary": "Key Totals: " + " · ".join(parts),
    }


def build_smart_sp_url(
    sp_folder: str,
    rel_path: str,
    unique_id: Optional[str],
    page: Optional[int] = None,
) -> Optional[str]:
    """
    Constructs a reliable SharePoint browser URL for both physical files and virtual
    `.msg -> attachment` paths.
    """
    raw_path = (rel_path or "").strip()
    container_path = raw_path.split(" -> ", 1)[0].strip().lstrip("/")
    lower_container = container_path.lower()

    is_msg = lower_container.endswith(".msg")
    is_pdf = lower_container.endswith(".pdf")

    if unique_id and not is_msg:
        ext = posixpath.splitext(lower_container)[1]
        edit_exts = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"}
        sp_action = "edit" if ext in edit_exts else "interactivepreview"
        safe_page = page if is_pdf else None
        return build_durable_sp_url(unique_id, page=safe_page, action=sp_action)

    if not sp_folder or not container_path:
        return build_durable_sp_url(unique_id, page=None) if unique_id else None

    site_url = os.environ.get("SP_SITE_URL", "").rstrip("/")
    parsed = urlparse(site_url)
    if not parsed.scheme or not parsed.netloc:
        return build_durable_sp_url(unique_id, page=None) if unique_id else None

    lib_name = "Shared Documents"
    origin = f"{parsed.scheme}://{parsed.netloc}"
    site_path = parsed.path.rstrip("/")

    clean_folder = sp_folder.strip("/")
    lib_root = f"{site_path}/{lib_name}"
    file_server_rel = f"{lib_root}/{clean_folder}/{container_path}"
    parent_server_rel = posixpath.dirname(file_server_rel)

    encoded_id = quote(file_server_rel, safe="/")
    encoded_parent = quote(parent_server_rel, safe="/")
    return f"{origin}{lib_root}/Forms/AllItems.aspx?id={encoded_id}&parent={encoded_parent}"


def _serialize_bu_recipes(
    recipe_rows: List,
    sha_by_path: Dict[str, str],
) -> Tuple[List[dict], Dict[Tuple[str, str], dict], int]:
    bu_list: List[dict] = []
    bu_by_key_path: Dict[Tuple[str, str], dict] = {}
    included_count = 0

    for r in recipe_rows:
        item_key = r["item_key"]
        rel_path = r["rel_path"]
        is_inc = bool(r["is_included"])
        if is_inc:
            included_count += 1

        live_sha = sha_by_path.get(rel_path) or ""
        saved_sha = r["source_sha256"] or ""
        if not live_sha:
            freshness = "MISSING_FILE"
        elif saved_sha and saved_sha != live_sha:
            freshness = "STALE_SHA"
        else:
            freshness = "CURRENT"

        try:
            parsed_recipe = json.loads(r["recipe_json"]) if r["recipe_json"] else {}
        except Exception:
            parsed_recipe = {}

        rec_obj = {
            "item_key": item_key,
            "rel_path": rel_path,
            "source_sha256": saved_sha,
            "live_sha256": live_sha,
            "source_sp_unique_id": r["source_sp_unique_id"],
            "is_included": is_inc,
            "bookmark_title": r["bookmark_title"] or "",
            "freshness": freshness,
            "recipe": parsed_recipe,
            "updated_by": r["updated_by"],
            "updated_at": r["updated_at"],
        }
        bu_list.append(rec_obj)
        bu_by_key_path[(item_key, rel_path)] = rec_obj

    return bu_list, bu_by_key_path, included_count


def _load_bu_binder_recipe(
    db: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
) -> Optional[dict]:
    try:
        row = db.execute(
            """
            SELECT ordered_items_json, binder_note, updated_by, updated_at
            FROM bu_binder_recipes
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchone()
    except sqlite3.OperationalError:
        return None

    if not row:
        return None

    try:
        parsed_items = json.loads(row["ordered_items_json"]) if row["ordered_items_json"] else []
        if not isinstance(parsed_items, list):
            parsed_items = []
    except Exception:
        parsed_items = []

    return {
        "ordered_items": parsed_items,
        "binder_note": row["binder_note"] or "",
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def build_merged_client_payload(
    qbo_id: str,
    tax_year: str,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict]:
    """
    Reusable builder shared by `uber_api_client.py` (live JSON API)
    and `uber_api_archive.py` (static HTML workpaper export).
    """
    owns_conn = conn is None
    db = conn if conn is not None else connect_db()
    try:
        engaged_row = get_engaged_client(db, qbo_id, tax_year)
        if not engaged_row:
            return None

        wf_row = db.execute(
            """
            SELECT
                readiness_status, readiness_override_by, readiness_override_at,
                lifecycle_stage, assigned_preparer, refresh_pending,
                refresh_requested_by, refresh_requested_at,
                pa_event_pending, pa_last_event_at, last_error,
                archived_rel_path, archived_sp_unique_id,
                bu_archived_rel_path, bu_archived_sp_unique_id,
                client_log_url,
                archived_at, archived_by
            FROM client_workflow
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchone()

        if not wf_row:
            raise RuntimeError(
                f"Data integrity violation: engaged_client ({qbo_id}, {tax_year}) is missing its client_workflow row."
            )

        recon_row = db.execute(
            """
            SELECT
                readiness_tier, blocker_count,
                matched_count, partial_count, missing_count, total_slots,
                extra_uploads_count, completion_pct, reconciliation_json,
                last_client_upload_at, last_openai_scan_at,
                updated_at AS last_scanned_at
            FROM client_reconciliations
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchone()

        file_rows = db.execute(
            """
            SELECT rel_path, sp_unique_id, sha256
            FROM file_extractions
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchall()

        ann_rows = db.execute(
            """
            SELECT item_key, ta_disposition, ta_note, doc_class, bu_included,
                   manual_checklist_num, updated_by, updated_at
            FROM preparer_annotations
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchall()

        recipe_rows = db.execute(
            """
            SELECT item_key, rel_path, source_sha256, source_sp_unique_id,
                   is_included, bookmark_title, recipe_json,
                   updated_by, updated_at
            FROM bu_recipes
            WHERE qbo_id = ? AND tax_year = ?
            ORDER BY item_key ASC, rel_path ASC
            """,
            (qbo_id, tax_year),
        ).fetchall()

        bu_binder_recipe = _load_bu_binder_recipe(db, qbo_id, tax_year)
        alias_by_uid = get_file_aliases_map(db, qbo_id, tax_year)
    finally:
        if owns_conn:
            db.close()

    client_name = engaged_row["client_name"]
    sp_folder = engaged_row["sp_folder"]
    client_log_url = normalize_http_url(wf_row["client_log_url"])

    sha_by_path: Dict[str, str] = {
        row["rel_path"]: row["sha256"] for row in file_rows if row["sha256"]
    }
    bu_recipes, bu_by_key_path, bu_included_count = _serialize_bu_recipes(
        recipe_rows, sha_by_path
    )

    if not recon_row:
        return {
            "ok": True,
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "client_name": client_name,
            "sp_folder": sp_folder,
            "checklist_source": "none",
            "not_scanned_yet": True,
            "workflow": {
                "readiness_tier": "Not_Scanned",
                "readiness_status": wf_row["readiness_status"],
                "readiness_override_by": wf_row["readiness_override_by"],
                "readiness_override_at": wf_row["readiness_override_at"],
                "lifecycle_stage": wf_row["lifecycle_stage"],
                "assigned_preparer": wf_row["assigned_preparer"],
                "refresh_pending": bool(wf_row["refresh_pending"]),
                "refresh_requested_by": wf_row["refresh_requested_by"],
                "refresh_requested_at": wf_row["refresh_requested_at"],
                "pa_event_pending": bool(wf_row["pa_event_pending"]),
                "last_scanned_at": None,
                "last_openai_scan_at": None,
                "last_client_upload_at": None,
                "last_error": wf_row["last_error"],
                "archived_rel_path": None,
                "archived_sp_url": None,
                "bu_archived_rel_path": None,
                "bu_archived_sp_url": None,
                "client_log_url": client_log_url,
                "bu_included_count": bu_included_count,
                "archived_at": None,
                "archived_by": None,
            },
            "executive_summary": "This client has signed their engagement and is queued for initial SharePoint scanning. Click 'Request Re-Scan' to prioritize extraction on the next daemon cycle.",
            "financial_rollup": {"totals": {}, "formatted_summary": ""},
            "checklist_slots": [],
            "extra_uploads": [],
            "bu_recipes": bu_recipes,
            "bu_binder_recipe": bu_binder_recipe,
        }

    uid_by_path: Dict[str, Optional[str]] = {
        row["rel_path"]: row["sp_unique_id"] for row in file_rows if row["sp_unique_id"]
    }
    ann_by_key: Dict[str, dict] = {
        row["item_key"]: {
            "ta_disposition": row["ta_disposition"] or "Review",
            "ta_note": row["ta_note"] or "",
            "doc_class": normalize_doc_class(row["doc_class"]),
            "bu_included": bool(row["bu_included"]),
            "manual_checklist_num": row["manual_checklist_num"],
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }
        for row in ann_rows
    }

    default_ann = {
        "ta_disposition": "Review",
        "ta_note": "",
        "doc_class": None,
        "bu_included": False,
        "manual_checklist_num": None,
        "updated_by": None,
        "updated_at": None,
    }

    try:
        recon = json.loads(recon_row["reconciliation_json"] or "{}")
    except Exception:
        recon = {}
    if not isinstance(recon, dict):
        recon = {}

    checklist_source = str(recon.get("checklist_source") or "").strip().lower()
    merged_slots = []

    for slot in recon.get("checklist_results") or []:
        idx = int(slot["slot_index"])
        ann_key = f"slot:{idx}"
        ann = ann_by_key.get(ann_key, dict(default_ann))
        ai_status = slot.get("status") or "Missing"
        has_files = bool(slot.get("matched_files"))
        effective_status = _ta_to_effective_status(
            ann["ta_disposition"],
            ai_status,
            has_files=has_files,
        )
        slot_suggested = slot.get("suggested_filename")
        doc_class = normalize_doc_class(slot.get("doc_class"))
        effective_doc_class = ann["doc_class"] or doc_class
        blocker_severity = slot.get("blocker_severity") or (
            "hard" if (effective_doc_class in {"A", "AA", "B", "C"}) else "soft"
        )

        enriched_matched = []
        for mf in slot.get("matched_files") or []:
            rp = mf.get("rel_path") or ""
            pg = mf.get("page")
            container_rp = rp.split(" -> ", 1)[0].strip()
            uid = (
                mf.get("sp_unique_id")
                or uid_by_path.get(rp)
                or uid_by_path.get(container_rp)
            )
            file_sha = sha_by_path.get(rp) or sha_by_path.get(container_rp) or ""
            bu_rec = bu_by_key_path.get((ann_key, rp))
            alias_entry = alias_by_uid.get(normalize_sp_unique_id(uid))
            alias_mode, manual_name, resolved_name = _resolve_file_alias(
                alias_entry, rp, slot_suggested
            )
            enriched_matched.append(
                {
                    "rel_path": rp,
                    "page": pg,
                    "sp_unique_id": uid,
                    "alias_mode": alias_mode,
                    "manual_display_name": manual_name,
                    "display_name": resolved_name,
                    "suggested_filename": slot_suggested,
                    "sha256": file_sha,
                    "sp_url": build_smart_sp_url(sp_folder, rp, uid, page=pg),
                    "bu_recipe": bu_rec,
                }
            )

        enriched_superseded = []
        for sup in slot.get("superseded_files") or []:
            rp = sup.get("rel_path") or ""
            container_rp = rp.split(" -> ", 1)[0].strip()
            uid = (
                sup.get("sp_unique_id")
                or uid_by_path.get(rp)
                or uid_by_path.get(container_rp)
            )
            alias_entry = alias_by_uid.get(normalize_sp_unique_id(uid))
            alias_mode, manual_name, resolved_name = _resolve_file_alias(
                alias_entry, rp, None
            )
            enriched_superseded.append(
                {
                    "rel_path": rp,
                    "sp_unique_id": uid,
                    "alias_mode": alias_mode,
                    "manual_display_name": manual_name,
                    "display_name": resolved_name,
                    "sp_url": build_smart_sp_url(sp_folder, rp, uid),
                }
            )

        merged_slots.append(
            {
                "slot_index": idx,
                "doc_class": doc_class,
                "effective_doc_class": effective_doc_class,
                "expected_doc_type": slot.get("expected_doc_type") or effective_doc_class or "K",
                "checklist_text": slot.get("checklist_text") or "",
                "ai_status": ai_status,
                "ai_disposition": (
                    "Include"
                    if ai_status == "Matched"
                    else ai_status
                    if ai_status in {"Partial", "Missing"}
                    else "Ignore"
                ),
                "effective_status": effective_status,
                "blocker_severity": blocker_severity,
                "origin": checklist_source,
                "matched_files": enriched_matched,
                "superseded_files": enriched_superseded,
                "suggested_filename": slot_suggested,
                "mined_nuggets": slot.get("mined_nuggets") or [],
                "notes": slot.get("notes") or "",
                "annotation": ann,
            }
        )

    merged_extras = []
    for ex in recon.get("extra_or_unmatched_uploads") or []:
        fp = ex.get("file_path") or ""
        ex_page = normalize_extra_page(ex.get("page"))
        container_fp = fp.split(" -> ", 1)[0].strip()
        uid = (
            ex.get("sp_unique_id")
            or uid_by_path.get(fp)
            or uid_by_path.get(container_fp)
        )
        file_sha = sha_by_path.get(fp) or sha_by_path.get(container_fp) or ""
        ann_key = build_extra_item_key(fp, ex_page)
        ann = ann_by_key.get(ann_key, dict(default_ann))
        sp_url = build_smart_sp_url(sp_folder, fp, uid, page=ex_page)
        bu_rec = bu_by_key_path.get((ann_key, fp))
        doc_class = normalize_doc_class(ex.get("doc_class"))
        effective_doc_class = ann["doc_class"] or doc_class
        flag = ex.get("flag")
        suggested = ex.get("suggested_filename") or fp
        alias_entry = alias_by_uid.get(normalize_sp_unique_id(uid))
        alias_mode, manual_name, resolved_name = _resolve_file_alias(
            alias_entry, fp, suggested
        )

        merged_extras.append(
            {
                "file_path": fp,
                "page": ex_page,
                "doc_class": doc_class,
                "effective_doc_class": effective_doc_class,
                "preparer_bucket": effective_doc_class or "Other",
                "ai_disposition": (
                    "Ignore"
                    if flag in {"Duplicate", "Wrong_Tax_Year"}
                    else "Include"
                ),
                "detected_summary": ex.get("detected_summary") or "",
                "suggested_filename": suggested,
                "flag": flag,
                "sp_unique_id": uid,
                "alias_mode": alias_mode,
                "manual_display_name": manual_name,
                "display_name": resolved_name,
                "sha256": file_sha,
                "sp_url": sp_url,
                "mined_nuggets": ex.get("mined_nuggets") or [],
                "annotation": ann,
                "bu_recipe": bu_rec,
            }
        )

    effective_readiness, effective_blockers = evaluate_readiness(
        merged_slots,
        merged_extras,
        checklist_source=checklist_source,
    )

    financial_rollup = _compute_financial_rollup(merged_slots, merged_extras)
    exec_summary = (recon.get("executive_summary") or "").strip()
    if financial_rollup["formatted_summary"] and "Key Totals:" not in exec_summary:
        exec_summary = (
            f"{exec_summary} {financial_rollup['formatted_summary']}".strip()
            if exec_summary
            else financial_rollup["formatted_summary"]
        )

    archived_uid = wf_row["archived_sp_unique_id"]
    bu_archived_uid = wf_row["bu_archived_sp_unique_id"]

    return {
        "ok": True,
        "qbo_id": qbo_id,
        "tax_year": tax_year,
        "client_name": client_name,
        "sp_folder": sp_folder,
        "checklist_source": checklist_source,
        "not_scanned_yet": False,
        "workflow": {
            "readiness_tier": effective_readiness,
            "readiness_status": wf_row["readiness_status"],
            "readiness_override_by": wf_row["readiness_override_by"],
            "readiness_override_at": wf_row["readiness_override_at"],
            "blocker_count": effective_blockers,
            "lifecycle_stage": wf_row["lifecycle_stage"],
            "assigned_preparer": wf_row["assigned_preparer"],
            "refresh_pending": bool(wf_row["refresh_pending"]),
            "refresh_requested_by": wf_row["refresh_requested_by"],
            "refresh_requested_at": wf_row["refresh_requested_at"],
            "pa_event_pending": bool(wf_row["pa_event_pending"]),
            "last_scanned_at": recon_row["last_scanned_at"],
            "last_openai_scan_at": recon_row["last_openai_scan_at"],
            "last_client_upload_at": recon_row["last_client_upload_at"],
            "last_error": wf_row["last_error"],
            "archived_rel_path": wf_row["archived_rel_path"],
            "archived_sp_url": build_durable_sp_url(archived_uid),
            "bu_archived_rel_path": wf_row["bu_archived_rel_path"],
            "bu_archived_sp_url": build_durable_sp_url(bu_archived_uid),
            "client_log_url": client_log_url,
            "bu_included_count": bu_included_count,
            "archived_at": wf_row["archived_at"],
            "archived_by": wf_row["archived_by"],
        },
        "executive_summary": exec_summary,
        "financial_rollup": financial_rollup,
        "checklist_slots": merged_slots,
        "extra_uploads": merged_extras,
        "bu_recipes": bu_recipes,
        "bu_binder_recipe": bu_binder_recipe,
    }


def main() -> None:
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    if method != "GET":
        send_error(f"Expected GET, got {method}", status_code=405)
        return

    params = get_cgi_query_params()
    qbo_id = (params.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required query parameter 'qbo_id'.", status_code=400)
        return

    tax_year = str(params.get("tax_year") or get_default_tax_year()).strip()
    payload = build_merged_client_payload(qbo_id, tax_year)
    if payload is None:
        send_error(
            f"Client QBO ID '{qbo_id}' does not have an imported signed engagement for tax year {tax_year}.",
            status_code=404,
        )
        return

    send_json(payload, status_code=200)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)