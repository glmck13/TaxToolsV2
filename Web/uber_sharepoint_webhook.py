#!/usr/bin/env python3
"""
Power Automate SharePoint File Upload Webhook Endpoint.
Method:   POST

Validates the shared `X-Uber-Webhook-Secret` header (if configured),
resolves the uploaded SharePoint folder path to a QBO Customer ID via qbosp.csv,
verifies the client has an imported signed engagement for `tax_year`,
and sets `pa_event_pending = 1` in `client_workflow` (unless the client is already
locked in `Filed_Archived`). Returns 202 Accepted immediately.
"""

import hmac
import os

from uber_core import (
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    read_cgi_json_body,
    resolve_qbo_id_by_sp_folder,
    send_error,
    send_json,
    utc_now_iso,
)


def main() -> None:
    expected_secret = (os.environ.get("UBER_WEBHOOK_SECRET") or "").strip()
    if expected_secret:
        provided_secret = (os.environ.get("HTTP_X_UBER_WEBHOOK_SECRET") or "").strip()
        if not provided_secret or not hmac.compare_digest(expected_secret, provided_secret):
            send_error("Invalid or missing webhook secret header.", status_code=401)
            return

    try:
        payload = read_cgi_json_body()
    except PermissionError as e:
        send_error(str(e), status_code=405)
        return
    except Exception as e:
        send_error(f"Invalid JSON payload: {e}", status_code=400)
        return

    # Accept flexible Power Automate payload keys (`sp_folder`, `folder_path`, or `full_path`)
    raw_folder = (
        payload.get("sp_folder")
        or payload.get("folder_path")
        or payload.get("full_path")
        or ""
    ).strip()
    if not raw_folder:
        send_error("Missing required 'sp_folder' field in webhook payload.", status_code=400)
        return

    tax_year = str(payload.get("tax_year") or get_default_tax_year()).strip()

    try:
        map_entry = resolve_qbo_id_by_sp_folder(raw_folder)
    except Exception as e:
        send_error(f"Mapping lookup failed: {e}", status_code=500)
        return

    if not map_entry:
        send_error(
            f"No QBO customer mapping found in qbosp.csv for SharePoint folder '{raw_folder}'.",
            status_code=404,
        )
        return

    qbo_id = map_entry["qbo_id"]
    now_iso = utc_now_iso()

    conn = connect_db()
    try:
        with conn:
            engaged = get_engaged_client(conn, qbo_id, tax_year)
            if not engaged:
                send_json(
                    {
                        "ok": True,
                        "qbo_id": qbo_id,
                        "tax_year": tax_year,
                        "pa_event_pending": False,
                        "ignored_reason": "Client does not have an imported signed engagement for this tax year.",
                    },
                    status_code=200,
                )
                return

            row = conn.execute(
                "SELECT lifecycle_stage FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
                (qbo_id, tax_year),
            ).fetchone()

            if not row:
                raise RuntimeError(
                    f"Data integrity violation: engaged_client ({qbo_id}, {tax_year}) is missing its client_workflow row."
                )

            if row["lifecycle_stage"] == "Filed_Archived":
                send_json(
                    {
                        "ok": True,
                        "qbo_id": qbo_id,
                        "tax_year": tax_year,
                        "pa_event_pending": False,
                        "ignored_reason": "Client return is locked in Filed_Archived state.",
                    },
                    status_code=200,
                )
                return

            conn.execute(
                """
                UPDATE client_workflow
                SET pa_event_pending = 1,
                    pa_last_event_at = ?,
                    updated_at = ?
                WHERE qbo_id = ? AND tax_year = ?
                """,
                (now_iso, now_iso, qbo_id, tax_year),
            )
    finally:
        conn.close()

    send_json(
        {
            "ok": True,
            "qbo_id": qbo_id,
            "client_name": engaged["client_name"],
            "tax_year": tax_year,
            "pa_event_pending": True,
        },
        status_code=202,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)


