#!/usr/bin/env python3
"""
Upload generated .xlsx and .html tax organizers from pipeline_out/organizers
to each client's folder on SharePoint (Company site) using the m365 CLI.
Names uploaded files as ScheduleCE-<ClientPrefix>.<ext>, matching intake_provision.sh.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Set, Tuple


DEFAULT_SITE_URL = "https://tarrantadvisors.sharepoint.com/sites/Company"


def load_qbosp_map(qbosp_path: Path) -> Dict[str, str]:
    """
    Reads colon-delimited qbosp.csv:
      qbo_id:company_folder_name:shared_folder_name:...
    Returns {qbo_id: company_folder_name}.
    """
    mapping: Dict[str, str] = {}
    if not qbosp_path.is_file():
        return mapping

    with qbosp_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or ":" not in line:
                continue
            parts = line.split(":")
            if len(parts) >= 2 and parts[0].strip() and parts[1].strip():
                mapping[parts[0].strip()] = parts[1].strip()
    return mapping


def make_client_prefix(client_name: str) -> str:
    """Matches the CLEAN_LOG_PREFIX logic in intake_provision.sh."""
    clean_name = client_name.rstrip(" .")
    words = clean_name.split(" ")[:3]
    combined = "".join(words)
    clean_prefix = re.sub(r"[^a-zA-Z0-9]", "", combined)
    return clean_prefix or "Client"


def upload_file(
    web_url: str,
    folder_rel_path: str,
    local_path: Path,
    file_name: str,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    cmd = [
        "m365", "spo", "file", "add",
        "--webUrl", web_url,
        "--folder", folder_rel_path,
        "--path", str(local_path),
        "--fileName", file_name,
        "--overwrite", "true",
        "--output", "none",
    ]
    if dry_run:
        return True, f"[DRY-RUN] {' '.join(cmd)}"

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return False, err
    return True, "OK"


def main():
    parser = argparse.ArgumentParser(
        description="Upload pipeline organizers (.xlsx and .html) to SharePoint Company site."
    )
    parser.add_argument(
        "--summary",
        type=Path,
        default=Path("pipeline_out/pipeline_summary.json"),
        help="Path to pipeline_summary.json (default: pipeline_out/pipeline_summary.json)",
    )
    parser.add_argument(
        "--qbo-map",
        type=Path,
        default=Path("qbosp.csv"),
        help="Path to qbosp.csv for authoritative SharePoint folder names (default: qbosp.csv)",
    )
    parser.add_argument(
        "--web-url",
        default=DEFAULT_SITE_URL,
        help=f"SharePoint site URL (default: {DEFAULT_SITE_URL})",
    )
    parser.add_argument(
        "--subfolder",
        default="2026/BU Detail",
        help="Subfolder inside the client's folder (default: '2026/BU Detail')",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of clients (pairs of .xlsx/.html) to process (default: all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print m365 commands without actually uploading files",
    )
    args = parser.parse_args()

    if not args.summary.is_file():
        sys.stderr.write(f"Error: Summary file not found: {args.summary}\n")
        sys.exit(1)

    summary = json.loads(args.summary.read_text(encoding="utf-8"))
    qbosp_map = load_qbosp_map(args.qbo_map)
    if not qbosp_map:
        print(f"Warning: No entries loaded from {args.qbo_map}; falling back to qbo_name from summary.")

    processed = summary.get("processed_returns", [])
    eligible = [
        r for r in processed
        if r.get("status") in ("succeeded", "skipped_existing")
        and r.get("xlsx") and r.get("html")
    ]

    if not eligible:
        print("No succeeded/skipped_existing organizers found in summary.")
        sys.exit(0)

    if args.limit is not None:
        if args.limit <= 0:
            print(f"Limit is {args.limit}; nothing to process.")
            sys.exit(0)
        eligible = eligible[:args.limit]
        print(f"Limiting run to the first {len(eligible)} client(s).")

    uploaded = 0
    failed = 0
    skipped = 0
    seen_targets: Set[str] = set()

    for item in eligible:
        qbo_id = str(item.get("qbo_id", "")).strip()
        folder_name = qbosp_map.get(qbo_id) or str(item.get("qbo_name", "")).strip()

        if not folder_name:
            print(f"[SKIP] Missing folder name for qbo_id={qbo_id} ({item.get('staged_pdf')})")
            skipped += 1
            continue

        client_prefix = make_client_prefix(folder_name)
        target_folder = f"Shared Documents/{folder_name}"
        if args.subfolder.strip("/"):
            target_folder = f"{target_folder}/{args.subfolder.strip('/')}"

        for key in ("xlsx", "html"):
            local_path = Path(item[key])
            if not local_path.is_file():
                print(f"[SKIP] Missing local file: {local_path}")
                skipped += 1
                continue

            remote_name = f"ScheduleCE-{client_prefix}{local_path.suffix}"
            target_key = f"{target_folder}/{remote_name}"
            if target_key in seen_targets:
                print(f"[WARN] Duplicate target in this run (will overwrite): {target_key}")
            seen_targets.add(target_key)

            ok, msg = upload_file(
                web_url=args.web_url,
                folder_rel_path=target_folder,
                local_path=local_path,
                file_name=remote_name,
                dry_run=args.dry_run,
            )
            if ok:
                uploaded += 1
                print(f"[OK] {local_path.name} -> {target_key}")
            else:
                failed += 1
                sys.stderr.write(f"[ERR] {local_path.name} -> {target_key}: {msg}\n")

    print(f"\nDone. Uploaded: {uploaded} | Skipped: {skipped} | Failed: {failed}")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
