#!/usr/bin/env python3
"""
Incremental / Differential Tax Document Mining & Checklist Reconciliation Daemon.

Modes of Operation:
  1. Queue Mode (default for 30-min cron):
       ./uber_miner.py
       - Always processes engaged clients with `refresh_pending = 1` in `client_workflow`.
       - Pass `--drain-pa` during scheduled daily/peak sweeps to also process
         engaged clients with `pa_event_pending = 1` (from Power Automate webhooks).
       - Pass `--bootstrap-all` to scan all imported `engaged_clients` not yet in
         `client_reconciliations`.
  2. Explicit Client Mode (manual CLI runs):
       ./uber_miner.py 15 63 261
       ./uber_miner.py --force-llm 15
       ./uber_miner.py --force-extract 15

Skips any client whose `client_workflow.lifecycle_stage == 'Filed_Archived'` to preserve
the locked Phase 3 historical workpaper artifact.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import email
from email import policy
import hashlib
import html
from html.parser import HTMLParser
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set, Tuple

import docx
import extract_msg
import openpyxl
import pymupdf
import xlrd
from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.core.credentials import AzureKeyCredential
from openai import OpenAI, LengthFinishReasonError, RateLimitError
from pydantic import BaseModel, Field

from uber_core import (
    GraphSharePointResolver,
    connect_db,
    ensure_workflow_row,
    evaluate_readiness,
    get_default_tax_year,
    get_engaged_client,
    recompute_effective_reconciliation_stats,
    utc_now_iso,
)

try:
    from uber_core import HARD_BLOCKER_DOC_TYPES
except ImportError:
    HARD_BLOCKER_DOC_TYPES = {
        "W2", "W-2", "1099-R", "1099-B", "1099-NEC", "1099-MISC",
        "1099-K", "1099-G", "1099-INT", "1099-DIV", "SSA-1099", "K-1",
    }

try:
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:
    HEIF_SUPPORTED = False

warnings.filterwarnings("ignore")
pymupdf.TOOLS.mupdf_display_errors(False)

# =============================================================================
# CONSTANTS & FILTERS
# =============================================================================
EXTRACTION_VERSION = "v3"
PROMPT_VERSION = "v3"
MAX_WORKERS = 5
MAX_FOLDER_SNIPPET_CHARS = 75_000
MIN_NATIVE_PDF_CHARS = 150
MIN_PER_PAGE_TEXT_CHARS = 40
MAX_DI_PAYLOAD_BYTES = 45_000_000
MAX_RAW_IMAGE_BYTES = 4_000_000
OPENAI_MAX_COMPLETION_TOKENS = 7000
OPENAI_MAX_RETRIES = 5

IMAGE_EXTS = {".jpg", ".jpeg", ".jfif", ".png", ".tif", ".tiff", ".heic", ".bmp"}
PDF_EXTS = {".pdf"}
SHEET_EXTS = {".xlsx", ".xls", ".csv"}
DOCX_EXTS = {".docx"}
HTML_EXTS = {".html", ".htm"}
TEXT_EXTS = {".txt"}
EMAIL_EXTS = {".msg", ".eml"}
SUPPORTED_EXTS = (
    IMAGE_EXTS | PDF_EXTS | SHEET_EXTS | DOCX_EXTS | HTML_EXTS | TEXT_EXTS | EMAIL_EXTS
)

FAST_SKIP_BINARY_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz",
    ".qbo", ".qbb", ".qbw", ".qbm", ".qbx", ".nd", ".tlg", ".dsn", ".iif",
    ".log", ".dmp", ".sds", ".pl9", ".db", ".ini",
    ".mp4", ".mov", ".avi", ".mkv", ".wmv", ".mp3", ".wav", ".m4a",
    ".exe", ".dmg", ".pkg", ".msi", ".app",
    ".lnk", ".reg", ".hpdata", ".url", ".gsheet", ".gdoc", ".gslides",
}
TAX_SOFTWARE_EXT_PATTERN = re.compile(r"^\.(?:tax|t)20\d{2}$", re.IGNORECASE)

ARCHIVAL_WORKPAPER_PATTERN = re.compile(r"^_TA_Workpaper_Summary_20\d{2}\.html$", re.IGNORECASE)

# Lean, high-confidence firm artifact filters (avoids false positives on client files)
INTERNAL_AGREEMENT_PATTERN = re.compile(
    r"(?:\b(?:tarrant|tarant)\b.*\b(?:agreement|engag?ement)\b"
    r"|\b(?:ta|tax(?:\s+services?)?)\s+(?:agreement|engag?ement)\b"
    r"|\bengagement\s+letter\b"
    r"|^signed\s+ta\b"
    r"|\b7216\s+consent\b)",
    re.IGNORECASE,
)

PREPARED_RETURN_FILENAME_PATTERN = re.compile(
    r"(?:\b(?:20\d{2}\s+)?(?:federal|state|us|[a-z]{2})?\s*(?:tax|atx)\s+returns?\b"
    r"|\bamended\s+returns?\b"
    r"|\bform\s+1040(?:\s*(?:sr|nr|x))?\b(?!\s*(?:es|v)\b)"
    r"|\b(?:tax|return|8879|e\s*file)\s+e\s*signatures?\b"
    r"|^(?:us|federal|[a-z]{2})\s+signature\s+form\s+for\b"
    r"|^complete\s+return\s+for\b"
    r"|\be\s*file\s+(?:authorization|signature|form)\b)",
    re.IGNORECASE,
)

FORM_8879_PATTERN = re.compile(r"\b(?:form\s*)?8879\b", re.IGNORECASE)
TAX_SOURCE_FORM_GUARD_PATTERN = re.compile(
    r"\b(?:1099|1098|w\s*2|consolidated|brokerage)\b",
    re.IGNORECASE,
)
K1_GUARD_PATTERN = re.compile(r"\bk\s*1\b", re.IGNORECASE)

PRUNE_DIR_PREFIXES = (
    "previous year",
    "z - previous year",
    "prior year",
    "final return",
    "tax return",
    "agreements & invoices",
    "agreements and invoices",
    "_organized",
    ".",
)

YEAR_TOKEN_PATTERN = re.compile(r"\b(20\d{2})\b")
STANDALONE_YEAR_DIR_PATTERN = re.compile(
    r"^(?:20\d{2}|ty\s*20\d{2}|tax\s+year\s+20\d{2})$",
    re.IGNORECASE,
)
BOILERPLATE_CHECKLIST_PHRASE = "need to share something else not listed"

SSN_PATTERN = re.compile(r"\b\d{3}[\s-]?\d{2}[\s-]?\d{4}\b")
EIN_PATTERN = re.compile(r"\b\d{2}-\d{7}\b")
ACCOUNT_NUMBER_PATTERN = re.compile(r"\b\d{10,}\b")
LABELED_SHORT_ACCT_SCRUB_PATTERN = re.compile(
    r"(?i)\b((?:account|acct|loan|policy|routing)\s*(?:number|no\.?|#)?[:\s-]*)\d{2,5}(\d{4})\b"
)
DASHED_ACCT_SCRUB_PATTERN = re.compile(r"\b\d{3,4}-(\d{4,6})\b")

IRS_INSTRUCTIONS_BLOCK_PATTERN = re.compile(
    r"(?:Instructions\s+for\s+(?:Recipient|Payer|Borrower|Payee|Employee|Participant|Filer)|"
    r"Notice\s+to\s+Employee|Safe,\s*accurate,\s*FAST!\s*Use(?:\s+IRS\s+e-file)?)\b.*?"
    r"(?=(?:\[Page\s+\d+\]|Box\s+1[a-z]?\b|Account\s+number\b|OMB\s+No\.|"
    r"Form\s+(?:W-2|\d{3,4}(?:-[A-Z]+)?)|Copy\s+[A-Z0-9]|PAYER'S\s+TIN|RECIPIENT'S\s+TIN|"
    r"Employer's\s+(?:name|identification)|Department\s+of\s+the\s+Treasury|"
    r"Do\s+Not\s+Cut\s+or\s+Separate|c\s+Employer|$))",
    re.IGNORECASE | re.DOTALL,
)

TAX_FORM_PAGE_PATTERN = re.compile(
    r"\b(?:FORM\s+(?:1099|W-2|1098|5498|W-2G|1095|8889|1042-S)|"
    r"1099-(?:INT|DIV|B|R|NEC|MISC|G|Q|SA|OID|K|C|S)|"
    r"SCHEDULE\s+K-1|WAGE\s+AND\s+TAX\s+STATEMENT|"
    r"MORTGAGE\s+INTEREST\s+STATEMENT|TUITION\s+STATEMENT|"
    r"DISTRIBUTIONS\s+FROM\s+PENSIONS|PAYER'S\s+TIN|RECIPIENT'S\s+TIN)\b",
    re.IGNORECASE,
)

DISTINCT_FORM_HEADER_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("1099-DIV", re.compile(r"\b1099-?DIV\b", re.IGNORECASE)),
    ("1099-INT", re.compile(r"\b1099-?INT\b", re.IGNORECASE)),
    ("1099-R", re.compile(r"\b1099-?R\b", re.IGNORECASE)),
    ("1099-OID", re.compile(r"\b1099-?OID\b", re.IGNORECASE)),
    ("1099-MISC", re.compile(r"\b1099-?MISC\b", re.IGNORECASE)),
    ("1099-NEC", re.compile(r"\b1099-?NEC\b", re.IGNORECASE)),
    ("1099-B", re.compile(r"\b1099-?B\b|PROCEEDS\s+FROM\s+BROKER", re.IGNORECASE)),
    ("SUPPLEMENTAL", re.compile(r"\bSUPPLEMENTAL\s+(?:TAX\s+)?INFORMATION\b", re.IGNORECASE)),
]

SHEET_TOTAL_KEYWORDS = (
    "total",
    "net income",
    "net profit",
    "net loss",
    "gross",
    "schedule c",
    "schedule e",
    "taxable",
    "withheld",
    "summary",
)

AUTO_PROMOTE_FORM_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("W2", re.compile(r"\b(?:form\s*)?w-?2\b", re.IGNORECASE)),
    ("SSA-1099", re.compile(r"\bssa-?1099\b", re.IGNORECASE)),
    ("1099-INT", re.compile(r"\b1099-?int\b", re.IGNORECASE)),
    ("1099-DIV", re.compile(r"\b1099-?div\b", re.IGNORECASE)),
    ("1099-B", re.compile(r"\b1099-?b\b|consolidated\s+1099\b", re.IGNORECASE)),
    ("1099-R", re.compile(r"\b1099-?r\b", re.IGNORECASE)),
    ("1099-NEC", re.compile(r"\b1099-?nec\b", re.IGNORECASE)),
    ("1099-MISC", re.compile(r"\b1099-?misc\b", re.IGNORECASE)),
    ("1099-K", re.compile(r"\b1099-?k\b", re.IGNORECASE)),
    ("1099-G", re.compile(r"\b1099-?g\b", re.IGNORECASE)),
    ("1099-SA", re.compile(r"\b1099-?sa\b", re.IGNORECASE)),
    ("1099-Q", re.compile(r"\b1099-?q\b", re.IGNORECASE)),
    ("K-1", re.compile(r"\b(?:schedule\s*)?k-?1\b", re.IGNORECASE)),
    ("1098-E", re.compile(r"\b1098-?e\b", re.IGNORECASE)),
    ("1098-T", re.compile(r"\b1098-?t\b", re.IGNORECASE)),
    ("1098", re.compile(r"\b(?:form\s*)?1098\b", re.IGNORECASE)),
    ("1095-A", re.compile(r"\b1095-?a\b", re.IGNORECASE)),
]

DI_READ_COST_PER_PAGE = 0.0015


# =============================================================================
# PYDANTIC SCHEMAS FOR AZURE OPENAI STRUCTURED OUTPUTS (PHASE 1 + PHASE 2)
# =============================================================================
class MinedNugget(BaseModel):
    label: str = Field(
        description="Standardized field label (e.g., 'Payer', 'Recipient', 'Wages', 'Interest', 'Ord Dividends', 'Qual Dividends', 'Gross Dist', 'Taxable Amt', 'Mortgage Int', 'Fed Withheld', 'State Withheld', 'Net Income', 'Account', 'Code')"
    )
    value: str = Field(
        description="Extracted non-PII value (e.g., '$20,000.00', 'Fidelity', 'Taxpayer', '***1403', 'Code 7')"
    )


class MatchedFileRef(BaseModel):
    file_index: int = Field(description="Zero-based file_index from UPLOADED ARTIFACTS")
    page: Optional[int] = Field(
        None,
        description="1-based page number inside a multi-page packet; null if single-page or spreadsheet",
    )


class ChecklistSlotResult(BaseModel):
    slot_index: int = Field(description="Zero-based index of the checklist item")
    status: Literal[
        "Matched",
        "Partial",
        "Missing",
        "Wrong_Tax_Year",
        "Encrypted_Unreadable",
    ]
    blocker_severity: Literal["Hard_Blocker", "Soft_Deduction"] = Field(
        description="Hard_Blocker for income/wage/retirement/K-1/Schedule C/E or preliminary packets; Soft_Deduction for 1098, charity, 1095-A, etc."
    )
    matched_files: List[MatchedFileRef] = Field(
        default=[],
        description="One or more uploaded files/pages that satisfy this checklist slot; empty if Missing",
    )
    superseded_file_indices: List[int] = Field(
        default=[],
        description="Zero-based file_index values of genuinely outdated, preliminary, or superseded copies replaced by a newer version",
    )
    suggested_filename: Optional[str] = Field(
        None,
        description="Standardized filename (YYYY_FormType_Issuer.ext) if matched or partial",
    )
    mined_nuggets: List[MinedNugget] = Field(
        default=[],
        description="Up to 6 high-value tax prep facts/amounts extracted from the matched document(s)",
    )
    notes: str = Field(
        description="Concise 1-sentence factual note grounded in the document text (never cite file_index)"
    )


class ExtraUploadItem(BaseModel):
    file_index: int = Field(description="Zero-based file_index from UPLOADED ARTIFACTS")
    file_path: str = Field(description="Exact file_path from UPLOADED ARTIFACTS")
    page: Optional[int] = Field(
        None,
        description="1-based page number if this entry represents a specific unmatched page inside a multi-form PDF; otherwise null",
    )
    preparer_bucket: Literal["Tax_Supporting", "Medical_Itemized", "Ignore_Admin"] = Field(
        description="Tax_Supporting for property taxes, 529, est. tax payments, 1099-LTC, settlement sheets; Medical_Itemized for medical/pharmacy/COBRA; Ignore_Admin for logs, unsigned POAs, prior returns"
    )
    detected_summary: str = Field(
        description="Short plain-English description (<10 words; never output 'tax.us.*' or 'other')"
    )
    suggested_filename: str = Field(
        description="Recommended standardized filename keeping original extension"
    )
    mined_nuggets: List[MinedNugget] = Field(
        default=[],
        description="Up to 4 key amounts/dates if Tax_Supporting or Medical_Itemized; empty if Ignore_Admin",
    )
    flag: Optional[
        Literal[
            "Preliminary",
            "Duplicate",
            "Wrong_Tax_Year",
            "Current_Year_Return_Draft",
            "Encrypted_Locked",
            "Prior_Return_Copy",
            "Unextracted_Zip",
            "Unsupported_Format",
        ]
    ] = None


class ClientReconciliationResult(BaseModel):
    checklist_results: List[ChecklistSlotResult]
    extra_or_unmatched_uploads: List[ExtraUploadItem] = Field(
        default=[],
        description="Every uploaded file_index (or unmatched page of a multi-form PDF) not used in checklist_results, in ascending file_index order",
    )
    executive_summary: str = Field(
        description="2-sentence overview of key missing or problematic items"
    )


# =============================================================================
# SQLITE STATE CACHE WRAPPER (DELEGATES CONNECTION TO uber_core)
# =============================================================================
class MinerStateStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.lock = threading.Lock()

    def get_cached_by_stat(
        self, qbo_id: str, tax_year: str, rel_path: str, file_size: int, mtime_ts: float
    ) -> Optional[Tuple[List[dict], int, float, Optional[str], Optional[str]]]:
        with self.lock:
            row = self.conn.execute(
                """
                SELECT artifacts_json, di_pages_billed, di_cost_usd, sp_unique_id, sp_drive_item_id
                FROM file_extractions
                WHERE qbo_id = ? AND tax_year = ? AND rel_path = ?
                  AND extraction_version = ?
                  AND file_size = ? AND ABS(mtime_ts - ?) < 2.0
                """,
                (qbo_id, tax_year, rel_path, EXTRACTION_VERSION, file_size, mtime_ts),
            ).fetchone()
        if row:
            pages = int(row["di_pages_billed"])
            cost = (
                float(row["di_cost_usd"])
                if row["di_cost_usd"] is not None
                else pages * DI_READ_COST_PER_PAGE
            )
            return (
                json.loads(row["artifacts_json"]),
                pages,
                cost,
                row["sp_unique_id"],
                row["sp_drive_item_id"],
            )
        return None

    def get_cached_by_sha(
        self, tax_year: str, sha256: str
    ) -> Optional[Tuple[List[dict], int, float]]:
        with self.lock:
            row = self.conn.execute(
                """
                SELECT artifacts_json, di_pages_billed, di_cost_usd
                FROM file_extractions
                WHERE tax_year = ? AND extraction_version = ? AND sha256 = ?
                LIMIT 1
                """,
                (tax_year, EXTRACTION_VERSION, sha256),
            ).fetchone()
        if row:
            pages = int(row["di_pages_billed"])
            cost = (
                float(row["di_cost_usd"])
                if row["di_cost_usd"] is not None
                else pages * DI_READ_COST_PER_PAGE
            )
            return json.loads(row["artifacts_json"]), pages, cost
        return None

    def update_sp_ids_only(
        self,
        qbo_id: str,
        tax_year: str,
        rel_path: str,
        sp_unique_id: Optional[str],
        sp_drive_item_id: Optional[str],
    ) -> None:
        if not sp_unique_id:
            return
        with self.lock, self.conn:
            self.conn.execute(
                """
                UPDATE file_extractions
                SET sp_unique_id = ?, sp_drive_item_id = ?
                WHERE qbo_id = ? AND tax_year = ? AND rel_path = ?
                """,
                (sp_unique_id, sp_drive_item_id, qbo_id, tax_year, rel_path),
            )

    def upsert_file_extraction(
        self,
        qbo_id: str,
        tax_year: str,
        rel_path: str,
        file_size: int,
        mtime_ts: float,
        sha256: str,
        sp_unique_id: Optional[str],
        sp_drive_item_id: Optional[str],
        di_pages_billed: int,
        di_cost_usd: float,
        artifacts: List[dict],
    ) -> None:
        now_iso = utc_now_iso()
        with self.lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO file_extractions
                    (qbo_id, tax_year, rel_path, extraction_version, file_size, mtime_ts,
                     sha256, sp_unique_id, sp_drive_item_id, di_pages_billed, di_cost_usd,
                     artifacts_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year, rel_path) DO UPDATE SET
                    extraction_version = excluded.extraction_version,
                    file_size = excluded.file_size,
                    mtime_ts = excluded.mtime_ts,
                    sha256 = excluded.sha256,
                    sp_unique_id = COALESCE(excluded.sp_unique_id, file_extractions.sp_unique_id),
                    sp_drive_item_id = COALESCE(excluded.sp_drive_item_id, file_extractions.sp_drive_item_id),
                    di_pages_billed = excluded.di_pages_billed,
                    di_cost_usd = excluded.di_cost_usd,
                    artifacts_json = excluded.artifacts_json,
                    updated_at = excluded.updated_at
                """,
                (
                    qbo_id,
                    tax_year,
                    rel_path,
                    EXTRACTION_VERSION,
                    file_size,
                    mtime_ts,
                    sha256,
                    sp_unique_id,
                    sp_drive_item_id,
                    di_pages_billed,
                    di_cost_usd,
                    json.dumps(artifacts),
                    now_iso,
                ),
            )

    def prune_deleted_files(self, qbo_id: str, tax_year: str, active_rel_paths: set) -> int:
        with self.lock, self.conn:
            if not active_rel_paths:
                cur = self.conn.execute(
                    "DELETE FROM file_extractions WHERE qbo_id = ? AND tax_year = ?",
                    (qbo_id, tax_year),
                )
                return cur.rowcount
            placeholders = ",".join("?" for _ in active_rel_paths)
            cur = self.conn.execute(
                f"DELETE FROM file_extractions WHERE qbo_id = ? AND tax_year = ? AND rel_path NOT IN ({placeholders})",
                (qbo_id, tax_year, *active_rel_paths),
            )
            return cur.rowcount

    def get_cached_reconciliation(
        self, qbo_id: str, tax_year: str, state_hash: str
    ) -> Optional[dict]:
        with self.lock:
            row = self.conn.execute(
                """
                SELECT reconciliation_json FROM client_reconciliations
                WHERE qbo_id = ? AND tax_year = ? AND state_hash = ?
                """,
                (qbo_id, tax_year, state_hash),
            ).fetchone()
        if row:
            return json.loads(row["reconciliation_json"])
        return None

    def upsert_reconciliation(
        self,
        qbo_id: str,
        tax_year: str,
        state_hash: str,
        recon_dict: dict,
        last_client_upload_at: Optional[str],
    ) -> str:
        now_iso = utc_now_iso()
        slots = recon_dict.get("checklist_results") or []
        extras = recon_dict.get("extra_or_unmatched_uploads") or []
        total_cnt = len(slots)
        matched_cnt = sum(1 for s in slots if s.get("status") == "Matched")
        partial_cnt = sum(1 for s in slots if s.get("status") == "Partial")
        missing_cnt = sum(
            1
            for s in slots
            if s.get("status") in ("Missing", "Wrong_Tax_Year", "Encrypted_Unreadable")
        )
        completion_pct = round((matched_cnt / total_cnt) * 100.0, 2) if total_cnt > 0 else 100.0
        readiness_tier, blocker_count = evaluate_readiness(
            slots, extras, checklist_source=recon_dict.get("checklist_source") or ""
        )

        with self.lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO client_reconciliations
                    (qbo_id, tax_year, state_hash,
                     readiness_tier, blocker_count, matched_count, partial_count,
                     missing_count, total_slots, extra_uploads_count, completion_pct,
                     reconciliation_json, last_client_upload_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year) DO UPDATE SET
                    state_hash = excluded.state_hash,
                    readiness_tier = excluded.readiness_tier,
                    blocker_count = excluded.blocker_count,
                    matched_count = excluded.matched_count,
                    partial_count = excluded.partial_count,
                    missing_count = excluded.missing_count,
                    total_slots = excluded.total_slots,
                    extra_uploads_count = excluded.extra_uploads_count,
                    completion_pct = excluded.completion_pct,
                    reconciliation_json = excluded.reconciliation_json,
                    last_client_upload_at = excluded.last_client_upload_at,
                    updated_at = excluded.updated_at
                """,
                (
                    qbo_id,
                    tax_year,
                    state_hash,
                    readiness_tier,
                    blocker_count,
                    matched_cnt,
                    partial_cnt,
                    missing_cnt,
                    total_cnt,
                    len(extras),
                    completion_pct,
                    json.dumps(recon_dict),
                    last_client_upload_at,
                    now_iso,
                ),
            )
            effective = recompute_effective_reconciliation_stats(self.conn, qbo_id, tax_year)
            if effective is not None:
                readiness_tier, blocker_count = effective
            ensure_workflow_row(self.conn, qbo_id, tax_year)
            # Auto-promote Intake -> Ready_For_Prep when readiness becomes Ready/Prep_Startable
            if readiness_tier in ("Ready", "Prep_Startable"):
                self.conn.execute(
                    """
                    UPDATE client_workflow
                    SET lifecycle_stage = 'Ready_For_Prep', updated_at = ?
                    WHERE qbo_id = ? AND tax_year = ? AND lifecycle_stage = 'Intake'
                    """,
                    (now_iso, qbo_id, tax_year),
                )
        return readiness_tier

    def clear_workflow_flags(
        self, qbo_id: str, tax_year: str, clear_pa: bool = False, error_msg: Optional[str] = None
    ) -> None:
        now_iso = utc_now_iso()
        with self.lock, self.conn:
            ensure_workflow_row(self.conn, qbo_id, tax_year)
            if clear_pa:
                self.conn.execute(
                    """
                    UPDATE client_workflow
                    SET refresh_pending = 0, pa_event_pending = 0, last_error = ?, updated_at = ?
                    WHERE qbo_id = ? AND tax_year = ?
                    """,
                    (error_msg, now_iso, qbo_id, tax_year),
                )
            else:
                self.conn.execute(
                    """
                    UPDATE client_workflow
                    SET refresh_pending = 0, last_error = ?, updated_at = ?
                    WHERE qbo_id = ? AND tax_year = ?
                    """,
                    (error_msg, now_iso, qbo_id, tax_year),
                )


# =============================================================================
# ENVIRONMENT & CHECKLIST LOADER
# =============================================================================
def validate_environment() -> Tuple[Path, Path]:
    missing = [
        var
        for var in (
            "DOCUMENT_ROOT",
            "SP_MOUNT_ROOT",
            "AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT",
            "AZURE_DOCUMENT_INTELLIGENCE_KEY",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_OPENAI_API_KEY",
        )
        if not os.environ.get(var)
    ]
    if missing:
        sys.stderr.write(f"ERROR: Missing required environment variables: {', '.join(missing)}\n")
        sys.exit(1)

    sp_mount = Path(os.environ["SP_MOUNT_ROOT"])
    if not sp_mount.is_dir():
        sys.stderr.write(f"ERROR: SharePoint mount directory '{sp_mount}' does not exist.\n")
        sys.exit(1)

    doc_root = Path(os.environ["DOCUMENT_ROOT"])
    if not doc_root.is_dir():
        sys.stderr.write(f"ERROR: DOCUMENT_ROOT '{doc_root}' does not exist.\n")
        sys.exit(1)

    return doc_root, sp_mount


def load_client_checklist(
    doc_root: Path, qbo_id: str, client_name: str
) -> dict:
    checklist_path = doc_root / "checklists" / f"{qbo_id}.json"
    if not checklist_path.is_file():
        print(
            f"  [INFO] No checklist found at '{checklist_path}'; "
            f"running in discovery-only mode (0 checklist slots)."
        )
        return {
            "qbo_id": qbo_id,
            "client_name": client_name,
            "return_name": "",
            "has_checklist": False,
            "checklist_source": "none",
            "entity_type": "",
            "items": [],
        }

    with open(checklist_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    checklist_source = str(data.get("checklist_source") or "proconnect").strip().lower()
    if checklist_source not in {"proconnect", "synthetic"}:
        raise ValueError(
            f"Invalid checklist_source {checklist_source!r} in '{checklist_path}'."
        )
    entity_type = str(data.get("entity_type") or "").strip().lower()

    raw_items = data.get("checklist", {}).get("sourceDocuments", [])
    filtered_items = []
    for item in raw_items:
        text = (item.get("text") or "").strip()
        if BOILERPLATE_CHECKLIST_PHRASE in text.lower():
            continue
        filtered_items.append(
            {
                "slot_index": len(filtered_items),
                "sourceDocumentType": (item.get("sourceDocumentType") or "other").strip(),
                "text": text,
            }
        )

    return {
        "qbo_id": qbo_id,
        "client_name": data.get("client_name") or client_name,
        "return_name": data.get("return_name", ""),
        "has_checklist": True,
        "checklist_source": checklist_source,
        "entity_type": entity_type,
        "items": filtered_items,
    }


# =============================================================================
# SCOPED DUAL-LOCATION FILE DISCOVERY + GRAPH IMMUTABLE ID LOOKUP
# =============================================================================
def _sanitize_display_path(path_str: str) -> str:
    cleaned = path_str.replace("\u202f", " ").replace("\u00a0", " ")
    return re.sub(r"[\x00-\x1f\x7f]", " ", cleaned)


def _normalize_tokens(name: str) -> str:
    stem = Path(_sanitize_display_path(name)).stem
    return re.sub(r"[\s_\-]+", " ", stem).strip()


def is_os_temp_or_hidden_name(name: str) -> bool:
    lower = _sanitize_display_path(name).strip().lower()
    return lower.startswith("~$") or lower.startswith(".")


def get_filename_skip_reason(name: str, skip_internal_firm_docs: bool = True) -> Optional[str]:
    clean = _sanitize_display_path(name).strip()
    if is_os_temp_or_hidden_name(clean):
        return "OS hidden/temp file"
    if ARCHIVAL_WORKPAPER_PATTERN.match(clean):
        return "Filtered: archival workpaper artifact"
    if skip_internal_firm_docs:
        norm = _normalize_tokens(name)
        if FORM_8879_PATTERN.search(norm) and not TAX_SOURCE_FORM_GUARD_PATTERN.search(norm):
            return "Filtered: Form 8879 e-file authorization"
        if INTERNAL_AGREEMENT_PATTERN.search(norm):
            return "Filtered: engagement/consent agreement"
        if PREPARED_RETURN_FILENAME_PATTERN.search(norm) and not K1_GUARD_PATTERN.search(norm):
            return "Filtered: prepared tax return / signature form"
    return None


def should_skip_filename(name: str, skip_internal_firm_docs: bool = True) -> bool:
    return get_filename_skip_reason(name, skip_internal_firm_docs=skip_internal_firm_docs) is not None


def get_subdir_prune_reason(dirname: str, target_year: str) -> Optional[str]:
    lower = dirname.strip().lower()
    for prefix in PRUNE_DIR_PREFIXES:
        if lower.startswith(prefix):
            return f"matched folder prefix '{prefix}'"
    if STANDALONE_YEAR_DIR_PATTERN.match(lower):
        years_in_name = set(YEAR_TOKEN_PATTERN.findall(lower))
        if years_in_name and str(target_year).strip() not in years_in_name:
            return f"different tax year ({', '.join(sorted(years_in_name))})"
    return None


def should_prune_subdir(dirname: str, target_year: str) -> bool:
    return get_subdir_prune_reason(dirname, target_year) is not None


def discover_client_files(
    sp_mount: Path,
    sp_folder_name: str,
    tax_year: str,
    graph_resolver: Optional[GraphSharePointResolver] = None,
) -> List[dict]:
    """
    Discovers files in {sp_mount}/{sp_folder_name}/ (root non-recursive) and
    {sp_mount}/{sp_folder_name}/{tax_year}/ (up to depth 6), and enriches each
    file with its immutable SharePoint `listItemUniqueId` via batch Graph calls.
    Filtered files and pruned subdirectories are emitted as lightweight metadata
    stubs (`skip_reason != None`) so they surface under `Ignore_Admin` without
    reading file bytes or incurring OCR/LLM costs.
    """
    client_root = sp_mount / sp_folder_name
    if not client_root.is_dir():
        raise FileNotFoundError(f"SharePoint client folder not found: '{client_root}'")

    graph_cache: Dict[str, Dict[str, Tuple[str, str]]] = {}

    def _lookup_sp_ids(graph_dir: str, raw_filename: str) -> Tuple[Optional[str], Optional[str]]:
        if not graph_resolver or not graph_resolver.is_configured:
            return None, None
        if graph_dir not in graph_cache:
            try:
                graph_cache[graph_dir] = graph_resolver.list_folder_unique_ids(graph_dir)
            except Exception as e:
                sys.stderr.write(f"  [WARN] Graph folder lookup failed for '{graph_dir}': {e}\n")
                graph_cache[graph_dir] = {}
        hit = graph_cache[graph_dir].get(raw_filename.lower())
        return (hit[0], hit[1]) if hit else (None, None)

    discovered = []

    try:
        for entry in sorted(os.scandir(client_root), key=lambda e: e.name.lower()):
            if not entry.is_file() or is_os_temp_or_hidden_name(entry.name):
                continue
            stat = entry.stat()
            clean_name = _sanitize_display_path(entry.name)
            sp_uid, sp_did = _lookup_sp_ids(sp_folder_name, entry.name)
            discovered.append(
                {
                    "abs_path": Path(entry.path),
                    "rel_path": f"[Root]/{clean_name}",
                    "filename": clean_name,
                    "ext": Path(entry.name).suffix.lower(),
                    "size": stat.st_size,
                    "mtime": datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "mtime_ts": stat.st_mtime,
                    "sp_unique_id": sp_uid,
                    "sp_drive_item_id": sp_did,
                    "skip_reason": get_filename_skip_reason(entry.name),
                }
            )
    except OSError as e:
        sys.stderr.write(f"  [WARN] Error scanning root '{client_root}': {e}\n")

    year_root = client_root / str(tax_year)
    if year_root.is_dir():
        for root_str, dirs, files in os.walk(year_root):
            root_path = Path(root_str)
            rel_to_year = root_path.relative_to(year_root)
            depth = len(rel_to_year.parts)

            rel_sub = "" if str(rel_to_year) == "." else str(rel_to_year)
            graph_dir = (
                f"{sp_folder_name}/{tax_year}/{rel_sub}"
                if rel_sub
                else f"{sp_folder_name}/{tax_year}"
            )

            kept_dirs = []
            for d in sorted(dirs, key=str.lower):
                if is_os_temp_or_hidden_name(d):
                    continue
                prune_reason = (
                    "exceeded max folder depth (6)"
                    if depth >= 6
                    else get_subdir_prune_reason(d, tax_year)
                )
                if prune_reason:
                    dir_path = root_path / d
                    try:
                        d_stat = dir_path.stat()
                        d_mtime_ts = d_stat.st_mtime
                        d_mtime = datetime.datetime.fromtimestamp(d_mtime_ts).strftime("%Y-%m-%d %H:%M")
                    except OSError:
                        d_mtime_ts = 0.0
                        d_mtime = ""
                    clean_dir = _sanitize_display_path(d)
                    rel_dir_display = _sanitize_display_path(
                        str(Path(str(tax_year)) / rel_to_year / d)
                    ) + "/"
                    sp_uid, sp_did = _lookup_sp_ids(graph_dir, d)
                    discovered.append(
                        {
                            "abs_path": dir_path,
                            "rel_path": rel_dir_display,
                            "filename": f"{clean_dir}/",
                            "ext": "",
                            "size": 0,
                            "mtime": d_mtime,
                            "mtime_ts": d_mtime_ts,
                            "sp_unique_id": sp_uid,
                            "sp_drive_item_id": sp_did,
                            "skip_reason": f"Filtered folder ({prune_reason})",
                        }
                    )
                else:
                    kept_dirs.append(d)
            dirs[:] = kept_dirs

            for fname in sorted(files, key=str.lower):
                if is_os_temp_or_hidden_name(fname):
                    continue
                full_path = root_path / fname
                try:
                    stat = full_path.stat()
                    rel_display = _sanitize_display_path(
                        str(Path(str(tax_year)) / rel_to_year / fname)
                    )
                    clean_name = _sanitize_display_path(fname)
                    sp_uid, sp_did = _lookup_sp_ids(graph_dir, fname)
                    discovered.append(
                        {
                            "abs_path": full_path,
                            "rel_path": rel_display,
                            "filename": clean_name,
                            "ext": full_path.suffix.lower(),
                            "size": stat.st_size,
                            "mtime": datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                            "mtime_ts": stat.st_mtime,
                            "sp_unique_id": sp_uid,
                            "sp_drive_item_id": sp_did,
                            "skip_reason": get_filename_skip_reason(fname),
                        }
                    )
                except OSError as e:
                    sys.stderr.write(f"  [WARN] Stat failed for '{full_path}': {e}\n")

    return discovered


# =============================================================================
# PII SCRUBBER & LOCAL EXTRACTORS
# =============================================================================
def strip_boilerplate_instructions(text: str) -> str:
    if not text:
        return ""

    def _replace_if_no_dollars(match: re.Match) -> str:
        block = match.group(0)
        if re.search(r"\$\s*\d", block):
            return block
        return " [IRS Instructions Omitted] "

    return IRS_INSTRUCTIONS_BLOCK_PATTERN.sub(_replace_if_no_dollars, text)


def _truncate_head_tail(text: str, max_chars: int) -> str:
    if not text or len(text) <= max_chars:
        return text

    page_blocks = re.split(r"(?=\[Page \d+\])", text)
    page_blocks = [b.strip() for b in page_blocks if b.strip()]
    if len(page_blocks) > 1:
        weights = []
        for blk in page_blocks:
            is_tax_page = bool(TAX_FORM_PAGE_PATTERN.search(blk)) or ("$" in blk)
            weights.append(3 if is_tax_page else 1)
        total_weight = sum(weights)

        slices = []
        used = 0
        for blk, w in zip(page_blocks, weights):
            if used >= max_chars:
                break
            alloc = max(110, int((max_chars - (len(page_blocks) * 4)) * (w / total_weight)))
            take = min(len(blk), alloc, max_chars - used)
            snippet = blk[:take].rstrip()
            if take < len(blk):
                snippet += "..."
            slices.append(snippet)
            used += len(snippet) + 1
        return "\n".join(slices)

    marker = " ... [Middle Omitted] ... "
    budget = max(200, max_chars - len(marker))
    head_len = int(budget * 0.60)
    tail_len = budget - head_len
    return f"{text[:head_len].rstrip()}{marker}{text[-tail_len:].lstrip()}"


def scrub_pii_text(text: str, max_chars: int = 8000) -> str:
    if not text:
        return ""
    cleaned = text.replace("\x00", "")
    cleaned = EIN_PATTERN.sub("[REDACTED-EIN]", cleaned)
    cleaned = SSN_PATTERN.sub("[REDACTED-SSN]", cleaned)
    cleaned = LABELED_SHORT_ACCT_SCRUB_PATTERN.sub(r"\1***\2", cleaned)
    cleaned = DASHED_ACCT_SCRUB_PATTERN.sub(r"***-\1", cleaned)
    cleaned = ACCOUNT_NUMBER_PATTERN.sub(
        lambda m: f"***{m.group(0)[-4:]}",
        cleaned,
    )
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in cleaned.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return _truncate_head_tail(cleaned, max_chars)


def detect_magic_file_type(data: bytes) -> str:
    if not data:
        return ""
    header = data[:16]
    if header.startswith(b"%PDF-"):
        return ".pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if header.startswith(b"BM"):
        return ".bmp"
    if len(data) >= 12 and data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return ".heic"
    if header.startswith(b"PK\x03\x04"):
        if b"word/" in data[:4096]:
            return ".docx"
        if b"xl/" in data[:4096]:
            return ".xlsx"
        return ".zip"
    if header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".msg"
    leading = data[:256].lstrip().lower()
    if leading.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        return ".html"
    return ""


def convert_image_to_jpeg(data: bytes, source_ext: str) -> bytes:
    if source_ext == ".heic" and not HEIF_SUPPORTED:
        raise RuntimeError("HEIC image uploaded but pillow-heif is not installed.")
    with Image.open(io.BytesIO(data)) as img:
        rgb_img = img.convert("RGB")
        buf = io.BytesIO()
        rgb_img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()


def _format_sheet_rows_with_totals(non_empty_rows: List[Tuple[int, str]]) -> List[str]:
    """
    Formats non-empty spreadsheet rows preserving top headers/entries (first 8),
    bottom summary/totals (last 10), and any intermediate row containing tax/total keywords.
    """
    total_rows = len(non_empty_rows)
    if total_rows <= 22:
        return [r_text for _, r_text in non_empty_rows]

    head_slice = non_empty_rows[:8]
    tail_slice = non_empty_rows[-10:]
    kept_indices = {idx for idx, _ in head_slice} | {idx for idx, _ in tail_slice}

    keyword_hits: List[Tuple[int, str]] = []
    for idx, r_text in non_empty_rows[8:-10]:
        lower_r = r_text.lower()
        if any(kw in lower_r for kw in SHEET_TOTAL_KEYWORDS):
            keyword_hits.append((idx, r_text))
            kept_indices.add(idx)
            if len(keyword_hits) >= 8:
                break

    out = [r_text for _, r_text in head_slice]
    if keyword_hits:
        out.append("... [Key Total Rows] ...")
        out.extend(r_text for _, r_text in keyword_hits)
    omitted = total_rows - len(kept_indices)
    if omitted > 0:
        out.append(f"... [{omitted} rows omitted] ...")
    out.extend(r_text for _, r_text in tail_slice)
    return out


def inspect_spreadsheet_bytes(data: bytes, ext: str) -> str:
    lines = []
    if ext == ".csv":
        text = data.decode("utf-8", errors="replace")
        non_empty = [
            (i, line.strip())
            for i, line in enumerate(text.splitlines())
            if line.strip()
        ]
        lines.append(f"CSV Rows: {len(non_empty)}")
        if len(non_empty) <= 32:
            lines.extend(r_text for _, r_text in non_empty)
        else:
            lines.extend(r_text for _, r_text in non_empty[:20])
            lines.append(f"... [{len(non_empty) - 30} rows omitted] ...")
            lines.extend(r_text for _, r_text in non_empty[-10:])
    elif ext == ".xls":
        book = xlrd.open_workbook(file_contents=data)
        lines.append(f"Sheets: {', '.join(book.sheet_names())}")
        for sheet_name in book.sheet_names()[:8]:
            sheet = book.sheet_by_name(sheet_name)
            lines.append(f"[{sheet_name}] ({sheet.nrows} rows)")
            non_empty_rows: List[Tuple[int, str]] = []
            for r_idx in range(sheet.nrows):
                vals = [
                    str(sheet.cell_value(r_idx, c_idx)).strip()
                    for c_idx in range(min(sheet.ncols, 12))
                    if str(sheet.cell_value(r_idx, c_idx)).strip()
                ]
                if vals:
                    non_empty_rows.append((r_idx, " | ".join(vals)))
            lines.extend(_format_sheet_rows_with_totals(non_empty_rows))
    else:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            lines.append(f"Sheets: {', '.join(wb.sheetnames)}")
            for sheet_name in wb.sheetnames[:8]:
                ws = wb[sheet_name]
                non_empty_rows = []
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                    if vals:
                        non_empty_rows.append((r_idx, " | ".join(vals[:12])))
                lines.append(f"[{sheet_name}] ({len(non_empty_rows)} non-empty rows)")
                lines.extend(_format_sheet_rows_with_totals(non_empty_rows))
        finally:
            wb.close()
    return scrub_pii_text("\n".join(lines), max_chars=4500)


def inspect_docx_bytes(data: bytes) -> str:
    try:
        doc = docx.Document(io.BytesIO(data))
        parts = [p.text.strip() for p in doc.paragraphs[:80] if p.text and p.text.strip()]
        for table in doc.tables[:10]:
            non_empty_trows = []
            for r_idx, row in enumerate(table.rows):
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if cells:
                    non_empty_trows.append((r_idx, " | ".join(cells[:10])))
            if len(non_empty_trows) <= 20:
                parts.extend(r_text for _, r_text in non_empty_trows)
            else:
                parts.extend(r_text for _, r_text in non_empty_trows[:15])
                parts.append(f"... [{len(non_empty_trows) - 20} table rows omitted] ...")
                parts.extend(r_text for _, r_text in non_empty_trows[-5:])
        return scrub_pii_text("\n".join(parts), max_chars=5500)
    except Exception as e:
        return f"DOCX parse error: {e}"


class _VisibleHTMLTextExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "head", "meta", "noscript", "svg", "title"}
    _BLOCK_TAGS = {
        "p", "div", "tr", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6",
        "section", "article", "header", "footer", "blockquote", "pre",
    }
    _CELL_TAGS = {"td", "th"}

    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self._chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs):
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0:
            if t in self._BLOCK_TAGS:
                self._chunks.append("\n")
            elif t in self._CELL_TAGS:
                self._chunks.append(" | ")

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str):
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [line.strip(" |\t") for line in raw.splitlines() if line.strip(" |\t")]
        return "\n".join(lines)


def inspect_html_bytes(data: bytes, max_chars: int = 5000) -> str:
    try:
        text = data.decode("utf-8", errors="replace")
        parser = _VisibleHTMLTextExtractor()
        parser.feed(text)
        parser.close()
        return scrub_pii_text(parser.get_text(), max_chars=max_chars)
    except Exception as e:
        return f"HTML parse error: {e}"


def inspect_text_bytes(data: bytes, max_chars: int = 3500) -> str:
    try:
        text = data.decode("utf-8", errors="replace")
        return scrub_pii_text(text, max_chars=max_chars)
    except Exception as e:
        return f"Text parse error: {e}"


def inspect_email_bytes(data: bytes, ext: str, rel_path: str, mtime: str) -> Tuple[str, List[dict]]:
    attachments = []
    if ext == ".msg":
        msg = extract_msg.Message(io.BytesIO(data))
        try:
            subject = msg.subject or "(No Subject)"
            sender = msg.sender or ""
            date_str = str(msg.date or "")
            body = msg.body or ""
            if not body.strip() and getattr(msg, "htmlBody", None):
                html_raw = msg.htmlBody
                if isinstance(html_raw, str):
                    html_raw = html_raw.encode("utf-8", errors="replace")
                body = inspect_html_bytes(html_raw, max_chars=2500)
            for att in msg.attachments:
                att_name = (
                    getattr(att, "longFilename", None)
                    or getattr(att, "shortFilename", None)
                    or "attachment"
                )
                att_data = getattr(att, "data", None)
                if (
                    isinstance(att_data, bytes)
                    and att_data
                    and not should_skip_filename(att_name, skip_internal_firm_docs=False)
                ):
                    clean_att = _sanitize_display_path(att_name)
                    attachments.append(
                        {
                            "rel_path": f"{rel_path} -> {clean_att}",
                            "filename": clean_att,
                            "ext": Path(att_name).suffix.lower(),
                            "bytes": att_data,
                            "mtime": mtime,
                        }
                    )
        finally:
            msg.close()
    else:
        parsed = email.message_from_bytes(data, policy=policy.default)
        subject = str(parsed.get("subject", "(No Subject)"))
        sender = str(parsed.get("from", ""))
        date_str = str(parsed.get("date", ""))
        body_parts = []
        html_body_parts = []
        for part in parsed.walk():
            cdisp = part.get_content_disposition()
            if cdisp == "attachment":
                att_name = part.get_filename() or "attachment"
                att_data = part.get_payload(decode=True)
                if att_data and not should_skip_filename(att_name, skip_internal_firm_docs=False):
                    clean_att = _sanitize_display_path(att_name)
                    attachments.append(
                        {
                            "rel_path": f"{rel_path} -> {clean_att}",
                            "filename": clean_att,
                            "ext": Path(att_name).suffix.lower(),
                            "bytes": att_data,
                            "mtime": mtime,
                        }
                    )
            elif part.get_content_type() == "text/plain" and cdisp != "attachment":
                try:
                    body_parts.append(part.get_content())
                except Exception:
                    pass
            elif part.get_content_type() == "text/html" and cdisp != "attachment":
                try:
                    raw_html = part.get_payload(decode=True) or b""
                    html_body_parts.append(inspect_html_bytes(raw_html, max_chars=2500))
                except Exception:
                    pass
        body = "\n".join(body_parts) if body_parts else "\n".join(html_body_parts)

    summary = scrub_pii_text(
        f"Email Subject: {subject} | From: {sender} | Date: {date_str} | Body: {body}",
        max_chars=2500,
    )
    return summary, attachments


def _select_smart_pdf_pages(
    doc: pymupdf.Document, page_count: int, is_consolidated_brokerage: bool
) -> List[int]:
    if page_count <= 25:
        return list(range(1, page_count + 1))

    # For consolidated brokerage packets, always preserve Pages 1-5 (composite summary)
    base_pages = list(range(1, min(page_count, 5) + 1)) if is_consolidated_brokerage else [1]
    selected_set = set(base_pages)
    has_selectable_text = any(
        bool((doc[p - 1].get_text("text") or "").strip()) for p in base_pages
    )

    priority_pages: List[int] = []
    secondary_pages: List[int] = []
    seen_form_types: Set[str] = set()
    b_detail_count = 0

    for idx in range(len(base_pages), page_count):
        pno = idx + 1
        p_text = doc[idx].get_text("text") or ""
        if p_text.strip():
            has_selectable_text = True
        if not TAX_FORM_PAGE_PATTERN.search(p_text):
            continue

        matched_form_label: Optional[str] = None
        for f_label, f_pat in DISTINCT_FORM_HEADER_PATTERNS:
            if f_pat.search(p_text):
                matched_form_label = f_label
                break

        if matched_form_label and matched_form_label not in seen_form_types:
            seen_form_types.add(matched_form_label)
            priority_pages.append(pno)
        elif matched_form_label == "1099-B":
            if b_detail_count < 3:
                b_detail_count += 1
                secondary_pages.append(pno)
        else:
            secondary_pages.append(pno)

    for pno in priority_pages + secondary_pages:
        if len(selected_set) >= 40:
            break
        selected_set.add(pno)

    if len(selected_set) > len(base_pages):
        return sorted(selected_set)

    if is_consolidated_brokerage:
        return list(range(1, min(page_count, 25) + 1))
    if has_selectable_text:
        return list(range(1, min(page_count, 10) + 1))
    return list(range(1, min(page_count, 25) + 1))


def _format_page_range(pages: List[int]) -> Optional[str]:
    if not pages:
        return None
    sorted_p = sorted(set(pages))
    ranges = []
    start = prev = sorted_p[0]
    for p in sorted_p[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = p
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(ranges)


def _is_readable_page_text(text: str, is_single_page_doc: bool) -> bool:
    stripped = (text or "").strip()
    min_chars = MIN_NATIVE_PDF_CHARS if is_single_page_doc else MIN_PER_PAGE_TEXT_CHARS
    if len(stripped) < min_chars or "\ufffd" in stripped:
        return False

    non_ws = [c for c in stripped if not c.isspace()]
    if not non_ws:
        return False

    ascii_printable = sum(1 for c in non_ws if 32 <= ord(c) <= 126)
    if (ascii_printable / len(non_ws)) < 0.85:
        return False

    words = re.findall(r"[A-Za-z0-9]{2,}", stripped)
    min_words = 12 if is_single_page_doc else 4
    return len(words) >= min_words


def _extract_single_page_native_text(page: pymupdf.Page) -> str:
    p_text = (page.get_text("text", sort=True) or "").strip()
    widget_vals: List[str] = []
    try:
        for w in page.widgets() or []:
            val = str(getattr(w, "field_value", "") or "").strip()
            name = str(getattr(w, "field_name", "") or "").strip()
            if val and val.lower() not in {"off", "no", "false"}:
                widget_vals.append(f"{name}: {val}" if name else val)
    except Exception:
        pass

    if widget_vals:
        return f"{p_text} [Form Fields] " + " | ".join(widget_vals)
    return p_text


def _looks_like_completed_return_header(
    header_text: str, filename: str, tax_year: str, page_count: int
) -> bool:
    upper_text = (header_text or "").upper()
    upper_name = (filename or "").upper()

    is_return_doc = (
        "U.S. INDIVIDUAL INCOME TAX RETURN" in upper_text
        or ("FORM 1040" in upper_text and "FILING STATUS" in upper_text)
        or ("CLIENT COPY" in upper_text and "1040" in upper_text)
        or ("CLIENTCOPY" in upper_name)
    )
    if not is_return_doc:
        return False

    if page_count > 15:
        return True

    years_found = [int(y) for y in YEAR_TOKEN_PATTERN.findall(f"{upper_name} {upper_text[:600]}")]
    if years_found and max(years_found) < int(tax_year):
        return True

    return False


def _slice_pdf_pages_for_di(data: bytes, target_pages: List[int]) -> bytes:
    src = pymupdf.open(stream=data, filetype="pdf")
    dst = pymupdf.open()
    try:
        for pno in sorted(set(target_pages)):
            if 1 <= pno <= src.page_count:
                dst.insert_pdf(src, from_page=pno - 1, to_page=pno - 1)
        return dst.tobytes(garbage=3, deflate=True)
    finally:
        dst.close()
        src.close()


def preflight_pdf(data: bytes, filename: str = "", tax_year: str = "2026") -> dict:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        return {"status": "CORRUPT_PDF", "error": str(e)}

    try:
        if doc.is_encrypted:
            return {"status": "ENCRYPTED_LOCKED"}

        page_count = doc.page_count
        if page_count == 0:
            return {"status": "EMPTY_PDF"}

        first_two_text = ""
        for i in range(min(2, page_count)):
            first_two_text += "\n" + doc[i].get_text("text")
        upper_preview = first_two_text.upper()

        if _looks_like_completed_return_header(first_two_text, filename, tax_year, page_count):
            return {
                "status": "PRIOR_RETURN_COPY",
                "page_count": page_count,
                "preview": scrub_pii_text(first_two_text, 400),
            }

        is_consolidated_brokerage = page_count > 25 and any(
            kw in upper_preview
            for kw in (
                "CONSOLIDATED",
                "1099-B",
                "PROCEEDS FROM BROKER",
                "TAX REPORTING STATEMENT",
                "COMPOSITE STATEMENT",
            )
        )

        target_pages = _select_smart_pdf_pages(doc, page_count, is_consolidated_brokerage)
        is_single_page = page_count == 1
        digital_pages_map: Dict[int, str] = {}
        di_pages: List[int] = []

        for pno in target_pages:
            raw_page_text = _extract_single_page_native_text(doc[pno - 1])
            if _is_readable_page_text(raw_page_text, is_single_page_doc=is_single_page):
                digital_pages_map[pno] = raw_page_text
            else:
                di_pages.append(pno)

        if not di_pages and digital_pages_map:
            combined = "\n".join(
                f"[Page {pno}] {digital_pages_map[pno]}" for pno in sorted(digital_pages_map)
            )
            cleaned = strip_boilerplate_instructions(combined)
            return {
                "status": "OK",
                "is_digital": True,
                "native_text": scrub_pii_text(cleaned, max_chars=14000),
            }

        return {
            "status": "OK",
            "is_digital": False,
            "page_count": page_count,
            "digital_pages_map": digital_pages_map,
            "di_pages": di_pages,
            "di_page_range": _format_page_range(di_pages),
        }
    finally:
        doc.close()


# =============================================================================
# AZURE DOCUMENT INTELLIGENCE (PREBUILT-READ OCR ONLY + IMMEDIATE DELETE)
# =============================================================================
def _extract_di_pages_map(
    result, page_num_mapping: Optional[Dict[int, int]] = None
) -> Dict[int, str]:
    full_content = getattr(result, "content", "") or ""
    pages_obj = getattr(result, "pages", None) or []
    pages_map: Dict[int, str] = {}

    if not pages_obj or not full_content:
        if full_content.strip():
            orig_pno = page_num_mapping.get(1, 1) if page_num_mapping else 1
            pages_map[orig_pno] = full_content.strip()
        return pages_map

    for page in pages_obj:
        pno = getattr(page, "page_number", None)
        if pno is not None:
            spans = getattr(page, "spans", None) or []
            p_text = "".join(full_content[s.offset : s.offset + s.length] for s in spans).strip()
            if p_text:
                orig_pno = page_num_mapping.get(int(pno), int(pno)) if page_num_mapping else int(pno)
                pages_map[orig_pno] = p_text

    if not pages_map and full_content.strip():
        orig_pno = page_num_mapping.get(1, 1) if page_num_mapping else 1
        pages_map[orig_pno] = full_content.strip()

    return pages_map


def _run_di_read(
    di_client: DocumentIntelligenceClient,
    file_bytes: bytes,
    page_range: Optional[str] = None,
):
    kwargs = {"model_id": "prebuilt-read", "body": file_bytes}
    if page_range:
        kwargs["pages"] = page_range

    poller = di_client.begin_analyze_document(**kwargs)
    result = poller.result()

    op_loc = (poller.details or {}).get("operation_location", "") if hasattr(poller, "details") else ""
    id_match = re.search(r"/analyzeResults/([^/?]+)", op_loc)
    if id_match:
        try:
            di_client.delete_analyze_result(
                model_id="prebuilt-read",
                result_id=id_match.group(1),
            )
        except Exception as e:
            sys.stderr.write(f"  [WARN] delete_analyze_result (prebuilt-read) failed: {e}\n")

    return result


def analyze_with_document_intelligence_read(
    di_client: DocumentIntelligenceClient,
    file_bytes: bytes,
    is_pdf: bool = False,
    filename: str = "",
    tax_year: str = "2026",
    total_pdf_pages: int = 1,
    di_pages: Optional[List[int]] = None,
    page_range: Optional[str] = None,
    digital_pages_map: Optional[Dict[int, str]] = None,
) -> Tuple[str, int, float, str]:
    pages_billed = 0
    merged_pages: Dict[int, str] = dict(digital_pages_map or {})
    sorted_di_pages = sorted(set(di_pages or []))

    if is_pdf and total_pdf_pages > 15 and len(sorted_di_pages) > 5:
        probe_pages = [p for p in sorted_di_pages if p <= 3] or sorted_di_pages[:2]
        probe_payload = file_bytes
        probe_range: Optional[str] = _format_page_range(probe_pages)
        probe_map: Optional[Dict[int, int]] = None

        if len(file_bytes) > MAX_DI_PAYLOAD_BYTES:
            probe_payload = _slice_pdf_pages_for_di(file_bytes, probe_pages)
            probe_range = None
            probe_map = {i + 1: orig_p for i, orig_p in enumerate(probe_pages)}

        probe_res = _run_di_read(di_client, probe_payload, page_range=probe_range)
        pages_billed += len(probe_res.pages) if getattr(probe_res, "pages", None) else len(probe_pages)
        probe_extracted = _extract_di_pages_map(probe_res, page_num_mapping=probe_map)
        for pno, p_text in probe_extracted.items():
            if len(p_text) >= len(merged_pages.get(pno, "")):
                merged_pages[pno] = p_text

        probe_header = "\n".join(merged_pages.get(p, "") for p in sorted(probe_pages))
        if _looks_like_completed_return_header(probe_header, filename, tax_year, total_pdf_pages):
            cost_usd = round(pages_billed * DI_READ_COST_PER_PAGE, 6)
            return "PRIOR_RETURN_COPY", pages_billed, cost_usd, scrub_pii_text(probe_header, 400)

        remaining_pages = [p for p in sorted_di_pages if p not in set(probe_pages)]
        sorted_di_pages = remaining_pages
        page_range = _format_page_range(remaining_pages)

    if not is_pdf or sorted_di_pages or not merged_pages:
        payload = file_bytes
        effective_range = page_range
        page_map: Optional[Dict[int, int]] = None

        if is_pdf and sorted_di_pages and len(file_bytes) > MAX_DI_PAYLOAD_BYTES:
            payload = _slice_pdf_pages_for_di(file_bytes, sorted_di_pages)
            effective_range = None
            page_map = {i + 1: orig_p for i, orig_p in enumerate(sorted_di_pages)}

        read_result = _run_di_read(di_client, payload, page_range=effective_range)
        pages_billed += len(read_result.pages) if getattr(read_result, "pages", None) else 1
        di_pages_map = _extract_di_pages_map(read_result, page_num_mapping=page_map)
        for pno, p_text in di_pages_map.items():
            if len(p_text) >= len(merged_pages.get(pno, "")):
                merged_pages[pno] = p_text

    cost_usd = round(pages_billed * DI_READ_COST_PER_PAGE, 6)
    combined = "\n".join(f"[Page {pno}] {merged_pages[pno]}" for pno in sorted(merged_pages))
    cleaned = strip_boilerplate_instructions(combined)
    context_snippet = scrub_pii_text(cleaned, max_chars=14000)

    return "DI_READ_OCR", pages_billed, cost_usd, context_snippet


# =============================================================================
# RECURSIVE FILE PROCESSOR
# =============================================================================
class InFlightDeduplicator:
    def __init__(self):
        self._lock = threading.Lock()
        self._inflight: Dict[str, threading.Event] = {}
        self._results: Dict[str, Tuple[List[dict], int, float]] = {}

    def acquire_or_wait(self, sha256: str) -> Tuple[bool, Optional[Tuple[List[dict], int, float]]]:
        with self._lock:
            if sha256 in self._results:
                return False, self._results[sha256]
            event = self._inflight.get(sha256)
            if event is None:
                self._inflight[sha256] = threading.Event()
                return True, None
        event.wait()
        with self._lock:
            return False, self._results.get(sha256)

    def complete(self, sha256: str, outcome: Optional[Tuple[List[dict], int, float]]):
        with self._lock:
            if outcome is not None:
                self._results[sha256] = outcome
            event = self._inflight.pop(sha256, None)
        if event is not None:
            event.set()


def process_file_bytes(
    rel_path: str,
    filename: str,
    ext: str,
    mtime: str,
    data: bytes,
    di_client: DocumentIntelligenceClient,
    sp_unique_id: Optional[str] = None,
    tax_year: str = "2026",
    depth: int = 0,
    store: Optional[MinerStateStore] = None,
    dedup: Optional[InFlightDeduplicator] = None,
    force_extract: bool = False,
) -> Tuple[List[dict], int, float]:
    def _rec(status: str, snippet: str, path: str = rel_path, fname: str = filename) -> dict:
        return {
            "file_path": path,
            "filename": fname,
            "mtime": mtime,
            "sp_unique_id": sp_unique_id,
            "status": status,
            "fallback_snippet": snippet,
        }

    if not data:
        return [_rec("EMPTY_FILE", "0-byte empty file")], 0, 0.0

    effective_ext = ext if ext in SUPPORTED_EXTS else detect_magic_file_type(data)

    if effective_ext == ".zip":
        return [_rec("UNEXTRACTED_ZIP", "Client uploaded an unextracted .zip archive.")], 0, 0.0

    if effective_ext not in SUPPORTED_EXTS:
        return [_rec("UNSUPPORTED_FORMAT", f"Unsupported file format: {ext or '(none)'}")], 0, 0.0

    if effective_ext in EMAIL_EXTS:
        try:
            email_summary, attachments = inspect_email_bytes(data, effective_ext, rel_path, mtime)
        except Exception as e:
            return [_rec("EMAIL_PARSE_ERROR", str(e))], 0, 0.0

        records = [_rec("EMAIL_BODY", email_summary)]
        total_pages = 0
        total_cost = 0.0
        if depth < 2:
            for att in attachments:
                att_bytes = att["bytes"]
                if not att_bytes:
                    continue
                att_sha = hashlib.sha256(att_bytes).hexdigest()

                if not force_extract and store is not None:
                    cached_att = store.get_cached_by_sha(tax_year, att_sha)
                    if cached_att is not None:
                        base_recs, _, _ = cached_att
                        records.extend(
                            _remap_cached_artifacts(
                                base_recs,
                                att["rel_path"],
                                att["filename"],
                                att["mtime"],
                                sp_unique_id,
                                target_is_attachment=True,
                            )
                        )
                        continue

                if dedup is not None:
                    is_owner, shared_outcome = dedup.acquire_or_wait(att_sha)
                    if not is_owner and shared_outcome is not None:
                        base_recs, _, _ = shared_outcome
                        records.extend(
                            _remap_cached_artifacts(
                                base_recs,
                                att["rel_path"],
                                att["filename"],
                                att["mtime"],
                                sp_unique_id,
                                target_is_attachment=True,
                            )
                        )
                        continue
                else:
                    is_owner = False

                try:
                    att_records, att_pages, att_cost = process_file_bytes(
                        rel_path=att["rel_path"],
                        filename=att["filename"],
                        ext=att["ext"],
                        mtime=att["mtime"],
                        data=att_bytes,
                        di_client=di_client,
                        sp_unique_id=sp_unique_id,
                        tax_year=tax_year,
                        depth=depth + 1,
                        store=store,
                        dedup=dedup,
                        force_extract=force_extract,
                    )
                    if is_owner and dedup is not None:
                        has_err = any(
                            a.get("status") in {"DI_API_ERROR", "READ_ERROR"} for a in att_records
                        )
                        dedup.complete(
                            att_sha, None if has_err else (att_records, att_pages, att_cost)
                        )
                except Exception:
                    if is_owner and dedup is not None:
                        dedup.complete(att_sha, None)
                    raise

                records.extend(att_records)
                total_pages += att_pages
                total_cost += att_cost
        return records, total_pages, round(total_cost, 6)

    if effective_ext in SHEET_EXTS:
        try:
            snippet = inspect_spreadsheet_bytes(data, effective_ext)
        except Exception as e:
            snippet = f"Spreadsheet parse error: {e}"
        return [_rec("LOCAL_SPREADSHEET", snippet)], 0, 0.0

    if effective_ext in DOCX_EXTS:
        return [_rec("LOCAL_DOCX", inspect_docx_bytes(data))], 0, 0.0

    if effective_ext in HTML_EXTS:
        return [_rec("LOCAL_HTML", inspect_html_bytes(data))], 0, 0.0

    if effective_ext in TEXT_EXTS:
        return [_rec("LOCAL_TEXT", inspect_text_bytes(data))], 0, 0.0

    if effective_ext == ".heic" or (
        effective_ext in {".bmp", ".tif", ".tiff"} and len(data) > MAX_RAW_IMAGE_BYTES
    ):
        try:
            data = convert_image_to_jpeg(data, effective_ext)
        except Exception as e:
            return [_rec("IMAGE_CONVERT_ERROR", str(e))], 0, 0.0

    is_pdf = effective_ext in PDF_EXTS
    total_pdf_pages = 1
    di_pages: Optional[List[int]] = None
    di_page_range = None
    digital_pages_map: Optional[Dict[int, str]] = None

    if is_pdf:
        pf = preflight_pdf(data, filename=filename, tax_year=tax_year)
        if pf["status"] != "OK":
            return [_rec(pf["status"], pf.get("preview") or pf.get("error") or pf["status"])], 0, 0.0

        if pf.get("is_digital"):
            return [_rec("LOCAL_PDF_TEXT", pf["native_text"])], 0, 0.0

        total_pdf_pages = pf.get("page_count", 1)
        di_pages = pf.get("di_pages")
        di_page_range = pf.get("di_page_range")
        digital_pages_map = pf.get("digital_pages_map")

    try:
        status_tag, pages_billed, di_cost_usd, context_snippet = analyze_with_document_intelligence_read(
            di_client,
            data,
            is_pdf=is_pdf,
            filename=filename,
            tax_year=tax_year,
            total_pdf_pages=total_pdf_pages,
            di_pages=di_pages,
            page_range=di_page_range,
            digital_pages_map=digital_pages_map,
        )
        return [_rec(status_tag, context_snippet)], pages_billed, di_cost_usd
    except Exception as e:
        return [_rec("DI_API_ERROR", str(e))], 0, 0.0


def _remap_cached_artifacts(
    artifacts: List[dict],
    rel_path: str,
    filename: str,
    mtime: str,
    sp_unique_id: Optional[str],
    target_is_attachment: bool = False,
) -> List[dict]:
    remapped = []
    for rec in artifacts:
        rec_copy = dict(rec)
        old_fp = rec_copy.get("file_path", "")
        if target_is_attachment and " -> " in old_fp:
            _, att_part = old_fp.rsplit(" -> ", 1)
            rec_copy["file_path"] = f"{rel_path} -> {att_part}"
            rec_copy["filename"] = att_part
        else:
            rec_copy["file_path"] = rel_path
            rec_copy["filename"] = filename
        rec_copy["mtime"] = mtime
        if sp_unique_id:
            rec_copy["sp_unique_id"] = sp_unique_id
        remapped.append(rec_copy)
    return remapped


def _is_fast_skip_extension(ext: str) -> bool:
    if not ext:
        return False
    return ext in FAST_SKIP_BINARY_EXTS or bool(TAX_SOFTWARE_EXT_PATTERN.match(ext))


def process_file_worker(
    qbo_id: str,
    tax_year: str,
    f_item: dict,
    store: MinerStateStore,
    di_client: DocumentIntelligenceClient,
    dedup: InFlightDeduplicator,
    force_extract: bool = False,
) -> Tuple[List[dict], int, int, float, str, Optional[dict]]:
    rel_path = f_item["rel_path"]
    filename = f_item["filename"]
    ext = f_item["ext"]
    file_size = f_item["size"]
    mtime_ts = f_item["mtime_ts"]
    mtime = f_item["mtime"]
    sp_unique_id = f_item.get("sp_unique_id")
    sp_drive_item_id = f_item.get("sp_drive_item_id")
    skip_reason = f_item.get("skip_reason")

    if skip_reason:
        stub = [
            {
                "file_path": rel_path,
                "filename": filename,
                "mtime": mtime,
                "sp_unique_id": sp_unique_id,
                "status": "FILTERED_SKIP",
                "fallback_snippet": skip_reason,
            }
        ]
        return stub, 0, 0, 0.0, "FILTERED_SKIP (0B read)", None

    if _is_fast_skip_extension(ext):
        status = "UNEXTRACTED_ZIP" if ext == ".zip" else "UNSUPPORTED_FORMAT"
        stub = [
            {
                "file_path": rel_path,
                "filename": filename,
                "mtime": mtime,
                "sp_unique_id": sp_unique_id,
                "status": status,
                "fallback_snippet": f"Skipped non-document file ({ext}, {file_size:,} bytes).",
            }
        ]
        return stub, 0, 0, 0.0, f"{status} (0B read)", None

    if not force_extract:
        cached = store.get_cached_by_stat(qbo_id, tax_year, rel_path, file_size, mtime_ts)
        if cached is not None:
            artifacts, prev_pages, _, cached_uid, cached_did = cached
            effective_uid = sp_unique_id or cached_uid
            if sp_unique_id and sp_unique_id != cached_uid:
                store.update_sp_ids_only(qbo_id, tax_year, rel_path, sp_unique_id, sp_drive_item_id)
            remapped = _remap_cached_artifacts(artifacts, rel_path, filename, mtime, effective_uid)
            return remapped, 0, prev_pages, 0.0, "CACHED (stat)", None

    if ext not in SUPPORTED_EXTS:
        try:
            with open(f_item["abs_path"], "rb") as f:
                header_bytes = f.read(4096)
        except OSError as e:
            err_record = [
                {
                    "file_path": rel_path,
                    "filename": filename,
                    "mtime": mtime,
                    "sp_unique_id": sp_unique_id,
                    "status": "READ_ERROR",
                    "fallback_snippet": f"SharePoint/rclone read error: {e}",
                }
            ]
            return err_record, 0, 0, 0.0, "READ_ERROR", None

        sniffed_ext = detect_magic_file_type(header_bytes)
        if not sniffed_ext or sniffed_ext == ".zip" or sniffed_ext not in SUPPORTED_EXTS:
            status = "UNEXTRACTED_ZIP" if sniffed_ext == ".zip" else "UNSUPPORTED_FORMAT"
            stub = [
                {
                    "file_path": rel_path,
                    "filename": filename,
                    "mtime": mtime,
                    "sp_unique_id": sp_unique_id,
                    "status": status,
                    "fallback_snippet": f"Unsupported file format: {ext or '(none)'}",
                }
            ]
            return stub, 0, 0, 0.0, f"{status} (header sniff)", None

    try:
        with open(f_item["abs_path"], "rb") as f:
            data = f.read()
    except OSError as e:
        err_record = [
            {
                "file_path": rel_path,
                "filename": filename,
                "mtime": mtime,
                "sp_unique_id": sp_unique_id,
                "status": "READ_ERROR",
                "fallback_snippet": f"SharePoint/rclone read error: {e}",
            }
        ]
        return err_record, 0, 0, 0.0, "READ_ERROR", None

    sha256 = hashlib.sha256(data).hexdigest()

    if not force_extract:
        cached_by_hash = store.get_cached_by_sha(tax_year, sha256)
        if cached_by_hash is not None:
            artifacts, prev_pages, prev_cost = cached_by_hash
            remapped = _remap_cached_artifacts(artifacts, rel_path, filename, mtime, sp_unique_id)
            pending_upsert = {
                "qbo_id": qbo_id,
                "tax_year": tax_year,
                "rel_path": rel_path,
                "file_size": file_size,
                "mtime_ts": mtime_ts,
                "sha256": sha256,
                "sp_unique_id": sp_unique_id,
                "sp_drive_item_id": sp_drive_item_id,
                "di_pages_billed": prev_pages,
                "di_cost_usd": prev_cost,
                "artifacts": remapped,
            }
            return remapped, 0, prev_pages, 0.0, "CACHED (sha256)", pending_upsert

    is_owner, shared_outcome = dedup.acquire_or_wait(sha256)
    if not is_owner and shared_outcome is not None:
        base_artifacts, prev_pages, prev_cost = shared_outcome
        remapped = _remap_cached_artifacts(base_artifacts, rel_path, filename, mtime, sp_unique_id)
        pending_upsert = {
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "rel_path": rel_path,
            "file_size": file_size,
            "mtime_ts": mtime_ts,
            "sha256": sha256,
            "sp_unique_id": sp_unique_id,
            "sp_drive_item_id": sp_drive_item_id,
            "di_pages_billed": prev_pages,
            "di_cost_usd": prev_cost,
            "artifacts": remapped,
        }
        return remapped, 0, prev_pages, 0.0, "CACHED (dedup)", pending_upsert

    try:
        artifacts, pages_billed, di_cost_usd = process_file_bytes(
            rel_path=rel_path,
            filename=filename,
            ext=ext,
            mtime=mtime,
            data=data,
            di_client=di_client,
            sp_unique_id=sp_unique_id,
            tax_year=tax_year,
            store=store,
            dedup=dedup,
            force_extract=force_extract,
        )
        has_transient_error = any(
            a.get("status") in {"DI_API_ERROR", "READ_ERROR"} for a in artifacts
        )
        dedup.complete(sha256, None if has_transient_error else (artifacts, pages_billed, di_cost_usd))
    except Exception:
        dedup.complete(sha256, None)
        raise

    pending_upsert = None
    if not has_transient_error:
        pending_upsert = {
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "rel_path": rel_path,
            "file_size": file_size,
            "mtime_ts": mtime_ts,
            "sha256": sha256,
            "sp_unique_id": sp_unique_id,
            "sp_drive_item_id": sp_drive_item_id,
            "di_pages_billed": pages_billed,
            "di_cost_usd": di_cost_usd,
            "artifacts": artifacts,
        }

    primary_status = artifacts[0].get("status", "") if artifacts else ""
    if pages_billed == 0 and primary_status == "LOCAL_PDF_TEXT":
        label = "LOCAL PDF (0p)"
    elif pages_billed == 0 and primary_status.startswith("LOCAL_"):
        label = f"{primary_status} (0p)"
    else:
        label = f"PROCESSED ({pages_billed}p)"

    return artifacts, pages_billed, 0, di_cost_usd, label, pending_upsert


# =============================================================================
# AZURE OPENAI RECONCILIATION + NUGGET MINING + BUCKETING
# =============================================================================
RECONCILIATION_SYSTEM_PROMPT = """You are an expert CPA tax workpaper reconciliation engine for Tarrant Advisors.
Your job is to reconcile a client's uploaded tax artifacts against their ProConnect organizer checklist for the target tax year, extract structured box-level tax figures ("mined_nuggets"), and categorize every remaining upload.

CRITICAL RULES:
1. FLAT DIRECTORY & CONTENT-FIRST EVALUATION:
   - Treat all uploaded files as if they reside in a single flat directory. NEVER rely on subfolder names (such as "AA - W2", "B - 1099 INT", "I - Itemized Deductions", or "Z Full Documents") to infer document category or priority—evaluate every artifact strictly by its extracted text, issuer/payer details, and file format.
2. FORMAT-AWARE DUPLICATE & SUPERSEDED RESOLUTION:
   - When identical content exists both as a standalone file and as an attachment inside an email (`.msg`/`.eml`, shown with ` -> ` in its path), ALWAYS prefer the standalone file as the primary `matched_files` or `Tax_Supporting` entry so its direct SharePoint viewer link opens the document directly, and classify the email-embedded copy as `Ignore_Admin`.
   - When multiple standalone files represent the exact same underlying tax document (e.g., a raw smartphone `.jpeg`/`.png`/`.heic` photo and a clean `.pdf` of the identical W-2, 1099, or 1098), ALWAYS select the cleanest, highest-fidelity searchable `.pdf` as the primary `matched_files` entry, and place the redundant image or copy in `extra_or_unmatched_uploads` classified as `Ignore_Admin`.
   - Reserve `superseded_file_indices` strictly for outdated, preliminary, draft, or corrected versions of a form (e.g., a preliminary or corrected brokerage 1099 replaced by a final 1099, or an older mortgage statement replaced by a year-end 1098).
3. COMPLETE & DISJOINT FILE/PAGE ACCOUNTING (0..N-1):
   - Every uploaded file index (0..N-1) MUST appear either in `checklist_results` (`matched_files` or `superseded_file_indices`) OR in `extra_or_unmatched_uploads`—never omit an index.
   - Multi-form "Shoebox PDF" rule: If a single scanned PDF contains distinct tax forms on separate pages (e.g., a W-2 on page 1 matched to a checklist slot, plus an unscheduled 1098 or property tax bill on page 5), match page 1 (`page: 1`) in `checklist_results` AND emit a separate entry in `extra_or_unmatched_uploads` for page 5 (`page: 5`) so no form buried in a combined scan is lost. For single-form files, leave `page: null` and never place the same `(file_index, page)` in both lists.
   - Any exact duplicate or format-converted copy of another uploaded file—whether it duplicates a matched checklist item OR duplicates another extra upload—MUST be classified as `Ignore_Admin` (never `Tax_Supporting` or `Medical_Itemized`). Only unique, non-redundant supporting tax or medical documents belong in `Tax_Supporting` or `Medical_Itemized`.
   - If a completed tax return copy, e-file signature authorization (Form 8879 / state 8879), internal preparer calculation sheet, unsigned POA/engagement draft, or system log file appears in the uploads, classify it as `Ignore_Admin` and never match it to a checklist slot.
4. MULTI-FILE CHECKLIST SLOTS & ACCURATE PAGE PINNING:
   - A single checklist slot may be satisfied by multiple distinct files (e.g., multi-page smartphone photos `page1.jpg` + `page2.jpg` of a single form, Q1–Q2 and Q3–Q4 pharmacy summaries, or multiple charitable donation receipts for one charity slot). Include all required files/pages in `matched_files` with accurate 1-based page numbers (`page`).
   - For consolidated multi-form PDFs (such as composite brokerage 1099 packets), pin each matched checklist slot to the exact 1-based page number where that specific form (1099-INT, 1099-DIV, 1099-B, 1099-R) begins.
5. TAX-YEAR & STATUS CLASSIFICATION:
   - `Matched`: Valid target-tax-year document(s) satisfying the checklist requirement.
   - `Partial`: Document matches the payer/type but is marked Preliminary, Draft, Incomplete, or covers only part of the year.
   - `Wrong_Tax_Year`: Document is clearly for a prior or future tax year (e.g., a 2024 1098 uploaded for a 2026 checklist slot).
   - `Encrypted_Unreadable`: File is password-protected, encrypted, or illegible/corrupted.
   - `Missing`: No uploaded file satisfies the slot.
   - Substance Over Organizer Label: ProConnect checklists carry forward prior-year form labels. If an uploaded target-year document comes from the exact named payer/issuer and reports the same underlying income or deduction stream under an updated or adjacent IRS form type (e.g., nonemployee compensation, interest/dividends, or consolidated brokerage reporting), mark the slot `Matched` and note the actual form type in `notes` rather than marking it `Missing`.
6. STANDARDIZED `mined_nuggets` FOR FAST TAX DATA ENTRY:
   - For every `Matched` or `Partial` checklist slot (and any `Tax_Supporting` or `Medical_Itemized` extra upload), extract up to 6 concise `{"label": "...", "value": "..."}` nuggets using consistent labels:
     1) `Payer`: Issuer/employer/lender/broker name (when clear).
     2) `Recipient`: `Taxpayer` or `Spouse` (or first name) if distinguishable on joint returns.
     3) Primary tax dollar boxes using exact standardized labels: `Wages` (W-2 Box 1), `Interest` (1099-INT Box 1), `Ord Dividends` (1099-DIV Box 1a), `Qual Dividends` (1099-DIV Box 1b), `Cap Gain Dist` (1099-DIV Box 2a), `Proceeds` / `Gain/Loss` (1099-B), `Gross Dist` (1099-R Box 1), `Taxable Amt` (1099-R Box 2a), `SSA Benefits` (SSA-1099 Box 5), `Nonemp Comp` (1099-NEC Box 1), `Mortgage Int` (1098 Box 1), `Prop Tax` (1098 Box 10 / tax bill), `Tuition Paid` (1098-T Box 1), `Net Income` (Schedule C/E).
     4) Withholding & codes: `Fed Withheld`, `State Withheld`, `Code` (e.g., 1099-R Box 7), `Account` (masked `***1234`).
   - Always place primary dollar figures and withholding ahead of administrative metadata.
7. BLOCKER SEVERITY & EXTRA UPLOAD BUCKETS:
   - `blocker_severity` on checklist slots: Classify core income, retirement, entity, and business/rental slots (W-2, 1099-R/B/NEC/K/G/INT/DIV/MISC, SSA-1099, K-1, Schedule C/E income & expense records, preliminary brokerage packets) as `Hard_Blocker`. Classify deduction/credit slots (1098 mortgage interest, 1098-T tuition, charitable receipts, 1095-A health coverage) as `Soft_Deduction`.
   - `preparer_bucket` on `extra_or_unmatched_uploads`:
     - `Tax_Supporting`: Unique, non-duplicate tax-relevant documents not on the checklist (e.g., 1099-Q, 1099-S/closing disclosure, 1099-LTC, property tax bills, estimated tax payment confirmations, 529 contributions).
     - `Medical_Itemized`: Unique medical/dental receipts, pharmacy summaries, hospital bills, or COBRA/insurance premium statements.
     - `Ignore_Admin`: Exact duplicates, format-converted copies of another upload, superseded/preliminary files not tied to a checklist slot, prior-year returns, e-file signature forms (8879), internal workpapers, and non-tax files. Keep `Ignore_Admin` entries ultra-compact: set `mined_nuggets` to `[]`, `detected_summary` to 3–5 words (e.g., "Duplicate W-2", "Prior-year 2024 return", "Internal email"), and `suggested_filename` to the existing basename.
8. STANDARDIZED FILENAME SUGGESTIONS:
   - Provide a clean, descriptive `suggested_filename` (e.g., `2026_W2_AreevaSolutions.pdf`, `2026_1099DIV_Schwab_6733.pdf`) preserving the file's original extension.
"""


def estimate_openai_cost(
    deployment_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_prompt_tokens: int = 0,
) -> float:
    name = deployment_name.lower()
    if "6-sol" in name or "6_sol" in name:
        in_rate, cached_rate, out_rate = 0.00200, 0.00020, 0.01000
    elif "5.4-mini" in name or "5.4_mini" in name:
        in_rate, cached_rate, out_rate = 0.00075, 0.000075, 0.00450
    elif "5.4" in name:
        in_rate, cached_rate, out_rate = 0.00250, 0.00025, 0.01500
    else:
        in_rate, cached_rate, out_rate = 0.00250, 0.00125, 0.01000

    uncached_in = max(0, prompt_tokens - cached_prompt_tokens)
    return (
        (uncached_in / 1000.0) * in_rate
        + (cached_prompt_tokens / 1000.0) * cached_rate
        + (completion_tokens / 1000.0) * out_rate
    )


def compute_client_state_hash(
    deployment_name: str,
    tax_year: str,
    checklist_items: List[dict],
    sanitized_uploads: List[dict],
) -> str:
    # Exclude sp_unique_id from state_hash so Graph metadata refresh alone does not re-bill LLM
    hashable_uploads = [
        {k: v for k, v in u.items() if k != "sp_unique_id"}
        for u in sanitized_uploads
    ]
    payload = json.dumps(
        {
            "extraction_version": EXTRACTION_VERSION,
            "prompt_version": PROMPT_VERSION,
            "deployment": deployment_name,
            "tax_year": tax_year,
            "checklist": checklist_items,
            "uploads": hashable_uploads,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_uploads_compact(
    uploads: List[dict],
    total_budget: int = MAX_FOLDER_SNIPPET_CHARS,
) -> str:
    if not uploads:
        return "(No files uploaded)"

    snippets = [u.get("fallback_snippet") or "" for u in uploads]
    total_chars = sum(len(s) for s in snippets)

    if total_chars > total_budget:
        dynamic_floor = max(250, min(800, total_budget // max(1, len(snippets) * 2)))
        short_indices = {i for i, s in enumerate(snippets) if len(s) <= dynamic_floor}
        fixed_used = sum(len(snippets[i]) for i in short_indices)
        remaining_budget = max(
            dynamic_floor * max(1, len(snippets) - len(short_indices)),
            total_budget - fixed_used,
        )
        long_total = sum(len(snippets[i]) for i in range(len(snippets)) if i not in short_indices)

        allocated_snippets = []
        for i, s in enumerate(snippets):
            if i in short_indices or long_total == 0:
                allocated_snippets.append(s)
            else:
                cap = max(dynamic_floor, int(remaining_budget * (len(s) / long_total)))
                allocated_snippets.append(_truncate_head_tail(s, cap) if len(s) > cap else s)
        snippets = allocated_snippets

    blocks = []
    for idx, (u, snip) in enumerate(zip(uploads, snippets)):
        fp = u.get("file_path") or ""
        status = u.get("status") or ""
        safe_snip = snip.replace("=== FILE ", "== FILE ")
        blocks.append(f"=== FILE {idx} | {fp} | {status} ===\n{safe_snip}")
    return "\n\n".join(blocks)


def _enforce_original_extension(suggested: Optional[str], source_rel_path: Optional[str]) -> Optional[str]:
    if not suggested or not source_rel_path:
        return suggested
    base_src = source_rel_path
    if " -> " in base_src:
        base_src = base_src.split(" -> ", 1)[1]
    src_ext = Path(base_src).suffix
    if src_ext and Path(suggested).suffix.lower() != src_ext.lower():
        return str(Path(suggested).with_suffix(src_ext))
    return suggested


def _clean_preparer_note(note: Optional[str]) -> str:
    if not note:
        return ""
    cleaned = re.sub(r"\s+(?:of|in)\s+file_index\s+\d+", "", note, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\(file_index\s+\d+\)", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _is_actually_preliminary(file_path: str, snippet: str) -> bool:
    if "prelim" in file_path.lower():
        return True
    return bool(re.search(r"\bprelim(?:inary)?\b", snippet or "", re.IGNORECASE))


def _status_to_deterministic_flag(status_tag: str) -> Optional[str]:
    return {
        "ENCRYPTED_LOCKED": "Encrypted_Locked",
        "PRIOR_RETURN_COPY": "Prior_Return_Copy",
        "UNEXTRACTED_ZIP": "Unextracted_Zip",
        "UNSUPPORTED_FORMAT": "Unsupported_Format",
    }.get(status_tag)


def _default_bucket_for_flag(flag: Optional[str]) -> str:
    if flag in {"Prior_Return_Copy", "Current_Year_Return_Draft", "Unsupported_Format", "Unextracted_Zip"}:
        return "Ignore_Admin"
    return "Tax_Supporting"


def _deduplicate_suggested_filenames(
    normalized_slots: List[dict],
    deduped_extras: List[dict],
) -> None:
    seen: Dict[str, int] = {}

    def _unique_name(name: Optional[str]) -> Optional[str]:
        if not name:
            return name
        key = name.lower()
        count = seen.get(key, 0) + 1
        seen[key] = count
        if count == 1:
            return name
        p = Path(name)
        return f"{p.stem}_{count}{p.suffix}"

    for s in normalized_slots:
        if s.get("suggested_filename"):
            s["suggested_filename"] = _unique_name(s["suggested_filename"])
    for ex in deduped_extras:
        if ex.get("suggested_filename"):
            ex["suggested_filename"] = _unique_name(ex["suggested_filename"])


def _promote_standalone_matches(
    matched_refs: List[dict],
    uploads_by_path: Dict[str, dict],
) -> List[dict]:
    """
    If a matched reference points to a virtual email attachment (`...msg -> target.pdf`)
    and a standalone file with the same basename (`2026/BU Detail/target.pdf`) exists in
    the client's folder, promote the standalone file so `#page=N` deep-links work directly.
    """
    standalone_by_basename: Dict[str, dict] = {}
    for fp, u in uploads_by_path.items():
        if " -> " not in fp:
            base = Path(fp).name.lower()
            standalone_by_basename.setdefault(base, u)

    promoted: List[dict] = []
    seen = set()
    for m in matched_refs:
        rp = m["rel_path"]
        pg = m.get("page")
        uid = m.get("sp_unique_id")
        if " -> " in rp:
            att_base = Path(rp.rsplit(" -> ", 1)[-1].strip()).name.lower()
            standalone_u = standalone_by_basename.get(att_base)
            if standalone_u:
                rp = (standalone_u.get("file_path") or "").strip()
                uid = standalone_u.get("sp_unique_id")
        if (rp, pg) not in seen:
            seen.add((rp, pg))
            promoted.append({"rel_path": rp, "page": pg, "sp_unique_id": uid})
    return promoted


def _detect_core_tax_form_type(extra: dict) -> Optional[str]:
    """
    Returns the canonical form type (e.g. 'W2', '1099-INT', 'K-1', '1098') if an
    unmatched Tax_Supporting upload has no warning/blocker flag and matches a core
    tax document eligible for automatic upload-driven checklist slot promotion.
    """
    if (extra.get("preparer_bucket") or "").strip() != "Tax_Supporting":
        return None
    if extra.get("flag"):
        return None

    parts = [
        str(extra.get("detected_summary") or ""),
        str(extra.get("suggested_filename") or ""),
        str(extra.get("file_path") or ""),
    ]
    for ng in extra.get("mined_nuggets") or []:
        if isinstance(ng, dict):
            parts.append(f"{ng.get('label', '')}: {ng.get('value', '')}")

    haystack = " | ".join(parts)
    for canonical_type, pattern in AUTO_PROMOTE_FORM_PATTERNS:
        if pattern.search(haystack):
            return canonical_type
    return None


def validate_and_normalize_reconciliation(
    recon_dict: dict,
    checklist_items: List[dict],
    sanitized_uploads: List[dict],
    tax_year: str = "2026",
) -> dict:
    """
    Normalizes LLM output into canonical storage format:
      - Resolves `file_index` references into `{rel_path, page, sp_unique_id}` objects
      - Supports multi-file `matched_files` arrays per slot and page-level extra entries
        for multi-form "shoebox" PDFs
      - Preserves `mined_nuggets`, `blocker_severity`, and `preparer_bucket`
      - Guarantees 100% file accounting across `checklist_results` and `extra_or_unmatched_uploads`
      - Auto-promotes unmatched core tax forms (`W-2`, `1099-*`, `K-1`, `1098`, etc.) into
        `Matched` checklist slots (`origin='auto_promoted'`) with accurate `blocker_severity`
    """
    raw_slots = recon_dict.get("checklist_results") or []
    by_index: Dict[int, dict] = {}
    for slot in raw_slots:
        idx = slot.get("slot_index")
        if isinstance(idx, int) and idx not in by_index:
            by_index[idx] = slot

    uploads_by_idx = dict(enumerate(sanitized_uploads))
    uploads_by_path = {
        (u.get("file_path") or "").strip(): u
        for u in sanitized_uploads
        if (u.get("file_path") or "").strip()
    }
    normalized_slots = []
    assigned_whole_paths: Set[str] = set()
    assigned_page_keys: Set[Tuple[str, Optional[int]]] = set()
    used_single_form_page_keys = set()

    for item in checklist_items:
        idx = item["slot_index"]
        if idx not in by_index:
            normalized_slots.append(
                {
                    "slot_index": idx,
                    "expected_doc_type": item["sourceDocumentType"],
                    "checklist_text": item["text"],
                    "status": "Missing",
                    "blocker_severity": "Soft_Deduction",
                    "matched_files": [],
                    "superseded_files": [],
                    "suggested_filename": None,
                    "mined_nuggets": [],
                    "notes": "No matching document found.",
                    "origin": "organizer",
                }
            )
            continue

        slot = dict(by_index[idx])
        slot["slot_index"] = idx
        slot["expected_doc_type"] = item["sourceDocumentType"]
        slot["checklist_text"] = item["text"]
        slot["blocker_severity"] = slot.get("blocker_severity") or "Soft_Deduction"
        slot["origin"] = "organizer"

        matched_refs: List[dict] = []
        seen_slot_refs = set()
        for ref in slot.get("matched_files") or []:
            f_idx = ref.get("file_index") if isinstance(ref, dict) else None
            p_num = ref.get("page") if isinstance(ref, dict) else None
            if not isinstance(f_idx, int) or f_idx not in uploads_by_idx:
                continue
            src_u = uploads_by_idx[f_idx]
            base_fp = (src_u.get("file_path") or "").strip()
            if not base_fp:
                continue
            clean_page = p_num if isinstance(p_num, int) and p_num > 0 else None
            dedup_key = (base_fp, clean_page, item["slot_index"])
            if dedup_key in used_single_form_page_keys or (base_fp, clean_page) in seen_slot_refs:
                continue
            used_single_form_page_keys.add(dedup_key)
            seen_slot_refs.add((base_fp, clean_page))
            matched_refs.append(
                {
                    "rel_path": base_fp,
                    "page": clean_page,
                    "sp_unique_id": src_u.get("sp_unique_id"),
                }
            )

        clean_sups: List[dict] = []
        seen_sup_paths = set()
        matched_base_paths = {m["rel_path"] for m in matched_refs}
        for sup_idx in slot.get("superseded_file_indices") or []:
            if isinstance(sup_idx, int) and sup_idx in uploads_by_idx:
                sup_u = uploads_by_idx[sup_idx]
                s_fp = (sup_u.get("file_path") or "").strip()
                if s_fp and s_fp not in matched_base_paths and s_fp not in seen_sup_paths:
                    seen_sup_paths.add(s_fp)
                    clean_sups.append(
                        {
                            "rel_path": s_fp,
                            "sp_unique_id": sup_u.get("sp_unique_id"),
                        }
                    )

        # Swap if preliminary file was placed in matched_files while final file landed in superseded
        if matched_refs and clean_sups:
            first_fp = matched_refs[0]["rel_path"]
            first_u = uploads_by_path.get(first_fp, {})
            if _is_actually_preliminary(first_fp, first_u.get("fallback_snippet") or ""):
                for i_sup, sup_obj in enumerate(clean_sups):
                    sup_fp = sup_obj["rel_path"]
                    sup_u = uploads_by_path.get(sup_fp, {})
                    if not _is_actually_preliminary(sup_fp, sup_u.get("fallback_snippet") or ""):
                        old_prelim_obj = matched_refs[0]
                        matched_refs[0] = {
                            "rel_path": sup_fp,
                            "page": old_prelim_obj.get("page"),
                            "sp_unique_id": sup_obj.get("sp_unique_id"),
                        }
                        clean_sups[i_sup] = {
                            "rel_path": old_prelim_obj["rel_path"],
                            "sp_unique_id": old_prelim_obj.get("sp_unique_id"),
                        }
                        break

        if matched_refs:
            matched_refs = _promote_standalone_matches(matched_refs, uploads_by_path)

        if matched_refs:
            primary_fp = matched_refs[0]["rel_path"]
            slot["matched_files"] = matched_refs
            slot["suggested_filename"] = _enforce_original_extension(
                slot.get("suggested_filename"), primary_fp
            )

            any_prelim = any(
                _is_actually_preliminary(
                    m["rel_path"],
                    (uploads_by_path.get(m["rel_path"]) or {}).get("fallback_snippet") or "",
                )
                for m in matched_refs
            )
            if any_prelim:
                slot["status"] = "Partial"
                slot["blocker_severity"] = "Hard_Blocker"
                slot["notes"] = (
                    f"Preliminary statement uploaded; final {item['sourceDocumentType']} still needed."
                )
            elif slot.get("status") == "Partial" or "prelim" in (slot.get("notes") or "").lower():
                slot["status"] = "Matched"
                slot["notes"] = f"Matched to {tax_year} {item['sourceDocumentType']} ({primary_fp})."
            else:
                slot["notes"] = _clean_preparer_note(slot.get("notes"))

            for m in matched_refs:
                assigned_page_keys.add((m["rel_path"], m.get("page")))
                if m.get("page") is None:
                    assigned_whole_paths.add(m["rel_path"])
        else:
            if slot.get("status") in ("Matched", "Partial"):
                slot["status"] = "Missing"
            slot["matched_files"] = []
            slot["suggested_filename"] = None
            slot["notes"] = _clean_preparer_note(slot.get("notes")) or "No matching document found."

        # Sanitize mined_nuggets
        clean_nuggets = []
        for ng in slot.get("mined_nuggets") or []:
            if isinstance(ng, dict) and ng.get("label") and ng.get("value"):
                clean_nuggets.append(
                    {"label": str(ng["label"]).strip()[:40], "value": str(ng["value"]).strip()[:80]}
                )
        slot["mined_nuggets"] = clean_nuggets[:6]
        slot["superseded_files"] = clean_sups

        for sup_obj in clean_sups:
            assigned_whole_paths.add(sup_obj["rel_path"])
            assigned_page_keys.add((sup_obj["rel_path"], None))

        slot.pop("matched_file_index", None)
        slot.pop("matched_page", None)
        slot.pop("superseded_file_indices", None)
        normalized_slots.append(slot)

    # Extra / unmatched uploads (supports page-level entries for multi-form shoebox PDFs)
    raw_extras = recon_dict.get("extra_or_unmatched_uploads") or []
    deduped_extras = []
    seen_extra_keys: Set[Tuple[str, Optional[int]]] = set()
    covered_extra_paths: Set[str] = set()

    for ex in raw_extras:
        f_idx = ex.get("file_index")
        if not isinstance(f_idx, int) or f_idx not in uploads_by_idx:
            continue
        source_u = uploads_by_idx[f_idx]
        fp = (source_u.get("file_path") or "").strip()
        if not fp or fp in assigned_whole_paths:
            continue

        raw_page = ex.get("page")
        ex_page = raw_page if isinstance(raw_page, int) and raw_page > 0 else None
        # Only allow page-level extra entry when another page of the same PDF was matched to a slot
        file_has_page_match = any(p == fp and pg is not None for (p, pg) in assigned_page_keys)
        if not file_has_page_match:
            ex_page = None

        if (fp, ex_page) in assigned_page_keys or (fp, ex_page) in seen_extra_keys:
            continue

        det_flag = _status_to_deterministic_flag(source_u.get("status", ""))
        effective_flag = det_flag or ex.get("flag")
        bucket = ex.get("preparer_bucket") or _default_bucket_for_flag(effective_flag)
        if effective_flag in {"Prior_Return_Copy", "Current_Year_Return_Draft", "Unsupported_Format", "Unextracted_Zip"}:
            bucket = "Ignore_Admin"

        clean_nuggets = []
        for ng in ex.get("mined_nuggets") or []:
            if isinstance(ng, dict) and ng.get("label") and ng.get("value"):
                clean_nuggets.append(
                    {"label": str(ng["label"]).strip()[:40], "value": str(ng["value"]).strip()[:80]}
                )

        deduped_extras.append(
            {
                "file_path": fp,
                "page": ex_page,
                "sp_unique_id": source_u.get("sp_unique_id"),
                "preparer_bucket": bucket,
                "detected_summary": (ex.get("detected_summary") or "").strip() or f"Uploaded file ({fp})",
                "suggested_filename": _enforce_original_extension(ex.get("suggested_filename"), fp) or fp,
                "mined_nuggets": clean_nuggets[:4],
                "flag": effective_flag,
            }
        )
        seen_extra_keys.add((fp, ex_page))
        covered_extra_paths.add(fp)

    # Guarantee 100% file accounting
    all_assigned_paths = assigned_whole_paths | {p for (p, _) in assigned_page_keys}
    assigned_standalone_basenames = {
        Path(p).name.lower() for p in all_assigned_paths if " -> " not in p
    }
    for u in sanitized_uploads:
        u_fp = (u.get("file_path") or "").strip()
        if not u_fp or u_fp in all_assigned_paths or u_fp in covered_extra_paths:
            continue
        covered_extra_paths.add(u_fp)
        is_demoted_msg_dup = (
            " -> " in u_fp
            and Path(u_fp.rsplit(" -> ", 1)[-1].strip()).name.lower()
            in assigned_standalone_basenames
        )
        if is_demoted_msg_dup:
            att_name = u_fp.rsplit(" -> ", 1)[-1].strip()
            deduped_extras.append(
                {
                    "file_path": u_fp,
                    "page": None,
                    "sp_unique_id": u.get("sp_unique_id"),
                    "preparer_bucket": "Ignore_Admin",
                    "detected_summary": f"Duplicate copy ({att_name})",
                    "suggested_filename": att_name,
                    "mined_nuggets": [],
                    "flag": "Duplicate",
                }
            )
            continue
        orig_ext = Path(u.get("filename") or u_fp).suffix
        stem = re.sub(r"[^A-Za-z0-9]+", "", Path(u.get("filename") or u_fp).stem)[:32] or "Document"
        auto_flag = _status_to_deterministic_flag(u.get("status", ""))
        snip = re.sub(r"\[Page \d+\]\s*", "", (u.get("fallback_snippet") or "")).strip()
        preview = (snip[:110] + "...") if len(snip) > 110 else snip
        summary = (
            f"Extra upload ({u.get('filename') or u_fp}): {preview}"
            if preview
            else f"Extra uploaded file ({u.get('filename') or u_fp})"
        )
        deduped_extras.append(
            {
                "file_path": u_fp,
                "page": None,
                "sp_unique_id": u.get("sp_unique_id"),
                "preparer_bucket": _default_bucket_for_flag(auto_flag),
                "detected_summary": summary,
                "suggested_filename": f"{tax_year}_Extra_{stem}{orig_ext}",
                "mined_nuggets": [],
                "flag": auto_flag,
            }
        )

    # Automatic Upload-Driven Promotion: elevate unmatched core tax forms into Matched slots
    remaining_extras = []
    for ex in deduped_extras:
        detected_form = _detect_core_tax_form_type(ex)
        if detected_form is not None:
            summary_label = (ex.get("detected_summary") or Path(ex["file_path"]).name).strip()
            severity = "Hard_Blocker" if detected_form in HARD_BLOCKER_DOC_TYPES else "Soft_Deduction"
            normalized_slots.append(
                {
                    "slot_index": len(normalized_slots),
                    "expected_doc_type": detected_form,
                    "checklist_text": f"{summary_label} (Auto-Detected Upload)",
                    "status": "Matched",
                    "blocker_severity": severity,
                    "matched_files": [
                        {
                            "rel_path": ex["file_path"],
                            "page": ex.get("page"),
                            "sp_unique_id": ex.get("sp_unique_id"),
                        }
                    ],
                    "superseded_files": [],
                    "suggested_filename": ex.get("suggested_filename"),
                    "mined_nuggets": list(ex.get("mined_nuggets") or []),
                    "notes": f"Automatically promoted from uploaded {detected_form} document.",
                    "origin": "auto_promoted",
                }
            )
        else:
            remaining_extras.append(ex)
    deduped_extras = remaining_extras

    _deduplicate_suggested_filenames(normalized_slots, deduped_extras)

    matched_cnt = sum(1 for s in normalized_slots if s["status"] == "Matched")
    partial_cnt = sum(1 for s in normalized_slots if s["status"] == "Partial")
    missing_cnt = sum(1 for s in normalized_slots if s["status"] == "Missing")
    total_cnt = len(normalized_slots)
    tally_prefix = (
        f"Checklist status: {matched_cnt}/{total_cnt} matched"
        + (f", {partial_cnt} partial" if partial_cnt else "")
        + f", {missing_cnt} missing ({len(deduped_extras)} extra/unmatched upload(s)). "
    )
    llm_summary = (recon_dict.get("executive_summary") or "").strip()
    recon_dict["executive_summary"] = (
        llm_summary if llm_summary.startswith("Checklist status:") else (tally_prefix + llm_summary)
    )
    recon_dict["checklist_results"] = normalized_slots
    recon_dict["extra_or_unmatched_uploads"] = deduped_extras
    return recon_dict


def _parse_with_backoff(
    oa_client: OpenAI,
    deployment_name: str,
    messages: List[dict],
    max_completion_tokens: int = OPENAI_MAX_COMPLETION_TOKENS,
    max_retries: int = OPENAI_MAX_RETRIES,
):
    dep_lower = deployment_name.lower()
    is_reasoning_model = any(k in dep_lower for k in ("gpt-5", "gpt-6"))
    reasoning_effort = os.environ.get("AZURE_OPENAI_REASONING_EFFORT", "low").strip().lower()
    token_budget = max_completion_tokens

    for attempt in range(max_retries):
        try:
            kwargs = {
                "model": deployment_name,
                "messages": messages,
                "response_format": ClientReconciliationResult,
                "timeout": 180.0,
            }
            if is_reasoning_model:
                kwargs["max_completion_tokens"] = token_budget
                kwargs["reasoning_effort"] = reasoning_effort
            else:
                kwargs["max_tokens"] = token_budget
                kwargs["temperature"] = 0.0

            return oa_client.beta.chat.completions.parse(**kwargs)
        except LengthFinishReasonError:
            if token_budget < 32768:
                token_budget = 32768
                continue
            raise
        except RateLimitError as e:
            if attempt == max_retries - 1:
                raise
            wait_sec = 0.0
            resp = getattr(e, "response", None)
            if resp is not None:
                headers = getattr(resp, "headers", {}) or {}
                if "retry-after-ms" in headers:
                    try:
                        wait_sec = float(headers["retry-after-ms"]) / 1000.0
                    except ValueError:
                        pass
                elif "retry-after" in headers:
                    try:
                        wait_sec = float(headers["retry-after"])
                    except ValueError:
                        pass
            if wait_sec <= 0:
                m = re.search(r"try again in (\d+)\s*second", str(e), re.IGNORECASE)
                wait_sec = float(m.group(1)) if m else (15.0 * (attempt + 1))
            wait_sec += 2.0
            print(
                f"    [RATE LIMIT] Azure OpenAI TPM limit hit; sleeping {wait_sec:.1f}s "
                f"(attempt {attempt + 1}/{max_retries})..."
            )
            time.sleep(wait_sec)


def _partition_uploads_for_llm(
    sanitized_uploads: List[dict],
) -> Tuple[List[dict], List[Tuple[dict, str]]]:
    """
    Separates deterministic non-actionable files (filtered firm/prior-year stubs,
    unsupported binaries, unextracted zips, prior-year return copies, empty files,
    and exact same-name or email-embedded content duplicates) BEFORE sending to
    Azure OpenAI so large folders (300+ files) reconcile quickly without timing out.
    Uniquely named standalone files are always passed to OpenAI.
    """
    llm_candidates: List[dict] = []
    pre_ignored: List[Tuple[dict, str]] = []
    seen_content_keys = set()

    for u in sanitized_uploads:
        status = u.get("status") or ""
        fp = (u.get("file_path") or "").strip()
        fname = u.get("filename") or Path(fp).name
        snip = (u.get("fallback_snippet") or "").strip()

        if status == "FILTERED_SKIP":
            pre_ignored.append((u, snip or "Filtered by rule"))
            continue

        if status in {"UNSUPPORTED_FORMAT", "UNEXTRACTED_ZIP", "PRIOR_RETURN_COPY", "EMPTY_FILE"}:
            pre_ignored.append((u, f"Skipped ({status.lower().replace('_', ' ')})"))
            continue

        norm_snip = re.sub(r"\s+", " ", snip).strip()
        if len(norm_snip) >= 80:
            content_hash = hashlib.sha256(norm_snip.encode("utf-8")).hexdigest()
            is_email_att = " -> " in fp
            dedup_sig = (content_hash, "" if is_email_att else fname.lower())
            if dedup_sig in seen_content_keys:
                pre_ignored.append((u, f"Duplicate copy ({fname})"))
                continue
            seen_content_keys.add(dedup_sig)

        llm_candidates.append(u)

    return llm_candidates, pre_ignored


def reconcile_with_openai(
    oa_client: OpenAI,
    deployment_name: str,
    tax_year: str,
    checklist: dict,
    sanitized_uploads: List[dict],
) -> Tuple[dict, int, int, int]:
    # Sort standalone files before email-embedded attachments so standalone copies win dedup
    ordered_for_dedup = sorted(
        sanitized_uploads,
        key=lambda u: (1 if " -> " in (u.get("file_path") or "") else 0),
    )
    llm_uploads, pre_ignored = _partition_uploads_for_llm(ordered_for_dedup)

    p_tokens = 0
    c_tokens = 0
    cached_tokens = 0

    if not llm_uploads:
        raw_recon = {
            "checklist_results": [],
            "extra_or_unmatched_uploads": [],
            "executive_summary": (
                "No actionable tax documents uploaded yet."
                if checklist["items"]
                else "New client with no ProConnect checklist and no actionable documents uploaded yet."
            ),
        }
        validated_dict = validate_and_normalize_reconciliation(
            raw_recon, checklist["items"], llm_uploads, tax_year=tax_year
        )
    else:
        compact_uploads = _format_uploads_compact(llm_uploads)
        last_file_idx = len(llm_uploads) - 1
        last_slot_idx = len(checklist["items"]) - 1

        file_range_str = f"0..{last_file_idx}"
        slot_range_str = (
            f"0..{last_slot_idx}"
            if last_slot_idx >= 0
            else "NONE (new client with no ProConnect organizer; classify all uploads into extra_or_unmatched_uploads)"
        )

        dynamic_max_tokens = min(
            32768,
            max(OPENAI_MAX_COMPLETION_TOKENS, (len(checklist["items"]) + len(llm_uploads)) * 160),
        )

        user_prompt = f"""Tax Year: {tax_year}
File index range: {file_range_str}
Slot index range: {slot_range_str}

CHECKLIST ({tax_year}):
{json.dumps(checklist["items"], separators=(",", ":"))}

UPLOADED ARTIFACTS (NO PII):
{compact_uploads}"""

        messages = [
            {"role": "system", "content": RECONCILIATION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        completion = _parse_with_backoff(
            oa_client=oa_client,
            deployment_name=deployment_name,
            messages=messages,
            max_completion_tokens=dynamic_max_tokens,
        )

        message = completion.choices[0].message
        if getattr(message, "refusal", None):
            raise RuntimeError(f"Azure OpenAI refused request: {message.refusal}")

        parsed = message.parsed
        if parsed is None:
            raise RuntimeError("Azure OpenAI returned empty parsed response.")

        usage = getattr(completion, "usage", None)
        p_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        c_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
        p_details = getattr(usage, "prompt_tokens_details", None)
        cached_tokens = getattr(p_details, "cached_tokens", 0) if p_details else 0

        validated_dict = validate_and_normalize_reconciliation(
            parsed.model_dump(), checklist["items"], llm_uploads, tax_year=tax_year
        )

    # Merge deterministic pre-filtered Ignore_Admin items back for 100% file accounting
    existing_extra_paths = {ex["file_path"] for ex in validated_dict["extra_or_unmatched_uploads"]}
    for u, reason in pre_ignored:
        fp = (u.get("file_path") or "").strip()
        if not fp or fp in existing_extra_paths:
            continue
        existing_extra_paths.add(fp)
        validated_dict["extra_or_unmatched_uploads"].append(
            {
                "file_path": fp,
                "page": None,
                "sp_unique_id": u.get("sp_unique_id"),
                "preparer_bucket": "Ignore_Admin",
                "detected_summary": reason,
                "suggested_filename": u.get("filename") or Path(fp).name,
                "mined_nuggets": [],
                "flag": _status_to_deterministic_flag(u.get("status", ""))
                or ("Duplicate" if reason.startswith("Duplicate") else None),
            }
        )

    _deduplicate_suggested_filenames(
        validated_dict["checklist_results"], validated_dict["extra_or_unmatched_uploads"]
    )
    validated_dict["executive_summary"] = re.sub(
        r"\(\d+ extra/unmatched upload\(s\)\)",
        f"({len(validated_dict['extra_or_unmatched_uploads'])} extra/unmatched upload(s))",
        validated_dict["executive_summary"],
        count=1,
    )

    return validated_dict, p_tokens, c_tokens, cached_tokens


# =============================================================================
# QUEUE RESOLUTION & SINGLE-CLIENT PIPELINE EXECUTION
# =============================================================================
def select_target_qbo_ids(
    conn: sqlite3.Connection,
    tax_year: str,
    explicit_ids: List[str],
    drain_pa: bool = False,
    bootstrap_all: bool = False,
) -> List[Tuple[str, bool]]:
    """
    Returns ordered list of (qbo_id, is_pa_sweep) to process:
      - Explicit CLI IDs: processed directly (validated against `engaged_clients`)
      - Bootstrap mode: all imported `engaged_clients` for `tax_year` not yet in `client_reconciliations`
      - Queue mode (default cron):
          1) Always includes engaged clients where `refresh_pending = 1`
          2) If `drain_pa=True`, also includes engaged clients where `pa_event_pending = 1`
    """
    if explicit_ids:
        return [(str(qid).strip(), True) for qid in explicit_ids]

    if bootstrap_all:
        rows = conn.execute(
            """
            SELECT e.qbo_id
            FROM engaged_clients e
            INNER JOIN client_workflow w
              ON e.qbo_id = w.qbo_id AND e.tax_year = w.tax_year
            LEFT JOIN client_reconciliations r
              ON e.qbo_id = r.qbo_id AND e.tax_year = r.tax_year
            WHERE e.tax_year = ?
              AND w.lifecycle_stage != 'Filed_Archived'
              AND r.qbo_id IS NULL
            ORDER BY CAST(e.qbo_id AS INTEGER) ASC, e.qbo_id ASC
            """,
            (tax_year,),
        ).fetchall()
        return [(row["qbo_id"], True) for row in rows]

    if drain_pa:
        rows = conn.execute(
            """
            SELECT w.qbo_id, w.pa_event_pending
            FROM client_workflow w
            INNER JOIN engaged_clients e
              ON w.qbo_id = e.qbo_id AND w.tax_year = e.tax_year
            WHERE w.tax_year = ?
              AND w.lifecycle_stage != 'Filed_Archived'
              AND (w.refresh_pending = 1 OR w.pa_event_pending = 1)
            ORDER BY w.refresh_pending DESC, COALESCE(w.refresh_requested_at, w.pa_last_event_at) ASC
            """,
            (tax_year,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT w.qbo_id, w.pa_event_pending
            FROM client_workflow w
            INNER JOIN engaged_clients e
              ON w.qbo_id = e.qbo_id AND w.tax_year = e.tax_year
            WHERE w.tax_year = ?
              AND w.lifecycle_stage != 'Filed_Archived'
              AND w.refresh_pending = 1
            ORDER BY w.refresh_requested_at ASC
            """,
            (tax_year,),
        ).fetchall()

    return [(row["qbo_id"], bool(row["pa_event_pending"])) for row in rows]


def _refresh_cached_sp_ids_in_recon(
    recon_dict: dict, sanitized_uploads: List[dict]
) -> dict:
    """Updates sp_unique_id inside cached reconciliation JSON if Graph IDs were newly resolved."""
    uid_by_path = {
        (u.get("file_path") or "").strip(): u.get("sp_unique_id")
        for u in sanitized_uploads
        if u.get("sp_unique_id")
    }
    if not uid_by_path:
        return recon_dict

    for slot in recon_dict.get("checklist_results") or []:
        for mf in slot.get("matched_files") or []:
            uid = uid_by_path.get(mf.get("rel_path", ""))
            if uid:
                mf["sp_unique_id"] = uid
        for sup in slot.get("superseded_files") or []:
            uid = uid_by_path.get(sup.get("rel_path", ""))
            if uid:
                sup["sp_unique_id"] = uid

    for ex in recon_dict.get("extra_or_unmatched_uploads") or []:
        uid = uid_by_path.get(ex.get("file_path", ""))
        if uid:
            ex["sp_unique_id"] = uid

    return recon_dict


def process_single_client(
    qbo_id: str,
    tax_year: str,
    is_pa_sweep: bool,
    doc_root: Path,
    sp_mount: Path,
    store: MinerStateStore,
    di_client: DocumentIntelligenceClient,
    oa_client: OpenAI,
    deployment_name: str,
    graph_resolver: GraphSharePointResolver,
    force_extract: bool = False,
    force_llm: bool = False,
) -> None:
    t0 = time.time()
    print(f"\n=== Processing QBO Customer ID: {qbo_id} (Tax Year {tax_year}) ===")

    engaged = get_engaged_client(store.conn, qbo_id, tax_year)
    if not engaged:
        print(
            f"  [ERROR] QBO ID {qbo_id} has no imported signed engagement for tax year {tax_year} "
            f"(run uber_ingest_engagements.py first).",
            file=sys.stderr,
        )
        return

    # Guard against overwriting a locked historical return
    wf_row = store.conn.execute(
        "SELECT lifecycle_stage FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
        (qbo_id, tax_year),
    ).fetchone()
    if wf_row and wf_row["lifecycle_stage"] == "Filed_Archived" and not force_extract and not force_llm:
        print("  [SKIP] Client is locked in 'Filed_Archived' historical state.")
        store.clear_workflow_flags(qbo_id, tax_year, clear_pa=is_pa_sweep)
        return

    sp_folder = engaged["sp_folder"]
    client_name = engaged["client_name"]

    try:
        checklist = load_client_checklist(doc_root, qbo_id, client_name=client_name)
        client_name = checklist["client_name"] or client_name
        files = discover_client_files(
            sp_mount=sp_mount,
            sp_folder_name=sp_folder,
            tax_year=tax_year,
            graph_resolver=graph_resolver,
        )
    except Exception as e:
        print(f"  [ERROR] {e}")
        store.clear_workflow_flags(qbo_id, tax_year, clear_pa=is_pa_sweep, error_msg=str(e))
        return

    sanitized_artifacts = []
    total_new_di_pages = 0
    total_cached_di_pages = 0
    total_di_cost = 0.0
    files_cached = 0
    files_new = 0

    ordered_outcomes: List[Optional[Tuple[List[dict], int, int, float, str, Optional[dict]]]] = [
        None
    ] * len(files)

    print(f"  Client: {client_name} | Folder: {sp_folder} | Found {len(files)} item(s)")

    if files:
        workers = min(MAX_WORKERS, len(files))
        dedup = InFlightDeduplicator()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_to_idx = {
                pool.submit(
                    process_file_worker,
                    qbo_id,
                    tax_year,
                    f_item,
                    store,
                    di_client,
                    dedup,
                    force_extract,
                ): idx
                for idx, f_item in enumerate(files)
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                ordered_outcomes[idx] = future.result()

    for f_item, outcome in zip(files, ordered_outcomes):
        assert outcome is not None
        artifacts, new_pages, cached_pages, file_di_cost, status_label, pending_upsert = outcome
        if pending_upsert is not None:
            store.upsert_file_extraction(**pending_upsert)

        print(f"    -> [{status_label}] {f_item['rel_path']}")
        sanitized_artifacts.extend(artifacts)
        total_new_di_pages += new_pages
        total_cached_di_pages += cached_pages
        total_di_cost += file_di_cost
        if status_label.startswith("CACHED"):
            files_cached += 1
        else:
            files_new += 1

    active_paths = {f["rel_path"] for f in files if not f.get("skip_reason")}
    pruned_count = store.prune_deleted_files(qbo_id, tax_year, active_paths)
    if pruned_count:
        print(f"  Pruned {pruned_count} deleted file(s) from state cache.")

    last_upload_iso: Optional[str] = None
    active_mtimes = [f["mtime_ts"] for f in files if not f.get("skip_reason") and f.get("mtime_ts", 0) > 0]
    if active_mtimes:
        max_mtime = max(active_mtimes)
        last_upload_iso = datetime.datetime.fromtimestamp(
            max_mtime, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    state_hash = compute_client_state_hash(
        deployment_name, tax_year, checklist["items"], sanitized_artifacts
    )

    recon_dict = None
    p_tokens = 0
    c_tokens = 0
    cached_p_tokens = 0

    if not force_extract and not force_llm:
        recon_dict = store.get_cached_reconciliation(qbo_id, tax_year, state_hash)
        if recon_dict is not None:
            recon_dict = _refresh_cached_sp_ids_in_recon(recon_dict, sanitized_artifacts)
            print("  Reconciliation: [CACHED] No changes in files or checklist since last run.")

    if recon_dict is None:
        if not checklist["items"] and not sanitized_artifacts:
            print("  Reconciliation: [SKIP LLM] No ProConnect checklist and no uploaded documents found yet.")
            recon_dict = {
                "checklist_results": [],
                "extra_or_unmatched_uploads": [],
                "executive_summary": "Checklist status: 0/0 matched, 0 missing (0 extra/unmatched upload(s)). New client with no ProConnect checklist and no uploaded documents found yet.",
            }
        else:
            print(
                f"  Reconciling {len(sanitized_artifacts)} artifact(s) against "
                f"{len(checklist['items'])} checklist slot(s) via Azure OpenAI ({deployment_name})..."
            )
            try:
                recon_dict, p_tokens, c_tokens, cached_p_tokens = reconcile_with_openai(
                    oa_client=oa_client,
                    deployment_name=deployment_name,
                    tax_year=tax_year,
                    checklist=checklist,
                    sanitized_uploads=sanitized_artifacts,
                )
            except Exception as e:
                err_msg = f"OpenAI reconciliation failed: {e}"
                print(f"  [ERROR] {err_msg}")
                store.clear_workflow_flags(qbo_id, tax_year, clear_pa=is_pa_sweep, error_msg=err_msg)
                return

    recon_dict["checklist_source"] = checklist.get("checklist_source", "proconnect")
    recon_dict["entity_type"] = checklist.get("entity_type", "")

    readiness_tier = store.upsert_reconciliation(
        qbo_id=qbo_id,
        tax_year=tax_year,
        state_hash=state_hash,
        recon_dict=recon_dict,
        last_client_upload_at=last_upload_iso,
    )
    store.clear_workflow_flags(qbo_id, tax_year, clear_pa=is_pa_sweep, error_msg=None)

    elapsed = time.time() - t0
    oa_cost = estimate_openai_cost(deployment_name, p_tokens, c_tokens, cached_p_tokens)
    total_cost = total_di_cost + oa_cost
    matched_cnt = sum(1 for s in recon_dict["checklist_results"] if s["status"] == "Matched")
    total_cnt = len(recon_dict["checklist_results"])

    print(
        f"  Result: {matched_cnt}/{total_cnt} Matched [{readiness_tier}] | "
        f"Files: {files_new} new, {files_cached} cached | "
        f"DI Pages: {total_new_di_pages} new, {total_cached_di_pages} cached | "
        f"Cost: ${total_cost:.4f} | Time: {elapsed:.1f}s"
    )


# =============================================================================
# MAIN CLI ENTRYPOINT
# =============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Incremental read-only tax document miner & checklist reconciliation daemon."
    )
    parser.add_argument(
        "qbo_ids",
        nargs="*",
        help="Optional explicit QBO Customer IDs (if omitted, processes queued refresh/PA flags)",
    )
    parser.add_argument(
        "--year",
        default=None,
        help="Target tax year folder to scan (default: DEFAULT_TAX_YEAR)",
    )
    parser.add_argument(
        "--drain-pa",
        action="store_true",
        help="Also drain pa_event_pending=1 rows (used during scheduled daily/peak sweep)",
    )
    parser.add_argument(
        "--bootstrap-all",
        action="store_true",
        help="Scan all imported engaged_clients for tax_year not yet in client_reconciliations",
    )
    parser.add_argument(
        "--force-extract",
        action="store_true",
        help="Bypass file cache and re-extract all files via PyMuPDF / Azure Document Intelligence",
    )
    parser.add_argument(
        "--force-llm",
        action="store_true",
        help="Bypass reconciliation cache and re-run Azure OpenAI matching",
    )
    args = parser.parse_args()

    doc_root, sp_mount = validate_environment()
    tax_year = str(args.year or get_default_tax_year()).strip()

    conn = connect_db()
    store = MinerStateStore(conn)

    try:
        targets = select_target_qbo_ids(
            conn=conn,
            tax_year=tax_year,
            explicit_ids=args.qbo_ids,
            drain_pa=args.drain_pa,
            bootstrap_all=args.bootstrap_all,
        )

        if not targets:
            print(f"[{utc_now_iso()}] No pending clients to process for tax year {tax_year}.")
            return

        print(f"[{utc_now_iso()}] Processing {len(targets)} client(s) for tax year {tax_year}...")

        di_client = DocumentIntelligenceClient(
            endpoint=os.environ["AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT"],
            credential=AzureKeyCredential(os.environ["AZURE_DOCUMENT_INTELLIGENCE_KEY"]),
        )
        oa_client = OpenAI(
            base_url=f"{os.environ['AZURE_OPENAI_ENDPOINT'].rstrip('/')}/openai/v1/",
            api_key=os.environ["AZURE_OPENAI_API_KEY"],
        )
        deployment_name = os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME", "gpt-5.4")
        graph_resolver = GraphSharePointResolver()

        for qbo_id, is_pa_sweep in targets:
            process_single_client(
                qbo_id=qbo_id,
                tax_year=tax_year,
                is_pa_sweep=is_pa_sweep,
                doc_root=doc_root,
                sp_mount=sp_mount,
                store=store,
                di_client=di_client,
                oa_client=oa_client,
                deployment_name=deployment_name,
                graph_resolver=graph_resolver,
                force_extract=args.force_extract,
                force_llm=args.force_llm,
            )
    finally:
        conn.close()


if __name__ == "__main__":
    main()