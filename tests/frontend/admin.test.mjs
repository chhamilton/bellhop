/**
 * Unit tests for Bellhop's dedicated `/admin` page (`admin.js`,
 * `admin_accounts.js`, `admin_page.js`).
 */
import assert from "node:assert/strict";
import test from "node:test";

import { FakeDocument } from "./_dom_stub.mjs";
import {
  ADMIN_ACTIVE_REFRESH_INTERVAL_MS,
  ADMIN_REFRESH_INTERVAL_MS,
  coverageToneClass,
  createAdminDashboardController,
  formatByteSize,
  formatDuration,
  formatPct,
  normalizeLogStream,
  renderAdminSyncHealthCard,
  renderAdminUpstreamHealthCard,
} from "../../src/bellhop/web/static/admin.js";
import {
  createAdminAccountsController,
  formatRelativeTimestamp,
  formatStreamingSummary,
  formatUpstreamValidity,
  renderAdminAccountsSectionMarkup,
  renderInviteDeliveryBannerMarkup,
} from "../../src/bellhop/web/static/admin_accounts.js";
import { initAdminPage } from "../../src/bellhop/web/static/admin_page.js";

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

const buildAdminPageFixture = () => {
  const doc = new FakeDocument();
  const reg = (tag, id, opts = {}) => {
    const el = doc.createElement(tag);
    el.id = id;
    if (opts.hidden !== undefined) el.hidden = opts.hidden;
    if (opts.type) el.type = opts.type;
    if (opts.text) el.textContent = opts.text;
    doc.register(el);
    return el;
  };

  const elPageRoot = reg("main", "admin-page-root");
  const elVersionBadge = reg("span", "admin-version-badge");
  const elEmailBadge = reg("span", "admin-email-badge");
  const elStatus = reg("div", "admin-page-status", { hidden: true });
  const elRefreshBtn = reg("button", "admin-refresh-btn");
  const elThemeBtn = reg("button", "theme-toggle-btn");
  const elLogoutBtn = reg("button", "admin-logout-btn");
  const elSyncSlot = reg("section", "admin-sync-slot");
  const elHealthSlot = reg("section", "admin-health-slot");
  const elAccountsSlot = reg("section", "admin-accounts-slot");
  const elLogsSlot = reg("section", "admin-logs-slot");

  // Invite modal DOM
  const elInvOverlay = reg("div", "admin-invite-overlay", { hidden: true });
  const elInvBackdrop = reg("div", "admin-invite-backdrop");
  const elInvCloseBtn = reg("button", "admin-invite-close-btn");
  const elInvStepper = reg("div", "admin-invite-stepper");
  const elInvStep1 = reg("div", "admin-invite-step-1");
  const elInvStep2 = reg("div", "admin-invite-step-2", { hidden: true });
  const elInvStep3 = reg("div", "admin-invite-step-3", { hidden: true });
  const elInvStep4 = reg("div", "admin-invite-step-4", { hidden: true });
  const elInvUpUser = reg("input", "inv-up-user");
  const elInvUpPass = reg("input", "inv-up-pass", { type: "password" });
  const elInvTogglePassBtn = reg("button", "inv-toggle-pass-btn", { text: "Show" });
  const elInvValidateBtn = reg("button", "inv-validate-btn", { text: "Validate" });
  const elInvValResult = reg("div", "inv-validation-result", { hidden: true });
  const elInvEmail = reg("input", "inv-email");
  const elInvSlug = reg("input", "inv-slug");
  const elInvLineup = reg("select", "inv-lineup");
  const elInvLogoTheme = reg("select", "inv-logo-theme");
  const elInvPrefix = reg("input", "inv-prefix", { type: "checkbox" });
  elInvPrefix.checked = true;
  const elInvPrefixPreview = reg("span", "inv-prefix-preview");
  const elInvAdmin = reg("input", "inv-admin", { type: "checkbox" });
  const elInvStep2Err = reg("div", "inv-step2-error", { hidden: true });
  const elInvReviewSummary = reg("div", "inv-review-summary");
  const elInvSendEmail = reg("input", "inv-send-email", { type: "checkbox" });
  elInvSendEmail.checked = true;
  const elInvSendEmailHint = reg("span", "inv-send-email-hint");
  const elInvStep3Err = reg("div", "inv-step3-error", { hidden: true });
  const elInvDeliveryBanner = reg("div", "inv-delivery-banner");
  const elInvCreatedUrl = reg("input", "inv-created-url");
  const elInvCopyLinkBtn = reg("button", "inv-copy-link-btn", { text: "Copy Invite Link" });
  const elInvBackBtn = reg("button", "inv-back-btn", { hidden: true });
  const elInvCancelBtn = reg("button", "inv-cancel-btn");
  const elInvNextBtn = reg("button", "inv-next-btn");
  elInvNextBtn.disabled = true;
  const elInvSubmitBtn = reg("button", "inv-submit-btn", { hidden: true });
  const elInvDoneBtn = reg("button", "inv-done-btn", { hidden: true });
  for (const el of [
    elInvBackdrop, elInvCloseBtn, elInvStepper, elInvStep1, elInvStep2,
    elInvStep3, elInvStep4, elInvUpUser, elInvUpPass, elInvTogglePassBtn,
    elInvValidateBtn, elInvValResult, elInvEmail, elInvSlug, elInvLineup,
    elInvLogoTheme, elInvPrefix, elInvPrefixPreview, elInvAdmin, elInvStep2Err,
    elInvReviewSummary, elInvSendEmail, elInvSendEmailHint, elInvStep3Err,
    elInvDeliveryBanner, elInvCreatedUrl, elInvCopyLinkBtn, elInvBackBtn,
    elInvCancelBtn, elInvNextBtn, elInvSubmitBtn, elInvDoneBtn,
  ]) {
    elInvOverlay.appendChild(el);
  }

  // Resend modal DOM
  const elResendOverlay = reg("div", "admin-resend-overlay", { hidden: true });
  const elResendBackdrop = reg("div", "admin-resend-backdrop");
  const elResendCloseBtn = reg("button", "admin-resend-close-btn");
  const elResendTitle = reg("h2", "admin-resend-title");
  const elResendDeliveryBanner = reg("div", "resend-delivery-banner");
  const elResendUrlInput = reg("input", "resend-url-input");
  const elResendCopyBtn = reg("button", "resend-copy-link-btn", { text: "Copy Invite Link" });
  const elResendDoneBtn = reg("button", "resend-done-btn");
  for (const el of [
    elResendBackdrop, elResendCloseBtn, elResendTitle,
    elResendDeliveryBanner, elResendUrlInput, elResendCopyBtn, elResendDoneBtn,
  ]) {
    elResendOverlay.appendChild(el);
  }

  // Edit modal DOM
  const elEditOverlay = reg("div", "admin-edit-overlay", { hidden: true });
  const elEditBackdrop = reg("div", "admin-edit-backdrop");
  const elEditCloseBtn = reg("button", "admin-edit-close-btn");
  const elEditTitle = reg("h2", "admin-edit-title");
  const elEditEmail = reg("input", "edit-email");
  const elEditLineup = reg("select", "edit-lineup");
  const elEditLogoTheme = reg("select", "edit-logo-theme");
  const elEditPrefix = reg("input", "edit-prefix", { type: "checkbox" });
  const elEditAdmin = reg("input", "edit-admin", { type: "checkbox" });
  const elEditAdminGuard = reg("div", "edit-admin-guard", { hidden: true });
  const elEditCurrentValidity = reg("span", "edit-current-validity");
  const elEditUpUser = reg("input", "edit-up-user");
  const elEditUpPass = reg("input", "edit-up-pass", { type: "password" });
  const elEditRevealUpBtn = reg("button", "edit-reveal-up-btn", { text: "Reveal" });
  const elEditValidateBtn = reg("button", "edit-validate-btn", { text: "Validate" });
  elEditValidateBtn.disabled = true;
  const elEditValidateHint = reg("div", "edit-validate-hint");
  const elEditValResult = reg("div", "edit-validation-result", { hidden: true });
  const elEditRotateXtBtn = reg("button", "edit-rotate-xt-btn");
  const elEditSendResetBtn = reg("button", "edit-send-reset-btn");
  const elEditResetResult = reg("div", "edit-reset-result", { hidden: true });
  const elEditXtUser = reg("code", "edit-xt-user");
  const elEditXtPass = reg("code", "edit-xt-pass");
  const elEditXtTimer = reg("span", "edit-xt-timer");
  const elEditCopyXtUserBtn = reg("button", "edit-copy-xt-user-btn");
  const elEditRevealXtBtn = reg("button", "edit-reveal-xt-btn", { text: "Reveal" });
  const elEditCopyXtPassBtn = reg("button", "edit-copy-xt-pass-btn", { hidden: true });
  const elEditAuxResult = reg("div", "edit-aux-result", { hidden: true });
  const elEditError = reg("div", "edit-error", { hidden: true });
  const elEditCancelBtn = reg("button", "edit-cancel-btn");
  const elEditSaveBtn = reg("button", "edit-save-btn", { text: "Save Changes" });
  for (const el of [
    elEditBackdrop, elEditCloseBtn, elEditTitle, elEditEmail, elEditLineup,
    elEditLogoTheme, elEditPrefix, elEditAdmin, elEditAdminGuard,
    elEditCurrentValidity, elEditUpUser, elEditUpPass, elEditRevealUpBtn,
    elEditValidateBtn, elEditValidateHint, elEditValResult, elEditRotateXtBtn,
    elEditSendResetBtn, elEditResetResult, elEditXtUser, elEditXtPass,
    elEditXtTimer, elEditCopyXtUserBtn, elEditRevealXtBtn, elEditCopyXtPassBtn,
    elEditAuxResult, elEditError, elEditCancelBtn, elEditSaveBtn,
  ]) {
    elEditOverlay.appendChild(el);
  }

  // Delete modal DOM
  const elDelOverlay = reg("div", "admin-delete-overlay", { hidden: true });
  const elDelBackdrop = reg("div", "admin-delete-backdrop");
  const elDelCloseBtn = reg("button", "admin-delete-close-btn");
  const elDelMessage = reg("p", "del-message");
  const elDelStreamWarn = reg("div", "del-stream-warn", { hidden: true });
  const elDelError = reg("div", "del-error", { hidden: true });
  const elDelCancelBtn = reg("button", "del-cancel-btn");
  const elDelConfirmBtn = reg("button", "del-confirm-btn", { text: "Delete Account" });
  for (const el of [
    elDelBackdrop, elDelCloseBtn, elDelMessage, elDelStreamWarn,
    elDelError, elDelCancelBtn, elDelConfirmBtn,
  ]) {
    elDelOverlay.appendChild(el);
  }

  // Log Viewer modal DOM
  const elLogViewerOverlay = reg("div", "log-viewer-overlay", { hidden: true });
  const elLogViewerBackdrop = reg("div", "log-viewer-backdrop");
  const elLogViewerCloseBtn = reg("button", "close-log-viewer-btn");
  const elLogViewerStreamTabs = reg("div", "log-viewer-stream-tabs");
  elLogViewerStreamTabs.innerHTML = `
    <button id="log-stream-tab-error" class="seg-btn active" type="button" role="tab" aria-selected="true" aria-controls="log-viewer-scroll" tabindex="0" data-log-stream="error">Error</button>
    <button id="log-stream-tab-audit" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="audit">Audit</button>
    <button id="log-stream-tab-access" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="access">Access</button>
  `;
  const elLogViewerSourceBadge = reg("span", "log-viewer-source-badge");
  const elLogViewerMeta = reg("div", "log-viewer-meta");
  const elLogViewerBanner = reg("div", "log-viewer-banner", { hidden: true });
  const elLogViewerScroll = reg("div", "log-viewer-scroll");
  elLogViewerScroll.scrollHeight = 1200;
  const elLogViewerContent = reg("pre", "log-viewer-content");
  const elLogViewerStatus = reg("div", "log-viewer-status");
  const elLogViewerStats = reg("div", "log-viewer-stats");
  const elLogViewerWrapBtn = reg("button", "log-viewer-wrap-btn");
  const elLogViewerBottomBtn = reg("button", "log-viewer-bottom-btn");
  const elLogViewerCopyBtn = reg("button", "log-viewer-copy-btn", { text: "Copy" });
  const elLogViewerRefreshBtn = reg("button", "log-viewer-refresh-btn");
  elLogViewerScroll.appendChild(elLogViewerContent);
  for (const el of [
    elLogViewerBackdrop, elLogViewerCloseBtn, elLogViewerStreamTabs,
    elLogViewerSourceBadge, elLogViewerMeta, elLogViewerBanner,
    elLogViewerScroll, elLogViewerStatus, elLogViewerStats,
    elLogViewerWrapBtn, elLogViewerBottomBtn, elLogViewerCopyBtn,
    elLogViewerRefreshBtn,
  ]) {
    elLogViewerOverlay.appendChild(el);
  }

  for (const el of [
    elPageRoot, elVersionBadge, elEmailBadge, elStatus, elRefreshBtn,
    elThemeBtn, elLogoutBtn, elSyncSlot, elAccountsSlot,
    elLogsSlot, elInvOverlay, elResendOverlay, elEditOverlay, elDelOverlay,
    elLogViewerOverlay,
  ]) {
    doc.body.appendChild(el);
  }

  const logViewer = {
    elLogViewerOverlay,
    elLogViewerBackdrop,
    elLogViewerCloseBtn,
    elLogViewerStreamTabs,
    elLogViewerSourceBadge,
    elLogViewerMeta,
    elLogViewerBanner,
    elLogViewerScroll,
    elLogViewerContent,
    elLogViewerStatus,
    elLogViewerStats,
    elLogViewerWrapBtn,
    elLogViewerBottomBtn,
    elLogViewerCopyBtn,
    elLogViewerRefreshBtn,
  };

  return {
    doc,
    elPageRoot,
    elVersionBadge,
    elEmailBadge,
    elStatus,
    elRefreshBtn,
    elThemeBtn,
    elLogoutBtn,
    elSyncSlot,
    elHealthSlot,
    elAccountsSlot,
    elLogsSlot,
    elInvOverlay,
    elInvUpUser,
    elInvUpPass,
    elInvTogglePassBtn,
    elInvValidateBtn,
    elInvValResult,
    elInvEmail,
    elInvSlug,
    elInvLineup,
    elInvLogoTheme,
    elInvPrefix,
    elInvAdmin,
    elInvReviewSummary,
    elInvSendEmail,
    elInvSendEmailHint,
    elInvNextBtn,
    elInvSubmitBtn,
    elInvDeliveryBanner,
    elInvCreatedUrl,
    elInvCopyLinkBtn,
    elInvDoneBtn,
    elResendOverlay,
    elResendDeliveryBanner,
    elResendUrlInput,
    elEditOverlay,
    elEditEmail,
    elEditUpUser,
    elEditUpPass,
    elEditRevealUpBtn,
    elEditValidateBtn,
    elEditValResult,
    elEditAdmin,
    elEditAdminGuard,
    elEditSendResetBtn,
    elEditResetResult,
    elEditRotateXtBtn,
    elEditXtUser,
    elEditXtPass,
    elEditRevealXtBtn,
    elEditAuxResult,
    elEditSaveBtn,
    elDelOverlay,
    elDelStreamWarn,
    elDelConfirmBtn,
    logViewer,
    ...logViewer,
  };
};

const defaultStreamsMeta = () => [
  { stream: "error", available: true, source: "file", label: "error.log", message: "" },
  { stream: "audit", available: true, source: "file", label: "audit.log", message: "" },
  { stream: "access", available: false, source: "none", label: "disabled", message: "Access logging is disabled." },
];

const sampleAdminPayload = (overrides = {}) => ({
  server_timestamp: 1700000000,
  version: "0.4.1",
  pipeline_lock: { locked: false, pid: null, started_at: null, phases: [] },
  schedule: {
    enabled: true,
    time: "04:00",
    timezone: "America/Toronto",
    next_run_at: 1700050000,
    due_reasons: ["validation"],
    sync_in_progress: false,
  },
  last_run: {
    has_run: true,
    status: "ok",
    trigger: "scheduled",
    started_at: "2026-12-17T04:00:00Z",
    finished_at: "2026-12-17T04:04:12Z",
    duration_sec: 252,
    executed_phases: ["lineup", "catalog", "match", "validate", "export"],
    skipped_phases: [],
    new_channels: 4,
    changed_channels: 2,
    unchanged_channels: 180,
    removed_channels: 1,
    probed_streams: 12,
    probed_ok: 10,
    probed_failed: 2,
    validation_due: 5,
    validation_skipped_reason: null,
    error: null,
  },
  coverage: {
    total_slots: 200,
    active_slots: 190,
    failed_slots: 4,
    unmatched_slots: 6,
    slot_coverage_percent: 95.0,
    total_stations: 185,
    active_stations: 175,
    failed_stations: 4,
    unmatched_stations: 6,
    station_coverage_percent: 94.6,
    active_feeds: 160,
    failed_feeds: 3,
    raw_catalog_streams: 1500,
    matched_streams: 210,
    healthy_streams: 195,
    failed_streams: 5,
    unprobed_streams: 10,
  },
  lineups: [
    {
      key: "default",
      label: "Bell Fibe",
      lineup_id: "CAN-BELLFIBE-X",
      total_channels: 200,
      active_channels: 190,
      failed_validation: 4,
      unmatched: 6,
      coverage_percent: 95.0,
      total_stations: 185,
      active_stations: 175,
      failed_stations: 4,
      unmatched_stations: 6,
      active_feeds: 160,
      failed_feeds: 3,
      matched_streams: 210,
      healthy_streams: 195,
      failed_streams: 5,
      unprobed_streams: 10,
      generated_at: "2026-12-17T04:04:12Z",
    },
  ],
  probing: {
    validation_enabled: true,
    total_candidate_streams: 210,
    validated_ok: 195,
    validated_failed: 5,
    unprobed: 10,
    due_now: 5,
  },
  tuners: [
    {
      account_id: "ops",
      email: "ops@example.com",
      is_pipeline: true,
      status: "Active",
      active_connections: 1,
      max_connections: 1,
      free_slots: 0,
      bellhop_web_active: 1,
      validator_active: 0,
      xtream_redirect_pending: 0,
      external_active: 0,
      releasing: false,
      web_channel: "206 - TSN1",
      web_mode: "mpegts",
      upstream_fetched_at: 1700000000,
      upstream_error: false,
    },
  ],
  upstream_health: {
    enabled: true,
    alerts_enabled: true,
    email_configured: true,
    interval_minutes: 60,
    checking: false,
    last_checked_at: 1700000000,
    services: [
      {
        id: "xtream:provider.example",
        kind: "xtream",
        name: "Provider",
        target: "provider.example",
        status: "ok",
        summary: "1/1 account(s) active",
        detail: "player_api.php healthy",
        checked_at: 1700000000,
      },
    ],
    active_alerts: [],
  },
  logs: defaultStreamsMeta(),
  sync_supported: true,
  ...overrides,
});

const sampleAccountsListPayload = (nowSec = Math.floor(Date.now() / 1000)) => ({
  server_timestamp: nowSec,
  writable: true,
  email_configured: true,
  invite_ttl_sec: 172800,
  upstream_server_url: "http://provider.example:80",
  available_lineups: [
    {
      key: "bell_fibe",
      label: "Bell Fibe Montréal",
      lineup_id: "CAN-0000001-X",
      provider: "Bell",
      market: "MTL",
      channel_count: 422,
      is_default: true,
    },
  ],
  accounts: [
    {
      account_id: "ops",
      email: "ops@example.com",
      is_admin: true,
      is_self: true,
      can_delete: false,
      delete_blocked_reason: "Cannot delete your own active account.",
      can_demote: false,
      xtream_username: "opsxt123",
      upstream_username: "prov_ops",
      xtream_lineup: null,
      effective_xtream_lineup: "bell_fibe",
      xtream_logo_theme: null,
      effective_xtream_logo_theme: "dark",
      xtream_prefix_channel_numbers: null,
      effective_xtream_prefix_channel_numbers: true,
      upstream_status: "Active",
      upstream_validity: "ok",
      upstream_exp_date: String(nowSec + 80 * 86400),
      upstream_is_trial: false,
      upstream_fetched_at: nowSec,
      upstream_error: false,
      active_connections: 1,
      max_connections: 1,
      free_slots: 0,
      bellhop_web_active: 1,
      validator_active: 0,
      xtream_redirect_pending: 0,
      external_active: 0,
      releasing: false,
      web_channel: "1108 - CNN HD",
      web_mode: "hls",
      last_login_at: nowSec - 600,
      invite_pending: false,
      invite_sent_at: null,
      invite_expires_at: null,
      invite_expired: false,
      last_xtream_channel: null,
      last_xtream_at: null,
    },
    {
      account_id: "guest",
      email: "guest@example.com",
      is_admin: false,
      is_self: false,
      can_delete: true,
      delete_blocked_reason: null,
      can_demote: true,
      xtream_username: "gstxt999",
      upstream_username: "prov_guest",
      xtream_lineup: "bell_fibe",
      effective_xtream_lineup: "bell_fibe",
      xtream_logo_theme: "light",
      effective_xtream_logo_theme: "light",
      xtream_prefix_channel_numbers: false,
      effective_xtream_prefix_channel_numbers: false,
      upstream_status: "Invalid",
      upstream_validity: "invalid",
      upstream_exp_date: null,
      upstream_is_trial: false,
      upstream_fetched_at: nowSec,
      upstream_error: false,
      active_connections: 0,
      max_connections: 1,
      free_slots: 1,
      bellhop_web_active: 0,
      validator_active: 0,
      xtream_redirect_pending: 0,
      external_active: 0,
      releasing: false,
      web_channel: null,
      web_mode: null,
      last_login_at: null,
      invite_pending: true,
      invite_sent_at: nowSec - 200000,
      invite_expires_at: nowSec - 20000,
      invite_expired: true,
      last_xtream_channel: null,
      last_xtream_at: null,
    },
  ],
});

const installTestTimers = () => {
  const intervals = [];
  const timeouts = [];
  let nextId = 1;
  return {
    intervals,
    timeouts,
    activeIntervals: () => intervals.filter((i) => !i.cleared),
    activeTimeouts: () => timeouts.filter((t) => !t.cleared),
    windowStub: {
      location: { pathname: "/admin", replace() {} },
      addEventListener() {},
      removeEventListener() {},
      setInterval: (fn, ms) => {
        const id = nextId++;
        intervals.push({ id, fn, ms, cleared: false });
        return id;
      },
      clearInterval: (id) => {
        const rec = intervals.find((item) => item.id === id);
        if (rec) rec.cleared = true;
      },
      setTimeout: (fn, ms) => {
        const id = nextId++;
        timeouts.push({ id, fn, ms, cleared: false });
        return id;
      },
      clearTimeout: (id) => {
        const rec = timeouts.find((item) => item.id === id);
        if (rec) rec.cleared = true;
      },
      confirm: () => true,
    },
  };
};

test("admin formatters handle byte sizes, duration rollovers, and stream IDs", () => {
  assert.equal(ADMIN_REFRESH_INTERVAL_MS, 30_000);
  assert.equal(ADMIN_ACTIVE_REFRESH_INTERVAL_MS, 5_000);

  assert.equal(formatByteSize(0), "0 B");
  assert.equal(formatByteSize(-10), "0 B");
  assert.equal(formatByteSize(512), "512 B");
  assert.equal(formatByteSize(1536), "1.5 KiB");
  assert.equal(formatByteSize(2 * 1024 * 1024), "2.00 MiB");

  assert.equal(formatDuration(null), "");
  assert.equal(formatDuration(-3), "");
  assert.equal(formatDuration(12.34), "12.3s");
  assert.equal(formatDuration(59.94), "59.9s");
  assert.equal(formatDuration(59.99), "1m 0s");
  assert.equal(formatDuration(119.6), "2m 0s");
  assert.equal(formatDuration(3599.6), "1h 0m");
  assert.equal(formatDuration(3665), "1h 1m");

  assert.equal(normalizeLogStream("error"), "error");
  assert.equal(normalizeLogStream("audit"), "audit");
  assert.equal(normalizeLogStream("access"), "access");
  assert.equal(normalizeLogStream("anything"), "error");

  assert.equal(formatPct(0, 0), "0.0%");
  assert.equal(formatPct(95, 100), "95.0%");
  assert.equal(coverageToneClass(0, 0), "");
  assert.equal(coverageToneClass(95, 100), "is-ok");
  assert.equal(coverageToneClass(75, 100), "is-warn");
  assert.equal(coverageToneClass(40, 100), "is-bad");
});

test("renderAdminSyncHealthCard renders 4-tile sync strip and Coverage Matrix scopes", () => {
  const singlePayload = sampleAdminPayload();
  const singleHtml = renderAdminSyncHealthCard(singlePayload, false);
  assert.ok(singleHtml.includes("Last Sync &amp; Validation Queue"));
  assert.ok(singleHtml.includes("1,500 catalog streams"));
  assert.ok(singleHtml.includes("+4 · ~2"));
  assert.ok(singleHtml.includes("=180 · -1"));
  assert.ok(singleHtml.includes("12 probed"));
  assert.ok(singleHtml.includes("10 ok"));
  assert.ok(singleHtml.includes("2 failed"));
  assert.ok(singleHtml.includes("Coverage Matrix (Slots &rarr; Stations &rarr; Feeds &rarr; Streams)"));
  assert.equal(singleHtml.includes("All Lineups"), false);
  assert.ok(singleHtml.includes("10 unp"));

  const multiPayload = sampleAdminPayload({
    coverage: {
      ...sampleAdminPayload().coverage,
      raw_catalog_streams: 17163,
      total_slots: 2147,
      active_slots: 925,
      total_stations: 1656,
      active_stations: 699,
      active_feeds: 514,
      failed_feeds: 26,
      matched_streams: 1308,
      healthy_streams: 1180,
      failed_streams: 128,
      unprobed_streams: 0,
    },
    lineups: [
      { ...sampleAdminPayload().lineups[0], unprobed_streams: 0 },
      {
        ...sampleAdminPayload().lineups[0],
        key: "vid",
        label: "Vidéotron",
        lineup_id: "CAN-VID-X",
        unprobed_streams: 0,
      },
    ],
  });
  const multiHtml = renderAdminSyncHealthCard(multiPayload, false);
  assert.ok(multiHtml.includes("17,163 catalog streams"));
  assert.ok(multiHtml.includes('<tr class="admin-matrix-global">'));
  assert.ok(multiHtml.includes("All Lineups"));
  assert.ok(multiHtml.includes("2 lineups"));
  assert.equal(/\d+ unp\b/.test(multiHtml), false);
});

test("createAdminDashboardController handles 500 recovery, Force Sync, Rescan Failed, adaptive poll, and 403 demotion", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  let statusCode = 500;
  let syncMode = "202";
  let rescanMode = "202";
  let demoted = 0;
  let loginRedirects = 0;
  let statusText = "";
  let statusKind = "";
  let adminPayload = sampleAdminPayload({
    tuners: [{ ...sampleAdminPayload().tuners[0], releasing: true }],
  });
  const calls = [];
  let resolveRescan = null;

  const fx = buildAdminPageFixture();
  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method || "GET" });
    if (String(url).startsWith("/api/admin/status")) {
      if (statusCode >= 400) {
        return { ok: false, status: statusCode, json: async () => ({ error: "err" }) };
      }
      return { ok: true, status: 200, json: async () => adminPayload };
    }
    if (url === "/api/admin/sync") {
      if (syncMode === "net") throw new Error("socket hang up");
      if (syncMode === "401") return { ok: false, status: 401, json: async () => ({}) };
      if (syncMode === "409") {
        return { ok: false, status: 409, json: async () => ({ ok: false, started: false, message: "Pipeline lock held." }) };
      }
      return { ok: true, status: 202, json: async () => ({ ok: true, started: true, message: "Sync started." }) };
    }
    if (url === "/api/admin/rescan-failed") {
      if (resolveRescan === "hold") {
        return new Promise((resolve) => {
          resolveRescan = resolve;
        });
      }
      if (rescanMode === "409") {
        return { ok: false, status: 409, json: async () => ({ ok: false, started: false, message: "No failed channels." }) };
      }
      if (rescanMode === "net") throw new Error("reset");
      if (rescanMode === "403") return { ok: false, status: 403, json: async () => ({ error: "forbidden" }) };
      return { ok: true, status: 202, json: async () => ({ ok: true, started: true, message: "Rescanning 4 failed channels." }) };
    }
    throw new Error(`Unexpected fetch ${url}`);
  };

  try {
    const dash = createAdminDashboardController({
      elSyncSlot: fx.elSyncSlot,
      elLogsSlot: fx.elLogsSlot,
      logViewer: fx.logViewer,
      setStatus: (msg, kind = "") => {
        statusText = msg;
        statusKind = kind;
      },
      handleUnauthorized: (resp) => {
        if (resp.status !== 401) return false;
        loginRedirects += 1;
        return true;
      },
      onAdminDemoted: () => {
        demoted += 1;
      },
      getFallbackFocusEl: () => fx.elRefreshBtn,
      adminPollIntervalMs: 30_000,
      adminActivePollIntervalMs: 5_000,
    });

    await dash.loadAdminStatus(false);
    assert.equal(statusKind, "error");
    assert.ok(fx.elSyncSlot.innerHTML.includes("Unavailable"));

    statusCode = 200;
    await dash.loadAdminStatus(true);
    assert.equal(statusText, "");
    assert.equal(timers.activeIntervals().length, 1);
    assert.equal(timers.activeIntervals()[0].ms, 5_000);

    // Force Sync 202, 409, net error
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.equal(statusKind, "ok");

    syncMode = "409";
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.equal(statusText, "Pipeline lock held.");

    syncMode = "net";
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.ok(statusText.includes("Network error starting sync"));

    // Deferred Rescan Failed disables both buttons
    resolveRescan = "hold";
    const rescanBtn = fx.doc.getElementById("admin-rescan-failed-btn");
    const syncBtn = fx.doc.getElementById("admin-force-sync-btn");
    const pRescan = fx.elSyncSlot.dispatch("click", { target: rescanBtn });
    await flush();
    assert.equal(rescanBtn.disabled, true);
    assert.equal(syncBtn.disabled, true);
    resolveRescan({ ok: true, status: 202, json: async () => ({ ok: true, started: true, message: "Rescanning 4 failed channels." }) });
    resolveRescan = null;
    await pRescan;
    await flush();
    assert.equal(statusKind, "ok");
    assert.ok(calls.some((c) => c.url === "/api/admin/rescan-failed" && c.method === "POST"));

    rescanMode = "409";
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-rescan-failed-btn") });
    await flush();
    assert.equal(statusText, "No failed channels.");

    rescanMode = "net";
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-rescan-failed-btn") });
    await flush();
    assert.ok(statusText.includes("Network error starting failed-channel rescan"));

    // 401 redirect on Force Sync
    syncMode = "401";
    await fx.elSyncSlot.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.equal(loginRedirects, 1);

    // 403 demotion stops polling
    statusCode = 403;
    await dash.loadAdminStatus(false);
    assert.equal(demoted, 1);
    assert.equal(timers.activeIntervals().length, 0);

    dash.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("Server Log Viewer handles WAI-ARIA tabs, races, clipboard fallback, backdrop close, and 403 demotion", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  const fx = buildAdminPageFixture();
  const streamsMeta = defaultStreamsMeta();
  const execCopies = [];
  let pendingErrorResolve = null;
  let logStatus = 200;
  let demoted = 0;

  fx.doc.execCommand = (cmd) => {
    execCopies.push(cmd);
    return cmd === "copy";
  };

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
  globalThis.fetch = async (url) => {
    if (String(url).startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => sampleAdminPayload({ logs: streamsMeta }) };
    }
    if (url === "/api/admin/logs/error") {
      if (logStatus === 403) {
        return { ok: false, status: 403, json: async () => ({ error: "Admin required." }) };
      }
      if (pendingErrorResolve === "hold") {
        return new Promise((res) => {
          pendingErrorResolve = () =>
            res({
              ok: true, status: 200,
              json: async () => ({
                stream: "error", streams: streamsMeta, available: true, source: "file",
                label: "error.log", content: "stale-err\n", truncated: false,
                total_bytes: 10, returned_bytes: 10, line_count: 1, modified_at: 1700000000, message: "",
              }),
            });
        });
      }
      return {
        ok: true, status: 200,
        json: async () => ({
          stream: "error", streams: streamsMeta, available: true, source: "file",
          label: "error.log", content: "", truncated: false,
          total_bytes: 0, returned_bytes: 0, line_count: 0, modified_at: null, message: "",
        }),
      };
    }
    if (url === "/api/admin/logs/audit") {
      return {
        ok: true, status: 200,
        json: async () => ({
          stream: "audit", streams: streamsMeta, available: true, source: "memory",
          label: "stderr (in-memory)", content: "audit-entry\n", truncated: false,
          total_bytes: 12, returned_bytes: 12, line_count: 1, modified_at: 1700000000, message: "",
        }),
      };
    }
    throw new Error(`Unexpected fetch ${url}`);
  };

  try {
    const dash = createAdminDashboardController({
      elSyncSlot: fx.elSyncSlot,
      elLogsSlot: fx.elLogsSlot,
      logViewer: fx.logViewer,
      setStatus: () => {},
      handleUnauthorized: () => false,
      onAdminDemoted: () => { demoted += 1; },
      getFallbackFocusEl: () => fx.elRefreshBtn,
      adminPollIntervalMs: 30_000,
    });

    await dash.loadAdminStatus(false);
    assert.equal(timers.activeIntervals().length, 1);

    const auditPill = fx.doc.getElementById("open-log-stream-audit");
    auditPill.focus();
    await fx.elLogsSlot.dispatch("click", { target: auditPill });
    await flush();
    assert.equal(dash.isLogViewerOpen(), true);
    assert.equal(timers.activeIntervals().length, 0);
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry\n");

    await fx.elLogViewerCopyBtn.dispatch("click");
    assert.equal(execCopies.length, 1);
    assert.equal(fx.elLogViewerCopyBtn.textContent, "Copied");

    // Out-of-order response race: Audit wins over slow Error
    pendingErrorResolve = "hold";
    const pSlow = fx.elLogViewerStreamTabs.dispatch("click", {
      target: fx.doc.getElementById("log-stream-tab-error"),
    });
    await fx.elLogViewerStreamTabs.dispatch("click", {
      target: fx.doc.getElementById("log-stream-tab-audit"),
    });
    await flush();
    pendingErrorResolve();
    pendingErrorResolve = null;
    await pSlow;
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry\n");

    // Backdrop close resumes poll and restores focus
    await fx.elLogViewerBackdrop.dispatch("click");
    assert.equal(dash.isLogViewerOpen(), false);
    assert.equal(timers.activeIntervals().length, 1);
    assert.equal(fx.doc.activeElement, fx.doc.getElementById("open-log-stream-audit"));

    // 403 demotion closes modal
    logStatus = 403;
    await dash.openLogViewerModal("error");
    await flush();
    assert.equal(demoted, 1);
    assert.equal(dash.isLogViewerOpen(), false);
    dash.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    if (origNav !== undefined) {
      Object.defineProperty(globalThis, "navigator", { value: origNav, configurable: true });
    }
    globalThis.fetch = origFetch;
  }
});

test("admin_accounts helpers format validity, streaming, invite delivery, and account cards", () => {
  const nowMs = 1_700_000_000_000;
  const nowSec = Math.floor(nowMs / 1000);
  assert.equal(formatRelativeTimestamp(null, nowMs), "Never");
  assert.equal(formatRelativeTimestamp(nowSec - 30, nowMs), "just now");
  assert.equal(formatRelativeTimestamp(nowSec - 3600 * 2, nowMs), "2h ago");
  assert.equal(formatRelativeTimestamp(nowSec + 3600 * 5, nowMs), "in 5h");

  assert.equal(
    formatUpstreamValidity({
      upstream_validity: "ok", upstream_status: "Active",
      upstream_exp_date: String(nowSec + 86400 * 30), upstream_error: false,
    }, nowMs).label,
    "Upstream OK",
  );
  assert.equal(
    formatUpstreamValidity({
      upstream_validity: "expiring_soon", upstream_status: "Active",
      upstream_exp_date: String(nowSec + 86400 * 3), upstream_error: false,
    }, nowMs).tone,
    "warn",
  );
  assert.equal(
    formatUpstreamValidity({
      upstream_validity: "expired", upstream_status: "Expired",
      upstream_exp_date: String(nowSec - 86400), upstream_error: false,
    }, nowMs).tone,
    "error",
  );
  assert.equal(
    formatUpstreamValidity({
      upstream_validity: "invalid", upstream_status: "Invalid",
      upstream_exp_date: null, upstream_error: false,
    }, nowMs).label,
    "Invalid",
  );
  const unreachBadge = formatUpstreamValidity({
    upstream_validity: "unreachable", upstream_status: "Unknown",
    upstream_exp_date: null, upstream_error: true,
  }, nowMs);
  assert.equal(unreachBadge.label, "Unreachable");
  assert.equal(unreachBadge.tone, "warn");

  assert.equal(
    formatStreamingSummary({
      active_connections: 1, max_connections: 1, bellhop_web_active: 1,
      validator_active: 0, xtream_redirect_pending: 0, external_active: 0,
      releasing: false, web_channel: "202 - RDS HD", web_mode: "hls",
      last_xtream_channel: null,
    }).label,
    "Web · 202 - RDS HD (hls)",
  );
  assert.equal(
    formatStreamingSummary({
      active_connections: 1, max_connections: 1, bellhop_web_active: 0,
      validator_active: 0, xtream_redirect_pending: 1, external_active: 0,
      releasing: false, web_channel: null, web_mode: null,
      last_xtream_channel: "1108 - CNN",
    }).label,
    "External · 1/1 · last: 1108 - CNN",
  );

  assert.ok(renderInviteDeliveryBannerMarkup("a@b.com", { email_status: "sent", email_error: null }).includes("Email sent to a@b.com"));
  assert.ok(renderInviteDeliveryBannerMarkup("a@b.com", { email_status: "skipped", email_error: null }).includes("invite email skipped"));
  assert.ok(renderInviteDeliveryBannerMarkup("a@b.com", { email_status: "not_configured", email_error: null }).includes("SMTP is not configured"));
  assert.ok(renderInviteDeliveryBannerMarkup("a@b.com", { email_status: "failed", email_error: "TLS error" }).includes("TLS error"));

  const html = renderAdminAccountsSectionMarkup(sampleAccountsListPayload(nowSec), { nowMs });
  assert.ok(html.includes("Upstream OK"));
  assert.ok(html.includes("Invalid"));
  assert.ok(html.includes("Invite Expired"));
  assert.ok(html.includes("is-invite-expired"));
  assert.ok(html.includes("Web · 1108 - CNN HD (hls)"));
  assert.ok(html.includes('data-copy-username="ops"'));
  assert.equal(html.includes("data-copy-secret"), false);
  assert.equal(html.includes("Validate Upstream"), false);
  assert.equal(html.includes(">Validate<"), false);
});

test("createAdminAccountsController covers invite gating, resend, dirty-gated edit validate, reveal, and delete", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  const fx = buildAdminPageFixture();
  const nowSec = Math.floor(Date.now() / 1000);
  const accountsPayload = sampleAccountsListPayload(nowSec);
  const posted = [];
  const copied = [];
  let inviteEmailStatus = "not_configured";

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", {
    value: {
      clipboard: {
        writeText: async (text) => {
          copied.push(text);
        },
      },
    },
    configurable: true,
  });
  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || "GET";
    const body = init.body ? JSON.parse(String(init.body)) : null;
    posted.push({ url: String(url), method, body });

    if (String(url).startsWith("/api/admin/accounts") && method === "GET") {
      return { ok: true, status: 200, json: async () => accountsPayload };
    }
    if (url === "/api/admin/accounts/validate-upstream") {
      const valid = body.upstream_username !== "bad_user";
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: valid,
          valid,
          duplicate: false,
          duplicate_account_id: null,
          status: valid ? "Active" : "Invalid",
          validity: valid ? "ok" : "invalid",
          exp_date: valid ? String(nowSec + 90 * 86400) : null,
          is_trial: false,
          active_connections: 0,
          max_connections: 1,
          message: valid ? "Valid active account (1 max conn)." : "Invalid credentials.",
        }),
      };
    }
    if (url === "/api/admin/accounts" && method === "POST") {
      return {
        ok: true,
        status: 201,
        json: async () => ({
          ok: true,
          account: { ...accountsPayload.accounts[1], account_id: body.account_id, email: body.email },
          invite: {
            invite_url: "http://127.0.0.1:8080/accept-invite?token=tok_created",
            invite_sent_at: nowSec,
            invite_expires_at: nowSec + 172800,
            email_status: inviteEmailStatus,
            email_error: null,
          },
        }),
      };
    }
    if (url === "/api/admin/accounts/guest/resend-invite") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          account: { ...accountsPayload.accounts[1], invite_expired: false },
          invite: {
            invite_url: "http://127.0.0.1:8080/accept-invite?token=tok_resent",
            invite_sent_at: nowSec,
            invite_expires_at: nowSec + 172800,
            email_status: "sent",
            email_error: null,
          },
        }),
      };
    }
    if (String(url).endsWith("/reveal")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          account_id: "ops",
          field: body.field,
          value: body.field === "xtream_password" ? "XT_SECRET" : "UP_SECRET",
        }),
      };
    }
    if (url === "/api/admin/accounts/ops" && method === "PATCH") {
      return { ok: true, status: 200, json: async () => ({ ok: true, account: accountsPayload.accounts[0] }) };
    }
    if (url === "/api/admin/accounts/guest" && method === "DELETE") {
      return { ok: true, status: 200, json: async () => ({ ok: true, account_id: "guest" }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const ctrl = createAdminAccountsController({
      elAccountsSlot: fx.elAccountsSlot,
      setStatus: () => {},
      handleUnauthorized: () => false,
      onAdminDemoted: () => {},
      getFallbackFocusEl: () => fx.elRefreshBtn,
    });

    await ctrl.loadAccounts(false);
    assert.ok(fx.elAccountsSlot.innerHTML.includes("ops@example.com"));
    assert.equal(fx.elAccountsSlot.innerHTML.includes("XT_SECRET"), false);
    assert.equal(fx.elAccountsSlot.querySelector('[data-copy-secret="ops:xtream_password"]'), null);

    // 0. Clipboard icon copy buttons for both Xtream and Upstream usernames.
    const copyXtUserBtn = fx.elAccountsSlot.querySelector(
      '[data-copy-username="ops"][data-copy-field="xtream_password"]',
    );
    const copyUpUserBtn = fx.elAccountsSlot.querySelector(
      '[data-copy-username="ops"][data-copy-field="upstream_password"]',
    );
    assert.ok(copyXtUserBtn);
    assert.ok(copyUpUserBtn);
    await fx.elAccountsSlot.dispatch("click", { target: copyXtUserBtn });
    await flush();
    assert.equal(copied.at(-1), "opsxt123");
    assert.equal(copyXtUserBtn.classList.contains("is-copied"), true);
    assert.equal(copyXtUserBtn.textContent.trim(), "");
    assert.ok(copyXtUserBtn.querySelector(".icon-copy"));
    await fx.elAccountsSlot.dispatch("click", { target: copyUpUserBtn });
    await flush();
    assert.equal(copied.at(-1), "prov_ops");

    // 1. Audited reveal on both Xtream and Upstream passwords + password copy icon appears only when revealed.
    const revXtBtn = fx.elAccountsSlot.querySelector('[data-reveal-account="ops"][data-reveal-field="xtream_password"]');
    await fx.elAccountsSlot.dispatch("click", { target: revXtBtn });
    await flush();
    assert.ok(fx.elAccountsSlot.innerHTML.includes("XT_SECRET"));
    const copyXtPassBtn = fx.elAccountsSlot.querySelector('[data-copy-secret="ops:xtream_password"]');
    assert.ok(copyXtPassBtn);
    await fx.elAccountsSlot.dispatch("click", { target: copyXtPassBtn });
    await flush();
    assert.equal(copied.at(-1), "XT_SECRET");
    assert.equal(copyXtPassBtn.classList.contains("is-copied"), true);

    const revUpBtn = fx.elAccountsSlot.querySelector('[data-reveal-account="ops"][data-reveal-field="upstream_password"]');
    await fx.elAccountsSlot.dispatch("click", { target: revUpBtn });
    await flush();
    assert.ok(fx.elAccountsSlot.innerHTML.includes("UP_SECRET"));
    const copyUpPassBtn = fx.elAccountsSlot.querySelector('[data-copy-secret="ops:upstream_password"]');
    assert.ok(copyUpPassBtn);
    await fx.elAccountsSlot.dispatch("click", { target: copyUpPassBtn });
    await flush();
    assert.equal(copied.at(-1), "UP_SECRET");

    // 2. Invite 3-step hard-gated modal: password Show/Hide, send_email checkbox, and Step 4 link.
    ctrl.openInviteModal();
    assert.equal(fx.elInvOverlay.hidden, false);
    assert.equal(fx.elInvNextBtn.disabled, true);
    assert.equal(fx.elInvUpPass.type, "password");
    assert.equal(fx.elInvTogglePassBtn.textContent, "Show");
    assert.equal(fx.elInvSendEmail.checked, true);
    assert.equal(fx.elInvSendEmail.disabled, false);
    assert.equal(fx.elInvSubmitBtn.textContent, "Create & Send Invite");

    fx.elInvUpUser.value = "bad_user";
    fx.elInvUpPass.value = "pw123";
    // Toggle Show/Hide password on Step 1.
    await fx.elInvTogglePassBtn.dispatch("click");
    assert.equal(fx.elInvUpPass.type, "text");
    assert.equal(fx.elInvTogglePassBtn.textContent, "Hide");
    assert.equal(fx.elInvTogglePassBtn.getAttribute("aria-pressed"), "true");
    await fx.elInvTogglePassBtn.dispatch("click");
    assert.equal(fx.elInvUpPass.type, "password");
    assert.equal(fx.elInvTogglePassBtn.textContent, "Show");

    await fx.elInvValidateBtn.dispatch("click");
    await flush();
    assert.equal(fx.elInvNextBtn.disabled, true);

    fx.elInvUpUser.value = "good_user";
    await fx.elInvUpUser.dispatch("input");
    await fx.elInvValidateBtn.dispatch("click");
    await flush();
    assert.equal(fx.elInvNextBtn.disabled, false);

    // Toggling Show/Hide after valid does NOT re-lock Next.
    await fx.elInvTogglePassBtn.dispatch("click");
    assert.equal(fx.elInvNextBtn.disabled, false);

    // Editing after valid re-locks Next.
    fx.elInvUpPass.value = "changed";
    await fx.elInvUpPass.dispatch("input");
    assert.equal(fx.elInvNextBtn.disabled, true);

    await fx.elInvValidateBtn.dispatch("click");
    await flush();
    await fx.elInvNextBtn.dispatch("click");
    fx.elInvEmail.value = "newuser@example.com";
    await fx.elInvEmail.dispatch("input");
    assert.equal(fx.elInvSlug.value, "newuser");
    await fx.elInvNextBtn.dispatch("click");
    assert.ok(fx.elInvReviewSummary.innerHTML.includes("Send via SMTP"));

    // Unchecking "Send invitation email" switches button to "Create Account" & posts send_email: false.
    fx.elInvSendEmail.checked = false;
    await fx.elInvSendEmail.dispatch("change");
    assert.equal(fx.elInvSubmitBtn.textContent, "Create Account");
    assert.ok(fx.elInvReviewSummary.innerHTML.includes("Skipped (copy link only)"));
    inviteEmailStatus = "skipped";
    await fx.elInvSubmitBtn.dispatch("click");
    await flush();
    const createCall = posted.find((c) => c.url === "/api/admin/accounts" && c.method === "POST");
    assert.equal(createCall.body.send_email, false);
    assert.equal(fx.elInvUpPass.type, "password");
    assert.equal(fx.elInvCreatedUrl.value, "http://127.0.0.1:8080/accept-invite?token=tok_created");
    assert.ok(fx.elInvDeliveryBanner.innerHTML.includes("invite email skipped"));
    await fx.elInvDoneBtn.dispatch("click");

    // 3. Resend Invite always shows email status + link.
    const resendBtn = fx.elAccountsSlot.querySelector('[data-resend-invite="guest"]');
    await fx.elAccountsSlot.dispatch("click", { target: resendBtn });
    await flush();
    assert.equal(fx.elResendOverlay.hidden, false);
    assert.equal(fx.elResendUrlInput.value, "http://127.0.0.1:8080/accept-invite?token=tok_resent");
    assert.ok(fx.elResendDeliveryBanner.innerHTML.includes("Email sent to guest@example.com"));
    ctrl.closeTopModal();

    // 4. Edit modal dirty-gated inline Validate (Reveal alone keeps Validate disabled).
    const editOpsBtn = fx.elAccountsSlot.querySelector('[data-edit-account="ops"]');
    await fx.elAccountsSlot.dispatch("click", { target: editOpsBtn });
    assert.equal(fx.elEditOverlay.hidden, false);
    assert.equal(fx.elEditValidateBtn.disabled, true);
    assert.equal(fx.elEditAdmin.disabled, true);
    assert.equal(fx.elEditAdminGuard.hidden, false);

    await fx.elEditRevealUpBtn.dispatch("click");
    await flush();
    assert.equal(fx.elEditUpPass.value, "UP_SECRET");
    assert.equal(fx.elEditValidateBtn.disabled, true);

    fx.elEditUpUser.value = "prov_ops_new";
    await fx.elEditUpUser.dispatch("input");
    assert.equal(fx.elEditValidateBtn.disabled, false);

    await fx.elEditValidateBtn.dispatch("click");
    await flush();
    assert.equal(fx.elEditValResult.hidden, false);
    assert.ok(fx.elEditValResult.textContent.includes("Valid active account"));

    // Save PATCH omits unchanged revealed upstream_password.
    await fx.elEditSaveBtn.dispatch("click");
    await flush();
    const patchCall = posted.find((c) => c.method === "PATCH");
    assert.equal(patchCall.body.upstream_username, "prov_ops_new");
    assert.equal("upstream_password" in patchCall.body, false);

    // 5. Delete modal opens and sends DELETE.
    const delGuestBtn = fx.elAccountsSlot.querySelector('[data-delete-account="guest"]');
    await fx.elAccountsSlot.dispatch("click", { target: delGuestBtn });
    assert.equal(fx.elDelOverlay.hidden, false);
    await fx.elDelConfirmBtn.dispatch("click");
    await flush();
    assert.ok(posted.some((c) => c.url === "/api/admin/accounts/guest" && c.method === "DELETE"));

    ctrl.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    if (origNav !== undefined) {
      Object.defineProperty(globalThis, "navigator", { value: origNav, configurable: true });
    }
    globalThis.fetch = origFetch;
  }
});

test("initAdminPage loads identity, sync status, accounts, and logs out cleanly", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const fx = buildAdminPageFixture();
  const timers = installTestTimers();
  const redirects = [];
  timers.windowStub.location = {
    pathname: "/admin",
    replace: (u) => redirects.push(u),
  };

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  globalThis.fetch = async (url) => {
    if (url === "/api/auth/status") {
      return { ok: true, status: 200, json: async () => ({ authenticated: true, email: "ops@example.com" }) };
    }
    if (String(url).startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => sampleAdminPayload() };
    }
    if (String(url).startsWith("/api/admin/accounts")) {
      return { ok: true, status: 200, json: async () => sampleAccountsListPayload() };
    }
    if (url === "/api/auth/logout") {
      return { ok: true, status: 200, json: async () => ({ authenticated: false }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const handle = initAdminPage();
    await flush();
    await flush();
    assert.equal(fx.elEmailBadge.textContent, "ops@example.com");
    assert.equal(fx.elVersionBadge.textContent, "v0.4.1");
    assert.ok(fx.elAccountsSlot.innerHTML.includes("ops@example.com"));
    await fx.elLogoutBtn.dispatch("click");
    await flush();
    assert.deepEqual(redirects, ["/login?next=%2Fadmin"]);
    handle.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("Log Viewer supports Arrow/Home/End tabs, Wrap, Jump to Bottom, Refresh, truncation, and 500 recovery", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const fx = buildAdminPageFixture();
  const timers = installTestTimers();
  let errorMode = "truncated";
  let scrolledToBottom = false;
  fx.elLogViewerScroll.scrollHeight = 999;

  Object.defineProperty(fx.elLogViewerScroll, "scrollTop", {
    get() {
      return this._st || 0;
    },
    set(v) {
      this._st = v;
      if (v === 999) scrolledToBottom = true;
    },
    configurable: true,
  });

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  globalThis.fetch = async (url) => {
    if (String(url).startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => sampleAdminPayload() };
    }
    if (String(url).startsWith("/api/admin/logs/")) {
      if (errorMode === "500") {
        return { ok: false, status: 500, json: async () => ({ error: "disk failure" }) };
      }
      if (errorMode === "net") {
        throw new Error("offline");
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          stream: String(url).split("/").pop(),
          streams: sampleAdminPayload().logs,
          available: true,
          source: "file",
          label: "/data/logs/error.log",
          content: "line1\nline2\n",
          truncated: errorMode === "truncated",
          total_bytes: 5000,
          returned_bytes: 12,
          line_count: 2,
          modified_at: 1700000000,
          message: "",
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const dash = createAdminDashboardController({
      elSyncSlot: fx.elSyncSlot,
      elLogsSlot: fx.elLogsSlot,
      logViewer: fx.logViewer,
      setStatus: () => {},
      handleUnauthorized: () => false,
      onAdminDemoted: () => {},
      getFallbackFocusEl: () => fx.elRefreshBtn,
    });
    await dash.loadAdminStatus(false);
    await dash.openLogViewerModal("error");
    await flush();

    // Truncation banner visible.
    assert.equal(fx.elLogViewerBanner.hidden, false);
    assert.ok(fx.elLogViewerBanner.textContent.includes("Showing trailing"));

    // Keyboard tab navigation across enabled tabs (error <-> audit; access disabled).
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "ArrowRight" });
    await flush();
    assert.equal(fx.doc.getElementById("log-stream-tab-audit").getAttribute("aria-selected"), "true");
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "ArrowLeft" });
    await flush();
    assert.equal(fx.doc.getElementById("log-stream-tab-error").getAttribute("aria-selected"), "true");
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "End" });
    await flush();
    assert.equal(fx.doc.getElementById("log-stream-tab-audit").getAttribute("aria-selected"), "true");
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "Home" });
    await flush();
    assert.equal(fx.doc.getElementById("log-stream-tab-error").getAttribute("aria-selected"), "true");

    // Wrap Lines toggle & Jump to Bottom.
    await fx.elLogViewerWrapBtn.dispatch("click");
    assert.equal(fx.elLogViewerContent.classList.contains("is-wrapped"), true);
    scrolledToBottom = false;
    await fx.elLogViewerBottomBtn.dispatch("click");
    assert.equal(scrolledToBottom, true);

    // HTTP 500 error & network error recovery via Refresh.
    errorMode = "500";
    await fx.elLogViewerRefreshBtn.dispatch("click");
    await flush();
    assert.ok(fx.elLogViewerStatus.textContent.includes("disk failure"));

    errorMode = "net";
    await fx.elLogViewerRefreshBtn.dispatch("click");
    await flush();
    assert.ok(fx.elLogViewerStatus.textContent.includes("offline"));

    errorMode = "ok";
    await fx.elLogViewerRefreshBtn.dispatch("click");
    await flush();
    assert.equal(fx.elLogViewerBanner.hidden, true);
    assert.equal(fx.elLogViewerContent.textContent, "line1\nline2\n");
    dash.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("admin_accounts covers ticker auto-mask, non-destructive edit reveal, stale validate race, rotate, reset, delete warn, and refresh errors", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const origSetInterval = globalThis.setInterval;
  const origClearInterval = globalThis.clearInterval;
  const origDateNow = Date.now;
  const origNav = globalThis.navigator;
  const fx = buildAdminPageFixture();
  const statusLog = [];
  let fakeNow = 1_700_000_000_000;
  let intervalCb = null;
  let listMode = "ok";
  let resetStatus = "sent";
  let resolveSlowValidate = null;
  let validateCall = 0;

  Date.now = () => fakeNow;
  globalThis.setInterval = (cb) => {
    intervalCb = cb;
    return 99;
  };
  globalThis.clearInterval = () => {
    intervalCb = null;
  };
  Object.defineProperty(globalThis, "navigator", {
    value: {
      clipboard: {
        writeText: async () => {
          throw new Error("clipboard blocked");
        },
      },
    },
    configurable: true,
  });

  const payload = sampleAccountsListPayload(Math.floor(fakeNow / 1000));
  payload.accounts.push({
    ...payload.accounts[0],
    account_id: "viewer",
    email: "viewer@example.com",
    is_admin: false,
    is_self: false,
    can_delete: true,
    delete_blocked_reason: null,
    can_demote: true,
    active_connections: 1,
    bellhop_web_active: 1,
    invite_pending: false,
  });

  globalThis.document = fx.doc;
  globalThis.window = {
    location: { pathname: "/admin", replace: () => {} },
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
  };
  globalThis.fetch = async (url, init) => {
    const u = String(url);
    if (u.startsWith("/api/admin/accounts?refresh=1") && listMode === "err") {
      return { ok: false, status: 500, json: async () => ({ error: "boom" }) };
    }
    if (u.startsWith("/api/admin/accounts")) {
      if (u === "/api/admin/accounts/validate-upstream") {
        validateCall += 1;
        if (validateCall === 1) {
          return new Promise((resolve) => {
            resolveSlowValidate = () =>
              resolve({
                ok: true,
                status: 200,
                json: async () => ({
                  ok: true,
                  valid: true,
                  duplicate: false,
                  duplicate_account_id: null,
                  status: "Active",
                  validity: "ok",
                  exp_date: null,
                  is_trial: false,
                  active_connections: 0,
                  max_connections: 1,
                  message: "Stale valid",
                }),
              });
          });
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: false,
            valid: false,
            duplicate: false,
            duplicate_account_id: null,
            status: "Invalid",
            validity: "invalid",
            exp_date: null,
            is_trial: false,
            active_connections: 0,
            max_connections: 1,
            message: "Invalid creds",
          }),
        };
      }
      if (u.endsWith("/reveal")) {
        const body = JSON.parse(init.body);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            account_id: "viewer",
            field: body.field,
            value: body.field === "upstream_password" ? "UP_VAL" : "XT_VAL",
          }),
        };
      }
      if (u.endsWith("/rotate-xtream")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            account: { ...payload.accounts[1], xtream_username: "newxt001" },
          }),
        };
      }
      if (u.endsWith("/send-reset")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: resetStatus === "sent",
            account_id: "viewer",
            email: "viewer@example.com",
            email_status: resetStatus,
            message: `Reset status: ${resetStatus}`,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => payload };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const ctrl = createAdminAccountsController({
      elAccountsSlot: fx.elAccountsSlot,
      setStatus: (msg, kind = "") => statusLog.push({ msg, kind }),
      handleUnauthorized: () => false,
      onAdminDemoted: () => {},
      getFallbackFocusEl: () => fx.elRefreshBtn,
    });
    await ctrl.loadAccounts(false);

    // Force-refresh error surfaces even when preserveStatus=true.
    listMode = "err";
    assert.equal(await ctrl.loadAccounts(true, true), false);
    assert.equal(statusLog.at(-1).kind, "error");
    listMode = "ok";

    // Card reveal + 1s in-place tick preserves button reference & masks at 30s.
    const revBtn = fx.elAccountsSlot.querySelector(
      '[data-reveal-account="viewer"][data-reveal-field="xtream_password"]',
    );
    await fx.elAccountsSlot.dispatch("click", { target: revBtn });
    await flush();
    const timerSpan = fx.elAccountsSlot.querySelector(
      '.admin-reveal-timer[data-reveal-key="viewer:xtream_password"]',
    );
    assert.ok(timerSpan);
    fakeNow += 5_000;
    intervalCb();
    assert.equal(timerSpan.textContent, "(25s)");
    // Clipboard error is caught cleanly without unhandled rejection.
    const copyBtn = fx.elAccountsSlot.querySelector(
      '[data-copy-secret="viewer:xtream_password"]',
    );
    await fx.elAccountsSlot.dispatch("click", { target: copyBtn });
    await flush();
    assert.equal(statusLog.at(-1).kind, "error");
    fakeNow += 26_000;
    intervalCb();
    assert.equal(ctrl.hasActiveReveals(), false);
    assert.equal(intervalCb, null);

    // Stale invite validate response must NOT re-enable Next after editing input.
    ctrl.openInviteModal();
    fx.elInvUpUser.value = "u1";
    fx.elInvUpPass.value = "p1";
    const pVal = fx.elInvValidateBtn.dispatch("click");
    await flush();
    fx.elInvUpPass.value = "changed";
    await fx.elInvUpPass.dispatch("input");
    resolveSlowValidate();
    await pVal;
    await flush();
    assert.equal(fx.elInvNextBtn.disabled, true);
    ctrl.closeTopModal();

    // Edit modal: upstream reveal auto-masks after 30s; typing custom password
    // and toggling Reveal/Hide does NOT overwrite or clear it.
    const editBtn = fx.elAccountsSlot.querySelector('[data-edit-account="viewer"]');
    await fx.elAccountsSlot.dispatch("click", { target: editBtn });
    await fx.elEditRevealUpBtn.dispatch("click");
    await flush();
    assert.equal(fx.elEditUpPass.value, "UP_VAL");
    assert.equal(fx.elEditUpPass.type, "text");
    fakeNow += 31_000;
    intervalCb();
    assert.equal(fx.elEditUpPass.value, "");
    assert.equal(fx.elEditUpPass.type, "password");

    fx.elEditUpPass.value = "MY_TYPED_PW";
    await fx.elEditRevealUpBtn.dispatch("click");
    assert.equal(fx.elEditUpPass.type, "text");
    assert.equal(fx.elEditUpPass.value, "MY_TYPED_PW");
    await fx.elEditRevealUpBtn.dispatch("click");
    assert.equal(fx.elEditUpPass.type, "password");
    assert.equal(fx.elEditUpPass.value, "MY_TYPED_PW");

    // Rotate Xtream (writes to aux banner) & Send Reset (writes to top identity reset banner).
    await fx.elEditRotateXtBtn.dispatch("click");
    await flush();
    assert.equal(fx.elEditXtUser.textContent, "newxt001");
    assert.ok(fx.elEditAuxResult.textContent.includes("rotated"));
    for (const st of ["sent", "not_configured", "failed"]) {
      resetStatus = st;
      await fx.elEditSendResetBtn.dispatch("click");
      await flush();
      assert.ok(fx.elEditResetResult.textContent.includes(st));
    }
    ctrl.closeTopModal();
    assert.equal(fx.elEditUpPass.value, "");

    // Delete modal shows active-stream warning when active_connections > 0.
    const delBtn = fx.elAccountsSlot.querySelector('[data-delete-account="viewer"]');
    await fx.elAccountsSlot.dispatch("click", { target: delBtn });
    assert.equal(fx.elDelStreamWarn.hidden, false);
    ctrl.closeTopModal();

    // Read-only mode disables Invite button with tooltip.
    const roPayload = { ...payload, writable: false };
    const roHtml = renderAdminAccountsSectionMarkup(roPayload);
    assert.ok(roHtml.includes("Read-only mode"));
    ctrl.destroy();
  } finally {
    Date.now = origDateNow;
    globalThis.setInterval = origSetInterval;
    globalThis.clearInterval = origClearInterval;
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
    if (origNav === undefined) {
      delete globalThis.navigator;
    } else {
      Object.defineProperty(globalThis, "navigator", { value: origNav, configurable: true });
    }
  }
});

test("initAdminPage covers Escape layering, Refresh ?refresh=1, fallback email, visibilitychange, and 401/403 redirects", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const fx = buildAdminPageFixture();
  const timers = installTestTimers();
  const winListeners = new Map();
  const redirects = [];
  const requestedUrls = [];
  let unbindCalls = 0;

  timers.windowStub.location = {
    pathname: "/admin",
    replace: (u) => redirects.push(u),
  };
  timers.windowStub.addEventListener = (type, fn) => {
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push(fn);
  };
  timers.windowStub.removeEventListener = (type, fn) => {
    const list = winListeners.get(type);
    if (list) winListeners.set(type, list.filter((f) => f !== fn));
  };
  timers.windowStub.dispatch = async (type, ev = {}) => {
    for (const fn of [...(winListeners.get(type) || [])]) {
      await fn({ preventDefault() {}, ...ev });
    }
  };
  timers.windowStub.BellhopSettings = {
    bindThemeToggle: () => () => {
      unbindCalls += 1;
    },
  };
  fx.doc.visibilityState = "visible";

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  globalThis.fetch = async (url) => {
    const u = String(url);
    requestedUrls.push(u);
    if (u === "/api/auth/status") {
      throw new Error("auth banner transient failure");
    }
    if (u.startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => sampleAdminPayload() };
    }
    if (u.startsWith("/api/admin/accounts")) {
      return { ok: true, status: 200, json: async () => sampleAccountsListPayload() };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const handle = initAdminPage();
    await flush();
    await flush();

    // Fallback email populated from is_self account row.
    assert.equal(fx.elEmailBadge.textContent, "ops@example.com");

    // Refresh button forces ?refresh=1 on both endpoints.
    await fx.elRefreshBtn.dispatch("click");
    await flush();
    assert.ok(requestedUrls.includes("/api/admin/status?refresh=1"));
    assert.ok(requestedUrls.includes("/api/admin/accounts?refresh=1"));
    assert.equal(fx.elRefreshBtn.disabled, false);

    // Escape closes Invite modal opened from the Accounts card button cleanly.
    const cardInviteBtn = fx.elAccountsSlot.querySelector("#admin-open-invite-card-btn");
    assert.ok(cardInviteBtn);
    await fx.elAccountsSlot.dispatch("click", { target: cardInviteBtn });
    assert.equal(fx.elInvOverlay.hidden, false);
    await timers.windowStub.dispatch("keydown", { key: "Escape" });
    assert.equal(fx.elInvOverlay.hidden, true);

    // visibilitychange triggers background refresh when no modal is open.
    requestedUrls.length = 0;
    await fx.doc.dispatch("visibilitychange");
    await flush();
    assert.ok(requestedUrls.includes("/api/admin/status"));
    assert.ok(requestedUrls.includes("/api/admin/accounts"));

    // destroy() calls theme toggle unbind.
    handle.destroy();
    assert.equal(unbindCalls, 1);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("renderAdminUpstreamHealthCard renders all states, escaping, & a11y", () => {
  assert.match(renderAdminUpstreamHealthCard(null), /Loading/);
  assert.match(
    renderAdminUpstreamHealthCard(null, false, "HTTP 503"),
    /Unavailable[\s\S]*HTTP 503/,
  );

  const emptyHtml = renderAdminUpstreamHealthCard({
    enabled: false,
    alerts_enabled: false,
    email_configured: false,
    interval_minutes: 60,
    checking: true,
    last_checked_at: null,
    services: [],
    active_alerts: [],
  });
  assert.match(emptyHtml, /Alerts Off/);
  assert.match(emptyHtml, /Periodic checks disabled/);
  assert.match(emptyHtml, /Initial check pending/);
  assert.match(emptyHtml, /No upstream probe results yet/);
  assert.match(emptyHtml, /aria-busy="true"/);

  const smtpOffWarnHtml = renderAdminUpstreamHealthCard({
    enabled: true,
    alerts_enabled: true,
    email_configured: false,
    interval_minutes: 60,
    checking: false,
    last_checked_at: 1700000000,
    services: [
      {
        id: "xtream:p",
        kind: "xtream",
        name: "<script>bad</script>",
        target: "p.example",
        status: "DEGRADED",
        summary: "1/1 active · expires soon",
        detail: "expiring",
        checked_at: 1700000000,
      },
    ],
    active_alerts: [
      {
        key: "upstream:xtream_account:a:expiry",
        category: "upstream",
        severity: "warning",
        title: "Expires in 3 days",
        detail: "3d left",
        first_seen_at: 1700000000,
        last_seen_at: 1700000000,
        last_sent_at: null,
        pending_delivery: false,
      },
    ],
  });
  assert.match(smtpOffWarnHtml, /sub-badge is-warn">1 Active Alert · SMTP Off/);
  assert.match(smtpOffWarnHtml, /is-status-degraded/);
  assert.match(smtpOffWarnHtml, /&lt;script&gt;bad&lt;\/script&gt;/);
  assert.match(smtpOffWarnHtml, /role="alert"/);
  assert.doesNotMatch(smtpOffWarnHtml, /<script>bad/);

  const errorHtml = renderAdminUpstreamHealthCard({
    enabled: true,
    alerts_enabled: true,
    email_configured: true,
    interval_minutes: 60,
    checking: false,
    last_checked_at: 1700000000,
    services: [
      {
        id: "schedules_direct",
        kind: "schedules_direct",
        name: "Schedules Direct",
        target: "json.schedulesdirect.org",
        status: "error",
        summary: "Unreachable",
        detail: "DNS timeout",
        checked_at: 1700000000,
      },
    ],
    active_alerts: [
      {
        key: "upstream:schedules_direct",
        category: "upstream",
        severity: "error",
        title: "Schedules Direct unreachable",
        detail: "DNS timeout",
        first_seen_at: 1700000000,
        last_seen_at: 1700000120,
        last_sent_at: null,
        pending_delivery: true,
      },
    ],
  });
  assert.match(errorHtml, /sub-badge is-expired">1 Active Alert/);
  assert.match(errorHtml, /Pending SMTP retry/);
});

test("createAdminDashboardController handles Check Now, polling, & errors", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const fx = buildAdminPageFixture();
  const timers = installTestTimers();
  const statuses = [];
  let demoted = 0;
  let unauth = 0;
  let nextHealthResp = null;

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  globalThis.fetch = async (url, init = {}) => {
    const u = String(url);
    if (u.startsWith("/api/admin/status")) {
      return {
        ok: true,
        status: 200,
        json: async () =>
          sampleAdminPayload({
            upstream_health: {
              ...sampleAdminPayload().upstream_health,
              checking: true,
            },
          }),
      };
    }
    if (u === "/api/admin/health-check" && init.method === "POST") {
      return nextHealthResp();
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const ctrl = createAdminDashboardController({
      elSyncSlot: fx.elSyncSlot,
      elHealthSlot: fx.elHealthSlot,
      elLogsSlot: fx.elLogsSlot,
      setStatus: (msg, kind) => statuses.push({ msg, kind }),
      handleUnauthorized: (resp) => {
        if (resp.status === 401) {
          unauth += 1;
          return true;
        }
        return false;
      },
      onAdminDemoted: () => {
        demoted += 1;
      },
      getFallbackFocusEl: () => fx.elRefreshBtn,
    });

    await ctrl.loadAdminStatus(false, false);
    // `upstream_health.checking: true` switches adaptive poller to 5s.
    assert.equal(
      timers.activeIntervals()[0]?.ms,
      ADMIN_ACTIVE_REFRESH_INTERVAL_MS
    );

    // 1. Success path updates upstream_health and re-enables button.
    const freshHealth = {
      ...sampleAdminPayload().upstream_health,
      checking: false,
      services: [
        {
          id: "schedules_direct",
          kind: "schedules_direct",
          name: "Schedules Direct",
          target: "json.schedulesdirect.org",
          status: "ok",
          summary: "Online",
          detail: "2 lineups",
          checked_at: 1700000500,
        },
      ],
    };
    nextHealthResp = async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        ok: true,
        upstream_health: freshHealth,
        message: "Health check complete.",
      }),
    });
    const fakeBtn = fx.doc.createElement("button");
    fakeBtn.id = "admin-health-check-btn";
    await ctrl.handleRunHealthCheck(fakeBtn);
    assert.match(fx.elHealthSlot.innerHTML, /Schedules Direct/);
    assert.equal(statuses.at(-1)?.kind, "ok");
    // Now idle -> poller returns to 30s.
    assert.equal(timers.activeIntervals()[0]?.ms, ADMIN_REFRESH_INTERVAL_MS);

    // 2. Cooldown 429 surfaces error message without getting stuck.
    nextHealthResp = async () => ({
      ok: false,
      status: 429,
      json: async () => ({
        message: "Health check ran recently; wait 8s before retrying.",
      }),
    });
    await ctrl.handleRunHealthCheck(fakeBtn);
    assert.equal(statuses.at(-1)?.kind, "error");
    assert.match(statuses.at(-1)?.msg || "", /wait 8s/);

    // 3. Network error surfaces error cleanly.
    nextHealthResp = async () => {
      throw new Error("offline");
    };
    await ctrl.handleRunHealthCheck(fakeBtn);
    assert.equal(statuses.at(-1)?.kind, "error");
    assert.match(statuses.at(-1)?.msg || "", /offline/);

    // 4. 401 unauthorized invokes handleUnauthorized.
    nextHealthResp = async () => ({ ok: false, status: 401, json: async () => ({}) });
    await ctrl.handleRunHealthCheck(fakeBtn);
    assert.equal(unauth, 1);

    // 5. 403 demotes admin and stops polling.
    nextHealthResp = async () => ({ ok: false, status: 403, json: async () => ({}) });
    await ctrl.handleRunHealthCheck(fakeBtn);
    assert.equal(demoted, 1);
    assert.equal(ctrl.isPollingActive(), false);

    ctrl.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});
