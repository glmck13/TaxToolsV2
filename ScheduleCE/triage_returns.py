#!/usr/bin/env python3
"""
Local $0 Triage & Deduplication for ProConnect Tax Returns (Flat --pdf-root).

Scans the immediate PDFs in `--pdf-root` (non-recursive), inspects PDFs locally
via PyMuPDF, drops returns without Schedule C or Schedule E pages, maps each
return to `qbosp.csv` via filename prefix + extracted taxpayer header name,
deduplicates identical Schedule C/E content, resolves draft/updated/final
version chains per taxpayer, and stages clean PDFs + `manifest.json` ready for:
    strip.py -> gemextract.py -> spreadsheet.py
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pymupdf

NON_1040_FILENAME_RE = re.compile(
    r"(?:\bgift[\s_-]*tax\b|\bform[\s_-]*709\b|\b8879\b|\be[\s_-]*signatures?\b"
    r"|\binvoice\b|\bagreement\b|\bsummary[\s_-]*of[\s_-]*tax\b"
    r"|\boverview\b|\bquestions\b)",
    re.IGNORECASE,
)

VERSION_PATTERNS: List[Tuple[int, re.Pattern]] = [
    (50, re.compile(r"\bamended\b", re.IGNORECASE)),
    (40, re.compile(r"\b(final|electronically[\s_-]*filed|electronic[\s_-]*filed)\b", re.IGNORECASE)),
    (30, re.compile(r"\b(updated|udated|correct(?:ed)?)\b", re.IGNORECASE)),
    (15, re.compile(r"\b\d{1,2}-\d{1,2}(?:-\d{2,4})?\b")),
    (-20, re.compile(r"\b(prelim(?:inary)?|draft)\b", re.IGNORECASE)),
    (-40, re.compile(r"\bsupers?eeded\b", re.IGNORECASE)),
]

# Manual aliases for folder/prefix keys whose spelling/suffix differs from qbosp.csv
FOLDER_TO_QBO_ALIASES: Dict[str, str] = {
}

STOP_TOKENS = {"shared", "llc", "inc", "pllc", "corp", "the", "and", "trust", "estate", "of"}


def norm_key(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"\s*-\s*SHARED\s*$", "", s, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def is_schedule_page(page: pymupdf.Page) -> Tuple[bool, str, bool]:
    """
    Mirrors strip.py header detection for Schedule C/E and overflow statements.
    Returns (is_match, schedule_type, is_statement_page).
    """
    rect = page.rect
    header_rect = pymupdf.Rect(0, 0, rect.width, rect.height * 0.22)
    header_text = page.get_text("text", clip=header_rect).upper()

    is_stmt = "STATEMENT" in header_text
    is_c = (
        ("SCHEDULE C" in header_text and "PROFIT OR LOSS FROM BUSINESS" in header_text)
        or "SCHEDULE C (FORM 1040)" in header_text
        or (is_stmt and "SCHEDULE C" in header_text)
    )
    is_e = (
        ("SCHEDULE E" in header_text and "SUPPLEMENTAL INCOME AND LOSS" in header_text)
        or "SCHEDULE E (FORM 1040)" in header_text
        or (is_stmt and "SCHEDULE E" in header_text)
    )

    if not (is_c or is_e):
        return False, "", False
    return True, ("C" if is_c else "E"), is_stmt


def extract_taxpayer_info(page: pymupdf.Page, fallback_key: str) -> Tuple[str, str]:
    """
    Extracts (taxpayer_key, raw_taxpayer_name) from the unredacted top header so
    separate returns in one household (e.g., MFS or dependents) are preserved
    and generic filenames can still be matched to qbosp.csv.
    """
    rect = page.rect
    header_rect = pymupdf.Rect(0, 0, rect.width, rect.height * 0.18)
    header_text = page.get_text("text", clip=header_rect)

    ssn_match = re.search(r"\b\d{3}-\d{2}-(\d{4})\b", header_text)
    ssn_last4 = ssn_match.group(1) if ssn_match else ""

    lines = [re.sub(r"\s+", " ", ln).strip() for ln in header_text.splitlines() if ln.strip()]
    taxpayer_name = ""
    for i, ln in enumerate(lines):
        low = ln.lower()
        if "name of proprietor" in low or "name(s) shown on return" in low:
            after = re.split(
                r"name of proprietor|name\(s\) shown on return", ln, flags=re.IGNORECASE
            )[-1].strip(" :")
            if after and len(after) > 2 and not after.lower().startswith("social"):
                taxpayer_name = after
            elif i + 1 < len(lines):
                nxt = lines[i + 1]
                if not re.match(r"^\d{3}-\d{2}-\d{4}$", nxt) and "social security" not in nxt.lower():
                    taxpayer_name = nxt
            break

    norm_name = re.sub(r"[^A-Z0-9]+", "_", taxpayer_name.upper()).strip("_")[:32]
    if norm_name and ssn_last4:
        return f"{norm_name}_{ssn_last4}", taxpayer_name
    if ssn_last4:
        return f"{fallback_key}_{ssn_last4}", taxpayer_name
    if norm_name:
        return norm_name, taxpayer_name
    return fallback_key, ""


def score_filename_version(filename: str) -> int:
    score = 0
    for pts, pat in VERSION_PATTERNS:
        if pat.search(filename):
            score += pts
    return score


def _owner_affinity_bonus(candidate: dict) -> int:
    """
    Gives a tie-breaking bonus when the extracted taxpayer name overlaps with
    the matched QBO name, preventing cross-client misfiles from winning global
    content deduplication over the true owner's copy.
    """
    tp_tokens = {
        t for t in re.split(r"[^a-z0-9]+", candidate.get("raw_taxpayer_name", "").lower())
        if len(t) >= 3 and t not in STOP_TOKENS
    }
    if not tp_tokens:
        return 0
    owner_text = f"{candidate.get('qbo_name', '')} {candidate.get('sp_folder', '')}".lower()
    owner_tokens = {
        t for t in re.split(r"[^a-z0-9]+", owner_text)
        if len(t) >= 3 and t not in STOP_TOKENS
    }
    return 25 if (tp_tokens & owner_tokens) else 0


def _score_qbo_candidate(row: dict) -> Tuple[int, float, int]:
    """Ranks canonical QBO records above 'QB Only-' duplicates, timestamped records, or 'Do not use' entries."""
    name = row["qbo_name"]
    penalty = 0
    if re.search(r"\bdo not use\b", name, re.IGNORECASE):
        penalty -= 100
    if re.match(r"^qb\s*only", name, re.IGNORECASE):
        penalty -= 20
    if re.search(r"_\d{10,}$", name):
        penalty -= 15
    try:
        conf = float(row["confidence_score"])
    except ValueError:
        conf = 0.0
    try:
        qid_num = int(row["qbo_id"])
    except ValueError:
        qid_num = 999999999
    return (penalty, conf, -qid_num)


def load_qbosp_mapping(map_path: Path) -> Tuple[Dict[str, dict], Dict[str, dict], List[dict]]:
    """
    Parses colon-delimited `qbosp.csv` (`qbo_id:qbo_name:matched_sp_folder:confidence_score:match_reason`).
    Returns:
      - by_norm_folder: normalized SharePoint folder -> winning QBO record
      - by_qbo_id: qbo_id -> best QBO record
      - canonical_records: deduplicated list of winning QBO records for token/prefix matching
    """
    if not map_path.is_file():
        sys.stderr.write(f"Error: QBO mapping file '{map_path}' not found.\n")
        sys.exit(1)

    by_qbo_id: Dict[str, dict] = {}
    grouped_by_folder: Dict[str, List[dict]] = {}

    with open(map_path, "r", encoding="utf-8-sig") as f:
        _ = f.readline()  # skip header
        for line in f:
            line = line.rstrip("\r\n")
            if not line:
                continue
            parts = line.split(":", 4)
            if len(parts) < 3:
                continue
            rec = {
                "qbo_id": parts[0].strip(),
                "qbo_name": parts[1].strip(),
                "matched_sp_folder": parts[2].strip(),
                "confidence_score": parts[3].strip() if len(parts) > 3 else "0.0",
                "match_reason": parts[4].strip() if len(parts) > 4 else "",
            }
            existing = by_qbo_id.get(rec["qbo_id"])
            if existing is None or _score_qbo_candidate(rec) > _score_qbo_candidate(existing):
                by_qbo_id[rec["qbo_id"]] = rec

            nf = norm_key(rec["matched_sp_folder"])
            if nf and "unmatched" not in nf:
                grouped_by_folder.setdefault(nf, []).append(rec)

    by_norm_folder: Dict[str, dict] = {}
    canonical_records: List[dict] = []
    for nf, candidates in grouped_by_folder.items():
        candidates.sort(key=_score_qbo_candidate, reverse=True)
        winner = candidates[0]
        winner["norm_folder"] = nf
        winner["tokens"] = {
            t for t in re.split(r"[^a-z0-9]+", f"{winner['qbo_name']} {winner['matched_sp_folder']}".lower())
            if len(t) >= 3 and t not in STOP_TOKENS
        }
        by_norm_folder[nf] = winner
        canonical_records.append(winner)

    canonical_records.sort(key=lambda r: len(r["norm_folder"]), reverse=True)
    return by_norm_folder, by_qbo_id, canonical_records


def match_qbo_record(
    filename_stem: str,
    raw_taxpayer_name: str,
    by_norm_folder: Dict[str, dict],
    by_qbo_id: Dict[str, dict],
    canonical_records: List[dict],
) -> Optional[dict]:
    """
    Matches a flat PDF filename + extracted taxpayer header name to qbosp.csv:
      1. Alias prefix/exact match
      2. Exact or prefix match against normalized SharePoint folder keys
      3. Multi-token overlap (or exact single-token match) between PDF taxpayer header and QBO/SP name
    """
    norm_stem = norm_key(filename_stem)

    # 1. Check manual alias prefixes
    for alias_key, qbo_id in sorted(FOLDER_TO_QBO_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
        na = norm_key(alias_key)
        if norm_stem == na or norm_stem.startswith(na + "_"):
            rec = by_qbo_id.get(qbo_id)
            if rec:
                return rec

    # 2. Exact or prefix match against normalized SharePoint folder names
    if norm_stem in by_norm_folder:
        return by_norm_folder[norm_stem]
    for rec in canonical_records:
        nf = rec["norm_folder"]
        if len(nf) >= 5 and norm_stem.startswith(nf + "_"):
            return rec

    # 3. Match extracted PDF taxpayer header name against QBO/SharePoint tokens
    tp_tokens = {
        t for t in re.split(r"[^a-z0-9]+", raw_taxpayer_name.lower())
        if len(t) >= 3 and t not in STOP_TOKENS
    }
    if tp_tokens:
        best_rec = None
        best_overlap = 0
        for rec in canonical_records:
            overlap = len(tp_tokens & rec["tokens"])
            if overlap > best_overlap:
                best_overlap = overlap
                best_rec = rec
        if best_rec and (
            best_overlap >= 2
            or (best_overlap == 1 and len(tp_tokens) == 1 and len(best_rec["tokens"]) == 1)
        ):
            return best_rec

    return None


def inspect_candidate_pdf(pdf_path: Path) -> Optional[dict]:
    try:
        doc = pymupdf.open(pdf_path)
    except Exception as e:
        sys.stderr.write(f"  [WARN] Could not open '{pdf_path}': {e}\n")
        return None

    try:
        if doc.is_encrypted or doc.page_count == 0:
            return None

        matched_pages: List[int] = []
        sched_types = set()
        normalized_chunks: List[str] = []
        primary_tp_key = ""
        primary_tp_name = ""
        fallback_tp_key = ""
        fallback_tp_name = ""

        for idx, page in enumerate(doc):
            is_match, stype, is_stmt = is_schedule_page(page)
            if is_match:
                matched_pages.append(idx + 1)
                sched_types.add(stype)
                if not is_stmt and not primary_tp_key:
                    primary_tp_key, primary_tp_name = extract_taxpayer_info(
                        page, fallback_key=pdf_path.stem
                    )
                elif is_stmt and not fallback_tp_key:
                    fallback_tp_key, fallback_tp_name = extract_taxpayer_info(
                        page, fallback_key=pdf_path.stem
                    )
                txt = re.sub(r"\s+", " ", page.get_text("text") or "").strip()
                normalized_chunks.append(txt)

        if not matched_pages:
            return None

        content_hash = hashlib.sha256("\n".join(normalized_chunks).encode("utf-8")).hexdigest()
        stat = pdf_path.stat()

        return {
            "pdf_path": pdf_path,
            "filename": pdf_path.name,
            "stem": pdf_path.stem,
            "matched_pages": matched_pages,
            "schedule_types": sorted(sched_types),
            "taxpayer_key": primary_tp_key or fallback_tp_key or pdf_path.stem,
            "raw_taxpayer_name": primary_tp_name or fallback_tp_name or "",
            "content_hash": content_hash,
            "version_score": score_filename_version(pdf_path.name),
            "mtime": stat.st_mtime,
        }
    finally:
        doc.close()


def triage_returns(
    pdf_root: Path,
    out_dir: Path,
    qbo_map_path: Path,
    include_inactive: bool = False,
    copy_files: bool = False,
):
    if not pdf_root.is_dir():
        sys.stderr.write(f"Error: PDF root directory '{pdf_root}' does not exist.\n")
        sys.exit(1)

    by_norm_folder, by_qbo_id, canonical_records = load_qbosp_mapping(qbo_map_path)

    # Flat, non-recursive scan of immediate PDFs in --pdf-root
    all_pdfs = sorted(
        p for p in pdf_root.iterdir()
        if p.is_file() and p.suffix.lower() == ".pdf"
    )

    stats = {
        "total_pdfs_scanned": len(all_pdfs),
        "skipped_inactive": 0,
        "skipped_non_1040_name": 0,
        "no_schedule_ce": 0,
        "unmapped_qbo": 0,
        "exact_content_dups": 0,
        "superseded_versions": 0,
        "staged": 0,
    }

    candidates: List[dict] = []

    for pdf_path in all_pdfs:
        if not include_inactive and pdf_path.name.lower().startswith("inactive_clients"):
            stats["skipped_inactive"] += 1
            continue

        if NON_1040_FILENAME_RE.search(pdf_path.name):
            stats["skipped_non_1040_name"] += 1
            continue

        meta = inspect_candidate_pdf(pdf_path)
        if not meta:
            stats["no_schedule_ce"] += 1
            continue

        qbo_rec = match_qbo_record(
            filename_stem=meta["stem"],
            raw_taxpayer_name=meta["raw_taxpayer_name"],
            by_norm_folder=by_norm_folder,
            by_qbo_id=by_qbo_id,
            canonical_records=canonical_records,
        )

        if qbo_rec:
            meta["qbo_id"] = qbo_rec["qbo_id"]
            meta["qbo_name"] = qbo_rec["qbo_name"]
            meta["sp_folder"] = qbo_rec["matched_sp_folder"]
        else:
            stats["unmapped_qbo"] += 1
            meta["qbo_id"] = f"UNMAPPED_{meta['taxpayer_key']}"
            meta["qbo_name"] = meta["raw_taxpayer_name"] or meta["stem"]
            meta["sp_folder"] = ""
            sys.stderr.write(f"  [WARN] No QBO match in qbosp.csv for '{pdf_path.name}'\n")

        candidates.append(meta)

    # Pass 1 Dedup: Exact Schedule C/E content hash across the corpus
    candidates.sort(
        key=lambda c: (
            _owner_affinity_bonus(c) + c["version_score"],
            c["mtime"],
            -len(c["filename"]),
        ),
        reverse=True,
    )
    by_hash: Dict[str, dict] = {}
    unique_content: List[dict] = []
    for c in candidates:
        h = c["content_hash"]
        if h in by_hash:
            stats["exact_content_dups"] += 1
            continue
        by_hash[h] = c
        unique_content.append(c)

    # Pass 2 Resolution: Group by (qbo_id, taxpayer_key) to resolve draft/updated/final
    # revisions for the same taxpayer while preserving distinct household taxpayers
    by_taxpayer: Dict[Tuple[str, str], List[dict]] = {}
    for c in unique_content:
        key = (c["qbo_id"], c["taxpayer_key"])
        by_taxpayer.setdefault(key, []).append(c)

    winners: List[dict] = []
    for key, group in sorted(by_taxpayer.items(), key=lambda kv: kv[0]):
        group.sort(
            key=lambda c: (_owner_affinity_bonus(c) + c["version_score"], c["mtime"]),
            reverse=True,
        )
        winners.append(group[0])
        stats["superseded_versions"] += len(group) - 1

    # Safely prepare output directory without deleting unrelated files
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_pdf in out_dir.glob("*.pdf"):
        if old_pdf.is_symlink() or old_pdf.is_file():
            old_pdf.unlink()

    qbo_counts: Dict[str, int] = {}
    for w in winners:
        qbo_counts[w["qbo_id"]] = qbo_counts.get(w["qbo_id"], 0) + 1

    manifest = []
    seen_staged_names = set()

    for w in winners:
        qbo_id = w["qbo_id"]
        safe_qbo = re.sub(r"[^A-Za-z0-9_-]+", "_", qbo_id).strip("_")
        safe_tp = re.sub(r"[^A-Za-z0-9_-]+", "_", w["taxpayer_key"]).strip("_")
        taxpayer_suffix = f"__{safe_tp}" if qbo_counts[qbo_id] > 1 else ""

        staged_name = f"{safe_qbo}__{safe_tp}.pdf"
        if staged_name in seen_staged_names:
            staged_name = f"{safe_qbo}__{safe_tp}__{w['content_hash'][:6]}.pdf"
        seen_staged_names.add(staged_name)

        dst_path = out_dir / staged_name
        if copy_files:
            shutil.copy2(w["pdf_path"], dst_path)
        else:
            os.symlink(w["pdf_path"].resolve(), dst_path)

        stats["staged"] += 1
        manifest.append(
            {
                "staged_pdf": staged_name,
                "qbo_id": qbo_id,
                "qbo_name": w["qbo_name"],
                "sp_folder": w["sp_folder"],
                "taxpayer_key": w["taxpayer_key"],
                "source_filename": w["filename"],
                "source_path": str(w["pdf_path"]),
                "schedule_types": w["schedule_types"],
                "matched_pages": w["matched_pages"],
                "suggested_xlsx_name": f"2025_Tax_Organizer{taxpayer_suffix}.xlsx",
            }
        )

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print("\n=== Triage Summary ===")
    print(f"  Total PDFs scanned:          {stats['total_pdfs_scanned']}")
    print(f"  Skipped Inactive_Clients:    {stats['skipped_inactive']}")
    print(f"  Skipped non-1040 filenames:  {stats['skipped_non_1040_name']}")
    print(f"  No Schedule C/E pages ($0):  {stats['no_schedule_ce']}")
    print(f"  Exact Schedule C/E dups:     {stats['exact_content_dups']}")
    print(f"  Superseded revisions:        {stats['superseded_versions']}")
    print(f"  Unmapped QBO files:          {stats['unmapped_qbo']}")
    print(f"  Staged unique returns:       {stats['staged']} -> '{out_dir}/'")
    print(f"  Manifest written:            '{manifest_path}'")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Scan flat --pdf-root and filter/deduplicate ProConnect returns containing Schedule C/E."
    )
    parser.add_argument(
        "--pdf-root",
        type=Path,
        required=True,
        help="Flat directory containing the downloaded PDFs",
    )
    parser.add_argument(
        "--qbo-map",
        type=Path,
        default=Path("qbosp.csv"),
        help="Path to colon-delimited qbosp.csv (default: qbosp.csv)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("staged_sched_ce"),
        help="Output directory for triaged PDFs and manifest.json (default: staged_sched_ce)",
    )
    parser.add_argument(
        "--include-inactive",
        action="store_true",
        help="Include files prefixed with Inactive_Clients (skipped by default)",
    )
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy PDFs into --out-dir instead of creating symlinks",
    )
    args = parser.parse_args()

    triage_returns(
        pdf_root=args.pdf_root,
        out_dir=args.out_dir,
        qbo_map_path=args.qbo_map,
        include_inactive=args.include_inactive,
        copy_files=args.copy,
    )
