#!/usr/bin/env python3
"""
User-Requested Refresh Flag Endpoint.
Method:   POST

Sets `refresh_pending = 1` in `client_workflow` for the requested (qbo_id, tax_year)
and returns 202 Accepted immediately without spawning background processes.
Rejects with 404 Not Found if the client has no imported signed engagement, or
409 Conflict if the client is already locked in `Filed_Archived`.
"""

from uber_core import (
    connect_db,
    get_default_tax_year,
    get_engaged_client,
    read_cgi_json_body,
    sanitize_actor,
    send_error,
    send_json,
    utc_now_iso,
)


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
    actor = sanitize_actor(payload.get("actor")) or "portal_user"
    now_iso = utc_now_iso()

    conn = connect_db()
    try:
        with conn:
            if not get_engaged_client(conn, qbo_id, tax_year):
                send_error(
                    f"Client QBO ID '{qbo_id}' does not have an imported signed engagement for tax year {tax_year}.",
                    status_code=404,
                )
                return

            row = conn.execute(
                "SELECT lifecycle_stage FROM client_workflow WHERE qbo_id = ? AND tax_year = ?",
                (qbo_id, tax_year),
            ).fetchone()

            if row and row["lifecycle_stage"] == "Filed_Archived":
                send_error(
                    "Cannot queue refresh: this tax year is locked in Filed_Archived state.",
                    status_code=409,
                )
                return

            conn.execute(
                """
                UPDATE client_workflow
                SET refresh_pending = 1,
                    refresh_requested_by = ?,
                    refresh_requested_at = ?,
                    updated_at = ?
                WHERE qbo_id = ? AND tax_year = ?
                """,
                (actor, now_iso, now_iso, qbo_id, tax_year),
            )
    finally:
        conn.close()

    send_json(
        {
            "ok": True,
            "qbo_id": qbo_id,
            "tax_year": tax_year,
            "refresh_pending": True,
            "refresh_requested_by": actor,
            "refresh_requested_at": now_iso,
            "message": "Refresh queued for next scheduled 30-minute daemon cycle.",
        },
        status_code=202,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        send_error(f"Unhandled server error: {exc}", status_code=500)


