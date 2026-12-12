/* /var/www/tarrantadvisors/js/uber.js
   Vanilla ES6 frontend controller for Tax Workpaper Portal. */

(() => {
  "use strict";

  const CGI_BASE = "/cgi";
  const ACTOR_STORAGE_KEY = "ta_uber_actor_initials";
  const BU_SYNC_CHANNEL = "ta_uber_bu_sync";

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
    buEditor: {
      isOpen: false,
      qboId: "",
      taxYear: "",
      itemKey: "",
      relPath: "",
      spUniqueId: "",
      sha256: "",
      checklistLabel: "",
      minedNuggets: [],
      existingRecipeRow: null,
      previewObjectUrl: null,
      activeTab: "original",
      isArchived: false,
    },
  };

  let buChannel = null;
  try {
    if ("BroadcastChannel" in window) {
      buChannel = new BroadcastChannel(BU_SYNC_CHANNEL);
    }
  } catch {
    buChannel = null;
  }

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

  function formatBucketLabel(bucket) {
    return String(bucket ?? "").replace(/_/g, " / ");
  }

  function buildExtraItemKey(filePath, page = null) {
    const pg = Number(page);
    if (Number.isInteger(pg) && pg > 0) {
      return `extra:${filePath}#p${pg}`;
    }
    return `extra:${filePath}`;
  }

  function buildBuTabUrl(qboId, taxYear, itemKey, relPath) {
    const params = new URLSearchParams({
      client: qboId,
      year: taxYear,
      key: itemKey,
      path: relPath,
    });
    return `${window.location.pathname}#bu&${params.toString()}`;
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

  function renderBuActionButton(itemKey, relPath, buRecipe, isArchived = false) {
    if (!relPath || relPath.includes(" -> ")) {
      return "";
    }
    const hasRecipe = Boolean(buRecipe);
    const isStale = hasRecipe && buRecipe.freshness === "STALE_SHA";
    const isMissing = hasRecipe && buRecipe.freshness === "MISSING_FILE";
    const isExcluded = hasRecipe && !buRecipe.is_included;

    let btnClass = "btn btn-xs bu-open-btn";
    let label = "+ BU Detail";
    if (hasRecipe) {
      if (isMissing || isStale) {
        btnClass += " bu-btn-warn";
        label = isMissing ? "BU: Missing" : "BU: Stale";
      } else if (isExcluded) {
        btnClass += " bu-btn-muted";
        label = "BU: Excluded";
      } else {
        btnClass += " bu-btn-active";
        label = isArchived ? "View BU" : "BU Saved ✓";
      }
    } else if (isArchived) {
      return "";
    }

    return ` <button type="button" class="${btnClass}" data-item-key="${escapeHtml(
      itemKey
    )}" data-rel-path="${escapeHtml(relPath)}" title="Open Backup Detail PDF editor in a new tab">${escapeHtml(
      label
    )}</button>`;
  }

  function renderFileLinksHtml(
    files,
    isSuperseded = false,
    itemKey = "",
    isArchived = false
  ) {
    if (!Array.isArray(files) || files.length === 0) {
      return '<span class="muted">—</span>';
    }
    return files
      .map((f) => {
        const label = f.page ? `${f.rel_path} (p. ${f.page})` : f.rel_path;
        const cls = isSuperseded ? "doc-link superseded-link" : "doc-link";
        const linkPart = f.sp_url
          ? `<a class="${cls}" href="${escapeHtml(
              f.sp_url
            )}" target="_blank" rel="noopener">${escapeHtml(label)}</a>`
          : `<span class="${cls}">${escapeHtml(label)}</span>`;
        const buBtn =
          !isSuperseded && itemKey
            ? renderBuActionButton(itemKey, f.rel_path, f.bu_recipe, isArchived)
            : "";
        return `${linkPart}${buBtn}`;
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
      const data = await apiGet("uberapp_roster.cgi", { tax_year: state.taxYear });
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
    $("buView").classList.add("hidden");
    $("mainContainer").classList.remove("hidden");
    $("taxYearControlWrap").classList.remove("hidden");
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
      const data = await apiGet("uberapp_client.cgi", {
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

  async function openBuBinderPreview() {
    const c = state.activeClient;
    if (!c) return;

    const buCount = Number((c.workflow || {}).bu_included_count || 0);
    if (buCount <= 0) {
      showToast("No included Backup Detail (BU) artifacts to preview.");
      return;
    }

    const btn = $("buBinderCountBadge");
    if (btn) btn.disabled = true;

    try {
      const params = new URLSearchParams({
        qbo_id: String(c.qbo_id),
        tax_year: String(c.tax_year),
      });
      const actor = ($("actorInput").value || "").trim();
      if (actor) {
        params.set("actor", actor);
      }

      const resp = await fetch(`${CGI_BASE}/uberapp_bu_binder.cgi?${params.toString()}`, {
        cache: "no-store",
      });
      const contentType = (resp.headers.get("Content-Type") || "").toLowerCase();
      if (!resp.ok || !contentType.includes("application/pdf")) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `HTTP ${resp.status}`);
      }

      const blob = await resp.blob();
      const blobUrl = URL.createObjectURL(blob);
      const win = window.open(blobUrl, "_blank", "noopener");
      if (!win) {
        URL.revokeObjectURL(blobUrl);
        showToast("Popup blocked: allow popups to view the BU binder preview.");
      } else {
        setTimeout(() => URL.revokeObjectURL(blobUrl), 60000);
      }
    } catch (err) {
      showToast(`Binder preview failed: ${err.message}`);
    } finally {
      if (btn && Number(((state.activeClient || {}).workflow || {}).bu_included_count || 0) > 0) {
        btn.disabled = false;
      }
    }
  }

  function renderClientView() {
    const c = state.activeClient;
    if (!c) return;

    const wf = c.workflow || {};
    const isArchived = wf.lifecycle_stage === "Filed_Archived";
    const buCount = Number(wf.bu_included_count || 0);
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

    const buBadge = $("buBinderCountBadge");
    if (buBadge) {
      buBadge.textContent = `BU Binder: ${buCount}`;
      buBadge.className =
        buCount > 0 ? "btn btn-sm badge badge-startable" : "btn btn-sm badge badge-muted";
      buBadge.disabled = buCount <= 0;
      buBadge.title =
        buCount > 0
          ? `Preview compiled BU binder (${buCount} included artifact${buCount === 1 ? "" : "s"})`
          : "No included Backup Detail (BU) artifacts to preview";
    }

    // Archived lock banner
    const archBanner = $("clientArchivedBanner");
    if (isArchived) {
      const spLink = wf.archived_sp_url
        ? `<a class="btn btn-sm btn-primary" href="${escapeHtml(
            wf.archived_sp_url
          )}" target="_blank" rel="noopener">Open Archived Workpaper in SharePoint</a>`
        : "";
      const buLink = wf.bu_archived_sp_url
        ? ` <a class="btn btn-sm" href="${escapeHtml(
            wf.bu_archived_sp_url
          )}" target="_blank" rel="noopener">Open BU Detail Binder (PDF)</a>`
        : "";
      archBanner.innerHTML = `
        <div>
          <strong>Locked Historical Record:</strong> Archived by <strong>${escapeHtml(
            wf.archived_by || "Staff"
          )}</strong> on ${formatShortDate(wf.archived_at)} (${escapeHtml(
        wf.archived_rel_path || ""
      )}).
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">${spLink}${buLink}</div>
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
              ${renderFileLinksHtml(s.matched_files, false, itemKey, isArchived)}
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
        const buBtn = renderBuActionButton(
          itemKey,
          ex.file_path,
          ex.bu_recipe,
          isArchived
        );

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
              <span class="doc-type-tag">${escapeHtml(formatBucketLabel(ex.preparer_bucket))}</span>
              ${flagHtml}
            </td>
            <td>${fileLink}${buBtn}</td>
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
  // DEDICATED TAB BACKUP DETAIL (BU) RECIPE EDITOR
  // ===========================================================================
  function _revokePreviewUrl() {
    if (state.buEditor.previewObjectUrl) {
      URL.revokeObjectURL(state.buEditor.previewObjectUrl);
      state.buEditor.previewObjectUrl = null;
    }
  }

  function _setBuViewError(msg) {
    const el = $("buViewError");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function _setBuStickyWarning(msg) {
    const el = $("buStickyWarningBanner");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function _findBuTargetContext(clientData, itemKey, relPath) {
    if (!clientData) return null;

    for (const s of clientData.checklist_slots || []) {
      const isPromoted =
        (s.origin === "manual_promoted" || s.origin === "auto_promoted") &&
        Boolean(s.promoted_from_path);
      const promotedPage =
        Array.isArray(s.matched_files) && s.matched_files[0]
          ? s.matched_files[0].page
          : null;
      const slotKey = isPromoted
        ? buildExtraItemKey(s.promoted_from_path, promotedPage)
        : `slot:${s.slot_index}`;

      if (slotKey === itemKey || `slot:${s.slot_index}` === itemKey) {
        const mf =
          (s.matched_files || []).find((f) => f.rel_path === relPath) ||
          (s.matched_files || [])[0] ||
          {};
        const docType = String(s.expected_doc_type || "").toUpperCase();
        const fileStem = relPath.split("/").pop().replace(/\.[^.]+$/, "");
        return {
          itemKey,
          relPath,
          page: mf.page || null,
          spUniqueId: mf.sp_unique_id || "",
          sha256: mf.sha256 || "",
          checklistLabel: docType
            ? `${docType}: ${s.checklist_text || ""}`
            : s.checklist_text || fileStem,
          defaultBookmarkTitle: `${Number(s.slot_index) + 1}. ${
            docType || "Doc"
          } — ${fileStem}`,
          defaultSortOrder: (Number(s.slot_index) + 1) * 10,
          minedNuggets: s.mined_nuggets || [],
          existingRecipeRow: mf.bu_recipe || null,
        };
      }
    }

    for (const ex of clientData.extra_uploads || []) {
      const exKey = buildExtraItemKey(ex.file_path, ex.page);
      if (exKey === itemKey && ex.file_path === relPath) {
        const fileStem = relPath.split("/").pop().replace(/\.[^.]+$/, "");
        return {
          itemKey,
          relPath,
          page: ex.page || null,
          spUniqueId: ex.sp_unique_id || "",
          sha256: ex.sha256 || "",
          checklistLabel: ex.detected_summary || fileStem,
          defaultBookmarkTitle: fileStem,
          defaultSortOrder: 1000,
          minedNuggets: ex.mined_nuggets || [],
          existingRecipeRow: ex.bu_recipe || null,
        };
      }
    }

    return null;
  }

  function _renderStickyNoteRows(notes) {
    const listEl = $("buStickyNotesList");
    const items = Array.isArray(notes) ? notes : [];
    if (items.length === 0) {
      listEl.innerHTML = "";
      return;
    }
    listEl.innerHTML = items
      .map(
        (sn, idx) => `
        <div class="bu-sticky-row" data-idx="${idx}" style="flex-wrap:wrap;gap:6px;">
          <input type="number" class="bu-sn-page" min="1" value="${Number(
            sn.page || 1
          )}" title="Source page number" style="width:52px;">
          <select class="bu-sn-corner" title="Corner placement" style="flex:1;min-width:0;">
            <option value="top-right" ${
              (sn.corner || "top-right") === "top-right" ? "selected" : ""
            }>Top-Right</option>
            <option value="bottom-right" ${
              sn.corner === "bottom-right" ? "selected" : ""
            }>Bottom-Right</option>
            <option value="top-left" ${
              sn.corner === "top-left" ? "selected" : ""
            }>Top-Left</option>
            <option value="bottom-left" ${
              sn.corner === "bottom-left" ? "selected" : ""
            }>Bottom-Left</option>
          </select>
          <button type="button" class="btn btn-xs bu-sn-remove" title="Remove note">&times;</button>
          <textarea class="bu-sn-text" rows="2" maxlength="1000" placeholder="Sticky note text..." style="flex:1 1 100%;min-width:0;box-sizing:border-box;font-family:inherit;font-size:12px;padding:4px 6px;border:1px solid var(--border);border-radius:4px;resize:vertical;">${escapeHtml(
            sn.text || ""
          )}</textarea>
        </div>
      `
      )
      .join("");
  }

  function _collectRecipeFromForm() {
    const stickyNotes = [];
    document.querySelectorAll("#buStickyNotesList .bu-sticky-row").forEach((row) => {
      const pg = Number(row.querySelector(".bu-sn-page")?.value || 1);
      const corner = row.querySelector(".bu-sn-corner")?.value || "top-right";
      const text = (row.querySelector(".bu-sn-text")?.value || "").trim();
      if (text) {
        stickyNotes.push({
          page: Number.isInteger(pg) && pg >= 1 ? pg : 1,
          corner,
          text,
        });
      }
    });

    const existingRecipe =
      (state.buEditor.existingRecipeRow && state.buEditor.existingRecipeRow.recipe) || {};
    const bannerEl = $("buBannerEnabledCheckbox");
    const bannerEnabled = bannerEl
      ? bannerEl.checked
      : existingRecipe.banner && existingRecipe.banner.enabled !== undefined
      ? Boolean(existingRecipe.banner.enabled)
      : true;

    const incPage1El = $("buIncludePage1Checkbox");
    const includePage1 = incPage1El
      ? incPage1El.checked
      : Boolean(existingRecipe.include_page_1);

    return {
      version: 1,
      pages: ($("buPagesInput").value || "").trim(),
      include_page_1: includePage1,
      rotate: Number(existingRecipe.rotate) || 0,
      banner: {
        enabled: bannerEnabled,
        show_checklist_item: bannerEnabled,
        show_nuggets: bannerEnabled,
        note: ($("buBannerNoteInput").value || "").trim(),
      },
      highlights:
        existingRecipe.highlights && typeof existingRecipe.highlights === "object"
          ? existingRecipe.highlights
          : {
              highlight_mined: false,
              mined_terms: [],
              extra_terms: [],
            },
      sticky_notes: stickyNotes,
    };
  }

  function _setViewerTab(tabName) {
    state.buEditor.activeTab = tabName;
    $("buTabOriginalBtn").classList.toggle("active", tabName === "original");
    $("buTabPreviewBtn").classList.toggle("active", tabName === "preview");
  }

  function loadOriginalSourceIntoIframe() {
    const ed = state.buEditor;
    if (!ed.qboId || !ed.relPath) return;

    _setViewerTab("original");
    _setBuStickyWarning("");
    $("buPageCountBadge").textContent = "Loading source document...";

    const params = new URLSearchParams({
      qbo_id: ed.qboId,
      tax_year: ed.taxYear,
      rel_path: ed.relPath,
    });
    if (ed.spUniqueId) params.set("sp_unique_id", ed.spUniqueId);
    if (ed.sha256) params.set("sha256", ed.sha256);

    $("buPdfIframe").src = `${CGI_BASE}/uberapp_file_stream.cgi?${params.toString()}`;
    $("buPageCountBadge").textContent = "Viewing original source";
  }

  async function runBuPreview() {
    const ed = state.buEditor;
    if (!ed.qboId || !ed.relPath) return;

    _setBuViewError("");
    _setBuStickyWarning("");
    _setViewerTab("preview");
    $("buPageCountBadge").textContent = "Rendering preview...";
    $("buPreviewBtn").disabled = true;

    try {
      const recipe = _collectRecipeFromForm();
      const resp = await fetch(`${CGI_BASE}/uberapp_bu_preview.cgi`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          qbo_id: ed.qboId,
          tax_year: ed.taxYear,
          item_key: ed.itemKey,
          rel_path: ed.relPath,
          sp_unique_id: ed.spUniqueId,
          sha256: ed.sha256,
          actor: ($("actorInput").value || "").trim(),
          checklist_label: ed.checklistLabel,
          mined_nuggets: ed.minedNuggets,
          recipe,
        }),
      });

      const contentType = (resp.headers.get("Content-Type") || "").toLowerCase();
      if (!resp.ok || !contentType.includes("application/pdf")) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `HTTP ${resp.status}`);
      }

      const srcPages = resp.headers.get("X-BU-Source-Pages") || "?";
      const outPages = resp.headers.get("X-BU-Output-Pages") || "?";
      const stickyWarn = resp.headers.get("X-BU-Sticky-Warnings") || "";

      const blob = await resp.blob();
      _revokePreviewUrl();
      ed.previewObjectUrl = URL.createObjectURL(blob);
      $("buPdfIframe").src = ed.previewObjectUrl;
      $("buPageCountBadge").textContent = `Preview: ${outPages} of ${srcPages} page(s)`;
      if (stickyWarn) {
        _setBuStickyWarning(stickyWarn);
      }
    } catch (err) {
      _setBuViewError(`Preview failed: ${err.message}`);
      $("buPageCountBadge").textContent = "Preview failed";
    } finally {
      $("buPreviewBtn").disabled = false;
    }
  }

  async function openBuTabPage(qboId, taxYear, itemKey, relPath) {
    $("mainContainer").classList.add("hidden");
    $("taxYearControlWrap").classList.add("hidden");
    $("buView").classList.remove("hidden");
    _setBuViewError("");
    _setBuStickyWarning("");

    const fileName = relPath.split("/").pop() || relPath;
    document.title = `BU Detail — ${fileName}`;
    $("buViewTitle").textContent = `Backup Detail — ${fileName}`;
    $("buViewSubhead").textContent = "Loading document metadata...";

    try {
      const clientData = await apiGet("uberapp_client.cgi", {
        qbo_id: qboId,
        tax_year: taxYear,
      });
      state.activeClient = clientData;

      const target = _findBuTargetContext(clientData, itemKey, relPath);
      if (!target) {
        _setBuViewError("Unable to locate source file metadata for BU editor.");
        return;
      }

      const isArchived = (clientData.workflow || {}).lifecycle_stage === "Filed_Archived";
      const existingRow = target.existingRecipeRow;
      const savedRecipe = existingRow && existingRow.recipe ? existingRow.recipe : null;

      state.buEditor = {
        isOpen: true,
        qboId: String(qboId),
        taxYear: String(taxYear),
        itemKey: target.itemKey,
        relPath: target.relPath,
        spUniqueId: target.spUniqueId,
        sha256: target.sha256,
        checklistLabel: target.checklistLabel,
        minedNuggets: target.minedNuggets,
        existingRecipeRow: existingRow,
        previewObjectUrl: null,
        activeTab: "original",
        isArchived,
      };

      $("buViewSubhead").textContent = `${clientData.client_name} (${taxYear})  •  ${target.checklistLabel}  •  Source: ${target.relPath}`;

      const freshBadge = $("buFreshnessBadge");
      if (existingRow && existingRow.freshness) {
        freshBadge.textContent = existingRow.freshness;
        freshBadge.className =
          existingRow.freshness === "CURRENT"
            ? "badge badge-ready"
            : "badge badge-blocked";
        freshBadge.classList.remove("hidden");
      } else {
        freshBadge.classList.add("hidden");
      }

      $("buIncludeCheckbox").checked = existingRow ? Boolean(existingRow.is_included) : true;
      $("buBookmarkTitleInput").value = existingRow
        ? existingRow.bookmark_title || target.defaultBookmarkTitle
        : target.defaultBookmarkTitle;
      $("buSortOrderInput").value = existingRow
        ? Number(existingRow.sort_order ?? target.defaultSortOrder)
        : target.defaultSortOrder;

      $("buPagesInput").value = savedRecipe
        ? savedRecipe.pages || ""
        : target.page
        ? String(target.page)
        : "";
      if ($("buIncludePage1Checkbox")) {
        $("buIncludePage1Checkbox").checked = savedRecipe
          ? Boolean(savedRecipe.include_page_1)
          : false;
      }

      const bannerCfg = (savedRecipe && savedRecipe.banner) || {};
      if ($("buBannerEnabledCheckbox")) {
        $("buBannerEnabledCheckbox").checked =
          bannerCfg.enabled !== undefined ? Boolean(bannerCfg.enabled) : true;
      }
      $("buBannerNoteInput").value = bannerCfg.note || "";

      _renderStickyNoteRows((savedRecipe && savedRecipe.sticky_notes) || []);

      // Toggle read-only vs editable controls
      document
        .querySelectorAll(
          "#buView .bu-controls-pane input, #buView .bu-controls-pane select, #buView .bu-controls-pane textarea, #buAddStickyNoteBtn"
        )
        .forEach((el) => {
          el.disabled = isArchived;
        });
      $("buSaveBtn").classList.toggle("hidden", isArchived);
      $("buDeleteBtn").classList.toggle("hidden", isArchived || !existingRow);

      if (existingRow) {
        runBuPreview();
      } else {
        loadOriginalSourceIntoIframe();
      }
    } catch (err) {
      _setBuViewError(`Failed to load document: ${err.message}`);
    }
  }

  function closeBuTab() {
    _revokePreviewUrl();
    const { qboId, taxYear } = state.buEditor;
    state.buEditor.isOpen = false;
    $("buPdfIframe").src = "about:blank";
    window.close();
    // Fallback if browser blocks window.close() on direct navigation
    if (qboId) {
      state.taxYear = taxYear || state.taxYear;
      $("taxYearSelect").value = state.taxYear;
      document.title = "Tax Workpaper Portal";
      openClientView(qboId, true);
    }
  }

  function _notifyParentClientTab(qboId, taxYear) {
    if (buChannel) {
      try {
        buChannel.postMessage({
          type: "bu_updated",
          qbo_id: String(qboId),
          tax_year: String(taxYear),
        });
      } catch {
        // Ignore broadcast errors
      }
    }
  }

  async function saveBuRecipe() {
    const actor = requireActor();
    const ed = state.buEditor;
    if (!actor || !ed.isOpen) return;

    _setBuViewError("");
    $("buSaveBtn").disabled = true;

    try {
      const recipe = _collectRecipeFromForm();
      await apiPost("uberapp_bu_save.cgi", {
        action: "upsert",
        qbo_id: ed.qboId,
        tax_year: ed.taxYear,
        item_key: ed.itemKey,
        rel_path: ed.relPath,
        actor,
        bookmark_title: ($("buBookmarkTitleInput").value || "").trim(),
        sort_order: Number($("buSortOrderInput").value || 10),
        is_included: $("buIncludeCheckbox").checked ? 1 : 0,
        source_sha256: ed.sha256,
        source_sp_unique_id: ed.spUniqueId,
        recipe,
      });
      ed.existingRecipeRow = { recipe };
      $("buDeleteBtn").classList.remove("hidden");
      showToast("Saved Backup Detail (BU) recipe.");
      _notifyParentClientTab(ed.qboId, ed.taxYear);
    } catch (err) {
      _setBuViewError(`Save failed: ${err.message}`);
    } finally {
      $("buSaveBtn").disabled = false;
    }
  }

  async function deleteBuRecipe() {
    const actor = requireActor();
    const ed = state.buEditor;
    if (!actor || !ed.isOpen) return;

    const confirmed = window.confirm(
      `Remove the Backup Detail recipe for ${ed.relPath}?\n\nThe original SharePoint file will not be modified.`
    );
    if (!confirmed) return;

    _setBuViewError("");
    $("buDeleteBtn").disabled = true;

    try {
      await apiPost("uberapp_bu_save.cgi", {
        action: "delete",
        qbo_id: ed.qboId,
        tax_year: ed.taxYear,
        item_key: ed.itemKey,
        rel_path: ed.relPath,
        actor,
      });
      ed.existingRecipeRow = null;
      $("buDeleteBtn").classList.add("hidden");
      showToast("Removed Backup Detail recipe.");
      _notifyParentClientTab(ed.qboId, ed.taxYear);
      loadOriginalSourceIntoIframe();
    } catch (err) {
      _setBuViewError(`Delete failed: ${err.message}`);
    } finally {
      $("buDeleteBtn").disabled = false;
    }
  }

  // ===========================================================================
  // MUTATION HANDLERS (ANNOTATE, PROMOTE/DEMOTE, REFRESH, ARCHIVE)
  // ===========================================================================
  async function saveItemAnnotation(itemKey, patchObj, successMsg = "Saved workpaper annotation.") {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      await apiPost("uberapp_annotate.cgi", {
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
      await apiPost("uberapp_annotate.cgi", {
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
      const res = await apiPost("uberapp_refresh.cgi", {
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

    const buCount = Number((state.activeClient.workflow || {}).bu_included_count || 0);
    const buLine =
      buCount > 0
        ? `\n• Compiles ${buCount} Backup Detail recipe(s) into _TA_BU_Detail_${state.activeClient.tax_year}.pdf`
        : "";

    const confirmed = window.confirm(
      `Freeze and archive ${state.activeClient.client_name} (${state.activeClient.tax_year})?\n\n` +
        `• Writes _TA_Workpaper_Summary_${state.activeClient.tax_year}.html to SharePoint` +
        `${buLine}\n• Locks this tax year against further edits.`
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
      if (state.activeClient && !state.buEditor.isOpen) {
        openClientView(state.activeClient.qbo_id, true);
      } else if (!state.buEditor.isOpen) {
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
    $("buBinderCountBadge").addEventListener("click", openBuBinderPreview);
    $("archiveReturnBtn").addEventListener("click", archiveClientReturn);

    $("slotStatusFilter").addEventListener("change", (e) => {
      state.slotFilter = e.target.value;
      renderSlotsTable();
    });

    $("extraBucketTabs").addEventListener("click", (e) => {
      const btn = e.target.closest(".bucket-tab");
      if (!btn) return;
      document.querySelectorAll("#extraBucketTabs .bucket-tab").forEach((b) => b.classList.remove("active"));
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
      if (e.target.classList.contains("bu-open-btn")) {
        if (!state.activeClient) return;
        const url = buildBuTabUrl(
          state.activeClient.qbo_id,
          state.activeClient.tax_year,
          e.target.dataset.itemKey,
          e.target.dataset.relPath
        );
        window.open(url, "_blank", "noopener");
      } else if (e.target.classList.contains("promote-extra-btn")) {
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

    // BU Recipe Editor Tab bindings
    $("buCloseTabBtn").addEventListener("click", closeBuTab);
    $("buTabOriginalBtn").addEventListener("click", loadOriginalSourceIntoIframe);
    $("buTabPreviewBtn").addEventListener("click", runBuPreview);
    $("buPreviewBtn").addEventListener("click", runBuPreview);
    $("buSaveBtn").addEventListener("click", saveBuRecipe);
    $("buDeleteBtn").addEventListener("click", deleteBuRecipe);

    $("buAddStickyNoteBtn").addEventListener("click", () => {
      const current = _collectRecipeFromForm().sticky_notes || [];
      const firstPageMatch = ($("buPagesInput").value || "").match(/\d+/);
      const defaultPg = firstPageMatch ? Number(firstPageMatch[0]) : 1;
      current.push({ page: defaultPg, corner: "top-right", text: "" });
      _renderStickyNoteRows(current);
      const inputs = document.querySelectorAll("#buStickyNotesList .bu-sn-text");
      if (inputs.length > 0) inputs[inputs.length - 1].focus();
    });

    $("buStickyNotesList").addEventListener("click", (e) => {
      if (e.target.classList.contains("bu-sn-remove")) {
        const row = e.target.closest(".bu-sticky-row");
        if (row) row.remove();
        if (!document.querySelector("#buStickyNotesList .bu-sticky-row")) {
          _renderStickyNoteRows([]);
        }
      }
    });

    // Cross-tab sync: refresh main client view when a BU tab saves/deletes a recipe
    if (buChannel) {
      buChannel.addEventListener("message", (ev) => {
        const msg = ev.data || {};
        if (
          msg.type === "bu_updated" &&
          !state.buEditor.isOpen &&
          state.activeClient &&
          String(state.activeClient.qbo_id) === String(msg.qbo_id) &&
          String(state.activeClient.tax_year) === String(msg.tax_year)
        ) {
          openClientView(state.activeClient.qbo_id, false);
        }
      });
    }
  }

  function init() {
    const savedActor = localStorage.getItem(ACTOR_STORAGE_KEY) || "";
    $("actorInput").value = savedActor;
    state.actor = savedActor;
    state.taxYear = $("taxYearSelect").value;
    state.pageSize = $("pageSizeSelect").value;

    bindEvents();

    // Support direct deep-linking via URL hash (#bu&... or #client=15&year=2026)
    const hash = window.location.hash.replace(/^#/, "");
    if (hash.startsWith("bu&") || hash.startsWith("bu?")) {
      const params = new URLSearchParams(hash.slice(3));
      const qboId = params.get("client");
      const yr = params.get("year") || state.taxYear;
      const itemKey = params.get("key") || "";
      const relPath = params.get("path") || "";
      if (yr) {
        state.taxYear = yr;
        $("taxYearSelect").value = yr;
      }
      if (qboId && itemKey && relPath) {
        openBuTabPage(qboId, yr, itemKey, relPath);
        return;
      }
    } else if (hash) {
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