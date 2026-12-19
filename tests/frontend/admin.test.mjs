/**
 * Unit tests for Bellhop's Admin Operations Dashboard and Server Log Viewer (`admin.js`).
 */
import assert from "node:assert/strict";
import test from "node:test";

import { FakeDocument } from "./_dom_stub.mjs";
import {
  ADMIN_ACTIVE_REFRESH_INTERVAL_MS,
  ADMIN_REFRESH_INTERVAL_MS,
  coverageToneClass,
  formatByteSize,
  formatDuration,
  formatPct,
  normalizeLogStream,
  renderAdminSyncHealthCard,
} from "../../src/bellhop/web/static/admin.js";
import { createSettingsController } from "../../src/bellhop/web/static/settings.js";

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

/** Build a reusable FakeDocument fixture with Settings drawer + Log Viewer modal DOM. */
const buildAdminSettingsFixture = () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsBtn = doc.createElement("button");
  elSettingsBtn.id = "settings-btn";
  elSettingsBtn.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.id = "settings-overlay";
  elSettingsOverlay.hidden = true;
  const elSettingsBackdrop = doc.createElement("div");
  const elSettingsCloseBtn = doc.createElement("button");
  elSettingsCloseBtn.id = "close-settings-btn";
  const elSettingsEmailBadge = doc.createElement("span");
  const elSettingsTabs = doc.createElement("div");
  elSettingsTabs.id = "settings-tabs";
  elSettingsTabs.innerHTML = `
    <button id="settings-tab-stream" class="settings-tab active" type="button" role="tab" aria-selected="true" data-settings-tab="stream">Stream</button>
    <button id="settings-tab-password" class="settings-tab" type="button" role="tab" aria-selected="false" data-settings-tab="password">Password</button>
    <button id="settings-tab-admin" class="settings-tab" type="button" role="tab" aria-selected="false" data-settings-tab="admin" hidden>Admin</button>
  `;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");

  const elLogViewerOverlay = doc.createElement("div");
  elLogViewerOverlay.id = "log-viewer-overlay";
  elLogViewerOverlay.hidden = true;
  const elLogViewerBackdrop = doc.createElement("div");
  const elLogViewerCloseBtn = doc.createElement("button");
  elLogViewerCloseBtn.id = "close-log-viewer-btn";
  const elLogViewerStreamTabs = doc.createElement("div");
  elLogViewerStreamTabs.id = "log-viewer-stream-tabs";
  elLogViewerStreamTabs.innerHTML = `
    <button id="log-stream-tab-error" class="seg-btn active" type="button" role="tab" aria-selected="true" aria-controls="log-viewer-scroll" tabindex="0" data-log-stream="error">Error</button>
    <button id="log-stream-tab-audit" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="audit">Audit</button>
    <button id="log-stream-tab-access" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="access">Access</button>
  `;
  const elLogViewerSourceBadge = doc.createElement("span");
  const elLogViewerMeta = doc.createElement("div");
  const elLogViewerBanner = doc.createElement("div");
  elLogViewerBanner.hidden = true;
  const elLogViewerScroll = doc.createElement("div");
  elLogViewerScroll.id = "log-viewer-scroll";
  elLogViewerScroll.scrollHeight = 1200;
  const elLogViewerContent = doc.createElement("pre");
  const elLogViewerStatus = doc.createElement("div");
  const elLogViewerStats = doc.createElement("div");
  const elLogViewerWrapBtn = doc.createElement("button");
  const elLogViewerBottomBtn = doc.createElement("button");
  const elLogViewerCopyBtn = doc.createElement("button");
  elLogViewerCopyBtn.textContent = "Copy";
  const elLogViewerRefreshBtn = doc.createElement("button");

  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsBtn);
  doc.body.appendChild(elSettingsOverlay);
  doc.body.appendChild(elLogViewerOverlay);
  elSettingsOverlay.appendChild(elSettingsBackdrop);
  elSettingsOverlay.appendChild(elSettingsCloseBtn);
  elSettingsOverlay.appendChild(elSettingsEmailBadge);
  elSettingsOverlay.appendChild(elSettingsTabs);
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  elLogViewerScroll.appendChild(elLogViewerContent);
  for (const el of [
    elLogViewerBackdrop,
    elLogViewerCloseBtn,
    elLogViewerStreamTabs,
    elLogViewerSourceBadge,
    elLogViewerMeta,
    elLogViewerBanner,
    elLogViewerScroll,
    elLogViewerStatus,
    elLogViewerStats,
    elLogViewerWrapBtn,
    elLogViewerBottomBtn,
    elLogViewerCopyBtn,
    elLogViewerRefreshBtn,
  ]) {
    elLogViewerOverlay.appendChild(el);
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
    elPlayerOverlay,
    elSettingsBtn,
    elSettingsOverlay,
    elSettingsBackdrop,
    elSettingsCloseBtn,
    elSettingsEmailBadge,
    elSettingsTabs,
    elSettingsBody,
    elSettingsStatus,
    elSettingsReloadBtn,
    logViewer,
    ...logViewer,
  };
};

const sampleAccountPayload = (isAdmin = true) => ({
  account_id: isAdmin ? "ops" : "viewer",
  email: isAdmin ? "ops@example.com" : "viewer@example.com",
  is_admin: isAdmin,
  xtream_username: "ab12cd34",
  xtream_password: "ef56gh78",
  xtream_lineup: null,
  effective_xtream_lineup: "default",
  xtream_logo_theme: null,
  effective_xtream_logo_theme: "dark",
  xtream_prefix_channel_numbers: null,
  effective_xtream_prefix_channel_numbers: true,
  available_lineups: [],
  player_urls: {
    xtream_server_url: "",
    m3u_url: "",
    m3u_hls_url: "",
    xmltv_url: "",
  },
  upstream_subscription: null,
});

const defaultStreamsMeta = () => [
  { stream: "error", available: true, source: "file", label: "error.log", message: "" },
  { stream: "audit", available: true, source: "file", label: "audit.log", message: "" },
  { stream: "access", available: false, source: "none", label: "disabled", message: "Access logging is disabled." },
];

const sampleAdminPayload = (overrides = {}) => ({
  server_timestamp: 1700000000,
  version: "0.3.1",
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
  logs: defaultStreamsMeta(),
  sync_supported: true,
  ...overrides,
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
  // Single lineup omits redundant All Lineups row while rendering 4 tiles + unprobed count.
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
  assert.ok(singleHtml.includes(">Scope<"));
  assert.ok(singleHtml.includes(">Slots<"));
  assert.ok(singleHtml.includes(">Stations<"));
  assert.ok(singleHtml.includes(">Feeds<"));
  assert.ok(singleHtml.includes(">Streams<"));
  assert.equal(singleHtml.includes("All Lineups"), false);
  assert.ok(singleHtml.includes("190/200"));
  assert.ok(singleHtml.includes("175/185"));
  assert.ok(singleHtml.includes("160"));
  assert.ok(singleHtml.includes("195/210"));
  assert.ok(singleHtml.includes("10 unp"));

  // Multi-lineup prepends global `All Lineups` row and removes `unp` suffix when 0 unprobed.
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
  assert.ok(multiHtml.includes("925/2,147"));
  assert.ok(multiHtml.includes("699/1,656"));
  assert.ok(multiHtml.includes("514"));
  assert.ok(multiHtml.includes("1,180/1,308"));
  assert.equal(/\d+ unp\b/.test(multiHtml), false);
});

test("Admin tab handles initial load error recovery, rich state variants, and cold-open tab race", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  let isAdminFlag = false;
  let adminStatusCode = 500;
  let accountResolve = null;
  let adminPayload = sampleAdminPayload();
  const requestedUrls = [];

  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
  globalThis.fetch = async (url) => {
    requestedUrls.push(String(url));
    if (url === "/api/account?include_subscription=0" || url === "/api/account") {
      if (accountResolve) {
        return new Promise((res) => {
          accountResolve = () =>
            res({ ok: true, status: 200, json: async () => sampleAccountPayload(isAdminFlag) });
        });
      }
      return { ok: true, status: 200, json: async () => sampleAccountPayload(isAdminFlag) };
    }
    if (url.startsWith("/api/admin/status")) {
      if (adminStatusCode >= 400) {
        return {
          ok: false,
          status: adminStatusCode,
          json: async () => ({ error: "Admin status failed" }),
        };
      }
      return { ok: true, status: 200, json: async () => adminPayload };
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  try {
    // 1. Viewer cannot access Admin tab or Log Viewer.
    const viewerFx = buildAdminSettingsFixture();
    globalThis.document = viewerFx.doc;
    const viewerCtrl = createSettingsController({
      ...viewerFx,
      redirectToLogin: () => {},
      pollIntervalMs: 0,
      adminPollIntervalMs: 0,
    });
    await viewerCtrl.checkSettingsAvailability();
    assert.equal(viewerFx.doc.getElementById("settings-tab-admin").hidden, true);
    await viewerCtrl.openSettingsDrawer("admin");
    assert.equal(viewerFx.doc.getElementById("open-log-stream-error"), null);
    await viewerCtrl.openLogViewerModal();
    assert.equal(viewerCtrl.isLogViewerOpen(), false);
    viewerCtrl.destroy();

    // 2. Cold-open("admin") respects user switching to Password while `/api/account` is slow.
    isAdminFlag = true;
    accountResolve = true;
    const coldFx = buildAdminSettingsFixture();
    globalThis.document = coldFx.doc;
    const coldCtrl = createSettingsController({
      ...coldFx,
      redirectToLogin: () => {},
      pollIntervalMs: 0,
      adminPollIntervalMs: 0,
    });
    const openPromise = coldCtrl.openSettingsDrawer("admin");
    await flush();
    coldCtrl.setActiveTab("password");
    assert.equal(typeof accountResolve, "function");
    accountResolve();
    accountResolve = null;
    await openPromise;
    assert.equal(coldFx.doc.getElementById("settings-tab-password").classList.contains("active"), true);
    assert.equal(requestedUrls.some((u) => u.startsWith("/api/admin/status")), false);
    coldCtrl.destroy();

    // 3. Initial 500 error renders Unavailable card; background recovery clears status; state variants render.
    const fx = buildAdminSettingsFixture();
    globalThis.document = fx.doc;
    const ctrl = createSettingsController({
      ...fx,
      redirectToLogin: () => {},
      pollIntervalMs: 0,
      adminPollIntervalMs: 30_000,
      adminActivePollIntervalMs: 5_000,
    });
    await ctrl.checkSettingsAvailability();
    await ctrl.openSettingsDrawer("admin");
    await flush();

    assert.equal(fx.elSettingsStatus.className, "settings-status is-error");
    assert.ok(fx.doc.getElementById("admin-lock-pill").textContent.includes("Unavailable"));
    assert.ok(fx.doc.getElementById("admin-dashboard-slot").innerHTML.includes("HTTP 500"));

    // Recovery after transient initial failure clears `#settings-status` cleanly.
    adminStatusCode = 200;
    adminPayload = sampleAdminPayload({
      sync_supported: false,
      schedule: { enabled: false, time: "04:00", timezone: null, next_run_at: null, due_reasons: [], sync_in_progress: true },
      last_run: {
        has_run: false,
        status: "error",
        trigger: "none",
        started_at: null,
        finished_at: null,
        duration_sec: null,
        executed_phases: [],
        skipped_phases: [],
        new_channels: 0,
        changed_channels: 0,
        unchanged_channels: 0,
        removed_channels: 0,
        probed_streams: 0,
        probed_ok: 0,
        probed_failed: 0,
        validation_due: 0,
        validation_skipped_reason: "Account inactive",
        error: "SD login failed",
      },
      lineups: [
        {
          key: "warn_lu",
          label: "Mid Coverage",
          lineup_id: "USA-W",
          total_channels: 100,
          active_channels: 75,
          failed_validation: 10,
          unmatched: 15,
          coverage_percent: 75.0,
          total_stations: 95,
          active_stations: 72,
          failed_stations: 9,
          unmatched_stations: 14,
          active_feeds: 68,
          failed_feeds: 9,
          matched_streams: 85,
          healthy_streams: 75,
          failed_streams: 10,
          unprobed_streams: 0,
          generated_at: null,
        },
        {
          key: "low_lu",
          label: "Low Coverage",
          lineup_id: "USA-L",
          total_channels: 100,
          active_channels: 50,
          failed_validation: 20,
          unmatched: 30,
          coverage_percent: 50.0,
          total_stations: 90,
          active_stations: 45,
          failed_stations: 18,
          unmatched_stations: 27,
          active_feeds: 40,
          failed_feeds: 18,
          matched_streams: 70,
          healthy_streams: 48,
          failed_streams: 22,
          unprobed_streams: 0,
          generated_at: null,
        },
      ],
      probing: {
        validation_enabled: false,
        total_candidate_streams: 100,
        validated_ok: 0,
        validated_failed: 0,
        unprobed: 100,
        due_now: 0,
      },
      tuners: [
        {
          account_id: "u1",
          email: "u1@example.com",
          is_pipeline: false,
          status: "Unknown",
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
          upstream_fetched_at: null,
          upstream_error: false,
        },
        {
          account_id: "u2",
          email: "u2@example.com",
          is_pipeline: false,
          status: "Expired",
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
          upstream_fetched_at: null,
          upstream_error: true,
        },
      ],
    });
    await fx.elSettingsReloadBtn.dispatch("click");
    await flush();
    assert.equal(fx.elSettingsStatus.textContent, "");
    const html = fx.doc.getElementById("admin-dashboard-slot").innerHTML;
    assert.ok(html.includes("Sync starting"));
    assert.ok(html.includes("Background scheduler is disabled"));
    assert.ok(html.includes("Last sync error: SD login failed"));
    assert.ok(html.includes("Validation skipped: Account inactive"));
    assert.ok(html.includes("No pipeline sync has been recorded yet."));
    assert.ok(html.includes("Disabled"));
    assert.ok(html.includes("Not scheduled"));
    assert.ok(html.includes("All caches fresh"));
    assert.ok(html.includes(">Off<"));
    assert.ok(html.includes("is-warn"));
    assert.ok(html.includes("is-expired"));

    // 4. `403` admin demotion during background poll hides Admin tab and stops timers cleanly.
    assert.equal(timers.activeIntervals().length, 1);
    adminStatusCode = 403;
    await timers.activeIntervals()[0].fn();
    await flush();
    assert.equal(timers.activeIntervals().length, 0);
    assert.equal(fx.doc.getElementById("settings-tab-admin").hidden, true);
    assert.equal(fx.elSettingsStatus.className, "settings-status is-error");
    assert.equal(fx.elSettingsStatus.textContent, "Administrator privileges required.");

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

test("Admin Force Sync handles 401 without timer leak, 409, network errors, focus preserve & visibility", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  let adminPayload = sampleAdminPayload({
    tuners: [
      { ...sampleAdminPayload().tuners[0], releasing: true },
    ],
  });
  let syncMode = "202";
  let statusDelayResolve = null;
  let adminStatusCalls = 0;
  let loginRedirects = 0;

  const fx = buildAdminSettingsFixture();
  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
  globalThis.fetch = async (url) => {
    if (url.startsWith("/api/account")) {
      return { ok: true, status: 200, json: async () => sampleAccountPayload(true) };
    }
    if (url.startsWith("/api/admin/status")) {
      adminStatusCalls += 1;
      if (statusDelayResolve === "hold") {
        return new Promise((res) => {
          statusDelayResolve = () =>
            res({ ok: true, status: 200, json: async () => adminPayload });
        });
      }
      return { ok: true, status: 200, json: async () => adminPayload };
    }
    if (url === "/api/admin/sync") {
      if (syncMode === "network_error") throw new Error("socket hang up");
      if (syncMode === "401") return { ok: false, status: 401, json: async () => ({}) };
      if (syncMode === "409") {
        return {
          ok: false,
          status: 409,
          json: async () => ({ ok: false, started: false, message: "Pipeline lock held." }),
        };
      }
      adminPayload = sampleAdminPayload({
        pipeline_lock: { locked: true, pid: 9876, started_at: "2026-12-17T04:10:00Z", phases: ["lineup"] },
        schedule: { ...adminPayload.schedule, sync_in_progress: true },
        last_run: {
          ...adminPayload.last_run,
          trigger: "existing",
          validation_skipped_reason: "Upstream check unavailable",
        },
        tuners: [],
        coverage: {
          ...sampleAdminPayload().coverage,
          total_slots: 0,
          active_slots: 0,
          failed_slots: 0,
          unmatched_slots: 0,
          slot_coverage_percent: 0.0,
          total_stations: 0,
          active_stations: 0,
          failed_stations: 0,
          unmatched_stations: 0,
          station_coverage_percent: 0.0,
          active_feeds: 0,
          failed_feeds: 0,
        },
        lineups: [],
      });
      return {
        ok: true,
        status: 202,
        json: async () => ({ ok: true, started: true, message: "Pipeline sync started." }),
      };
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  try {
    const ctrl = createSettingsController({
      ...fx,
      redirectToLogin: () => {
        loginRedirects += 1;
      },
      pollIntervalMs: 0,
      adminPollIntervalMs: 30_000,
      adminActivePollIntervalMs: 5_000,
    });

    await ctrl.openSettingsDrawer("admin");
    await flush();
    assert.equal(timers.activeIntervals().length, 1);
    assert.equal(timers.activeIntervals()[0].ms, 5_000);

    // Focus on Audit log pill is preserved across background poll DOM updates.
    const auditBtn = fx.doc.getElementById("open-log-stream-audit");
    auditBtn.focus();
    await timers.activeIntervals()[0].fn();
    await flush();
    assert.equal(fx.doc.activeElement, fx.doc.getElementById("open-log-stream-audit"));

    // Visibility change triggers refresh when returning to visible tab on Admin tab.
    fx.doc.visibilityState = "hidden";
    await fx.doc.dispatch("visibilitychange");
    const callsBeforeVis = adminStatusCalls;
    fx.doc.visibilityState = "visible";
    await fx.doc.dispatch("visibilitychange");
    await flush();
    assert.equal(adminStatusCalls, callsBeforeVis + 1);

    // Double-click re-entrancy guard & 202 sync disables button + updates to Validation stopped early.
    const syncBtn = fx.doc.getElementById("admin-force-sync-btn");
    const p1 = fx.elSettingsBody.dispatch("click", { target: syncBtn });
    const p2 = fx.elSettingsBody.dispatch("click", { target: syncBtn });
    await Promise.all([p1, p2]);
    await flush();
    assert.equal(fx.elSettingsStatus.className, "settings-status is-ok");
    const html = fx.doc.getElementById("admin-dashboard-slot").innerHTML;
    assert.ok(html.includes("pre-upgrade state"));
    assert.ok(html.includes(">—<"));
    assert.ok(html.includes("Validation stopped early: Upstream check unavailable"));
    assert.ok(html.includes("No lineup bundles exported yet."));
    assert.ok(html.includes("No upstream accounts configured."));
    assert.equal(fx.doc.getElementById("admin-force-sync-btn").disabled, true);

    // Test 409 busy conflict and network error.
    adminPayload = sampleAdminPayload();
    await fx.elSettingsReloadBtn.dispatch("click");
    await flush();
    syncMode = "409";
    await fx.elSettingsBody.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.equal(fx.elSettingsStatus.className, "settings-status is-error");
    assert.equal(fx.elSettingsStatus.textContent, "Pipeline lock held.");

    syncMode = "network_error";
    await fx.elSettingsBody.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.ok(fx.elSettingsStatus.textContent.includes("Network error starting sync"));

    // Tab switch while /api/admin/status reload is in-flight does not overwrite Password tab status.
    statusDelayResolve = "hold";
    const pendingReload = fx.elSettingsReloadBtn.dispatch("click");
    await flush();
    ctrl.setActiveTab("password");
    assert.equal(fx.elSettingsStatus.textContent, "");
    statusDelayResolve();
    statusDelayResolve = null;
    await pendingReload;
    assert.equal(fx.elSettingsStatus.textContent, "");

    // Returning to Admin restarts poller; `401` on Force Sync stops poller with ZERO timer leak!
    ctrl.setActiveTab("admin");
    await flush();
    assert.equal(timers.activeIntervals().length, 1);
    syncMode = "401";
    await fx.elSettingsBody.dispatch("click", { target: fx.doc.getElementById("admin-force-sync-btn") });
    await flush();
    assert.equal(loginRedirects, 1);
    assert.equal(timers.activeIntervals().length, 0);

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

test("Server Log Viewer handles WAI-ARIA tabs, stream races, empty/network errors, clipboard fallback & focus", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  const fx = buildAdminSettingsFixture();
  const streamsMeta = defaultStreamsMeta();
  const execCopies = [];
  let clipboardMode = "execCommand";
  let pendingErrorResolve = null;
  let nextAuditMode = "ok";

  fx.doc.execCommand = (cmd) => {
    execCopies.push(cmd);
    return cmd === "copy";
  };

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
  globalThis.fetch = async (url) => {
    if (url.startsWith("/api/account")) {
      return { ok: true, status: 200, json: async () => sampleAccountPayload(true) };
    }
    if (url.startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => sampleAdminPayload({ logs: streamsMeta }) };
    }
    if (url === "/api/admin/logs/error") {
      if (pendingErrorResolve === "hold") {
        return new Promise((res) => {
          pendingErrorResolve = () =>
            res({
              ok: true,
              status: 200,
              json: async () => ({
                stream: "error",
                streams: streamsMeta,
                available: true,
                source: "file",
                label: "error.log",
                content: "stale-error-line\n",
                truncated: false,
                total_bytes: 17,
                returned_bytes: 17,
                line_count: 1,
                modified_at: 1700000000,
                message: "",
              }),
            });
        });
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          stream: "error",
          streams: streamsMeta,
          available: true,
          source: "file",
          label: "error.log",
          content: "",
          truncated: false,
          total_bytes: 0,
          returned_bytes: 0,
          line_count: 0,
          modified_at: null,
          message: "",
        }),
      };
    }
    if (url === "/api/admin/logs/audit") {
      if (nextAuditMode === "network_error") throw new Error("offline");
      return {
        ok: true,
        status: 200,
        json: async () => ({
          stream: "audit",
          streams: streamsMeta,
          available: true,
          source: "memory",
          label: "stderr (in-memory)",
          content: "audit-entry-line\n",
          truncated: false,
          total_bytes: 17,
          returned_bytes: 17,
          line_count: 1,
          modified_at: 1700000000,
          message: "Showing in-memory logs.",
        }),
      };
    }
    throw new Error(`Unexpected fetch: ${url}`);
  };

  try {
    const ctrl = createSettingsController({
      ...fx,
      redirectToLogin: () => {},
      pollIntervalMs: 0,
      adminPollIntervalMs: 30_000,
    });
    await ctrl.openSettingsDrawer("admin");
    await flush();
    assert.equal(timers.activeIntervals().length, 1);

    // 1. Open Audit stream directly: pauses background admin poll while modal covers viewport.
    const auditPill = fx.doc.getElementById("open-log-stream-audit");
    auditPill.focus();
    await fx.elSettingsBody.dispatch("click", { target: auditPill });
    await flush();
    assert.equal(ctrl.isLogViewerOpen(), true);
    assert.equal(timers.activeIntervals().length, 0);
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry-line\n");
    assert.equal(fx.elLogViewerScroll.getAttribute("aria-labelledby"), "log-stream-tab-audit");
    assert.equal(fx.doc.getElementById("log-stream-tab-audit").getAttribute("tabindex"), "0");
    assert.equal(fx.doc.getElementById("log-stream-tab-error").getAttribute("tabindex"), "-1");

    // 2. HTTP LAN clipboard fallback + double-click preserves original button label `"Copy"`.
    await fx.elLogViewerCopyBtn.dispatch("click");
    assert.equal(execCopies.length, 1);
    assert.equal(fx.elLogViewerCopyBtn.textContent, "Copied");
    await fx.elLogViewerCopyBtn.dispatch("click");
    assert.equal(fx.elLogViewerCopyBtn.textContent, "Copied");
    for (const t of timers.activeTimeouts()) t.fn();
    assert.equal(fx.elLogViewerCopyBtn.textContent, "Copy");

    // Navigator clipboard rejection surfaces error status cleanly.
    clipboardMode = "reject";
    Object.defineProperty(globalThis, "navigator", {
      value: {
        clipboard: {
          writeText: () => Promise.reject(new Error(`denied ${clipboardMode}`)),
        },
      },
      configurable: true,
    });
    await fx.elLogViewerCopyBtn.dispatch("click");
    await flush();
    assert.equal(fx.elLogViewerStatus.className, "log-viewer-status is-error");
    assert.ok(fx.elLogViewerStatus.textContent.includes("Copy failed"));

    // 3. Keyboard navigation (`ArrowLeft` / `Home` / `End` skipping disabled Access tab).
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "ArrowLeft" });
    await flush();
    assert.equal(fx.doc.activeElement, fx.doc.getElementById("log-stream-tab-error"));
    assert.equal(fx.elLogViewerContent.textContent, "No error log entries recorded yet.");
    assert.equal(fx.elLogViewerCopyBtn.disabled, true);
    assert.equal(fx.elLogViewerBottomBtn.disabled, true);

    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "End" });
    await flush();
    assert.equal(fx.doc.activeElement, fx.doc.getElementById("log-stream-tab-audit"));
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry-line\n");

    // 4. Network error clears stale controls (disables Copy/Bottom).
    await fx.elLogViewerStreamTabs.dispatch("keydown", { key: "Home" });
    await flush();
    nextAuditMode = "network_error";
    await fx.elLogViewerStreamTabs.dispatch("click", {
      target: fx.doc.getElementById("log-stream-tab-audit"),
    });
    await flush();
    assert.equal(fx.elLogViewerStatus.className, "log-viewer-status is-error");
    assert.equal(fx.elLogViewerCopyBtn.disabled, true);
    assert.equal(fx.elLogViewerBottomBtn.disabled, true);

    // 5. Out-of-order response race (`logRequestSeq`): Audit overrides slow Error fetch.
    nextAuditMode = "ok";
    pendingErrorResolve = "hold";
    const pSlowErr = fx.elLogViewerStreamTabs.dispatch("click", {
      target: fx.doc.getElementById("log-stream-tab-error"),
    });
    assert.equal(fx.elLogViewerSourceBadge.textContent, "Error Log");
    await fx.elLogViewerStreamTabs.dispatch("click", {
      target: fx.doc.getElementById("log-stream-tab-audit"),
    });
    await flush();
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry-line\n");
    pendingErrorResolve();
    pendingErrorResolve = null;
    await pSlowErr;
    assert.equal(fx.elLogViewerContent.textContent, "audit-entry-line\n");

    // 6. Backdrop click closes modal, resumes admin poll, & restores focus to Audit pill even if pill DOM was replaced.
    await fx.elLogViewerBackdrop.dispatch("click");
    assert.equal(ctrl.isLogViewerOpen(), false);
    assert.equal(timers.activeIntervals().length, 1);
    assert.equal(fx.doc.activeElement, fx.doc.getElementById("open-log-stream-audit"));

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

test("Admin Rescan Failed button renders state transitions and handles 202/409/403/401/network", async () => {
  // 1. Button enabled when failed_stations > 0, disabled when 0, shows Rescanning… on reprobe_failed lock.
  const readyHtml = renderAdminSyncHealthCard(sampleAdminPayload(), false);
  assert.ok(readyHtml.includes('id="admin-rescan-failed-btn"'));
  assert.ok(readyHtml.includes(">Rescan Failed</button>"));
  assert.ok(!readyHtml.match(/id="admin-rescan-failed-btn"[^>]*disabled/));

  const zeroFailedHtml = renderAdminSyncHealthCard(
    sampleAdminPayload({
      coverage: { ...sampleAdminPayload().coverage, failed_stations: 0 },
    }),
    false,
  );
  assert.ok(zeroFailedHtml.match(/id="admin-rescan-failed-btn"[^>]*disabled/));

  const runningHtml = renderAdminSyncHealthCard(
    sampleAdminPayload({
      pipeline_lock: {
        locked: true,
        pid: 42,
        started_at: "2026-12-18T12:00:00Z",
        phases: ["reprobe_failed"],
      },
      last_run: {
        ...sampleAdminPayload().last_run,
        trigger: "rescan_failed",
      },
    }),
    null,
  );
  assert.ok(runningHtml.includes(">Rescanning…</button>"));
  assert.ok(runningHtml.includes(">Force Sync Now</button>"));
  assert.ok(runningHtml.includes("rescan failed"));

  // 2. Interactive controller tests for POST /api/admin/rescan-failed.
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;

  const timers = installTestTimers();
  const fx = buildAdminSettingsFixture();
  let mode = "202";
  let loginRedirects = 0;
  const calls = [];
  const adminPayload = sampleAdminPayload();

  globalThis.document = fx.doc;
  globalThis.window = timers.windowStub;
  Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, method: init.method || "GET" });
    if (url.startsWith("/api/account")) {
      return { ok: true, status: 200, json: async () => sampleAccountPayload(true) };
    }
    if (url.startsWith("/api/admin/status")) {
      return { ok: true, status: 200, json: async () => adminPayload };
    }
    if (url === "/api/admin/rescan-failed") {
      if (mode === "202") {
        return {
          ok: true,
          status: 202,
          json: async () => ({
            ok: true,
            started: true,
            message: "Rescanning 4 failed channels in background.",
          }),
        };
      }
      if (mode === "409") {
        return {
          ok: false,
          status: 409,
          json: async () => ({
            ok: false,
            started: false,
            message: "No currently failed channels to rescan.",
          }),
        };
      }
      if (mode === "403") {
        return { ok: false, status: 403, json: async () => ({ error: "forbidden" }) };
      }
      if (mode === "401") {
        return { ok: false, status: 401, json: async () => ({ error: "unauthorized" }) };
      }
      throw new Error("socket reset");
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const ctrl = createSettingsController({
      ...fx,
      redirectToLogin: () => {
        loginRedirects += 1;
      },
      pollIntervalMs: 0,
      adminPollIntervalMs: 30_000,
      adminActivePollIntervalMs: 5_000,
    });
    await ctrl.openSettingsDrawer("admin");
    await flush();

    // 202 accepted updates status message and posts to /api/admin/rescan-failed.
    const btn = fx.doc.getElementById("admin-rescan-failed-btn");
    await fx.elSettingsBody.dispatch("click", { target: btn });
    await flush();
    assert.ok(calls.some((c) => c.url === "/api/admin/rescan-failed" && c.method === "POST"));
    assert.equal(fx.elSettingsStatus.className, "settings-status is-ok");
    assert.equal(
      fx.elSettingsStatus.textContent,
      "Rescanning 4 failed channels in background.",
    );

    // 409 conflict displays server message.
    mode = "409";
    await fx.elSettingsBody.dispatch("click", {
      target: fx.doc.getElementById("admin-rescan-failed-btn"),
    });
    await flush();
    assert.equal(fx.elSettingsStatus.className, "settings-status is-error");
    assert.equal(
      fx.elSettingsStatus.textContent,
      "No currently failed channels to rescan.",
    );

    // Network error shows descriptive message.
    mode = "net";
    await fx.elSettingsBody.dispatch("click", {
      target: fx.doc.getElementById("admin-rescan-failed-btn"),
    });
    await flush();
    assert.ok(
      fx.elSettingsStatus.textContent.includes(
        "Network error starting failed-channel rescan",
      ),
    );

    // 403 demotes admin cleanly.
    mode = "403";
    await fx.elSettingsBody.dispatch("click", {
      target: fx.doc.getElementById("admin-rescan-failed-btn"),
    });
    await flush();
    assert.equal(ctrl.isAdmin(), false);

    // Re-open as admin and verify 401 redirects without leaking timers.
    await ctrl.checkSettingsAvailability();
    await ctrl.openSettingsDrawer("admin");
    await flush();
    mode = "401";
    await fx.elSettingsBody.dispatch("click", {
      target: fx.doc.getElementById("admin-rescan-failed-btn"),
    });
    await flush();
    assert.equal(loginRedirects, 1);
    assert.equal(timers.activeIntervals().length, 0);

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

test("loadLogStream demotes admin on HTTP 403 and Rescan Failed disables Force Sync while pending", async () => {
  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  const fx = buildAdminSettingsFixture();
  const timers = installTestTimers();
  let resolveRescan = null;
  let logStatus = 403;

  try {
    globalThis.document = fx.doc;
    globalThis.window = timers.windowStub;
    globalThis.fetch = async (url) => {
      if (String(url).startsWith("/api/account")) {
        return { ok: true, status: 200, json: async () => sampleAccountPayload(true) };
      }
      if (String(url).startsWith("/api/admin/status")) {
        return { ok: true, status: 200, json: async () => sampleAdminPayload() };
      }
      if (url === "/api/admin/rescan-failed") {
        return new Promise((resolve) => {
          resolveRescan = resolve;
        });
      }
      if (String(url).startsWith("/api/admin/logs/")) {
        return {
          ok: logStatus === 200,
          status: logStatus,
          json: async () => ({ error: "Admin required." }),
        };
      }
      throw new Error(`Unexpected fetch ${url}`);
    };

    const ctrl = createSettingsController({
      ...fx,
      redirectToLogin: () => {},
      pollIntervalMs: 0,
      adminPollIntervalMs: 0,
    });
    await ctrl.checkSettingsAvailability();
    await ctrl.openSettingsDrawer("admin");
    await flush();

    // Deferred Rescan Failed disables both Rescan Failed and Force Sync Now.
    const rescanBtn = fx.doc.getElementById("admin-rescan-failed-btn");
    const syncBtn = fx.doc.getElementById("admin-force-sync-btn");
    const p = fx.elSettingsBody.dispatch("click", { target: rescanBtn });
    await flush();
    assert.equal(rescanBtn.disabled, true);
    assert.equal(syncBtn.disabled, true);
    resolveRescan({
      ok: true,
      status: 202,
      json: async () => ({ ok: true, started: true, message: "Started" }),
    });
    await p;
    await flush();

    // HTTP 403 on /api/admin/logs/{stream} calls onAdminDemoted() and closes modal.
    await ctrl.openLogViewerModal("error");
    await flush();
    assert.equal(ctrl.isAdmin(), false);
    assert.equal(ctrl.isLogViewerOpen(), false);
    ctrl.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});
