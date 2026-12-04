# Tarrant Advisors — Tax Workpaper Portal User Guide

## 1. Overview & Purpose
The **Tax Workpaper Portal** (`uber.html`) is Tarrant Advisors' automated tax intake triage and workpaper reconciliation dashboard. It connects signed client engagements (imported from QuickBooks Online / Adobe Sign) with client SharePoint folders and ProConnect organizer checklists.

Behind the scenes, an automated background daemon scans each client's SharePoint root folder and target tax-year subfolder (e.g., `Client Folder/` and `Client Folder/2026/`), automatically skips prior-year archives and internal firm files, redacts sensitive PII (SSNs, EINs, full account numbers), extracts key tax figures ("nuggets"), and reconciles uploaded files against the client's ProConnect organizer checklist.

---

## 2. Top Navigation Bar (Global Controls)
The dark navy bar at the top of every screen controls your session identity and active tax year:

* **Preparer Initials (Required for Edits):** Enter your initials or name (up to 32 characters, e.g., `JAD` or `GMC`). This value is saved in your browser's local storage and is **strictly required** before you can save notes, override statuses, check verification boxes, assign preparers, request re-scans, or archive returns. Every edit is audit-stamped with your initials and a UTC timestamp.
* **Tax Year Selector:** Switch between tax years (e.g., `2025`, `2026`; defaults to `2026`). Changing the tax year immediately reloads either the firm-wide roster or the currently open client for that tax year.

---

## 3. View 1: Firm-Wide Triage Roster
When you first open the portal, you land on the **Triage Roster**, which displays all clients with a signed engagement for the selected tax year.

### Filtering & Pagination Toolbar
* **Search Box (`Filter by client name, QBO ID, or preparer...`):** Live-filters the roster as you type across Client Name, QBO Customer ID, Assigned Preparer, and SharePoint Folder name.
* **Workflow Stage Dropdown:** Filter clients by their current internal preparation status (`All Workflow Stages`, `Intake`, `Ready For Prep`, `In Prep`, `Review`, or `Filed & Archived`).
* **Pending Re-Scan Only Checkbox:** Shows only clients currently queued for a manual re-scan (`Pending Update`) or SharePoint upload sweep (`SP Queued`).
* **Pagination Controls:** Displays the current item range (e.g., `1–25 of 140`), lets you choose rows per page (`25 / pg`, `50 / pg`, `100 / pg`, or `All`), and provides `← Prev` / `Next →` navigation.
* **Reload Roster Button & Timestamp:** Displays when the roster data was generated and fetches fresh status counts from the server.

### Roster Columns & Sorting
Click any column header (`⇅`) to sort ascending (`▲`) or descending (`▼`). Empty or unscanned values always sort to the bottom.

| Column | What It Means |
| :--- | :--- |
| **Client Name** | The engaged client's name. May display status badges:<br>• **`Pending Update` (Yellow):** A staff member requested a manual re-scan.<br>• **`SP Queued` (Gray):** Power Automate detected new SharePoint file activity awaiting the next scheduled sweep. |
| **QBO #** | The client's QuickBooks Online Customer ID. |
| **Readiness** | Deterministic preparation readiness calculated from checklist blockers:<br>• **`Ready` (Green):** All checklist items are `Matched` or `Waived_NA` (0 open items).<br>• **`Prep Startable` (Amber):** All Hard Blockers are resolved and at least one item is matched; only soft deductions (e.g., 1098 mortgage interest, charity, 1095-A) remain open.<br>• **`Blocked (N)` (Red):** One or more **Hard Blockers** are unresolved (W-2, 1099-R/B/NEC/K/G, SSA-1099, K-1, Schedule C/E, or any preliminary statement), OR zero items are matched.<br>• **`Not Scanned` (Gray):** Engagement is signed, awaiting the initial background daemon scan.<br>• **`Filed & Archived` (Indigo):** Return is filed, frozen, and locked. |
| **Checklist** | Shows `X/Y matched` (plus partial count if applicable), dynamically incorporating any human `Matched` or `Waived_NA` overrides. |
| **Extras** | Total count of additional uploaded files not tied to a specific ProConnect organizer slot. |
| **Stage** | Current human workflow stage (`Intake`, `Ready_For_Prep`, `In_Prep`, `Review`, `Filed_Archived`). |
| **Preparer** | Initials/name of the staff member assigned to prepare the return. |
| **Last Upload / Scan** | Timestamp of the most recent background AI reconciliation scan. |

> **Tip:** Click anywhere on a client row to open their **Single-Client Workpaper View**.

---

## 4. View 2: Single-Client Workpaper View
This screen provides a complete audit and reconciliation workspace for a single client. You can bookmark or share direct links to any client using the URL hash format `#client=<QBO_ID>&year=<YYYY>` (e.g., `uber.html#client=391&year=2025`).

### Client Header & Workflow Controls
* **← Back to Triage Roster:** Returns to the main roster without losing your active filters or page position.
* **Metadata Strip:** Displays the mapped SharePoint folder name, live **Readiness** badge, **Last Scanned** timestamp, and **Latest Client File** upload timestamp.
* **Stage Selector & Assigned Input:** Change the client's workflow stage (`Intake`, `Ready_For_Prep`, `In_Prep`, `Review`) and enter the assigned preparer's initials, then click **Save Assignment**.
  * *Auto-Promotion Rule:* If a client is in `Intake` and either a new scan or your manual slot override clears all Hard Blockers (moving readiness to `Ready` or `Prep_Startable`), the system automatically promotes the stage to `Ready_For_Prep`.
* **Request Re-Scan:** Queues the client for priority extraction on the next 30-minute daemon cycle. Use this after manually uploading, renaming, or reorganizing files in SharePoint.
* **Mark Filed & Archive:** Freezes the return (see **Section 5** below).
* **Print-Friendly View:** Using your browser's Print command (`Ctrl+P` / `Cmd+P`) automatically hides navigation bars, filter dropdowns, and inline edit buttons to produce a clean workpaper printout.

### Executive Reconciliation Summary
A concise AI-generated overview stating exact checklist match tallies, extra upload counts, and key missing or problematic documents.

### ProConnect Organizer Checklist Table
Lists every expected document from the client's ProConnect organizer. Use the **Show All Slots** dropdown in the top-right corner of the card to filter by `Show All Slots`, `Open / Missing / Partial Only`, or `Unverified Only`.

* **# & Form:** Sequential slot number and expected IRS form type tag (`W2`, `1099-INT`, `1099-R`, `K-1`, etc.).
* **Checklist Item & Extracted Nuggets:**
  * The organizer prompt text (e.g., *"Please upload your 1099-INT from USAA FEDERAL SAVINGS BANK."*).
  * **Mined Nuggets (Blue Pills):** Key non-PII tax values extracted directly from the document—prioritizing dollar figures (`Wages`, `Interest`, `Gross Dist`, `Fed Withheld`) followed by issuer/account metadata (`Payer`, `Account: ***0700`, `Tax Year`).
* **Status:** Displays the effective status (`Matched`, `Partial`, `Missing`, `Wrong_Tax_Year`, `Encrypted_Unreadable`, or `Waived_NA`).
  * Appends **`(Override)`** if a preparer manually changed the AI's determination.
  * Displays a red **`Hard Blocker`** badge beneath open core income/business items.
* **Source Document(s):**
  * Clickable SharePoint deep links to the matched file(s). Multi-page PDFs include exact page anchors (e.g., `(p. 3)`) that open directly to that page in SharePoint's viewer.
  * **Superseded Files:** If a preliminary or older statement was replaced by a final version, the outdated file is listed with a strikethrough link under `Superseded:`.
* **Notes & Preparer Override:**
  * Displays the AI's factual reconciliation note plus any saved yellow-bordered **Preparer Note**.
  * **Override Dropdown:** Override the AI status (`AI Status (...)`, `Override: Matched`, `Override: Waived / N/A`, `Override: Partial`, or `Override: Missing`). Setting `Matched` or `Waived / N/A` immediately recalculates the client's Readiness tier.
  * **+ Note / Edit Note:** Opens an inline text box (up to 2,000 characters) to record workpaper notes for reviewers.
* **Verified Checkbox:** Check `Verify` once you have reviewed the source document and confirmed the numbers. The row highlights in light green and records your initials.

### Additional Client Uploads Table
Every uploaded file in the client's SharePoint folder that did not map to a ProConnect checklist slot is accounted for here so nothing falls through the cracks. Use the pill tabs (`All`, `Tax Supporting`, `Medical / Itemized`, `Admin / Ignore`) to filter by category:

* **Category & Flags:**
  * **`Tax_Supporting`:** Unique tax-relevant documents not listed on the organizer (e.g., property tax bills, 529 contributions, estimated tax payments, rental sale settlement statements, IRS notices).
  * **`Medical_Itemized`:** Medical/dental receipts, pharmacy summaries, hospital bills, or COBRA statements.
  * **`Ignore_Admin`:** Duplicate files, email-embedded copies of standalone PDFs, prior-year returns, e-file signature forms (8879), internal emails, or unsupported files.
  * **Warning Flags (Red Badges):** Highlights issues such as `Duplicate`, `Preliminary`, `Wrong_Tax_Year`, `Current_Year_Return_Draft`, `Encrypted_Locked`, `Prior_Return_Copy`, `Unextracted_Zip`, or `Unsupported_Format`.
* **SharePoint File:** Direct link to open the file (or `.msg` email container) in SharePoint.
* **Summary, Nuggets & Preparer Note:** Plain-English AI description, extracted nuggets (for supporting/medical items), and a **`+ Note`** button to add preparer commentary.
* **Reviewed Checkbox:** Check `Review` to sign off that you have inspected the extra file.

---

## 5. Freezing & Archiving a Filed Return
Once tax preparation and review are complete and the return is filed:

1. Ensure your **Preparer Initials** are entered in the top bar.
2. Click the green **Mark Filed & Archive** button in the top-right of the client header and confirm the prompt.
3. **What Happens Automatically:**
   * The portal generates a self-contained static HTML workpaper binder (`_TA_Workpaper_Summary_<YYYY>.html`) containing the executive summary, all checklist slots, SharePoint links, mined nuggets, extra uploads, and every preparer verification checkmark, note, and timestamp.
   * The file is uploaded directly into the client's SharePoint tax-year folder via Microsoft Graph API.
   * The client's workflow stage is permanently locked to **`Filed_Archived`**.
4. **Locked Behavior:** Once archived, all edit controls, overrides, re-scan requests, and background daemon overwrites are disabled to preserve a tamper-proof historical audit record. A purple banner at the top of the client view provides a one-click link to **Open Archived Workpaper in SharePoint**.