#!/usr/bin/env python3
"""
uber_db.py - CLI inspect, diagnostic, & patch utility for uber_state.db.

Inspection Subcommands:
  summary                                     High-level table counts, readiness breakdown, and workflow queue
  schema [table]                              Print live SQLite DDL (tables & indexes) from sqlite_master
  check                                       Run PRAGMA integrity_check and foreign_key_check
  list [--readiness <status>]                 List all engaged clients for the target tax year
  diff-readiness                              Show clients where human readiness differs from AI seed/tier
  show <qbo_id> [--json]                      Inspect full state (engaged, workflow, recon, files, annotations, recipes, aliases)
  recon <qbo_id> [--class <code>] [--hide-k] [--nuggets]
                                              Pretty-print checklist & extra uploads reconciliation with A-K doc_class
  taxonomy <qbo_id>                           Summarize A-K doc_class distribution, flags, and slot status
  files <qbo_id> [--filter <str>] [--json]    Inspect cached file_extractions for a client
  annotations <qbo_id>                        Inspect preparer_annotations for a client
  recipes <qbo_id> [--json]                   Inspect declarative bu_recipes for a client

Patch & Maintenance Subcommands:
  init [--reset]                              Create uber_state.db and initialize schema (optional --reset wipes existing)
  add-client <qbo_id> [<qbo_id> ...]          Manually enroll one or more engaged clients (defaults to Incomplete)
  set-readiness <qbo_id> <status>             Set collapsed client_workflow readiness (Incomplete, Ready_For_Prep, In_Progress, Done)
  queue-refresh <qbo_id> [<qbo_id> ...]         Flag client_workflow.refresh_pending = 1 for immediate daemon pickup
  set-pa-flag <qbo_id> <0|1>                  Set or clear client_workflow.pa_event_pending
  clear-error [<qbo_id> | --all]              Clear client_workflow.last_error without resetting cache
  set-annotation <qbo_id> <item_key>          Create or update a preparer_annotations row (including optional --doc-class)
  clear-annotation <qbo_id> <key>             Delete a preparer_annotations row (or --all for client)
  clear-recipe <qbo_id> [<key> <rel_path>]    Delete a bu_recipes row (or --all for client)
  reset-client <qbo_id> [<qbo_id> ...]          Purge cached extractions & reconciliation, reset to Incomplete + refresh
  delete-client <qbo_id> --yes                Cascade-delete client from engaged_clients and all child tables
  vacuum                                      Checkpoint WAL and run VACUUM on uber_state.db
  sql "<query>"                               Execute an ad-hoc read/write SQL statement (commits if write)
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import uber_config  # noqa: F401  # Ensures .env is loaded before resolving DB/year
import uber_core
from uber_core import (
    VALID_TA_DISPOSITIONS,
    connect_db,
    ensure_workflow_row,
    get_engaged_client,
    is_valid_item_key,
    load_qbosp_mapping,
    recompute_effective_reconciliation_stats,
    upsert_engaged_client,
    utc_now_iso,
)

DOC_CLASS_ORDER: Tuple[str, ...] = (
    "A",
    "AA",
    "B",
    "C",
    "D",
    "E",
    "F",
    "G",
    "H",
    "I",
    "K",
)

DOC_CLASS_LABELS: Dict[str, str] = {
    "A": "Tax Organizer / Questionnaire",
    "AA": "W-2",
    "B": "1099-INT",
    "C": "1099-DIV",
    "D": "1099-R, Pension & IRA",
    "E": "SSA / Alimony / Misc Income",
    "F": "Schedule C & 1099-NEC",
    "G": "Schedule D & 1099-B",
    "H": "Schedule E & K-1",
    "I": "Schedule A / Itemized",
    "K": "Other / Exclude",
}

VALID_DOC_CLASSES = getattr(uber_core, "VALID_DOC_CLASSES", set(DOC_CLASS_ORDER))
VALID_READINESS_STATUSES = getattr(
    uber_core,
    "VALID_READINESS_STATUSES",
    {"Incomplete", "Ready_For_Prep", "In_Progress", "Done"},
)


def die(msg: str, code: int = 1) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr)
    sys.exit(code)


def resolve_db_path(explicit: Optional[str], must_exist: bool = True) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if must_exist and not p.is_file():
            die(f"--db file does not exist: {p}")
        return p

    env_db = os.environ.get("UBER_DB_PATH", "").strip()
    if env_db:
        p = Path(env_db).expanduser().resolve()
        if must_exist and not p.is_file():
            die(f"UBER_DB_PATH does not exist: {p}")
        return p

    doc_root = os.environ.get("DOCUMENT_ROOT", "").strip()
    if doc_root:
        p = Path(doc_root).expanduser().resolve() / "etc" / "uber_state.db"
        if must_exist and not p.is_file():
            die(f"Database not found at $DOCUMENT_ROOT/etc/uber_state.db: {p}")
        return p

    die("Cannot resolve database path. Pass --db, or set UBER_DB_PATH or DOCUMENT_ROOT.")
    return Path()


def resolve_tax_year(explicit: Optional[str]) -> str:
    raw = (explicit or os.environ.get("DEFAULT_TAX_YEAR") or "").strip()
    if not raw:
        die("Cannot resolve tax year. Pass --year, or set DEFAULT_TAX_YEAR.")
    if not re.fullmatch(r"20\d{2}", raw):
        die(f"Invalid tax year '{raw}'. Expected 4-digit year (e.g., 2026).")
    return raw


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
    return {r["name"] for r in rows}


def require_engaged(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> sqlite3.Row:
    row = get_engaged_client(conn, qbo_id, tax_year)
    if not row:
        die(f"Client ({qbo_id}, {tax_year}) not found in engaged_clients.")
    return row


def _pretty_json(raw_text: str, indent: int = 2) -> str:
    try:
        return json.dumps(json.loads(raw_text), indent=indent)
    except Exception:
        return raw_text


def _load_recon_payload(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> Tuple[Optional[sqlite3.Row], Optional[dict]]:
    rec = conn.execute(
        """
        SELECT state_hash, readiness_tier, blocker_count, matched_count, partial_count,
               missing_count, total_slots, extra_uploads_count, completion_pct,
               reconciliation_json, last_client_upload_at, last_openai_scan_at, updated_at
        FROM client_reconciliations
        WHERE qbo_id = ? AND tax_year = ?;
        """,
        (qbo_id, tax_year),
    ).fetchone()
    if not rec:
        return None, None
    try:
        data = json.loads(rec["reconciliation_json"])
    except Exception as exc:
        die(f"Corrupt reconciliation_json for ({qbo_id}, {tax_year}): {exc}")
        return rec, None
    return rec, data


def _doc_class_sort_key(code: str) -> Tuple[int, str]:
    c = (code or "").strip().upper()
    if c in DOC_CLASS_ORDER:
        return (DOC_CLASS_ORDER.index(c), c)
    return (len(DOC_CLASS_ORDER), c or "?")


def _ai_tier_to_seed_status(tier: Optional[str]) -> str:
    t = (tier or "").strip()
    if t in ("Ready", "Prep_Startable"):
        return "Ready_For_Prep"
    return "Incomplete"


# =============================================================================
# INSPECTION SUBCOMMANDS
# =============================================================================
def cmd_schema(conn: sqlite3.Connection, table: Optional[str]) -> None:
    if table:
        rows = conn.execute(
            """
            SELECT type, name, sql
            FROM sqlite_master
            WHERE sql IS NOT NULL
              AND (name = ? OR tbl_name = ?)
            ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name ASC;
            """,
            (table, table),
        ).fetchall()
        if not rows:
            die(f"No table or object named '{table}' found in sqlite_master.")
    else:
        rows = conn.execute(
            """
            SELECT type, name, sql
            FROM sqlite_master
            WHERE sql IS NOT NULL
              AND name NOT LIKE 'sqlite_%'
            ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name ASC;
            """
        ).fetchall()

    for idx, r in enumerate(rows):
        if idx > 0:
            print()
        print(f"{r['sql'].rstrip()};")


def cmd_check(conn: sqlite3.Connection, db_path: Path) -> None:
    print(f"Checking database: {db_path}")
    ic = conn.execute("PRAGMA integrity_check;").fetchall()
    ic_vals = [r[0] for r in ic]
    print(f"  integrity_check    : {', '.join(ic_vals)}")

    fks = conn.execute("PRAGMA foreign_key_check;").fetchall()
    print(f"  foreign_key_check  : {'ok (0 violations)' if not fks else f'{len(fks)} violation(s)'}")
    for fk in fks:
        print(f"    -> {dict(fk)}")

    if ic_vals != ["ok"] or fks:
        sys.exit(1)


def cmd_summary(conn: sqlite3.Connection, db_path: Path, tax_year: str) -> None:
    print(f"Database : {db_path}")
    print(f"Tax Year : {tax_year}\n")

    tables = [
        ("engaged_clients", "WHERE tax_year = ?"),
        ("file_extractions", "WHERE tax_year = ?"),
        ("client_reconciliations", "WHERE tax_year = ?"),
        ("client_workflow", "WHERE tax_year = ?"),
        ("preparer_annotations", "WHERE tax_year = ?"),
        ("bu_recipes", "WHERE tax_year = ?"),
        ("file_aliases", "WHERE tax_year = ?"),
    ]
    print("Table Row Counts:")
    for tbl, where in tables:
        cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} {where};", (tax_year,)).fetchone()[0]
        print(f"  {tbl:<24} {cnt}")

    wf_cols = _table_columns(conn, "client_workflow")
    status_col = "readiness_status" if "readiness_status" in wf_cols else "lifecycle_stage"

    print(f"\nWorkflow Readiness Breakdown ({status_col}):")
    statuses = conn.execute(
        f"""
        SELECT COALESCE({status_col}, 'Incomplete') AS st, COUNT(*) AS cnt
        FROM client_workflow
        WHERE tax_year = ?
        GROUP BY st
        ORDER BY st;
        """,
        (tax_year,),
    ).fetchall()
    if statuses:
        for r in statuses:
            print(f"  {r['st']:<24} {r['cnt']}")
    else:
        print("  (none)")

    print("\nAI Seed / Advisory Tier Breakdown:")
    tiers = conn.execute(
        """
        SELECT readiness_tier, COUNT(*) AS cnt
        FROM client_reconciliations
        WHERE tax_year = ?
        GROUP BY readiness_tier
        ORDER BY readiness_tier;
        """,
        (tax_year,),
    ).fetchall()
    if tiers:
        for r in tiers:
            print(f"  {r['readiness_tier']:<24} {r['cnt']}")
    else:
        print("  (none)")

    queued = conn.execute(
        """
        SELECT
            SUM(CASE WHEN refresh_pending = 1 THEN 1 ELSE 0 END) AS ref_cnt,
            SUM(CASE WHEN pa_event_pending = 1 THEN 1 ELSE 0 END) AS pa_cnt,
            SUM(CASE WHEN archived_at IS NOT NULL AND archived_at != '' THEN 1 ELSE 0 END) AS arch_cnt,
            SUM(CASE WHEN last_error IS NOT NULL AND last_error != '' THEN 1 ELSE 0 END) AS err_cnt
        FROM client_workflow
        WHERE tax_year = ?;
        """,
        (tax_year,),
    ).fetchone()
    print("\nQueue, Locks & Errors:")
    print(f"  refresh_pending          {queued['ref_cnt'] or 0}")
    print(f"  pa_event_pending         {queued['pa_cnt'] or 0}")
    print(f"  archived_locked          {queued['arch_cnt'] or 0}")
    print(f"  with last_error          {queued['err_cnt'] or 0}")


def cmd_list(conn: sqlite3.Connection, tax_year: str, readiness_filter: Optional[str]) -> None:
    wf_cols = _table_columns(conn, "client_workflow")
    status_col = "readiness_status" if "readiness_status" in wf_cols else "lifecycle_stage"
    override_expr = (
        "COALESCE(w.readiness_override_by, '')"
        if "readiness_override_by" in wf_cols
        else "''"
    )

    rows = conn.execute(
        f"""
        SELECT
            e.qbo_id,
            e.client_name,
            e.source_type,
            COALESCE(w.{status_col}, 'Incomplete') AS readiness_status,
            {override_expr} AS override_by,
            COALESCE(r.readiness_tier, 'Unscanned') AS ai_tier,
            COALESCE(r.matched_count, 0) AS matched_count,
            COALESCE(r.total_slots, 0) AS total_slots,
            COALESCE(r.extra_uploads_count, 0) AS extra_uploads_count,
            (SELECT COUNT(*) FROM bu_recipes b
             WHERE b.qbo_id = e.qbo_id AND b.tax_year = e.tax_year AND b.is_included = 1) AS bu_count,
            COALESCE(w.refresh_pending, 0) AS refresh_pending,
            COALESCE(w.pa_event_pending, 0) AS pa_event_pending,
            w.archived_at,
            w.last_error
        FROM engaged_clients e
        LEFT JOIN client_workflow w
          ON e.qbo_id = w.qbo_id AND e.tax_year = w.tax_year
        LEFT JOIN client_reconciliations r
          ON e.qbo_id = r.qbo_id AND e.tax_year = r.tax_year
        WHERE e.tax_year = ?
        ORDER BY CAST(e.qbo_id AS INTEGER) ASC, e.qbo_id ASC;
        """,
        (tax_year,),
    ).fetchall()

    if readiness_filter:
        needle = readiness_filter.strip().lower()
        rows = [r for r in rows if (r["readiness_status"] or "").lower() == needle]

    if not rows:
        print(f"No engaged clients found for tax year {tax_year}.")
        return

    header = (
        f"{'QBO':<6} {'SRC':<6} {'READINESS':<15} {'AI_SEED':<14} "
        f"{'SLOTS':<8} {'EXTRAS':<6} {'BU':<4} {'FLAGS':<9} CLIENT NAME"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        slots_str = f"{r['matched_count']}/{r['total_slots']}"
        flags = []
        if r["override_by"]:
            flags.append("OVR")
        if r["archived_at"]:
            flags.append("ARCH")
        if r["refresh_pending"]:
            flags.append("REF")
        if r["pa_event_pending"]:
            flags.append("PA")
        if r["last_error"]:
            flags.append("ERR")
        flag_str = ",".join(flags) or "-"
        print(
            f"{r['qbo_id']:<6} {r['source_type']:<6} {r['readiness_status']:<15} "
            f"{r['ai_tier']:<14} {slots_str:<8} {r['extra_uploads_count']:<6} "
            f"{r['bu_count']:<4} {flag_str:<9} {r['client_name']}"
        )


def cmd_diff_readiness(conn: sqlite3.Connection, tax_year: str) -> None:
    wf_cols = _table_columns(conn, "client_workflow")
    status_col = "readiness_status" if "readiness_status" in wf_cols else "lifecycle_stage"
    override_expr = (
        "COALESCE(w.readiness_override_by, '')"
        if "readiness_override_by" in wf_cols
        else "''"
    )

    rows = conn.execute(
        f"""
        SELECT
            e.qbo_id,
            e.client_name,
            COALESCE(w.{status_col}, 'Incomplete') AS human_status,
            {override_expr} AS override_by,
            r.readiness_tier AS ai_tier,
            r.matched_count,
            r.total_slots
        FROM engaged_clients e
        INNER JOIN client_reconciliations r
          ON e.qbo_id = r.qbo_id AND e.tax_year = r.tax_year
        LEFT JOIN client_workflow w
          ON e.qbo_id = w.qbo_id AND e.tax_year = w.tax_year
        WHERE e.tax_year = ?
        ORDER BY CAST(e.qbo_id AS INTEGER) ASC, e.qbo_id ASC;
        """,
        (tax_year,),
    ).fetchall()

    diffs = []
    for r in rows:
        expected_seed = _ai_tier_to_seed_status(r["ai_tier"])
        if r["human_status"] != expected_seed or r["override_by"]:
            diffs.append((r, expected_seed))

    if not diffs:
        print(f"No readiness overrides or AI divergences for tax year {tax_year}.")
        return

    print(f"Readiness overrides / AI divergences ({len(diffs)}):")
    for r, expected_seed in diffs:
        ovr = f"by={r['override_by']}" if r["override_by"] else "seeded"
        print(
            f"  QBO {r['qbo_id']:<5} | human={r['human_status']:<14} | "
            f"ai={r['ai_tier']:<14} (seed={expected_seed:<14}) | "
            f"{r['matched_count']}/{r['total_slots']} | {ovr} | {r['client_name']}"
        )


def cmd_show(conn: sqlite3.Connection, qbo_id: str, tax_year: str, show_json: bool) -> None:
    engaged = require_engaged(conn, qbo_id, tax_year)
    wf = conn.execute(
        "SELECT * FROM client_workflow WHERE qbo_id = ? AND tax_year = ?;",
        (qbo_id, tax_year),
    ).fetchone()
    rec = conn.execute(
        "SELECT * FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?;",
        (qbo_id, tax_year),
    ).fetchone()
    files = conn.execute(
        """
        SELECT rel_path, file_size, di_pages_billed, di_cost_usd, sp_unique_id, updated_at
        FROM file_extractions
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY rel_path ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()
    ann_cols = _table_columns(conn, "preparer_annotations")
    ann_doc_sel = ", doc_class" if "doc_class" in ann_cols else ""
    annots = conn.execute(
        f"""
        SELECT item_key, ta_disposition, ta_note, bu_included, manual_checklist_num{ann_doc_sel},
               updated_by, updated_at
        FROM preparer_annotations
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY item_key ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()
    rec_cols = _table_columns(conn, "bu_recipes")
    rec_doc_sel = ", doc_class" if "doc_class" in rec_cols else ""
    recipes = conn.execute(
        f"""
        SELECT item_key, rel_path, suggested_filename, is_included, bookmark_title{rec_doc_sel},
               source_sha256, updated_by, updated_at
        FROM bu_recipes
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY item_key ASC, rel_path ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()
    aliases = conn.execute(
        """
        SELECT sp_unique_id, display_name, updated_by, updated_at
        FROM file_aliases
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY display_name ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()

    print("=== ENGAGED CLIENT ===")
    for k in engaged.keys():
        print(f"  {k:<24} {engaged[k]}")

    print("\n=== WORKFLOW ===")
    if wf:
        for k in wf.keys():
            print(f"  {k:<24} {wf[k]}")
    else:
        print("  (no client_workflow row)")

    print("\n=== RECONCILIATION ===")
    if rec:
        for k in rec.keys():
            if k == "reconciliation_json":
                continue
            print(f"  {k:<24} {rec[k]}")
        if show_json and rec["reconciliation_json"]:
            print("\n  --- reconciliation_json ---")
            print(_pretty_json(rec["reconciliation_json"], indent=2))
    else:
        print("  (not yet reconciled)")

    print(f"\n=== FILE EXTRACTIONS ({len(files)}) ===")
    for f in files:
        uid_flag = "UID:ok" if f["sp_unique_id"] else "UID:none"
        print(
            f"  {f['rel_path']}  ({f['file_size']:,}B, {f['di_pages_billed']}p, "
            f"${f['di_cost_usd']:.4f}, {uid_flag})"
        )

    print(f"\n=== PREPARER ANNOTATIONS ({len(annots)}) ===")
    for a in annots:
        num_str = f"#{a['manual_checklist_num']}" if a["manual_checklist_num"] is not None else "#-"
        doc_str = f" | doc={a['doc_class']}" if "doc_class" in a.keys() and a["doc_class"] else ""
        print(
            f"  {a['item_key']:<28} {num_str:<4} | disp={a['ta_disposition']:<8}{doc_str} | "
            f"bu={a['bu_included']} | note={a['ta_note']!r} ({a['updated_by']})"
        )

    print(f"\n=== BU RECIPES ({len(recipes)}) ===")
    for b in recipes:
        inc_flag = "INC" if b["is_included"] else "SKIP"
        sha_short = b["source_sha256"][:10] if b["source_sha256"] else "none"
        sugg_str = f", sugg={b['suggested_filename']!r}" if b["suggested_filename"] else ""
        doc_str = f", class={b['doc_class']}" if "doc_class" in b.keys() and b["doc_class"] else ""
        print(
            f"  [{inc_flag}] {b['item_key']} -> {b['rel_path']} "
            f"(title={b['bookmark_title']!r}{doc_str}{sugg_str}, sha={sha_short}..., by={b['updated_by']})"
        )

    print(f"\n=== FILE ALIASES ({len(aliases)}) ===")
    for al in aliases:
        print(
            f"  {al['sp_unique_id']} -> {al['display_name']!r} "
            f"({al['updated_by']} @ {al['updated_at']})"
        )


def cmd_taxonomy(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> None:
    engaged = require_engaged(conn, qbo_id, tax_year)
    rec, data = _load_recon_payload(conn, qbo_id, tax_year)
    if not rec or data is None:
        print(f"({qbo_id}, {tax_year}) [{engaged['client_name']}] has not been reconciled yet.")
        return

    slot_counts: Counter = Counter()
    slot_missing: Counter = Counter()
    slot_partial: Counter = Counter()
    extra_counts: Counter = Counter()
    flag_counts: Counter = Counter()

    for s in data.get("checklist_results") or []:
        code = (s.get("doc_class") or "?").strip().upper()
        slot_counts[code] += 1
        st = s.get("status") or ""
        if st == "Partial":
            slot_partial[code] += 1
        elif st != "Matched":
            slot_missing[code] += 1

    for e in data.get("extra_or_unmatched_uploads") or []:
        code = (e.get("effective_doc_class") or e.get("doc_class") or "?").strip().upper()
        extra_counts[code] += 1
        if e.get("flag"):
            flag_counts[e["flag"]] += 1

    codes = sorted(set(slot_counts) | set(extra_counts), key=_doc_class_sort_key)
    print(f"A-K Taxonomy for {engaged['client_name']} (QBO {qbo_id}, TY {tax_year}):")
    print(f"{'CLASS':<6} {'SLOTS':<7} {'PART':<6} {'OPEN':<6} {'EXTRAS':<7} DESCRIPTION")
    print("-" * 68)
    for code in codes:
        desc = DOC_CLASS_LABELS.get(code, "Unmapped")
        print(
            f"{code:<6} {slot_counts[code]:<7} {slot_partial[code]:<6} "
            f"{slot_missing[code]:<6} {extra_counts[code]:<7} {desc}"
        )
    if flag_counts:
        print("\nFlags:", ", ".join(f"{k}={v}" for k, v in sorted(flag_counts.items())))


def cmd_recon(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    class_filter: Optional[str] = None,
    hide_k: bool = False,
    show_nuggets: bool = False,
) -> None:
    engaged = require_engaged(conn, qbo_id, tax_year)
    rec, data = _load_recon_payload(conn, qbo_id, tax_year)
    if not rec or data is None:
        print(f"({qbo_id}, {tax_year}) [{engaged['client_name']}] has not been reconciled yet.")
        return

    target_class = (class_filter or "").strip().upper() or None

    print(
        f"CLIENT: {engaged['client_name']} (QBO {qbo_id}, TY {tax_year}) | "
        f"AI_TIER: {rec['readiness_tier']} | "
        f"MATCHED: {rec['matched_count']}/{rec['total_slots']} ({rec['completion_pct']}%)"
    )
    print("SUMMARY:", data.get("executive_summary") or "(none)", "\n")

    for s in data.get("checklist_results") or []:
        code = (s.get("doc_class") or "?").strip().upper()
        if target_class and code != target_class:
            continue
        if hide_k and code == "K":
            continue
        text_preview = (s.get("checklist_text") or "")[:60]
        print(
            f"[{code:<2}] ({s.get('status')}) Slot {s.get('slot_index')}: {text_preview}"
        )
        for mf in s.get("matched_files") or []:
            page_str = f"p.{mf['page']}" if mf.get("page") else "p.-"
            print(f"    -> {mf.get('rel_path')} ({page_str}) | unique_id={mf.get('sp_unique_id')}")
        if s.get("superseded_files"):
            print(f"    Superseded: {[sf.get('rel_path') for sf in s['superseded_files']]}")
        if show_nuggets and s.get("mined_nuggets"):
            print(f"    Nuggets: {s['mined_nuggets']}")

    extras = data.get("extra_or_unmatched_uploads") or []
    filtered_extras = []
    for e in extras:
        code = (e.get("effective_doc_class") or e.get("doc_class") or "?").strip().upper()
        if target_class and code != target_class:
            continue
        if hide_k and code == "K":
            continue
        filtered_extras.append((code, e))

    print(f"\nEXTRAS: {len(filtered_extras)} shown (of {len(extras)} total)")
    for code, e in filtered_extras:
        page_str = f" p.{e['page']}" if e.get("page") else ""
        flag_str = f" [{e['flag']}]" if e.get("flag") else ""
        summary_preview = (e.get("detected_summary") or "")[:70]
        print(f"  - [{code:<2}]{flag_str} {e.get('file_path')}{page_str} -> {summary_preview}")
        if show_nuggets and e.get("mined_nuggets"):
            print(f"      Nuggets: {e['mined_nuggets']}")


def cmd_files(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    pattern: Optional[str],
    show_json: bool,
) -> None:
    require_engaged(conn, qbo_id, tax_year)
    rows = conn.execute(
        """
        SELECT rel_path, extraction_version, file_size, sha256,
               sp_unique_id, di_pages_billed, di_cost_usd, artifacts_json, updated_at
        FROM file_extractions
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY rel_path ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()

    if pattern:
        needle = pattern.lower()
        rows = [r for r in rows if needle in r["rel_path"].lower()]

    print(f"Cached file_extractions for ({qbo_id}, {tax_year}): {len(rows)} file(s)")
    for r in rows:
        uid_str = r["sp_unique_id"] or "(none)"
        print(
            f"\n  {r['rel_path']}\n"
            f"    size={r['file_size']:,}B | pages={r['di_pages_billed']} | "
            f"cost=${r['di_cost_usd']:.4f} | sha256={r['sha256'][:12]}... | uid={uid_str}"
        )
        if show_json:
            print(_pretty_json(r["artifacts_json"], indent=4))


def cmd_annotations(conn: sqlite3.Connection, qbo_id: str, tax_year: str) -> None:
    require_engaged(conn, qbo_id, tax_year)
    ann_cols = _table_columns(conn, "preparer_annotations")
    doc_sel = ", doc_class" if "doc_class" in ann_cols else ""
    rows = conn.execute(
        f"""
        SELECT item_key, ta_disposition, ta_note, bu_included, manual_checklist_num{doc_sel},
               updated_by, updated_at
        FROM preparer_annotations
        WHERE qbo_id = ? AND tax_year = ?
        ORDER BY item_key ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()

    if not rows:
        print(f"No preparer_annotations found for ({qbo_id}, {tax_year}).")
        return

    print(f"Preparer annotations for ({qbo_id}, {tax_year}): {len(rows)} row(s)")
    for a in rows:
        num_str = f"#{a['manual_checklist_num']}" if a["manual_checklist_num"] is not None else "#-"
        doc_str = f" | doc={a['doc_class']}" if "doc_class" in a.keys() and a["doc_class"] else ""
        print(
            f"  {a['item_key']:<28} {num_str:<4} | disp={a['ta_disposition']:<8}{doc_str} | "
            f"bu={a['bu_included']} | note={a['ta_note']!r} "
            f"[{a['updated_by']} @ {a['updated_at']}]"
        )


def cmd_recipes(conn: sqlite3.Connection, qbo_id: str, tax_year: str, show_json: bool) -> None:
    require_engaged(conn, qbo_id, tax_year)
    rec_cols = _table_columns(conn, "bu_recipes")
    doc_sel = ", b.doc_class" if "doc_class" in rec_cols else ""
    rows = conn.execute(
        f"""
        SELECT b.item_key, b.rel_path, b.suggested_filename, b.source_sha256,
               b.source_sp_unique_id, b.is_included, b.bookmark_title{doc_sel},
               b.recipe_json, b.updated_by, b.updated_at,
               f.sha256 AS live_sha256
        FROM bu_recipes b
        LEFT JOIN file_extractions f
          ON b.qbo_id = f.qbo_id AND b.tax_year = f.tax_year AND b.rel_path = f.rel_path
        WHERE b.qbo_id = ? AND b.tax_year = ?
        ORDER BY b.item_key ASC, b.rel_path ASC;
        """,
        (qbo_id, tax_year),
    ).fetchall()

    if not rows:
        print(f"No bu_recipes found for ({qbo_id}, {tax_year}).")
        return

    print(f"BU recipes for ({qbo_id}, {tax_year}): {len(rows)} row(s)")
    for r in rows:
        inc_str = "INCLUDED" if r["is_included"] else "EXCLUDED"
        if not r["live_sha256"]:
            freshness = "MISSING_FILE"
        elif r["source_sha256"] and r["source_sha256"] != r["live_sha256"]:
            freshness = "STALE_SHA"
        else:
            freshness = "CURRENT"
        doc_str = f" | class={r['doc_class']}" if "doc_class" in r.keys() and r["doc_class"] else ""
        print(
            f"\n  [{inc_str}] [{freshness}] {r['item_key']} | {r['rel_path']}\n"
            f"    bookmark={r['bookmark_title']!r}{doc_str} | suggested={r['suggested_filename']!r} | "
            f"by={r['updated_by']} @ {r['updated_at']}"
        )
        if show_json and r["recipe_json"]:
            print(_pretty_json(r["recipe_json"], indent=4))


# =============================================================================
# PATCH & MAINTENANCE SUBCOMMANDS
# =============================================================================
def cmd_init(db_path: Path, reset: bool = False) -> None:
    if reset:
        for suffix in ("", "-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                sidecar.unlink()
    existed = db_path.is_file()
    conn = connect_db(db_path)
    conn.close()
    action = "Initialized fresh" if not existed else "Verified/updated schema on"
    print(f"[OK] {action} database: {db_path}")


def cmd_add_client(
    conn: sqlite3.Connection,
    qbo_ids: List[str],
    tax_year: str,
    name_override: Optional[str],
    folder_override: Optional[str],
) -> None:
    clean_ids: List[str] = []
    seen = set()
    for raw in qbo_ids:
        qid = raw.strip()
        if qid and qid not in seen:
            seen.add(qid)
            clean_ids.append(qid)

    if not clean_ids:
        die("At least one QBO ID is required.")
    if len(clean_ids) > 1 and (name_override or folder_override):
        die("--name and --folder overrides can only be used when adding a single QBO ID.")

    mapping = load_qbosp_mapping() if (not name_override or not folder_override) else {}
    resolved: List[Tuple[str, str, str]] = []
    for qid in clean_ids:
        client_name = (name_override or "").strip()
        sp_folder = (folder_override or "").strip()
        if not client_name or not sp_folder:
            entry = mapping.get(qid)
            if not entry:
                die(
                    f"QBO ID '{qid}' not found in qbosp.csv. "
                    f"Supply both --name and --folder to enroll manually."
                )
            client_name = client_name or entry["qbo_name"]
            sp_folder = sp_folder or entry["matched_sp_folder"]
        resolved.append((qid, client_name, sp_folder))

    wf_cols = _table_columns(conn, "client_workflow")
    has_readiness = "readiness_status" in wf_cols
    now = utc_now_iso()

    with conn:
        for qid, client_name, sp_folder in resolved:
            inserted = upsert_engaged_client(
                conn=conn,
                qbo_id=qid,
                tax_year=tax_year,
                client_name=client_name,
                sp_folder=sp_folder,
                source_type="manual",
            )
            if has_readiness:
                conn.execute(
                    """
                    UPDATE client_workflow
                    SET readiness_status = COALESCE(readiness_status, 'Incomplete'),
                        refresh_pending = 1,
                        refresh_requested_by = 'cli:add-client',
                        refresh_requested_at = ?,
                        updated_at = ?
                    WHERE qbo_id = ? AND tax_year = ?;
                    """,
                    (now, now, qid, tax_year),
                )
            else:
                conn.execute(
                    """
                    UPDATE client_workflow
                    SET refresh_pending = 1,
                        refresh_requested_by = 'cli:add-client',
                        refresh_requested_at = ?,
                        updated_at = ?
                    WHERE qbo_id = ? AND tax_year = ?;
                    """,
                    (now, now, qid, tax_year),
                )
            action = "Inserted" if inserted else "Updated"
            print(
                f"[OK] {action} manual client ({qid}, {tax_year}): "
                f"name={client_name!r}, folder={sp_folder!r} (Incomplete, refresh_pending=1)"
            )


def cmd_set_readiness(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    status: str,
    preparer: Optional[str],
    actor: str,
    clear_override: bool,
) -> None:
    if status not in VALID_READINESS_STATUSES:
        die(
            f"Invalid readiness status '{status}'. Valid values: "
            f"{', '.join(sorted(VALID_READINESS_STATUSES))}"
        )
    require_engaged(conn, qbo_id, tax_year)

    wf_cols = _table_columns(conn, "client_workflow")
    has_readiness = "readiness_status" in wf_cols
    has_override = "readiness_override_by" in wf_cols and "readiness_override_at" in wf_cols
    now = utc_now_iso()

    with conn:
        ensure_workflow_row(conn, qbo_id, tax_year)
        assignments = ["updated_at = ?"]
        params: List[object] = [now]

        if has_readiness:
            assignments.append("readiness_status = ?")
            params.append(status)
        if "lifecycle_stage" in wf_cols:
            stage_map = {
                "Incomplete": "Intake",
                "Ready_For_Prep": "Ready_For_Prep",
                "In_Progress": "In_Prep",
                "Done": "Review",
            }
            assignments.append("lifecycle_stage = ?")
            params.append(stage_map.get(status, "Intake"))
        if preparer is not None:
            assignments.append("assigned_preparer = ?")
            params.append(preparer.strip() or None)
        if has_override:
            if clear_override:
                assignments.extend(["readiness_override_by = NULL", "readiness_override_at = NULL"])
            else:
                assignments.extend(["readiness_override_by = ?", "readiness_override_at = ?"])
                params.extend([actor, now])

        params.extend([qbo_id, tax_year])
        conn.execute(
            f"UPDATE client_workflow SET {', '.join(assignments)} WHERE qbo_id = ? AND tax_year = ?;",
            params,
        )
    mode = "cleared override" if clear_override else f"override by {actor}"
    print(f"[OK] ({qbo_id}, {tax_year}) readiness -> {status} ({mode})")


def cmd_queue_refresh(conn: sqlite3.Connection, qbo_ids: List[str], tax_year: str) -> None:
    clean_ids: List[str] = []
    seen = set()
    for raw in qbo_ids:
        qid = raw.strip()
        if qid and qid not in seen:
            seen.add(qid)
            clean_ids.append(qid)

    if not clean_ids:
        die("At least one QBO ID is required.")

    for qid in clean_ids:
        require_engaged(conn, qid, tax_year)

    now = utc_now_iso()
    with conn:
        for qid in clean_ids:
            ensure_workflow_row(conn, qid, tax_year)
            conn.execute(
                """
                UPDATE client_workflow
                SET refresh_pending = 1,
                    refresh_requested_by = 'cli:queue-refresh',
                    refresh_requested_at = ?,
                    updated_at = ?
                WHERE qbo_id = ? AND tax_year = ?;
                """,
                (now, now, qid, tax_year),
            )
    print(f"[OK] Queued refresh_pending=1 for ({', '.join(clean_ids)}) in tax year {tax_year}.")


def cmd_set_pa_flag(conn: sqlite3.Connection, qbo_id: str, tax_year: str, flag_val: int) -> None:
    require_engaged(conn, qbo_id, tax_year)
    now = utc_now_iso()
    with conn:
        ensure_workflow_row(conn, qbo_id, tax_year)
        conn.execute(
            """
            UPDATE client_workflow
            SET pa_event_pending = ?,
                pa_last_event_at = CASE WHEN ? = 1 THEN ? ELSE pa_last_event_at END,
                updated_at = ?
            WHERE qbo_id = ? AND tax_year = ?;
            """,
            (flag_val, flag_val, now, now, qbo_id, tax_year),
        )
    print(f"[OK] ({qbo_id}, {tax_year}) pa_event_pending -> {flag_val}")


def cmd_clear_error(
    conn: sqlite3.Connection, qbo_id: Optional[str], tax_year: str, clear_all: bool
) -> None:
    if not clear_all and not qbo_id:
        die("Specify <qbo_id> or pass --all.")
    now = utc_now_iso()
    with conn:
        if clear_all:
            cur = conn.execute(
                """
                UPDATE client_workflow
                SET last_error = NULL, updated_at = ?
                WHERE tax_year = ? AND last_error IS NOT NULL;
                """,
                (now, tax_year),
            )
            print(f"[OK] Cleared last_error on {cur.rowcount} client(s) for tax year {tax_year}.")
        else:
            assert qbo_id is not None
            require_engaged(conn, qbo_id, tax_year)
            conn.execute(
                """
                UPDATE client_workflow
                SET last_error = NULL, updated_at = ?
                WHERE qbo_id = ? AND tax_year = ?;
                """,
                (now, qbo_id, tax_year),
            )
            print(f"[OK] Cleared last_error for ({qbo_id}, {tax_year}).")


def cmd_set_annotation(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    item_key: str,
    ta_disposition: Optional[str],
    ta_note: Optional[str],
    bu_included: Optional[int],
    manual_checklist_num: Optional[int],
    clear_checklist_num: bool,
    doc_class: Optional[str],
    clear_doc_class: bool,
    actor: str,
) -> None:
    require_engaged(conn, qbo_id, tax_year)
    if not is_valid_item_key(item_key):
        die("item_key must start with 'slot:' (e.g. 'slot:0') or 'extra:' (e.g. 'extra:2026/foo.pdf').")

    if manual_checklist_num is not None and clear_checklist_num:
        die("Cannot pass both --checklist-num and --clear-checklist-num.")
    if manual_checklist_num is not None:
        if not item_key.startswith("extra:"):
            die("--checklist-num is only supported for 'extra:' items, not 'slot:' items.")
        if manual_checklist_num <= 0:
            die("--checklist-num must be a positive integer.")

    if doc_class is not None and clear_doc_class:
        die("Cannot pass both --doc-class and --clear-doc-class.")
    clean_doc_class: Optional[str] = None
    if doc_class is not None:
        clean_doc_class = doc_class.strip().upper()
        if clean_doc_class not in VALID_DOC_CLASSES:
            die(f"Invalid --doc-class '{doc_class}'. Valid values: {', '.join(DOC_CLASS_ORDER)}.")

    clean_disp: Optional[str] = None
    if ta_disposition is not None:
        if ta_disposition in VALID_TA_DISPOSITIONS:
            clean_disp = ta_disposition
        else:
            die(
                f"Invalid --disposition '{ta_disposition}'. Valid values: "
                f"{', '.join(sorted(VALID_TA_DISPOSITIONS))}."
            )

    ann_cols = _table_columns(conn, "preparer_annotations")
    has_doc_col = "doc_class" in ann_cols

    select_cols = "ta_disposition, ta_note, bu_included, manual_checklist_num"
    if has_doc_col:
        select_cols += ", doc_class"

    existing = conn.execute(
        f"""
        SELECT {select_cols}
        FROM preparer_annotations
        WHERE qbo_id = ? AND tax_year = ? AND item_key = ?;
        """,
        (qbo_id, tax_year, item_key),
    ).fetchone()

    final_disp = (
        clean_disp
        if clean_disp is not None
        else (existing["ta_disposition"] if existing else "Review")
    )
    final_note = ta_note if ta_note is not None else (existing["ta_note"] if existing else "")
    final_bu = (
        bu_included if bu_included is not None else (int(existing["bu_included"]) if existing else 0)
    )
    if clear_checklist_num:
        final_num = None
    elif manual_checklist_num is not None:
        final_num = manual_checklist_num
    elif existing is not None:
        final_num = existing["manual_checklist_num"]
    else:
        final_num = None

    if clear_doc_class:
        final_doc: Optional[str] = None
    elif clean_doc_class is not None:
        final_doc = clean_doc_class
    elif existing is not None and has_doc_col:
        final_doc = existing["doc_class"]
    else:
        final_doc = None

    now = utc_now_iso()
    with conn:
        if has_doc_col:
            conn.execute(
                """
                INSERT INTO preparer_annotations
                    (qbo_id, tax_year, item_key, ta_disposition, ta_note, bu_included,
                     manual_checklist_num, doc_class, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year, item_key) DO UPDATE SET
                    ta_disposition = excluded.ta_disposition,
                    ta_note = excluded.ta_note,
                    bu_included = excluded.bu_included,
                    manual_checklist_num = excluded.manual_checklist_num,
                    doc_class = excluded.doc_class,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at;
                """,
                (
                    qbo_id,
                    tax_year,
                    item_key,
                    final_disp,
                    final_note,
                    final_bu,
                    final_num,
                    final_doc,
                    actor,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO preparer_annotations
                    (qbo_id, tax_year, item_key, ta_disposition, ta_note, bu_included,
                     manual_checklist_num, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(qbo_id, tax_year, item_key) DO UPDATE SET
                    ta_disposition = excluded.ta_disposition,
                    ta_note = excluded.ta_note,
                    bu_included = excluded.bu_included,
                    manual_checklist_num = excluded.manual_checklist_num,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at;
                """,
                (qbo_id, tax_year, item_key, final_disp, final_note, final_bu, final_num, actor, now),
            )
        recompute_effective_reconciliation_stats(conn, qbo_id, tax_year)
    print(
        f"[OK] Saved annotation ({qbo_id}, {tax_year}, {item_key!r}): "
        f"disp={final_disp!r}, doc_class={final_doc!r}, bu={final_bu}, num={final_num}"
    )


def cmd_clear_annotation(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    item_key: Optional[str],
    clear_all: bool,
) -> None:
    require_engaged(conn, qbo_id, tax_year)
    if not clear_all and not item_key:
        die("Specify <item_key> or pass --all.")
    with conn:
        if clear_all:
            cur = conn.execute(
                "DELETE FROM preparer_annotations WHERE qbo_id = ? AND tax_year = ?;",
                (qbo_id, tax_year),
            )
            recompute_effective_reconciliation_stats(conn, qbo_id, tax_year)
            print(f"[OK] Deleted {cur.rowcount} annotation(s) for ({qbo_id}, {tax_year}).")
        else:
            cur = conn.execute(
                "DELETE FROM preparer_annotations WHERE qbo_id = ? AND tax_year = ? AND item_key = ?;",
                (qbo_id, tax_year, item_key),
            )
            recompute_effective_reconciliation_stats(conn, qbo_id, tax_year)
            print(f"[OK] Deleted {cur.rowcount} row(s) for ({qbo_id}, {tax_year}, {item_key!r}).")


def cmd_clear_recipe(
    conn: sqlite3.Connection,
    qbo_id: str,
    tax_year: str,
    item_key: Optional[str],
    rel_path: Optional[str],
    clear_all: bool,
) -> None:
    require_engaged(conn, qbo_id, tax_year)
    if not clear_all and (not item_key or not rel_path):
        die("Specify both <item_key> and <rel_path>, or pass --all.")
    with conn:
        if clear_all:
            cur = conn.execute(
                "DELETE FROM bu_recipes WHERE qbo_id = ? AND tax_year = ?;",
                (qbo_id, tax_year),
            )
            print(f"[OK] Deleted {cur.rowcount} BU recipe(s) for ({qbo_id}, {tax_year}).")
        else:
            cur = conn.execute(
                """
                DELETE FROM bu_recipes
                WHERE qbo_id = ? AND tax_year = ? AND item_key = ? AND rel_path = ?;
                """,
                (qbo_id, tax_year, item_key, rel_path),
            )
            print(
                f"[OK] Deleted {cur.rowcount} BU recipe row(s) for "
                f"({qbo_id}, {tax_year}, {item_key!r}, {rel_path!r})."
            )


def cmd_reset_client(conn: sqlite3.Connection, qbo_ids: List[str], tax_year: str) -> None:
    clean_ids: List[str] = []
    seen = set()
    for raw in qbo_ids:
        qid = raw.strip()
        if qid and qid not in seen:
            seen.add(qid)
            clean_ids.append(qid)

    if not clean_ids:
        die("At least one QBO ID is required.")

    for qid in clean_ids:
        require_engaged(conn, qid, tax_year)

    wf_cols = _table_columns(conn, "client_workflow")
    has_readiness = "readiness_status" in wf_cols
    has_override = "readiness_override_by" in wf_cols and "readiness_override_at" in wf_cols
    now = utc_now_iso()

    with conn:
        for qid in clean_ids:
            del_files = conn.execute(
                "DELETE FROM file_extractions WHERE qbo_id = ? AND tax_year = ?;",
                (qid, tax_year),
            ).rowcount
            del_rec = conn.execute(
                "DELETE FROM client_reconciliations WHERE qbo_id = ? AND tax_year = ?;",
                (qid, tax_year),
            ).rowcount
            ensure_workflow_row(conn, qid, tax_year)

            sets = [
                "refresh_pending = 1",
                "refresh_requested_by = 'cli:reset-client'",
                "refresh_requested_at = ?",
                "last_error = NULL",
                "updated_at = ?",
            ]
            params: List[object] = [now, now]
            if has_readiness:
                sets.append("readiness_status = 'Incomplete'")
            if "lifecycle_stage" in wf_cols:
                sets.append("lifecycle_stage = 'Intake'")
            if has_override:
                sets.extend(["readiness_override_by = NULL", "readiness_override_at = NULL"])

            params.extend([qid, tax_year])
            conn.execute(
                f"UPDATE client_workflow SET {', '.join(sets)} WHERE qbo_id = ? AND tax_year = ?;",
                params,
            )
            print(
                f"[OK] Reset ({qid}, {tax_year}): deleted {del_files} file_extractions and "
                f"{del_rec} client_reconciliations; readiness -> Incomplete + refresh_pending=1."
            )


def cmd_delete_client(conn: sqlite3.Connection, qbo_id: str, tax_year: str, confirmed: bool) -> None:
    if not confirmed:
        die("Refusing to delete client without --yes flag.")
    engaged = require_engaged(conn, qbo_id, tax_year)
    with conn:
        conn.execute(
            "DELETE FROM engaged_clients WHERE qbo_id = ? AND tax_year = ?;",
            (qbo_id, tax_year),
        )
    print(
        f"[OK] Cascade-deleted ({qbo_id}, {tax_year}) [{engaged['client_name']}] "
        f"from engaged_clients and all child tables."
    )


def cmd_vacuum(conn: sqlite3.Connection, db_path: Path) -> None:
    before_sz = db_path.stat().st_size
    prev_iso = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("VACUUM;")
    finally:
        conn.isolation_level = prev_iso
    after_sz = db_path.stat().st_size
    print(f"[OK] Checkpointed WAL & vacuumed {db_path} ({before_sz:,}B -> {after_sz:,}B).")


def cmd_sql(conn: sqlite3.Connection, query: str) -> None:
    stmt = query.strip()
    if not stmt:
        die("Empty SQL query.")
    with conn:
        cur = conn.execute(stmt)
        if cur.description is not None:
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            print(" | ".join(cols))
            print("-" * (len(" | ".join(cols))))
            for r in rows:
                print(" | ".join(str(r[c]) for c in cols))
            print(f"\n({len(rows)} row(s))")
        else:
            print(f"[OK] Executed. Rows affected: {cur.rowcount}")


# =============================================================================
# CLI ENTRYPOINT
# =============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="CLI inspect, diagnostic, & patch utility for uber_state.db."
    )
    parser.add_argument("--db", help="Explicit path to uber_state.db (overrides UBER_DB_PATH)")
    parser.add_argument("--year", help="Target 4-digit tax year (overrides DEFAULT_TAX_YEAR)")

    sub = parser.add_subparsers(dest="cmd", required=True)

    # Inspection
    sub.add_parser("summary", help="Show table counts, readiness breakdown, and workflow queue")

    p_schema = sub.add_parser("schema", help="Print live SQLite DDL from sqlite_master")
    p_schema.add_argument("table", nargs="?", help="Optional table name to filter DDL")

    sub.add_parser("check", help="Run PRAGMA integrity_check and foreign_key_check")

    p_list = sub.add_parser("list", help="List all engaged clients for the target tax year")
    p_list.add_argument("--readiness", help="Filter by readiness status")

    sub.add_parser("diff-readiness", help="List clients with human overrides or AI seed divergences")

    p_show = sub.add_parser("show", help="Inspect full state for a single client")
    p_show.add_argument("qbo_id", help="QBO Customer ID")
    p_show.add_argument("--json", action="store_true", help="Pretty-print reconciliation_json")

    p_recon = sub.add_parser(
        "recon", help="Pretty-print checklist & extra uploads reconciliation with A-K doc_class"
    )
    p_recon.add_argument("qbo_id", help="QBO Customer ID")
    p_recon.add_argument("--class", dest="doc_class", help="Filter slots/extras to a single A-K class")
    p_recon.add_argument("--hide-k", action="store_true", help="Omit K (Other/Exclude) items")
    p_recon.add_argument("--nuggets", action="store_true", help="Show mined_nuggets hints")

    p_tax = sub.add_parser("taxonomy", help="Summarize A-K doc_class counts for a client")
    p_tax.add_argument("qbo_id", help="QBO Customer ID")

    p_files = sub.add_parser("files", help="Inspect cached file_extractions for a client")
    p_files.add_argument("qbo_id", help="QBO Customer ID")
    p_files.add_argument("--filter", help="Substring filter on rel_path")
    p_files.add_argument("--json", action="store_true", help="Pretty-print artifacts_json")

    p_ann = sub.add_parser("annotations", help="Inspect preparer_annotations for a client")
    p_ann.add_argument("qbo_id", help="QBO Customer ID")

    p_rec = sub.add_parser("recipes", help="Inspect declarative bu_recipes for a client")
    p_rec.add_argument("qbo_id", help="QBO Customer ID")
    p_rec.add_argument("--json", action="store_true", help="Pretty-print recipe_json")

    # Patch & Maintenance
    p_init = sub.add_parser("init", help="Create uber_state.db and initialize schema if missing")
    p_init.add_argument(
        "--reset",
        action="store_true",
        help="Delete existing uber_state.db (and WAL/SHM sidecars) before initializing",
    )

    p_add = sub.add_parser(
        "add-client", help="Manually enroll one or more clients into engaged_clients"
    )
    p_add.add_argument("qbo_ids", nargs="+", help="One or more QBO Customer IDs")
    p_add.add_argument("--name", help="Override client_name (single QBO ID only)")
    p_add.add_argument("--folder", help="Override sp_folder (single QBO ID only)")

    p_ready = sub.add_parser("set-readiness", help="Set collapsed client_workflow readiness status")
    p_ready.add_argument("qbo_id", help="QBO Customer ID")
    p_ready.add_argument(
        "status",
        choices=sorted(VALID_READINESS_STATUSES),
        help="Target readiness status",
    )
    p_ready.add_argument("--preparer", help="Optional assigned_preparer initials/name")
    p_ready.add_argument("--actor", default="cli", help="Actor attribution (default: 'cli')")
    p_ready.add_argument(
        "--clear-override",
        action="store_true",
        help="Clear human readiness override so future AI scans may re-seed",
    )

    p_q = sub.add_parser("queue-refresh", help="Flag client_workflow.refresh_pending = 1")
    p_q.add_argument("qbo_ids", nargs="+", help="One or more QBO Customer IDs")

    p_pa = sub.add_parser("set-pa-flag", help="Set or clear client_workflow.pa_event_pending")
    p_pa.add_argument("qbo_id", help="QBO Customer ID")
    p_pa.add_argument("value", type=int, choices=[0, 1], help="0 or 1")

    p_err = sub.add_parser("clear-error", help="Clear client_workflow.last_error")
    p_err.add_argument("qbo_id", nargs="?", help="QBO Customer ID (omit if using --all)")
    p_err.add_argument("--all", action="store_true", help="Clear errors for all clients in tax year")

    p_set_ann = sub.add_parser("set-annotation", help="Create or update a preparer_annotations row")
    p_set_ann.add_argument("qbo_id", help="QBO Customer ID")
    p_set_ann.add_argument("item_key", help="Target key ('slot:<idx>' or 'extra:<rel_path>')")
    p_set_ann.add_argument("--disposition", help="Set ta_disposition")
    p_set_ann.add_argument("--note", help="Set ta_note text")
    p_set_ann.add_argument("--bu", type=int, choices=[0, 1], help="Set bu_included (0 or 1)")
    p_set_ann.add_argument(
        "--checklist-num",
        type=int,
        help="Set manual_checklist_num (positive int, extra: items only)",
    )
    p_set_ann.add_argument(
        "--clear-checklist-num",
        action="store_true",
        help="Clear manual_checklist_num to NULL",
    )
    p_set_ann.add_argument("--doc-class", help="Override A-K doc_class on annotation")
    p_set_ann.add_argument(
        "--clear-doc-class",
        action="store_true",
        help="Clear annotation doc_class override to NULL",
    )
    p_set_ann.add_argument("--actor", default="cli", help="Actor attribution (default: 'cli')")

    p_clr_ann = sub.add_parser("clear-annotation", help="Delete preparer_annotations row(s)")
    p_clr_ann.add_argument("qbo_id", help="QBO Customer ID")
    p_clr_ann.add_argument("item_key", nargs="?", help="Target item_key (omit if using --all)")
    p_clr_ann.add_argument("--all", action="store_true", help="Delete all annotations for this client")

    p_clr_rec = sub.add_parser("clear-recipe", help="Delete bu_recipes row(s)")
    p_clr_rec.add_argument("qbo_id", help="QBO Customer ID")
    p_clr_rec.add_argument("item_key", nargs="?", help="Target item_key (omit if using --all)")
    p_clr_rec.add_argument("rel_path", nargs="?", help="Target rel_path (omit if using --all)")
    p_clr_rec.add_argument("--all", action="store_true", help="Delete all BU recipes for this client")

    p_reset = sub.add_parser(
        "reset-client",
        help="Purge cached extractions & reconciliation and re-queue for mining",
    )
    p_reset.add_argument("qbo_ids", nargs="+", help="One or more QBO Customer IDs")

    p_del = sub.add_parser("delete-client", help="Cascade-delete a client from all tables")
    p_del.add_argument("qbo_id", help="QBO Customer ID")
    p_del.add_argument("--yes", action="store_true", help="Confirm destructive deletion")

    sub.add_parser("vacuum", help="Checkpoint WAL and run VACUUM")

    p_sql = sub.add_parser("sql", help="Execute an ad-hoc SQL statement")
    p_sql.add_argument("query", help="SQL query string")

    args = parser.parse_args()
    if args.cmd == "init":
        db_path = resolve_db_path(args.db, must_exist=False)
        cmd_init(db_path, reset=args.reset)
        return

    db_path = resolve_db_path(args.db)
    conn = open_db(db_path)

    try:
        if args.cmd == "sql":
            cmd_sql(conn, args.query)
            return
        if args.cmd == "schema":
            cmd_schema(conn, args.table)
            return
        if args.cmd == "check":
            cmd_check(conn, db_path)
            return
        if args.cmd == "vacuum":
            cmd_vacuum(conn, db_path)
            return

        tax_year = resolve_tax_year(args.year)

        if args.cmd == "summary":
            cmd_summary(conn, db_path, tax_year)
        elif args.cmd == "list":
            cmd_list(conn, tax_year, args.readiness)
        elif args.cmd == "diff-readiness":
            cmd_diff_readiness(conn, tax_year)
        elif args.cmd == "show":
            cmd_show(conn, str(args.qbo_id).strip(), tax_year, args.json)
        elif args.cmd == "recon":
            cmd_recon(
                conn,
                str(args.qbo_id).strip(),
                tax_year,
                class_filter=args.doc_class,
                hide_k=args.hide_k,
                show_nuggets=args.nuggets,
            )
        elif args.cmd == "taxonomy":
            cmd_taxonomy(conn, str(args.qbo_id).strip(), tax_year)
        elif args.cmd == "files":
            cmd_files(conn, str(args.qbo_id).strip(), tax_year, args.filter, args.json)
        elif args.cmd == "annotations":
            cmd_annotations(conn, str(args.qbo_id).strip(), tax_year)
        elif args.cmd == "recipes":
            cmd_recipes(conn, str(args.qbo_id).strip(), tax_year, args.json)
        elif args.cmd == "add-client":
            cmd_add_client(conn, args.qbo_ids, tax_year, args.name, args.folder)
        elif args.cmd == "set-readiness":
            cmd_set_readiness(
                conn,
                str(args.qbo_id).strip(),
                tax_year,
                args.status,
                args.preparer,
                args.actor.strip() or "cli",
                args.clear_override,
            )
        elif args.cmd == "queue-refresh":
            cmd_queue_refresh(conn, args.qbo_ids, tax_year)
        elif args.cmd == "set-pa-flag":
            cmd_set_pa_flag(conn, str(args.qbo_id).strip(), tax_year, args.value)
        elif args.cmd == "clear-error":
            q_id = str(args.qbo_id).strip() if args.qbo_id else None
            cmd_clear_error(conn, q_id, tax_year, args.all)
        elif args.cmd == "set-annotation":
            cmd_set_annotation(
                conn,
                str(args.qbo_id).strip(),
                tax_year,
                args.item_key.strip(),
                args.disposition,
                args.note,
                args.bu,
                args.checklist_num,
                args.clear_checklist_num,
                args.doc_class,
                args.clear_doc_class,
                args.actor.strip() or "cli",
            )
        elif args.cmd == "clear-annotation":
            key = args.item_key.strip() if args.item_key else None
            cmd_clear_annotation(conn, str(args.qbo_id).strip(), tax_year, key, args.all)
        elif args.cmd == "clear-recipe":
            key = args.item_key.strip() if args.item_key else None
            rp = args.rel_path.strip() if args.rel_path else None
            cmd_clear_recipe(conn, str(args.qbo_id).strip(), tax_year, key, rp, args.all)
        elif args.cmd == "reset-client":
            cmd_reset_client(conn, args.qbo_ids, tax_year)
        elif args.cmd == "delete-client":
            cmd_delete_client(conn, str(args.qbo_id).strip(), tax_year, args.yes)
    finally:
        conn.close()


if __name__ == "__main__":
    main()