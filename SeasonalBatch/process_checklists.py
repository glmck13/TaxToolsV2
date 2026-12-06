#!/usr/bin/env python3
"""
Process client tax checklists from Intuit ProConnect (optional via non-blocking stdin cURL)
with synthetic entity-template fallback from QBO Notes, generate formatted Excel workbooks,
and maintain SharePoint folders, sharing links, and sp_links.json.

Hybrid SharePoint backend:
  - Microsoft Graph API: folder creation, Excel uploads, and file deletion (--cleanup)
  - M365 CLI (`m365 spo folder sharinglink ...`): sharing link inspection, creation, and removal
"""

import argparse
import csv
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.parse

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation
import requests

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DOCUMENT_ROOT = Path(os.getenv("DOCUMENT_ROOT", str(BASE_DIR))).resolve()
TEMPLATE_DIR = DOCUMENT_ROOT / "checklist-templates"
CHECKLISTS_DIR = DOCUMENT_ROOT / "checklists"

DEFAULT_SITE_URL = os.getenv(
    "SITE_URL",
    "https://tarrantadvisors.sharepoint.com/sites/TarrantAdvisorsShare",
)
DEFAULT_DOC_LIBRARY = os.getenv("DOC_LIBRARY", "Shared Documents").strip("/") or "Shared Documents"

QBO_APIBASE = os.environ.get("QBO_APIBASE", "").rstrip("/")
QBO_REALMID = os.environ.get("QBO_REALMID", "")
QBO_ACCESS_TOKEN = os.environ.get("QBO_ACCESS_TOKEN", "")

ENTITY_TEMPLATE_MAP: Dict[str, str] = {
    "individual": "synthetic-individual.json",
    "sm_llc": "synthetic-individual.json",
    "s_corp": "synthetic-s-corp.json",
    "partnership": "synthetic-partnership.json",
    "c_corp": "synthetic-c-corp.json",
    "organization": "synthetic-c-corp.json",
    "non_profit": "synthetic-non-profit.json",
    "trust": "synthetic-trust.json",
    "estate": "synthetic-trust.json",
}

CANONICAL_ENTITY_MAP: Dict[str, str] = {
    "individual": "individual",
    "sm_llc": "sm_llc",
    "s_corp": "s_corp",
    "partnership": "partnership",
    "c_corp": "c_corp",
    "organization": "organization",
    "non_profit": "non_profit",
    "trust": "trust",
    "estate": "trust",
}

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
HOST_BASE = "https://proconnect.intuit.com"
RETURN_BASE = "https://ito-return-platform-prod-usw2-api.intuit.com"
DOC_BASE = "https://ito-doc-management-prod-usw2-api.intuit.com"


def _default_etc_file(filename: str) -> Path:
    etc_candidate = DOCUMENT_ROOT / "etc" / filename
    return etc_candidate if etc_candidate.exists() else (DOCUMENT_ROOT / filename)


CSV_PATH = _default_etc_file("qbosp.csv")
SP_LINKS_PATH = _default_etc_file("sp_links.json")


# ---------------------------------------------------------------------------
# Non-blocking STDIN cURL Parser
# ---------------------------------------------------------------------------

def read_stdin_nonblocking() -> str:
    """Read any immediately available data from stdin without blocking."""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        return ""

    readable, _, _ = select.select([fd], [], [], 0.0)
    if not readable:
        return ""

    orig_blocking = os.get_blocking(fd)
    chunks: List[bytes] = []
    try:
        os.set_blocking(fd, False)
        while True:
            try:
                data = os.read(fd, 65536)
                if not data:
                    break
                chunks.append(data)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                raise
    finally:
        try:
            os.set_blocking(fd, orig_blocking)
        except OSError:
            pass

    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def parse_curl_headers(curl_text: str) -> Dict[str, str]:
    """Extract HTTP headers (-H / --header / -b / --cookie) from a cURL string."""
    headers: Dict[str, str] = {}
    if not curl_text:
        return headers

    cleaned = curl_text.replace("\\\n", " ").replace("\\\r\n", " ")
    try:
        tokens = shlex.split(cleaned)
    except ValueError as exc:
        print(f"[WARNING] Failed to parse cURL input via shlex: {exc}", file=sys.stderr)
        return headers

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            hdr = tokens[i + 1]
            if ":" in hdr:
                k, v = hdr.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            i += 2
        elif tok in ("-b", "--cookie") and i + 1 < len(tokens):
            headers["cookie"] = tokens[i + 1]
            i += 2
        else:
            i += 1
    return headers


# ---------------------------------------------------------------------------
# QuickBooks Online (QBO) Client
# ---------------------------------------------------------------------------

class QBOClient:
    def __init__(self):
        self.base_url = QBO_APIBASE or "https://quickbooks.api.intuit.com"
        self.realm_id = QBO_REALMID
        self.access_token = QBO_ACCESS_TOKEN
        self._customer_cache: Dict[str, Dict[str, Any]] = {}

    def _headers(self) -> Dict[str, str]:
        if not self.access_token:
            raise RuntimeError("QBO_ACCESS_TOKEN is not set in environment.")
        if not self.realm_id:
            raise RuntimeError("QBO_REALMID is not set in environment.")
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity"
        }

    def prefetch_all_customers(self) -> None:
        """Load all QBO customers in paginated queries to avoid N+1 API roundtrips."""
        headers = self._headers()
        start_pos = 1
        page_size = 1000
        while True:
            query = f"SELECT * FROM Customer STARTPOSITION {start_pos} MAXRESULTS {page_size}"
            url = f"{self.base_url}/company/{self.realm_id}/query?query={urllib.parse.quote(query)}"
            resp = requests.get(url, headers=headers, timeout=30)
            if resp.status_code != 200:
                print(f"[WARNING] QBO bulk customer query failed ({resp.status_code}): {resp.text}")
                break

            customers = resp.json().get("QueryResponse", {}).get("Customer", [])
            for cust in customers:
                cid = str(cust.get("Id", ""))
                if cid:
                    self._customer_cache[cid] = cust

            if len(customers) < page_size:
                break
            start_pos += page_size

        print(f"[INFO] Loaded {len(self._customer_cache)} QBO customer records into cache.")

    def get_customer(self, qbo_id: str) -> Optional[Dict[str, Any]]:
        if qbo_id in self._customer_cache:
            return self._customer_cache[qbo_id]

        url = f"{self.base_url}/company/{self.realm_id}/customer/{qbo_id}"
        resp = requests.get(url, headers=self._headers(), timeout=30)
        if resp.status_code != 200:
            print(f"[WARNING] QBO customer {qbo_id} lookup failed ({resp.status_code}): {resp.text}")
            return None
        cust = resp.json().get("Customer")
        if cust:
            self._customer_cache[qbo_id] = cust
        return cust


def parse_qbo_profile(customer: Optional[Dict[str, Any]]) -> Tuple[str, List[str], str]:
    """
    Parse QBO Customer record to extract:
      - canonical entity_type (default 'individual')
      - unique list of client/signer email addresses
      - display_name
    """
    if not customer:
        return "individual", [], ""

    display_name = customer.get("DisplayName", "").strip()
    emails: List[str] = []
    seen: Set[str] = set()

    def _add_email(raw: Optional[str]) -> None:
        if not raw:
            return
        for part in re.split(r"[,;]+", raw):
            addr = part.strip()
            if addr and "@" in addr and addr.lower() not in seen:
                seen.add(addr.lower())
                emails.append(addr)

    _add_email(customer.get("PrimaryEmailAddr", {}).get("Address"))

    entity_type = "individual"
    notes_raw = (customer.get("Notes") or "").strip()
    if notes_raw:
        try:
            notes_json = json.loads(notes_raw)
            if isinstance(notes_json, str):
                notes_json = json.loads(notes_json)
            if isinstance(notes_json, dict):
                raw_entity = re.sub(r"[\s-]+", "_", str(notes_json.get("entity", "")).strip().lower())
                if raw_entity in CANONICAL_ENTITY_MAP:
                    entity_type = CANONICAL_ENTITY_MAP[raw_entity]

                signers = notes_json.get("signers")
                if isinstance(signers, list):
                    for s in signers:
                        if isinstance(s, dict):
                            _add_email(s.get("email"))
        except json.JSONDecodeError:
            m = re.search(r'"entity"\s*:\s*"([^"]+)"', notes_raw, re.IGNORECASE)
            if m:
                raw_entity = re.sub(r"[\s-]+", "_", m.group(1).strip().lower())
                if raw_entity in CANONICAL_ENTITY_MAP:
                    entity_type = CANONICAL_ENTITY_MAP[raw_entity]
            for found in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", notes_raw):
                _add_email(found)

    return entity_type, emails, display_name


# ---------------------------------------------------------------------------
# Intuit ProConnect Client (Optional when stdin cURL headers exist)
# ---------------------------------------------------------------------------

class ProConnectClient:
    def __init__(self, headers: Dict[str, str]):
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "User-Agent": headers.get(
                "user-agent",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
            ),
            "Origin": HOST_BASE,
            "Referer": f"{HOST_BASE}/",
        })
        for k in (
            "authorization",
            "cookie",
            "intuit_tid",
            "intuit_originating_ip",
            "x-intuit-auth",
            "x-intuit-realm-id",
            "x-client-version",
        ):
            if k in headers:
                self.session.headers[k] = headers[k]

        self.realm_id = self._extract_realm_id(headers)
        self.active = bool(headers.get("authorization"))

    @staticmethod
    def _extract_realm_id(headers: Dict[str, str]) -> Optional[str]:
        if "x-intuit-realm-id" in headers:
            return headers["x-intuit-realm-id"]
        for key in ("referer", "cookie"):
            val = headers.get(key, "")
            m = re.search(r"realm[Ii]d[=:/](\d+)", val)
            if m:
                return m.group(1)
        return QBO_REALMID or None

    def get_returns(self, tax_year: str) -> List[Dict[str, Any]]:
        if not self.active:
            return []
        url = f"{RETURN_BASE}/v1/returns/filter/{tax_year}"
        req_headers = {"x-intuit-realm-id": self.realm_id} if self.realm_id else {}

        try:
            resp = self.session.post(url, json={}, headers=req_headers, timeout=30)
        except requests.RequestException as exc:
            print(f"[WARNING] ProConnect returns request error: {exc}; disabling ProConnect fetches.")
            self.active = False
            return []

        if resp.status_code in (401, 403):
            print("[WARNING] ProConnect token unauthorized/expired (401/403); falling back to local/synthetic checklists.")
            self.active = False
            return []
        if resp.status_code != 200:
            print(f"[WARNING] ProConnect returns fetch failed ({resp.status_code}); falling back to local/synthetic checklists.")
            self.active = False
            return []

        data = resp.json()
        if isinstance(data, list):
            return data
        return data.get("returns", data.get("items", []))

    def get_checklist(self, return_id: str, tax_year: str) -> Optional[Dict[str, Any]]:
        if not self.active:
            return None
        url = f"{DOC_BASE}/v1/doc-checklist/{return_id}?currentYear={tax_year}"
        req_headers = {"x-intuit-realm-id": self.realm_id} if self.realm_id else {}

        try:
            resp = self.session.get(url, headers=req_headers, timeout=30)
        except requests.RequestException as exc:
            print(f"[WARNING] ProConnect checklist error for return {return_id}: {exc}")
            return None

        if resp.status_code in (401, 403):
            print("[WARNING] ProConnect token expired mid-run; disabling further ProConnect fetches.")
            self.active = False
            return None
        if resp.status_code != 200:
            return None
        return resp.json()


# ---------------------------------------------------------------------------
# Checklist Resolution (Local -> ProConnect -> Synthetic Template)
# ---------------------------------------------------------------------------

def get_checklist_source_documents(checklist_data: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract the canonical `checklist.sourceDocuments` list."""
    if not isinstance(checklist_data, dict):
        return []
    checklist_obj = checklist_data.get("checklist")
    if isinstance(checklist_obj, dict) and isinstance(checklist_obj.get("sourceDocuments"), list):
        return checklist_obj["sourceDocuments"]
    return []


def has_valid_checklist_items(checklist_data: Optional[Dict[str, Any]]) -> bool:
    for entry in get_checklist_source_documents(checklist_data):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("text") or "").strip():
            return True
        if isinstance(entry.get("items"), list) and len(entry["items"]) > 0:
            return True
    return False


def build_synthetic_checklist(
    qbo_id: str,
    client_name: str,
    entity_type: str,
    tax_year: str,
) -> Dict[str, Any]:
    """
    Build a synthetic checklist JSON from `$DOCUMENT_ROOT/checklist-templates/{template_filename}`
    with the canonical `checklist.sourceDocuments` structure.
    """
    canonical_entity = CANONICAL_ENTITY_MAP.get(entity_type, "individual")
    template_filename = ENTITY_TEMPLATE_MAP[canonical_entity]
    template_path = TEMPLATE_DIR / template_filename

    if not template_path.is_file():
        raise FileNotFoundError(
            f"Synthetic checklist template not found at '{template_path}' (entity_type='{canonical_entity}')."
        )

    template_data = json.loads(template_path.read_text(encoding="utf-8"))
    if not isinstance(template_data, dict) or not isinstance(template_data.get("checklist"), dict):
        raise ValueError(
            f"Synthetic checklist template '{template_path}' must contain a 'checklist' object."
        )

    raw_docs = template_data["checklist"].get("sourceDocuments")
    if not isinstance(raw_docs, list):
        raise ValueError(
            f"Synthetic checklist template for entity_type='{canonical_entity}' is missing 'sourceDocuments'."
        )

    normalized_docs = [
        {
            "sourceDocumentType": str(item.get("sourceDocumentType") or "other").strip(),
            "text": str(item.get("text") or "").strip(),
        }
        for item in raw_docs
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ]

    if not normalized_docs:
        raise ValueError(
            f"Synthetic checklist template for entity_type='{canonical_entity}' yielded 0 valid items."
        )

    return {
        "qbo_id": str(qbo_id),
        "client_name": client_name,
        "returnId": str(template_data.get("returnId") or template_filename.removesuffix(".json")),
        "return_name": f"{tax_year} {canonical_entity.upper()} Return",
        "checklist_source": "synthetic",
        "entity_type": canonical_entity,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checklist": {
            "sourceDocuments": normalized_docs,
        },
    }


def _write_json_atomic(target_path: Path, payload: Dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(target_path)


def resolve_checklist_for_client(
    qbo_id: str,
    client_name: str,
    entity_type: str,
    tax_year: str,
    checklists_dir: Path,
    proconnect_id: Optional[str],
    pc_client: Optional[ProConnectClient],
    dry_run: bool = False,
) -> Tuple[Dict[str, Any], str, bool]:
    """
    Resolve a client's checklist JSON:
      1. Load existing `checklists/{qbo_id}.json` if present and valid.
      2. If ProConnect is active on stdin and no ProConnect checklist is saved yet
         (either missing file or upgrading an existing `synthetic` checklist), fetch from ProConnect.
      3. Never overwrite an existing checklist with a synthetic one; only generate synthetic
         when no valid checklist exists on disk.
    Returns (checklist_dict, source_label, file_changed).
    """
    local_path = checklists_dir / f"{qbo_id}.json"
    existing: Optional[Dict[str, Any]] = None
    existing_source = ""

    if local_path.exists():
        try:
            parsed = json.loads(local_path.read_text(encoding="utf-8"))
            if has_valid_checklist_items(parsed):
                existing = parsed
                existing_source = str(parsed.get("checklist_source") or "proconnect").strip().lower()
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[WARNING] Could not read existing {local_path.name}: {exc}")

    # Upgrade missing or synthetic checklist if live ProConnect session is active
    if pc_client and pc_client.active and proconnect_id and existing_source != "proconnect":
        pc_raw = pc_client.get_checklist(proconnect_id, tax_year)
        if isinstance(pc_raw, dict):
            raw_docs = (
                pc_raw.get("checklist", {}).get("sourceDocuments")
                if isinstance(pc_raw.get("checklist"), dict)
                else pc_raw.get("sourceDocuments")
            )
            normalized_pc: Dict[str, Any] = {
                "qbo_id": str(qbo_id),
                "client_name": client_name,
                "returnId": str(pc_raw.get("returnId") or proconnect_id),
                "return_name": str(pc_raw.get("return_name") or f"{tax_year} {entity_type.upper()} Return"),
                "checklist_source": "proconnect",
                "entity_type": entity_type,
                "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "checklist": {
                    "sourceDocuments": raw_docs if isinstance(raw_docs, list) else [],
                },
            }
            if has_valid_checklist_items(normalized_pc):
                if dry_run:
                    print(f"  [DRY RUN] Would save ProConnect checklist -> {local_path}")
                else:
                    _write_json_atomic(local_path, normalized_pc)
                return normalized_pc, "proconnect (fetched)", True

    if existing is not None:
        return existing, f"existing ({existing_source})", False

    # Synthetic fallback only when no valid checklist exists on disk
    synthetic_data = build_synthetic_checklist(
        qbo_id=qbo_id,
        client_name=client_name,
        entity_type=entity_type,
        tax_year=tax_year,
    )
    if dry_run:
        print(f"  [DRY RUN] Would stage synthetic checklist ({entity_type}) -> {local_path}")
    else:
        _write_json_atomic(local_path, synthetic_data)
    return synthetic_data, f"synthetic ({entity_type})", True


# ---------------------------------------------------------------------------
# Excel Checklist Generator (Styled Layout with Dropdowns & Color Rules)
# ---------------------------------------------------------------------------

def clean_item_text(text: str) -> str:
    """Strips boilerplate instruction prefixes from document requests."""
    if not text:
        return ""
    pattern = r"^(?:Please\s+)?(?:upload|provide|submit|share)(?:\s+all|\s+your|\s+us)?\s+"
    return re.sub(pattern, "", str(text), flags=re.IGNORECASE).strip()


def generate_excel_checklist(
    checklist_data: Dict[str, Any],
    output_path: Path,
    client_name: str,
    tax_year: str,
) -> None:
    """Generates an Excel checklist workbook matching the styled layout with conditional dropdown formatting."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Document Checklist"
    ws.views.sheetView[0].showGridLines = True

    resolved_client = str(client_name or checklist_data.get("client_name") or "Unknown Client")

    font_title = Font(name="Segoe UI", size=16, bold=True, color="1E3A8A")
    font_label_bold = Font(name="Segoe UI", size=10, bold=True, color="0F172A")
    font_label_regular = Font(name="Segoe UI", size=10, color="0F172A")
    font_inst = Font(name="Segoe UI", size=10, color="1E3A8A")
    font_cat = Font(name="Segoe UI", size=11, bold=True, color="334155")
    font_tbl_header = Font(name="Segoe UI", size=10, bold=True, color="0F172A")
    font_data = Font(name="Calibri", size=11, color="000000")

    fill_label = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    fill_inst = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
    fill_cat = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    fill_tbl_header = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    border_side = Side(border_style="thin", color="CBD5E1")
    border_all = Border(left=border_side, right=border_side, top=border_side, bottom=border_side)

    align_center = Alignment(horizontal="center", vertical="center")
    align_left = Alignment(horizontal="left", vertical="center")

    dv = DataValidation(type="list", formula1='"Pending, Completed"', allow_blank=True)
    ws.add_data_validation(dv)

    ws["A1"] = "Client Tax Document Checklist"
    ws["A1"].font = font_title

    ws.merge_cells("B3:D3")
    ws["A3"] = "Client Name"
    ws["A3"].font = font_label_bold
    ws["A3"].fill = fill_label
    ws["A3"].border = border_all

    ws["B3"] = resolved_client
    ws["B3"].font = font_label_regular
    for col in range(2, 5):
        ws.cell(row=3, column=col).border = border_all

    ws.merge_cells("A5:D5")
    inst_cell = ws["A5"]
    inst_cell.value = (
        "Instructions: Please gather the requested tax documents listed below. "
        "Update status to Completed as you collect each item and submit supporting files to your tax preparer."
    )
    inst_cell.font = font_inst
    inst_cell.fill = fill_inst
    inst_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[5].height = 28

    source_docs = get_checklist_source_documents(checklist_data)

    # Group flat sourceDocumentType entries and/or pre-grouped category entries cleanly
    categories: Dict[str, List[Dict[str, Any]]] = {}
    for entry in source_docs:
        if not isinstance(entry, dict):
            continue
        if "items" in entry and isinstance(entry.get("items"), list):
            cat_name = str(entry.get("category") or entry.get("name") or "OTHER").upper()
            for sub in entry["items"]:
                if isinstance(sub, dict):
                    categories.setdefault(cat_name, []).append(sub)
        else:
            doc_type = str(entry.get("sourceDocumentType") or "Other").upper()
            categories.setdefault(doc_type, []).append(entry)

    item_counter = 1
    r = 7
    status_cells: List[str] = []

    for category, docs in categories.items():
        if not docs:
            continue

        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        cat_cell = ws.cell(row=r, column=1, value=f"Category: {category}")
        cat_cell.font = font_cat
        cat_cell.fill = fill_cat
        cat_cell.alignment = align_center
        ws.row_dimensions[r].height = 24
        r += 1

        headers_def = [
            ("Status", align_center),
            ("#", align_center),
            ("Document Requested", align_left),
            ("Notes / Comments", align_left),
        ]

        for col_idx, (h_text, h_align) in enumerate(headers_def, 1):
            cell = ws.cell(row=r, column=col_idx, value=h_text)
            cell.font = font_tbl_header
            cell.fill = fill_tbl_header
            cell.border = border_all
            cell.alignment = h_align
        ws.row_dimensions[r].height = 20
        r += 1

        for doc in docs:
            raw_text = (
                doc.get("text")
                or doc.get("description")
                or doc.get("title")
                or doc.get("label")
                or doc.get("formName")
                or ""
            )
            display_text = clean_item_text(raw_text)
            is_done = bool(doc.get("isProvided")) or str(doc.get("status") or "").upper() in ("PROVIDED", "COMPLETED")
            status_val = "Completed" if is_done else "Pending"
            notes_val = doc.get("payerName") or doc.get("notes") or doc.get("detail") or None

            c1 = ws.cell(row=r, column=1, value=status_val)
            c1.font = font_data
            c1.alignment = align_center
            c1.border = border_all
            dv.add(c1)
            status_cells.append(f"A{r}")

            c2 = ws.cell(row=r, column=2, value=item_counter)
            c2.font = font_data
            c2.alignment = align_center
            c2.border = border_all

            c3 = ws.cell(row=r, column=3, value=display_text)
            c3.font = font_data
            c3.alignment = align_left
            c3.border = border_all

            c4 = ws.cell(row=r, column=4, value=notes_val)
            c4.font = font_data
            c4.alignment = align_left
            c4.border = border_all

            ws.row_dimensions[r].height = 20
            item_counter += 1
            r += 1

        r += 1

    # Apply Conditional Color Rules to Status Column
    if status_cells:
        cf_range = f"A8:A{r}"

        fill_pending = PatternFill(start_color="FFEDD5", end_color="FFEDD5", fill_type="solid")
        font_pending = Font(name="Calibri", size=11, bold=True, color="9A3412")
        rule_pending = CellIsRule(operator="equal", formula=['"Pending"'], fill=fill_pending, font=font_pending)

        fill_completed = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
        font_completed = Font(name="Calibri", size=11, bold=True, color="166534")
        rule_completed = CellIsRule(operator="equal", formula=['"Completed"'], fill=fill_completed, font=font_completed)

        ws.conditional_formatting.add(cf_range, rule_pending)
        ws.conditional_formatting.add(cf_range, rule_completed)

    ws.column_dimensions["A"].width = 16.0
    ws.column_dimensions["B"].width = 8.0
    ws.column_dimensions["C"].width = 65.0
    ws.column_dimensions["D"].width = 30.0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))


# ---------------------------------------------------------------------------
# Hybrid SharePoint Manager (Graph API + M365 CLI for Sharing Links)
# ---------------------------------------------------------------------------

class SharePointHybridManager:
    def __init__(self, site_url: str, doc_library: str = DEFAULT_DOC_LIBRARY, dry_run: bool = False):
        self.site_url = site_url.rstrip("/")
        self.doc_library = doc_library.strip("/") or "Shared Documents"
        self.dry_run = dry_run
        self.graph_token = os.getenv("GRAPH_TOKEN", "").strip()
        self.drive_id = os.getenv("SP_DRIVE_ID", "").strip()
        self._drive_resolved = False

    def _graph_headers(self, content_type: Optional[str] = "application/json") -> Dict[str, str]:
        if not self.graph_token:
            raise RuntimeError("GRAPH_TOKEN is not set in environment.")
        headers = {"Authorization": f"Bearer {self.graph_token}"}
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def ensure_drive_id(self) -> str:
        """Return SP_DRIVE_ID from env, or resolve it once from SITE_URL via Microsoft Graph."""
        if self.drive_id:
            return self.drive_id
        if self.dry_run and not self.graph_token:
            self.drive_id = "DRY_RUN_DRIVE_ID"
            print("[INFO] Dry-run without GRAPH_TOKEN; simulating SharePoint drive lookup.")
            return self.drive_id
        if self._drive_resolved:
            raise RuntimeError("Could not resolve SharePoint Drive ID from SITE_URL.")

        self._drive_resolved = True
        parsed = urllib.parse.urlparse(self.site_url)
        hostname = parsed.netloc
        site_path = parsed.path.rstrip("/")
        site_api = (
            f"{GRAPH_BASE}/sites/{hostname}:{site_path}:/drive"
            if site_path
            else f"{GRAPH_BASE}/sites/{hostname}/drive"
        )

        resp = requests.get(site_api, headers=self._graph_headers(), timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Graph drive resolution failed ({resp.status_code}): {resp.text}")
        self.drive_id = resp.json()["id"]
        print(f"[INFO] Resolved Graph SP_DRIVE_ID={self.drive_id} from {self.site_url}")
        return self.drive_id

    @staticmethod
    def _drive_relative_path(sp_folder: str) -> str:
        """Path relative to the document library root (used by Graph /drives/{id}/root:/...)."""
        clean = urllib.parse.unquote(sp_folder).strip("/")
        for prefix in ("Shared Documents/", "Documents/"):
            if clean.startswith(prefix):
                return clean[len(prefix):]
        if clean in ("Shared Documents", "Documents"):
            return ""
        return clean

    def _site_relative_folder(self, sp_folder: str) -> str:
        """
        Site-relative folder path including the document library root
        (e.g. '/Shared Documents/Client Folder'), required by `m365 spo folder sharinglink`
        and `Doc.aspx?sourcedoc=...`.
        """
        drive_rel = self._drive_relative_path(sp_folder)
        if not drive_rel:
            return f"/{self.doc_library}"
        return f"/{self.doc_library}/{drive_rel}"

    @staticmethod
    def _encode_graph_path(rel_path: str) -> str:
        parts = [urllib.parse.quote(p, safe="") for p in rel_path.strip("/").split("/") if p]
        return "/".join(parts)

    def graph_item_exists(self, rel_path: str) -> Optional[Dict[str, Any]]:
        if self.dry_run and not self.graph_token:
            return None

        drive_id = self.ensure_drive_id()
        encoded = self._encode_graph_path(rel_path)
        url = (
            f"{GRAPH_BASE}/drives/{drive_id}/root"
            if not encoded
            else f"{GRAPH_BASE}/drives/{drive_id}/root:/{encoded}"
        )
        resp = requests.get(url, headers=self._graph_headers(), timeout=30)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 404:
            return None
        raise RuntimeError(f"Graph GET item '{rel_path}' failed ({resp.status_code}): {resp.text}")

    def ensure_folder(self, sp_folder: str, subfolder: Optional[str] = None) -> bool:
        """Ensure `sp_folder` and optional `subfolder` exist via Microsoft Graph."""
        base_rel = self._drive_relative_path(sp_folder)
        target_rel = f"{base_rel}/{subfolder}".strip("/") if subfolder else base_rel

        if self.graph_item_exists(target_rel) is not None:
            return True

        if self.dry_run:
            print(f"  [DRY RUN] Would create SharePoint folder via Graph: /{target_rel}")
            return True

        segments = [s for s in target_rel.split("/") if s]
        drive_id = self.ensure_drive_id()
        current_rel = ""
        for seg in segments:
            parent_rel = current_rel
            current_rel = f"{current_rel}/{seg}".strip("/")
            if self.graph_item_exists(current_rel) is not None:
                continue

            post_url = (
                f"{GRAPH_BASE}/drives/{drive_id}/root/children"
                if not parent_rel
                else f"{GRAPH_BASE}/drives/{drive_id}/root:/{self._encode_graph_path(parent_rel)}:/children"
            )
            payload = {
                "name": seg,
                "folder": {},
                "@microsoft.graph.conflictBehavior": "fail",
            }
            resp = requests.post(post_url, headers=self._graph_headers(), json=payload, timeout=30)
            if resp.status_code not in (200, 201, 409):
                print(f"  [ERROR] Graph folder create failed for '{current_rel}' ({resp.status_code}): {resp.text}")
                return False

        return True

    def upload_file_graph(self, local_file: Path, sp_folder: str, subfolder: str, filename: str) -> Optional[str]:
        """Upload `local_file` to `{sp_folder}/{subfolder}/{filename}` via Microsoft Graph."""
        base_rel = self._drive_relative_path(sp_folder)
        dest_rel = f"{base_rel}/{subfolder}/{filename}".strip("/")

        if self.dry_run:
            print(f"  [DRY RUN] Would upload '{local_file.name}' via Graph -> /{dest_rel}")
            return self._build_doc_edit_url(sp_folder, subfolder, filename)

        if not self.ensure_folder(sp_folder, subfolder):
            return None

        drive_id = self.ensure_drive_id()
        put_url = f"{GRAPH_BASE}/drives/{drive_id}/root:/{self._encode_graph_path(dest_rel)}:/content"
        content = local_file.read_bytes()

        resp = requests.put(
            put_url,
            headers=self._graph_headers(
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
            data=content,
            timeout=60,
        )
        if resp.status_code not in (200, 201):
            print(f"  [ERROR] Graph upload failed for '{dest_rel}' ({resp.status_code}): {resp.text}")
            return None

        return self._build_doc_edit_url(sp_folder, subfolder, filename)

    def delete_file_graph(self, sp_folder: str, subfolder: str, filename: str) -> bool:
        """Delete `{sp_folder}/{subfolder}/{filename}` via Microsoft Graph."""
        base_rel = self._drive_relative_path(sp_folder)
        target_rel = f"{base_rel}/{subfolder}/{filename}".strip("/")

        if self.graph_item_exists(target_rel) is None:
            return True

        if self.dry_run:
            print(f"  [DRY RUN] Would delete '{filename}' via Graph -> /{target_rel}")
            return True

        drive_id = self.ensure_drive_id()
        del_url = f"{GRAPH_BASE}/drives/{drive_id}/root:/{self._encode_graph_path(target_rel)}"
        resp = requests.delete(del_url, headers=self._graph_headers(content_type=None), timeout=30)
        if resp.status_code in (200, 204, 404):
            return True
        print(f"  [WARNING] Graph delete failed for '{target_rel}' ({resp.status_code}): {resp.text}")
        return False

    def _build_doc_edit_url(self, sp_folder: str, subfolder: str, filename: str) -> str:
        parsed = urllib.parse.urlparse(self.site_url)
        site_path = parsed.path.rstrip("/")
        site_rel_folder = self._site_relative_folder(sp_folder)
        sourcedoc = f"{site_path}{site_rel_folder}/{subfolder}/{filename}"
        return (
            f"{self.site_url}/_layouts/15/Doc.aspx"
            f"?sourcedoc={urllib.parse.quote(sourcedoc, safe='')}"
            f"&file={urllib.parse.quote(filename, safe='')}&action=edit&mobileredirect=true"
        )

    # --- M365 CLI Operations (Strictly for SharePoint Sharing Links) ---

    @staticmethod
    def _run_m365(args: List[str]) -> Tuple[int, str, str]:
        try:
            proc = subprocess.run(["m365"] + args + ["-o", "json"], capture_output=True, text=True, timeout=60)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except FileNotFoundError:
            return 127, "", "m365 CLI executable not found on PATH"

    @staticmethod
    def _extract_recipient_emails(link_item: Dict[str, Any]) -> Set[str]:
        """Extract all lowercased recipient email addresses from a Graph/SPO sharing link object."""
        emails: Set[str] = set()

        def _collect_from_identity(identity_obj: Any) -> None:
            if not isinstance(identity_obj, dict):
                return
            user_obj = identity_obj.get("user")
            if isinstance(user_obj, dict):
                for key in ("email", "userPrincipalName", "loginName"):
                    val = str(user_obj.get(key) or "").strip().lower()
                    if "@" in val:
                        if "|" in val:
                            val = val.split("|")[-1]
                        emails.add(val)
            for key in ("email", "userPrincipalName"):
                val = str(identity_obj.get(key) or "").strip().lower()
                if "@" in val:
                    emails.add(val)

        for list_key in ("grantedToIdentitiesV2", "grantedToIdentities"):
            identities = link_item.get(list_key)
            if isinstance(identities, list):
                for ident in identities:
                    _collect_from_identity(ident)

        single_ident = link_item.get("grantedToV2") or link_item.get("grantedTo")
        if single_ident:
            _collect_from_identity(single_ident)

        return emails

    def find_existing_edit_sharing_link(
        self,
        folder_relative_path: str,
        required_emails: List[str],
    ) -> Optional[str]:
        """
        Query existing sharing links on `folder_relative_path` via `m365 spo folder sharinglink list`.
        Returns the webUrl of an existing link ONLY IF:
          1. It grants 'edit' / 'write' permissions (view-only links are ignored).
          2. Every email in `required_emails` is present on that link.
        """
        target_emails = {e.strip().lower() for e in required_emails if e.strip()}
        if not target_emails:
            return None

        rc, out, err = self._run_m365([
            "spo", "folder", "sharinglink", "list",
            "--webUrl", self.site_url,
            "--folderUrl", folder_relative_path,
        ])
        if rc != 0:
            print(f"  [WARNING] Failed listing existing sharing links for '{folder_relative_path}': {err or out}")
            return None

        try:
            links = json.loads(out or "[]")
        except json.JSONDecodeError as exc:
            print(f"  [WARNING] Invalid JSON from sharinglink list for '{folder_relative_path}': {exc}")
            return None

        if not isinstance(links, list):
            return None

        for item in links:
            if not isinstance(item, dict):
                continue
            link_obj = item.get("link") if isinstance(item.get("link"), dict) else {}
            link_type = str(link_obj.get("type") or item.get("type") or "").strip().lower()
            roles = [str(r).strip().lower() for r in (item.get("roles") or [])]
            web_url = str(link_obj.get("webUrl") or item.get("webUrl") or item.get("Url") or "").strip()

            is_edit = (link_type == "edit") or ("write" in roles)
            if not is_edit or not web_url:
                continue

            link_emails = self._extract_recipient_emails(item)
            if target_emails.issubset(link_emails):
                return web_url

        return None

    def get_or_create_sharing_link(
        self,
        sp_folder: str,
        emails: List[str],
        existing_url: Optional[str] = None,
        existing_link_id: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Resolve folder sharing link in priority order:
          a) Reuse cached `folder_url` (and `folder_link_id`) from sp_links.json if present.
          b) Inspect existing SharePoint folder sharing links via `m365 spo folder sharinglink list`:
             if an 'edit' link exists that includes ALL QBO emails, reuse its URL and set `folder_link_id = None`.
          c) Otherwise create a new 'edit' sharing link via `m365 spo folder sharinglink add` and return
             both `folder_url` and `folder_link_id`.
        """
        if existing_url:
            return existing_url, existing_link_id

        # Deduplicate and clean recipient emails
        seen_emails: Set[str] = set()
        clean_emails: List[str] = []
        for addr in emails:
            trimmed = addr.strip()
            if trimmed and trimmed.lower() not in seen_emails:
                seen_emails.add(trimmed.lower())
                clean_emails.append(trimmed)

        folder_relative_path = self._site_relative_folder(sp_folder)

        if not clean_emails:
            print(f"  [WARNING] No client email found in QBO for '{folder_relative_path}'. Skipping sharing link resolution.")
            return None, None

        if not self.dry_run:
            existing_sp_url = self.find_existing_edit_sharing_link(folder_relative_path, clean_emails)
            if existing_sp_url:
                print(
                    f"  Found existing SharePoint edit link covering all QBO email(s) "
                    f"({', '.join(clean_emails)}); storing folder_link_id=null"
                )
                return existing_sp_url, None

        recipient_emails = ",".join(clean_emails)

        if self.dry_run:
            print(f"  [DRY RUN] Would create SharePoint sharing link via m365 CLI for {folder_relative_path} ({recipient_emails})")
            return existing_url, existing_link_id

        rc, out, err = self._run_m365([
            "spo", "folder", "sharinglink", "add",
            "--webUrl", self.site_url,
            "--folderUrl", folder_relative_path,
            "--type", "edit",
            "--scope", "users",
            "--recipients", recipient_emails,
        ])
        if rc != 0:
            print(f"  [WARNING] m365 sharinglink add failed for '{folder_relative_path}' ({recipient_emails}): {err or out}")
            return None, None

        try:
            link_data = json.loads(out or "{}")
            if isinstance(link_data, list) and link_data:
                link_data = link_data[0]
            if isinstance(link_data, dict):
                extracted_id = str(link_data.get("id") or "").strip()
                created_id = extracted_id if extracted_id else None
                link_obj = link_data.get("link")
                if isinstance(link_obj, dict):
                    extracted_url = str(link_obj.get("webUrl") or "").strip()
                else:
                    extracted_url = str(link_obj or link_data.get("Url") or link_data.get("webUrl") or "").strip()
                created_url = extracted_url if extracted_url else None

                if created_url:
                    print(f"  Created SharePoint sharing link for {folder_relative_path} (ID: {created_id or 'null'})")
                    return created_url, created_id
        except json.JSONDecodeError:
            print(f"  [WARNING] Unexpected m365 sharinglink add output: {out}")

        return None, None

    def remove_sharing_link(self, sp_folder: str, link_id: Optional[str]) -> bool:
        if not link_id:
            return True
        folder_relative_path = self._site_relative_folder(sp_folder)
        if self.dry_run:
            print(f"  [DRY RUN] Would remove sharing link {link_id} on {folder_relative_path} via m365 CLI")
            return True

        rc, out, err = self._run_m365([
            "spo", "folder", "sharinglink", "remove",
            "--webUrl", self.site_url,
            "--folderUrl", folder_relative_path,
            "--id", link_id,
            "--force",
        ])
        if rc != 0:
            print(f"  [WARNING] m365 sharinglink remove failed for '{folder_relative_path}': {err or out}")
            return False
        return True


# ---------------------------------------------------------------------------
# Persistence Helpers
# ---------------------------------------------------------------------------

def load_sp_links(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def save_sp_links_atomic(path: Path, data: Dict[str, Dict[str, Any]], dry_run: bool = False) -> None:
    if dry_run:
        print(f"[DRY RUN] Would write {len(data)} entries to {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sp_links_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def load_qbosp_csv(csv_path: Path) -> List[Dict[str, str]]:
    if not csv_path.exists():
        raise FileNotFoundError(f"Mapping CSV not found: {csv_path}")
    rows: List[Dict[str, str]] = []
    seen_qbo_ids: Set[str] = set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=":")
        for row in reader:
            qbo_id = (row.get("qbo_id") or row.get("QBO_ID") or row.get("id") or "").strip()
            if not qbo_id or qbo_id in seen_qbo_ids:
                continue
            seen_qbo_ids.add(qbo_id)
            sp_folder = (
                row.get("matched_sp_folder")
                or row.get("sp_folder")
                or row.get("folder_path")
                or ""
            ).strip()
            pc_id = (row.get("proconnect_id") or row.get("return_id") or "").strip()
            client_name = (row.get("qbo_name") or row.get("client_name") or row.get("name") or "").strip()
            if not client_name and sp_folder:
                leaf = sp_folder.rstrip("/").split("/")[-1]
                client_name = re.sub(r"\s*-\s*SHARED$", "", leaf, flags=re.IGNORECASE).strip()
            rows.append({
                "qbo_id": qbo_id,
                "proconnect_id": pc_id,
                "sp_folder": sp_folder,
                "client_name": client_name,
            })
    return rows


# ---------------------------------------------------------------------------
# Main Orchestration
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Process client tax checklists (optional stdin cURL + synthetic QBO fallback) and maintain SharePoint."
    )
    parser.add_argument("--doc-lib", default=DEFAULT_DOC_LIBRARY, help="SharePoint Document Library root (default: Shared Documents)")
    parser.add_argument("--tax-year", default=os.getenv("TAX_YEAR", "2026"), help="Tax year subfolder (default: 2026)")
    parser.add_argument("--qbo-id", help="Process only a specific QBO customer ID")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of clients processed (0 = no limit)")
    parser.add_argument("--force-upload", action="store_true", help="Regenerate and re-upload Tax Checklist.xlsx even if checklist_url is set")
    parser.add_argument("--cleanup", action="store_true", help="Remove uploaded Tax Checklist.xlsx and sharing links created by automation")
    parser.add_argument("--dry-run", action="store_true", help="Inspect state and log planned actions without making any modifications")
    args = parser.parse_args()

    if args.dry_run:
        print("=== DRY RUN MODE ENABLED: No files, JSON, or SharePoint resources will be modified ===")

    # 1. Non-blocking read of stdin for optional ProConnect cURL command
    stdin_text = read_stdin_nonblocking()
    curl_headers = parse_curl_headers(stdin_text) if stdin_text else {}
    pc_client: Optional[ProConnectClient] = None

    if curl_headers.get("authorization"):
        print("[INFO] Detected ProConnect cURL headers on stdin; ProConnect API fetch enabled.")
        pc_client = ProConnectClient(curl_headers)
        returns = pc_client.get_returns(args.tax_year)
        if pc_client.active:
            print(f"[INFO] ProConnect session active ({len(returns)} returns visible for {args.tax_year}).")
    else:
        print("[INFO] No ProConnect cURL input on stdin; skipping ProConnect operations.")

    # 2. Initialize QBO & Hybrid SharePoint clients
    qbo = QBOClient()
    if not args.cleanup and not args.qbo_id:
        qbo.prefetch_all_customers()

    sp = SharePointHybridManager(site_url=DEFAULT_SITE_URL, doc_library=args.doc_lib, dry_run=args.dry_run)
    sp.ensure_drive_id()

    # 3. Load qbosp.csv and sp_links.json
    csv_rows = load_qbosp_csv(CSV_PATH)
    sp_links = load_sp_links(SP_LINKS_PATH)

    if args.qbo_id:
        csv_rows = [r for r in csv_rows if r["qbo_id"] == str(args.qbo_id)]
        if not csv_rows and str(args.qbo_id) in sp_links:
            entry = sp_links[str(args.qbo_id)]
            leaf = entry.get("folder_path", "").rstrip("/").split("/")[-1]
            cname = re.sub(r"\s*-\s*SHARED$", "", leaf, flags=re.IGNORECASE).strip()
            csv_rows = [{
                "qbo_id": str(args.qbo_id),
                "proconnect_id": "",
                "sp_folder": entry.get("folder_path", ""),
                "client_name": cname,
            }]

    if args.limit > 0:
        csv_rows = csv_rows[: args.limit]

    print(f"[INFO] Processing {len(csv_rows)} client(s) for tax year {args.tax_year}...")

    tmp_work_dir = Path(tempfile.mkdtemp(prefix="tax_checklists_"))
    updated_count = 0

    try:
        for row in csv_rows:
            qbo_id = row["qbo_id"]
            pc_id = row["proconnect_id"]

            existing_entry = sp_links.get(qbo_id)
            raw_sp_folder = row["sp_folder"] or (existing_entry.get("folder_path", "") if existing_entry else "")
            if not raw_sp_folder:
                print(f"[{qbo_id}] Skipping — no SharePoint folder_path in qbosp.csv or sp_links.json.")
                continue

            # Canonical site-relative folder path (e.g. "/Shared Documents/Client - SHARED")
            sp_folder = sp._site_relative_folder(raw_sp_folder)

            record: Dict[str, Any] = {
                "folder_path": sp_folder,
                "folder_url": existing_entry.get("folder_url") if existing_entry else None,
                "folder_link_id": existing_entry.get("folder_link_id") if existing_entry else None,
                "checklist_url": existing_entry.get("checklist_url", "") if existing_entry else "",
            }
            record_changed = (
                existing_entry is None
                or existing_entry.get("folder_path") != sp_folder
            )

            if args.cleanup:
                leaf = sp_folder.rstrip("/").split("/")[-1]
                client_name = (
                    row["client_name"]
                    or re.sub(r"\s*-\s*SHARED$", "", leaf, flags=re.IGNORECASE).strip()
                    or f"Client {qbo_id}"
                )
                print(f"\n[{qbo_id}] {client_name} (cleanup)")
                sp.delete_file_graph(sp_folder, args.tax_year, "Tax Checklist.xlsx")
                if record["checklist_url"]:
                    record["checklist_url"] = ""
                    record_changed = True
                if record["folder_link_id"]:
                    if sp.remove_sharing_link(sp_folder, record["folder_link_id"]):
                        record["folder_url"] = None
                        record["folder_link_id"] = None
                        record_changed = True
                if record_changed:
                    sp_links[qbo_id] = record
                    updated_count += 1
                continue

            cust = qbo.get_customer(qbo_id)
            entity_type, emails, qbo_display_name = parse_qbo_profile(cust)
            client_name = row["client_name"] or qbo_display_name or f"Client {qbo_id}"

            print(f"\n[{qbo_id}] {client_name} (entity={entity_type})")

            # Step A: Ensure base client folder & /{tax_year} folder exist via Graph API
            if not sp.ensure_folder(sp_folder, args.tax_year):
                print(f"  [ERROR] Unable to verify/create SharePoint folder {sp_folder}/{args.tax_year}; skipping.")
                continue

            # Step B: Maintain/repair SharePoint sharing link via m365 CLI (only resolve when folder_url is missing)
            if not record["folder_url"]:
                resolved_url, resolved_link_id = sp.get_or_create_sharing_link(
                    sp_folder=sp_folder,
                    emails=emails,
                    existing_url=record["folder_url"],
                    existing_link_id=record["folder_link_id"],
                )
                if resolved_url != record["folder_url"]:
                    record["folder_url"] = resolved_url
                    record_changed = True
                if resolved_link_id != record["folder_link_id"]:
                    record["folder_link_id"] = resolved_link_id
                    record_changed = True

            # Step C: Resolve checklist JSON (existing -> ProConnect upgrade -> synthetic entity template)
            checklist_data, source_label, checklist_updated = resolve_checklist_for_client(
                qbo_id=qbo_id,
                client_name=client_name,
                entity_type=entity_type,
                tax_year=args.tax_year,
                checklists_dir=CHECKLISTS_DIR,
                proconnect_id=pc_id,
                pc_client=pc_client,
                dry_run=args.dry_run,
            )
            print(f"  Checklist source: {source_label}")

            # Step D: Generate & upload Tax Checklist.xlsx via Graph API if missing, upgraded, or forced
            needs_upload = args.force_upload or checklist_updated or not bool(record["checklist_url"])
            if needs_upload and checklist_data:
                xlsx_tmp = tmp_work_dir / "Tax_Checklist.xlsx"
                generate_excel_checklist(
                    checklist_data=checklist_data,
                    output_path=xlsx_tmp,
                    client_name=client_name,
                    tax_year=args.tax_year,
                )
                uploaded_url = sp.upload_file_graph(
                    local_file=xlsx_tmp,
                    sp_folder=sp_folder,
                    subfolder=args.tax_year,
                    filename="Tax Checklist.xlsx",
                )
                if uploaded_url and uploaded_url != record["checklist_url"]:
                    record["checklist_url"] = uploaded_url
                    record_changed = True
                    if not args.dry_run:
                        print(f"  Uploaded Tax Checklist.xlsx -> {uploaded_url}")
            else:
                print("  Tax Checklist.xlsx already present in sp_links.json; skipping upload.")

            if record_changed:
                sp_links[qbo_id] = record
                updated_count += 1

        if updated_count > 0:
            save_sp_links_atomic(SP_LINKS_PATH, sp_links, dry_run=args.dry_run)
            print(f"\n[DONE] {'Would update' if args.dry_run else 'Updated'} {updated_count} record(s) in {SP_LINKS_PATH}.")
        else:
            print(f"\n[DONE] All records up to date; no changes to {SP_LINKS_PATH}.")

        return 0
    finally:
        shutil.rmtree(tmp_work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
