/**
 * Admin operations dashboard and multi-stream Server Log Viewer controller
 * (`/api/admin/status`, `/api/admin/sync`, `/api/admin/rescan-failed`,
 * `/api/admin/health-check`, `/api/admin/logs/{stream}`).
 */

import {
  createAdaptivePoller,
  errorMessage,
  escapeHtml,
} from "./guide_logic.js";
import {
  type ClipboardCopyHelper,
  createClipboardCopyHelper,
  handleTablistKeydown,
  replaceHtmlPreservingFocus,
  restoreFocus,
} from "./render.js";

export const ADMIN_REFRESH_INTERVAL_MS = 30_000;
export const ADMIN_ACTIVE_REFRESH_INTERVAL_MS = 5_000;

export const LOG_STREAM_ORDER: readonly LogStreamId[] = [
  "error",
  "audit",
  "access",
];

export const LOG_STREAM_TITLES: Record<LogStreamId, string> = {
  error: "Error Log",
  audit: "Audit Log",
  access: "Access Log",
};

export const normalizeLogStream = (raw: string | undefined): LogStreamId => {
  if (raw === "audit") return "audit";
  if (raw === "access") return "access";
  return "error";
};

/** Format a non-negative byte count as B, KiB, or MiB. */
export const formatByteSize = (bytes: number): string => {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
};

/** Format a Unix epoch second timestamp into localized date/time with TZ. */
export const formatLogTimestamp = (epochSec: number | null): string => {
  if (epochSec === null || !Number.isFinite(epochSec) || epochSec <= 0) {
    return "";
  }
  try {
    return new Intl.DateTimeFormat(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      timeZoneName: "short",
    }).format(new Date(epochSec * 1000));
  } catch {
    return "";
  }
};

/** Format an ISO-8601 timestamp string using local formatting. */
export const formatIsoTimestamp = (isoStr: string | null): string => {
  if (!isoStr || !isoStr.trim()) return "";
  const ms = Date.parse(isoStr);
  if (!Number.isFinite(ms) || ms <= 0) return "";
  return formatLogTimestamp(ms / 1000);
};

/** Format a non-negative duration in seconds cleanly across sec/min/hr bounds. */
export const formatDuration = (durationSec: number | null): string => {
  if (durationSec === null || !Number.isFinite(durationSec) || durationSec < 0) {
    return "";
  }
  if (durationSec < 59.95) {
    return `${durationSec.toFixed(1)}s`;
  }
  const totalSec = Math.round(durationSec);
  if (totalSec < 3600) {
    const mins = Math.floor(totalSec / 60);
    const remSec = totalSec % 60;
    return `${String(mins)}m ${String(remSec)}s`;
  }
  const hrs = Math.floor(totalSec / 3600);
  const remMins = Math.floor((totalSec % 3600) / 60);
  return `${String(hrs)}h ${String(remMins)}m`;
};

const defaultUnloadedLogStreams = (): AdminLogStreamInfo[] =>
  LOG_STREAM_ORDER.map((stream) => ({
    stream,
    available: false,
    source: "none",
    label: "not loaded",
    message: "Admin status has not loaded yet.",
  }));

export const renderLogButtonsMarkup = (
  logs: readonly AdminLogStreamInfo[],
): string => {
  const byStream = new Map<string, AdminLogStreamInfo>(
    logs.map((entry) => [entry.stream, entry]),
  );
  return `
    <div class="admin-log-pills">
      ${LOG_STREAM_ORDER.map((streamId) => {
        const info = byStream.get(streamId) ?? {
          stream: streamId,
          available: false,
          source: "none",
          label: "disabled",
          message: "",
        };
        const title = LOG_STREAM_TITLES[streamId];
        const subLabel =
          info.label || (info.available ? info.source : "disabled");
        const disAttr = info.available ? "" : ' disabled aria-disabled="true"';
        const cls = info.available
          ? "log-stream-pill"
          : "log-stream-pill is-disabled";
        const titleAttr = info.message
          ? ` title="${escapeHtml(info.message)}"`
          : "";
        return `
          <button id="open-log-stream-${streamId}" class="${cls}" type="button" data-open-log-stream="${streamId}"${disAttr}${titleAttr}>
            <span class="log-stream-pill-title">${escapeHtml(title)}</span>
            <span class="log-stream-pill-sub">${escapeHtml(subLabel)}</span>
          </button>
        `;
      }).join("")}
    </div>
  `;
};

const fmtCount = (n: number): string => n.toLocaleString("en-US");

/** Format a coverage percentage string (`0.0%`–`100.0%`). */
export const formatPct = (active: number, total: number): string =>
  total > 0 ? `${((active * 100) / total).toFixed(1)}%` : "0.0%";

/** Map coverage percentage and denominator to a badge/text tone class. */
export const coverageToneClass = (pct: number, total: number): string => {
  if (total <= 0) return "";
  if (pct >= 90) return "is-ok";
  if (pct >= 65) return "is-warn";
  return "is-bad";
};

interface CoverageMatrixRowInput {
  isGlobal: boolean;
  label: string;
  badge: string;
  scopeTitle?: string;
  activeSlots: number;
  totalSlots: number;
  failedSlots: number;
  unmatchedSlots: number;
  slotPctOverride?: number;
  activeStations: number;
  totalStations: number;
  failedStations: number;
  unmatchedStations: number;
  stationPctOverride?: number;
  activeFeeds: number;
  failedFeeds: number;
  healthyStreams: number;
  matchedStreams: number;
  failedStreams: number;
  unprobedStreams: number;
}

const renderMatrixMetricCell = (opts: {
  label: string;
  active: number;
  total: number;
  failed: number;
  unprobed?: number;
  pctOverride?: number;
  fractionMode?: boolean;
  title: string;
}): string => {
  const {
    label,
    active,
    total,
    failed,
    unprobed = 0,
    pctOverride,
    fractionMode = true,
    title,
  } = opts;
  const mainText = fractionMode
    ? `${fmtCount(active)}/${fmtCount(total)}`
    : fmtCount(active);
  let subHtml = "—";
  if (total > 0) {
    const pct =
      pctOverride !== undefined ? pctOverride : (active * 100) / total;
    const pctText =
      pctOverride !== undefined
        ? `${pctOverride.toFixed(1)}%`
        : formatPct(active, total);
    const tone = coverageToneClass(pct, total);
    const parts: string[] = [
      `<span class="admin-matrix-pct ${tone}">${pctText}</span>`,
    ];
    if (failed > 0) {
      parts.push(`${fmtCount(failed)} fail`);
    }
    if (unprobed > 0) {
      parts.push(`${fmtCount(unprobed)} unp`);
    }
    subHtml = parts.join(" · ");
  }
  return `
    <td data-label="${escapeHtml(label)}" title="${escapeHtml(title)}">
      <div class="admin-matrix-main">${mainText}</div>
      <div class="admin-matrix-sub">${subHtml}</div>
    </td>
  `;
};

const coverageRowFromLineup = (lu: AdminLineupHealth): CoverageMatrixRowInput => {
  const updated = formatIsoTimestamp(lu.generated_at);
  return {
    isGlobal: false,
    label: lu.label,
    badge: lu.lineup_id,
    scopeTitle: updated ? `Generated ${updated}` : undefined,
    activeSlots: lu.active_channels,
    totalSlots: lu.total_channels,
    failedSlots: lu.failed_validation,
    unmatchedSlots: lu.unmatched,
    slotPctOverride: lu.coverage_percent,
    activeStations: lu.active_stations,
    totalStations: lu.total_stations,
    failedStations: lu.failed_stations,
    unmatchedStations: lu.unmatched_stations,
    activeFeeds: lu.active_feeds,
    failedFeeds: lu.failed_feeds,
    healthyStreams: lu.healthy_streams,
    matchedStreams: lu.matched_streams,
    failedStreams: lu.failed_streams,
    unprobedStreams: lu.unprobed_streams,
  };
};

const coverageRowFromGlobal = (
  cov: AdminGlobalCoverage,
  lineupCount: number,
): CoverageMatrixRowInput => ({
  isGlobal: true,
  label: "All Lineups",
  badge:
    lineupCount > 0
      ? `${fmtCount(lineupCount)} lineup${lineupCount === 1 ? "" : "s"}`
      : "global",
  scopeTitle:
    "Union across all configured lineups (Stations, Feeds & Streams are deduplicated globally; Slots are summed per lineup).",
  activeSlots: cov.active_slots,
  totalSlots: cov.total_slots,
  failedSlots: cov.failed_slots,
  unmatchedSlots: cov.unmatched_slots,
  slotPctOverride: cov.slot_coverage_percent,
  activeStations: cov.active_stations,
  totalStations: cov.total_stations,
  failedStations: cov.failed_stations,
  unmatchedStations: cov.unmatched_stations,
  stationPctOverride: cov.station_coverage_percent,
  activeFeeds: cov.active_feeds,
  failedFeeds: cov.failed_feeds,
  healthyStreams: cov.healthy_streams,
  matchedStreams: cov.matched_streams,
  failedStreams: cov.failed_streams,
  unprobedStreams: cov.unprobed_streams,
});

/** Render a single scope row inside the 4-entity Coverage Matrix table. */
export const renderAdminMatrixRow = (row: CoverageMatrixRowInput): string => {
  const rowCls = row.isGlobal ? "admin-matrix-global" : "admin-matrix-lineup";
  const scopeTitleAttr = row.scopeTitle
    ? ` title="${escapeHtml(row.scopeTitle)}"`
    : "";
  const slotsCell = renderMatrixMetricCell({
    label: "Slots",
    active: row.activeSlots,
    total: row.totalSlots,
    failed: row.failedSlots,
    pctOverride: row.slotPctOverride,
    title: `Slots: ${fmtCount(row.activeSlots)} active / ${fmtCount(row.totalSlots)} total (${fmtCount(row.failedSlots)} failed validation, ${fmtCount(row.unmatchedSlots)} unmatched)`,
  });
  const stationsCell = renderMatrixMetricCell({
    label: "Stations",
    active: row.activeStations,
    total: row.totalStations,
    failed: row.failedStations,
    pctOverride: row.stationPctOverride,
    title: `Stations: ${fmtCount(row.activeStations)} active / ${fmtCount(row.totalStations)} total (${fmtCount(row.failedStations)} failed validation, ${fmtCount(row.unmatchedStations)} unmatched)`,
  });
  const feedsCell = renderMatrixMetricCell({
    label: "Feeds",
    active: row.activeFeeds,
    total: row.activeFeeds + row.failedFeeds,
    failed: row.failedFeeds,
    fractionMode: false,
    title: `Feeds: ${fmtCount(row.activeFeeds)} active distinct programming feeds${row.failedFeeds > 0 ? `, ${fmtCount(row.failedFeeds)} failed validation` : ""} (collapsed across SD/HD simulcasts and repeaters)`,
  });
  const streamsCell = renderMatrixMetricCell({
    label: "Streams",
    active: row.healthyStreams,
    total: row.matchedStreams,
    failed: row.failedStreams,
    unprobed: row.unprobedStreams,
    title: `Streams: ${fmtCount(row.healthyStreams)} healthy / ${fmtCount(row.matchedStreams)} matched candidates (${fmtCount(row.failedStreams)} failed, ${fmtCount(row.unprobedStreams)} unprobed)`,
  });
  return `
    <tr class="${rowCls}">
      <th scope="row"${scopeTitleAttr}>
        <div class="admin-matrix-scope">
          <span class="admin-matrix-scope-name">${escapeHtml(row.label)}</span>
          <span class="meta-pill">${escapeHtml(row.badge)}</span>
        </div>
      </th>
      ${slotsCell}
      ${stationsCell}
      ${feedsCell}
      ${streamsCell}
    </tr>
  `;
};

export type AdminFetchResult<T> =
  | { kind: "unauthorized" }
  | { kind: "forbidden" }
  | {
      kind: "ok";
      status: number;
      ok: true;
      data: Partial<T> & { error?: string };
    }
  | {
      kind: "http_error";
      status: number;
      ok: false;
      data: Partial<T> & { error?: string };
    };

export interface AdminFetchHooks {
  handleUnauthorized: (resp: Response) => boolean;
  onAdminDemoted: () => void;
}

/** Shared authenticated JSON fetch helper for `/api/admin/*` endpoints. */
export const adminFetchJson = async <T>(
  url: string,
  init: RequestInit,
  hooks: AdminFetchHooks,
): Promise<AdminFetchResult<T>> => {
  const resp = await fetch(url, init);
  if (hooks.handleUnauthorized(resp)) {
    return { kind: "unauthorized" };
  }
  if (resp.status === 403) {
    hooks.onAdminDemoted();
    return { kind: "forbidden" };
  }
  const data = (await resp.json().catch(() => ({}))) as Partial<T> & {
    error?: string;
  };
  return resp.ok
    ? { kind: "ok", status: resp.status, ok: true, data }
    : { kind: "http_error", status: resp.status, ok: false, data };
};

export type AdminBackgroundAction = "sync" | "rescan_failed";

export const renderAdminSyncHealthCard = (
  status: AdminStatusResponse,
  adminActionInFlight: boolean | AdminBackgroundAction | null = false,
): string => {
  const {
    pipeline_lock: lock,
    schedule,
    last_run: lastRun,
    coverage,
    probing,
  } = status;
  const activeAction: AdminBackgroundAction | null =
    adminActionInFlight === true ? "sync" : adminActionInFlight || null;
  const isSyncBusy = Boolean(
    lock.locked || schedule.sync_in_progress || activeAction !== null,
  );
  const isRescanFailedActive =
    activeAction === "rescan_failed" ||
    (isSyncBusy && lock.phases.includes("reprobe_failed"));
  const isFullSyncActive = isSyncBusy && !isRescanFailedActive;
  const lockParts: string[] = [];
  let lockTitle = "";
  if (lock.locked) {
    lockParts.push("Pipeline locked");
    if (lock.pid !== null) lockParts.push(`PID ${String(lock.pid)}`);
    if (lock.phases.length > 0) lockParts.push(lock.phases.join(", "));
    lockTitle = "A pipeline process currently holds state/pipeline.lock.";
  } else if (schedule.sync_in_progress) {
    lockParts.push("Sync starting");
    lockTitle = "A pipeline sync is starting.";
  } else {
    lockParts.push("Pipeline idle");
    lockTitle = "No pipeline job currently holds state/pipeline.lock.";
  }
  const lockClass =
    lock.locked || schedule.sync_in_progress ? "is-locked" : "is-idle";

  const schedDesc = schedule.enabled
    ? `Daily at ${schedule.time}${schedule.timezone ? ` (${schedule.timezone})` : ""}`
    : "Disabled";
  const nextRunDesc = schedule.next_run_at
    ? formatLogTimestamp(schedule.next_run_at) || "Scheduled"
    : "Not scheduled";
  const dueDesc =
    schedule.due_reasons.length > 0
      ? schedule.due_reasons.join(", ")
      : "All caches fresh";

  const lastWhen =
    formatIsoTimestamp(lastRun.finished_at || lastRun.started_at) || "";
  const lastDur = formatDuration(lastRun.duration_sec);
  // Pre-upgrade state inferred solely from `channel_mapping.json` lacks per-run
  // validation counters; `state/last_run.json` populates them from the next sync.
  const probeCountsKnown = lastRun.has_run && lastRun.trigger !== "existing";
  const unknownProbeTitle = !lastRun.has_run
    ? "No pipeline sync has been recorded yet."
    : "Per-run probe counts are recorded starting with the next sync.";
  const probeTooltipAttr = probeCountsKnown
    ? ""
    : ` title="${escapeHtml(unknownProbeTitle)}"`;
  const triggerLabel =
    lastRun.trigger === "existing"
      ? "pre-upgrade state"
      : lastRun.trigger === "rescan_failed"
        ? "rescan failed"
        : lastRun.trigger;
  const lastSummary = !lastRun.has_run
    ? "No runs recorded"
    : [`${lastRun.status} (${triggerLabel})`, lastWhen, lastDur]
        .filter(Boolean)
        .join(" · ");
  const runBadgeKind =
    lastRun.status === "ok"
      ? "ok"
      : lastRun.status === "error"
        ? "expired"
        : "neutral";

  const alertNotes: string[] = [];
  if (!status.sync_supported) {
    alertNotes.push(
      "Background scheduler is disabled in this server configuration.",
    );
  }
  if (lastRun.error) {
    alertNotes.push(`Last sync error: ${lastRun.error}`);
  }
  if (lastRun.validation_skipped_reason) {
    const valLabel =
      lastRun.probed_streams > 0
        ? "Validation stopped early"
        : "Validation skipped";
    alertNotes.push(`${valLabel}: ${lastRun.validation_skipped_reason}`);
  }

  const showGlobalRow =
    status.lineups.length > 1 ||
    (status.lineups.length === 0 && coverage.total_stations > 0);
  const matrixRows: string[] = [];
  if (showGlobalRow) {
    matrixRows.push(
      renderAdminMatrixRow(
        coverageRowFromGlobal(coverage, status.lineups.length),
      ),
    );
  }
  for (const lu of status.lineups) {
    matrixRows.push(renderAdminMatrixRow(coverageRowFromLineup(lu)));
  }
  const matrixHtml =
    matrixRows.length > 0
      ? `
        <div class="admin-matrix-wrap">
          <table class="admin-matrix" aria-label="Coverage Matrix">
            <thead>
              <tr>
                <th scope="col">Scope</th>
                <th scope="col" title="Lineup channel dial numbers">Slots</th>
                <th scope="col" title="Unique Gracenote station IDs">Stations</th>
                <th scope="col" title="Distinct linear feeds (collapses SD/HD &amp; repeaters)">Feeds</th>
                <th scope="col" title="Matched upstream Xtream stream candidates">Streams</th>
              </tr>
            </thead>
            <tbody>${matrixRows.join("")}</tbody>
          </table>
        </div>
      `
      : `<p class="field-hint">No lineup bundles exported yet.</p>`;

  const syncDeltasTitle = `Stations: ${fmtCount(lastRun.new_channels)} new, ${fmtCount(lastRun.changed_channels)} changed, ${fmtCount(lastRun.unchanged_channels)} unchanged, ${fmtCount(lastRun.removed_channels)} removed`;
  const probeSummaryHtml = probeCountsKnown
    ? `<span class="${lastRun.probed_ok > 0 ? "is-ok" : ""}">${fmtCount(lastRun.probed_ok)} ok</span> · <span class="${lastRun.probed_failed > 0 ? "is-bad" : ""}">${fmtCount(lastRun.probed_failed)} failed</span>`
    : "Pending next run";

  const rescanFailedDisabled =
    !status.sync_supported || isSyncBusy || coverage.failed_stations <= 0;
  const rescanFailedTitle =
    coverage.failed_stations > 0
      ? `Probe all candidate streams for ${fmtCount(coverage.failed_stations)} currently failed channel${coverage.failed_stations === 1 ? "" : "s"}`
      : "No currently failed channels to rescan";

  return `
    <div class="settings-group" id="admin-sync-health-card">
      <div class="admin-section-header">
        <h3>Sync, Lineup &amp; Probing Health</h3>
        <div class="admin-header-controls">
          <span id="admin-lock-pill" class="admin-lock-pill ${lockClass}" title="${escapeHtml(lockTitle)}">${escapeHtml(lockParts.join(" · "))}</span>
          <button
            id="admin-rescan-failed-btn"
            class="modal-btn"
            type="button"
            title="${escapeHtml(rescanFailedTitle)}"${rescanFailedDisabled ? " disabled" : ""}
          >${isRescanFailedActive ? "Rescanning…" : "Rescan Failed"}</button>
          <button
            id="admin-force-sync-btn"
            class="modal-btn primary-btn"
            type="button"${!status.sync_supported || isSyncBusy ? " disabled" : ""}
          >${isFullSyncActive ? "Syncing…" : "Force Sync Now"}</button>
        </div>
      </div>
      ${alertNotes.map((msg) => `<div class="settings-alert-note">${escapeHtml(msg)}</div>`).join("")}
      <div class="admin-meta-grid">
        <div class="admin-meta-item">
          <span class="admin-meta-label">Schedule</span>
          <span class="admin-meta-value">${escapeHtml(schedDesc)}</span>
        </div>
        <div class="admin-meta-item">
          <span class="admin-meta-label">Next Scheduled Sync</span>
          <span class="admin-meta-value">${escapeHtml(nextRunDesc)}</span>
        </div>
        <div class="admin-meta-item">
          <span class="admin-meta-label">Last Sync Outcome</span>
          <span class="admin-meta-value"><span class="sub-badge is-${runBadgeKind}">${escapeHtml(lastSummary)}</span></span>
        </div>
        <div class="admin-meta-item">
          <span class="admin-meta-label">Due Caches</span>
          <span class="admin-meta-value">${escapeHtml(dueDesc)}</span>
        </div>
      </div>
      <div class="admin-subheading-row">
        <span class="admin-subheading">Last Sync &amp; Validation Queue</span>
        ${coverage.raw_catalog_streams > 0 ? `<span class="field-hint">${fmtCount(coverage.raw_catalog_streams)} catalog streams</span>` : ""}
      </div>
      <div class="admin-sync-strip">
        <div class="admin-sync-card" title="${escapeHtml(syncDeltasTitle)}">
          <span class="admin-sync-label">Station Deltas</span>
          <span class="admin-sync-value">+${fmtCount(lastRun.new_channels)} · ~${fmtCount(lastRun.changed_channels)}</span>
          <span class="admin-sync-sub">=${fmtCount(lastRun.unchanged_channels)} · -${fmtCount(lastRun.removed_channels)}</span>
        </div>
        <div class="admin-sync-card"${probeTooltipAttr}>
          <span class="admin-sync-label">Last Run Probes</span>
          <span class="admin-sync-value">${probeCountsKnown ? `${fmtCount(lastRun.probed_streams)} probed` : "—"}</span>
          <span class="admin-sync-sub">${probeSummaryHtml}</span>
        </div>
        <div class="admin-sync-card">
          <span class="admin-sync-label">Unprobed</span>
          <span class="admin-sync-value">${fmtCount(probing.unprobed)}</span>
          <span class="admin-sync-sub">${probing.unprobed === 1 ? "stream" : "streams"}</span>
        </div>
        <div class="admin-sync-card${probing.due_now > 0 ? " is-warn" : ""}">
          <span class="admin-sync-label">Due Now</span>
          <span class="admin-sync-value">${probing.validation_enabled ? fmtCount(probing.due_now) : "Off"}</span>
          <span class="admin-sync-sub">${probing.validation_enabled ? (probing.due_now === 1 ? "stream" : "streams") : "validation disabled"}</span>
        </div>
      </div>
      <div class="admin-subheading-row">
        <span class="admin-subheading">Coverage Matrix (Slots &rarr; Stations &rarr; Feeds &rarr; Streams)</span>
        <span class="field-hint">${fmtCount(status.lineups.length)} lineup${status.lineups.length === 1 ? "" : "s"}</span>
      </div>
      ${matrixHtml}
    </div>
  `;
};

const normalizeUpstreamStatus = (
  status: string,
): "ok" | "degraded" | "error" | "unknown" => {
  const s = (status || "").trim().toLowerCase();
  if (s === "ok") return "ok";
  if (s === "degraded") return "degraded";
  if (s === "error") return "error";
  return "unknown";
};

const normalizeAlertSeverity = (severity: string): "warning" | "error" =>
  (severity || "").trim().toLowerCase() === "warning" ? "warning" : "error";

const upstreamServiceBadge = (
  status: "ok" | "degraded" | "error" | "unknown",
): { cls: string; label: string } => {
  if (status === "ok") return { cls: "is-ok", label: "Online" };
  if (status === "degraded") return { cls: "is-warn", label: "Warning" };
  if (status === "error") return { cls: "is-expired", label: "Down" };
  return { cls: "is-neutral", label: "Unknown" };
};

export const renderAdminUpstreamHealthCard = (
  health: AdminUpstreamHealth | null | undefined,
  checkInFlight = false,
  loadError = "",
): string => {
  if (!health) {
    return `
      <div class="settings-group" id="admin-upstream-health-card">
        <div class="admin-section-header">
          <h3>Upstream Services &amp; Alerts</h3>
          <span class="sub-badge is-neutral">${loadError ? "Unavailable" : "Loading…"}</span>
        </div>
        ${
          loadError
            ? `<div class="settings-alert-note">${escapeHtml(loadError)}</div>`
            : `<p class="field-hint">Loading upstream service health and alert state…</p>`
        }
      </div>
    `;
  }

  const isChecking = Boolean(checkInFlight || health.checking);
  const alertCount = health.active_alerts.length;
  const hasErrorAlert = health.active_alerts.some(
    (al) => normalizeAlertSeverity(al.severity) === "error",
  );
  let alertPillCls = "is-neutral";
  let alertPillLabel = "Alerts Off";
  if (alertCount > 0) {
    alertPillCls = hasErrorAlert ? "is-expired" : "is-warn";
    const countLabel = `${fmtCount(alertCount)} Active Alert${alertCount === 1 ? "" : "s"}`;
    alertPillLabel =
      health.alerts_enabled && !health.email_configured
        ? `${countLabel} · SMTP Off`
        : countLabel;
  } else if (health.alerts_enabled) {
    if (health.email_configured) {
      alertPillCls = "is-ok";
      alertPillLabel = "Email Alerts Active";
    } else {
      alertPillCls = "is-warn";
      alertPillLabel = "SMTP Not Configured";
    }
  }

  const intervalDesc = health.enabled
    ? `Auto-check every ${Math.round(health.interval_minutes)}m`
    : "Periodic checks disabled";
  const checkedFmt = formatLogTimestamp(health.last_checked_at);
  const checkedDesc = checkedFmt
    ? `Last checked ${checkedFmt}`
    : "Initial check pending";

  const servicesHtml =
    health.services.length > 0
      ? `
        <div class="admin-health-grid">
          ${health.services
            .map((svc) => {
              const normStatus = normalizeUpstreamStatus(svc.status);
              const badge = upstreamServiceBadge(normStatus);
              const detailAttr = svc.detail
                ? ` title="${escapeHtml(svc.detail)}"`
                : "";
              return `
                <div class="admin-health-card is-status-${normStatus}"${detailAttr}>
                  <div class="admin-health-card-top">
                    <div class="admin-health-card-title">
                      <span class="admin-health-name">${escapeHtml(svc.name)}</span>
                      <span class="meta-pill">${escapeHtml(svc.target)}</span>
                    </div>
                    <span class="sub-badge ${badge.cls}">${escapeHtml(badge.label)}</span>
                  </div>
                  <div class="admin-health-summary">${escapeHtml(svc.summary)}</div>
                  ${
                    svc.detail
                      ? `<div class="admin-health-detail">${escapeHtml(svc.detail)}</div>`
                      : ""
                  }
                </div>
              `;
            })
            .join("")}
        </div>
      `
      : `<p class="field-hint">No upstream probe results yet. Click <strong>Check Now</strong> to run a metadata-only health check.</p>`;

  const alertsHtml =
    alertCount > 0
      ? `
        <div class="admin-active-alerts" role="region" aria-label="Active alerts">
          ${health.active_alerts
            .map((al) => {
              const normSev = normalizeAlertSeverity(al.severity);
              const sevCls = normSev === "warning" ? "is-warn" : "is-expired";
              const sevLabel = normSev === "warning" ? "WARNING" : "ALERT";
              const seenWhen = formatLogTimestamp(al.first_seen_at);
              const pendingBadge = al.pending_delivery
                ? `<span class="sub-badge is-warn">Pending SMTP retry</span>`
                : "";
              return `
                <div class="admin-alert-row is-${normSev}" role="alert">
                  <div class="admin-alert-row-head">
                    <span class="sub-badge ${sevCls}">${sevLabel}</span>
                    <strong>${escapeHtml(al.title)}</strong>
                    ${pendingBadge}
                    ${seenWhen ? `<span class="field-hint">Since ${escapeHtml(seenWhen)}</span>` : ""}
                  </div>
                  ${
                    al.detail
                      ? `<div class="admin-alert-row-detail">${escapeHtml(al.detail)}</div>`
                      : ""
                  }
                </div>
              `;
            })
            .join("")}
        </div>
      `
      : "";

  return `
    <div class="settings-group" id="admin-upstream-health-card">
      <div class="admin-section-header">
        <div class="admin-health-header-left">
          <h3>Upstream Services &amp; Alerts</h3>
          <span class="field-hint">${escapeHtml(intervalDesc)} · ${escapeHtml(checkedDesc)}</span>
        </div>
        <div class="admin-header-controls">
          <span id="admin-alerts-pill" class="sub-badge ${alertPillCls}">${escapeHtml(alertPillLabel)}</span>
          <button
            id="admin-health-check-btn"
            class="modal-btn"
            type="button"${isChecking ? ' disabled aria-busy="true"' : ""}
          >${isChecking ? "Checking…" : "Check Now"}</button>
        </div>
      </div>
      ${alertsHtml}
      ${servicesHtml}
    </div>
  `;
};

export interface LogViewerDomDeps {
  elLogViewerOverlay?: HTMLElement | null;
  elLogViewerBackdrop?: HTMLElement | null;
  elLogViewerCloseBtn?: HTMLElement | null;
  elLogViewerStreamTabs?: HTMLElement | null;
  elLogViewerSourceBadge?: HTMLElement | null;
  elLogViewerMeta?: HTMLElement | null;
  elLogViewerBanner?: HTMLElement | null;
  elLogViewerScroll?: HTMLElement | null;
  elLogViewerContent?: HTMLElement | null;
  elLogViewerStatus?: HTMLElement | null;
  elLogViewerStats?: HTMLElement | null;
  elLogViewerWrapBtn?: HTMLButtonElement | null;
  elLogViewerBottomBtn?: HTMLButtonElement | null;
  elLogViewerCopyBtn?: HTMLButtonElement | null;
  elLogViewerRefreshBtn?: HTMLButtonElement | null;
}

export interface LogViewerController {
  openLogViewerModal(stream?: LogStreamId): Promise<void>;
  closeLogViewerModal(restore?: boolean): void;
  isLogViewerOpen(): boolean;
  setLastStreams(streams: readonly AdminLogStreamInfo[]): void;
  getLastStreams(): readonly AdminLogStreamInfo[];
  reset(): void;
}

export interface LogViewerControllerDeps extends LogViewerDomDeps {
  clipboard: ClipboardCopyHelper;
  isAdmin: () => boolean;
  handleUnauthorized: (resp: Response) => boolean;
  onAdminDemoted: () => void;
  onOpenStateChange: (open: boolean) => void;
  getFallbackFocusEl: () => HTMLElement | null;
}

export const createLogViewerController = (
  deps: LogViewerControllerDeps,
): LogViewerController => {
  const {
    elLogViewerOverlay = null,
    elLogViewerBackdrop = null,
    elLogViewerCloseBtn = null,
    elLogViewerStreamTabs = null,
    elLogViewerSourceBadge = null,
    elLogViewerMeta = null,
    elLogViewerBanner = null,
    elLogViewerScroll = null,
    elLogViewerContent = null,
    elLogViewerStatus = null,
    elLogViewerStats = null,
    elLogViewerWrapBtn = null,
    elLogViewerBottomBtn = null,
    elLogViewerCopyBtn = null,
    elLogViewerRefreshBtn = null,
    clipboard,
    isAdmin,
    handleUnauthorized,
    onAdminDemoted,
    onOpenStateChange,
    getFallbackFocusEl,
  } = deps;

  let lastFocusedBeforeLogViewer: HTMLElement | null = null;
  let logRequestSeq = 0;
  let activeLogStream: LogStreamId = "error";
  let lastLogStreams: AdminLogStreamInfo[] = [];
  let logWrapLines = false;
  let lastLogContent = "";

  const isLogViewerOpen = (): boolean =>
    Boolean(elLogViewerOverlay && !elLogViewerOverlay.hidden);

  const setLogViewerStatus = (
    msg: string,
    kind: SettingsStatusKind = "",
  ): void => {
    if (!elLogViewerStatus) return;
    elLogViewerStatus.textContent = msg;
    elLogViewerStatus.className = `log-viewer-status${kind ? ` is-${kind}` : ""}`;
  };

  const syncLogStreamTabs = (
    streams: readonly AdminLogStreamInfo[] = [],
  ): void => {
    if (!elLogViewerStreamTabs) return;
    const byStream = new Map<string, AdminLogStreamInfo>(
      streams.map((entry) => [entry.stream, entry]),
    );
    elLogViewerStreamTabs
      .querySelectorAll<HTMLButtonElement>("[data-log-stream]")
      .forEach((btn) => {
        const streamId = normalizeLogStream(btn.dataset["logStream"]);
        const info = byStream.get(streamId);
        const isActive = streamId === activeLogStream;
        const available = info ? Boolean(info.available) : true;
        if (!btn.id) {
          btn.id = `log-stream-tab-${streamId}`;
        }
        btn.setAttribute("aria-controls", "log-viewer-scroll");
        btn.classList.toggle("active", isActive);
        btn.classList.toggle("is-unavailable", !available);
        btn.disabled = !available;
        btn.setAttribute("aria-selected", isActive ? "true" : "false");
        btn.setAttribute("aria-disabled", available ? "false" : "true");
        btn.setAttribute("tabindex", isActive && available ? "0" : "-1");
        if (info?.message) {
          btn.title = info.message;
        } else if (info?.label) {
          btn.title = info.label;
        } else {
          btn.removeAttribute("title");
        }
      });
    if (elLogViewerScroll) {
      elLogViewerScroll.setAttribute(
        "aria-labelledby",
        `log-stream-tab-${activeLogStream}`,
      );
    }
  };

  const syncLogWrapDom = (): void => {
    if (elLogViewerContent) {
      elLogViewerContent.classList.toggle("is-wrapped", logWrapLines);
    }
    if (elLogViewerWrapBtn) {
      elLogViewerWrapBtn.classList.toggle("active", logWrapLines);
      elLogViewerWrapBtn.setAttribute(
        "aria-pressed",
        logWrapLines ? "true" : "false",
      );
    }
  };

  const scrollLogToBottom = (): void => {
    if (!elLogViewerScroll) return;
    elLogViewerScroll.scrollTop = Number(elLogViewerScroll.scrollHeight || 0);
  };

  const resetLogViewerDisplay = (stream: LogStreamId): void => {
    const title = LOG_STREAM_TITLES[stream];
    const loadingText = `Loading ${title.toLowerCase()}…`;
    lastLogContent = "";
    if (elLogViewerSourceBadge) {
      elLogViewerSourceBadge.textContent = title;
    }
    if (elLogViewerMeta) {
      elLogViewerMeta.textContent = loadingText;
    }
    if (elLogViewerBanner) {
      elLogViewerBanner.textContent = "";
      elLogViewerBanner.hidden = true;
      elLogViewerBanner.className = "log-viewer-banner";
    }
    if (elLogViewerContent) {
      elLogViewerContent.textContent = loadingText;
    }
    if (elLogViewerStats) {
      elLogViewerStats.textContent = "";
    }
    if (elLogViewerCopyBtn) elLogViewerCopyBtn.disabled = true;
    if (elLogViewerBottomBtn) elLogViewerBottomBtn.disabled = true;
  };

  const renderLogViewerResponse = (data: AdminLogResponse): void => {
    const streamId = normalizeLogStream(data.stream);
    activeLogStream = streamId;
    if (Array.isArray(data.streams) && data.streams.length > 0) {
      lastLogStreams = data.streams;
      syncLogStreamTabs(data.streams);
    } else if (elLogViewerScroll) {
      elLogViewerScroll.setAttribute(
        "aria-labelledby",
        `log-stream-tab-${streamId}`,
      );
    }
    lastLogContent = data.content || "";
    if (elLogViewerSourceBadge) {
      elLogViewerSourceBadge.textContent =
        data.label ||
        (data.source === "file" ? `${streamId}.log` : data.source);
    }
    if (elLogViewerMeta) {
      const srcDesc =
        data.source === "file"
          ? "File log"
          : data.source === "memory"
            ? "Process memory ring buffer"
            : `${LOG_STREAM_TITLES[streamId]} unavailable`;
      const modStr = formatLogTimestamp(data.modified_at);
      elLogViewerMeta.textContent = modStr
        ? `${srcDesc} · Last entry ${modStr}`
        : srcDesc;
    }
    if (elLogViewerBanner) {
      const notes: string[] = [];
      if (data.message) notes.push(data.message);
      if (data.truncated) {
        notes.push(
          `Showing trailing ${formatByteSize(data.returned_bytes)} of ${formatByteSize(data.total_bytes)}.`,
        );
      }
      if (notes.length > 0) {
        elLogViewerBanner.textContent = notes.join(" ");
        elLogViewerBanner.hidden = false;
        elLogViewerBanner.className = `log-viewer-banner${!data.available ? " is-warn" : ""}`;
      } else {
        elLogViewerBanner.textContent = "";
        elLogViewerBanner.hidden = true;
        elLogViewerBanner.className = "log-viewer-banner";
      }
    }
    if (elLogViewerContent) {
      elLogViewerContent.textContent =
        lastLogContent ||
        data.message ||
        `No ${streamId} log entries recorded yet.`;
    }
    if (elLogViewerCopyBtn) {
      elLogViewerCopyBtn.disabled = !lastLogContent;
    }
    if (elLogViewerBottomBtn) {
      elLogViewerBottomBtn.disabled = !lastLogContent;
    }
    if (elLogViewerStats) {
      const linesLabel = data.line_count === 1 ? "line" : "lines";
      const sizeStr = data.truncated
        ? `${formatByteSize(data.returned_bytes)} / ${formatByteSize(data.total_bytes)}`
        : formatByteSize(data.returned_bytes);
      elLogViewerStats.textContent = `${String(data.line_count)} ${linesLabel} · ${sizeStr}`;
    }
    scrollLogToBottom();
  };

  const applyLogLoadError = (msg: string): void => {
    setLogViewerStatus(msg, "error");
    if (!lastLogContent && elLogViewerContent) {
      elLogViewerContent.textContent = msg;
    }
    if (elLogViewerMeta && !lastLogContent) {
      elLogViewerMeta.textContent = "Unable to load log";
    }
    if (elLogViewerCopyBtn) elLogViewerCopyBtn.disabled = !lastLogContent;
    if (elLogViewerBottomBtn) elLogViewerBottomBtn.disabled = !lastLogContent;
  };

  const loadLogStream = async (stream: LogStreamId): Promise<void> => {
    if (!elLogViewerOverlay || elLogViewerOverlay.hidden || !isAdmin()) return;
    const reqSeq = ++logRequestSeq;
    activeLogStream = stream;
    const title = LOG_STREAM_TITLES[stream];
    if (elLogViewerRefreshBtn) {
      elLogViewerRefreshBtn.disabled = true;
    }
    setLogViewerStatus(`Loading ${title.toLowerCase()}…`);
    try {
      const resp = await fetch(`/api/admin/logs/${encodeURIComponent(stream)}`);
      if (handleUnauthorized(resp)) {
        closeLogViewerModal(false);
        return;
      }
      const payload = (await resp.json().catch(() => ({}))) as Partial<
        AdminLogResponse
      > & { error?: string };
      if (
        reqSeq !== logRequestSeq ||
        !elLogViewerOverlay ||
        elLogViewerOverlay.hidden
      ) {
        return;
      }
      if (!resp.ok) {
        const msg =
          payload.error ||
          `Unable to load ${title.toLowerCase()} (HTTP ${resp.status})`;
        applyLogLoadError(msg);
        if (resp.status === 403) {
          onAdminDemoted();
          return;
        }
        return;
      }
      renderLogViewerResponse(payload as AdminLogResponse);
      setLogViewerStatus("");
    } catch (err: unknown) {
      if (
        reqSeq !== logRequestSeq ||
        !elLogViewerOverlay ||
        elLogViewerOverlay.hidden
      ) {
        return;
      }
      applyLogLoadError(
        `Unable to load ${title.toLowerCase()}: ${errorMessage(err)}`,
      );
    } finally {
      if (reqSeq === logRequestSeq && elLogViewerRefreshBtn) {
        elLogViewerRefreshBtn.disabled = false;
      }
    }
  };

  const resolveCloseFallbackFocus = (): HTMLElement | null => {
    if (typeof document !== "undefined") {
      const preferred = document.getElementById(
        `open-log-stream-${activeLogStream}`,
      ) as (HTMLElement & { disabled?: boolean }) | null;
      if (preferred && !preferred.disabled) {
        return preferred;
      }
      for (const streamId of LOG_STREAM_ORDER) {
        const cand = document.getElementById(
          `open-log-stream-${streamId}`,
        ) as (HTMLElement & { disabled?: boolean }) | null;
        if (cand && !cand.disabled) {
          return cand;
        }
      }
    }
    return getFallbackFocusEl();
  };

  const closeLogViewerModal = (restore = true): void => {
    logRequestSeq += 1;
    lastLogContent = "";
    clipboard.clearTimers();
    if (!elLogViewerOverlay || elLogViewerOverlay.hidden) {
      lastFocusedBeforeLogViewer = null;
      return;
    }
    elLogViewerOverlay.hidden = true;
    onOpenStateChange(false);
    if (restore) {
      restoreFocus(lastFocusedBeforeLogViewer, resolveCloseFallbackFocus());
    }
    lastFocusedBeforeLogViewer = null;
  };

  const openLogViewerModal = async (stream?: LogStreamId): Promise<void> => {
    if (!elLogViewerOverlay || !isAdmin()) return;
    if (elLogViewerOverlay.hidden) {
      lastFocusedBeforeLogViewer =
        typeof document !== "undefined"
          ? (document.activeElement as HTMLElement | null)
          : null;
    }
    let initialStream: LogStreamId = "error";
    if (stream !== undefined) {
      initialStream = normalizeLogStream(stream);
    } else if (lastLogStreams.length > 0) {
      const firstAvail = lastLogStreams.find((s) => s.available);
      initialStream = normalizeLogStream(firstAvail?.stream);
    }
    activeLogStream = initialStream;
    resetLogViewerDisplay(initialStream);
    syncLogStreamTabs(lastLogStreams);
    syncLogWrapDom();
    elLogViewerOverlay.hidden = false;
    onOpenStateChange(true);
    elLogViewerCloseBtn?.focus();
    await loadLogStream(initialStream);
  };

  const handleCopyLogContent = async (): Promise<void> => {
    if (!lastLogContent) return;
    try {
      await clipboard.copyText(lastLogContent);
      clipboard.flashButtonLabel(elLogViewerCopyBtn);
      setLogViewerStatus("Copied log to clipboard.", "ok");
    } catch (err: unknown) {
      setLogViewerStatus(`Copy failed: ${errorMessage(err)}`, "error");
    }
  };

  const selectLogStreamTab = (
    nextStream: LogStreamId,
    opts: { focusTab?: boolean } = {},
  ): void => {
    if (nextStream === activeLogStream && lastLogContent) {
      if (opts.focusTab && elLogViewerStreamTabs) {
        const curBtn = elLogViewerStreamTabs.querySelector<HTMLButtonElement>(
          `[data-log-stream="${nextStream}"]`,
        );
        curBtn?.focus();
      }
      return;
    }
    if (nextStream !== activeLogStream) {
      resetLogViewerDisplay(nextStream);
    }
    activeLogStream = nextStream;
    syncLogStreamTabs(lastLogStreams);
    if (opts.focusTab && elLogViewerStreamTabs) {
      const targetBtn = elLogViewerStreamTabs.querySelector<HTMLButtonElement>(
        `[data-log-stream="${nextStream}"]`,
      );
      targetBtn?.focus();
    }
    void loadLogStream(nextStream);
  };

  if (elLogViewerBackdrop) {
    elLogViewerBackdrop.addEventListener("click", () => {
      closeLogViewerModal();
    });
  }
  if (elLogViewerCloseBtn) {
    elLogViewerCloseBtn.addEventListener("click", () => {
      closeLogViewerModal();
    });
  }
  if (elLogViewerStreamTabs) {
    elLogViewerStreamTabs.addEventListener("click", (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      const btn = target
        ? target.closest<HTMLButtonElement>("[data-log-stream]")
        : null;
      if (
        !btn ||
        btn.disabled ||
        btn.classList.contains("is-unavailable") ||
        btn.getAttribute("aria-disabled") === "true"
      ) {
        return;
      }
      selectLogStreamTab(normalizeLogStream(btn.dataset["logStream"]));
    });
    elLogViewerStreamTabs.addEventListener("keydown", (e: KeyboardEvent) => {
      const enabledBtns = Array.from(
        elLogViewerStreamTabs.querySelectorAll<HTMLButtonElement>(
          "[data-log-stream]",
        ),
      ).filter(
        (b) =>
          !b.disabled &&
          !b.classList.contains("is-unavailable") &&
          b.getAttribute("aria-disabled") !== "true",
      );
      if (enabledBtns.length === 0) return;
      const activeBtn =
        enabledBtns.find(
          (b) => normalizeLogStream(b.dataset["logStream"]) === activeLogStream,
        ) ?? enabledBtns[0]!;
      handleTablistKeydown(e, {
        items: enabledBtns,
        activeItem: activeBtn,
        onSelect: (targetBtn) => {
          selectLogStreamTab(normalizeLogStream(targetBtn.dataset["logStream"]), {
            focusTab: true,
          });
        },
      });
    });
  }
  if (elLogViewerWrapBtn) {
    elLogViewerWrapBtn.addEventListener("click", () => {
      logWrapLines = !logWrapLines;
      syncLogWrapDom();
    });
  }
  if (elLogViewerBottomBtn) {
    elLogViewerBottomBtn.addEventListener("click", () => {
      scrollLogToBottom();
    });
  }
  if (elLogViewerCopyBtn) {
    elLogViewerCopyBtn.addEventListener("click", () => {
      void handleCopyLogContent();
    });
  }
  if (elLogViewerRefreshBtn) {
    elLogViewerRefreshBtn.addEventListener("click", () => {
      void loadLogStream(activeLogStream);
    });
  }

  return {
    openLogViewerModal,
    closeLogViewerModal,
    isLogViewerOpen,
    setLastStreams: (streams: readonly AdminLogStreamInfo[]): void => {
      lastLogStreams = [...streams];
    },
    getLastStreams: (): readonly AdminLogStreamInfo[] => lastLogStreams,
    reset: (): void => {
      lastLogStreams = [];
      closeLogViewerModal(false);
    },
  };
};

export interface AdminDashboardControllerDeps {
  elSyncSlot: HTMLElement | null;
  elHealthSlot?: HTMLElement | null;
  elLogsSlot: HTMLElement | null;
  logViewer?: LogViewerDomDeps;
  clipboard?: ClipboardCopyHelper;
  setStatus: (msg: string, kind?: SettingsStatusKind) => void;
  handleUnauthorized: (resp: Response) => boolean;
  onAdminDemoted: () => void;
  onVersionLoaded?: (version: string) => void;
  onBackgroundPollTick?: () => void;
  getFallbackFocusEl: () => HTMLElement | null;
  isPageVisible?: () => boolean;
  adminPollIntervalMs?: number;
  adminActivePollIntervalMs?: number;
}

export interface AdminDashboardController {
  loadAdminStatus(
    forceRefresh?: boolean,
    preserveStatus?: boolean,
  ): Promise<boolean>;
  refreshAdminStatusInPlace(): Promise<void>;
  handleForceSyncNow(btn: HTMLButtonElement): Promise<void>;
  handleRescanFailed(btn: HTMLButtonElement): Promise<void>;
  handleRunHealthCheck(btn: HTMLButtonElement): Promise<void>;
  syncAdminPolling(): void;
  stopAdminPolling(): void;
  isPollingActive(): boolean;
  getLastStatus(): AdminStatusResponse | null;
  openLogViewerModal(stream?: LogStreamId): Promise<void>;
  closeLogViewerModal(restore?: boolean): void;
  isLogViewerOpen(): boolean;
  destroy(): void;
}

/** Controller managing Sync/Coverage Health, Rescan/Sync actions & Logs. */
export const createAdminDashboardController = (
  deps: AdminDashboardControllerDeps,
): AdminDashboardController => {
  const {
    elSyncSlot,
    elHealthSlot = null,
    elLogsSlot,
    logViewer = {},
    clipboard = createClipboardCopyHelper(),
    setStatus,
    handleUnauthorized,
    onAdminDemoted,
    onVersionLoaded,
    onBackgroundPollTick,
    getFallbackFocusEl,
    isPageVisible = (): boolean =>
      typeof document === "undefined" || document.visibilityState !== "hidden",
    adminPollIntervalMs = ADMIN_REFRESH_INTERVAL_MS,
    adminActivePollIntervalMs = ADMIN_ACTIVE_REFRESH_INTERVAL_MS,
  } = deps;

  const listenerAbort =
    typeof AbortController === "function" ? new AbortController() : null;
  const listenerOpts = listenerAbort ? { signal: listenerAbort.signal } : undefined;

  let lastAdminStatus: AdminStatusResponse | null = null;
  let adminLoadError = "";
  let adminBackgroundRefreshInFlight = false;
  let adminActionInFlight: AdminBackgroundAction | null = null;
  let healthCheckInFlight = false;
  let adminRequestSeq = 0;
  let lastStatusFetchErrored = false;
  let isAdminActive = true;
  let destroyed = false;

  const logViewerCtrl = createLogViewerController({
    ...logViewer,
    clipboard,
    isAdmin: (): boolean => isAdminActive,
    handleUnauthorized,
    onAdminDemoted: (): void => {
      isAdminActive = false;
      stopAdminPolling();
      logViewerCtrl.closeLogViewerModal(false);
      onAdminDemoted();
    },
    onOpenStateChange: (): void => {
      syncAdminPolling();
    },
    getFallbackFocusEl,
  });

  const renderLogsCard = (logs: readonly AdminLogStreamInfo[]): string => `
    <div class="settings-group" id="admin-logs-card">
      <div class="admin-section-header">
        <h3>Server Logs</h3>
        <span class="field-hint">Switch across Error, Audit, and Access streams inside the log console.</span>
      </div>
      ${renderLogButtonsMarkup(logs)}
    </div>
  `;

  const patchDom = (
    status: AdminStatusResponse | null,
    loadError = "",
  ): void => {
    if (status) {
      lastAdminStatus = status;
      adminLoadError = "";
      if (status.version) {
        onVersionLoaded?.(status.version);
      }
      if (Array.isArray(status.logs)) {
        logViewerCtrl.setLastStreams(status.logs);
      }
    } else if (loadError) {
      adminLoadError = loadError;
    }

    if (elSyncSlot) {
      const syncHtml = status
        ? renderAdminSyncHealthCard(status, adminActionInFlight)
        : `
          <div class="settings-group" id="admin-sync-health-card">
            <div class="admin-section-header">
              <h3>Sync, Lineup &amp; Probing Health</h3>
              <span id="admin-lock-pill" class="admin-lock-pill">${adminLoadError ? "Unavailable" : "Loading…"}</span>
            </div>
            ${
              adminLoadError
                ? `<div class="settings-alert-note">${escapeHtml(adminLoadError)}</div>`
                : `<p class="field-hint">Loading pipeline schedule, lineup health, and validation status…</p>`
            }
          </div>
        `;
      replaceHtmlPreservingFocus(elSyncSlot, syncHtml);
    }

    if (elHealthSlot) {
      replaceHtmlPreservingFocus(
        elHealthSlot,
        renderAdminUpstreamHealthCard(
          status ? status.upstream_health : null,
          healthCheckInFlight,
          adminLoadError,
        ),
      );
    }

    if (elLogsSlot) {
      const logs = status ? status.logs : logViewerCtrl.getLastStreams();
      replaceHtmlPreservingFocus(
        elLogsSlot,
        renderLogsCard(logs.length > 0 ? logs : defaultUnloadedLogStreams()),
      );
    }
  };

  const desiredAdminPollIntervalMs = (): number => {
    if (adminPollIntervalMs <= 0) return 0;
    const isBusy = Boolean(
      healthCheckInFlight ||
        (lastAdminStatus &&
          (lastAdminStatus.pipeline_lock.locked ||
            lastAdminStatus.schedule.sync_in_progress ||
            lastAdminStatus.upstream_health?.checking ||
            lastAdminStatus.tuners.some((t) => t.releasing))),
    );
    if (isBusy) {
      return Math.min(
        adminPollIntervalMs,
        Math.max(500, adminActivePollIntervalMs),
      );
    }
    return adminPollIntervalMs;
  };

  const refreshAdminStatusInPlace = async (): Promise<void> => {
    if (
      destroyed ||
      !isAdminActive ||
      adminBackgroundRefreshInFlight ||
      logViewerCtrl.isLogViewerOpen() ||
      !isPageVisible()
    ) {
      return;
    }
    const seqAtStart = adminRequestSeq;
    adminBackgroundRefreshInFlight = true;
    try {
      const res = await adminFetchJson<AdminStatusResponse>(
        "/api/admin/status",
        {},
        {
          handleUnauthorized,
          onAdminDemoted: (): void => {
            isAdminActive = false;
            stopAdminPolling();
            onAdminDemoted();
          },
        },
      );
      if (res.kind !== "ok") return;
      if (destroyed || seqAtStart !== adminRequestSeq || !isAdminActive) return;
      patchDom(res.data as AdminStatusResponse);
      if (lastStatusFetchErrored) {
        lastStatusFetchErrored = false;
        setStatus("");
      }
      syncAdminPolling();
      onBackgroundPollTick?.();
    } catch {
      // Transient background polling errors are ignored cleanly.
    } finally {
      adminBackgroundRefreshInFlight = false;
    }
  };

  const adminPoller = createAdaptivePoller({
    shouldPoll: (): boolean =>
      !destroyed && isAdminActive && !logViewerCtrl.isLogViewerOpen(),
    getIntervalMs: desiredAdminPollIntervalMs,
    onTick: refreshAdminStatusInPlace,
  });

  const stopAdminPolling = (): void => {
    adminPoller.stop();
  };

  const syncAdminPolling = (): void => {
    adminPoller.sync();
  };

  const loadAdminStatus = async (
    forceRefresh = false,
    preserveStatus = false,
  ): Promise<boolean> => {
    if (destroyed || !isAdminActive) return false;
    const reqSeq = ++adminRequestSeq;
    if (!lastAdminStatus) {
      patchDom(null, "");
    }
    if (!preserveStatus) {
      setStatus("Loading sync health & logs…");
    }
    try {
      const url = forceRefresh
        ? "/api/admin/status?refresh=1"
        : "/api/admin/status";
      const res = await adminFetchJson<AdminStatusResponse>(
        url,
        {},
        {
          handleUnauthorized,
          onAdminDemoted: (): void => {
            isAdminActive = false;
            stopAdminPolling();
            onAdminDemoted();
          },
        },
      );
      if (res.kind === "unauthorized" || res.kind === "forbidden") {
        return false;
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      if (destroyed || reqSeq !== adminRequestSeq || !isAdminActive) {
        return false;
      }
      patchDom(res.data as AdminStatusResponse);
      lastStatusFetchErrored = false;
      if (!preserveStatus) {
        setStatus("");
      }
      syncAdminPolling();
      return true;
    } catch (err: unknown) {
      if (destroyed || reqSeq !== adminRequestSeq || !isAdminActive) {
        return false;
      }
      const errMsg = `Unable to load admin status: ${errorMessage(err)}`;
      if (!lastAdminStatus) {
        patchDom(null, errMsg);
      }
      if (!preserveStatus || forceRefresh) {
        lastStatusFetchErrored = true;
        setStatus(errMsg, "error");
      }
      return false;
    }
  };

  const triggerBackgroundAction = async (
    action: AdminBackgroundAction,
    btn: HTMLButtonElement,
    cfg: {
      endpoint: string;
      busyLabel: string;
      pendingMsg: string;
      defaultSuccessMsg: string;
      errPrefix: string;
    },
  ): Promise<void> => {
    if (!isAdminActive || adminActionInFlight !== null) return;
    adminActionInFlight = action;
    btn.disabled = true;
    btn.textContent = cfg.busyLabel;
    const otherBtnId =
      action === "sync" ? "admin-rescan-failed-btn" : "admin-force-sync-btn";
    const otherBtn = elSyncSlot?.querySelector<HTMLButtonElement>(
      `#${otherBtnId}`,
    );
    if (otherBtn) otherBtn.disabled = true;
    setStatus(cfg.pendingMsg);
    let unauthorized = false;
    let reloaded = false;
    try {
      const res = await adminFetchJson<AdminSyncTriggerResponse>(
        cfg.endpoint,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        },
        {
          handleUnauthorized,
          onAdminDemoted: (): void => {
            isAdminActive = false;
            stopAdminPolling();
            onAdminDemoted();
          },
        },
      );
      if (res.kind === "unauthorized") {
        unauthorized = true;
        return;
      }
      if (res.kind === "forbidden") return;
      if (!isAdminActive || destroyed) return;
      if (!res.ok || !res.data.started) {
        setStatus(
          res.data.message ||
            res.data.error ||
            `${cfg.errPrefix} (HTTP ${res.status})`,
          "error",
        );
        adminActionInFlight = null;
        reloaded = await loadAdminStatus(false, true);
        return;
      }
      setStatus(res.data.message || cfg.defaultSuccessMsg, "ok");
      adminActionInFlight = null;
      reloaded = await loadAdminStatus(false, true);
    } catch (err: unknown) {
      if (isAdminActive && !destroyed) {
        setStatus(
          `Network error starting ${action === "sync" ? "sync" : "failed-channel rescan"}: ${errorMessage(err)}`,
          "error",
        );
      }
    } finally {
      adminActionInFlight = null;
      if (!unauthorized && !destroyed) {
        if (!reloaded && lastAdminStatus && isAdminActive) {
          patchDom(lastAdminStatus);
        }
        syncAdminPolling();
      }
    }
  };

  const handleForceSyncNow = (btn: HTMLButtonElement): Promise<void> =>
    triggerBackgroundAction("sync", btn, {
      endpoint: "/api/admin/sync",
      busyLabel: "Syncing…",
      pendingMsg: "Triggering pipeline sync…",
      defaultSuccessMsg: "Pipeline sync started in background.",
      errPrefix: "Sync failed",
    });

  const handleRescanFailed = (btn: HTMLButtonElement): Promise<void> =>
    triggerBackgroundAction("rescan_failed", btn, {
      endpoint: "/api/admin/rescan-failed",
      busyLabel: "Rescanning…",
      pendingMsg: "Triggering failed-channel rescan…",
      defaultSuccessMsg: "Failed-channel rescan started in background.",
      errPrefix: "Rescan failed",
    });

  const handleRunHealthCheck = async (
    btn: HTMLButtonElement,
  ): Promise<void> => {
    if (!isAdminActive || healthCheckInFlight) return;
    const hadFocus =
      typeof document !== "undefined" &&
      (document.activeElement === btn ||
        Boolean(elHealthSlot?.contains(document.activeElement)));
    healthCheckInFlight = true;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.textContent = "Checking…";
    setStatus("Checking upstream services…");
    let unauthorized = false;
    let updatedHealth: AdminUpstreamHealth | null = null;
    try {
      const res = await adminFetchJson<AdminHealthCheckResponse>(
        "/api/admin/health-check",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        },
        {
          handleUnauthorized,
          onAdminDemoted: (): void => {
            isAdminActive = false;
            stopAdminPolling();
            onAdminDemoted();
          },
        },
      );
      if (res.kind === "unauthorized") {
        unauthorized = true;
        return;
      }
      if (res.kind === "forbidden") return;
      if (!isAdminActive || destroyed) return;
      if (!res.ok || !res.data.ok || !res.data.upstream_health) {
        setStatus(
          res.data.message ||
            res.data.error ||
            `Health check failed (HTTP ${res.status})`,
          "error",
        );
        return;
      }
      updatedHealth = res.data.upstream_health;
      // Bump request seq so any older in-flight background poll cannot
      // overwrite the fresh manual health check result.
      adminRequestSeq += 1;
      if (lastAdminStatus) {
        lastAdminStatus = {
          ...lastAdminStatus,
          upstream_health: updatedHealth,
        };
      }
      setStatus(res.data.message || "Upstream health check completed.", "ok");
    } catch (err: unknown) {
      if (isAdminActive && !destroyed) {
        setStatus(
          `Network error running upstream health check: ${errorMessage(err)}`,
          "error",
        );
      }
    } finally {
      healthCheckInFlight = false;
      if (!unauthorized && !destroyed && isAdminActive) {
        if (lastAdminStatus) {
          patchDom(lastAdminStatus);
        } else if (updatedHealth && elHealthSlot) {
          replaceHtmlPreservingFocus(
            elHealthSlot,
            renderAdminUpstreamHealthCard(updatedHealth, false),
          );
        } else {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
          btn.textContent = "Check Now";
        }
        if (hadFocus && elHealthSlot) {
          const nextBtn = elHealthSlot.querySelector<HTMLElement>(
            "#admin-health-check-btn",
          );
          restoreFocus(nextBtn, getFallbackFocusEl());
        }
        syncAdminPolling();
      }
    }
  };

  if (elHealthSlot) {
    elHealthSlot.addEventListener(
      "click",
      (e: MouseEvent) => {
        const target = e.target as HTMLElement | null;
        const btn = target ? target.closest<HTMLButtonElement>("button") : null;
        if (!btn || btn.disabled) return;
        if (btn.id === "admin-health-check-btn") {
          void handleRunHealthCheck(btn);
        }
      },
      listenerOpts,
    );
  }

  if (elSyncSlot) {
    elSyncSlot.addEventListener(
      "click",
      (e: MouseEvent) => {
        const target = e.target as HTMLElement | null;
        const btn = target ? target.closest<HTMLButtonElement>("button") : null;
        if (!btn || btn.disabled) return;
        if (btn.id === "admin-force-sync-btn") {
          void handleForceSyncNow(btn);
        } else if (btn.id === "admin-rescan-failed-btn") {
          void handleRescanFailed(btn);
        }
      },
      listenerOpts,
    );
  }

  if (elLogsSlot) {
    elLogsSlot.addEventListener(
      "click",
      (e: MouseEvent) => {
        const target = e.target as HTMLElement | null;
        const btn = target
          ? target.closest<HTMLButtonElement>("[data-open-log-stream]")
          : null;
        if (
          !btn ||
          btn.disabled ||
          btn.classList.contains("is-disabled") ||
          btn.getAttribute("aria-disabled") === "true"
        ) {
          return;
        }
        void logViewerCtrl.openLogViewerModal(
          normalizeLogStream(btn.dataset["openLogStream"]),
        );
      },
      listenerOpts,
    );
  }

  return {
    loadAdminStatus,
    refreshAdminStatusInPlace,
    handleForceSyncNow,
    handleRescanFailed,
    handleRunHealthCheck,
    syncAdminPolling,
    stopAdminPolling,
    isPollingActive: (): boolean => adminPoller.isActive(),
    getLastStatus: (): AdminStatusResponse | null => lastAdminStatus,
    openLogViewerModal: logViewerCtrl.openLogViewerModal,
    closeLogViewerModal: logViewerCtrl.closeLogViewerModal,
    isLogViewerOpen: logViewerCtrl.isLogViewerOpen,
    destroy: (): void => {
      destroyed = true;
      adminRequestSeq += 1;
      stopAdminPolling();
      logViewerCtrl.reset();
      listenerAbort?.abort();
    },
  };
};
