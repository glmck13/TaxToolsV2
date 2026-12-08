/* /var/www/tarrantadvisors/js/uber.js
   Vanilla ES6 frontend controller for Tax Workpaper Portal. */

(() => {
  "use strict";

  const CGI_BASE = "/cgi";
  const ACTOR_STORAGE_KEY = "ta_uber_actor_initials";

  const state = {
    taxYear: "2026",
    actor: "",
    rosterData: null,
    tierFilter: "ALL",
    stageFilter: "ALL",
    searchQuery: "",
    pendingOnly: false,
    sortCol: "client_name",
    sortDir: "asc",
    currentPage: 1,
    totalPages: 1,
    pageSize: "25",
    activeClient: null,
    slotFilter: "ALL",
    extraBucketFilter: "ALL",
  };

  // ===========================================================================
  // DOM & UTILITY HELPERS
  // ===========================================================================
  const $ = (id) => document.getElementById(id);

  function escapeHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function buildExtraItemKey(filePath, page = null) {
    const pg = Number(page);
    if (Number.isInteger(pg) && pg > 0) {
      return `extra:${filePath}#p${pg}`;
    }
    return `extra:${filePath}`;
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function showGlobalError(msg) {
    const el = $("globalAlert");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function formatShortDate(isoStr) {
    if (!isoStr) return "—";
    try {
      const d = new Date(isoStr);
      if (Number.isNaN(d.getTime())) return isoStr;
      return d.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      return isoStr;
    }
  }

  function requireActor() {
    const actor = ($("actorInput").value || "").trim();
    if (!actor) {
      $("actorInput").focus();
      showToast("Please enter your Preparer Initials in the top bar first.");
      return null;
    }
    state.actor = actor;
    localStorage.setItem(ACTOR_STORAGE_KEY, actor);
    return actor;
  }

  async function apiGet(endpoint, params = {}) {
    const qs = new URLSearchParams(params).toString();
    const url = `${CGI_BASE}/${endpoint}${qs ? "?" + qs : ""}`;
    const resp = await fetch(url, { cache: "no-store" });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function apiPost(endpoint, bodyObj) {
    const resp = await fetch(`${CGI_BASE}/${endpoint}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyObj),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function renderReadinessBadge(tier, blockerCount = 0) {
    if (tier === "Ready") {
      return '<span class="badge badge-ready">Ready</span>';
    }
    if (tier === "Prep_Startable") {
      return '<span class="badge badge-startable">Prep Startable</span>';
    }
    if (tier === "Not_Scanned") {
      return '<span class="badge badge-muted">Not Scanned</span>';
    }
    const label = blockerCount > 0 ? `Blocked (${blockerCount})` : "Blocked";
    return `<span class="badge badge-blocked">${escapeHtml(label)}</span>`;
  }

  function renderSlotStatusBadge(status, isOverride = false) {
    const cls =
      status === "Matched"
        ? "badge-ready"
        : status === "Waived_NA" || status === "Partial"
        ? "badge-startable"
        : "badge-blocked";
    const suffix = isOverride ? " (Override)" : "";
    return `<span class="badge ${cls}">${escapeHtml(status + suffix)}</span>`;
  }

  function renderNuggetsHtml(nuggets) {
    if (!Array.isArray(nuggets) || nuggets.length === 0) return "";
    const pills = nuggets
      .map(
        (n) =>
          `<span class="nugget-pill"><strong>${escapeHtml(n.label)}:</strong> ${escapeHtml(
            n.value
          )}</span>`
      )
      .join("");
    return `<div class="nuggets-row">${pills}</div>`;
  }

  function renderFileLinksHtml(files, isSuperseded = false) {
    if (!Array.isArray(files) || files.length === 0) {
      return '<span class="muted">—</span>';
    }
    return files
      .map((f) => {
        const label = f.page ? `${f.rel_path} (p. ${f.page})` : f.rel_path;
        const cls = isSuperseded ? "doc-link superseded-link" : "doc-link";
        if (f.sp_url) {
          return `<a class="${cls}" href="${escapeHtml(
            f.sp_url
          )}" target="_blank" rel="noopener">${escapeHtml(label)}</a>`;
        }
        return `<span class="${cls}">${escapeHtml(label)}</span>`;
      })
      .join("<br>");
  }

  // ===========================================================================
  // SORTING & PAGINATION HELPERS
  // ===========================================================================
  const READINESS_RANK = {
    Blocked: 1,
    Prep_Startable: 2,
    Ready: 3,
    Not_Scanned: 4,
    Filed_Archived: 5,
  };

  function getSortValue(row, col) {
    switch (col) {
      case "client_name":
        return (row.client_name || "").toLowerCase();
      case "qbo_id": {
        const n = Number(row.qbo_id);
        return Number.isNaN(n) ? String(row.qbo_id || "") : n;
      }
      case "readiness": {
        if (row.lifecycle_stage === "Filed_Archived") {
          return READINESS_RANK.Filed_Archived * 1000;
        }
        const rank = READINESS_RANK[row.readiness_tier] ?? 99;
        // Tie-break Blocked rows by blocker count descending
        const blockers = row.readiness_tier === "Blocked" ? -(row.blocker_count || 0) : 0;
        return rank * 1000 + blockers;
      }
      case "checklist": {
        if (row.readiness_tier === "Not_Scanned" || !row.total_slots) {
          return null; // Nulls sort to bottom
        }
        return ((row.matched_count || 0) + (row.partial_count || 0) * 0.25) / row.total_slots;
      }
      case "extras":
        return Number(row.extra_uploads_count || 0);
      case "stage":
        return (row.lifecycle_stage || "").toLowerCase();
      case "preparer":
        return row.assigned_preparer ? row.assigned_preparer.toLowerCase() : null;
      case "last_scanned": {
        if (!row.last_scanned_at) return null;
        const ts = Date.parse(row.last_scanned_at);
        return Number.isNaN(ts) ? row.last_scanned_at : ts;
      }
      default:
        return "";
    }
  }

  function sortRosterRows(rows) {
    const dir = state.sortDir === "desc" ? -1 : 1;
    return [...rows].sort((a, b) => {
      const valA = getSortValue(a, state.sortCol);
      const valB = getSortValue(b, state.sortCol);

      // Always keep null/empty values at the bottom regardless of sort direction
      if (valA === null && valB === null) return 0;
      if (valA === null) return 1;
      if (valB === null) return -1;

      if (typeof valA === "number" && typeof valB === "number") {
        if (valA !== valB) return (valA - valB) * dir;
      } else {
        const cmp = String(valA).localeCompare(String(valB), undefined, {
          numeric: true,
          sensitivity: "base",
        });
        if (cmp !== 0) return cmp * dir;
      }

      // Secondary tie-breaker: client name ascending
      return (a.client_name || "").localeCompare(b.client_name || "");
    });
  }

  function updateSortHeaders() {
    document.querySelectorAll("#rosterTable th.sortable").forEach((th) => {
      th.classList.remove("sort-asc", "sort-desc");
      if (th.dataset.sort === state.sortCol) {
        th.classList.add(state.sortDir === "desc" ? "sort-desc" : "sort-asc");
      }
    });
  }

  // ===========================================================================
  // VIEW 1: FIRM-WIDE TRIAGE ROSTER
  // ===========================================================================
  async function loadRoster(resetPage = true) {
    showGlobalError("");
    $("rosterTableBody").innerHTML =
      '<tr><td colspan="8" class="muted">Loading client roster...</td></tr>';

    try {
      const data = await apiGet("uberapp_roster.py", { tax_year: state.taxYear });
      state.rosterData = data;
      if (resetPage) {
        state.currentPage = 1;
      }
      renderRoster();
    } catch (err) {
      showGlobalError(`Failed to load triage roster: ${err.message}`);
      $("rosterTableBody").innerHTML =
        '<tr><td colspan="8" class="muted">Error loading roster.</td></tr>';
    }
  }

  function renderRoster() {
    const data = state.rosterData;
    if (!data) return;

    const c = data.summary_counts || {};
    $("kpiTotal").textContent = c.total_clients ?? 0;
    $("kpiReady").textContent = c.ready ?? 0;
    $("kpiStartable").textContent = c.prep_startable ?? 0;
    $("kpiBlocked").textContent = c.blocked ?? 0;
    $("kpiNotScanned").textContent = c.not_scanned ?? 0;
    $("kpiArchived").textContent = c.filed_archived ?? 0;
    $("rosterTimestamp").textContent = `Updated ${formatShortDate(data.generated_at)}`;

    updateSortHeaders();

    const q = state.searchQuery.toLowerCase();
    const filtered = (data.clients || []).filter((row) => {
      if (state.tierFilter === "Filed_Archived") {
        if (row.lifecycle_stage !== "Filed_Archived") return false;
      } else if (state.tierFilter !== "ALL") {
        if (row.lifecycle_stage === "Filed_Archived") return false;
        if (row.readiness_tier !== state.tierFilter) return false;
      }

      if (state.stageFilter !== "ALL" && row.lifecycle_stage !== state.stageFilter) {
        return false;
      }

      if (state.pendingOnly && !row.refresh_pending && !row.pa_event_pending) {
        return false;
      }

      if (q) {
        const hay = `${row.client_name} ${row.qbo_id} ${row.assigned_preparer || ""} ${
          row.sp_folder || ""
        }`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sorted = sortRosterRows(filtered);
    const totalItems = sorted.length;

    // Pagination calculations
    const isAll = state.pageSize === "ALL";
    const pageSizeNum = isAll ? Math.max(totalItems, 1) : Number(state.pageSize);
    state.totalPages = Math.max(1, Math.ceil(totalItems / pageSizeNum));

    if (state.currentPage > state.totalPages) {
      state.currentPage = state.totalPages;
    }

    const startIdx = isAll ? 0 : (state.currentPage - 1) * pageSizeNum;
    const endIdx = isAll ? totalItems : Math.min(startIdx + pageSizeNum, totalItems);
    const pageRows = sorted.slice(startIdx, endIdx);

    // Update pagination UI
    $("paginationInfo").textContent =
      totalItems === 0 ? "0 of 0" : `${startIdx + 1}–${endIdx} of ${totalItems}`;
    $("pageIndicator").textContent = `${state.currentPage} / ${state.totalPages}`;
    $("prevPageBtn").disabled = state.currentPage <= 1 || totalItems === 0;
    $("nextPageBtn").disabled = state.currentPage >= state.totalPages || totalItems === 0;

    if (pageRows.length === 0) {
      $("rosterTableBody").innerHTML =
        '<tr><td colspan="8" class="muted">No clients match the active filters.</td></tr>';
      return;
    }

    $("rosterTableBody").innerHTML = pageRows
      .map((row) => {
        const isArchived = row.lifecycle_stage === "Filed_Archived";
        const tierBadge = isArchived
          ? '<span class="badge badge-archived">Filed &amp; Archived</span>'
          : renderReadinessBadge(row.readiness_tier, row.blocker_count);

        const pendingBadge = row.refresh_pending
          ? ' <span class="badge badge-pending">Pending Update</span>'
          : row.pa_event_pending
          ? ' <span class="badge badge-muted">SP Queued</span>'
          : "";

        const checklistCol =
          row.readiness_tier === "Not_Scanned"
            ? '<span class="muted">—</span>'
            : `<strong>${row.matched_count}/${row.total_slots}</strong> matched` +
              (row.partial_count ? ` (${row.partial_count} partial)` : "");

        return `
          <tr class="clickable-row" data-qbo-id="${escapeHtml(row.qbo_id)}">
            <td><strong>${escapeHtml(row.client_name)}</strong>${pendingBadge}</td>
            <td>${escapeHtml(row.qbo_id)}</td>
            <td>${tierBadge}</td>
            <td>${checklistCol}</td>
            <td>${row.extra_uploads_count || 0}</td>
            <td>${escapeHtml(row.lifecycle_stage)}</td>
            <td>${escapeHtml(row.assigned_preparer || "—")}</td>
            <td class="muted">${formatShortDate(row.last_scanned_at)}</td>
          </tr>
        `;
      })
      .join("");
  }

  // ===========================================================================
  // VIEW 2: SINGLE-CLIENT "UBER VIEW"
  // ===========================================================================
  async function openClientView(qboId, pushHash = true) {
    showGlobalError("");
    $("rosterView").classList.add("hidden");
    $("clientView").classList.remove("hidden");
    $("clientTitle").textContent = `Loading QBO #${qboId}...`;
    $("slotsTableBody").innerHTML =
      '<tr><td colspan="7" class="muted">Loading workpaper details...</td></tr>';
    $("extrasTableBody").innerHTML = "";

    if (pushHash) {
      window.location.hash = `client=${encodeURIComponent(qboId)}&year=${encodeURIComponent(
        state.taxYear
      )}`;
    }

    try {
      const data = await apiGet("uberapp_client.py", {
        qbo_id: qboId,
        tax_year: state.taxYear,
      });
      state.activeClient = data;
      renderClientView();
    } catch (err) {
      showGlobalError(`Failed to load client #${qboId}: ${err.message}`);
    }
  }

  function closeClientView() {
    state.activeClient = null;
    window.location.hash = "";
    $("clientView").classList.add("hidden");
    $("rosterView").classList.remove("hidden");
    loadRoster(false);
  }

  function renderClientView() {
    const c = state.activeClient;
    if (!c) return;

    const wf = c.workflow || {};
    const isArchived = wf.lifecycle_stage === "Filed_Archived";
    const syntheticBadge =
      c.checklist_source === "synthetic"
        ? '<span>&bull;</span><span><span class="badge badge-muted">New Client Baseline</span></span>'
        : "";

    $("checklistSectionTitle").textContent =
      c.checklist_source === "synthetic"
        ? "Standard Entity Checklist"
        : "ProConnect Organizer Checklist";

    $("clientTitle").textContent = `${c.client_name} (QBO #${c.qbo_id})`;
    $("clientMeta").innerHTML = `
      <span>Folder: <strong>${escapeHtml(c.sp_folder || "Unmapped")}</strong></span>
      <span>&bull;</span>
      <span>${
        isArchived
          ? '<span class="badge badge-archived">Filed &amp; Archived</span>'
          : renderReadinessBadge(wf.readiness_tier, wf.blocker_count)
      }</span>
      ${syntheticBadge}
      <span>&bull;</span>
      <span>Last Scanned: ${formatShortDate(wf.last_scanned_at)}</span>
      <span>&bull;</span>
      <span>Latest Client File: ${formatShortDate(wf.last_client_upload_at)}</span>
    `;

    // Archived lock banner
    const archBanner = $("clientArchivedBanner");
    if (isArchived) {
      const spLink = wf.archived_sp_url
        ? `<a class="btn btn-sm btn-primary" href="${escapeHtml(
            wf.archived_sp_url
          )}" target="_blank" rel="noopener">Open Archived Workpaper in SharePoint</a>`
        : "";
      archBanner.innerHTML = `
        <div>
          <strong>Locked Historical Record:</strong> Archived by <strong>${escapeHtml(
            wf.archived_by || "Staff"
          )}</strong> on ${formatShortDate(wf.archived_at)} (${escapeHtml(
        wf.archived_rel_path || ""
      )}).
        </div>
        <div>${spLink}</div>
      `;
      archBanner.classList.remove("hidden");
      $("clientActionButtons").classList.add("hidden");
    } else {
      archBanner.classList.add("hidden");
      $("clientActionButtons").classList.remove("hidden");
      $("clientStageSelect").value = wf.lifecycle_stage || "Intake";
      $("assignedPreparerInput").value = wf.assigned_preparer || "";
    }

    // Pending refresh banner
    const pendBanner = $("clientPendingBanner");
    if (!isArchived && wf.refresh_pending) {
      pendBanner.innerHTML = `<strong>Pending Update:</strong> Re-scan requested by <strong>${escapeHtml(
        wf.refresh_requested_by || "Staff"
      )}</strong> at ${formatShortDate(
        wf.refresh_requested_at
      )}. Will process automatically on the next 30-minute daemon cycle.`;
      pendBanner.classList.remove("hidden");
    } else if (!isArchived && wf.pa_event_pending) {
      pendBanner.innerHTML =
        "<strong>SharePoint Upload Detected:</strong> New file activity queued for the next scheduled daemon sweep.";
      pendBanner.classList.remove("hidden");
    } else {
      pendBanner.classList.add("hidden");
    }

    // Error banner
    const errBanner = $("clientErrorBanner");
    if (wf.last_error) {
      errBanner.textContent = `Last Daemon Warning: ${wf.last_error}`;
      errBanner.classList.remove("hidden");
    } else {
      errBanner.classList.add("hidden");
    }

    $("clientExecSummary").textContent = c.executive_summary || "";

    renderSlotsTable();
    renderExtrasTable();
  }

  function renderSlotsTable() {
    const c = state.activeClient;
    if (!c) return;
    const isArchived = (c.workflow || {}).lifecycle_stage === "Filed_Archived";
    const allSlots = c.checklist_slots || [];
    $("slotCountLabel").textContent = allSlots.length;

    const filtered = allSlots.filter((s) => {
      const ann = s.annotation || {};
      if (state.slotFilter === "OPEN") {
        return !["Matched", "Waived_NA"].includes(s.effective_status);
      }
      if (state.slotFilter === "UNVERIFIED") {
        return !ann.is_verified;
      }
      return true;
    });

    if (filtered.length === 0) {
      $("slotsTableBody").innerHTML =
        '<tr><td colspan="7" class="muted">No checklist items match this filter.</td></tr>';
      return;
    }

    $("slotsTableBody").innerHTML = filtered
      .map((s) => {
        const ann = s.annotation || {};
        const isManualPromoted =
          s.origin === "manual_promoted" && Boolean(s.promoted_from_path);
        const isAutoPromoted =
          s.origin === "auto_promoted" && Boolean(s.promoted_from_path);
        const promotedPage =
          Array.isArray(s.matched_files) && s.matched_files[0]
            ? s.matched_files[0].page
            : null;
        const itemKey =
          isManualPromoted || isAutoPromoted
            ? buildExtraItemKey(s.promoted_from_path, promotedPage)
            : `slot:${s.slot_index}`;
        const isOverride =
          !isManualPromoted &&
          Boolean(ann.manual_status && ann.manual_status !== s.ai_status);

        const originTag =
          s.origin === "auto_promoted"
            ? '<div style="margin-top:4px;"><span class="badge badge-muted">Auto-Detected</span></div>'
            : isManualPromoted
            ? '<div style="margin-top:4px;"><span class="badge badge-startable">Promoted</span></div>'
            : "";

        const blockerTag =
          s.blocker_severity === "Hard_Blocker" &&
          !["Matched", "Waived_NA"].includes(s.effective_status)
            ? '<div style="margin-top:4px;"><span class="badge badge-blocked">Hard Blocker</span></div>'
            : "";

        const supersededHtml =
          Array.isArray(s.superseded_files) && s.superseded_files.length > 0
            ? `<div class="superseded-box"><strong>Superseded:</strong><br>${renderFileLinksHtml(
                s.superseded_files,
                true
              )}</div>`
            : "";

        const prepNoteDisplay = ann.preparer_note
          ? `<div class="prep-note-box"><strong>${escapeHtml(
              ann.updated_by || "Preparer"
            )}:</strong> ${escapeHtml(ann.preparer_note)}</div>`
          : "";

        const primaryControlHtml = isManualPromoted
          ? `<button class="btn btn-sm demote-extra-btn" data-item-key="${escapeHtml(
              itemKey
            )}" data-file-path="${escapeHtml(
              s.promoted_from_path
            )}" type="button">Remove from Checklist</button>`
          : `<select class="slot-override-select" data-item-key="${escapeHtml(itemKey)}" style="font-size:11px;padding:3px 6px;">
              <option value="">AI Status (${escapeHtml(s.ai_status)})</option>
              <option value="Matched" ${ann.manual_status === "Matched" ? "selected" : ""}>Override: Matched</option>
              <option value="Waived_NA" ${ann.manual_status === "Waived_NA" ? "selected" : ""}>Override: Waived / N/A</option>
              <option value="Partial" ${ann.manual_status === "Partial" ? "selected" : ""}>Override: Partial</option>
              <option value="Missing" ${ann.manual_status === "Missing" ? "selected" : ""}>Override: Missing</option>
            </select>`;

        const controlsHtml = isArchived
          ? ""
          : `
            <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;" class="no-print">
              ${primaryControlHtml}
              <button class="btn btn-sm toggle-note-btn" data-item-key="${escapeHtml(
                itemKey
              )}" type="button">${ann.preparer_note ? "Edit Note" : "+ Note"}</button>
            </div>
            <div class="inline-note-editor hidden no-print">
              <textarea placeholder="Enter preparer workpaper note...">${escapeHtml(
                ann.preparer_note || ""
              )}</textarea>
              <div>
                <button class="btn btn-sm btn-primary save-note-btn" data-item-key="${escapeHtml(
                  itemKey
                )}" type="button">Save Note</button>
              </div>
            </div>
          `;

        const verifiedCell = isArchived
          ? ann.is_verified
            ? `<span class="badge badge-ready">✓ ${escapeHtml(ann.updated_by || "")}</span>`
            : '<span class="muted">—</span>'
          : `
            <label style="cursor:pointer;display:flex;align-items:center;gap:4px;">
              <input type="checkbox" class="verify-checkbox" data-item-key="${escapeHtml(
                itemKey
              )}" ${ann.is_verified ? "checked" : ""}>
              <span style="font-size:11px;">${
                ann.is_verified ? escapeHtml(ann.updated_by || "Done") : "Verify"
              }</span>
            </label>
          `;

        return `
          <tr class="${ann.is_verified ? "row-verified" : ""}">
            <td>${Number(s.slot_index) + 1}</td>
            <td>
              <span class="doc-type-tag">${escapeHtml(s.expected_doc_type)}</span>
              ${originTag}
            </td>
            <td>
              <div>${escapeHtml(s.checklist_text)}</div>
              ${renderNuggetsHtml(s.mined_nuggets)}
            </td>
            <td>
              ${renderSlotStatusBadge(s.effective_status, isOverride)}
              ${blockerTag}
            </td>
            <td>
              ${renderFileLinksHtml(s.matched_files, false)}
              ${supersededHtml}
            </td>
            <td>
              <div style="font-size:12px;">${escapeHtml(s.notes)}</div>
              ${prepNoteDisplay}
              ${controlsHtml}
            </td>
            <td>${verifiedCell}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderExtrasTable() {
    const c = state.activeClient;
    if (!c) return;
    const isArchived = (c.workflow || {}).lifecycle_stage === "Filed_Archived";
    const allExtras = c.extra_uploads || [];
    $("extraCountLabel").textContent = allExtras.length;

    const filtered = allExtras.filter((ex) => {
      if (state.extraBucketFilter === "ALL") return true;
      return ex.preparer_bucket === state.extraBucketFilter;
    });

    if (filtered.length === 0) {
      $("extrasTableBody").innerHTML =
        '<tr><td colspan="4" class="muted">No additional files in this category.</td></tr>';
      return;
    }

    $("extrasTableBody").innerHTML = filtered
      .map((ex) => {
        const ann = ex.annotation || {};
        const itemKey = buildExtraItemKey(ex.file_path, ex.page);
        const fileLabel = ex.page ? `${ex.file_path} (p. ${ex.page})` : ex.file_path;
        const fileLink = ex.sp_url
          ? `<a class="doc-link" href="${escapeHtml(
              ex.sp_url
            )}" target="_blank" rel="noopener">${escapeHtml(fileLabel)}</a>`
          : escapeHtml(fileLabel);

        const flagHtml = ex.flag
          ? `<div style="margin-top:4px;"><span class="badge badge-blocked">${escapeHtml(
              ex.flag
            )}</span></div>`
          : "";

        const prepNoteDisplay = ann.preparer_note
          ? `<div class="prep-note-box"><strong>${escapeHtml(
              ann.updated_by || "Preparer"
            )}:</strong> ${escapeHtml(ann.preparer_note)}</div>`
          : "";

        const noteControls = isArchived
          ? ""
          : `
            <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;" class="no-print">
              <button class="btn btn-sm promote-extra-btn" data-item-key="${escapeHtml(
                itemKey
              )}" data-file-path="${escapeHtml(
                ex.file_path
              )}" type="button">+ Promote to Checklist</button>
              <button class="btn btn-sm toggle-note-btn" data-item-key="${escapeHtml(
                itemKey
              )}" type="button">${ann.preparer_note ? "Edit Note" : "+ Note"}</button>
            </div>
            <div class="inline-note-editor hidden no-print">
              <textarea placeholder="Enter preparer note for this upload...">${escapeHtml(
                ann.preparer_note || ""
              )}</textarea>
              <div>
                <button class="btn btn-sm btn-primary save-note-btn" data-item-key="${escapeHtml(
                  itemKey
                )}" type="button">Save Note</button>
              </div>
            </div>
          `;

        const reviewedCell = isArchived
          ? ann.is_verified
            ? `<span class="badge badge-ready">✓ ${escapeHtml(ann.updated_by || "")}</span>`
            : '<span class="muted">—</span>'
          : `
            <label style="cursor:pointer;display:flex;align-items:center;gap:4px;">
              <input type="checkbox" class="verify-checkbox" data-item-key="${escapeHtml(
                itemKey
              )}" ${ann.is_verified ? "checked" : ""}>
              <span style="font-size:11px;">${
                ann.is_verified ? escapeHtml(ann.updated_by || "Done") : "Review"
              }</span>
            </label>
          `;

        return `
          <tr class="${ann.is_verified ? "row-verified" : ""}">
            <td>
              <span class="doc-type-tag">${escapeHtml(ex.preparer_bucket)}</span>
              ${flagHtml}
            </td>
            <td>${fileLink}</td>
            <td>
              <div>${escapeHtml(ex.detected_summary)}</div>
              ${renderNuggetsHtml(ex.mined_nuggets)}
              ${prepNoteDisplay}
              ${noteControls}
            </td>
            <td>${reviewedCell}</td>
          </tr>
        `;
      })
      .join("");
  }

  // ===========================================================================
  // MUTATION HANDLERS (ANNOTATE, PROMOTE/DEMOTE, REFRESH, ARCHIVE)
  // ===========================================================================
  async function saveItemAnnotation(itemKey, patchObj, successMsg = "Saved workpaper annotation.") {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      await apiPost("uberapp_annotate.py", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
        item_update: { item_key: itemKey, ...patchObj },
      });
      showToast(successMsg);
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  }

  async function saveWorkflowAssignment() {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      await apiPost("uberapp_annotate.py", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
        workflow_update: {
          lifecycle_stage: $("clientStageSelect").value,
          assigned_preparer: ($("assignedPreparerInput").value || "").trim(),
        },
      });
      showToast("Updated workflow stage & preparer assignment.");
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  }

  async function requestClientRefresh() {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      const res = await apiPost("uberapp_refresh.py", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
      });
      showToast(res.message || "Refresh queued.");
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  }

  async function archiveClientReturn() {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    const confirmed = window.confirm(
      `Freeze and archive ${state.activeClient.client_name} (${state.activeClient.tax_year})?\n\n` +
        `This writes _TA_Workpaper_Summary_${state.activeClient.tax_year}.html to SharePoint and locks this tax year against further edits.`
    );
    if (!confirmed) return;

    try {
      $("archiveReturnBtn").disabled = true;
      await apiPost("uberapp_archive.sh", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
      });
      showToast("Return frozen and archived to SharePoint.");
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Archive failed: ${err.message}`);
    } finally {
      $("archiveReturnBtn").disabled = false;
    }
  }

  // ===========================================================================
  // EVENT WIRING & BOOTSTRAP
  // ===========================================================================
  function bindEvents() {
    $("actorInput").addEventListener("change", () => {
      state.actor = ($("actorInput").value || "").trim();
      localStorage.setItem(ACTOR_STORAGE_KEY, state.actor);
    });

    $("taxYearSelect").addEventListener("change", () => {
      state.taxYear = $("taxYearSelect").value;
      if (state.activeClient) {
        openClientView(state.activeClient.qbo_id, true);
      } else {
        loadRoster(true);
      }
    });

    // KPI tier filter cards
    $("kpiGrid").addEventListener("click", (e) => {
      const card = e.target.closest(".kpi-card");
      if (!card) return;
      document.querySelectorAll(".kpi-card").forEach((c) => c.classList.remove("active"));
      card.classList.add("active");
      state.tierFilter = card.dataset.tier || "ALL";
      state.currentPage = 1;
      renderRoster();
    });

    $("searchInput").addEventListener("input", (e) => {
      state.searchQuery = e.target.value || "";
      state.currentPage = 1;
      renderRoster();
    });

    $("stageFilter").addEventListener("change", (e) => {
      state.stageFilter = e.target.value;
      state.currentPage = 1;
      renderRoster();
    });

    $("pendingOnlyCheckbox").addEventListener("change", (e) => {
      state.pendingOnly = e.target.checked;
      state.currentPage = 1;
      renderRoster();
    });

    // Column sorting
    $("rosterTable").querySelector("thead").addEventListener("click", (e) => {
      const th = e.target.closest("th.sortable");
      if (!th) return;
      const col = th.dataset.sort;
      if (state.sortCol === col) {
        state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      } else {
        state.sortCol = col;
        // Default descending for dates and numeric counts so newest/highest appear first
        state.sortDir = ["last_scanned", "extras", "checklist"].includes(col) ? "desc" : "asc";
      }
      state.currentPage = 1;
      renderRoster();
    });

    // Pagination controls
    $("pageSizeSelect").addEventListener("change", (e) => {
      state.pageSize = e.target.value;
      state.currentPage = 1;
      renderRoster();
    });

    $("prevPageBtn").addEventListener("click", () => {
      if (state.currentPage > 1) {
        state.currentPage -= 1;
        renderRoster();
      }
    });

    $("nextPageBtn").addEventListener("click", () => {
      if (state.currentPage < state.totalPages) {
        state.currentPage += 1;
        renderRoster();
      }
    });

    $("reloadRosterBtn").addEventListener("click", () => loadRoster(true));

    // Click client row -> Uber View
    $("rosterTableBody").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-qbo-id]");
      if (!tr) return;
      openClientView(tr.dataset.qboId, true);
    });

    $("backToRosterBtn").addEventListener("click", closeClientView);
    $("saveWorkflowBtn").addEventListener("click", saveWorkflowAssignment);
    $("requestRefreshBtn").addEventListener("click", requestClientRefresh);
    $("archiveReturnBtn").addEventListener("click", archiveClientReturn);

    $("slotStatusFilter").addEventListener("change", (e) => {
      state.slotFilter = e.target.value;
      renderSlotsTable();
    });

    $("extraBucketTabs").addEventListener("click", (e) => {
      const btn = e.target.closest(".bucket-tab");
      if (!btn) return;
      document.querySelectorAll(".bucket-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.extraBucketFilter = btn.dataset.bucket || "ALL";
      renderExtrasTable();
    });

    // Delegated actions inside slots & extras tables
    $("clientView").addEventListener("change", (e) => {
      if (e.target.classList.contains("verify-checkbox")) {
        saveItemAnnotation(e.target.dataset.itemKey, { is_verified: e.target.checked });
      } else if (e.target.classList.contains("slot-override-select")) {
        saveItemAnnotation(e.target.dataset.itemKey, {
          manual_status: e.target.value || null,
        });
      }
    });

    $("clientView").addEventListener("click", (e) => {
      if (e.target.classList.contains("promote-extra-btn")) {
        const key =
          e.target.dataset.itemKey ||
          (e.target.dataset.filePath ? `extra:${e.target.dataset.filePath}` : "");
        if (key) {
          saveItemAnnotation(
            key,
            { manual_status: "Matched" },
            "Promoted document to checklist."
          );
        }
      } else if (e.target.classList.contains("demote-extra-btn")) {
        const key =
          e.target.dataset.itemKey ||
          (e.target.dataset.filePath ? `extra:${e.target.dataset.filePath}` : "");
        if (key) {
          saveItemAnnotation(
            key,
            { manual_status: null },
            "Returned document to Additional Uploads."
          );
        }
      } else if (e.target.classList.contains("toggle-note-btn")) {
        const editor = e.target.closest("td")?.querySelector(".inline-note-editor");
        if (editor) editor.classList.toggle("hidden");
      } else if (e.target.classList.contains("save-note-btn")) {
        const key = e.target.dataset.itemKey;
        const editor = e.target.closest("td")?.querySelector(".inline-note-editor");
        const noteText = editor ? editor.querySelector("textarea").value : "";
        saveItemAnnotation(key, { preparer_note: noteText });
      }
    });
  }

  function init() {
    const savedActor = localStorage.getItem(ACTOR_STORAGE_KEY) || "";
    $("actorInput").value = savedActor;
    state.actor = savedActor;
    state.taxYear = $("taxYearSelect").value;
    state.pageSize = $("pageSizeSelect").value;

    bindEvents();

    // Support direct deep-linking via URL hash (#client=15&year=2026)
    const hash = window.location.hash.replace(/^#/, "");
    if (hash) {
      const params = new URLSearchParams(hash);
      const qboId = params.get("client");
      const yr = params.get("year");
      if (yr) {
        state.taxYear = yr;
        $("taxYearSelect").value = yr;
      }
      if (qboId) {
        openClientView(qboId, false);
        return;
      }
    }

    loadRoster(true);
  }

  document.addEventListener("DOMContentLoaded", init);
})();