#!/usr/bin/env python3
"""
ClientLog (.xlsx) Reader Endpoint for BU Binder Recipe Modal.
Method:   GET
Query:    ?qbo_id=<id>&tax_year=<YYYY>&limit=<N>   (also accepts `year=<YYYY>`)

Reads the ClientLog .xlsx exclusively from the rclone mount under SP_MOUNT_ROOT
(resolved via client_workflow.client_log_url filename and file_extractions).
"""

import io
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

from uber_core import (
    connect_db,
    get_cgi_query_params,
    get_default_tax_year,
    get_engaged_client,
    normalize_http_url,
    send_error,
    send_json,
)

MAX_XLSX_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_ROWS = 250

HEADER_ALIASES = {
    "date": {"date of discussion", "discussion date", "date"},
    "tax_year": {"tax year", "year"},
    "subject": {"subject", "topic"},
    "notes": {"discussion notes", "notes", "communication notes", "summary"},
}


def _get_client_log_url(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> Optional[str]:
    row = conn.execute(
        """
        SELECT client_log_url
        FROM client_workflow
        WHERE qbo_id = ? AND tax_year = ?
        LIMIT 1
        """,
        (qbo_id, tax_year),
    ).fetchone()
    if not row:
        return None
    return normalize_http_url(row["client_log_url"])


def _candidate_rel_paths(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    client_log_url: Optional[str],
) -> List[str]:
    candidates: List[str] = []
    seen: set[str] = set()

    def _add(rp: Optional[str]) -> None:
        if not rp:
            return
        clean = rp.strip().lstrip("/")
        if clean.startswith("[Root]/"):
            clean = clean[len("[Root]/") :]
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append(clean)

    if client_log_url:
        parsed = urllib.parse.urlsplit(client_log_url)
        fname = urllib.parse.unquote(Path(parsed.path).name or "").strip()
        if fname.lower().endswith(".xlsx"):
            _add(fname)
            _add(f"{tax_year}/{fname}")

    rows = conn.execute(
        """
        SELECT rel_path
        FROM file_extractions
        WHERE qbo_id = ? AND tax_year = ?
          AND lower(rel_path) LIKE '%.xlsx'
          AND (lower(rel_path) LIKE '%log%' OR lower(rel_path) LIKE '%clientlog%')
        ORDER BY updated_at DESC
        """,
        (qbo_id, tax_year),
    ).fetchall()
    for r in rows:
        _add(r["rel_path"])

    return candidates


def _resolve_local_client_log(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    sp_folder: str,
    client_log_url: Optional[str],
) -> Optional[Path]:
    mount_raw = (os.environ.get("SP_MOUNT_ROOT") or "").strip()
    if not mount_raw:
        return None

    mount_root = Path(mount_raw).resolve()
    client_dir = (mount_root / sp_folder.strip("/")).resolve()
    if not client_dir.is_relative_to(mount_root) or client_dir == mount_root:
        return None

    for rel_path in _candidate_rel_paths(conn, qbo_id, tax_year, client_log_url):
        cand = (client_dir / rel_path).resolve()
        if cand.is_relative_to(client_dir) and cand.is_file():
            return cand

    return None


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def _detect_header_cols(rows_iter) -> Tuple[int, Dict[int, str], List[str]]:
    for r_idx, row in enumerate(rows_iter, start=1):
        col_map: Dict[int, str] = {}
        headers: List[str] = []
        matched_aliases = 0

        for c_idx, val in enumerate(row):
            text = _cell_str(val)
            if not text:
                continue
            low = text.lower()
            canonical = None
            for canon, aliases in HEADER_ALIASES.items():
                if low in aliases:
                    canonical = canon
                    matched_aliases += 1
                    break
            col_map[c_idx] = canonical or re.sub(r"[^a-z0-9]+", "_", low).strip("_")
            headers.append(text)

        if matched_aliases >= 2 or ("subject" in col_map.values() and "notes" in col_map.values()):
            return r_idx, col_map, headers

    return 0, {}, []


def _parse_client_log_xlsx(data: bytes, limit: int = MAX_ROWS) -> Dict[str, Any]:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        ws = wb.active
        if ws is None:
            return {"sheet_name": "", "headers": [], "rows": [], "truncated": False}

        sheet_name = ws.title or ""
        rows_iter = ws.iter_rows(values_only=True)
        header_row_num, col_map, headers = _detect_header_cols(rows_iter)

        if not col_map:
            return {"sheet_name": sheet_name, "headers": [], "rows": [], "truncated": False}

        parsed_rows: List[Dict[str, Any]] = []
        row_num = header_row_num

        for raw_row in rows_iter:
            row_num += 1
            record: Dict[str, Any] = {"row_index": row_num}
            has_content = False

            for c_idx, key in col_map.items():
                val = _cell_str(raw_row[c_idx]) if c_idx < len(raw_row) else ""
                record[key] = val
                if val:
                    has_content = True

            if not has_content:
                continue

            parts = [
                record.get("tax_year", ""),
                record.get("date", ""),
                record.get("subject", ""),
                record.get("notes", ""),
            ]
            non_empty_parts = [p for p in parts if p]
            if not non_empty_parts:
                non_empty_parts = [
                    _cell_str(record.get(k))
                    for k in col_map.values()
                    if _cell_str(record.get(k))
                ]
            record["toc_label"] = " — ".join(non_empty_parts)
            parsed_rows.append(record)

            if len(parsed_rows) >= limit:
                break

        return {
            "sheet_name": sheet_name,
            "headers": headers,
            "rows": parsed_rows,
            "truncated": len(parsed_rows) >= limit,
        }
    finally:
        wb.close()


def main() -> None:
    method = (os.environ.get("REQUEST_METHOD") or "GET").upper()
    if method != "GET":
        send_error("Method not allowed. Use GET.", status_code=405)
        return

    params = get_cgi_query_params()
    qbo_id = (params.get("qbo_id") or "").strip()
    if not qbo_id or not qbo_id.isdigit():
        send_error("Missing or invalid numeric 'qbo_id' query parameter.", status_code=400)
        return

    tax_year = (
        params.get("tax_year") or params.get("year") or get_default_tax_year()
    ).strip()
    try:
        limit = max(1, min(MAX_ROWS, int(params.get("limit") or MAX_ROWS)))
    except ValueError:
        limit = MAX_ROWS

    conn = connect_db()
    try:
        engaged = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged:
            send_error(
                f"No engaged client found for qbo_id={qbo_id} and tax_year={tax_year}.",
                status_code=404,
            )
            return

        client_log_url = _get_client_log_url(conn, qbo_id, tax_year)
        sp_folder = (engaged["sp_folder"] or "").strip()
        local_path = _resolve_local_client_log(
            conn=conn,
            qbo_id=qbo_id,
            tax_year=tax_year,
            sp_folder=sp_folder,
            client_log_url=client_log_url,
        )
    finally:
        conn.close()

    if local_path is None:
        send_json(
            {
                "ok": True,
                "qbo_id": qbo_id,
                "client_name": engaged["client_name"],
                "tax_year": tax_year,
                "client_log_url": client_log_url,
                "source": "mount",
                "local_path": None,
                "reason": "not_found_on_mount",
                "headers": [],
                "rows": [],
                "row_count": 0,
                "truncated": False,
            },
            status_code=200,
        )
        return

    try:
        size = local_path.stat().st_size
        if size > MAX_XLSX_BYTES:
            raise ValueError(f"ClientLog exceeds maximum allowed size ({MAX_XLSX_BYTES} bytes).")
        xlsx_bytes = local_path.read_bytes()
        if not xlsx_bytes.startswith(b"PK\x03\x04"):
            raise ValueError("Mounted ClientLog is not a valid .xlsx archive.")
        parsed = _parse_client_log_xlsx(xlsx_bytes, limit=limit)
    except Exception as exc:
        send_error(f"ClientLog read/parse failed: {exc}", status_code=500)
        return

    send_json(
        {
            "ok": True,
            "qbo_id": qbo_id,
            "client_name": engaged["client_name"],
            "tax_year": tax_year,
            "client_log_url": client_log_url,
            "source": "mount",
            "local_path": str(local_path),
            "sheet_name": parsed["sheet_name"],
            "headers": parsed["headers"],
            "rows": parsed["rows"],
            "row_count": len(parsed["rows"]),
            "truncated": parsed["truncated"],
        },
        status_code=200,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
