#!/usr/bin/env python3
"""
Source Document PDF Streaming Endpoint for Split-Pane BU Recipe Editor.
Method:   GET / HEAD

Query Parameters:
  - qbo_id       (required): QBO Customer ID
  - tax_year     (optional): 4-digit tax year (defaults to DEFAULT_TAX_YEAR)
  - rel_path     (required): Relative file path inside client's SharePoint folder
  - sp_unique_id (optional): Immutable SharePoint GUID fallback if file was renamed
  - sha256       (optional): Source SHA-256 fallback & /tmp/uber_bu_cache lookup key

Behavior:
  1. Verifies the client is enrolled in `engaged_clients` for `tax_year`.
  2. Resolves the file on `SP_MOUNT_ROOT` (with rename/move fallback via `file_extractions`).
  3. Normalizes any supported format (.pdf, .msg, Office/CSV/HTML/TXT, images/.heic)
     into an upright, unencrypted in-memory PDF via `uber_recipe_engine.normalize_to_pdf()`.
  4. Streams raw `application/pdf` bytes inline with `X-BU-Total-Pages`,
     `X-BU-Resolved-Path`, and `X-BU-SHA256` metadata headers.
"""

import os
import re
import sys
from pathlib import Path

from uber_core import (
    connect_db,
    get_cgi_query_params,
    get_default_tax_year,
    get_engaged_client,
    send_error,
)
from uber_recipe_engine import (
    RecipeExecutionError,
    normalize_to_pdf,
    resolve_source_file_path,
)


def _safe_header_filename(raw_name: str) -> str:
    """Sanitizes a filename for safe inclusion in a Content-Disposition header."""
    stem_and_ext = Path(raw_name).name
    cleaned = re.sub(r'[^A-Za-z0-9._ -]', "_", stem_and_ext).strip()
    if not cleaned:
        cleaned = "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{Path(cleaned).stem}.pdf"
    return cleaned[:120]


def _send_pdf_bytes(
    pdf_bytes: bytes,
    filename: str,
    total_pages: int,
    resolved_rel_path: str,
    live_sha256: str,
    head_only: bool = False,
) -> None:
    safe_name = _safe_header_filename(filename)
    safe_rel = re.sub(r"[\r\n]", "", resolved_rel_path)
    safe_sha = re.sub(r"[^A-Fa-f0-9]", "", live_sha256)

    sys.stdout.flush()
    out = sys.stdout.buffer
    headers = [
        "Status: 200 OK",
        "Content-Type: application/pdf",
        f"Content-Length: {len(pdf_bytes)}",
        f'Content-Disposition: inline; filename="{safe_name}"',
        f"X-BU-Total-Pages: {total_pages}",
        f"X-BU-Resolved-Path: {safe_rel}",
        f"X-BU-SHA256: {safe_sha}",
        "Cache-Control: no-store",
        "",
        "",
    ]
    out.write("\r\n".join(headers).encode("utf-8"))
    if not head_only:
        out.write(pdf_bytes)
    out.flush()


def main() -> None:
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    if method not in ("GET", "HEAD"):
        send_error(f"Expected GET or HEAD, got {method}.", status_code=405)
        return

    params = get_cgi_query_params()
    qbo_id = (params.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required query parameter 'qbo_id'.", status_code=400)
        return

    rel_path = (params.get("rel_path") or "").strip()
    if not rel_path:
        send_error("Missing required query parameter 'rel_path'.", status_code=400)
        return

    tax_year = (params.get("tax_year") or get_default_tax_year()).strip()
    hint_unique_id = (params.get("sp_unique_id") or "").strip() or None
    hint_sha256 = (params.get("sha256") or "").strip() or None

    conn = connect_db()
    try:
        engaged = get_engaged_client(conn, qbo_id, tax_year)
        if not engaged:
            send_error(
                f"Client QBO ID '{qbo_id}' is not enrolled for tax year {tax_year}.",
                status_code=404,
            )
            return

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
    finally:
        conn.close()

    cache_key = live_sha or hint_sha256
    try:
        norm_doc = normalize_to_pdf(abs_path, cache_key=cache_key)
        try:
            total_pages = len(norm_doc)
            pdf_bytes = norm_doc.tobytes(deflate=True)
        finally:
            norm_doc.close()
    except RecipeExecutionError as exc:
        send_error(str(exc), status_code=400)
        return

    _send_pdf_bytes(
        pdf_bytes=pdf_bytes,
        filename=abs_path.name,
        total_pages=total_pages,
        resolved_rel_path=resolved_rp,
        live_sha256=live_sha or hint_sha256 or "",
        head_only=(method == "HEAD"),
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
