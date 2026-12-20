/* /var/www/tarrantadvisors/js/uber.js
   Vanilla ES6 frontend controller for BU Portal. */

(() => {
  "use strict";

  const CGI_BASE = "/cgi";
  const ACTOR_STORAGE_KEY = "ta_uber_actor_initials";
  const BU_SYNC_CHANNEL = "ta_uber_bu_sync";

  const TA_DISPOSITIONS = [
    "Assess",
    "Keep",
    "Skip",
  ];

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
    wpSearchQuery: "",
    taDispositionFilter: "ALL",
    hideIgnored: false,
    wpSortCol: "checklist_num",
    wpSortDir: "asc",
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
    binderEditor: {
      isOpen: false,
      qboId: "",
      taxYear: "",
      orderedItems: [],
      binderNote: "",
      previewObjectUrl: null,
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

  function normalizeHttpUrl(rawUrl) {
    const val = String(rawUrl ?? "").trim();
    if (!val || /[\x00-\x1f\x7f]/.test(val)) return "";
    try {
      const parsed = new URL(val);
      return (parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.hostname
        ? val
        : "";
    } catch {
      return "";
    }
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

  function normalizePositiveChecklistNum(rawVal) {
    if (rawVal === null || rawVal === undefined || rawVal === "") return null;
    if (typeof rawVal === "boolean") return null;
    const str = String(rawVal).trim();
    if (!/^[1-9]\d*$/.test(str)) return null;
    const n = Number(str);
    return Number.isSafeInteger(n) && n > 0 ? n : null;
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

  function buildBinderTabUrl(qboId, taxYear) {
    const params = new URLSearchParams({
      client: qboId,
      year: taxYear,
    });
    return `${window.location.pathname}#binder&${params.toString()}`;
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

  function setAssignPopoverOpen(open) {
    const btn = $("assignToggleBtn");
    const popover = $("assignPopover");
    if (!btn || !popover) return;
    const isOpen = Boolean(open);
    popover.classList.toggle("hidden", !isOpen);
    btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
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

  function renderAiDispositionBadge(disp) {
    const cls =
      disp === "Include"
        ? "badge-ready"
        : disp === "Partial"
        ? "badge-startable"
        : disp === "Ignore"
        ? "badge-muted"
        : "badge-blocked";
    return `<span class="badge ${cls}">${escapeHtml(disp)}</span>`;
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
    return `
      <details class="nuggets-details">
        <summary class="nuggets-summary">Details (${nuggets.length})</summary>
        <div class="nuggets-row">${pills}</div>
      </details>
    `;
  }

  // ===========================================================================
  // ROSTER SORTING & PAGINATION HELPERS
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
        const blockers = row.readiness_tier === "Blocked" ? -(row.blocker_count || 0) : 0;
        return rank * 1000 + blockers;
      }
      case "checklist": {
        if (row.readiness_tier === "Not_Scanned" || !row.total_slots) {
          return null;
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
      const data = await apiGet("uber_api_roster.cgi", { tax_year: state.taxYear });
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

    const isAll = state.pageSize === "ALL";
    const pageSizeNum = isAll ? Math.max(totalItems, 1) : Number(state.pageSize);
    state.totalPages = Math.max(1, Math.ceil(totalItems / pageSizeNum));

    if (state.currentPage > state.totalPages) {
      state.currentPage = state.totalPages;
    }

    const startIdx = isAll ? 0 : (state.currentPage - 1) * pageSizeNum;
    const endIdx = isAll ? totalItems : Math.min(startIdx + pageSizeNum, totalItems);
    const pageRows = sorted.slice(startIdx, endIdx);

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
  // VIEW 2: SINGLE-CLIENT MERGED WORKPAPER VIEW
  // ===========================================================================
  async function openClientView(qboId, pushHash = true) {
    showGlobalError("");
    setAssignPopoverOpen(false);
    $("buView").classList.add("hidden");
    $("binderView").classList.add("hidden");
    $("mainContainer").classList.remove("hidden");
    $("taxYearControlWrap").classList.remove("hidden");
    $("rosterView").classList.add("hidden");
    $("clientView").classList.remove("hidden");
    $("clientTitle").textContent = `Loading QBO #${qboId}...`;
    $("clientTitle").removeAttribute("title");
    $("clientStatusBadge").innerHTML = "";
    $("workpaperTableBody").innerHTML =
      '<tr><td colspan="8" class="muted">Loading workpaper details...</td></tr>';

    if (pushHash) {
      window.location.hash = `client=${encodeURIComponent(qboId)}&year=${encodeURIComponent(
        state.taxYear
      )}`;
    }

    try {
      const data = await apiGet("uber_api_client.cgi", {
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
    setAssignPopoverOpen(false);
    state.activeClient = null;
    window.location.hash = "";
    $("clientView").classList.add("hidden");
    $("rosterView").classList.remove("hidden");
    loadRoster(false);
  }

  function openBuBinderEditorTab() {
    const c = state.activeClient;
    if (!c) return;

    const buCount = Number((c.workflow || {}).bu_included_count || 0);
    if (buCount <= 0) {
      showToast("No included Backup Detail (BU) artifacts to configure.");
      return;
    }

    const url = buildBinderTabUrl(c.qbo_id, c.tax_year);
    window.open(url, "_blank");
  }

  function renderClientView() {
    const c = state.activeClient;
    if (!c) return;

    const wf = c.workflow || {};
    const isArchived = wf.lifecycle_stage === "Filed_Archived";
    const buCount = Number(wf.bu_included_count || 0);
    const clientLogUrl = normalizeHttpUrl(wf.client_log_url);

    const titleEl = $("clientTitle");
    titleEl.textContent = `${c.client_name} (QBO #${c.qbo_id})`;
    if (c.sp_folder) {
      titleEl.title = `SharePoint Folder: ${c.sp_folder}`;
    } else {
      titleEl.removeAttribute("title");
    }

    const statusBadgeEl = $("clientStatusBadge");
    if (statusBadgeEl) {
      statusBadgeEl.innerHTML = isArchived
        ? '<span class="badge badge-archived">Filed &amp; Archived</span>'
        : renderReadinessBadge(wf.readiness_tier, wf.blocker_count);
    }

    const scanTooltip = [
      `Last Scanned: ${formatShortDate(wf.last_scanned_at)}`,
      `Last OpenAI Scan: ${formatShortDate(wf.last_openai_scan_at)}`,
      `Latest Client File: ${formatShortDate(wf.last_client_upload_at)}`,
    ].join(" | ");

    const metaParts = [
      `<span title="${escapeHtml(scanTooltip)}">Scanned ${escapeHtml(
        formatShortDate(wf.last_scanned_at)
      )}</span>`,
    ];
    if (clientLogUrl) {
      metaParts.push(
        `<a class="doc-link" href="${escapeHtml(
          clientLogUrl
        )}" target="_blank" rel="noopener">Client Log</a>`
      );
    }
    if (c.checklist_source === "synthetic") {
      metaParts.push('<span class="badge badge-muted">New Client Baseline</span>');
    }
    $("clientMeta").innerHTML = metaParts.join('<span>&bull;</span>');

    const buBadge = $("buBinderCountBadge");
    if (buBadge) {
      buBadge.textContent = `BU Binder: ${buCount}`;
      buBadge.className =
        buCount > 0
          ? "btn btn-sm bu-binder-btn bu-binder-active"
          : "btn btn-sm bu-binder-btn bu-binder-muted";
      buBadge.disabled = buCount <= 0;
      buBadge.title =
        buCount > 0
          ? `Open Master BU Binder Recipe Editor (${buCount} included artifact${buCount === 1 ? "" : "s"})`
          : "No included Backup Detail (BU) artifacts to preview";
    }

    const archBanner = $("clientArchivedBanner");
    if (isArchived) {
      setAssignPopoverOpen(false);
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

    const errBanner = $("clientErrorBanner");
    if (wf.last_error) {
      errBanner.textContent = `Last Daemon Warning: ${wf.last_error}`;
      errBanner.classList.remove("hidden");
    } else {
      errBanner.classList.add("hidden");
    }

    $("clientExecSummary").textContent = c.executive_summary || "";

    renderWorkpaperTable();
  }

  function flattenClientWorkpaperRows(clientData) {
    if (!clientData) return [];
    const rows = [];

    for (const s of clientData.checklist_slots || []) {
      const ann = s.annotation || {};
      const slotNum = Number(s.slot_index) + 1;
      const itemKey = `slot:${s.slot_index}`;
      const formCat = s.expected_doc_type.trim();
      const aiDisp = s.ai_disposition;
      const aiNote = s.notes || "";
      const taDisp = ann.ta_disposition || "Assess";
      const taNote = ann.ta_note || "";
      const matchedFiles = Array.isArray(s.matched_files) ? s.matched_files : [];

      if (matchedFiles.length === 0) {
        rows.push({
          itemKey,
          checklistNum: slotNum,
          manualChecklistNum: null,
          formCategory: formCat,
          relPath: "",
          spUniqueId: "",
          displayName: "",
          sourceLabel: "—",
          spUrl: "",
          suggestedFilename: "",
          aiDisposition: aiDisp,
          aiNote,
          minedNuggets: s.mined_nuggets || [],
          taDisposition: taDisp,
          taNote,
          buIncluded: Boolean(ann.bu_included),
          buRecipe: null,
          canHaveBu: false,
        });
      } else {
        for (const mf of matchedFiles) {
          const rp = mf.rel_path || "";
          const label = mf.page ? `${rp} (p. ${mf.page})` : rp;
          const fileBuIncluded =
            mf.bu_recipe && mf.bu_recipe.is_included !== undefined
              ? Boolean(mf.bu_recipe.is_included)
              : Boolean(ann.bu_included);
          rows.push({
            itemKey,
            checklistNum: slotNum,
            manualChecklistNum: null,
            formCategory: formCat,
            relPath: rp,
            spUniqueId: mf.sp_unique_id || "",
            displayName: (mf.display_name || "").trim(),
            sourceLabel: label,
            spUrl: mf.sp_url || "",
            suggestedFilename: s.suggested_filename || "",
            aiDisposition: aiDisp,
            aiNote,
            minedNuggets: s.mined_nuggets || [],
            taDisposition: taDisp,
            taNote,
            buIncluded: fileBuIncluded,
            buRecipe: mf.bu_recipe || null,
            canHaveBu: Boolean(rp && !rp.includes(" -> ")),
          });
        }
      }
    }

    for (const ex of clientData.extra_uploads || []) {
      const ann = ex.annotation || {};
      const manualNum = normalizePositiveChecklistNum(ann.manual_checklist_num);
      const rp = ex.file_path || "";
      const itemKey = buildExtraItemKey(rp, ex.page);
      const label = ex.page ? `${rp} (p. ${ex.page})` : rp;
      const fileBuIncluded =
        ex.bu_recipe && ex.bu_recipe.is_included !== undefined
          ? Boolean(ex.bu_recipe.is_included)
          : Boolean(ann.bu_included);
      rows.push({
        itemKey,
        checklistNum: null,
        manualChecklistNum: manualNum,
        formCategory: formatBucketLabel(ex.preparer_bucket),
        relPath: rp,
        spUniqueId: ex.sp_unique_id || "",
        displayName: (ex.display_name || "").trim(),
        sourceLabel: label,
        spUrl: ex.sp_url || "",
        suggestedFilename: ex.suggested_filename || "",
        aiDisposition: ex.ai_disposition,
        aiNote: ex.detected_summary || "",
        minedNuggets: ex.mined_nuggets || [],
        taDisposition: ann.ta_disposition || "Assess",
        taNote: ann.ta_note || "",
        buIncluded: fileBuIncluded,
        buRecipe: ex.bu_recipe || null,
        canHaveBu: Boolean(rp && !rp.includes(" -> ")),
      });
    }

    return rows;
  }

  function buildChecklistNumOverlapMap(allRows) {
    const slotNums = new Set();
    const manualKeyCounts = new Map();

    for (const row of allRows) {
      if (row.checklistNum != null) {
        slotNums.add(Number(row.checklistNum));
      } else if (row.manualChecklistNum != null) {
        const n = Number(row.manualChecklistNum);
        manualKeyCounts.set(n, (manualKeyCounts.get(n) || 0) + 1);
      }
    }

    const warningsByKey = new Map();
    for (const row of allRows) {
      if (row.checklistNum != null || row.manualChecklistNum == null) continue;
      const n = Number(row.manualChecklistNum);
      const warnings = [];
      if (slotNums.has(n)) warnings.push(`Matches AI #${n}`);
      if ((manualKeyCounts.get(n) || 0) > 1) warnings.push(`Dup #${n}`);
      if (warnings.length > 0) {
        warningsByKey.set(row.itemKey, warnings.join(" · "));
      }
    }
    return warningsByKey;
  }

  function getWorkpaperSortValue(row, col) {
    switch (col) {
      case "checklist_num": {
        const effective = row.checklistNum ?? row.manualChecklistNum;
        return effective == null ? null : Number(effective);
      }
      case "form_category":
        return (row.formCategory || "").toLowerCase();
      case "source_file":
        return row.relPath ? (row.displayName || row.sourceLabel || "").toLowerCase() : null;
      case "ai_disposition":
        return (row.aiDisposition || "").toLowerCase();
      case "ai_note":
        return (row.aiNote || "").toLowerCase();
      case "ta_disposition":
        return (row.taDisposition || "Assess").toLowerCase();
      case "bu_recipe":
        return row.buIncluded ? 1 : 0;
      default:
        return "";
    }
  }

  function sortWorkpaperRows(rows) {
    const dir = state.wpSortDir === "desc" ? -1 : 1;
    return [...rows].sort((a, b) => {
      const valA = getWorkpaperSortValue(a, state.wpSortCol);
      const valB = getWorkpaperSortValue(b, state.wpSortCol);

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

      const numA = a.checklistNum ?? a.manualChecklistNum ?? 999999;
      const numB = b.checklistNum ?? b.manualChecklistNum ?? 999999;
      if (numA !== numB) return numA - numB;
      return (a.sourceLabel || "").localeCompare(b.sourceLabel || "");
    });
  }

  function updateWorkpaperSortHeaders() {
    document.querySelectorAll("#workpaperTable th.sortable").forEach((th) => {
      th.classList.remove("sort-asc", "sort-desc");
      if (th.dataset.wpSort === state.wpSortCol) {
        th.classList.add(state.wpSortDir === "desc" ? "sort-desc" : "sort-asc");
      }
    });
  }

  function renderChecklistNumCell(row, isArchived, overlapWarning = "") {
    if (row.checklistNum != null) {
      return `<strong>#${row.checklistNum}</strong>`;
    }

    const manualVal = row.manualChecklistNum != null ? String(row.manualChecklistNum) : "";
    if (isArchived) {
      return manualVal
        ? `<strong>#${escapeHtml(manualVal)}</strong>`
        : '<span class="muted">—</span>';
    }

    const warnAttr = overlapWarning
      ? ` title="${escapeHtml(overlapWarning)}" style="width:52px;text-align:center;border-color:#d97706;background:#fffbeb;"`
      : ' title="Manual checklist # (blank for —)" style="width:52px;text-align:center;"';

    const warnBadge = overlapWarning
      ? `<div class="muted" style="font-size:10px;color:#b45309;line-height:1.1;margin-top:2px;">${escapeHtml(
          overlapWarning
        )}</div>`
      : "";

    return `
      <input type="number" min="1" step="1" class="cell-input manual-num-input"
        data-item-key="${escapeHtml(row.itemKey)}"
        data-orig-num="${escapeHtml(manualVal)}"
        value="${escapeHtml(manualVal)}"
        placeholder="—"
        aria-label="Manual checklist number"${warnAttr}>
      ${warnBadge}
    `;
  }

  function renderSourceFileCell(row, isArchived = false) {
    if (!row.relPath) {
      return '<span class="muted">—</span>';
    }

    const hasAlias = Boolean(row.displayName);
    const linkText = hasAlias ? row.displayName : row.sourceLabel;
    const linkTitle = hasAlias ? `Original SharePoint file: ${row.sourceLabel}` : "";
    const titleAttr = linkTitle ? ` title="${escapeHtml(linkTitle)}"` : "";

    const linkHtml = row.spUrl
      ? `<a class="doc-link" href="${escapeHtml(
          row.spUrl
        )}" target="_blank" rel="noopener"${titleAttr}>${escapeHtml(linkText)}</a>`
      : `<span class="doc-link"${titleAttr}>${escapeHtml(linkText)}</span>`;

    if (isArchived || !row.spUniqueId) {
      return linkHtml;
    }

    const currentBase = row.relPath.split("/").pop() || "";
    const suggested = (row.suggestedFilename || "").trim();
    const hasSuggestion = Boolean(
      suggested &&
        suggested.toLowerCase() !== currentBase.toLowerCase() &&
        !row.relPath.includes(" -> ")
    );

    if (hasAlias) {
      const editBtn = `<button type="button" class="btn btn-xs alias-edit-btn" data-sp-unique-id="${escapeHtml(
        row.spUniqueId
      )}" data-display-name="${escapeHtml(
        row.displayName
      )}" title="Edit virtual display name">Edit</button>`;
      const clearBtn = `<button type="button" class="btn btn-xs btn-danger alias-clear-btn" data-sp-unique-id="${escapeHtml(
        row.spUniqueId
      )}" title="Reset to original SharePoint filename">&times;</button>`;

      return `
        <div class="alias-cell-row">
          ${linkHtml}
          <span class="alias-actions">${editBtn}${clearBtn}</span>
        </div>
      `;
    }

    if (hasSuggestion) {
      return `
        <div class="alias-cell-row">${linkHtml}</div>
        <div class="suggested-name-row">
          <span class="suggested-name-code">${escapeHtml(suggested)}</span>
          <button type="button" class="btn btn-xs btn-rename-sp alias-use-btn" data-sp-unique-id="${escapeHtml(
            row.spUniqueId
          )}" data-suggested-name="${escapeHtml(
            suggested
          )}" title="Use this as the virtual display name in the portal">Use Name</button>
        </div>
      `;
    }

    const renameBtn = `<button type="button" class="btn btn-xs alias-edit-btn" data-sp-unique-id="${escapeHtml(
      row.spUniqueId
    )}" data-display-name="${escapeHtml(
      currentBase
    )}" title="Set a virtual display name in the portal">Rename</button>`;

    return `
      <div class="alias-cell-row">
        ${linkHtml}
        <span class="alias-actions">${renameBtn}</span>
      </div>
    `;
  }

  function renderTaDispositionCell(row, isArchived) {
    if (isArchived) {
      return `<span class="badge badge-muted">${escapeHtml(row.taDisposition || "Assess")}</span>`;
    }
    const opts = TA_DISPOSITIONS.map(
      (opt) =>
        `<option value="${escapeHtml(opt)}" ${
          row.taDisposition === opt ? "selected" : ""
        }>${escapeHtml(opt)}</option>`
    ).join("");
    const dispSelectClassMap = {
      Assess: "ta-disp-assess",
      Keep: "ta-disp-keep",
      Skip: "ta-disp-skip",
    };
    const dispKey = row.taDisposition || "Assess";
    const selectMod = dispSelectClassMap[dispKey] || "";
    return `<select class="cell-select ta-disposition-select ${selectMod}" data-item-key="${escapeHtml(
      row.itemKey
    )}">${opts}</select>`;
  }

  function renderTaNoteCell(row, isArchived) {
    if (isArchived) {
      return row.taNote
        ? `<span style="white-space:pre-wrap;">${escapeHtml(row.taNote)}</span>`
        : '<span class="muted">—</span>';
    }
    return `<textarea class="cell-input ta-note-input" rows="2" data-item-key="${escapeHtml(
      row.itemKey
    )}" data-orig-note="${escapeHtml(row.taNote || "")}" placeholder="Add TA note..." style="width:100%;min-width:140px;resize:vertical;font-family:inherit;font-size:inherit;box-sizing:border-box;">${escapeHtml(
      row.taNote || ""
    )}</textarea>`;
  }

  function renderBuRecipeCell(row, isArchived) {
    if (!row.canHaveBu || isArchived) {
      return row.buRecipe && row.buRecipe.is_included
        ? '<span class="badge badge-ready">BU ✓</span>'
        : '<span class="muted">—</span>';
    }

    const hasRecipe = Boolean(row.buRecipe);
    if (!hasRecipe) {
      return `<button type="button" class="btn btn-xs bu-open-btn bu-btn-muted" data-item-key="${escapeHtml(
        row.itemKey
      )}" data-rel-path="${escapeHtml(
        row.relPath
      )}" title="Add to Backup Detail binder & open recipe editor">+ Add to BU</button>`;
    }

    const isStale = row.buRecipe.freshness === "STALE_SHA";
    const isMissing = row.buRecipe.freshness === "MISSING_FILE";
    let btnClass = "btn btn-xs bu-open-btn";
    let btnLabel = "BU ✓";
    if (isMissing || isStale) {
      btnClass += " bu-btn-warn";
      btnLabel = isMissing ? "BU: Missing" : "BU: Stale";
    } else {
      btnClass += " bu-btn-active";
    }

    const openBtn = `<button type="button" class="${btnClass}" data-item-key="${escapeHtml(
      row.itemKey
    )}" data-rel-path="${escapeHtml(
      row.relPath
    )}" title="Edit Backup Detail recipe">${escapeHtml(btnLabel)}</button>`;

    const discardBtn = `<button type="button" class="btn btn-xs btn-danger bu-discard-btn" data-item-key="${escapeHtml(
      row.itemKey
    )}" data-rel-path="${escapeHtml(
      row.relPath
    )}" title="Discard Backup Detail recipe">&times;</button>`;

    return `<div style="display:flex;align-items:center;gap:4px;flex-wrap:nowrap;">${openBtn}${discardBtn}</div>`;
  }

  function renderWorkpaperTable() {
    const c = state.activeClient;
    if (!c) return;
    const isArchived = (c.workflow || {}).lifecycle_stage === "Filed_Archived";

    updateWorkpaperSortHeaders();

    const allRows = flattenClientWorkpaperRows(c);
    const overlapMap = buildChecklistNumOverlapMap(allRows);
    $("workpaperCountLabel").textContent = allRows.length;

    const q = state.wpSearchQuery.trim().toLowerCase();
    const filtered = allRows.filter((row) => {
      if (state.hideIgnored && (row.taDisposition === "Skip" || (row.taDisposition === "Assess" && row.aiDisposition === "Ignore"))) {
        return false;
      }
      if (state.taDispositionFilter !== "ALL" && row.taDisposition !== state.taDispositionFilter) {
        return false;
      }
      if (q) {
        const numStr =
          row.checklistNum != null
            ? `#${row.checklistNum} ${row.checklistNum}`
            : row.manualChecklistNum != null
            ? `#${row.manualChecklistNum} ${row.manualChecklistNum}`
            : "";
        const hay = `${numStr} ${row.formCategory} ${row.displayName} ${row.sourceLabel} ${
          row.suggestedFilename
        } ${row.aiDisposition} ${row.aiNote} ${row.taDisposition} ${row.taNote}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sorted = sortWorkpaperRows(filtered);

    if (sorted.length === 0) {
      $("workpaperTableBody").innerHTML =
        '<tr><td colspan="8" class="muted">No workpaper rows match the active filters.</td></tr>';
      return;
    }

    const dispRowClassMap = {
      Assess: "row-assess",
      Keep: "row-keep",
      Skip: "row-skip",
    };

    $("workpaperTableBody").innerHTML = sorted
      .map((row) => {
        const chkCell = renderChecklistNumCell(row, isArchived, overlapMap.get(row.itemKey) || "");
        const rowClass = dispRowClassMap[row.taDisposition] || "";

        return `
          <tr${rowClass ? ` class="${rowClass}"` : ""}>
            <td style="text-align:center;white-space:nowrap;">${chkCell}</td>
            <td><span class="doc-type-tag">${escapeHtml(row.formCategory)}</span></td>
            <td>${renderSourceFileCell(row, isArchived)}</td>
            <td>${renderAiDispositionBadge(row.aiDisposition)}</td>
            <td>
              <div style="font-size:12px;">${escapeHtml(row.aiNote)}</div>
              ${renderNuggetsHtml(row.minedNuggets)}
            </td>
            <td>${renderTaDispositionCell(row, isArchived)}</td>
            <td>${renderTaNoteCell(row, isArchived)}</td>
            <td>${renderBuRecipeCell(row, isArchived)}</td>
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
      const slotKey = `slot:${s.slot_index}`;
      if (slotKey === itemKey) {
        const mf =
          (s.matched_files || []).find((f) => f.rel_path === relPath) ||
          (s.matched_files || [])[0] ||
          {};
        const docType = String(s.expected_doc_type || "").toUpperCase();
        const displayStem = (mf.display_name || relPath.split("/").pop()).replace(/\.[^.]+$/, "");
        return {
          itemKey,
          relPath,
          page: mf.page || null,
          spUniqueId: mf.sp_unique_id || "",
          sha256: mf.sha256 || "",
          checklistLabel: docType
            ? `${docType}: ${s.checklist_text || ""}`
            : s.checklist_text || displayStem,
          defaultBookmarkTitle: `${Number(s.slot_index) + 1}. ${
            docType || "Doc"
          } — ${displayStem}`,
          minedNuggets: s.mined_nuggets || [],
          existingRecipeRow: mf.bu_recipe || null,
        };
      }
    }

    for (const ex of clientData.extra_uploads || []) {
      const exKey = buildExtraItemKey(ex.file_path, ex.page);
      if (exKey === itemKey && ex.file_path === relPath) {
        const displayStem = (ex.display_name || relPath.split("/").pop()).replace(/\.[^.]+$/, "");
        return {
          itemKey,
          relPath,
          page: ex.page || null,
          spUniqueId: ex.sp_unique_id || "",
          sha256: ex.sha256 || "",
          checklistLabel: ex.detected_summary || displayStem,
          defaultBookmarkTitle: displayStem,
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

    $("buPdfIframe").src = `${CGI_BASE}/uber_api_file_stream.cgi?${params.toString()}`;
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
      const resp = await fetch(`${CGI_BASE}/uber_api_bu_preview.cgi`, {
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
    setAssignPopoverOpen(false);
    $("mainContainer").classList.add("hidden");
    $("binderView").classList.add("hidden");
    $("taxYearControlWrap").classList.add("hidden");
    $("buView").classList.remove("hidden");
    _setBuViewError("");
    _setBuStickyWarning("");

    const fileName = relPath.split("/").pop() || relPath;
    document.title = `BU Detail — ${fileName}`;
    $("buViewTitle").textContent = `Backup Detail — ${fileName}`;
    $("buViewSubhead").textContent = "Loading document metadata...";

    try {
      const clientData = await apiGet("uber_api_client.cgi", {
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
    if (qboId) {
      state.taxYear = taxYear || state.taxYear;
      $("taxYearSelect").value = state.taxYear;
      document.title = "BU Portal";
      openClientView(qboId, true);
    }
  }

  function _notifyParentClientTab(qboId, taxYear, type = "bu_updated") {
    if (buChannel) {
      try {
        buChannel.postMessage({
          type,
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
      await apiPost("uber_api_bu_save.cgi", {
        action: "upsert",
        qbo_id: ed.qboId,
        tax_year: ed.taxYear,
        item_key: ed.itemKey,
        rel_path: ed.relPath,
        actor,
        bookmark_title: ($("buBookmarkTitleInput").value || "").trim(),
        is_included: $("buIncludeCheckbox").checked ? 1 : 0,
        source_sha256: ed.sha256,
        source_sp_unique_id: ed.spUniqueId,
        recipe,
      });
      ed.existingRecipeRow = { recipe };
      $("buDeleteBtn").classList.remove("hidden");
      showToast("Saved Backup Detail (BU) recipe.");
      _notifyParentClientTab(ed.qboId, ed.taxYear, "bu_updated");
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
      await apiPost("uber_api_bu_save.cgi", {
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
      _notifyParentClientTab(ed.qboId, ed.taxYear, "bu_updated");
      loadOriginalSourceIntoIframe();
    } catch (err) {
      _setBuViewError(`Delete failed: ${err.message}`);
    } finally {
      $("buDeleteBtn").disabled = false;
    }
  }

  // ===========================================================================
  // DEDICATED TAB MASTER BINDER RECIPE EDITOR
  // ===========================================================================
  function _revokeBinderPreviewUrl() {
    if (state.binderEditor.previewObjectUrl) {
      URL.revokeObjectURL(state.binderEditor.previewObjectUrl);
      state.binderEditor.previewObjectUrl = null;
    }
  }

  function _setBinderViewError(msg) {
    const el = $("binderViewError");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function _reconcileBinderOrder(clientData, savedOrder) {
    const includedRows = (clientData.bu_recipes || []).filter((r) => Boolean(r.is_included));
    const byPair = new Map();
    includedRows.forEach((r) => {
      byPair.set(`${r.item_key}|||${r.rel_path}`, r);
    });

    const ordered = [];
    const seen = new Set();

    (Array.isArray(savedOrder) ? savedOrder : []).forEach((entry) => {
      if (!entry) return;
      const key = `${entry.item_key || ""}|||${entry.rel_path || ""}`;
      if (byPair.has(key) && !seen.has(key)) {
        seen.add(key);
        const rec = byPair.get(key);
        ordered.push({
          item_key: rec.item_key,
          rel_path: rec.rel_path,
          bookmark_title: rec.bookmark_title || rec.rel_path.split("/").pop() || rec.rel_path,
          freshness: rec.freshness || "CURRENT",
        });
      }
    });

    includedRows.forEach((rec) => {
      const key = `${rec.item_key}|||${rec.rel_path}`;
      if (!seen.has(key)) {
        seen.add(key);
        ordered.push({
          item_key: rec.item_key,
          rel_path: rec.rel_path,
          bookmark_title: rec.bookmark_title || rec.rel_path.split("/").pop() || rec.rel_path,
          freshness: rec.freshness || "CURRENT",
        });
      }
    });

    return ordered;
  }

  function _renderBinderOrderList() {
    const listEl = $("binderOrderList");
    const items = state.binderEditor.orderedItems || [];
    const isArchived = state.binderEditor.isArchived;

    $("binderMetaBadge").textContent = `${items.length} Artifact${items.length === 1 ? "" : "s"}`;

    if (items.length === 0) {
      listEl.innerHTML = '<div class="muted" style="font-size:12px;">No included BU recipes.</div>';
      return;
    }

    listEl.innerHTML = items
      .map(
        (item, idx) => `
        <div class="binder-order-row" data-idx="${idx}">
          <span class="binder-order-idx">${idx + 1}.</span>
          <div class="binder-order-meta" title="${escapeHtml(item.rel_path)}">
            <div class="binder-order-title">${escapeHtml(item.bookmark_title)}</div>
            <div class="binder-order-sub">${escapeHtml(item.rel_path)}</div>
          </div>
          <div class="binder-order-actions">
            <button type="button" class="btn btn-xs binder-move-up" data-idx="${idx}" ${
          isArchived || idx === 0 ? "disabled" : ""
        } title="Move up">&uarr;</button>
            <button type="button" class="btn btn-xs binder-move-down" data-idx="${idx}" ${
          isArchived || idx === items.length - 1 ? "disabled" : ""
        } title="Move down">&darr;</button>
          </div>
        </div>
      `
      )
      .join("");
  }

  function moveBinderItem(idx, delta) {
    const items = state.binderEditor.orderedItems;
    const nextIdx = idx + delta;
    if (idx < 0 || idx >= items.length || nextIdx < 0 || nextIdx >= items.length) return;
    const [moved] = items.splice(idx, 1);
    items.splice(nextIdx, 0, moved);
    _renderBinderOrderList();
  }

  function resetBinderOrder() {
    if (!state.activeClient) return;
    state.binderEditor.orderedItems = _reconcileBinderOrder(state.activeClient, []);
    _renderBinderOrderList();
    showToast("Reset order to default key/path order (unsaved).");
  }

  async function runBinderPreview() {
    const ed = state.binderEditor;
    if (!ed.qboId || !ed.taxYear) return;

    _setBinderViewError("");
    $("binderPageCountBadge").textContent = "Compiling binder preview...";
    $("binderPreviewBtn").disabled = true;

    try {
      const orderedPayload = (ed.orderedItems || []).map((item) => ({
        item_key: item.item_key,
        rel_path: item.rel_path,
      }));
      const binderNote = ($("binderNoteInput").value || "").trim();

      const resp = await fetch(`${CGI_BASE}/uber_api_bu_binder.cgi`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          qbo_id: ed.qboId,
          tax_year: ed.taxYear,
          actor: ($("actorInput").value || "").trim() || "Preview",
          ordered_items: orderedPayload,
          binder_note: binderNote,
        }),
      });

      const contentType = (resp.headers.get("Content-Type") || "").toLowerCase();
      if (!resp.ok || !contentType.includes("application/pdf")) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.error || `HTTP ${resp.status}`);
      }

      const recCount = resp.headers.get("X-BU-Recipe-Count") || "?";
      const totalPages = resp.headers.get("X-BU-Total-Pages") || "?";

      const blob = await resp.blob();
      _revokeBinderPreviewUrl();
      ed.previewObjectUrl = URL.createObjectURL(blob);
      $("binderPdfIframe").src = ed.previewObjectUrl;
      $("binderPageCountBadge").textContent = `${recCount} item(s) • ${totalPages} page(s)`;
    } catch (err) {
      _setBinderViewError(`Binder preview failed: ${err.message}`);
      $("binderPageCountBadge").textContent = "Preview failed";
    } finally {
      $("binderPreviewBtn").disabled = false;
    }
  }

  async function openBinderTabPage(qboId, taxYear) {
    setAssignPopoverOpen(false);
    $("mainContainer").classList.add("hidden");
    $("buView").classList.add("hidden");
    $("taxYearControlWrap").classList.add("hidden");
    $("binderView").classList.remove("hidden");
    _setBinderViewError("");

    document.title = `BU Binder — QBO #${qboId}`;
    $("binderViewTitle").textContent = "Master BU Binder Recipe Editor";
    $("binderViewSubhead").textContent = "Loading binder metadata...";

    try {
      const clientData = await apiGet("uber_api_client.cgi", {
        qbo_id: qboId,
        tax_year: taxYear,
      });
      state.activeClient = clientData;

      const isArchived = (clientData.workflow || {}).lifecycle_stage === "Filed_Archived";
      const savedBinder = clientData.bu_binder_recipe || null;
      const orderedItems = _reconcileBinderOrder(
        clientData,
        savedBinder ? savedBinder.ordered_items : []
      );
      const binderNote = savedBinder ? savedBinder.binder_note || "" : "";

      state.binderEditor = {
        isOpen: true,
        qboId: String(qboId),
        taxYear: String(taxYear),
        orderedItems,
        binderNote,
        previewObjectUrl: null,
        isArchived,
      };

      $("binderViewSubhead").textContent = `${clientData.client_name} (QBO #${qboId})  •  Tax Year ${taxYear}`;
      $("binderNoteInput").value = binderNote;
      $("binderNoteInput").disabled = isArchived;
      $("binderResetBtn").disabled = isArchived;
      $("binderSaveBtn").classList.toggle("hidden", isArchived);

      _renderBinderOrderList();
      runBinderPreview();
    } catch (err) {
      _setBinderViewError(`Failed to load binder: ${err.message}`);
    }
  }

  function closeBinderTab() {
    _revokeBinderPreviewUrl();
    const { qboId, taxYear } = state.binderEditor;
    state.binderEditor.isOpen = false;
    $("binderPdfIframe").src = "about:blank";
    window.close();
    if (qboId) {
      state.taxYear = taxYear || state.taxYear;
      $("taxYearSelect").value = state.taxYear;
      document.title = "BU Portal";
      openClientView(qboId, true);
    }
  }

  async function saveBinderRecipe() {
    const actor = requireActor();
    const ed = state.binderEditor;
    if (!actor || !ed.isOpen) return;

    _setBinderViewError("");
    $("binderSaveBtn").disabled = true;

    try {
      const orderedPayload = (ed.orderedItems || []).map((item) => ({
        item_key: item.item_key,
        rel_path: item.rel_path,
      }));
      const binderNote = ($("binderNoteInput").value || "").trim();

      await apiPost("uber_api_bu_binder_save.cgi", {
        action: "upsert",
        qbo_id: ed.qboId,
        tax_year: ed.taxYear,
        actor,
        ordered_items: orderedPayload,
        binder_note: binderNote,
      });

      ed.binderNote = binderNote;
      showToast("Saved Master BU Binder recipe.");
      _notifyParentClientTab(ed.qboId, ed.taxYear, "binder_updated");
      runBinderPreview();
    } catch (err) {
      _setBinderViewError(`Save failed: ${err.message}`);
    } finally {
      $("binderSaveBtn").disabled = false;
    }
  }

  // ===========================================================================
  // CLIENT LOG MODAL -> TOP ANNOTATION (binder_note)
  // ===========================================================================
  function _setClientLogModalOpen(open) {
    const modal = $("clientLogModal");
    if (!modal) return;
    const isOpen = Boolean(open);
    modal.classList.toggle("hidden", !isOpen);
    modal.style.display = isOpen ? "flex" : "none";
  }

  function _ensureClientLogModal() {
    let modal = $("clientLogModal");
    if (modal) return modal;

    modal = document.createElement("div");
    modal.id = "clientLogModal";
    modal.className = "hidden";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.style.cssText =
      "position:fixed;inset:0;z-index:9999;background:rgba(15,23,42,0.55);" +
      "display:none;align-items:center;justify-content:center;padding:16px;";
    modal.innerHTML = [
      '<div style="background:#fff;color:#0f172a;width:min(820px,96vw);max-height:85vh;',
      'border-radius:8px;box-shadow:0 20px 50px rgba(0,0,0,0.3);display:flex;flex-direction:column;overflow:hidden;">',
      '  <div style="display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid #e2e8f0;">',
      '    <div>',
      '      <strong id="clientLogModalTitle">Client Discussion Log</strong>',
      '      <div id="clientLogModalSub" class="muted" style="font-size:12px;"></div>',
      '    </div>',
      '    <button type="button" id="clientLogCloseBtn" class="btn btn-xs" aria-label="Close">&times;</button>',
      '  </div>',
      '  <div style="padding:10px 16px;border-bottom:1px solid #e2e8f0;display:flex;gap:8px;align-items:center;">',
      '    <input type="search" id="clientLogFilterInput" placeholder="Filter rows..."',
      '           style="flex:1;padding:6px 8px;border:1px solid #cbd5e1;border-radius:4px;font-size:13px;">',
      '    <button type="button" id="clientLogSelectAllBtn" class="btn btn-xs">Select All</button>',
      '    <button type="button" id="clientLogClearBtn" class="btn btn-xs">Clear</button>',
      '  </div>',
      '  <div id="clientLogBody" style="padding:12px 16px;overflow:auto;flex:1;">',
      '    <div class="muted">Loading ClientLog...</div>',
      '  </div>',
      '  <div style="padding:10px 16px;border-top:1px solid #e2e8f0;display:flex;justify-content:flex-end;gap:8px;">',
      '    <button type="button" id="clientLogCancelBtn" class="btn btn-sm">Cancel</button>',
      '    <button type="button" id="clientLogApplyBtn" class="btn btn-sm btn-primary">Add to Top Annotation</button>',
      '  </div>',
      '</div>',
    ].join("");
    document.body.appendChild(modal);

    const closeModal = () => _setClientLogModalOpen(false);
    $("clientLogCloseBtn").addEventListener("click", closeModal);
    $("clientLogCancelBtn").addEventListener("click", closeModal);
    modal.addEventListener("click", (e) => {
      if (e.target === modal) closeModal();
    });

    $("clientLogFilterInput").addEventListener("input", (e) => {
      const q = (e.target.value || "").trim().toLowerCase();
      modal.querySelectorAll("tbody tr[data-search]").forEach((tr) => {
        const hay = tr.dataset.search || "";
        tr.style.display = !q || hay.includes(q) ? "" : "none";
      });
    });

    $("clientLogSelectAllBtn").addEventListener("click", () => {
      modal.querySelectorAll("tbody tr").forEach((tr) => {
        if (tr.style.display !== "none") {
          const cb = tr.querySelector(".client-log-cb");
          if (cb) cb.checked = true;
        }
      });
    });

    $("clientLogClearBtn").addEventListener("click", () => {
      modal.querySelectorAll(".client-log-cb").forEach((cb) => {
        cb.checked = false;
      });
    });

    $("clientLogApplyBtn").addEventListener("click", () => {
      const selected = Array.from(modal.querySelectorAll(".client-log-cb:checked"))
        .map((cb) => (cb.dataset.tocLabel || "").trim())
        .filter(Boolean);

      if (selected.length === 0) {
        showToast("Select at least one ClientLog row first.");
        return;
      }

      const noteEl = $("binderNoteInput");
      if (!noteEl) {
        showToast("Binder note field not found.");
        return;
      }

      const existing = (noteEl.value || "").trim();
      const addition = selected.map((line) => `- ${line}`).join("\n");
      const combined = existing ? `${existing}\n${addition}` : addition;

      if (combined.length > 2000) {
        noteEl.value = combined.slice(0, 2000);
        showToast("Added log rows (trimmed to 2,000-char binder note limit).");
      } else {
        noteEl.value = combined;
        showToast(`Added ${selected.length} log row(s) to top annotation.`);
      }

      closeModal();
    });

    return modal;
  }

  async function openClientLogModal() {
    const ed = state.binderEditor;
    const qboId = ed.qboId || (state.activeClient && state.activeClient.qbo_id);
    const taxYear = ed.taxYear || (state.activeClient && state.activeClient.tax_year) || state.taxYear;
    if (!qboId) {
      showToast("No active client selected.");
      return;
    }

    const modal = _ensureClientLogModal();
    _setClientLogModalOpen(true);
    $("clientLogFilterInput").value = "";
    $("clientLogModalTitle").textContent = `Client Discussion Log \u2014 QBO #${qboId}`;
    $("clientLogModalSub").textContent = `Tax Year ${taxYear}`;
    $("clientLogBody").innerHTML = '<div class="muted">Loading ClientLog...</div>';

    try {
      const data = await apiGet("uber_api_client_log.cgi", {
        qbo_id: qboId,
        tax_year: taxYear,
      });

      const rows = Array.isArray(data.rows) ? data.rows : [];
      $("clientLogModalSub").textContent =
        `${data.client_name || `QBO #${qboId}`} - Sheet: ${data.sheet_name || "\u2014"} - ${rows.length} row(s)`;

      if (rows.length === 0) {
        $("clientLogBody").innerHTML =
          '<div class="muted">No ClientLog rows found for this client.</div>';
        return;
      }

      const bodyHtml = rows
        .map((r) => {
          const tocLabel =
            r.toc_label ||
            [r.tax_year, r.date, r.subject, r.notes].filter(Boolean).join(" \u2014 ");
          const searchHay = escapeHtml(
            `${r.tax_year || ""} ${r.date || ""} ${r.subject || ""} ${r.notes || ""}`.toLowerCase()
          );
          return `
            <tr data-search="${searchHay}">
              <td style="width:32px;text-align:center;">
                <input type="checkbox" class="client-log-cb" data-toc-label="${escapeHtml(tocLabel)}">
              </td>
              <td style="white-space:nowrap;">${escapeHtml(r.tax_year || "\u2014")}</td>
              <td style="white-space:nowrap;">${escapeHtml(r.date || "\u2014")}</td>
              <td><strong>${escapeHtml(r.subject || "\u2014")}</strong></td>
              <td>${escapeHtml(r.notes || "")}</td>
            </tr>
          `;
        })
        .join("");

      $("clientLogBody").innerHTML = `
        <table class="data-table" style="width:100%;border-collapse:collapse;font-size:12px;">
          <thead>
            <tr>
              <th></th>
              <th>Year</th>
              <th>Date</th>
              <th>Subject</th>
              <th>Notes</th>
            </tr>
          </thead>
          <tbody>${bodyHtml}</tbody>
        </table>
      `;
    } catch (err) {
      $("clientLogBody").innerHTML =
        `<div class="muted">Failed to load ClientLog: ${escapeHtml(err.message)}</div>`;
    }
  }

  // ===========================================================================
  // MUTATION HANDLERS (ANNOTATE, ALIAS, BU DISCARD, REFRESH, ARCHIVE)
  // ===========================================================================
  async function saveItemAnnotation(itemKey, patchObj, successMsg = "Saved workpaper update.") {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      await apiPost("uber_api_annotate.cgi", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
        item_update: { item_key: itemKey, ...patchObj },
      });
      showToast(successMsg);
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Error: ${err.message}`);
      await openClientView(state.activeClient.qbo_id, false);
    }
  }

  function saveManualChecklistNum(inputEl) {
    const orig = (inputEl.dataset.origNum || "").trim();
    const raw = (inputEl.value || "").trim();
    if (raw === orig) return;

    let nextNum = null;
    if (raw !== "") {
      nextNum = normalizePositiveChecklistNum(raw);
      if (nextNum === null) {
        inputEl.value = orig;
        showToast("Checklist # must be a positive whole number (or blank for —).");
        return;
      }
    }

    const msg = nextNum == null ? "Cleared manual checklist #." : `Set checklist #${nextNum}.`;
    saveItemAnnotation(inputEl.dataset.itemKey, { manual_checklist_num: nextNum }, msg);
  }

  async function saveFileAlias(spUniqueId, displayName, successMsg = "Updated virtual display name.") {
    const actor = requireActor();
    if (!actor || !state.activeClient || !spUniqueId) return;

    try {
      await apiPost("uber_api_annotate.cgi", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
        alias_update: {
          sp_unique_id: spUniqueId,
          display_name: displayName,
        },
      });
      showToast(successMsg);
      await openClientView(state.activeClient.qbo_id, false);
    } catch (err) {
      showToast(`Alias update failed: ${err.message}`);
    }
  }

  async function discardRowBuRecipe(itemKey, relPath) {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    const confirmed = window.confirm(
      `Discard the Backup Detail recipe for ${relPath}?\n\nThe original SharePoint file will not be modified.`
    );
    if (!confirmed) return;

    const c = state.activeClient;
    try {
      await apiPost("uber_api_bu_save.cgi", {
        action: "delete",
        qbo_id: c.qbo_id,
        tax_year: c.tax_year,
        item_key: itemKey,
        rel_path: relPath,
        actor,
      });
      await saveItemAnnotation(itemKey, { bu_included: 0 }, "Discarded BU recipe.");
    } catch (err) {
      showToast(`BU discard failed: ${err.message}`);
      await openClientView(c.qbo_id, false);
    }
  }

  async function saveWorkflowAssignment() {
    const actor = requireActor();
    if (!actor || !state.activeClient) return;

    try {
      await apiPost("uber_api_annotate.cgi", {
        qbo_id: state.activeClient.qbo_id,
        tax_year: state.activeClient.tax_year,
        actor,
        workflow_update: {
          lifecycle_stage: $("clientStageSelect").value,
          assigned_preparer: ($("assignedPreparerInput").value || "").trim(),
        },
      });
      setAssignPopoverOpen(false);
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
      const res = await apiPost("uber_api_refresh.cgi", {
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
      await apiPost("uber_api_archive.sh", {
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
      if (state.activeClient && !state.buEditor.isOpen && !state.binderEditor.isOpen) {
        openClientView(state.activeClient.qbo_id, true);
      } else if (!state.buEditor.isOpen && !state.binderEditor.isOpen) {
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

    // Roster column sorting
    $("rosterTable").querySelector("thead").addEventListener("click", (e) => {
      const th = e.target.closest("th.sortable");
      if (!th) return;
      const col = th.dataset.sort;
      if (state.sortCol === col) {
        state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      } else {
        state.sortCol = col;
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

    // Click client row -> Client Workpaper View
    $("rosterTableBody").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-qbo-id]");
      if (!tr) return;
      openClientView(tr.dataset.qboId, true);
    });

    $("backToRosterBtn").addEventListener("click", closeClientView);
    $("assignToggleBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      const popover = $("assignPopover");
      const isCurrentlyOpen = popover && !popover.classList.contains("hidden");
      setAssignPopoverOpen(!isCurrentlyOpen);
    });
    document.addEventListener("click", (e) => {
      const wrap = e.target.closest(".assign-wrap");
      if (!wrap) {
        setAssignPopoverOpen(false);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        setAssignPopoverOpen(false);
        if ($("clientLogModal") && !$("clientLogModal").classList.contains("hidden")) {
          _setClientLogModalOpen(false);
        }
      }
    });
    $("saveWorkflowBtn").addEventListener("click", saveWorkflowAssignment);
    $("requestRefreshBtn").addEventListener("click", requestClientRefresh);
    $("buBinderCountBadge").addEventListener("click", openBuBinderEditorTab);
    $("archiveReturnBtn").addEventListener("click", archiveClientReturn);

    // Merged workpaper filters & column sorting
    $("workpaperSearchInput").addEventListener("input", (e) => {
      state.wpSearchQuery = e.target.value || "";
      renderWorkpaperTable();
    });

    $("taDispositionFilter").addEventListener("change", (e) => {
      state.taDispositionFilter = e.target.value;
      renderWorkpaperTable();
    });

    $("hideIgnoredCheckbox").addEventListener("change", (e) => {
      state.hideIgnored = e.target.checked;
      renderWorkpaperTable();
    });

    $("workpaperTable").querySelector("thead").addEventListener("click", (e) => {
      const th = e.target.closest("th.sortable");
      if (!th) return;
      const col = th.dataset.wpSort;
      if (state.wpSortCol === col) {
        state.wpSortDir = state.wpSortDir === "asc" ? "desc" : "asc";
      } else {
        state.wpSortCol = col;
        state.wpSortDir = col === "bu_recipe" ? "desc" : "asc";
      }
      renderWorkpaperTable();
    });

    // Delegated changes & clicks inside merged workpaper table
    $("clientView").addEventListener("change", (e) => {
      const el = e.target;
      if (el.classList.contains("ta-disposition-select")) {
        saveItemAnnotation(
          el.dataset.itemKey,
          { ta_disposition: el.value },
          `Set TA Disposition to ${el.value}.`
        );
      } else if (el.classList.contains("ta-note-input")) {
        const orig = el.dataset.origNote || "";
        if (el.value !== orig) {
          saveItemAnnotation(el.dataset.itemKey, { ta_note: el.value }, "Saved TA Note.");
        }
      } else if (el.classList.contains("manual-num-input")) {
        saveManualChecklistNum(el);
      }
    });

    $("clientView").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.classList.contains("ta-note-input")) {
        e.preventDefault();
        e.target.blur();
      } else if (e.key === "Enter" && e.target.classList.contains("manual-num-input")) {
        e.preventDefault();
        saveManualChecklistNum(e.target);
      }
    });

    $("clientView").addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      if (btn.classList.contains("bu-open-btn")) {
        if (!state.activeClient) return;
        const url = buildBuTabUrl(
          state.activeClient.qbo_id,
          state.activeClient.tax_year,
          btn.dataset.itemKey,
          btn.dataset.relPath
        );
        window.open(url, "_blank");
      } else if (btn.classList.contains("bu-discard-btn")) {
        discardRowBuRecipe(btn.dataset.itemKey, btn.dataset.relPath);
      } else if (btn.classList.contains("alias-use-btn")) {
        saveFileAlias(
          btn.dataset.spUniqueId,
          btn.dataset.suggestedName,
          `Now displaying "${btn.dataset.suggestedName}".`
        );
      } else if (btn.classList.contains("alias-edit-btn")) {
        const nextName = window.prompt(
          "Edit virtual display name (leave blank to reset to original SharePoint filename):",
          btn.dataset.displayName || ""
        );
        if (nextName === null) return;
        const clean = nextName.trim();
        saveFileAlias(
          btn.dataset.spUniqueId,
          clean,
          clean ? `Updated display name to "${clean}".` : "Reset to original SharePoint filename."
        );
      } else if (btn.classList.contains("alias-clear-btn")) {
        saveFileAlias(
          btn.dataset.spUniqueId,
          "",
          "Reset to original SharePoint filename."
        );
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

    // Master Binder Recipe Editor Tab bindings
    $("binderCloseTabBtn").addEventListener("click", closeBinderTab);
    $("binderPreviewBtn").addEventListener("click", runBinderPreview);
    $("binderResetBtn").addEventListener("click", resetBinderOrder);
    $("binderSaveBtn").addEventListener("click", saveBinderRecipe);
    if ($("openClientLogBtn")) {
      $("openClientLogBtn").addEventListener("click", openClientLogModal);
    }

    $("binderOrderList").addEventListener("click", (e) => {
      const upBtn = e.target.closest(".binder-move-up");
      if (upBtn) {
        moveBinderItem(Number(upBtn.dataset.idx), -1);
        return;
      }
      const downBtn = e.target.closest(".binder-move-down");
      if (downBtn) {
        moveBinderItem(Number(downBtn.dataset.idx), 1);
      }
    });

    if (buChannel) {
      buChannel.addEventListener("message", (ev) => {
        const msg = ev.data || {};
        if (
          (msg.type === "bu_updated" || msg.type === "binder_updated") &&
          !state.buEditor.isOpen &&
          !state.binderEditor.isOpen &&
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

    const hash = window.location.hash.replace(/^#/, "");
    if (hash.startsWith("binder&")) {
      const params = new URLSearchParams(hash.slice(7));
      const qboId = params.get("client");
      const yr = params.get("year") || state.taxYear;
      if (yr) {
        state.taxYear = yr;
        $("taxYearSelect").value = yr;
      }
      if (qboId) {
        openBinderTabPage(qboId, yr);
        return;
      }
    } else if (hash.startsWith("bu&")) {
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