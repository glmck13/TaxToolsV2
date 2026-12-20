#!/usr/bin/env python3
"""
Declarative Backup Detail (BU) Recipe Execution & Binder Compilation Engine.

Used by:
  - uber_api_bu_preview.py (stateless live single-item PDF preview in split-pane editor)
  - uber_api_bu_save.py    (validation of recipe_json prior to SQLite upsert)
  - uber_api_archive.py    (compiling the master bookmarked _TA_BU_Detail_<YYYY>.pdf binder)

Pipeline:
  1. Resolve source file on SP_MOUNT_ROOT (rel_path -> sp_unique_id / sha256 fallback).
  2. Normalize any supported format (.pdf, .msg, Office/CSV/HTML/TXT, images/.heic)
     into an upright, unencrypted in-memory PyMuPDF Document (with short-lived /tmp cache).
  3. Execute declarative recipe_json steps:
       - select_pages + include_page_1
       - rotate (0, 90, 180, 270 — materialized cleanly onto upright geometry)
       - highlights (native yellow PDF text highlights for mined & extra terms)
       - sticky_notes (both native PDF popup Note icon + printable corner callout badge)
       - banner (non-overlapping top header strip created by expanding page height upward)
  4. Roll up multiple recipes into a master binder with a clickable Cover Sheet / TOC
     and full PDF outline bookmarks.
"""

import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pymupdf as fitz

try:
    import extract_msg
except ImportError:
    extract_msg = None  # type: ignore

try:
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    Image = None  # type: ignore

import uber_config  # noqa: F401
from uber_core import utc_now_iso

CACHE_DIR = Path("/tmp/uber_bu_cache")
CACHE_TTL_SECONDS = 900  # 15 minutes

OFFICE_EXTENSIONS = {
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".html",
    ".htm",
    ".csv",
    ".rtf",
    ".odt",
    ".ods",
}

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".log",
}

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".webp",
}

VALID_ROTATIONS = {0, 90, 180, 270}
VALID_CORNERS = {"top-right", "bottom-right", "top-left", "bottom-left"}


class RecipeExecutionError(Exception):
    """Raised when a source file cannot be normalized or a recipe fails validation."""


# =============================================================================
# RECIPE VALIDATION & PAGE PARSING
# =============================================================================
def normalize_recipe_dict(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Validates and normalizes a V1 recipe_json payload into canonical structure:
      {
        "version": 1,
        "pages": "1, 3-5",          # "" or "all" means all pages
        "include_page_1": True,
        "rotate": 0,                # 0 | 90 | 180 | 270
        "banner": {
          "enabled": True,
          "show_checklist_item": True,
          "show_nuggets": True,
          "note": ""
        },
        "highlights": {
          "highlight_mined": True,
          "mined_terms": [...],
          "extra_terms": [...]
        },
        "sticky_notes": [
          {"page": 3, "corner": "top-right", "text": "..."}
        ]
      }
    """
    data = raw if isinstance(raw, dict) else {}

    pages_str = str(data.get("pages") or "").strip()
    include_page_1 = bool(data.get("include_page_1", False))

    try:
        rotate = int(data.get("rotate") or 0)
    except (TypeError, ValueError):
        rotate = 0
    if rotate not in VALID_ROTATIONS:
        raise RecipeExecutionError(f"Invalid rotation angle '{rotate}'. Must be 0, 90, 180, or 270.")

    raw_banner = data.get("banner") if isinstance(data.get("banner"), dict) else {}
    banner = {
        "enabled": bool(raw_banner.get("enabled", True)),
        "show_checklist_item": bool(raw_banner.get("show_checklist_item", True)),
        "show_nuggets": bool(raw_banner.get("show_nuggets", True)),
        "note": str(raw_banner.get("note") or "").strip()[:2000],
    }

    raw_hl = data.get("highlights") if isinstance(raw_hl := data.get("highlights"), dict) else {}
    mined_terms = [
        str(t).strip()
        for t in (raw_hl.get("mined_terms") or [])
        if str(t).strip()
    ]
    extra_terms = [
        str(t).strip()
        for t in (raw_hl.get("extra_terms") or [])
        if str(t).strip()
    ]
    highlights = {
        "highlight_mined": bool(raw_hl.get("highlight_mined", True)),
        "mined_terms": mined_terms[:100],
        "extra_terms": extra_terms[:50],
    }

    sticky_notes: List[Dict[str, Any]] = []
    for item in data.get("sticky_notes") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            pg = int(item.get("page") or 1)
        except (TypeError, ValueError):
            pg = 1
        if pg < 1:
            pg = 1
        corner = str(item.get("corner") or "top-right").strip().lower()
        if corner not in VALID_CORNERS:
            corner = "top-right"
        sticky_notes.append(
            {
                "page": pg,
                "corner": corner,
                "text": text[:1000],
            }
        )

    return {
        "version": 1,
        "pages": pages_str,
        "include_page_1": include_page_1,
        "rotate": rotate,
        "banner": banner,
        "highlights": highlights,
        "sticky_notes": sticky_notes[:50],
    }


def parse_page_selection(
    pages_spec: str,
    total_pages: int,
    include_page_1: bool = False,
) -> List[int]:
    """
    Parses a human page selection string (e.g. '1, 3-5', '2', '', 'all') into a
    deduplicated, ordered list of 1-based page numbers within [1, total_pages].
    """
    if total_pages <= 0:
        return []

    spec = (pages_spec or "").strip().lower()
    if not spec or spec == "all" or spec == "*":
        return list(range(1, total_pages + 1))

    selected: List[int] = []
    seen: Set[int] = set()

    def _add_page(p: int) -> None:
        if 1 <= p <= total_pages and p not in seen:
            seen.add(p)
            selected.append(p)

    for token in re.split(r"[,;]+", spec):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            try:
                start = int(bounds[0].strip()) if bounds[0].strip() else 1
                end = int(bounds[1].strip()) if bounds[1].strip() else total_pages
            except ValueError as exc:
                raise RecipeExecutionError(f"Invalid page range '{part}'.") from exc
            if start > end:
                start, end = end, start
            for p in range(max(1, start), min(total_pages, end) + 1):
                _add_page(p)
        else:
            try:
                p = int(part)
            except ValueError as exc:
                raise RecipeExecutionError(f"Invalid page number '{part}'.") from exc
            _add_page(p)

    if not selected:
        raise RecipeExecutionError(
            f"Page selection '{pages_spec}' matched 0 pages (document has {total_pages} page(s))."
        )

    if include_page_1 and 1 not in seen:
        selected.insert(0, 1)

    return selected


# =============================================================================
# SOURCE FILE RESOLUTION (SP_MOUNT_ROOT + RENAME/MOVE FALLBACK)
# =============================================================================
def get_sp_mount_root() -> Path:
    raw = (os.environ.get("SP_MOUNT_ROOT") or "").strip()
    if not raw:
        raise RecipeExecutionError("SP_MOUNT_ROOT environment variable is not configured.")
    root = Path(raw)
    if not root.is_dir():
        raise RecipeExecutionError(f"SP_MOUNT_ROOT '{root}' does not exist or is not mounted.")
    return root


def resolve_source_file_path(
    sp_folder: str,
    rel_path: str,
    conn: Optional[sqlite3.Connection] = None,
    qbo_id: Optional[str] = None,
    tax_year: Optional[str] = None,
    source_sp_unique_id: Optional[str] = None,
    source_sha256: Optional[str] = None,
) -> Tuple[Path, str, Optional[str]]:
    """
    Resolves the local file path on SP_MOUNT_ROOT for `rel_path`.
    If the file was renamed or moved in SharePoint after the recipe was saved,
    looks up the active path in `file_extractions` by `source_sp_unique_id` or `source_sha256`.

    Returns: (abs_path, resolved_rel_path, live_sha256_or_none)
    """
    mount_root = get_sp_mount_root().resolve()
    clean_folder = sp_folder.strip("/")
    client_dir = (mount_root / clean_folder).resolve()

    if not client_dir.is_relative_to(mount_root) or client_dir == mount_root:
        raise RecipeExecutionError("Invalid SharePoint folder path traversal.")

    def _safe_candidate(rp: str) -> Optional[Path]:
        clean_rp = rp.strip().lstrip("/")
        if not clean_rp:
            return None
        cand = (client_dir / clean_rp).resolve()
        if not cand.is_relative_to(client_dir):
            return None
        return cand if cand.is_file() else None

    live_sha: Optional[str] = None
    if conn and qbo_id and tax_year:
        row = conn.execute(
            """
            SELECT sha256 FROM file_extractions
            WHERE qbo_id = ? AND tax_year = ? AND rel_path = ?
            """,
            (qbo_id, tax_year, rel_path),
        ).fetchone()
        if row:
            live_sha = row["sha256"]

    direct = _safe_candidate(rel_path)
    if direct is not None:
        return direct, rel_path, live_sha

    # Fallback: resolve renamed/moved file via immutable SharePoint GUID or SHA-256
    if conn and qbo_id and tax_year:
        if source_sp_unique_id:
            row = conn.execute(
                """
                SELECT rel_path, sha256 FROM file_extractions
                WHERE qbo_id = ? AND tax_year = ? AND sp_unique_id = ?
                LIMIT 1
                """,
                (qbo_id, tax_year, source_sp_unique_id),
            ).fetchone()
            if row:
                cand = _safe_candidate(row["rel_path"])
                if cand is not None:
                    return cand, row["rel_path"], row["sha256"]

        if source_sha256:
            row = conn.execute(
                """
                SELECT rel_path, sha256 FROM file_extractions
                WHERE qbo_id = ? AND tax_year = ? AND sha256 = ?
                LIMIT 1
                """,
                (qbo_id, tax_year, source_sha256),
            ).fetchone()
            if row:
                cand = _safe_candidate(row["rel_path"])
                if cand is not None:
                    return cand, row["rel_path"], row["sha256"]

    raise RecipeExecutionError(f"Source file not found in SharePoint mount: '{rel_path}'")


# =============================================================================
# MULTI-FORMAT DOCUMENT NORMALIZATION -> UPRIGHT IN-MEMORY PYMUPDF DOCUMENT
# =============================================================================
def _get_cache_dir() -> Optional[Path]:
    uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "default"
    candidates = [
        CACHE_DIR,
        Path(tempfile.gettempdir()) / f"uber_bu_cache_{uid_tag}",
    ]
    for cand in candidates:
        try:
            cand.mkdir(parents=True, exist_ok=True)
            if os.access(cand, os.W_OK | os.X_OK):
                return cand
        except OSError:
            continue
    return None


def _prune_old_cache_files(cache_dir: Optional[Path] = None) -> None:
    target_dir = cache_dir or _get_cache_dir()
    if not target_dir:
        return
    try:
        if not target_dir.is_dir():
            return
        cutoff = time.time() - CACHE_TTL_SECONDS
        for entry in target_dir.iterdir():
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def _run_subprocess(cmd: List[str], timeout: int = 60) -> None:
    if not cmd:
        raise RecipeExecutionError("Empty subprocess command.")
    binary = cmd[0]
    if shutil.which(binary) is None and not Path(binary).is_file():
        raise RecipeExecutionError(f"Required external tool '{binary}' is not available.")
    proc = subprocess.run(cmd, capture_output=True, text=True, shell=False, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RecipeExecutionError(f"Command {' '.join(cmd[:2])} failed: {err[:300]}")


def _convert_msg_to_html(msg_path: Path, out_html: Path) -> None:
    if extract_msg is None:
        raise RecipeExecutionError("extract-msg library is not installed to convert .msg files.")
    msg_obj = extract_msg.Message(str(msg_path))
    try:
        m_from = html.escape(str(msg_obj.sender or "Unknown"))
        m_to = html.escape(str(msg_obj.to or "Unknown"))
        m_date = html.escape(str(msg_obj.date or "Unknown"))
        m_subject = html.escape(str(msg_obj.subject or "(No Subject)"))

        header_html = f"""
        <div style="font-family: Arial, sans-serif; margin-bottom: 18px; border-bottom: 2px solid #334155; padding-bottom: 10px;">
            <p style="margin: 2px 0;"><b>From:</b> {m_from}</p>
            <p style="margin: 2px 0;"><b>Sent:</b> {m_date}</p>
            <p style="margin: 2px 0;"><b>To:</b> {m_to}</p>
            <p style="margin: 2px 0;"><b>Subject:</b> {m_subject}</p>
        </div>
        """
        if msg_obj.htmlBody:
            body_html = msg_obj.htmlBody.decode("utf-8", errors="replace")
        else:
            body_html = (
                "<div style='white-space: pre-wrap; font-family: monospace; font-size: 11pt;'>"
                f"{html.escape(str(msg_obj.body or ''))}</div>"
            )
        out_html.write_text(
            f"<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>{header_html}{body_html}</body></html>",
            encoding="utf-8",
        )
    finally:
        msg_obj.close()


def _convert_non_pdf_to_pdf_bytes(abs_path: Path) -> bytes:
    ext = abs_path.suffix.lower()
    work_dir = Path(tempfile.mkdtemp(prefix=f"uber_norm_{uuid.uuid4().hex[:8]}_"))
    try:
        staged_input = work_dir / abs_path.name
        shutil.copy2(abs_path, staged_input)
        out_pdf = work_dir / f"{abs_path.stem}.pdf"

        if ext == ".msg":
            html_file = work_dir / f"{abs_path.stem}.html"
            _convert_msg_to_html(staged_input, html_file)
            staged_input = html_file
            ext = ".html"

        if ext in TEXT_EXTENSIONS:
            raw_text = staged_input.read_text(encoding="utf-8", errors="replace")
            html_file = work_dir / f"{abs_path.stem}.html"
            html_file.write_text(
                "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>"
                "<pre style='font-family: monospace; font-size: 10pt; white-space: pre-wrap;'>"
                f"{html.escape(raw_text)}</pre></body></html>",
                encoding="utf-8",
            )
            staged_input = html_file
            ext = ".html"

        if ext in OFFICE_EXTENSIONS:
            lo_profile_uri = (work_dir / "lo_profile").as_uri()
            _run_subprocess(
                [
                    "libreoffice",
                    f"-env:UserInstallation={lo_profile_uri}",
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(work_dir),
                    str(staged_input),
                ],
                timeout=90,
            )
            if not out_pdf.is_file():
                raise RecipeExecutionError(f"LibreOffice did not produce a PDF for '{abs_path.name}'.")
            return out_pdf.read_bytes()

        if ext in IMAGE_EXTENSIONS:
            img_for_pdf = staged_input
            if ext in {".heic", ".heif"} and Image is not None:
                png_path = work_dir / f"{abs_path.stem}_conv.png"
                with Image.open(staged_input) as im:
                    im.convert("RGB").save(png_path, format="PNG")
                img_for_pdf = png_path

            try:
                _run_subprocess(
                    ["img2pdf", "--first-frame-only", str(img_for_pdf), "--output", str(out_pdf)],
                    timeout=30,
                )
            except Exception:
                try:
                    _run_subprocess(
                        [
                            "gm",
                            "convert",
                            f"{img_for_pdf}[0]",
                            "-background",
                            "white",
                            "-flatten",
                            "+profile",
                            "*",
                            str(out_pdf),
                        ],
                        timeout=30,
                    )
                except Exception:
                    with fitz.open(str(img_for_pdf)) as img_doc:
                        return img_doc.convert_to_pdf()

            if out_pdf.is_file():
                return out_pdf.read_bytes()
            raise RecipeExecutionError(f"Image-to-PDF conversion produced no output for '{abs_path.name}'.")

        raise RecipeExecutionError(f"Unsupported file format '{ext}' for BU recipe execution.")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _safe_show_pdf_page(
    dest_page: fitz.Page,
    dest_rect: fitz.Rect,
    src_doc: fitz.Document,
    src_pno: int,
    rotate: int = 0,
) -> None:
    """
    Wraps `show_pdf_page` so completely blank source pages (common on duplex-scanned
    tax forms) are preserved cleanly without raising PyMuPDF's empty-contents error.
    """
    try:
        dest_page.show_pdf_page(dest_rect, src_doc, src_pno, rotate=rotate)
    except ValueError as exc:
        if "empty" in str(exc).lower():
            return
        raise


def _open_and_normalize_pdf_bytes(raw_pdf_bytes: bytes, label: str) -> fitz.Document:
    """
    Opens PDF bytes in PyMuPDF, rejects user-password-encrypted PDFs, and normalizes
    every page into an upright, clean page (handling AES-256 owner-restricted PDFs
    via high-DPI rasterization fallback if vector page copying is blocked).
    """
    try:
        src = fitz.open("pdf", raw_pdf_bytes)
    except Exception as exc:
        raise RecipeExecutionError(f"Failed to open PDF '{label}': {exc}") from exc

    if src.needs_pass:
        src.close()
        raise RecipeExecutionError(
            f"'{label}' is password-protected and cannot be read. Unlock or Print-to-PDF first."
        )

    if len(src) == 0:
        src.close()
        raise RecipeExecutionError(f"'{label}' contains 0 pages.")

    probe = fitz.open()
    restricted = False
    try:
        probe.insert_pdf(src, from_page=0, to_page=0)
    except Exception:
        restricted = True
    finally:
        probe.close()

    out = fitz.open()
    try:
        for i in range(len(src)):
            spage = src[i]
            rect = spage.rect
            if not restricted and spage.rotation == 0 and rect.x0 == 0 and rect.y0 == 0:
                out.insert_pdf(src, from_page=i, to_page=i)
            elif not restricted:
                npage = out.new_page(width=rect.width, height=rect.height)
                _safe_show_pdf_page(npage, npage.rect, src, i)
            else:
                pix = spage.get_pixmap(dpi=200, alpha=False)
                npage = out.new_page(width=rect.width, height=rect.height)
                npage.insert_image(npage.rect, pixmap=pix)
    finally:
        src.close()

    return out


def normalize_to_pdf(abs_path: Path, cache_key: Optional[str] = None) -> fitz.Document:
    """
    Converts any supported file at `abs_path` into an upright, unencrypted,
    in-memory `fitz.Document`. Uses a 15-minute `/tmp/uber_bu_cache` when `cache_key`
    (such as file sha256) is supplied.
    """
    if not abs_path.is_file():
        raise RecipeExecutionError(f"File does not exist: '{abs_path}'")

    ext = abs_path.suffix.lower()
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "", cache_key or "")
    active_cache_dir = _get_cache_dir() if safe_key else None
    cache_file = (active_cache_dir / f"{safe_key}.pdf") if (active_cache_dir and safe_key) else None

    if cache_file and cache_file.is_file():
        try:
            age = time.time() - cache_file.stat().st_mtime
            if age <= CACHE_TTL_SECONDS:
                cached_doc = fitz.open(str(cache_file))
                if len(cached_doc) > 0:
                    return cached_doc
                cached_doc.close()
        except Exception:
            pass

    if ext == ".pdf":
        raw_bytes = abs_path.read_bytes()
    else:
        raw_bytes = _convert_non_pdf_to_pdf_bytes(abs_path)

    norm_doc = _open_and_normalize_pdf_bytes(raw_bytes, abs_path.name)

    if cache_file and active_cache_dir:
        tmp_cache = cache_file.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        try:
            _prune_old_cache_files(active_cache_dir)
            norm_doc.save(str(tmp_cache), deflate=True)
            os.replace(tmp_cache, cache_file)
        except Exception:
            try:
                tmp_cache.unlink(missing_ok=True)
            except OSError:
                pass

    return norm_doc


# =============================================================================
# RECIPE STEP EXECUTORS (SLICE, ROTATE, HIGHLIGHTS, STICKY NOTES, HEADER BANNER)
# =============================================================================
def _build_search_variants(term: str) -> List[str]:
    """
    Expands a dollar/text term into common formatting variants so PyMuPDF text search
    matches '$1,291.97', '1,291.97', or '1291.97' reliably without over-matching
    single/two-digit bare numbers like '0' or '10'.
    """
    clean = term.strip()
    if not clean:
        return []
    variants = [clean]
    no_dollar = clean.lstrip("$").strip()
    if no_dollar and no_dollar != clean and len(no_dollar) >= 3:
        variants.append(no_dollar)
    no_commas = no_dollar.replace(",", "")
    if no_commas and no_commas not in variants and len(no_commas) >= 3:
        variants.append(no_commas)
    return variants


def _materialize_sliced_and_rotated_pages(
    norm_doc: fitz.Document,
    selected_pages: List[int],
    rotate_deg: int,
) -> fitz.Document:
    """
    Copies `selected_pages` from `norm_doc` and, if `rotate_deg` is 90/180/270,
    physically bakes the rotation onto upright `rotation == 0` pages so downstream
    text search, sticky-note corners, and header banners never suffer coordinate drift.
    """
    out_doc = fitz.open()
    for src_pg in selected_pages:
        pno = src_pg - 1
        if rotate_deg in (90, 180, 270):
            srect = norm_doc[pno].rect
            new_w, new_h = (
                (srect.height, srect.width)
                if rotate_deg in (90, 270)
                else (srect.width, srect.height)
            )
            npage = out_doc.new_page(width=new_w, height=new_h)
            _safe_show_pdf_page(npage, npage.rect, norm_doc, pno, rotate=rotate_deg)
        else:
            out_doc.insert_pdf(norm_doc, from_page=pno, to_page=pno)
    return out_doc


def _apply_highlights(
    doc: fitz.Document,
    highlights_cfg: Dict[str, Any],
) -> None:
    terms: List[str] = []
    if highlights_cfg.get("highlight_mined", True):
        terms.extend(highlights_cfg.get("mined_terms") or [])
    terms.extend(highlights_cfg.get("extra_terms") or [])

    search_tokens: List[str] = []
    seen: Set[str] = set()
    for t in terms:
        for variant in _build_search_variants(t):
            low = variant.lower()
            if len(variant) >= 2 and low not in seen:
                seen.add(low)
                search_tokens.append(variant)

    if not search_tokens:
        return

    for page in doc:
        for token in search_tokens:
            rects = page.search_for(token)
            for rect in rects:
                annot = page.add_highlight_annot(rect)
                annot.set_colors(stroke=(1.0, 0.92, 0.23))
                annot.set_opacity(0.45)
                annot.update()


def _estimate_wrapped_line_count(
    lines: List[str],
    max_width: float,
    fontname: str = "helv",
    fontsize: float = 8.5,
) -> int:
    """
    Measures word-wrapped line count using actual PyMuPDF glyph widths so
    `insert_textbox` never overflows and silently drops all text.
    """
    total_lines = 0
    for raw_ln in lines:
        paragraphs = raw_ln.splitlines() or [""]
        for para in paragraphs:
            words = para.split(" ")
            if not words:
                total_lines += 1
                continue
            cur = ""
            para_lines = 1
            for w in words:
                candidate = f"{cur} {w}" if cur else w
                if fitz.get_text_length(candidate, fontname=fontname, fontsize=fontsize) <= max_width:
                    cur = candidate
                else:
                    if cur:
                        para_lines += 1
                    token_w = fitz.get_text_length(w, fontname=fontname, fontsize=fontsize)
                    if token_w > max_width and max_width > 0:
                        extra_wraps = int(token_w // max_width)
                        para_lines += extra_wraps
                    cur = w
            total_lines += para_lines
    return max(1, total_lines)


def _apply_sticky_notes(
    doc: fitz.Document,
    selected_source_pages: List[int],
    sticky_notes: List[Dict[str, Any]],
    actor: str = "",
) -> None:
    """
    Applies per-page sticky notes (keyed by original 1-based source page number).
    Renders BOTH:
      1. A native PDF popup Note annotation (`page.add_text_annot`), AND
      2. A compact, printable corner callout badge so the note is always visible
         even when printed or viewed in viewers that hide popup icons.
    """
    if not sticky_notes:
        return

    src_to_out_indices: Dict[int, List[int]] = {}
    for out_idx, src_pg in enumerate(selected_source_pages):
        src_to_out_indices.setdefault(src_pg, []).append(out_idx)

    corner_offsets: Dict[Tuple[int, str], float] = {}

    for sn in sticky_notes:
        src_pg = int(sn.get("page") or 1)
        out_indices = src_to_out_indices.get(src_pg)
        if not out_indices:
            continue

        corner = str(sn.get("corner") or "top-right").lower()
        note_text = str(sn.get("text") or "").strip()
        if not note_text:
            continue

        prefix = f"[{actor}] " if actor else ""
        badge_text = f"NOTE (p.{src_pg}): {prefix}{note_text}"

        for out_idx in out_indices:
            page = doc[out_idx]
            pw, ph = page.rect.width, page.rect.height
            margin = 14.0
            box_w = min(230.0, pw * 0.42)
            inner_w = max(60.0, box_w - 10.0)
            est_lines = _estimate_wrapped_line_count(
                [badge_text], max_width=inner_w, fontname="helv", fontsize=8.0
            )
            box_h = min(220.0, max(28.0, est_lines * 10.5 + 10.0))

            stack_shift = corner_offsets.get((out_idx, corner), 0.0)
            corner_offsets[(out_idx, corner)] = stack_shift + box_h + 6.0

            if corner == "top-right":
                x1 = pw - margin
                x0 = x1 - box_w
                y0 = margin + stack_shift
                y1 = y0 + box_h
                icon_pt = fitz.Point(max(margin, x0 - 22.0), y0 + 2.0)
            elif corner == "top-left":
                x0 = margin
                x1 = x0 + box_w
                y0 = margin + stack_shift
                y1 = y0 + box_h
                icon_pt = fitz.Point(min(pw - margin - 20.0, x1 + 4.0), y0 + 2.0)
            elif corner == "bottom-left":
                x0 = margin
                x1 = x0 + box_w
                y1 = ph - margin - stack_shift
                y0 = y1 - box_h
                icon_pt = fitz.Point(min(pw - margin - 20.0, x1 + 4.0), max(margin, y0 + 2.0))
            else:  # bottom-right
                x1 = pw - margin
                x0 = x1 - box_w
                y1 = ph - margin - stack_shift
                y0 = y1 - box_h
                icon_pt = fitz.Point(max(margin, x0 - 22.0), max(margin, y0 + 2.0))

            box_rect = fitz.Rect(x0, y0, x1, y1)

            try:
                t_annot = page.add_text_annot(icon_pt, badge_text, icon="Note")
                t_annot.set_info(title=actor or "Tax Preparer", content=badge_text)
                t_annot.set_colors(stroke=(0.96, 0.76, 0.05))
                t_annot.update()
            except Exception:
                pass

            shape = page.new_shape()
            shape.draw_rect(box_rect)
            shape.finish(
                color=(0.85, 0.47, 0.02),
                fill=(1.0, 0.98, 0.82),
                width=0.9,
            )
            shape.commit()

            inner_rect = fitz.Rect(x0 + 5.0, y0 + 4.0, x1 - 5.0, y1 - 4.0)
            for fs in (8.0, 7.2, 6.4, 5.6):
                rc = page.insert_textbox(
                    inner_rect,
                    badge_text,
                    fontsize=fs,
                    fontname="helv",
                    color=(0.27, 0.16, 0.02),
                    align=fitz.TEXT_ALIGN_LEFT,
                )
                if rc >= 0:
                    break


def _stamp_non_overlapping_banner(
    doc: fitz.Document,
    banner_cfg: Dict[str, Any],
    context: Dict[str, Any],
) -> None:
    """
    Expands the top of Page 0 upward by creating a taller page and placing the original
    page content below a dedicated workpaper header strip—so the banner NEVER covers
    payer names, EINs, or numbers at the top of a W-2/1099/K-1.
    """
    if not banner_cfg.get("enabled", True) or len(doc) == 0:
        return

    lines: List[str] = []
    client_label = str(context.get("client_name") or "").strip()
    tax_year = str(context.get("tax_year") or "").strip()
    actor = str(context.get("actor") or "").strip()
    header_meta = f"BACKUP DETAIL WORKPAPER ({tax_year})" if tax_year else "BACKUP DETAIL WORKPAPER"
    if client_label:
        header_meta += f"  |  {client_label}"
    if actor:
        header_meta += f"  |  Prep: {actor}"
    lines.append(header_meta)

    if banner_cfg.get("show_checklist_item", True):
        item_label = str(context.get("checklist_label") or "").strip()
        if item_label:
            lines.append(f"Item: {item_label}")

    if banner_cfg.get("show_nuggets", True):
        nuggets = context.get("mined_nuggets") or []
        if nuggets:
            nugget_str = "  |  ".join(
                f"{n.get('label')}: {n.get('value')}"
                for n in nuggets
                if isinstance(n, dict) and n.get("label")
            )
            if nugget_str:
                lines.append(f"Extracted: {nugget_str}")

    bu_note = str(banner_cfg.get("note") or "").strip()
    if bu_note:
        lines.append(f"BU Note: {bu_note}")

    orig_page = doc[0]
    pw, ph = orig_page.rect.width, orig_page.rect.height

    text_x0, text_x1 = 21.0, pw - 16.0
    usable_w = max(180.0, text_x1 - text_x0)
    wrapped_line_count = _estimate_wrapped_line_count(
        lines, max_width=usable_w, fontname="helv", fontsize=8.5
    )

    banner_h = min(280.0, max(46.0, wrapped_line_count * 12.0 + 22.0))
    banner_text = "\n".join(lines)

    tmp_doc = fitz.open()
    try:
        new_page = tmp_doc.new_page(width=pw, height=ph + banner_h)

        banner_rect = fitz.Rect(10.0, 8.0, pw - 10.0, banner_h - 4.0)
        shape = new_page.new_shape()
        shape.draw_rect(banner_rect)
        shape.finish(
            color=(0.12, 0.23, 0.37),
            fill=(0.94, 0.96, 1.0),
            width=1.0,
        )
        shape.commit()

        accent_rect = fitz.Rect(10.0, 8.0, 15.0, banner_h - 4.0)
        accent = new_page.new_shape()
        accent.draw_rect(accent_rect)
        accent.finish(color=(0.15, 0.39, 0.92), fill=(0.15, 0.39, 0.92), width=0)
        accent.commit()

        text_rect = fitz.Rect(text_x0, 12.0, text_x1, banner_h - 6.0)
        for fs in (8.5, 7.8, 7.0, 6.2):
            rc = new_page.insert_textbox(
                text_rect,
                banner_text,
                fontsize=fs,
                fontname="helv",
                color=(0.06, 0.09, 0.16),
                align=fitz.TEXT_ALIGN_LEFT,
            )
            if rc >= 0:
                break

        target_rect = fitz.Rect(0.0, banner_h, pw, ph + banner_h)
        _safe_show_pdf_page(new_page, target_rect, doc, 0)

        doc.insert_pdf(tmp_doc, from_page=0, to_page=0, start_at=0)
        doc.delete_page(1)
    finally:
        tmp_doc.close()


def apply_recipe(
    norm_doc: fitz.Document,
    recipe: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
) -> fitz.Document:
    """
    Executes a normalized recipe against an upright `norm_doc` and returns a new
    in-memory `fitz.Document` containing the sliced, rotated, highlighted, annotated,
    and banner-stamped artifact.
    """
    cfg = normalize_recipe_dict(recipe)
    ctx = context or {}

    selected_pages = parse_page_selection(
        cfg["pages"],
        total_pages=len(norm_doc),
        include_page_1=cfg["include_page_1"],
    )

    out_doc = _materialize_sliced_and_rotated_pages(
        norm_doc=norm_doc,
        selected_pages=selected_pages,
        rotate_deg=cfg["rotate"],
    )

    _apply_highlights(out_doc, cfg["highlights"])
    _apply_sticky_notes(
        out_doc,
        selected_source_pages=selected_pages,
        sticky_notes=cfg["sticky_notes"],
        actor=str(ctx.get("actor") or ""),
    )
    _stamp_non_overlapping_banner(out_doc, cfg["banner"], ctx)

    return out_doc


def execute_recipe_for_file(
    abs_path: Path,
    recipe: Dict[str, Any],
    context: Optional[Dict[str, Any]] = None,
    cache_key: Optional[str] = None,
) -> fitz.Document:
    """Convenience helper: normalizes `abs_path` and executes `recipe` in one step."""
    norm_doc = normalize_to_pdf(abs_path, cache_key=cache_key)
    try:
        return apply_recipe(norm_doc, recipe, context=context)
    finally:
        norm_doc.close()


# =============================================================================
# MASTER CONSOLIDATED BINDER COMPILER (COVER SHEET + TOC + OUTLINES)
# =============================================================================
def _sanitize_pdf_ascii(val: str, preserve_newlines: bool = False) -> str:
    """
    Normalizes common typographic characters to ASCII and replaces any remaining
    non-ASCII characters so PyMuPDF Type1 base fonts (`helv`/`hebo`) never emit `?`.
    """
    text = str(val or "")
    if preserve_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    replacements = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2212": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
        "\u2022": "-",
        "\u00a0": " ",
    }
    for src_ch, dst_ch in replacements.items():
        text = text.replace(src_ch, dst_ch)
    pattern = r"[^\n\x20-\x7E]" if preserve_newlines else r"[^\x20-\x7E]"
    return re.sub(pattern, "?", text)


def _truncate_text(val: str, max_chars: int) -> str:
    clean = re.sub(r"\s+", " ", _sanitize_pdf_ascii(val)).strip()
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 3:
        return clean[:max_chars]
    return clean[: max_chars - 3].rstrip() + "..."


def _insert_fitted_textbox(
    page: fitz.Page,
    rect: fitz.Rect,
    text: str,
    fontname: str,
    color: Tuple[float, float, float],
    sizes: Tuple[float, ...],
    align: int = fitz.TEXT_ALIGN_LEFT,
) -> None:
    clean = re.sub(r"\s+", " ", _sanitize_pdf_ascii(text)).strip()
    if not clean:
        return
    for fs in sizes:
        rc = page.insert_textbox(rect, clean, fontsize=fs, fontname=fontname, color=color, align=align)
        if rc >= 0:
            return
    page.insert_textbox(rect, clean, fontsize=sizes[-1], fontname=fontname, color=color, align=align)


def _extract_form_tag(slot_ctx: Dict[str, Any], bookmark_title: str) -> str:
    for key in ("form", "form_tag", "checklist_form", "doc_type"):
        val = str(slot_ctx.get(key) or "").strip()
        if val:
            return val
    cleaned_title = re.sub(r"^\d+\.\s*", "", (bookmark_title or "").strip())
    match = re.match(r"^([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)\b", cleaned_title)
    if match:
        token = match.group(1)
        if re.search(r"\d", token):
            return token.upper()
    return "-"


def _resolve_checklist_ref(item_key: str, manual_num: Any) -> str:
    """
    Resolves the TOC `Chk #` reference for an included recipe:
      1. Authoritative `preparer_annotations.manual_checklist_num` (positive int, non-bool)
      2. 1-based slot index for `slot:<index>` items
      3. '-' for unmapped `extra:` items
    """
    if isinstance(manual_num, int) and not isinstance(manual_num, bool) and manual_num > 0:
        return str(manual_num)
    if item_key.startswith("slot:"):
        try:
            slot_idx = int(item_key.split(":", 1)[1])
            if slot_idx >= 0:
                return str(slot_idx + 1)
        except (ValueError, IndexError):
            pass
    return "-"


def _build_cover_toc_pdf(
    client_name: str,
    qbo_id: str,
    tax_year: str,
    archived_by: str,
    archived_at: str,
    toc_entries: List[Dict[str, Any]],
    warnings: List[str],
    binder_note: str = "",
) -> fitz.Document:
    """
    Generates a clean 1+ page Cover Sheet & Table of Contents PDF with clickable
    section entries and exact page numbers.
    """
    doc = fitz.open()
    pw, ph = 612.0, 792.0  # US Letter
    margin_x = 42.0
    col_num_w = 36.0
    col_form_w = 72.0
    col_page_w = 64.0
    x_num0 = margin_x + 4.0
    x_num1 = x_num0 + col_num_w
    x_form0 = x_num1 + 6.0
    x_form1 = x_form0 + col_form_w
    x_src0 = x_form1 + 6.0
    x_src1 = pw - margin_x - col_page_w - 4.0
    x_pg0 = pw - margin_x - col_page_w
    x_pg1 = pw - margin_x - 4.0

    page = doc.new_page(width=pw, height=ph)

    header_rect = fitz.Rect(0, 0, pw, 86.0)
    sh = page.new_shape()
    sh.draw_rect(header_rect)
    sh.finish(color=(0.12, 0.23, 0.37), fill=(0.12, 0.23, 0.37), width=0)
    sh.commit()

    _insert_fitted_textbox(
        page,
        fitz.Rect(margin_x, 18.0, pw - margin_x, 46.0),
        "TARRANT ADVISORS - BACKUP DETAIL (BU) SIGN-OFF BINDER",
        fontname="hebo",
        color=(1.0, 1.0, 1.0),
        sizes=(14.0, 12.0, 10.5),
    )
    _insert_fitted_textbox(
        page,
        fitz.Rect(margin_x, 44.0, pw - margin_x, 74.0),
        f"Client: {client_name} (QBO #{qbo_id})   |   Tax Year: {tax_year}",
        fontname="helv",
        color=(0.82, 0.88, 0.96),
        sizes=(10.5, 9.5, 8.5),
    )

    y = 102.0
    _insert_fitted_textbox(
        page,
        fitz.Rect(margin_x, y, pw - margin_x, y + 20.0),
        f"Compiled By: {archived_by}   |   Compiled At: {archived_at} UTC   |   Included Artifacts: {len(toc_entries)}",
        fontname="helv",
        color=(0.28, 0.33, 0.41),
        sizes=(9.5, 8.5, 8.0),
    )
    y += 26.0

    clean_note = _sanitize_pdf_ascii((binder_note or "").strip(), preserve_newlines=True)
    if clean_note:
        note_lines = _estimate_wrapped_line_count(
            clean_note.splitlines() or [clean_note],
            max_width=(pw - 2 * margin_x - 16.0),
            fontname="helv",
            fontsize=8.5,
        )
        note_h = min(220.0, max(34.0, note_lines * 11.5 + 18.0))
        note_box = fitz.Rect(margin_x, y, pw - margin_x, y + note_h)
        ns = page.new_shape()
        ns.draw_rect(note_box)
        ns.finish(color=(0.15, 0.39, 0.92), fill=(0.94, 0.96, 1.0), width=0.8)
        ns.commit()
        page.insert_textbox(
            fitz.Rect(margin_x + 8.0, y + 6.0, pw - margin_x - 8.0, y + note_h - 6.0),
            f"Binder / TOC Note: {clean_note}",
            fontsize=8.5,
            fontname="helv",
            color=(0.06, 0.09, 0.16),
        )
        y += note_h + 12.0

    if warnings:
        warn_box = fitz.Rect(margin_x, y, pw - margin_x, y + 36.0)
        ws = page.new_shape()
        ws.draw_rect(warn_box)
        ws.finish(color=(0.73, 0.11, 0.11), fill=(0.99, 0.95, 0.95), width=0.8)
        ws.commit()
        _insert_fitted_textbox(
            page,
            fitz.Rect(margin_x + 8.0, y + 5.0, pw - margin_x - 8.0, y + 32.0),
            f"Compiler Notice: {len(warnings)} source item(s) encountered rendering warnings (see red placeholder pages).",
            fontname="hebo",
            color=(0.60, 0.11, 0.11),
            sizes=(8.5, 8.0, 7.5),
        )
        y += 46.0

    _insert_fitted_textbox(
        page,
        fitz.Rect(margin_x, y, pw - margin_x, y + 20.0),
        "TABLE OF CONTENTS",
        fontname="hebo",
        color=(0.12, 0.23, 0.37),
        sizes=(11.0, 10.0),
    )
    y += 22.0

    def _draw_table_header(target_page: fitz.Page, top_y: float) -> float:
        hdr = fitz.Rect(margin_x, top_y, pw - margin_x, top_y + 20.0)
        hs = target_page.new_shape()
        hs.draw_rect(hdr)
        hs.finish(color=(0.80, 0.84, 0.88), fill=(0.95, 0.96, 0.98), width=0.6)
        hs.commit()
        _insert_fitted_textbox(
            target_page,
            fitz.Rect(x_num0, top_y + 3.0, x_num1, top_y + 19.0),
            "Chk #",
            fontname="hebo",
            color=(0.20, 0.25, 0.33),
            sizes=(8.5, 8.0),
        )
        _insert_fitted_textbox(
            target_page,
            fitz.Rect(x_form0, top_y + 3.0, x_form1, top_y + 19.0),
            "Form",
            fontname="hebo",
            color=(0.20, 0.25, 0.33),
            sizes=(8.5, 8.0),
        )
        _insert_fitted_textbox(
            target_page,
            fitz.Rect(x_src0, top_y + 3.0, x_src1, top_y + 19.0),
            "Source File / BU Note",
            fontname="hebo",
            color=(0.20, 0.25, 0.33),
            sizes=(8.5, 8.0),
        )
        _insert_fitted_textbox(
            target_page,
            fitz.Rect(x_pg0, top_y + 3.0, x_pg1, top_y + 19.0),
            "Page",
            fontname="hebo",
            color=(0.20, 0.25, 0.33),
            sizes=(8.5, 8.0),
            align=fitz.TEXT_ALIGN_RIGHT,
        )
        return top_y + 22.0

    y = _draw_table_header(page, y)

    for entry in toc_entries:
        chk_label = _truncate_text(str(entry.get("chk_ref") or "-"), 5)
        form_tag = _truncate_text(str(entry.get("form") or "-"), 16)
        rel_path = str(entry.get("rel_path") or "")
        bu_note = str(entry.get("note") or "").strip()
        pg_num = int(entry.get("start_page") or 1)
        pg_span = int(entry.get("page_count") or 1)
        is_error = bool(entry.get("is_error"))

        row_h = 34.0 if bu_note else 24.0
        if y + row_h > ph - 42.0:
            page = doc.new_page(width=pw, height=ph)
            y = _draw_table_header(page, 42.0)

        row_rect = fitz.Rect(margin_x, y, pw - margin_x, y + row_h)
        rs = page.new_shape()
        rs.draw_line(fitz.Point(margin_x, y + row_h), fitz.Point(pw - margin_x, y + row_h))
        rs.finish(color=(0.89, 0.91, 0.94), width=0.5)
        rs.commit()

        _insert_fitted_textbox(
            page,
            fitz.Rect(x_num0, y + 3.0, x_num1, y + 21.0),
            chk_label,
            fontname="hebo",
            color=(0.73, 0.11, 0.11) if is_error else (0.12, 0.23, 0.37),
            sizes=(8.5, 8.0),
        )
        _insert_fitted_textbox(
            page,
            fitz.Rect(x_form0, y + 3.0, x_form1, y + 21.0),
            form_tag,
            fontname="hebo",
            color=(0.73, 0.11, 0.11) if is_error else (0.12, 0.23, 0.37),
            sizes=(8.0, 7.4, 6.8),
        )
        raw_sub = (f"[ERROR] {rel_path}" if is_error else f"Source: {rel_path}") + (
            f"  |  Note: {bu_note}" if bu_note else ""
        )
        sub_line = _truncate_text(raw_sub, 90 if not bu_note else 172)
        _insert_fitted_textbox(
            page,
            fitz.Rect(x_src0, y + 3.0, x_src1, y + row_h - 2.0),
            sub_line,
            fontname="hebo" if is_error else "helv",
            color=(0.73, 0.11, 0.11) if is_error else (0.15, 0.20, 0.28),
            sizes=(8.2, 7.6, 7.0),
        )
        pg_label = f"p. {pg_num}" if pg_span == 1 else f"pp. {pg_num}-{pg_num + pg_span - 1}"
        _insert_fitted_textbox(
            page,
            fitz.Rect(x_pg0, y + 3.0, x_pg1, y + 21.0),
            pg_label,
            fontname="hebo",
            color=(0.15, 0.39, 0.92),
            sizes=(8.5, 8.0, 7.5),
            align=fitz.TEXT_ALIGN_RIGHT,
        )

        entry["_toc_page_idx"] = len(doc) - 1
        entry["_toc_rect"] = row_rect
        y += row_h

    return doc


def _build_error_placeholder_pdf(
    bookmark_title: str,
    rel_path: str,
    error_message: str,
) -> fitz.Document:
    doc = fitz.open()
    page = doc.new_page(width=612.0, height=792.0)
    box = fitz.Rect(48.0, 72.0, 564.0, 260.0)
    sh = page.new_shape()
    sh.draw_rect(box)
    sh.finish(color=(0.73, 0.11, 0.11), fill=(0.99, 0.95, 0.95), width=1.5)
    sh.commit()

    page.insert_textbox(
        fitz.Rect(64.0, 88.0, 548.0, 244.0),
        (
            f"ERROR RENDERING BACKUP DETAIL ARTIFACT\n\n"
            f"Section: {bookmark_title}\n"
            f"Source File: {rel_path}\n"
            f"Reason: {error_message}"
        ),
        fontsize=10.5,
        fontname="hebo",
        color=(0.60, 0.11, 0.11),
    )
    return doc


def _load_binder_recipe_state(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
) -> Tuple[List[Tuple[str, str]], str]:
    """Loads saved `(item_key, rel_path)` order and `binder_note` from `bu_binder_recipes`."""
    try:
        row = conn.execute(
            """
            SELECT ordered_items_json, binder_note
            FROM bu_binder_recipes
            WHERE qbo_id = ? AND tax_year = ?
            """,
            (qbo_id, tax_year),
        ).fetchone()
    except sqlite3.OperationalError:
        return [], ""

    if not row:
        return [], ""

    ordered_pairs: List[Tuple[str, str]] = []
    try:
        parsed = json.loads(row["ordered_items_json"] or "[]")
        if isinstance(parsed, list):
            for entry in parsed:
                if isinstance(entry, dict):
                    ik = str(entry.get("item_key") or "").strip()
                    rp = str(entry.get("rel_path") or "").strip()
                    if ik and rp:
                        ordered_pairs.append((ik, rp))
    except Exception:
        ordered_pairs = []

    binder_note = str(row["binder_note"] or "").strip()
    return ordered_pairs, binder_note


def _reconcile_recipe_rows_order(
    rows: List[sqlite3.Row],
    preferred_order: List[Tuple[str, str]],
) -> List[sqlite3.Row]:
    """
    Orders included `bu_recipes` rows according to `preferred_order`, dropping
    any stale/excluded pairs and appending newly included items deterministically.
    """
    by_pair: Dict[Tuple[str, str], sqlite3.Row] = {
        (r["item_key"], r["rel_path"]): r for r in rows
    }
    ordered_rows: List[sqlite3.Row] = []
    seen: Set[Tuple[str, str]] = set()

    for pair in preferred_order:
        if pair in by_pair and pair not in seen:
            seen.add(pair)
            ordered_rows.append(by_pair[pair])

    for r in rows:
        pair = (r["item_key"], r["rel_path"])
        if pair not in seen:
            seen.add(pair)
            ordered_rows.append(r)

    return ordered_rows


def compile_master_binder(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    client_name: str,
    sp_folder: str,
    archived_by: str,
    archived_at: Optional[str] = None,
    slot_context_by_key: Optional[Dict[str, Dict[str, Any]]] = None,
    strict: bool = False,
    draft_ordered_items: Optional[List[Dict[str, Any]]] = None,
    draft_binder_note: Optional[str] = None,
) -> Tuple[Optional[bytes], Dict[str, Any]]:
    """
    Loads all `is_included = 1` recipes for `(qbo_id, tax_year)`, reconciles their
    order against `bu_binder_recipes` (or optional draft overrides), executes each
    recipe against its SharePoint source file, prepends a clickable Cover Sheet &
    Table of Contents (with `binder_note`), sets PDF outline bookmarks, and returns
    `(pdf_bytes, summary_meta)`.

    If there are 0 included recipes for the client, returns `(None, {"recipe_count": 0, ...})`.
    """
    ts = archived_at or utc_now_iso()
    rows = conn.execute(
        """
        SELECT item_key, rel_path, source_sha256, source_sp_unique_id,
               bookmark_title, recipe_json, updated_by
        FROM bu_recipes
        WHERE qbo_id = ? AND tax_year = ? AND is_included = 1
        ORDER BY item_key ASC, rel_path ASC
        """,
        (qbo_id, tax_year),
    ).fetchall()

    if not rows:
        return None, {
            "recipe_count": 0,
            "total_pages": 0,
            "binder_note": "",
            "warnings": [],
        }

    manual_num_by_key: Dict[str, Any] = {}
    try:
        ann_rows = conn.execute(
            """
            SELECT item_key, manual_checklist_num
            FROM preparer_annotations
            WHERE qbo_id = ? AND tax_year = ? AND manual_checklist_num IS NOT NULL
            """,
            (qbo_id, tax_year),
        ).fetchall()
        for ar in ann_rows:
            manual_num_by_key[str(ar["item_key"])] = ar["manual_checklist_num"]
    except sqlite3.OperationalError:
        manual_num_by_key = {}

    saved_order, saved_note = _load_binder_recipe_state(conn, qbo_id, tax_year)

    if draft_ordered_items is not None:
        preferred_order: List[Tuple[str, str]] = []
        for entry in draft_ordered_items:
            if isinstance(entry, dict):
                ik = str(entry.get("item_key") or "").strip()
                rp = str(entry.get("rel_path") or "").strip()
                if ik and rp:
                    preferred_order.append((ik, rp))
    else:
        preferred_order = saved_order

    binder_note = (
        str(draft_binder_note).strip()[:2000]
        if draft_binder_note is not None
        else saved_note
    )

    ordered_rows = _reconcile_recipe_rows_order(list(rows), preferred_order)

    ctx_map = slot_context_by_key or {}
    rendered_fragments: List[Tuple[Dict[str, Any], fitz.Document]] = []
    warnings: List[str] = []

    try:
        for idx, r in enumerate(ordered_rows, start=1):
            item_key = r["item_key"]
            rel_path = r["rel_path"]
            bookmark_title = (r["bookmark_title"] or "").strip() or f"{idx}. {rel_path}"
            recipe_actor = (r["updated_by"] or archived_by or "").strip()
            chk_ref = _resolve_checklist_ref(item_key, manual_num_by_key.get(item_key))

            slot_ctx = ctx_map.get(item_key) or {}
            form_tag = _extract_form_tag(slot_ctx, bookmark_title)
            exec_ctx = {
                "client_name": client_name,
                "tax_year": tax_year,
                "actor": recipe_actor,
                "checklist_label": slot_ctx.get("checklist_label") or bookmark_title,
                "mined_nuggets": slot_ctx.get("mined_nuggets") or [],
            }

            try:
                recipe_dict = normalize_recipe_dict(json.loads(r["recipe_json"]))
                abs_path, resolved_rp, live_sha = resolve_source_file_path(
                    sp_folder=sp_folder,
                    rel_path=rel_path,
                    conn=conn,
                    qbo_id=qbo_id,
                    tax_year=tax_year,
                    source_sp_unique_id=r["source_sp_unique_id"],
                    source_sha256=r["source_sha256"],
                )
                cache_key = live_sha or r["source_sha256"] or None
                frag_doc = execute_recipe_for_file(
                    abs_path=abs_path,
                    recipe=recipe_dict,
                    context=exec_ctx,
                    cache_key=cache_key,
                )
                entry_meta = {
                    "title": bookmark_title,
                    "chk_ref": chk_ref,
                    "form": form_tag,
                    "rel_path": resolved_rp,
                    "note": recipe_dict["banner"]["note"],
                    "page_count": len(frag_doc),
                    "is_error": False,
                }
                rendered_fragments.append((entry_meta, frag_doc))
            except Exception as exc:
                if strict:
                    raise
                msg = f"{bookmark_title} ({rel_path}): {exc}"
                warnings.append(msg)
                err_doc = _build_error_placeholder_pdf(bookmark_title, rel_path, str(exc))
                entry_meta = {
                    "title": f"[ERROR] {bookmark_title}",
                    "chk_ref": chk_ref,
                    "form": form_tag,
                    "rel_path": rel_path,
                    "note": str(exc),
                    "page_count": len(err_doc),
                    "is_error": True,
                }
                rendered_fragments.append((entry_meta, err_doc))

        toc_entries = [meta for meta, _ in rendered_fragments]
        probe_cover = _build_cover_toc_pdf(
            client_name=client_name,
            qbo_id=qbo_id,
            tax_year=tax_year,
            archived_by=archived_by,
            archived_at=ts,
            toc_entries=toc_entries,
            warnings=warnings,
            binder_note=binder_note,
        )
        cover_pages = len(probe_cover)
        probe_cover.close()

        cursor_page = cover_pages + 1
        for meta, _ in rendered_fragments:
            meta["start_page"] = cursor_page
            cursor_page += int(meta["page_count"])

        final_cover = _build_cover_toc_pdf(
            client_name=client_name,
            qbo_id=qbo_id,
            tax_year=tax_year,
            archived_by=archived_by,
            archived_at=ts,
            toc_entries=toc_entries,
            warnings=warnings,
            binder_note=binder_note,
        )

        master = fitz.open()
        master.insert_pdf(final_cover)
        final_cover.close()

        for _, frag_doc in rendered_fragments:
            master.insert_pdf(frag_doc)

        for meta in toc_entries:
            toc_pg_idx = meta.get("_toc_page_idx")
            toc_rect = meta.get("_toc_rect")
            target_0based = int(meta["start_page"]) - 1
            if isinstance(toc_pg_idx, int) and toc_rect is not None and 0 <= target_0based < len(master):
                master[toc_pg_idx].insert_link(
                    {
                        "kind": fitz.LINK_GOTO,
                        "from": toc_rect,
                        "page": target_0based,
                        "to": fitz.Point(0, 0),
                    }
                )

        outline_toc: List[List[Any]] = [[1, "Cover & Table of Contents", 1]]
        for meta in toc_entries:
            chk_ref = meta.get("chk_ref")
            prefix = f"[{chk_ref}] " if chk_ref and chk_ref != "-" else ""
            outline_toc.append([1, f"{prefix}{meta['title']}", int(meta["start_page"])])
        master.set_toc(outline_toc)

        pdf_bytes = master.tobytes(deflate=True)
        total_pages = len(master)
        master.close()

        return pdf_bytes, {
            "recipe_count": len(rendered_fragments),
            "cover_pages": cover_pages,
            "total_pages": total_pages,
            "binder_note": binder_note,
            "warnings": warnings,
        }
    finally:
        for _, frag_doc in rendered_fragments:
            try:
                frag_doc.close()
            except Exception:
                pass