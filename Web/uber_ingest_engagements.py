#!/usr/bin/env python3
"""
Standalone Signed-Engagement Intake Importer for Tax Workpaper Portal.
Can be run on demand from CLI or scheduled via cron.

Workflow:
  1. Parses `$DOCUMENT_ROOT/cgi/services_template.md` (or `--services-template`) to
     derive tax-return preparation service IDs and deterministic add-on checklist slots
     from a single source of truth.
  2. Scans `$DOCUMENT_ROOT/engagements/*.json` (ignoring `*_meta.json`).
  3. Filters for signed engagements (`adobe_completed_at` is non-null/non-empty), OR
     explicitly forced QBO IDs passed via `--qbo-id` / `--qbo-ids` regardless of signature.
  4. Validates filename (`{qbo_id}_{engagement_id}.json`), extracts all engaged
     `tax_year` values from `engagement_title` and active tax-return service titles,
     and resolves canonical `client_name` + `sp_folder` from `{DOCUMENT_ROOT}/etc/qbosp.csv`.
  5. Upserts `(qbo_id, tax_year)` into `engaged_clients` and seeds `client_workflow`.
  6. If `$DOCUMENT_ROOT/checklists/{qbo_id}.json` does not exist yet, loads the
     matching template from `$DOCUMENT_ROOT/checklist-templates/{returnId}.json`
     (`synthetic-individual.json`, `synthetic-s-corp.json`, `synthetic-c-corp.json`,
     `synthetic-partnership.json`, `synthetic-trust.json`, `synthetic-non-profit.json`),
     appends any deterministic add-on slots for matched engagement service rows
     (e.g., Sale of Property / Principal Residence, FBAR), and writes a synthetic
     checklist (`checklist_source: "synthetic"`) without ever overwriting an
     existing ProConnect checklist.
  7. Fails explicitly (exit code 1) if any processed engagement is malformed, missing
     a valid `qbosp.csv` folder mapping, missing its checklist template file, or if any
     explicitly requested `--qbo-id` has no engagement file on disk.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

from uber_core import (
    connect_db,
    get_doc_root,
    load_qbosp_mapping,
    upsert_engaged_client,
    utc_now_iso,
)

ENGAGEMENT_FILENAME_RE = re.compile(r"^(\d+)_([A-Za-z0-9_-]+)\.json$")
TAX_YEAR_RE = re.compile(r"\b(20\d{2})\b")
SERVICE_HEADING_RE = re.compile(r"^##\s+(.+)$")
SERVICE_ID_RE = re.compile(r"^\s*-\s*ID:\s*([A-Za-z0-9_-]+)\s*$")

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

PROPERTY_SALE_ADDON_SLOT = {
    "sourceDocumentType": "other",
    "text": (
        "Please upload the Closing Disclosure / Settlement Statement (HUD-1), "
        "Form 1099-S, original purchase closing statement, and records of capital "
        "improvements for the property sold."
    ),
}

FBAR_ADDON_SLOT = {
    "sourceDocumentType": "other",
    "text": (
        "Please upload year-end statements and maximum account balance records for "
        "all foreign bank, investment, or financial accounts (FinCEN Form 114 / FBAR)."
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import signed engagements (and optional forced QBO IDs) into uber_state.db."
    )
    parser.add_argument(
        "--engagements-dir",
        type=Path,
        default=None,
        help="Override path to engagements directory (defaults to $DOCUMENT_ROOT/engagements).",
    )
    parser.add_argument(
        "--services-template",
        type=Path,
        default=None,
        help="Override path to services_template.md (defaults to $DOCUMENT_ROOT/cgi/services_template.md).",
    )
    parser.add_argument(
        "--qbo-id",
        "--qbo-ids",
        dest="qbo_ids",
        action="append",
        default=[],
        help=(
            "Explicit QBO ID(s) to ingest regardless of signature status "
            "(repeatable or comma-separated, e.g., --qbo-id 1036 --qbo-ids 1105,1111)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate engagements, services_template.md, and qbosp.csv without writing.",
    )
    return parser.parse_args()


def normalize_forced_qbo_ids(raw_values: List[str]) -> Set[str]:
    forced: Set[str] = set()
    for raw in raw_values or []:
        for token in str(raw).split(","):
            cleaned = token.strip()
            if not cleaned:
                continue
            if not cleaned.isdigit():
                raise ValueError(f"Invalid QBO ID {cleaned!r}: must be numeric.")
            forced.add(cleaned)
    return forced


def load_service_catalog(services_template_path: Path) -> Tuple[Dict[str, str], Set[str], Dict[str, dict]]:
    """
    Parses `services_template.md` (`## <Heading>` + `- ID: <id>`) into:
      - `id_to_heading`: {service_id: heading}
      - `return_prep_ids`: set of tax-return preparation service IDs (excluding Gift Tax Return)
      - `addon_slots_by_id`: {service_id: {"sourceDocumentType": ..., "text": ...}}
    """
    if not services_template_path.is_file():
        raise FileNotFoundError(f"Services template not found: '{services_template_path}'")

    id_to_heading: Dict[str, str] = {}
    return_prep_ids: Set[str] = set()
    addon_slots_by_id: Dict[str, dict] = {}

    current_heading = ""
    for raw_line in services_template_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        h_match = SERVICE_HEADING_RE.match(line)
        if h_match:
            current_heading = h_match.group(1).strip()
            continue

        id_match = SERVICE_ID_RE.match(line)
        if id_match and current_heading:
            service_id = id_match.group(1).strip()
            heading_lower = current_heading.lower()
            id_to_heading[service_id] = current_heading

            if ("tax return" in heading_lower or "tax returns" in heading_lower) and "gift" not in heading_lower:
                return_prep_ids.add(service_id)

            if "sale of principal residence" in heading_lower or "sale of property" in heading_lower:
                addon_slots_by_id[service_id] = dict(PROPERTY_SALE_ADDON_SLOT)
            elif "fbar" in heading_lower:
                addon_slots_by_id[service_id] = dict(FBAR_ADDON_SLOT)

    if not id_to_heading:
        raise ValueError(f"No service entries parsed from '{services_template_path}'.")

    return id_to_heading, return_prep_ids, addon_slots_by_id


def extract_engaged_tax_years(
    engagement_title: str,
    rows: list,
    return_prep_ids: Set[str],
    id_to_heading: Dict[str, str],
    filename: str,
) -> List[str]:
    """
    Extracts all engaged 4-digit tax years from `engagement_title` and the canonical
    titles of active tax-return preparation service rows (matching `return_prep_ids`).
    """
    years: Set[str] = set()

    title_match = TAX_YEAR_RE.search(engagement_title or "")
    if title_match:
        years.add(title_match.group(1))

    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("item_id") or "").strip()
            if item_id not in return_prep_ids:
                continue
            row_title_text = " ".join(
                str(part)
                for part in (
                    row.get("name"),
                    row.get("title"),
                    id_to_heading.get(item_id, ""),
                )
                if part
            )
            for yr in TAX_YEAR_RE.findall(row_title_text):
                years.add(yr)

    if not years:
        raise ValueError(
            f"Could not extract any 4-digit tax year from engagement_title "
            f"{engagement_title!r} or tax-return rows in '{filename}'."
        )

    return sorted(years)


def resolve_entity_type(raw_entity_type: str, filename: str) -> str:
    """
    Validates and normalizes explicit `entity_type` from the engagement JSON.
    Fails fast if `entity_type` is missing or unrecognized.
    """
    cleaned = re.sub(r"[\s-]+", "_", (raw_entity_type or "").strip().lower())
    if cleaned not in CANONICAL_ENTITY_MAP:
        raise ValueError(
            f"Missing or unrecognized entity_type {raw_entity_type!r} in '{filename}'. "
            f"Expected one of {sorted(CANONICAL_ENTITY_MAP)}."
        )
    return CANONICAL_ENTITY_MAP[cleaned]


def load_template_checklist_data(doc_root: Path, entity_type: str) -> dict:
    """
    Loads `$DOCUMENT_ROOT/checklist-templates/{template_filename}`.
    Fails explicitly if the template file is missing or malformed.
    """
    template_filename = ENTITY_TEMPLATE_MAP[entity_type]
    template_path = doc_root / "checklist-templates" / template_filename

    if not template_path.is_file():
        raise FileNotFoundError(
            f"Synthetic checklist template not found at '{template_path}' "
            f"(entity_type='{entity_type}')."
        )

    raw = json.loads(template_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("checklist"), dict):
        raise ValueError(
            f"Synthetic checklist template '{template_path}' must be a JSON object "
            f"containing a 'checklist' object."
        )
    return raw


def build_service_addon_slots(rows: list, addon_slots_by_id: Dict[str, dict]) -> List[dict]:
    """
    Returns deduplicated deterministic add-on checklist slots triggered by
    matching `item_id` entries in the engagement's `rows`.
    """
    addons: List[dict] = []
    seen_texts: Set[str] = set()
    if not isinstance(rows, list):
        return addons

    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("item_id") or "").strip()
        slot_def = addon_slots_by_id.get(item_id)
        if not slot_def:
            continue
        text = str(slot_def.get("text") or "").strip()
        if text and text not in seen_texts:
            seen_texts.add(text)
            addons.append(
                {
                    "sourceDocumentType": str(slot_def.get("sourceDocumentType") or "other").strip(),
                    "text": text,
                }
            )
    return addons


def ensure_synthetic_checklist(
    doc_root: Path,
    qbo_id: str,
    tax_year: str,
    client_name: str,
    entity_type: str,
    rows: list,
    addon_slots_by_id: Dict[str, dict],
    dry_run: bool = False,
) -> bool:
    """
    Creates `$DOCUMENT_ROOT/checklists/{qbo_id}.json` with `checklist_source: "synthetic"`
    only when no checklist file currently exists for `qbo_id`. Never overwrites an
    existing ProConnect or previously generated checklist.
    Returns True if a new synthetic checklist was created.
    """
    checklists_dir = doc_root / "checklists"
    checklist_path = checklists_dir / f"{qbo_id}.json"
    if checklist_path.exists():
        return False

    template_data = load_template_checklist_data(doc_root, entity_type)

    raw_docs = template_data["checklist"].get("sourceDocuments")
    if not isinstance(raw_docs, list):
        raise ValueError(
            f"Synthetic checklist template for entity_type='{entity_type}' is missing 'sourceDocuments'."
        )

    normalized_docs = [
        {
            "sourceDocumentType": str(item.get("sourceDocumentType") or "other").strip(),
            "text": str(item.get("text") or "").strip(),
        }
        for item in raw_docs
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ]

    existing_texts = {doc["text"] for doc in normalized_docs}
    for addon in build_service_addon_slots(rows, addon_slots_by_id):
        if addon["text"] not in existing_texts:
            normalized_docs.append(addon)
            existing_texts.add(addon["text"])

    if not normalized_docs:
        raise ValueError(
            f"Synthetic checklist template for entity_type='{entity_type}' yielded 0 valid items."
        )

    payload = {
        "qbo_id": qbo_id,
        "client_name": client_name,
        "returnId": str(template_data.get("returnId") or ENTITY_TEMPLATE_MAP[entity_type].removesuffix(".json")),
        "return_name": f"{tax_year} {entity_type.upper()} Return",
        "checklist_source": "synthetic",
        "entity_type": entity_type,
        "generated_at": utc_now_iso(),
        "checklist": {
            "sourceDocuments": normalized_docs,
        },
    }

    if not dry_run:
        checklists_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = checklist_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(checklist_path)

    return True


def main() -> int:
    args = parse_args()

    try:
        forced_qbo_ids = normalize_forced_qbo_ids(args.qbo_ids)
        doc_root = get_doc_root()
        engagements_dir = args.engagements_dir or (doc_root / "engagements")
        if not engagements_dir.is_dir():
            raise FileNotFoundError(f"Engagements directory not found: '{engagements_dir}'")
        services_template_path = args.services_template or (doc_root / "cgi" / "services_template.md")
        id_to_heading, return_prep_ids, addon_slots_by_id = load_service_catalog(services_template_path)
        qbosp_map = load_qbosp_mapping(doc_root)
    except Exception as exc:
        print(f"[ERROR] Startup validation failed: {exc}", file=sys.stderr)
        return 1

    json_files = sorted(
        p for p in engagements_dir.glob("*.json") if not p.name.endswith("_meta.json")
    )

    scanned_count = 0
    signed_count = 0
    forced_matched_ids: Set[str] = set()
    validated_records: List[Tuple[str, List[str], str, str, str, str, str, list]] = []
    errors: List[str] = []

    for filepath in json_files:
        scanned_count += 1
        try:
            fn_match = ENGAGEMENT_FILENAME_RE.match(filepath.name)
            fn_qbo_id = fn_match.group(1) if fn_match else ""
            is_forced_file = bool(fn_qbo_id and fn_qbo_id in forced_qbo_ids)

            raw_text = filepath.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                raise ValueError("JSON root must be an object.")

            json_qbo_id = str(data.get("qbo_id") or fn_qbo_id).strip()
            is_forced = is_forced_file or (json_qbo_id in forced_qbo_ids)

            adobe_completed_at = str(data.get("adobe_completed_at") or "").strip()
            if not adobe_completed_at and not is_forced:
                # Unsigned / pending engagement — ignore cleanly unless explicitly forced via CLI
                continue

            if not fn_match:
                raise ValueError(
                    f"Engagement filename '{filepath.name}' does not match "
                    f"'{{qbo_id}}_{{engagement_id}}.json'."
                )
            qbo_id, fn_engagement_id = fn_match.group(1), fn_match.group(2)

            if adobe_completed_at:
                signed_count += 1
            if qbo_id in forced_qbo_ids:
                forced_matched_ids.add(qbo_id)

            effective_completed_at = adobe_completed_at or "manual_cli_override"
            engagement_id = str(data.get("engagement_id") or fn_engagement_id).strip()

            engagement_title = str(data.get("engagement_title") or "").strip()
            rows = data.get("rows") if isinstance(data.get("rows"), list) else []
            tax_years = extract_engaged_tax_years(
                engagement_title=engagement_title,
                rows=rows,
                return_prep_ids=return_prep_ids,
                id_to_heading=id_to_heading,
                filename=filepath.name,
            )

            qbosp_entry = qbosp_map.get(qbo_id)
            if not qbosp_entry:
                raise KeyError(
                    f"Engagement '{filepath.name}' (QBO #{qbo_id}, {', '.join(tax_years)}) "
                    f"has no active mapping in qbosp.csv."
                )

            client_name = qbosp_entry["qbo_name"]
            sp_folder = qbosp_entry["matched_sp_folder"]
            entity_type = resolve_entity_type(
                raw_entity_type=str(data.get("entity_type") or ""),
                filename=filepath.name,
            )

            validated_records.append(
                (
                    qbo_id,
                    tax_years,
                    client_name,
                    sp_folder,
                    engagement_id,
                    effective_completed_at,
                    entity_type,
                    rows,
                )
            )
        except Exception as exc:
            errors.append(f"{filepath.name}: {exc}")

    missing_forced = sorted(forced_qbo_ids - forced_matched_ids)
    for missing_id in missing_forced:
        errors.append(
            f"Forced QBO #{missing_id}: no matching '{{qbo_id}}_{{engagement_id}}.json' "
            f"file found in '{engagements_dir}'."
        )

    inserted_count = 0
    updated_count = 0
    synthetic_created_count = 0
    dry_run_seeded_qbo_ids: Set[str] = set()

    if validated_records:
        if args.dry_run:
            for (
                qbo_id,
                tax_years,
                client_name,
                _sp_folder,
                _engagement_id,
                _effective_completed_at,
                entity_type,
                rows,
            ) in validated_records:
                if qbo_id not in dry_run_seeded_qbo_ids and ensure_synthetic_checklist(
                    doc_root=doc_root,
                    qbo_id=qbo_id,
                    tax_year=max(tax_years),
                    client_name=client_name,
                    entity_type=entity_type,
                    rows=rows,
                    addon_slots_by_id=addon_slots_by_id,
                    dry_run=True,
                ):
                    dry_run_seeded_qbo_ids.add(qbo_id)
                    synthetic_created_count += 1
        else:
            conn = connect_db()
            try:
                with conn:
                    for (
                        qbo_id,
                        tax_years,
                        client_name,
                        sp_folder,
                        engagement_id,
                        effective_completed_at,
                        entity_type,
                        rows,
                    ) in validated_records:
                        for tax_year in tax_years:
                            is_new = upsert_engaged_client(
                                conn=conn,
                                qbo_id=qbo_id,
                                tax_year=tax_year,
                                client_name=client_name,
                                sp_folder=sp_folder,
                                source_engagement_id=engagement_id,
                                adobe_completed_at=effective_completed_at,
                            )
                            if is_new:
                                inserted_count += 1
                            else:
                                updated_count += 1

                        if ensure_synthetic_checklist(
                            doc_root=doc_root,
                            qbo_id=qbo_id,
                            tax_year=max(tax_years),
                            client_name=client_name,
                            entity_type=entity_type,
                            rows=rows,
                            addon_slots_by_id=addon_slots_by_id,
                            dry_run=False,
                        ):
                            synthetic_created_count += 1
            finally:
                conn.close()

    mode_prefix = "[DRY RUN] " if args.dry_run else ""
    forced_summary = f", forced_matched={len(forced_matched_ids)}/{len(forced_qbo_ids)}" if forced_qbo_ids else ""
    print(
        f"{mode_prefix}Engagement scan complete: "
        f"scanned={scanned_count}, signed={signed_count}{forced_summary}, "
        f"inserted={inserted_count}, updated={updated_count}, "
        f"synthetic_checklists={synthetic_created_count}, errors={len(errors)}"
    )

    if errors:
        for err in errors:
            print(f"[ERROR] {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
