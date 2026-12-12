#!/usr/bin/env python3
"""
Shared core module for Tax Workpaper Portal (internal prefix: uber_).
Imported by the engagement importer (uber_ingest_engagements.py),
the background mining daemon (uber_miner.py), and Apache CGI endpoints (uberapp_*.py).

Provides:
  - Thread/process-safe SQLite connection manager (WAL mode + busy_timeout + FK enforcement)
  - Clean-slate DDL initializer rooted on `engaged_clients` (including `bu_recipes`)
  - Fail-fast QBO -> SharePoint folder mapping loader
  - Microsoft Graph batch resolver for immutable SharePoint listItemUniqueId URLs
  - Deterministic Readiness Tier calculator (Ready, Prep_Startable, Blocked)
  - Standardized CGI JSON & HTTP response helpers
"""

import uber_env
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

VALID_READINESS_TIERS = {
    "Blocked",
    "Prep_Startable",
    "Ready",
}

VALID_MANUAL_STATUSES = {
    "Matched",
    "Partial",
    "Missing",
    "Wrong_Tax_Year",
    "Encrypted_Unreadable",
    "Waived_NA",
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

PROMOTED_EXTRA_STATUS = "Matched"

ITEM_KEY_PATTERN = re.compile(r"^(?:slot:\d+|extra:.+)$")

# Form types considered Hard Blockers if Missing/Partial/Wrong_Tax_Year/Encrypted_Unreadable
HARD_BLOCKER_DOC_TYPES = {
    "w2",
    "w-2",
    "1099-r",
    "1099r",
    "1099-b",
    "1099b",
    "1099-nec",
    "1099nec",
    "1099-k",
    "1099k",
    "1099-g",
    "1099g",
    "ssa-1099",
    "ssa1099",
    "k-1",
    "k1",
    "schedule k-1",
    "schedulec",
    "schedulee",
}


def is_valid_item_key(item_key: Optional[str]) -> bool:
    """Validates canonical item keys ('slot:<index>' or 'extra:<rel_path>[#p<page>]')."""
    return bool(item_key and ITEM_KEY_PATTERN.match(item_key.strip()))


def build_extra_item_key(file_path: str, page: Optional[int] = None) -> str:
    """Canonical `preparer_annotations.item_key` builder for extra/promoted uploads."""
    if isinstance(page, int) and not isinstance(page, bool) and page > 0:
        return f"extra:{file_path}#p{page}"
    return f"extra:{file_path}"


def normalize_extra_page(raw_page: Any) -> Optional[int]:
    """Normalizes a positive integer page number from extra/matched file metadata."""
    if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page > 0:
        return raw_page
    return None


def resolve_slot_promotion_info(
    slot: Dict[str, Any],
    default_origin: str = "proconnect",
) -> Tuple[str, Optional[str], Optional[int]]:
    """
    Returns `(origin, promoted_from_path, promoted_page)` for a reconciliation slot.
    """
    origin = str(slot.get("origin") or default_origin).strip() or default_origin
    matched_raw = slot.get("matched_files") or []
    first_matched = matched_raw[0] if matched_raw and isinstance(matched_raw[0], dict) else None

    promoted_path = slot.get("promoted_from_path")
    if not promoted_path and origin.lower() == "auto_promoted" and first_matched:
        promoted_path = first_matched.get("rel_path")

    promoted_page = normalize_extra_page(first_matched.get("page")) if (
        origin.lower() == "auto_promoted" and first_matched
    ) else None

    return origin, (str(promoted_path) if promoted_path else None), promoted_page


def format_slot_checklist_label(slot: Dict[str, Any], fallback: str = "") -> str:
    """Formats a slot's document type + description into a consistent BU banner label."""
    doc_type = str(slot.get("expected_doc_type") or "").strip().upper()
    ctext = str(slot.get("checklist_text") or slot.get("text") or "").strip()
    if doc_type and ctext:
        return f"{doc_type}: {ctext}"
    return ctext or doc_type or fallback


def _normalize_nuggets(raw_nuggets: Any) -> List[Any]:
    return raw_nuggets if isinstance(raw_nuggets, list) else []


def build_item_context_map(
    source: Optional[Dict[str, Any]],
    include_path_fallbacks: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """
    Canonical builder mapping `item_key` ('slot:<idx>' or 'extra:<rel_path>[#p<page>]')
    to `{"checklist_label": ..., "mined_nuggets": ...}` from either a parsed
    `reconciliation_json` dict or a merged client payload.

    When `include_path_fallbacks` is True, also registers non-clobbering
    `extra:<rel_path>` fallback keys and promoted-upload keys for archive/binder use.
    """
    ctx_map: Dict[str, Dict[str, Any]] = {}
    if not isinstance(source, dict):
        return ctx_map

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

        entry = {
            "checklist_label": format_slot_checklist_label(slot, fallback=f"Slot {idx + 1}"),
            "mined_nuggets": _normalize_nuggets(slot.get("mined_nuggets")),
        }
        ctx_map[f"slot:{idx}"] = entry

        if include_path_fallbacks:
            origin, promoted_path, promoted_page = resolve_slot_promotion_info(slot)
            if origin.lower() == "auto_promoted" and promoted_path:
                ctx_map[build_extra_item_key(promoted_path, promoted_page)] = entry
                ctx_map.setdefault(f"extra:{promoted_path}", entry)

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
        entry = {
            "checklist_label": str(ex.get("detected_summary") or fp).strip(),
            "mined_nuggets": _normalize_nuggets(ex.get("mined_nuggets")),
        }
        ctx_map[build_extra_item_key(fp, pg)] = entry
        if include_path_fallbacks:
            ctx_map.setdefault(f"extra:{fp}", entry)

    return ctx_map


def build_item_context_map_from_recon(
    recon: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """
    Maps `item_key` ('slot:<idx>' or 'extra:<rel_path>[#p<page>]') to
    `{"checklist_label": ..., "mined_nuggets": ...}` from a parsed `reconciliation_json` dict.
    """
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
def build_durable_sp_url(
    sp_unique_id: Optional[str],
    page: Optional[int] = None,
    sp_site_url: Optional[str] = None,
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
    url = f"{site}/_layouts/15/WopiFrame.aspx?sourcedoc=%7B{clean_guid}%7D&action=interactivepreview"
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
        graph_token: Optional[str] = None,
    ):
        self.drive_id = (drive_id or os.environ.get("SP_DRIVE_ID") or "").strip()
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
        (e.g. 'Holland, Corey & Diane - SHARED/2026') and returns:
            { filename_lower: (listItemUniqueId, drive_item_id) }
        Handles pagination cleanly. Returns {} if folder does not exist or not configured.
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


# =============================================================================
# DETERMINISTIC READINESS TIER EVALUATOR
# =============================================================================
def evaluate_readiness(
    checklist_results: List[dict],
    extra_uploads: Optional[List[dict]],
    checklist_source: str,
) -> Tuple[str, int]:
    """
    Evaluates checklist_results to determine whether a TA preparer can begin work:
      - 'Ready':          0 unresolved slots (all Matched or Waived_NA)
      - 'Prep_Startable': All Hard Blockers resolved, >= 1 slot matched (or relevant
                          supporting upload present for synthetic checklists), only
                          Soft Deductions / synthetic baseline items open
      - 'Blocked':        >= 1 unresolved Hard Blocker (W-2, 1099-R/B/NEC/K/G, SSA-1099, K-1,
                          Schedule C/E, or any Partial preliminary statement), OR 0 slots matched
    Returns (readiness_tier, blocker_count).
    """
    normalized_source = (checklist_source or "").strip().lower()
    if normalized_source not in VALID_CHECKLIST_SOURCES:
        raise ValueError(
            f"Invalid checklist_source {checklist_source!r}. "
            f"Expected one of {sorted(VALID_CHECKLIST_SOURCES)}."
        )

    is_synthetic = normalized_source == "synthetic"
    relevant_uploads = [
        ex for ex in (extra_uploads or [])
        if (ex.get("effective_bucket") or ex.get("preparer_bucket"))
        in ("Tax_Supporting", "Medical_Itemized")
    ]

    if not checklist_results:
        if relevant_uploads:
            return "Prep_Startable", 0
        return "Blocked", 0

    matched_or_waived = 0
    hard_blockers = 0
    soft_open = 0

    for slot in checklist_results:
        status = slot.get("effective_status") or slot.get("status") or "Missing"
        if status in ("Matched", "Waived_NA"):
            matched_or_waived += 1
            continue

        origin = (slot.get("origin") or "").strip().lower()
        doc_type = (slot.get("expected_doc_type") or "other").strip().lower()
        ai_severity = (slot.get("blocker_severity") or "").strip()

        if status == "Partial":
            is_hard = True
        elif is_synthetic or origin == "auto_promoted":
            is_hard = False
        else:
            is_hard = (
                ai_severity == "Hard_Blocker"
                or doc_type in HARD_BLOCKER_DOC_TYPES
            )

        if is_hard:
            hard_blockers += 1
        else:
            soft_open += 1

    if hard_blockers > 0:
        return "Blocked", hard_blockers

    if matched_or_waived == 0:
        if is_synthetic and relevant_uploads:
            return "Prep_Startable", 0
        return "Blocked", 0

    if soft_open > 0:
        return "Prep_Startable", 0
    return "Ready", 0


def recompute_effective_reconciliation_stats(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
) -> Optional[Tuple[str, int]]:
    """
    Recomputes effective readiness and slot tallies for an already-scanned client by
    merging stored `reconciliation_json` with any `preparer_annotations` overrides
    or promoted extra uploads, and persists the updated summary columns back to
    `client_reconciliations`.

    Returns `(readiness_tier, blocker_count)` if a reconciliation row exists, else `None`.
    """
    recon_row = conn.execute(
        "SELECT reconciliation_json FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    if not recon_row or not recon_row["reconciliation_json"]:
        return None

    ann_rows = conn.execute(
        """
        SELECT item_key, manual_status
        FROM preparer_annotations
        WHERE qbo_id = ? AND tax_year = ? AND manual_status IS NOT NULL
        """,
        (qbo_id, tax_year),
    ).fetchall()

    slot_overrides: Dict[int, str] = {}
    extra_overrides: Dict[str, str] = {}
    promoted_extras = set()
    for a in ann_rows:
        key = a["item_key"] or ""
        ms = a["manual_status"]
        if key.startswith("slot:"):
            try:
                slot_overrides[int(key.split(":", 1)[1])] = ms
            except (ValueError, IndexError):
                continue
        elif key.startswith("extra:"):
            extra_suffix = key.split(":", 1)[1]
            extra_overrides[extra_suffix] = ms
            if ms == PROMOTED_EXTRA_STATUS:
                promoted_extras.add(extra_suffix)

    try:
        recon = json.loads(recon_row["reconciliation_json"])
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Malformed reconciliation_json for qbo_id={qbo_id!r}, tax_year={tax_year!r}: {exc}"
        ) from exc
    checklist_source = str(recon.get("checklist_source") or "proconnect").strip().lower()
    slots = [dict(s) for s in (recon.get("checklist_results") or [])]

    for s in slots:
        idx = int(s["slot_index"])
        origin, promoted_path, promoted_page = resolve_slot_promotion_info(s)
        if origin.lower() == "auto_promoted" and promoted_path:
            promoted_suffix = build_extra_item_key(promoted_path, promoted_page).split(":", 1)[1]
            override_status = extra_overrides.get(promoted_suffix) or extra_overrides.get(promoted_path)
        else:
            override_status = slot_overrides.get(idx)
        s["effective_status"] = override_status or s.get("status") or "Missing"

    remaining_extras = []
    for ex in recon.get("extra_or_unmatched_uploads") or []:
        fp = ex.get("file_path") or ""
        ex_page = normalize_extra_page(ex.get("page"))
        ex_suffix = build_extra_item_key(fp, ex_page).split(":", 1)[1]
        if ex_suffix in promoted_extras or (ex_page is None and fp in promoted_extras):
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

    readiness_tier, blocker_count = evaluate_readiness(
        slots,
        remaining_extras,
        checklist_source=checklist_source,
    )

    total_slots = len(slots)
    matched_count = sum(
        1 for s in slots if s["effective_status"] in ("Matched", "Waived_NA")
    )
    partial_count = sum(1 for s in slots if s["effective_status"] == "Partial")
    missing_count = sum(
        1
        for s in slots
        if s["effective_status"] in ("Missing", "Wrong_Tax_Year", "Encrypted_Unreadable")
    )
    extra_uploads_count = len(remaining_extras)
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
    extraction_version TEXT NOT NULL DEFAULT 'v2',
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

-- 2. Daemon-owned: Latest AI reconciliation + mined nuggets + readiness tier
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
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_reconciliations_tier
ON client_reconciliations (tax_year, readiness_tier);

-- 3. Shared bridge: Human workflow state, queue flags, and Phase 3 archive lock
CREATE TABLE IF NOT EXISTS client_workflow (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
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
    archived_at TEXT,
    archived_by TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_workflow_queue
ON client_workflow (tax_year, refresh_pending, pa_event_pending, lifecycle_stage);

-- 4. CGI-owned: Preparer verification checkmarks, overrides, and notes
--    item_key format: 'slot:<slot_index>' or 'extra:<file_path>[#p<page>]'
CREATE TABLE IF NOT EXISTS preparer_annotations (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    item_key TEXT NOT NULL,
    is_verified INTEGER NOT NULL DEFAULT 0 CHECK (is_verified IN (0, 1)),
    manual_status TEXT
        CHECK (manual_status IS NULL OR manual_status IN (
            'Matched', 'Partial', 'Missing', 'Wrong_Tax_Year', 'Encrypted_Unreadable', 'Waived_NA'
        )),
    preparer_note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, item_key),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

-- 5. CGI-owned: Declarative Backup Detail (BU) PDF slicing & annotation recipes
--    Keyed by (qbo_id, tax_year, item_key, rel_path) so multi-file checklist slots
--    and multi-slot consolidated 1099 PDFs each maintain independent extraction recipes.
CREATE TABLE IF NOT EXISTS bu_recipes (
    qbo_id TEXT NOT NULL,
    tax_year TEXT NOT NULL,
    item_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    source_sha256 TEXT NOT NULL DEFAULT '',
    source_sp_unique_id TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_included INTEGER NOT NULL DEFAULT 1 CHECK (is_included IN (0, 1)),
    bookmark_title TEXT NOT NULL DEFAULT '',
    recipe_json TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (qbo_id, tax_year, item_key, rel_path),
    FOREIGN KEY (qbo_id, tax_year) REFERENCES engaged_clients(qbo_id, tax_year) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bu_recipes_client
ON bu_recipes (qbo_id, tax_year, is_included, sort_order);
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
    a corresponding `client_workflow` row exists.
    Returns True if newly inserted, False if an existing (qbo_id, tax_year) row was updated.
    """
    if not qbo_id or not tax_year or not client_name or not sp_folder:
        raise ValueError(
            f"Cannot upsert engaged_client with missing required fields: "
            f"qbo_id={qbo_id!r}, tax_year={tax_year!r}, client_name={client_name!r}, sp_folder={sp_folder!r}"
        )
    if source_type not in VALID_SOURCE_TYPES:
        raise ValueError(f"Invalid source_type '{source_type}'. Expected one of {sorted(VALID_SOURCE_TYPES)}.")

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
    """Idempotently creates a default client_workflow row for an engaged client."""
    now = utc_now_iso()
    conn.execute(
        """
        INSERT OR IGNORE INTO client_workflow (qbo_id, tax_year, lifecycle_stage, updated_at)
        VALUES (?, ?, 'Intake', ?)
        """,
        (qbo_id, tax_year, now),
    )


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