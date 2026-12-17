#!/usr/bin/env python3
"""
End-to-End Tax Organizer Pipeline Orchestrator.

Runs:
  1. triage_returns.py  -> Filters, deduplicates, and maps returns against qbosp.csv
  2. Unmapped isolation -> Copies UNMAPPED_* returns to <out-dir>/unmapped/ and skips LLM
  3. strip.py           -> Extracts target schedules and purges PII -> <out-dir>/stripped/
  4. gemextract.py      -> Extracts structured JSON via Gemini     -> <out-dir>/json/
  5. spreadsheet.py     -> Builds Excel organizer                   -> <out-dir>/organizers/*.xlsx
  6. htmlreport.py      -> Builds interactive HTML organizer        -> <out-dir>/organizers/*.html
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List


REQUIRED_SCRIPTS = (
    "triage_returns.py",
    "strip.py",
    "gemextract.py",
    "spreadsheet.py",
    "htmlreport.py",
)


def _trim_to_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip("_")


def make_short_prefix(
    staged_stem: str,
    base_org_stem: str = "2025_Tax_Organizer",
    max_prefix_bytes: int = 240,
) -> str:
    """Builds a bounded, collision-resistant filename prefix well under 255 bytes."""
    full_prefix = f"{staged_stem}__{base_org_stem}"
    if len(full_prefix.encode("utf-8")) <= max_prefix_bytes:
        return full_prefix

    digest = hashlib.sha256(full_prefix.encode("utf-8")).hexdigest()[:8]
    safe_base = _trim_to_utf8_bytes(base_org_stem, 40) or "Tax_Organizer"
    suffix = f"__{safe_base}__{digest}"
    suffix_bytes = len(suffix.encode("utf-8"))

    keep_bytes = max(16, max_prefix_bytes - suffix_bytes)
    trimmed_stem = _trim_to_utf8_bytes(staged_stem, keep_bytes)
    candidate = f"{trimmed_stem}{suffix}"
    if len(candidate.encode("utf-8")) > max_prefix_bytes:
        return _trim_to_utf8_bytes(candidate, max_prefix_bytes)
    return candidate


def run_step(cmd: List[str], step_label: str) -> subprocess.CompletedProcess:
    """Executes a pipeline subprocess and captures stdout/stderr."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def orchestrate_pipeline(
    pdf_root: Path,
    out_dir: Path,
    qbo_map: Path,
    include_inactive: bool = False,
    copy_staged: bool = False,
    force: bool = False,
    triage_only: bool = False,
):
    script_dir = Path(__file__).resolve().parent

    # 1. Pre-flight verification of sibling scripts and API key
    missing_scripts = [s for s in REQUIRED_SCRIPTS if not (script_dir / s).is_file()]
    if missing_scripts:
        sys.stderr.write(
            f"Error: Missing required pipeline script(s) in '{script_dir}': {', '.join(missing_scripts)}\n"
        )
        sys.exit(1)

    if not triage_only and not os.environ.get("GEMINI_API_KEY"):
        sys.stderr.write(
            "Error: GEMINI_API_KEY environment variable is not set. Export it before running extraction.\n"
        )
        sys.exit(1)

    staged_dir = out_dir / "staged"
    unmapped_dir = out_dir / "unmapped"
    stripped_dir = out_dir / "stripped"
    json_dir = out_dir / "json"
    organizers_dir = out_dir / "organizers"

    for d in (staged_dir, unmapped_dir, stripped_dir, json_dir, organizers_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 2. Step 1: Run triage_returns.py
    print("=== Step 1: Running Triage & Deduplication ===")
    triage_cmd = [
        sys.executable,
        str(script_dir / "triage_returns.py"),
        "--pdf-root",
        str(pdf_root),
        "--qbo-map",
        str(qbo_map),
        "--out-dir",
        str(staged_dir),
    ]
    if include_inactive:
        triage_cmd.append("--include-inactive")
    if copy_staged:
        triage_cmd.append("--copy")

    triage_res = subprocess.run(triage_cmd)
    if triage_res.returncode != 0:
        sys.stderr.write("Error: triage_returns.py failed. Aborting pipeline.\n")
        sys.exit(triage_res.returncode)

    manifest_path = staged_dir / "manifest.json"
    if not manifest_path.is_file():
        sys.stderr.write(f"Error: Expected manifest not found at '{manifest_path}'.\n")
        sys.exit(1)

    manifest: List[Dict[str, Any]] = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest:
        print("No Schedule C/E returns staged by triage. Nothing to process.")
        sys.exit(0)

    # Refresh unmapped directory and partition mapped vs. unmapped returns
    for old_pdf in unmapped_dir.glob("*.pdf"):
        if old_pdf.is_file() or old_pdf.is_symlink():
            old_pdf.unlink()

    mapped_items: List[Dict[str, Any]] = []
    unmapped_items: List[Dict[str, Any]] = []

    for entry in manifest:
        qbo_id = str(entry.get("qbo_id", ""))
        staged_pdf = staged_dir / entry["staged_pdf"]
        if qbo_id.startswith("UNMAPPED_"):
            unmapped_items.append(entry)
            if staged_pdf.exists():
                shutil.copy2(staged_pdf.resolve(), unmapped_dir / entry["staged_pdf"])
        else:
            mapped_items.append(entry)

    print(
        f"\nPartitioned {len(manifest)} staged return(s): "
        f"{len(mapped_items)} mapped, {len(unmapped_items)} isolated to '{unmapped_dir}/'."
    )

    if triage_only:
        print("Flag --triage-only set. Stopping after triage and unmapped isolation.")
        sys.exit(0)

    # 3. Step 2: Process each mapped return sequentially
    print("\n=== Step 2: Running strip -> gemextract -> spreadsheet -> htmlreport ===")
    py = sys.executable
    strip_script = str(script_dir / "strip.py")
    extract_script = str(script_dir / "gemextract.py")
    sheet_script = str(script_dir / "spreadsheet.py")
    html_script = str(script_dir / "htmlreport.py")

    results_log: List[Dict[str, Any]] = []
    counts = {
        "succeeded": 0,
        "skipped_existing": 0,
        "empty_extract": 0,
        "failed": 0,
        "unmapped_isolated": len(unmapped_items),
    }

    total = len(mapped_items)
    for idx, entry in enumerate(mapped_items, start=1):
        staged_name = entry["staged_pdf"]
        staged_stem = Path(staged_name).stem
        staged_pdf = staged_dir / staged_name

        # Flat output filenames prefixed with staged_stem to prevent collisions
        base_org_stem = Path(entry.get("suggested_xlsx_name") or "2025_Tax_Organizer.xlsx").stem
        out_prefix = make_short_prefix(staged_stem, base_org_stem)

        stripped_pdf = stripped_dir / f"{staged_stem}.sanitized.pdf"
        json_path = json_dir / f"{staged_stem}.json"
        xlsx_path = organizers_dir / f"{out_prefix}.xlsx"
        html_path = organizers_dir / f"{out_prefix}.html"

        print(f"\n[{idx}/{total}] {staged_name} ({entry.get('qbo_name', '')})")

        if not force and xlsx_path.is_file() and html_path.is_file():
            print("  -> Already exists (--force not set). Skipping.")
            counts["skipped_existing"] += 1
            results_log.append({
                "staged_pdf": staged_name,
                "qbo_id": entry.get("qbo_id"),
                "status": "skipped_existing",
                "xlsx": str(xlsx_path),
                "html": str(html_path),
            })
            continue

        t0 = time.time()

        # 3a. strip.py
        if force or not stripped_pdf.is_file() or stripped_pdf.stat().st_size == 0:
            res_strip = run_step([py, strip_script, str(staged_pdf), str(stripped_pdf)], "strip")
            if res_strip.returncode != 0:
                err = res_strip.stderr.strip() or "strip.py exited with non-zero status"
                sys.stderr.write(f"  [ERROR in strip.py]: {err}\n")
                counts["failed"] += 1
                results_log.append({
                    "staged_pdf": staged_name,
                    "qbo_id": entry.get("qbo_id"),
                    "status": "failed_strip",
                    "error": err,
                })
                continue

        if not stripped_pdf.is_file() or stripped_pdf.stat().st_size == 0:
            msg = "No Schedule C/E pages retained after strip.py"
            print(f"  -> {msg}. Skipping downstream steps.")
            counts["empty_extract"] += 1
            results_log.append({
                "staged_pdf": staged_name,
                "qbo_id": entry.get("qbo_id"),
                "status": "empty_stripped_pdf",
            })
            continue

        # 3b. gemextract.py (writes JSON to stdout -> save to json_path)
        if force or not json_path.is_file() or json_path.stat().st_size == 0:
            res_ext = run_step([py, extract_script, str(stripped_pdf)], "gemextract")
            if res_ext.returncode != 0:
                err = res_ext.stderr.strip() or "gemextract.py exited with non-zero status"
                sys.stderr.write(f"  [ERROR in gemextract.py]: {err}\n")
                counts["failed"] += 1
                results_log.append({
                    "staged_pdf": staged_name,
                    "qbo_id": entry.get("qbo_id"),
                    "status": "failed_gemextract",
                    "error": err,
                })
                continue

            raw_json = res_ext.stdout.strip()
            if not raw_json or raw_json == "{}":
                print("  -> gemextract.py returned empty JSON. Skipping organizers.")
                counts["empty_extract"] += 1
                results_log.append({
                    "staged_pdf": staged_name,
                    "qbo_id": entry.get("qbo_id"),
                    "status": "empty_json",
                })
                continue

            json_path.write_text(raw_json + "\n", encoding="utf-8")

        # 3c. spreadsheet.py
        res_xlsx = run_step([py, sheet_script, str(json_path), str(xlsx_path)], "spreadsheet")
        if res_xlsx.returncode != 0:
            err = res_xlsx.stderr.strip() or "spreadsheet.py exited with non-zero status"
            sys.stderr.write(f"  [ERROR in spreadsheet.py]: {err}\n")
            counts["failed"] += 1
            results_log.append({
                "staged_pdf": staged_name,
                "qbo_id": entry.get("qbo_id"),
                "status": "failed_spreadsheet",
                "error": err,
            })
            continue

        # 3d. htmlreport.py
        res_html = run_step([py, html_script, str(json_path), "-o", str(html_path)], "htmlreport")
        if res_html.returncode != 0:
            err = res_html.stderr.strip() or "htmlreport.py exited with non-zero status"
            sys.stderr.write(f"  [ERROR in htmlreport.py]: {err}\n")
            counts["failed"] += 1
            results_log.append({
                "staged_pdf": staged_name,
                "qbo_id": entry.get("qbo_id"),
                "status": "failed_htmlreport",
                "error": err,
            })
            continue

        elapsed = time.time() - t0
        print(f"  -> Done in {elapsed:.1f}s: {xlsx_path.name} & {html_path.name}")
        counts["succeeded"] += 1
        results_log.append({
            "staged_pdf": staged_name,
            "qbo_id": entry.get("qbo_id"),
            "qbo_name": entry.get("qbo_name"),
            "status": "succeeded",
            "elapsed_sec": round(elapsed, 2),
            "stripped_pdf": str(stripped_pdf),
            "json": str(json_path),
            "xlsx": str(xlsx_path),
            "html": str(html_path),
        })

    # 4. Write audit summary
    summary = {
        "pdf_root": str(pdf_root),
        "out_dir": str(out_dir),
        "counts": counts,
        "unmapped_returns": [
            {
                "staged_pdf": u["staged_pdf"],
                "taxpayer_key": u.get("taxpayer_key"),
                "source_filename": u.get("source_filename"),
            }
            for u in unmapped_items
        ],
        "processed_returns": results_log,
    }
    summary_path = out_dir / "pipeline_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print("\n=== Pipeline Complete ===")
    print(f"  Succeeded:          {counts['succeeded']}")
    print(f"  Skipped (existing): {counts['skipped_existing']}")
    print(f"  Empty / no data:    {counts['empty_extract']}")
    print(f"  Unmapped isolated:  {counts['unmapped_isolated']} -> '{unmapped_dir}/'")
    print(f"  Failed:             {counts['failed']}")
    print(f"  Audit summary:      '{summary_path}'")

    if counts["failed"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run end-to-end tax return triage, PII redaction, Gemini extraction, and organizer generation."
    )
    parser.add_argument(
        "--pdf-root",
        type=Path,
        required=True,
        help="Flat directory containing raw tax return PDFs",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("pipeline_out"),
        help="Base output directory for staged, stripped, json, unmapped, and organizers (default: pipeline_out)",
    )
    parser.add_argument(
        "--qbo-map",
        type=Path,
        default=Path("qbosp.csv"),
        help="Path to colon-delimited qbosp.csv mapping file (default: qbosp.csv)",
    )
    parser.add_argument(
        "--include-inactive",
        action="store_true",
        help="Include Inactive_Clients* PDFs during triage",
    )
    parser.add_argument(
        "--copy-staged",
        action="store_true",
        help="Copy PDFs into staged/ instead of creating symlinks",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run all steps even if intermediate or organizer files already exist",
    )
    parser.add_argument(
        "--triage-only",
        action="store_true",
        help="Only run triage_returns.py and isolate unmapped PDFs without calling Gemini",
    )
    args = parser.parse_args()

    orchestrate_pipeline(
        pdf_root=args.pdf_root,
        out_dir=args.out_dir,
        qbo_map=args.qbo_map,
        include_inactive=args.include_inactive,
        copy_staged=args.copy_staged,
        force=args.force,
        triage_only=args.triage_only,
    )
