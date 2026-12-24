#!/usr/bin/env python3
"""
Shared core module for Tax Workpaper Portal (internal prefix: uber_).
Imported by the engagement importer (uber_ingest_engagements.py),
the background mining daemon (uber_miner.py), CLI utility (uber_db.py),
and Apache CGI endpoints (uber_api_*.py).

Provides:
  - Thread/process-safe SQLite connection manager (WAL mode + busy_timeout + FK enforcement)
  - Clean-slate DDL initializer rooted on `engaged_clients` (including `bu_recipes`, `bu_binder_recipes`, `file_aliases`)
  - Canonical A-K doc_class taxonomy, preferred-filename resolver, & deterministic binder ordering helpers
  - Fail-fast QBO -> SharePoint folder mapping loader
  - Microsoft Graph batch resolver for immutable SharePoint listItemUniqueId URLs
  - Advisory AI readiness evaluator + human-owned readiness seeding/overrides
  - Standardized CGI JSON & HTTP response helpers
"""

import uber_config  # noqa: F401
import csv
import datetime
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VALID_LIFECYCLE_STAGES = {
    "Intake",
    "Ready_For_Prep",
    "In_Prep",
    "Review",
    "Filed_Archived",
}

VALID_READINESS_STATUSES = {
    "Incomplete",
    "Ready_For_Prep",
    "In_Progress",
    "Done",
}

VALID_READINESS_TIERS = {
    "Blocked",
    "Prep_Startable",
    "Ready",
}

DOC_CLASS_ORDER: Tuple[str, ...] = (
    "A",
    "AA",
    "B",
    "C",
    "D",
    "E",
    "F",
    "G",
    "H",
    "I",
    "K",
)

VALID_DOC_CLASSES = set(DOC_CLASS_ORDER)
DOC_CLASS_RANK: Dict[str, int] = {code: idx for idx, code in enumerate(DOC_CLASS_ORDER)}
CORE_INCOME_DOC_CLASSES = {"AA", "B", "C", "D", "E", "F", "G", "H"}
SUPPORTING_DOC_CLASSES = CORE_INCOME_DOC_CLASSES | {"I"}

VALID_TA_DISPOSITIONS = {
    "Review",
    "Include",
    "Exclude",
}

VALID_ALIAS_MODES = {
    "auto_ai",
    "manual",
    "original",
}

VALID_SOURCE_TYPES = {
    "adobe",
    "manual",
}

VALID_CHECKLIST_SOURCES = {
    "proconnect",
    "synthetic",
    "none",
}

ITEM_KEY_PATTERN = re.compile(r"^(?:slot:\d+|extra:.+)$")


def normalize_doc_class(raw: Any, default: Optional[str] = None) -> Optional[str]:
    if not isinstance(raw, str):
        return default
    code = raw.strip().upper()
    return code if code in VALID_DOC_CLASSES else default


def doc_class_sort_key(raw: Any) -> Tuple[int, str]:
    code = normalize_doc_class(raw, default="") or ""
    if code in DOC_CLASS_RANK:
        return (DOC_CLASS_RANK[code], code)
    return (len(DOC_CLASS_ORDER), code or "ZZ")


def resolve_preferred_file_name(
    rel_path: Optional[str],
    alias_mode: Optional[str] = "original",
    manual_display_name: Optional[str] = None,
    suggested_filename: Optional[str] = None,
    source_label: Optional[str] = None,
) -> str:
    """
    Single pure resolver for a document's preferred display name across UI, API,
    and BU binder/TOC rendering.
    """
    raw_source = (source_label or "").strip()
    if not raw_source:
        rp = (rel_path or "").strip()
        if " -> " in rp:
            rp = rp.split(" -> ", 1)[1].strip()
        raw_source = Path(rp).name if rp else ""

    mode = (alias_mode or "original").strip()
    if mode not in VALID_ALIAS_MODES:
        mode = "original"

    manual_name = (manual_display_name or "").strip()
    suggested_name = (suggested_filename or "").strip()

    if mode == "manual" and manual_name:
        return manual_name
    if mode == "auto_ai" and suggested_name:
        return suggested_name
    return raw_source or (rel_path or "").strip()


def is_valid_item_key(item_key: Optional[str]) -> bool:
    """Validates canonical item keys ('slot:<index>' or 'extra:<rel_path>[#p<page>]')."""
    return bool(item_key and ITEM_KEY_PATTERN.match(item_key.strip()))


def build_extra_item_key(file_path: str, page: Optional[int] = None) -> str:
    """Canonical `preparer_annotations.item_key` builder for extra uploads."""
    if isinstance(page, int) and not isinstance(page, bool) and page > 0:
        return f"extra:{file_path}#p{page}"
    return f"extra:{file_path}"


def normalize_extra_page(raw_page: Any) -> Optional[int]:
    """Normalizes a positive integer page number from extra/matched file metadata."""
    if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page > 0:
        return raw_page
    return None


def format_slot_checklist_label(slot: Dict[str, Any], fallback: str = "") -> str:
    """Formats a slot's doc_class/type + description into a consistent BU banner label."""
    doc_class = normalize_doc_class(slot.get("doc_class")) or str(
        slot.get("expected_doc_type") or ""
    ).strip().upper()
    ctext = str(slot.get("checklist_text") or slot.get("text") or "").strip()
    if doc_class and ctext:
        return f"[{doc_class}] {ctext}"
    return ctext or doc_class or fallback


def _normalize_nuggets(raw_nuggets: Any) -> List[Any]:
    return raw_nuggets if isinstance(raw_nuggets, list) else []


def build_item_context_map(
    source: Optional[Dict[str, Any]],
    include_path_fallbacks: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """
    Canonical builder mapping `item_key` ('slot:<idx>' or 'extra:<rel_path>[#p<page>]')
    to `{"checklist_label": ..., "doc_class": ..., "mined_nuggets": ..., "preferred_name": ...}`
    from either a parsed `reconciliation_json` dict or a merged client payload.
    """
    ctx_map: Dict[str, Dict[str, Any]] = {}
    if not isinstance(source, dict):
        return ctx_map

    suggested_by_key: Dict[str, str] = {}
    raw_slots = source.get("checklist_slots")
    if raw_slots is None:
        raw_slots = source.get("checklist_results") or []

    for slot in raw_slots:
        if not isinstance(slot, dict) or "slot_index" not in slot:
            continue
        try:
            idx = int(slot["slot_index"])
        except (TypeError, ValueError):
            continue

        item_key = f"slot:{idx}"
        suggested = str(slot.get("suggested_filename") or "").strip()
        if suggested:
            suggested_by_key[item_key] = suggested

        matched = slot.get("matched_files") or []
        first_match = matched[0] if matched and isinstance(matched[0], dict) else {}
        rp = str(first_match.get("rel_path") or "").strip()
        pref_name = (
            resolve_preferred_file_name(
                rel_path=rp,
                alias_mode=first_match.get("alias_mode"),
                manual_display_name=first_match.get("manual_display_name")
                or first_match.get("display_name"),
                suggested_filename=suggested,
            )
            if rp
            else ""
        )

        entry = {
            "checklist_label": format_slot_checklist_label(slot, fallback=f"Slot {idx + 1}"),
            "doc_class": normalize_doc_class(slot.get("doc_class")),
            "mined_nuggets": _normalize_nuggets(slot.get("mined_nuggets")),
            "preferred_name": pref_name,
        }
        ctx_map[item_key] = entry

    raw_extras = source.get("extra_uploads")
    if raw_extras is None:
        raw_extras = source.get("extra_or_unmatched_uploads") or []

    for ex in raw_extras:
        if not isinstance(ex, dict):
            continue
        fp = str(ex.get("file_path") or "").strip()
        if not fp:
            continue
        pg = normalize_extra_page(ex.get("page"))
        pref_name = resolve_preferred_file_name(
            rel_path=fp,
            alias_mode=ex.get("alias_mode"),
            manual_display_name=ex.get("manual_display_name") or ex.get("display_name"),
            suggested_filename=ex.get("suggested_filename"),
        )
        entry = {
            "checklist_label": str(ex.get("detected_summary") or fp).strip(),
            "doc_class": normalize_doc_class(
                ex.get("effective_doc_class") or ex.get("doc_class")
            ),
            "mined_nuggets": _normalize_nuggets(ex.get("mined_nuggets")),
            "preferred_name": pref_name,
        }
        ctx_map[build_extra_item_key(fp, pg)] = entry
        if include_path_fallbacks:
            ctx_map.setdefault(f"extra:{fp}", entry)

    return ctx_map


def build_item_context_map_from_recon(
    recon: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    return build_item_context_map(recon, include_path_fallbacks=False)


# =============================================================================
# CONFIGURATION & TIME HELPERS
# =============================================================================
def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_doc_root() -> Path:
    doc_root = os.environ.get("DOCUMENT_ROOT", "").strip()
    if not doc_root:
        raise RuntimeError("DOCUMENT_ROOT environment variable is not set.")
    root = Path(doc_root)
    if not root.is_dir():
        raise RuntimeError(f"DOCUMENT_ROOT '{root}' does not exist or is not a directory.")
    return root


def get_db_path() -> Path:
    env_db = os.environ.get("UBER_DB_PATH", "").strip()
    if env_db:
        return Path(env_db)
    return get_doc_root() / "etc" / "uber_state.db"


def get_default_tax_year() -> str:
    tax_year = str(os.environ.get("DEFAULT_TAX_YEAR", "2026")).strip()
    if not re.fullmatch(r"20\d{2}", tax_year):
        raise RuntimeError(f"Invalid DEFAULT_TAX_YEAR value: '{tax_year}'")
    return tax_year


def load_qbosp_mapping(doc_root: Optional[Path] = None) -> Dict[str, dict]:
    """
    Loads QBO Customer ID -> SharePoint folder mapping from {DOCUMENT_ROOT}/etc/qbosp.csv.
    Fails explicitly if the file is missing or contains malformed active rows.
    """
    root = doc_root or get_doc_root()
    csv_path = root / "etc" / "qbosp.csv"
    if not csv_path.is_file():
        raise FileNotFoundError(f"Mapping file not found at '{csv_path}'")

    strip_shared_suffix = "/sites/company" in os.environ.get("SP_SITE_URL", "").lower()

    mapping: Dict[str, dict] = {}
    with open(csv_path, "r", encoding="utf-8", errors="strict") as f:
        reader = csv.DictReader(f, delimiter=":")
        for line_num, row in enumerate(reader, start=2):
            qbo_id = (row.get("qbo_id") or "").strip()
            if not qbo_id:
                raise ValueError(f"Missing qbo_id on line {line_num} of '{csv_path}'")

            qbo_name = (row.get("qbo_name") or "").strip()
            raw_folder = (row.get("matched_sp_folder") or "").strip()
            if not qbo_name or not raw_folder:
                sys.stderr.write(
                    f"[WARNING] Incomplete mapping for QBO ID '{qbo_id}' on line {line_num} "
                    f"of '{csv_path}' (qbo_name={qbo_name!r}, raw_folder={raw_folder!r}) — skipping.\n"
                )
                continue

            if strip_shared_suffix:
                raw_folder = re.sub(r"\s*-\s*SHARED$", "", raw_folder, flags=re.IGNORECASE)

            mapping[qbo_id] = {
                "qbo_id": qbo_id,
                "qbo_name": qbo_name,
                "matched_sp_folder": raw_folder,
                "confidence_score": (row.get("confidence_score") or "").strip(),
            }
    return mapping


def resolve_qbo_id_by_sp_folder(
    sp_folder: str, doc_root: Optional[Path] = None
) -> Optional[dict]:
    """Reverse lookup: maps a SharePoint folder name (or subpath) to its qbosp.csv entry."""
    target = (sp_folder or "").strip().strip("/")
    if not target:
        return None
    top_folder = target.split("/", 1)[0].lower()
    mapping = load_qbosp_mapping(doc_root)
    for entry in mapping.values():
        if entry["matched_sp_folder"].strip().lower() == top_folder:
            return entry
    return None


# =============================================================================
# SHAREPOINT IMMUTABLE URL BUILDER & MICROSOFT GRAPH RESOLVER
# =============================================================================
def normalize_http_url(raw_value: Any) -> Optional[str]:
    """
    Normalizes a SharePoint Hyperlink column value (Graph dict or plain string)
    into a safe http(s) URL string, or returns None if blank/invalid.
    """
    candidate = ""
    if isinstance(raw_value, dict):
        for key in ("Url", "url"):
            val = raw_value.get(key)
            if isinstance(val, str) and val.strip():
                candidate = val.strip()
                break
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        if ", " in text:
            head = text.split(", ", 1)[0].strip()
            if head and not any(ch.isspace() for ch in head):
                candidate = head
            else:
                candidate = text
        else:
            candidate = text

    if not candidate or len(candidate) > 4096 or re.search(r"[\x00-\x1f\x7f]", candidate):
        return None

    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return candidate


def build_durable_sp_url(
    sp_unique_id: Optional[str],
    page: Optional[int] = None,
    sp_site_url: Optional[str] = None,
    action: str = "interactivepreview",
) -> Optional[str]:
    """
    Constructs a move/rename-proof SharePoint viewer URL using the file's immutable
    `listItemUniqueId` GUID via `_layouts/15/WopiFrame.aspx?sourcedoc={GUID}&action=interactivepreview`.
    """
    if not sp_unique_id:
        return None
    site = (sp_site_url or os.environ.get("SP_SITE_URL") or "").strip().rstrip("/")
    if not site:
        return None
    clean_guid = sp_unique_id.strip().strip("{}")
    clean_action = urllib.parse.quote((action or "interactivepreview").strip(), safe="")
    url = f"{site}/_layouts/15/WopiFrame.aspx?sourcedoc=%7B{clean_guid}%7D&action={clean_action}"
    if isinstance(page, int) and page > 0:
        url += f"#page={page}"
    return url


class GraphSharePointResolver:
    """
    Queries Microsoft Graph API in batch folder calls to retrieve each SharePoint file's
    immutable `sharepointIds.listItemUniqueId` and `id` (driveItem ID) using an injected
    delegated bearer token (`M365_GRAPH_TOKEN`).
    """

    def __init__(
        self,
        drive_id: Optional[str] = None,
        altdrive_id: Optional[str] = None,
        graph_token: Optional[str] = None,
    ):
        self.drive_id = (drive_id or os.environ.get("SP_DRIVE_ID") or "").strip()
        self.altdrive_id = (altdrive_id or os.environ.get("SP_ALTDRIVE_ID") or "").strip()
        self.graph_token = (graph_token or os.environ.get("M365_GRAPH_TOKEN") or "").strip()

    @property
    def is_configured(self) -> bool:
        return bool(self.drive_id and self.graph_token)

    def _graph_get_json(self, url: str) -> dict:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self.graph_token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def list_folder_unique_ids(self, graph_folder_path: str) -> Dict[str, Tuple[str, str]]:
        """
        Lists all immediate child files in `graph_folder_path` relative to drive root
        and returns `{ filename_lower: (listItemUniqueId, drive_item_id) }`.
        """
        if not self.is_configured:
            return {}

        clean_path = graph_folder_path.strip("/")
        encoded_path = urllib.parse.quote(clean_path, safe="/")
        next_url: Optional[str] = (
            f"https://graph.microsoft.com/v1.0/drives/{self.drive_id}"
            f"/root:/{encoded_path}:/children"
            f"?$select=id,name,file,sharepointIds&$top=200"
        )

        results: Dict[str, Tuple[str, str]] = {}
        while next_url:
            try:
                data = self._graph_get_json(next_url)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return results
                raise

            for item in data.get("value") or []:
                if "file" not in item:
                    continue
                name = (item.get("name") or "").strip()
                drive_item_id = (item.get("id") or "").strip()
                sp_ids = item.get("sharepointIds") or {}
                unique_id = (sp_ids.get("listItemUniqueId") or "").strip().strip("{}")
                if name and unique_id:
                    results[name.lower()] = (unique_id, drive_item_id)

            next_url = data.get("@odata.nextLink")

        return results

    def get_folder_client_log_url(
        self,
        graph_folder_path: str,
        field_name: str = "ClientLog",
    ) -> Optional[str]:
        """
        Fetches a Hyperlink custom column (default: 'ClientLog') from the SharePoint
        listItem for `graph_folder_path` relative to drive root.
        """
        if not self.is_configured:
            return None

        clean_path = (graph_folder_path or "").strip("/")
        if not clean_path:
            return None

        clean_path += " - SHARED"

        encoded_path = urllib.parse.quote(clean_path, safe="/")
        url = (
            f"https://graph.microsoft.com/v1.0/drives/{self.altdrive_id}"
            f"/root:/{encoded_path}:/listItem?$expand=fields"
        )
        try:
            data = self._graph_get_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

        fields = data.get("fields") if isinstance(data, dict) else None
        if not isinstance(fields, dict):
            return ""
        raw_val = fields.get(field_name)
        if raw_val is None:
            return ""
        return normalize_http_url(raw_val) or ""


# =============================================================================
# ADVISORY AI READINESS EVALUATOR & HUMAN OVERRIDE MERGE
# =============================================================================
def ai_tier_to_seed_status(tier: Optional[str]) -> str:
    """Maps AI readiness_tier to initial collapsed readiness_status seed."""
    t = (tier or "").strip()
    if t in ("Ready", "Prep_Startable"):
        return "Ready_For_Prep"
    return "Incomplete"


def evaluate_readiness(
    checklist_results: List[dict],
    extra_uploads: Optional[List[dict]],
    checklist_source: str,
) -> Tuple[str, int]:
    """
    Advisory AI readiness evaluator (does NOT gate human workflow).
    Returns `(readiness_tier, open_gap_count)` where `open_gap_count` counts
    unresolved core/partial/anomalous items for diagnostics.
    """
    normalized_source = (checklist_source or "").strip().lower()
    if normalized_source not in VALID_CHECKLIST_SOURCES:
        raise ValueError(
            f"Invalid checklist_source {checklist_source!r}. "
            f"Expected one of {sorted(VALID_CHECKLIST_SOURCES)}."
        )

    is_synthetic = normalized_source == "synthetic"
    relevant_uploads = [
        ex
        for ex in (extra_uploads or [])
        if (normalize_doc_class(ex.get("effective_doc_class") or ex.get("doc_class")) or "")
        in SUPPORTING_DOC_CLASSES
    ]

    if not checklist_results:
        if relevant_uploads:
            return "Prep_Startable", 0
        return "Blocked", 0

    matched_or_waived = 0
    open_gaps = 0
    soft_open = 0

    for slot in checklist_results:
        status = slot.get("effective_status") or slot.get("status") or "Missing"
        if status in ("Matched", "Ignore"):
            matched_or_waived += 1
            continue

        doc_class = normalize_doc_class(slot.get("doc_class")) or ""
        if status in ("Partial", "Encrypted_Unreadable", "Wrong_Tax_Year"):
            open_gaps += 1
        elif is_synthetic:
            soft_open += 1
        elif doc_class in CORE_INCOME_DOC_CLASSES:
            open_gaps += 1
        else:
            soft_open += 1

    if open_gaps > 0:
        return "Blocked", open_gaps

    if matched_or_waived == 0:
        if is_synthetic and relevant_uploads:
            return "Prep_Startable", 0
        return "Blocked", 0

    if soft_open > 0:
        return "Prep_Startable", 0
    return "Ready", 0


def _ta_disposition_to_effective_status(
    ta_disposition: Optional[str],
    ai_status: str,
    has_files: bool = True,
) -> str:
    disp = (ta_disposition or "").strip()
    if disp == "Include":
        return "Matched" if has_files else ai_status
    if disp == "Exclude":
        return "Ignore"
    return ai_status


def resolve_effective_item_state(
    ai_doc_class: Any,
    ai_status: str,
    has_files: bool = True,
    annotation: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, bool]:
    """
    Merges AI classification/status with a `preparer_annotations` row.
    Returns `(effective_doc_class, effective_status, has_human_doc_class_override)`.
    """
    ann = annotation or {}
    disp = ann.get("ta_disposition")
    effective_status = _ta_disposition_to_effective_status(disp, ai_status, has_files=has_files)

    human_doc_class = normalize_doc_class(ann.get("doc_class"))
    if human_doc_class:
        return human_doc_class, effective_status, True

    base_doc_class = normalize_doc_class(ai_doc_class, default="K") or "K"
    if disp == "Exclude":
        return "K", effective_status, False
    return base_doc_class, effective_status, False


def apply_annotation_overrides_to_recon(
    recon: Dict[str, Any],
    annotations_by_key: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Returns a non-mutating merged view of `reconciliation_json` with human
    `preparer_annotations` (disposition + optional doc_class override) applied.
    """
    merged = dict(recon)
    slots_out: List[Dict[str, Any]] = []
    for raw_slot in recon.get("checklist_results") or []:
        slot = dict(raw_slot)
        try:
            idx = int(slot["slot_index"])
        except (TypeError, ValueError, KeyError):
            slots_out.append(slot)
            continue
        ann = annotations_by_key.get(f"slot:{idx}")
        base_status = slot.get("status") or "Missing"
        has_files = bool(slot.get("matched_files"))
        eff_class, eff_status, has_override = resolve_effective_item_state(
            slot.get("doc_class"),
            base_status,
            has_files=has_files,
            annotation=ann,
        )
        slot["effective_doc_class"] = eff_class
        slot["effective_status"] = eff_status
        slot["has_human_doc_class_override"] = has_override
        slots_out.append(slot)

    extras_out: List[Dict[str, Any]] = []
    for raw_ex in recon.get("extra_or_unmatched_uploads") or []:
        ex = dict(raw_ex)
        fp = str(ex.get("file_path") or "").strip()
        pg = normalize_extra_page(ex.get("page"))
        exact_key = build_extra_item_key(fp, pg)
        ann = annotations_by_key.get(exact_key) or annotations_by_key.get(f"extra:{fp}")
        eff_class, eff_status, has_override = resolve_effective_item_state(
            ex.get("doc_class"),
            "Matched",
            has_files=bool(fp),
            annotation=ann,
        )
        ex["effective_doc_class"] = eff_class
        ex["effective_status"] = eff_status
        ex["has_human_doc_class_override"] = has_override
        extras_out.append(ex)

    merged["checklist_results"] = slots_out
    merged["extra_or_unmatched_uploads"] = extras_out
    return merged


def recompute_effective_reconciliation_stats(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
) -> Optional[Tuple[str, int]]:
    """
    Recomputes advisory AI readiness and slot tallies for an already-scanned client
    by merging stored `reconciliation_json` with `preparer_annotations`, without
    mutating the stored `reconciliation_json` snapshot.
    """
    recon_row = conn.execute(
        "SELECT reconciliation_json FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    if not recon_row or not recon_row["reconciliation_json"]:
        return None

    ann_rows = conn.execute(
        """
        SELECT item_key, ta_disposition, doc_class
        FROM preparer_annotations
        WHERE qbo_id = ? AND tax_year = ?
        """,
        (qbo_id, tax_year),
    ).fetchall()

    annotations_by_key: Dict[str, Dict[str, Any]] = {}
    for a in ann_rows:
        key = (a["item_key"] or "").strip()
        if not key:
            continue
        annotations_by_key[key] = {
            "ta_disposition": a["ta_disposition"],
            "doc_class": a["doc_class"],
        }

    try:
        recon = json.loads(recon_row["reconciliation_json"])
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Malformed reconciliation_json for qbo_id={qbo_id!r}, tax_year={tax_year!r}: {exc}"
        ) from exc

    merged = apply_annotation_overrides_to_recon(recon, annotations_by_key)
    slots = merged.get("checklist_results") or []
    extras = merged.get("extra_or_unmatched_uploads") or []
    checklist_source = str(recon.get("checklist_source") or "").strip().lower()

    readiness_tier, blocker_count = evaluate_readiness(
        slots,
        extras,
        checklist_source=checklist_source,
    )

    total_slots = len(slots)
    matched_count = sum(1 for s in slots if s.get("effective_status") in ("Matched", "Ignore"))
    partial_count = sum(1 for s in slots if s.get("effective_status") == "Partial")
    missing_count = sum(
        1
        for s in slots
        if s.get("effective_status") in ("Missing", "Wrong_Tax_Year", "Encrypted_Unreadable")
    )
    extra_uploads_count = len(extras)
    completion_pct = round((matched_count / total_slots) * 100.0, 2) if total_slots > 0 else 100.0

    conn.execute(
        """
        UPDATE client_reconciliations
        SET readiness_tier = ?,
            blocker_count = ?,
            matched_count = ?,
            partial_count = ?,
            missing_count = ?,
            total_slots = ?,
            extra_uploads_count = ?,
            completion_pct = ?
        WHERE qbo_id = ? AND tax_year = ?
        """,
        (
            readiness_tier,
            blocker_count,
            matched_count,
            partial_count,
            missing_count,
            total_slots,
            extra_uploads_count,
            completion_pct,
            qbo_id,
            tax_year,
        ),
    )

    return readiness_tier, blocker_count


def seed_workflow_readiness_from_ai(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    ai_readiness_tier: str,
) -> str:
    """
    Seeds `client_workflow.readiness_status` from AI's initial assessment ONLY when
    no human readiness override has been recorded (`readiness_override_by IS NULL`).
    Never overwrites human-owned readiness on re-scans.
    """
    ensure_workflow_row(conn, qbo_id, tax_year)
    seeded_status = ai_tier_to_seed_status(ai_readiness_tier)
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE client_workflow
        SET readiness_status = ?,
            updated_at = ?
        WHERE qbo_id = ? AND tax_year = ?
          AND (readiness_override_by IS NULL OR readiness_override_by = '')
        """,
        (seeded_status, now, qbo_id, tax_year),
    )
    row = conn.execute(
        "SELECT readiness_status FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    return row["readiness_status"] if row else seeded_status


# =============================================================================
# SQLITE CONNECTION & CLEAN-SLATE SCHEMA MANAGER
# =============================================================================
SCHEMA_DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

-- 0. Authoritative Intake Gate: Clients with signed engagements per tax year
CREATE TABLE IF NOT EXISTS engaged_clients (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL CHECK (length(tax_year) = 4),
    client_name TEXT NOT NULL,
    sp_folder TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'adobe' CHECK (source_type IN ('adobe', 'manual')),
    source_engagement_id TEXT NOT NULL DEFAULT '',
    adobe_completed_at TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year)
);

-- 1. Daemon-owned: Cached PII-scrubbed file extractions + SharePoint immutable IDs
CREATE TABLE IF NOT EXISTS file_extractions (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    extraction_version TEXT NOT NULL DEFAULT 'v1',
    file_size INTEGER NOT NULL,
    mtime_ts REAL NOT NULL,
    sha256 TEXT NOT NULL,
    sp_unique_id TEXT,
    sp_drive_item_id TEXT,
    di_pages_billed INTEGER NOT NULL DEFAULT 0,
    di_cost_usd REAL NOT NULL DEFAULT 0.0,
    artifacts_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, rel_path),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_file_sha_global
ON file_extractions (tax_year, extraction_version, sha256);

-- 2. Daemon-owned: Latest AI reconciliation + mined nuggets + advisory readiness_tier
CREATE TABLE IF NOT EXISTS client_reconciliations (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    readiness_tier TEXT NOT NULL DEFAULT 'Blocked'
        CHECK (readiness_tier IN ('Blocked', 'Prep_Startable', 'Ready')),
    blocker_count INTEGER NOT NULL DEFAULT 0,
    matched_count INTEGER NOT NULL DEFAULT 0,
    partial_count INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0,
    total_slots INTEGER NOT NULL DEFAULT 0,
    extra_uploads_count INTEGER NOT NULL DEFAULT 0,
    completion_pct REAL NOT NULL DEFAULT 0.0,
    reconciliation_json TEXT NOT NULL,
    last_client_upload_at TEXT,
    last_openai_scan_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_reconciliations_tier
ON client_reconciliations (tax_year, readiness_tier);

-- 3. Shared bridge: Human-owned readiness status, queue flags, and archive lock
CREATE TABLE IF NOT EXISTS client_workflow (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    readiness_status TEXT NOT NULL DEFAULT 'Incomplete'
        CHECK (readiness_status IN ('Incomplete', 'Ready_For_Prep', 'In_Progress', 'Done')),
    readiness_override_by TEXT,
    readiness_override_at TEXT,
    lifecycle_stage TEXT NOT NULL DEFAULT 'Intake'
        CHECK (lifecycle_stage IN ('Intake', 'Ready_For_Prep', 'In_Prep', 'Review', 'Filed_Archived')),
    assigned_preparer TEXT,
    refresh_pending INTEGER NOT NULL DEFAULT 0 CHECK (refresh_pending IN (0, 1)),
    refresh_requested_by TEXT,
    refresh_requested_at TEXT,
    pa_event_pending INTEGER NOT NULL DEFAULT 0 CHECK (pa_event_pending IN (0, 1)),
    pa_last_event_at TEXT,
    last_error TEXT,
    archived_rel_path TEXT,
    archived_sp_unique_id TEXT,
    bu_archived_rel_path TEXT,
    bu_archived_sp_unique_id TEXT,
    client_log_url TEXT,
    archived_at TEXT,
    archived_by TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_workflow_queue
ON client_workflow (tax_year, refresh_pending, pa_event_pending, readiness_status);

-- 4. CGI-owned: TA disposition, optional doc_class override, TA note, BU inclusion, manual #
CREATE TABLE IF NOT EXISTS preparer_annotations (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    item_key TEXT NOT NULL,
    ta_disposition TEXT NOT NULL DEFAULT 'Review'
        CHECK (ta_disposition IN ('Review', 'Include', 'Exclude')),
    doc_class TEXT NULL
        CHECK (doc_class IS NULL OR doc_class IN ('A','AA','B','C','D','E','F','G','H','I','K')),
    ta_note TEXT NOT NULL DEFAULT '',
    bu_included INTEGER NOT NULL DEFAULT 0 CHECK (bu_included IN (0, 1)),
    manual_checklist_num INTEGER NULL CHECK (manual_checklist_num IS NULL OR manual_checklist_num > 0),
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, item_key),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

-- 5. CGI-owned: Declarative Backup Detail (BU) PDF slicing & annotation recipes
CREATE TABLE IF NOT EXISTS bu_recipes (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    item_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    doc_class TEXT NULL
        CHECK (doc_class IS NULL OR doc_class IN ('A','AA','B','C','D','E','F','G','H','I','K')),
    suggested_filename TEXT,
    source_sha256 TEXT NOT NULL DEFAULT '',
    source_sp_unique_id TEXT,
    is_included INTEGER NOT NULL DEFAULT 1 CHECK (is_included IN (0, 1)),
    bookmark_title TEXT NOT NULL DEFAULT '',
    recipe_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, item_key, rel_path),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bu_recipes_client
ON bu_recipes (qbo_id, tax_year, is_included);

CREATE INDEX IF NOT EXISTS idx_bu_recipes_doc_class
ON bu_recipes (qbo_id, tax_year, doc_class, is_included);

-- 5b. CGI-owned: Master BU Binder recipe (optional pin overrides + overall preparer note)
CREATE TABLE IF NOT EXISTS bu_binder_recipes (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    ordered_items_json TEXT NOT NULL DEFAULT '[]',
    binder_note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

-- 6. CGI-owned: Virtual display aliases keyed by SharePoint immutable listItemUniqueId
CREATE TABLE IF NOT EXISTS file_aliases (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    sp_unique_id TEXT NOT NULL,
    alias_mode TEXT NOT NULL DEFAULT 'auto_ai'
        CHECK (alias_mode IN ('auto_ai', 'manual', 'original')),
    display_name TEXT,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, sp_unique_id),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);
"""


def connect_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Opens a WAL-mode SQLite connection with 10s busy_timeout and initializes schema."""
    target = db_path or get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(SCHEMA_DDL)
    return conn


def upsert_engaged_client(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    client_name: str,
    sp_folder: str,
    source_engagement_id: str = "",
    adobe_completed_at: str = "",
    source_type: str = "adobe",
) -> bool:
    """
    Inserts or updates a signed engagement record in `engaged_clients` and guarantees
    a corresponding `client_workflow` row exists (defaulting to 'Incomplete').
    """
    if not qbo_id or not tax_year or not client_name or not sp_folder:
        raise ValueError(
            f"Cannot upsert engaged_client with missing required fields: "
            f"qbo_id={qbo_id!r}, tax_year={tax_year!r}, client_name={client_name!r}, sp_folder={sp_folder!r}"
        )
    if source_type not in VALID_SOURCE_TYPES:
        raise ValueError(
            f"Invalid source_type '{source_type}'. Expected one of {sorted(VALID_SOURCE_TYPES)}."
        )

    existing = conn.execute(
        "SELECT 1 FROM engaged_clients WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()

    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO engaged_clients
            (qbo_id, tax_year, client_name, sp_folder, source_type,
             source_engagement_id, adobe_completed_at, imported_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(qbo_id, tax_year) DO UPDATE SET
            client_name = excluded.client_name,
            sp_folder = excluded.sp_folder,
            source_engagement_id = CASE
                WHEN excluded.source_engagement_id <> '' THEN excluded.source_engagement_id
                ELSE engaged_clients.source_engagement_id
            END,
            adobe_completed_at = CASE
                WHEN excluded.adobe_completed_at <> '' AND excluded.adobe_completed_at <> 'manual_cli_override'
                THEN excluded.adobe_completed_at
                ELSE engaged_clients.adobe_completed_at
            END,
            updated_at = excluded.updated_at
        """,
        (
            qbo_id,
            tax_year,
            client_name,
            sp_folder,
            source_type,
            source_engagement_id,
            adobe_completed_at,
            now,
            now,
        ),
    )
    ensure_workflow_row(conn, qbo_id, tax_year)
    return existing is None


def get_engaged_client(
    conn: sqlite3.Connection, qbo_id: str, tax_year: str
) -> Optional[sqlite3.Row]:
    """Fetches the authoritative engaged_clients row for (qbo_id, tax_year), or None."""
    return conn.execute(
        """
        SELECT qbo_id, tax_year, client_name, sp_folder, source_type,
               source_engagement_id, adobe_completed_at, imported_at, updated_at
        FROM engaged_clients
        WHERE qbo_id = ? AND tax_year = ?
        """,
        (qbo_id, tax_year),
    ).fetchone()


def ensure_workflow_row(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> None:
    """Idempotently creates a default client_workflow row starting at Incomplete."""
    now = utc_now_iso()
    conn.execute(
        """
        INSERT OR IGNORE INTO client_workflow
            (qbo_id, tax_year, readiness_status, lifecycle_stage, updated_at)
        VALUES (?, ?, 'Incomplete', 'Intake', ?)
        """,
        (qbo_id, tax_year, now),
    )


def update_client_log_url(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    client_log_url: Optional[str],
) -> None:
    """Persists `client_workflow.client_log_url` after a successful Graph lookup."""
    if client_log_url is None:
        return
    stripped = client_log_url.strip()
    if not stripped:
        clean_url: Optional[str] = None
    else:
        clean_url = normalize_http_url(stripped)
        if not clean_url:
            raise ValueError(f"Invalid client_log_url: {client_log_url!r}")

    now = utc_now_iso()
    ensure_workflow_row(conn, qbo_id, tax_year)
    conn.execute(
        """
        UPDATE client_workflow
        SET client_log_url = ?, updated_at = ?
        WHERE qbo_id = ? AND tax_year = ?
          AND COALESCE(client_log_url, '') <> COALESCE(?, '')
        """,
        (clean_url, now, qbo_id, tax_year, clean_url),
    )


def normalize_sp_unique_id(sp_unique_id: Optional[str]) -> str:
    """Normalizes a SharePoint listItemUniqueId GUID (stripped, no braces)."""
    return (sp_unique_id or "").strip().strip("{}")


def get_file_aliases_map(
    conn: sqlite3.Connection, qbo_id: str, tax_year: str
) -> Dict[str, Dict[str, Optional[str]]]:
    """Returns {normalized_sp_unique_id: {'alias_mode': mode, 'display_name': name_or_none}}."""
    rows = conn.execute(
        """
        SELECT sp_unique_id, alias_mode, display_name
        FROM file_aliases
        WHERE qbo_id = ? AND tax_year = ?
        """,
        (qbo_id, tax_year),
    ).fetchall()
    result: Dict[str, Dict[str, Optional[str]]] = {}
    for r in rows:
        uid = normalize_sp_unique_id(r["sp_unique_id"])
        if not uid:
            continue
        raw_mode = (r["alias_mode"] or "auto_ai").strip()
        mode = raw_mode if raw_mode in VALID_ALIAS_MODES else "auto_ai"
        name = (r["display_name"] or "").strip() or None if mode == "manual" else None
        result[uid] = {"alias_mode": mode, "display_name": name}
    return result


def set_file_alias(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    sp_unique_id: str,
    alias_mode: str,
    updated_by: str,
    display_name: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """Persists explicit alias_mode ('auto_ai' | 'manual' | 'original') for a SharePoint file."""
    clean_uid = normalize_sp_unique_id(sp_unique_id)
    if not clean_uid:
        raise ValueError("sp_unique_id is required for file alias.")

    mode = (alias_mode or "auto_ai").strip()
    if mode not in VALID_ALIAS_MODES:
        raise ValueError(
            f"Invalid alias_mode '{mode}'. Expected one of {sorted(VALID_ALIAS_MODES)}."
        )

    clean_name: Optional[str] = None
    if mode == "manual":
        clean_name = (display_name or "").strip()
        if not clean_name:
            raise ValueError("display_name is required when alias_mode is 'manual'.")
        if "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
            raise ValueError("display_name must be a valid filename without path separators.")

    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO file_aliases
            (qbo_id, tax_year, sp_unique_id, alias_mode, display_name, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(qbo_id, tax_year, sp_unique_id) DO UPDATE SET
            alias_mode = excluded.alias_mode,
            display_name = excluded.display_name,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (qbo_id, tax_year, clean_uid, mode, clean_name, updated_by, now),
    )
    return {"alias_mode": mode, "display_name": clean_name}


# =============================================================================
# CGI REQUEST / RESPONSE HELPERS
# =============================================================================
def send_json(payload: Dict[str, Any], status_code: int = 200) -> None:
    """Writes a standard Apache CGI JSON response and exits cleanly."""
    status_messages = {
        200: "200 OK",
        202: "202 Accepted",
        400: "400 Bad Request",
        401: "401 Unauthorized",
        403: "403 Forbidden",
        404: "404 Not Found",
        405: "405 Method Not Allowed",
        409: "409 Conflict",
        500: "500 Internal Server Error",
    }
    status_line = status_messages.get(status_code, f"{status_code} OK")
    body = json.dumps(payload, ensure_ascii=False)
    sys.stdout.write(f"Status: {status_line}\r\n")
    sys.stdout.write("Content-Type: application/json; charset=utf-8\r\n")
    sys.stdout.write("Cache-Control: no-store\r\n\r\n")
    sys.stdout.write(body)
    sys.stdout.flush()


def send_error(message: str, status_code: int = 400) -> None:
    send_json({"ok": False, "error": message}, status_code=status_code)


def read_cgi_json_body() -> dict:
    """Reads and parses a JSON request body from Apache CGI stdin."""
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    if method != "POST":
        raise PermissionError(f"Expected POST, got {method}")
    try:
        content_length = int(os.environ.get("CONTENT_LENGTH") or "0")
    except ValueError:
        content_length = 0
    if content_length <= 0:
        return {}
    raw = sys.stdin.read(content_length)
    return json.loads(raw)


def get_cgi_query_params() -> Dict[str, str]:
    qs = os.environ.get("QUERY_STRING", "")
    parsed = urllib.parse.parse_qs(qs, keep_blank_values=False)
    return {k: v[0] for k, v in parsed.items() if v}


def sanitize_actor(raw_actor: Optional[str]) -> str:
    """Sanitizes preparer initials/name supplied from browser localStorage."""
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]", "", (raw_actor or "")).strip()
    return cleaned[:32]