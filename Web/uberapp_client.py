#!/usr/bin/env python3
"""
Single-Client "Uber View" API Endpoint.
Method:   GET (?qbo_id=15&tax_year=2026)

Requires an active row in `engaged_clients` for (qbo_id, tax_year) and merges:
  1. Authoritative engaged client metadata (`engaged_clients`)
  2. Latest AI reconciliation JSON (`client_reconciliations`, if scanned)
  3. Immutable SharePoint `listItemUniqueId` URLs (`file_extractions` + `build_smart_sp_url`)
  4. Human workflow flags (`client_workflow`)
  5. Preparer verification checkmarks, manual overrides, notes, and promoted uploads (`preparer_annotations`)
  6. Declarative Backup Detail (BU) recipes & freshness status (`bu_recipes`)
"""

import json
import os
import posixpath
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from uber_core import (
    build_durable_sp_url,
    connect_db,
    evaluate_readiness,
    get_cgi_query_params,
    get_default_tax_year,
    get_engaged_client,
    send_error,
    send_json,
)

# SharePoint site & document library defaults (overridable via environment)
DEFAULT_SP_SITE_URL = "https://tarrantadvisors.sharepoint.com/sites/Company"
DEFAULT_SP_LIB_NAME = "Shared Documents"
PROMOTED_EXTRA_STATUSES = {"Matched"}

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


def _build_extra_item_key(file_path: str, page: Optional[int] = None) -> str:
    if isinstance(page, int) and page > 0:
        return f"extra:{file_path}#p{page}"
    return f"extra:{file_path}"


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
        if (ex.get("preparer_bucket") or "") in {"Tax_Supporting", "Medical_Itemized"}:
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
    `.msg -> attachment` paths:
      - Physical PDFs use durable WOPI `sourcedoc={GUID}#page=N`.
      - Non-PDF Office/media files use durable WOPI `sourcedoc={GUID}` (without `#page=`).
      - `.msg` containers (and items lacking a `unique_id`) use SharePoint's native
        `AllItems.aspx?id=...&parent=...` viewer without `#page=`, preventing SharePoint's
        folder redirect router from mangling `#page=N` into `2025#page`.
    """
    raw_path = (rel_path or "").strip()
    container_path = raw_path.split(" -> ", 1)[0].strip().lstrip("/")
    lower_container = container_path.lower()

    is_msg = lower_container.endswith(".msg")
    is_pdf = lower_container.endswith(".pdf")

    # 1. Standard non-.msg files with a SharePoint listItemUniqueId
    if unique_id and not is_msg:
        safe_page = page if is_pdf else None
        return build_durable_sp_url(unique_id, page=safe_page)

    # 2. `.msg` containers (or fallback when unique_id is absent):
    #    Open directly in SharePoint's native library/email previewer via AllItems.aspx
    if not sp_folder or not container_path:
        return build_durable_sp_url(unique_id, page=None) if unique_id else None

    site_url = (os.environ.get("SP_SITE_URL") or DEFAULT_SP_SITE_URL).rstrip("/")
    lib_name = (os.environ.get("SP_DOC_LIB_NAME") or DEFAULT_SP_LIB_NAME).strip("/")

    parsed = urlparse(site_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    site_path = parsed.path.rstrip("/")  # e.g. "/sites/Company"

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
            "sort_order": int(r["sort_order"]),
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


def build_merged_client_payload(qbo_id: str, tax_year: str) -> Optional[dict]:
    """
    Reusable builder shared by both `uberapp_client.py` (live JSON API)
    and `uberapp_archive.py` (Phase 3 static HTML workpaper export).
    Returns None if (qbo_id, tax_year) is not present in `engaged_clients`.
    """
    conn = connect_db()
    try:
        engaged_row = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged_row:
            return None

        wf_row = conn.execute(
            """
            SELECT
                lifecycle_stage, assigned_preparer, refresh_pending,
                refresh_requested_by, refresh_requested_at,
                pa_event_pending, pa_last_event_at, last_error,
                archived_rel_path, archived_sp_unique_id,
                bu_archived_rel_path, bu_archived_sp_unique_id,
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

        recon_row = conn.execute(
            """
            SELECT
                readiness_tier, blocker_count,
                matched_count, partial_count, missing_count, total_slots,
                extra_uploads_count, completion_pct, reconciliation_json,
                last_client_upload_at, updated_at AS last_scanned_at
            FROM client_reconciliations
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchone()

        file_rows = conn.execute(
            """
            SELECT rel_path, sp_unique_id, sha256
            FROM file_extractions
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchall()

        ann_rows = conn.execute(
            """
            SELECT item_key, is_verified, manual_status, preparer_note, updated_by, updated_at
            FROM preparer_annotations
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchall()

        recipe_rows = conn.execute(
            """
            SELECT item_key, rel_path, source_sha256, source_sp_unique_id,
                   sort_order, is_included, bookmark_title, recipe_json,
                   updated_by, updated_at
            FROM bu_recipes
            WHERE qbo_id = ? AND tax_year = ?
            ORDER BY sort_order ASC, item_key ASC, rel_path ASC
            """,
            (qbo_id, tax_year),
        ).fetchall()
    finally:
        conn.close()

    client_name = engaged_row["client_name"]
    sp_folder = engaged_row["sp_folder"]

    sha_by_path: Dict[str, str] = {
        row["rel_path"]: row["sha256"] for row in file_rows if row["sha256"]
    }
    bu_recipes, bu_by_key_path, bu_included_count = _serialize_bu_recipes(
        recipe_rows, sha_by_path
    )

    # Engaged client exists in pipeline, awaiting initial daemon scan
    if not recon_row:
        return {
            "ok": True,
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "client_name": client_name,
            "sp_folder": sp_folder,
            "checklist_source": "proconnect",
            "not_scanned_yet": True,
            "workflow": {
                "readiness_tier": "Not_Scanned",
                "lifecycle_stage": wf_row["lifecycle_stage"],
                "assigned_preparer": wf_row["assigned_preparer"],
                "refresh_pending": bool(wf_row["refresh_pending"]),
                "refresh_requested_by": wf_row["refresh_requested_by"],
                "refresh_requested_at": wf_row["refresh_requested_at"],
                "pa_event_pending": bool(wf_row["pa_event_pending"]),
                "last_scanned_at": None,
                "last_client_upload_at": None,
                "last_error": wf_row["last_error"],
                "archived_rel_path": None,
                "archived_sp_url": None,
                "bu_archived_rel_path": None,
                "bu_archived_sp_url": None,
                "bu_included_count": bu_included_count,
                "archived_at": None,
                "archived_by": None,
            },
            "executive_summary": "This client has signed their engagement and is queued for initial SharePoint scanning. Click 'Request Re-Scan' to prioritize extraction on the next daemon cycle.",
            "financial_rollup": {"totals": {}, "formatted_summary": ""},
            "checklist_slots": [],
            "extra_uploads": [],
            "bu_recipes": bu_recipes,
        }

    uid_by_path: Dict[str, Optional[str]] = {
        row["rel_path"]: row["sp_unique_id"] for row in file_rows if row["sp_unique_id"]
    }
    ann_by_key: Dict[str, dict] = {
        row["item_key"]: {
            "is_verified": bool(row["is_verified"]),
            "manual_status": row["manual_status"],
            "preparer_note": row["preparer_note"] or "",
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }
        for row in ann_rows
    }

    recon = json.loads(recon_row["reconciliation_json"])
    checklist_source = str(recon.get("checklist_source") or "").strip().lower()
    default_origin = "synthetic" if checklist_source == "synthetic" else "proconnect"
    merged_slots = []

    for slot in recon.get("checklist_results") or []:
        idx = int(slot["slot_index"])
        origin = slot.get("origin") or default_origin
        matched_raw = slot.get("matched_files") or []
        promoted_path = (
            slot.get("promoted_from_path")
            or (
                matched_raw[0].get("rel_path")
                if origin == "auto_promoted" and matched_raw
                else None
            )
        )
        promoted_page = (
            matched_raw[0].get("page")
            if origin == "auto_promoted" and matched_raw
            else None
        )
        ann_key = (
            _build_extra_item_key(promoted_path, promoted_page)
            if (origin == "auto_promoted" and promoted_path)
            else f"slot:{idx}"
        )
        ann = ann_by_key.get(
            ann_key,
            {
                "is_verified": False,
                "manual_status": None,
                "preparer_note": "",
                "updated_by": None,
                "updated_at": None,
            },
        )
        ai_status = slot.get("status") or "Missing"
        effective_status = ann["manual_status"] or ai_status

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
            bu_rec = bu_by_key_path.get((ann_key, rp)) or bu_by_key_path.get((f"slot:{idx}", rp))
            enriched_matched.append(
                {
                    "rel_path": rp,
                    "page": pg,
                    "sp_unique_id": uid,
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
            enriched_superseded.append(
                {
                    "rel_path": rp,
                    "sp_unique_id": uid,
                    "sp_url": build_smart_sp_url(sp_folder, rp, uid),
                }
            )

        merged_slots.append(
            {
                "slot_index": idx,
                "expected_doc_type": slot.get("expected_doc_type") or "other",
                "checklist_text": slot.get("checklist_text") or "",
                "ai_status": ai_status,
                "effective_status": effective_status,
                "blocker_severity": slot.get("blocker_severity") or "Soft_Deduction",
                "origin": origin,
                "promoted_from_path": promoted_path,
                "matched_files": enriched_matched,
                "superseded_files": enriched_superseded,
                "suggested_filename": slot.get("suggested_filename"),
                "mined_nuggets": slot.get("mined_nuggets") or [],
                "notes": slot.get("notes") or "",
                "annotation": ann,
            }
        )

    merged_extras = []
    for ex in recon.get("extra_or_unmatched_uploads") or []:
        fp = ex.get("file_path") or ""
        raw_pg = ex.get("page")
        ex_page = raw_pg if isinstance(raw_pg, int) and raw_pg > 0 else None
        container_fp = fp.split(" -> ", 1)[0].strip()
        uid = (
            ex.get("sp_unique_id")
            or uid_by_path.get(fp)
            or uid_by_path.get(container_fp)
        )
        file_sha = sha_by_path.get(fp) or sha_by_path.get(container_fp) or ""
        ann_key = _build_extra_item_key(fp, ex_page)
        ann = ann_by_key.get(
            ann_key,
            {
                "is_verified": False,
                "manual_status": None,
                "preparer_note": "",
                "updated_by": None,
                "updated_at": None,
            },
        )
        sp_url = build_smart_sp_url(sp_folder, fp, uid, page=ex_page)
        bu_rec = bu_by_key_path.get((ann_key, fp)) or bu_by_key_path.get((f"extra:{fp}", fp))

        if ann["manual_status"] in PROMOTED_EXTRA_STATUSES:
            next_idx = (
                max((int(s["slot_index"]) for s in merged_slots), default=-1) + 1
            )
            merged_slots.append(
                {
                    "slot_index": next_idx,
                    "expected_doc_type": "other",
                    "checklist_text": ex.get("detected_summary") or fp,
                    "ai_status": "Matched",
                    "effective_status": "Matched",
                    "blocker_severity": "Soft_Deduction",
                    "origin": "manual_promoted",
                    "promoted_from_path": fp,
                    "matched_files": [
                        {
                            "rel_path": fp,
                            "page": ex_page,
                            "sp_unique_id": uid,
                            "sha256": file_sha,
                            "sp_url": sp_url,
                            "bu_recipe": bu_rec,
                        }
                    ],
                    "superseded_files": [],
                    "suggested_filename": ex.get("suggested_filename") or fp,
                    "mined_nuggets": ex.get("mined_nuggets") or [],
                    "notes": f"Promoted from Additional Uploads by {ann['updated_by'] or 'Preparer'}.",
                    "annotation": ann,
                }
            )
            continue

        merged_extras.append(
            {
                "file_path": fp,
                "page": ex_page,
                "preparer_bucket": ex.get("preparer_bucket") or "Tax_Supporting",
                "detected_summary": ex.get("detected_summary") or "",
                "suggested_filename": ex.get("suggested_filename") or fp,
                "flag": ex.get("flag"),
                "sp_unique_id": uid,
                "sha256": file_sha,
                "sp_url": sp_url,
                "mined_nuggets": ex.get("mined_nuggets") or [],
                "annotation": ann,
                "bu_recipe": bu_rec,
            }
        )

    # Re-evaluate readiness dynamically so human overrides & promoted uploads reflect immediately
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
            "blocker_count": effective_blockers,
            "lifecycle_stage": wf_row["lifecycle_stage"],
            "assigned_preparer": wf_row["assigned_preparer"],
            "refresh_pending": bool(wf_row["refresh_pending"]),
            "refresh_requested_by": wf_row["refresh_requested_by"],
            "refresh_requested_at": wf_row["refresh_requested_at"],
            "pa_event_pending": bool(wf_row["pa_event_pending"]),
            "last_scanned_at": recon_row["last_scanned_at"],
            "last_client_upload_at": recon_row["last_client_upload_at"],
            "last_error": wf_row["last_error"],
            "archived_rel_path": wf_row["archived_rel_path"],
            "archived_sp_url": build_durable_sp_url(archived_uid),
            "bu_archived_rel_path": wf_row["bu_archived_rel_path"],
            "bu_archived_sp_url": build_durable_sp_url(bu_archived_uid),
            "bu_included_count": bu_included_count,
            "archived_at": wf_row["archived_at"],
            "archived_by": wf_row["archived_by"],
        },
        "executive_summary": exec_summary,
        "financial_rollup": financial_rollup,
        "checklist_slots": merged_slots,
        "extra_uploads": merged_extras,
        "bu_recipes": bu_recipes,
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