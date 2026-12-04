#!/usr/bin/env python3
"""
Standalone Signed-Engagement Intake Importer for Tax Workpaper Portal.
Can be run on demand from CLI or scheduled via cron.

Workflow:
  1. Scans `$DOCUMENT_ROOT/engagements/*.json` (ignoring `*_meta.json`).
  2. Filters for signed engagements (`adobe_completed_at` is non-null/non-empty).
  3. Validates filename (`{qbo_id}_{engagement_id}.json`), extracts `tax_year`
     from `engagement_title`, and resolves canonical `client_name` + `sp_folder`
     from `{DOCUMENT_ROOT}/etc/qbosp.csv`.
  4. Upserts `(qbo_id, tax_year)` into `engaged_clients` and seeds `client_workflow`.
  5. Fails explicitly (exit code 1) if any signed engagement is malformed or missing
     a valid `qbosp.csv` folder mapping.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import List, Tuple

from uber_core import (
    connect_db,
    get_doc_root,
    load_qbosp_mapping,
    upsert_engaged_client,
)

ENGAGEMENT_FILENAME_RE = re.compile(r"^(\d+)_([A-Za-z0-9_-]+)\.json$")
TAX_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import signed engagements from $DOCUMENT_ROOT/engagements into uber_state.db."
    )
    parser.add_argument(
        "--engagements-dir",
        type=Path,
        default=None,
        help="Override path to engagements directory (defaults to $DOCUMENT_ROOT/engagements).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate signed engagements and qbosp.csv mappings without writing to SQLite.",
    )
    return parser.parse_args()


def extract_tax_year(engagement_title: str, filename: str) -> str:
    match = TAX_YEAR_RE.search(engagement_title or "")
    if not match:
        raise ValueError(
            f"Could not extract 4-digit tax year from engagement_title "
            f"{engagement_title!r} in '{filename}'."
        )
    return match.group(1)


def main() -> int:
    args = parse_args()

    try:
        doc_root = get_doc_root()
        engagements_dir = args.engagements_dir or (doc_root / "engagements")
        if not engagements_dir.is_dir():
            raise FileNotFoundError(f"Engagements directory not found: '{engagements_dir}'")
        qbosp_map = load_qbosp_mapping(doc_root)
    except Exception as exc:
        print(f"[ERROR] Startup validation failed: {exc}", file=sys.stderr)
        return 1

    json_files = sorted(
        p for p in engagements_dir.glob("*.json") if not p.name.endswith("_meta.json")
    )

    scanned_count = 0
    signed_count = 0
    validated_records: List[Tuple[str, str, str, str, str, str]] = []
    errors: List[str] = []

    for filepath in json_files:
        scanned_count += 1
        try:
            raw_text = filepath.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                raise ValueError("JSON root must be an object.")

            adobe_completed_at = str(data.get("adobe_completed_at") or "").strip()
            if not adobe_completed_at:
                # Unsigned / pending engagement — ignore cleanly
                continue

            signed_count += 1

            fn_match = ENGAGEMENT_FILENAME_RE.match(filepath.name)
            if not fn_match:
                raise ValueError(
                    f"Signed engagement filename '{filepath.name}' does not match "
                    f"'{{qbo_id}}_{{engagement_id}}.json'."
                )
            qbo_id, fn_engagement_id = fn_match.group(1), fn_match.group(2)
            engagement_id = str(data.get("engagement_id") or fn_engagement_id).strip()

            engagement_title = str(data.get("engagement_title") or "").strip()
            tax_year = extract_tax_year(engagement_title, filepath.name)

            qbosp_entry = qbosp_map.get(qbo_id)
            if not qbosp_entry:
                raise KeyError(
                    f"Signed engagement '{filepath.name}' (QBO #{qbo_id}, {tax_year}) "
                    f"has no active mapping in qbosp.csv."
                )

            client_name = qbosp_entry["qbo_name"]
            sp_folder = qbosp_entry["matched_sp_folder"]

            validated_records.append(
                (
                    qbo_id,
                    tax_year,
                    client_name,
                    sp_folder,
                    engagement_id,
                    adobe_completed_at,
                )
            )
        except Exception as exc:
            errors.append(f"{filepath.name}: {exc}")

    inserted_count = 0
    updated_count = 0

    if not args.dry_run and validated_records:
        conn = connect_db()
        try:
            with conn:
                for (
                    qbo_id,
                    tax_year,
                    client_name,
                    sp_folder,
                    engagement_id,
                    adobe_completed_at,
                ) in validated_records:
                    is_new = upsert_engaged_client(
                        conn=conn,
                        qbo_id=qbo_id,
                        tax_year=tax_year,
                        client_name=client_name,
                        sp_folder=sp_folder,
                        source_engagement_id=engagement_id,
                        adobe_completed_at=adobe_completed_at,
                    )
                    if is_new:
                        inserted_count += 1
                    else:
                        updated_count += 1
        finally:
            conn.close()

    mode_prefix = "[DRY RUN] " if args.dry_run else ""
    print(
        f"{mode_prefix}Engagement scan complete: "
        f"scanned={scanned_count}, signed={signed_count}, "
        f"inserted={inserted_count}, updated={updated_count}, errors={len(errors)}"
    )

    if errors:
        for err in errors:
            print(f"[ERROR] {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())