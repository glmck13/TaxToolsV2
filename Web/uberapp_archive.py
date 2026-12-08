#!/usr/bin/env python3
"""
Phase 3 Freeze & Historical Workpaper Archival Endpoint.
Method:   POST

Actions:
  1. Builds the complete merged client payload via `build_merged_client_payload()`.
  2. Renders a self-contained static HTML workpaper binder (`_TA_Workpaper_Summary_<YYYY>.html`)
     embedding `$DOCUMENT_ROOT/css/uber.css` inline, all checklist slots,
     matched SharePoint deep links, mined nuggets, categorized extra uploads,
     and preparer verification checkmarks/notes/timestamps.
  3. Uploads the HTML artifact directly to SharePoint via Microsoft Graph API
     (`SP_DRIVE_ID` + `M365_GRAPH_TOKEN`), bypassing WebDAV/rclone script filtering
     and capturing the file's immutable `listItemUniqueId`.
  4. Locks `client_workflow.lifecycle_stage = 'Filed_Archived'` and clears pending queue flags.
"""

import html
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import List, Optional, Tuple

from uber_core import (
    build_durable_sp_url,
    connect_db,
    get_default_tax_year,
    get_doc_root,
    read_cgi_json_body,
    sanitize_actor,
    send_error,
    send_json,
    utc_now_iso,
)
from uberapp_client import build_merged_client_payload


def _esc(val: object) -> str:
    return html.escape(str(val or ""), quote=True)


def _render_nuggets_html(nuggets: List[dict]) -> str:
    if not nuggets:
        return ""
    pills = "".join(
        f'<span class="nugget-pill"><strong>{_esc(n.get("label"))}:</strong> {_esc(n.get("value"))}</span>'
        for n in nuggets
    )
    return f'<div class="nuggets-row">{pills}</div>'


def _render_file_links_html(files: List[dict], is_superseded: bool = False) -> str:
    if not files:
        return '<span class="muted">—</span>'
    parts = []
    for f in files:
        rp = f.get("rel_path") or ""
        pg = f.get("page")
        url = f.get("sp_url")
        label = f"{rp} (p. {pg})" if pg else rp
        cls = "doc-link superseded-link" if is_superseded else "doc-link"
        if url:
            parts.append(
                f'<a class="{cls}" href="{_esc(url)}" target="_blank" rel="noopener">{_esc(label)}</a>'
            )
        else:
            parts.append(f'<span class="{cls}">{_esc(label)}</span>')
    return "<br>".join(parts)


def render_archival_workpaper_html(payload: dict, archived_by: str, archived_at: str) -> str:
    inline_css = ""
    try:
        css_path = get_doc_root() / "css" / "uber.css"
        if css_path.is_file():
            inline_css = css_path.read_text(encoding="utf-8")
    except Exception:
        inline_css = ""

    qbo_id = payload["qbo_id"]
    tax_year = payload["tax_year"]
    client_name = payload["client_name"]
    sp_folder = payload["sp_folder"]
    checklist_source = payload.get("checklist_source")
    checklist_title = (
        "Standard Entity Checklist Reconciliation"
        if checklist_source == "synthetic"
        else "ProConnect Organizer Checklist Reconciliation"
    )
    wf = payload.get("workflow") or {}
    slots = payload.get("checklist_slots") or []
    extras = payload.get("extra_uploads") or []

    slot_rows = []
    for s in slots:
        ann = s.get("annotation") or {}
        verified_badge = (
            f'<span class="badge badge-ready">✓ Verified ({_esc(ann.get("updated_by") or "")})</span>'
            if ann.get("is_verified")
            else '<span class="badge badge-muted">Unverified</span>'
        )
        eff_status = s.get("effective_status") or s.get("ai_status") or "Missing"
        status_cls = {
            "Matched": "badge-ready",
            "Waived_NA": "badge-startable",
            "Partial": "badge-startable",
        }.get(eff_status, "badge-blocked")

        note_parts = []
        if s.get("notes"):
            note_parts.append(f'<div><strong>AI Note:</strong> {_esc(s["notes"])}</div>')
        if ann.get("preparer_note"):
            note_parts.append(
                f'<div class="prep-note-box"><strong>Preparer Note ({_esc(ann.get("updated_by") or "")}):</strong> '
                f'{_esc(ann["preparer_note"])}</div>'
            )
        if s.get("superseded_files"):
            note_parts.append(
                f'<div class="superseded-box"><strong>Superseded:</strong> '
                f'{_render_file_links_html(s["superseded_files"], is_superseded=True)}</div>'
            )

        slot_rows.append(
            f"""
            <tr>
              <td>{int(s["slot_index"]) + 1}</td>
              <td><span class="doc-type-tag">{_esc(s.get("expected_doc_type"))}</span></td>
              <td>
                <div class="slot-text">{_esc(s.get("checklist_text"))}</div>
                {_render_nuggets_html(s.get("mined_nuggets") or [])}
              </td>
              <td><span class="badge {status_cls}">{_esc(eff_status)}</span></td>
              <td>{_render_file_links_html(s.get("matched_files") or [])}</td>
              <td>{"".join(note_parts) or '<span class="muted">—</span>'}</td>
              <td>{verified_badge}</td>
            </tr>
            """
        )

    extra_rows = []
    for ex in extras:
        ann = ex.get("annotation") or {}
        url = ex.get("sp_url")
        fp = ex.get("file_path") or ""
        pg = ex.get("page")
        file_label = f"{fp} (p. {pg})" if pg else fp
        link_html = (
            f'<a class="doc-link" href="{_esc(url)}" target="_blank" rel="noopener">{_esc(fp)}</a>'
            if url
            else _esc(fp)
        )
        verified_badge = (
            f'<span class="badge badge-ready">✓ ({_esc(ann.get("updated_by") or "")})</span>'
            if ann.get("is_verified")
            else '<span class="badge badge-muted">—</span>'
        )
        flag_html = (
            f' <span class="badge badge-blocked">{_esc(ex["flag"])}</span>'
            if ex.get("flag")
            else ""
        )
        note_html = (
            f'<div class="prep-note-box"><strong>Preparer Note:</strong> {_esc(ann["preparer_note"])}</div>'
            if ann.get("preparer_note")
            else ""
        )
        extra_rows.append(
            f"""
            <tr>
              <td><span class="doc-type-tag">{_esc(ex.get("preparer_bucket"))}</span>{flag_html}</td>
              <td>{link_html}</td>
              <td>
                <div>{_esc(ex.get("detected_summary"))}</div>
                {_render_nuggets_html(ex.get("mined_nuggets") or [])}
                {note_html}
              </td>
              <td>{verified_badge}</td>
            </tr>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{_esc(tax_year)} Tax Workpaper Archive — {_esc(client_name)}</title>
  <style>
{inline_css}
body {{ background: #ffffff; padding: 24px; }}
.archive-banner {{
  background: #f0fdf4;
  border: 1px solid #86efac;
  border-radius: 8px;
  padding: 14px 18px;
  margin-bottom: 20px;
}}
  </style>
</head>
<body>
  <div class="archive-banner">
    <strong>TARRANT ADVISORS — HISTORICAL TAX WORKPAPER ARCHIVE ({_esc(tax_year)})</strong><br>
    <strong>Client:</strong> {_esc(client_name)} (QBO #{_esc(qbo_id)}) &nbsp;|&nbsp;
    <strong>SharePoint Folder:</strong> {_esc(sp_folder)}<br>
    <strong>Assigned Preparer:</strong> {_esc(wf.get("assigned_preparer") or "Unassigned")} &nbsp;|&nbsp;
    <strong>Frozen &amp; Archived By:</strong> {_esc(archived_by)} at {_esc(archived_at)} UTC
  </div>

  <div class="card" style="margin-bottom:20px;">
    <h3>Executive Reconciliation Summary</h3>
    <p>{_esc(payload.get("executive_summary"))}</p>
  </div>

  <div class="card" style="margin-bottom:20px;">
    <h3>{_esc(checklist_title)} ({len(slots)} Items)</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>#</th>
          <th>Form</th>
          <th>Checklist Requirement &amp; Extracted Nuggets</th>
          <th>Final Status</th>
          <th>Matched Source Document(s)</th>
          <th>Notes &amp; Audit Trail</th>
          <th>Sign-Off</th>
        </tr>
      </thead>
      <tbody>
        {"".join(slot_rows) if slot_rows else '<tr><td colspan="7">No checklist slots recorded.</td></tr>'}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h3>Additional Client Uploads ({len(extras)} Files)</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>Category</th>
          <th>SharePoint File</th>
          <th>Summary, Nuggets &amp; Preparer Notes</th>
          <th>Reviewed</th>
        </tr>
      </thead>
      <tbody>
        {"".join(extra_rows) if extra_rows else '<tr><td colspan="4">No extra uploads recorded.</td></tr>'}
      </tbody>
    </table>
  </div>
</body>
</html>
"""


def _graph_folder_exists(drive_id: str, graph_token: str, folder_path: str) -> bool:
    """Checks if a folder exists in SharePoint before PUT so Graph never auto-creates stray folders."""
    clean_path = folder_path.strip("/")
    encoded_path = urllib.parse.quote(clean_path, safe="/")
    url = f"https://graph.microsoft.com/v1.0/drives/{drive_id}/root:/{encoded_path}?$select=id,folder"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {graph_token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return "folder" in data
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def _graph_put_file(
    drive_id: str,
    graph_token: str,
    graph_rel_path: str,
    content_bytes: bytes,
    content_type: str = "text/html; charset=utf-8",
) -> dict:
    clean_path = graph_rel_path.strip("/")
    encoded_path = urllib.parse.quote(clean_path, safe="/")
    url = f"https://graph.microsoft.com/v1.0/drives/{drive_id}/root:/{encoded_path}:/content"

    req = urllib.request.Request(
        url,
        data=content_bytes,
        headers={
            "Authorization": f"Bearer {graph_token}",
            "Content-Type": content_type,
            "Accept": "application/json",
        },
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upload_archive_via_graph(
    sp_folder: str,
    tax_year: str,
    artifact_filename: str,
    html_bytes: bytes,
) -> Tuple[str, Optional[str]]:
    drive_id = (os.environ.get("SP_DRIVE_ID") or "").strip()
    graph_token = (os.environ.get("M365_GRAPH_TOKEN") or "").strip()
    if not drive_id or not graph_token:
        raise RuntimeError("SP_DRIVE_ID and M365_GRAPH_TOKEN must be configured in the environment.")

    clean_folder = sp_folder.strip("/")
    if not _graph_folder_exists(drive_id, graph_token, clean_folder):
        raise RuntimeError(f"SharePoint client folder '{clean_folder}' was not found in Graph drive.")

    year_folder = f"{clean_folder}/{tax_year}"
    if _graph_folder_exists(drive_id, graph_token, year_folder):
        rel_sp_path = f"{tax_year}/{artifact_filename}"
    else:
        rel_sp_path = artifact_filename

    try:
        item_meta = _graph_put_file(
            drive_id, graph_token, f"{clean_folder}/{rel_sp_path}", html_bytes
        )
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph upload HTTP {e.code}: {err_body}") from e

    sp_ids = item_meta.get("sharepointIds") or {}
    unique_id = (sp_ids.get("listItemUniqueId") or "").strip().strip("{}") or None
    return rel_sp_path, unique_id


def main() -> None:
    try:
        payload = read_cgi_json_body()
    except PermissionError as e:
        send_error(str(e), status_code=405)
        return
    except Exception as e:
        send_error(f"Invalid JSON payload: {e}", status_code=400)
        return

    qbo_id = str(payload.get("qbo_id") or "").strip()
    if not qbo_id:
        send_error("Missing required 'qbo_id'.", status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()
    actor = sanitize_actor(payload.get("actor"))
    if not actor:
        send_error("Preparer initials/name ('actor') are required to archive a return.", status_code=400)
        return

    merged = build_merged_client_payload(qbo_id, tax_year)
    if merged is None:
        send_error(f"Client QBO ID '{qbo_id}' not found.", status_code=404)
        return

    if merged.get("not_scanned_yet"):
        send_error("Cannot archive a client that has not been scanned yet.", status_code=400)
        return

    wf = merged.get("workflow") or {}
    if wf.get("lifecycle_stage") == "Filed_Archived":
        send_error("This client return is already locked in 'Filed_Archived' state.", status_code=409)
        return

    sp_folder = (merged.get("sp_folder") or "").strip()
    if not sp_folder:
        send_error("Client has no mapped SharePoint folder; cannot write archival artifact.", status_code=400)
        return

    now_iso = utc_now_iso()
    artifact_filename = f"_TA_Workpaper_Summary_{tax_year}.html"

    html_content = render_archival_workpaper_html(merged, archived_by=actor, archived_at=now_iso)
    html_bytes = html_content.encode("utf-8")

    try:
        rel_sp_path, archived_unique_id = upload_archive_via_graph(
            sp_folder=sp_folder,
            tax_year=tax_year,
            artifact_filename=artifact_filename,
            html_bytes=html_bytes,
        )
    except Exception as e:
        send_error(f"SharePoint Graph upload failed: {e}", status_code=500)
        return

    archived_sp_url = build_durable_sp_url(archived_unique_id)

    conn = connect_db()
    try:
        with conn:
            conn.execute(
                """
                UPDATE client_workflow
                SET lifecycle_stage = 'Filed_Archived',
                    refresh_pending = 0,
                    pa_event_pending = 0,
                    archived_rel_path = ?,
                    archived_sp_unique_id = ?,
                    archived_at = ?,
                    archived_by = ?,
                    updated_at = ?
                WHERE qbo_id = ? AND tax_year = ?
                """,
                (
                    rel_sp_path,
                    archived_unique_id,
                    now_iso,
                    actor,
                    now_iso,
                    qbo_id,
                    tax_year,
                ),
            )
    finally:
        conn.close()

    send_json(
        {
            "ok": True,
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "lifecycle_stage": "Filed_Archived",
            "write_method": "graph_api",
            "archived_rel_path": rel_sp_path,
            "archived_sp_unique_id": archived_unique_id,
            "archived_sp_url": archived_sp_url,
            "archived_by": actor,
            "archived_at": now_iso,
        },
        status_code=200,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)
