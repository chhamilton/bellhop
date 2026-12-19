/**
 * Integration-style Node unit tests for Bellhop's guide entry module (`app.js`).
 */
import assert from "node:assert/strict";
import test from "node:test";

import { FakeDocument, FakeElement, FakeImageElement } from "./_dom_stub.mjs";
import { initGuideApp } from "../../src/bellhop/web/static/app.js";

function flushMicrotasks() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

function buildAppHarness({
  search = "",
  fetchImpl,
  mobile = false,
  initialSidebarCollapsed = false,
  initialViewMode = "cards",
  initialLineup = "",
  tlColWidth = "255px",
} = {}) {
  const doc = new FakeDocument();
  const reg = (tag, id, attrs = {}) => {
    const el = doc.createElement(tag);
    el.id = id;
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "hidden" || k === "disabled") el[k] = v;
      else if (k === "textContent") el.textContent = v;
      else if (k === "className") el.className = v;
      else el.setAttribute(k, v);
    }
    doc.register(el);
    return el;
  };

  const workspace = reg("div", "workspace", { className: "workspace" });
  const sidebarBackdrop = reg("div", "sidebar-backdrop", {
    className: "sidebar-backdrop",
    hidden: true,
  });
  const categorySidebar = reg("aside", "category-sidebar", {
    className: "category-sidebar",
  });
  const sidebarToggleBtn = reg("button", "sidebar-toggle-btn", {
    className: "action-btn sidebar-toggle-btn",
  });
  const sidebarToggleLabel = reg("span", "sidebar-toggle-label", {
    textContent: "Categories",
  });
  sidebarToggleBtn.appendChild(sidebarToggleLabel);
  const sidebarCloseBtn = reg("button", "sidebar-close-btn", {
    className: "modal-close-btn sidebar-close-btn",
  });

  const guideMain = reg("main", "guide-main");
  const lineupTitle = reg("h1", "lineup-title");
  const lineupBadge = reg("span", "lineup-id-badge");
  const lineupSwitcherWrap = reg("div", "lineup-switcher-wrap", { hidden: true });
  const lineupSelect = reg("select", "lineup-select");
  lineupSwitcherWrap.appendChild(lineupSelect);
  const channelCounter = reg("span", "channel-counter");
  const liveClock = reg("span", "live-clock");
  const searchInput = reg("input", "search-input");
  const searchClear = reg("button", "search-clear", { hidden: true });
  const categoryList = reg("aside", "category-list");
  const cardsView = reg("div", "cards-view");
  const timelineView = reg("div", "timeline-view", { hidden: true });
  const timelineHeader = reg("div", "timeline-header");
  const timelineBody = reg("div", "timeline-body");
  const emptyState = reg("div", "empty-state", { hidden: true });
  const resetFiltersBtn = reg("button", "reset-filters-btn");
  const showMissingBtn = reg("button", "show-missing-btn", { hidden: true });
  const refreshBtn = reg("button", "refresh-btn");
  const refreshSpan = doc.createElement("span");
  refreshSpan.textContent = "Refresh";
  refreshBtn.appendChild(refreshSpan);
  const logoutBtn = reg("button", "logout-btn", { hidden: true });
  const themeBtn = reg("button", "theme-toggle-btn");

  const viewCardsBtn = doc.createElement("button");
  viewCardsBtn.setAttribute("data-view", "cards");
  const viewGridBtn = doc.createElement("button");
  viewGridBtn.setAttribute("data-view", "grid");

  // Player DOM
  const overlay = reg("div", "player-overlay", { hidden: true });
  const playerBackdrop = reg("div", "player-backdrop");
  const playerStage = reg("div", "player-stage");
  const videoEl = reg("video", "video-el");
  const unmuteBtn = reg("button", "video-unmute-btn", { hidden: true });
  const clickPlayBox = reg("div", "video-click-play", { hidden: true });
  const clickPlayBtn = reg("button", "video-click-play-btn");
  const spinner = reg("div", "video-spinner", { hidden: true });
  const statusText = reg("span", "video-status-text");
  const errorBox = reg("div", "video-error", { hidden: true });
  const errorText = reg("span", "video-error-text");
  const playerLogoWrap = reg("div", "player-logo-wrap");
  const playerChno = reg("span", "player-chno");
  const playerName = reg("span", "player-name");
  const playerQuality = reg("span", "player-quality");
  const playerLivePill = reg("span", "player-live-pill");
  const playerCategory = reg("span", "player-category");
  const playerNowTitle = reg("span", "player-now-title");
  const playerProgramBody = reg("div", "player-program-body");
  const playerUpcoming = reg("div", "player-upcoming-list");
  const closePlayerBtn = reg("button", "close-player-btn");
  const fullscreenBtn = reg("button", "fullscreen-btn");
  const prevChBtn = reg("button", "prev-ch-btn");
  const nextChBtn = reg("button", "next-ch-btn");
  const pipBtn = reg("button", "pip-btn");
  const retryStreamBtn = reg("button", "retry-stream-btn");
  const switchModeBtn = reg("button", "switch-mode-btn");
  const closeOfflineBtn = reg("button", "close-offline-btn");
  closeOfflineBtn.hidden = true;
  const modeTsBtn = reg("button", "mode-ts-btn", { "data-mode": "mpegts" });
  const modeHlsBtn = reg("button", "mode-hls-btn", { "data-mode": "hls" });

  overlay.appendChild(playerBackdrop);
  overlay.appendChild(playerStage);
  playerStage.appendChild(videoEl);
  for (const child of [
    closePlayerBtn,
    fullscreenBtn,
    prevChBtn,
    nextChBtn,
    pipBtn,
    retryStreamBtn,
    switchModeBtn,
    closeOfflineBtn,
    modeTsBtn,
    modeHlsBtn,
    unmuteBtn,
    clickPlayBox,
    clickPlayBtn,
    spinner,
    statusText,
    errorBox,
    errorText,
    playerLogoWrap,
    playerChno,
    playerName,
    playerQuality,
    playerLivePill,
    playerCategory,
    playerNowTitle,
    playerProgramBody,
    playerUpcoming,
  ]) {
    overlay.appendChild(child);
  }

  // Settings DOM
  const settingsBtn = reg("button", "settings-btn", { hidden: true });
  const settingsOverlay = reg("div", "settings-overlay", { hidden: true });
  const settingsBackdrop = reg("div", "settings-backdrop");
  const settingsCloseBtn = reg("button", "close-settings-btn");
  const settingsEmailBadge = reg("span", "settings-email-badge");
  const settingsTabs = reg("div", "settings-tabs");
  settingsTabs.innerHTML = `
    <button id="settings-tab-stream" class="settings-tab active" type="button" role="tab" aria-selected="true" data-settings-tab="stream">Stream</button>
    <button id="settings-tab-password" class="settings-tab" type="button" role="tab" aria-selected="false" data-settings-tab="password">Password</button>
    <button id="settings-tab-admin" class="settings-tab" type="button" role="tab" aria-selected="false" data-settings-tab="admin" hidden>Admin</button>
  `;
  const settingsBody = reg("div", "settings-body");
  const settingsStatus = reg("div", "settings-status");
  const settingsReloadBtn = reg("button", "settings-reload-btn");
  for (const child of [
    settingsBackdrop,
    settingsCloseBtn,
    settingsEmailBadge,
    settingsTabs,
    settingsBody,
    settingsStatus,
    settingsReloadBtn,
  ]) {
    settingsOverlay.appendChild(child);
  }

  // Admin Server Log Viewer DOM
  const logViewerOverlay = reg("div", "log-viewer-overlay", { hidden: true });
  const logViewerBackdrop = reg("div", "log-viewer-backdrop");
  const logViewerCloseBtn = reg("button", "close-log-viewer-btn");
  const logViewerStreamTabs = reg("div", "log-viewer-stream-tabs");
  logViewerStreamTabs.innerHTML = `
    <button id="log-stream-tab-error" class="seg-btn active" type="button" role="tab" aria-selected="true" aria-controls="log-viewer-scroll" tabindex="0" data-log-stream="error">Error</button>
    <button id="log-stream-tab-audit" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="audit">Audit</button>
    <button id="log-stream-tab-access" class="seg-btn" type="button" role="tab" aria-selected="false" aria-controls="log-viewer-scroll" tabindex="-1" data-log-stream="access">Access</button>
  `;
  const logViewerSourceBadge = reg("span", "log-viewer-source-badge");
  const logViewerMeta = reg("div", "log-viewer-meta");
  const logViewerBanner = reg("div", "log-viewer-banner", { hidden: true });
  const logViewerScroll = reg("div", "log-viewer-scroll");
  const logViewerContent = reg("pre", "log-viewer-content");
  const logViewerStatus = reg("div", "log-viewer-status");
  const logViewerStats = reg("div", "log-viewer-stats");
  const logViewerWrapBtn = reg("button", "log-viewer-wrap-btn");
  const logViewerBottomBtn = reg("button", "log-viewer-bottom-btn");
  const logViewerCopyBtn = reg("button", "log-viewer-copy-btn");
  const logViewerRefreshBtn = reg("button", "log-viewer-refresh-btn");
  logViewerScroll.appendChild(logViewerContent);
  for (const child of [
    logViewerBackdrop,
    logViewerCloseBtn,
    logViewerStreamTabs,
    logViewerSourceBadge,
    logViewerMeta,
    logViewerBanner,
    logViewerScroll,
    logViewerStatus,
    logViewerStats,
    logViewerWrapBtn,
    logViewerBottomBtn,
    logViewerCopyBtn,
    logViewerRefreshBtn,
  ]) {
    logViewerOverlay.appendChild(child);
  }

  // Program Details Modal DOM
  const programOverlay = reg("div", "program-overlay", { hidden: true });
  const programBackdrop = reg("div", "program-backdrop");
  const programChannelIdent = reg("div", "program-channel-ident");
  const closeProgramBtn = reg("button", "close-program-btn");
  const programTitle = reg("h2", "program-modal-title");
  const programBody = reg("div", "program-modal-body");
  for (const child of [
    programBackdrop,
    programChannelIdent,
    closeProgramBtn,
    programTitle,
    programBody,
  ]) {
    programOverlay.appendChild(child);
  }

  for (const el of [
    sidebarToggleBtn,
    lineupTitle,
    lineupBadge,
    channelCounter,
    liveClock,
    searchInput,
    searchClear,
    cardsView,
    timelineView,
    timelineHeader,
    timelineBody,
    emptyState,
    resetFiltersBtn,
    showMissingBtn,
    themeBtn,
    viewCardsBtn,
    viewGridBtn,
    settingsBtn,
  ]) {
    guideMain.appendChild(el);
  }
  categorySidebar.appendChild(sidebarCloseBtn);
  categorySidebar.appendChild(lineupSwitcherWrap);
  categorySidebar.appendChild(categoryList);
  categorySidebar.appendChild(refreshBtn);
  categorySidebar.appendChild(logoutBtn);
  workspace.appendChild(sidebarBackdrop);
  workspace.appendChild(categorySidebar);
  workspace.appendChild(guideMain);
  timelineView.appendChild(timelineHeader);
  timelineView.appendChild(timelineBody);
  doc.body.appendChild(workspace);
  doc.body.appendChild(overlay);
  doc.body.appendChild(programOverlay);
  doc.body.appendChild(settingsOverlay);
  doc.body.appendChild(logViewerOverlay);

  const windowListeners = new Map();
  const intervals = new Map();
  let nextTimerId = 1;
  const beacons = [];
  const locationsReplaced = [];
  const historyCalls = [];
  let themeBound = null;
  let savedLineup = initialLineup;
  let savedSidebarCollapsed = initialSidebarCollapsed;
  let savedViewMode = initialViewMode;
  let isMobile = mobile;
  let currentTlColWidth = tlColWidth;
  const themeListeners = new Set();
  const mediaListeners = new Set();
  const mobileMql = {
    media: "(max-width: 900px)",
    get matches() {
      return isMobile;
    },
    addEventListener(type, fn) {
      if (type === "change") mediaListeners.add(fn);
    },
    removeEventListener(type, fn) {
      if (type === "change") mediaListeners.delete(fn);
    },
  };

  const win = {
    location: {
      origin: "http://127.0.0.1:8080",
      pathname: "/",
      search,
      hash: "",
      replace(url) {
        locationsReplaced.push(url);
      },
    },
    history: {
      state: null,
      replaceState(s, _t, url) {
        this.state = s ?? null;
        const [p, rawSearch = ""] = String(url).split("?");
        win.location.pathname = p || "/";
        win.location.search = rawSearch ? `?${rawSearch}` : "";
        historyCalls.push(["replace", url]);
      },
      pushState(s, _t, url) {
        this.state = s ?? null;
        const [p, rawSearch = ""] = String(url).split("?");
        win.location.pathname = p || "/";
        win.location.search = rawSearch ? `?${rawSearch}` : "";
        historyCalls.push(["push", url]);
      },
    },
    matchMedia(query) {
      if (query === "(max-width: 900px)") return mobileMql;
      return {
        media: query,
        matches: false,
        addEventListener() {},
        removeEventListener() {},
      };
    },
    BellhopUpdateCheckIntervalMs: 60000,
    BellhopSettings: {
      bindThemeToggle(btn) {
        themeBound = btn;
      },
      subscribe(fn) {
        themeListeners.add(fn);
        return () => themeListeners.delete(fn);
      },
      getLineup() {
        return savedLineup;
      },
      setLineup(key) {
        savedLineup = key;
        return key;
      },
      getSidebarCollapsed() {
        return savedSidebarCollapsed;
      },
      setSidebarCollapsed(collapsed) {
        savedSidebarCollapsed = Boolean(collapsed);
        return savedSidebarCollapsed;
      },
      getViewMode() {
        return savedViewMode;
      },
      setViewMode(viewMode) {
        savedViewMode =
          viewMode === "grid" || viewMode === "timeline" ? "grid" : "cards";
        return savedViewMode;
      },
    },
    getComputedStyle: () => ({
      getPropertyValue: () => currentTlColWidth,
    }),
    setInterval(fn, ms) {
      const id = nextTimerId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!windowListeners.has(type)) return;
      windowListeners.set(
        type,
        windowListeners.get(type).filter((f) => f !== fn),
      );
    },
    async dispatch(type, ev = {}) {
      const event = {
        preventDefault() {
          this.defaultPrevented = true;
        },
        defaultPrevented: false,
        ...ev,
      };
      for (const fn of [...(windowListeners.get(type) || [])]) {
        await fn(event);
      }
      return event;
    },
  };

  return {
    doc,
    win,
    intervals,
    beacons,
    locationsReplaced,
    historyCalls,
    getThemeBound: () => themeBound,
    triggerTheme: (theme) => {
      doc.documentElement.dataset.theme = theme;
      for (const fn of themeListeners) {
        fn(
          {
            version: 1,
            ui: {
              theme,
              lineup: savedLineup,
              sidebarCollapsed: savedSidebarCollapsed,
              viewMode: savedViewMode,
            },
          },
          "local",
        );
      }
    },
    triggerStorageSettings: (uiPatch = {}) => {
      if ("theme" in uiPatch) {
        doc.documentElement.dataset.theme = uiPatch.theme;
      }
      if ("lineup" in uiPatch) {
        savedLineup = String(uiPatch.lineup || "");
      }
      if ("sidebarCollapsed" in uiPatch) {
        savedSidebarCollapsed = Boolean(uiPatch.sidebarCollapsed);
      }
      if ("viewMode" in uiPatch) {
        savedViewMode =
          uiPatch.viewMode === "grid" || uiPatch.viewMode === "timeline"
            ? "grid"
            : "cards";
      }
      for (const fn of themeListeners) {
        fn(
          {
            version: 1,
            ui: {
              theme: doc.documentElement.dataset.theme || "dark",
              lineup: savedLineup,
              sidebarCollapsed: savedSidebarCollapsed,
              viewMode: savedViewMode,
            },
          },
          "storage",
        );
      }
    },
    setMobile: (nextMobile) => {
      isMobile = Boolean(nextMobile);
      for (const fn of [...mediaListeners]) {
        fn({ matches: isMobile });
      }
    },
    setTlColWidth: (nextWidth) => {
      currentTlColWidth = String(nextWidth);
    },
    els: {
      workspace,
      categorySidebar,
      sidebarBackdrop,
      sidebarToggleBtn,
      sidebarToggleLabel,
      sidebarCloseBtn,
      guideMain,
      lineupTitle,
      lineupBadge,
      lineupSwitcherWrap,
      lineupSelect,
      channelCounter,
      liveClock,
      searchInput,
      searchClear,
      categoryList,
      cardsView,
      timelineView,
      timelineHeader,
      timelineBody,
      emptyState,
      resetFiltersBtn,
      showMissingBtn,
      refreshBtn,
      refreshSpan,
      logoutBtn,
      themeBtn,
      viewCardsBtn,
      viewGridBtn,
      overlay,
      videoEl,
      playerNowTitle,
      playerProgramBody,
      playerUpcoming,
      programOverlay,
      programBackdrop,
      programChannelIdent,
      closeProgramBtn,
      programTitle,
      programBody,
      modeTsBtn,
      modeHlsBtn,
      settingsOverlay,
      settingsCloseBtn,
    },
    async runWithGlobals(fn) {
      const prevDoc = globalThis.document;
      const prevWin = globalThis.window;
      const prevFetch = globalThis.fetch;
      const prevNav = globalThis.navigator;
      const prevHtmlEl = globalThis.HTMLElement;
      const prevImg = globalThis.HTMLImageElement;
      const prevMpegts = globalThis.mpegts;
      const prevHls = globalThis.Hls;
      globalThis.document = doc;
      globalThis.window = win;
      globalThis.fetch = fetchImpl;
      Object.defineProperty(globalThis, "navigator", {
        value: {
          sendBeacon(url) {
            beacons.push(url);
            return true;
          },
        },
        configurable: true,
      });
      globalThis.HTMLElement = FakeElement;
      globalThis.HTMLImageElement = FakeImageElement;
      globalThis.mpegts = { isSupported: () => false };
      globalThis.Hls = { isSupported: () => false };
      try {
        return await fn();
      } finally {
        globalThis.document = prevDoc;
        globalThis.window = prevWin;
        globalThis.fetch = prevFetch;
        if (prevNav !== undefined) {
          Object.defineProperty(globalThis, "navigator", {
            value: prevNav,
            configurable: true,
          });
        }
        globalThis.HTMLImageElement = prevImg;
        globalThis.HTMLElement = prevHtmlEl;
        globalThis.mpegts = prevMpegts;
        globalThis.Hls = prevHls;
      }
    },
  };
}

function sampleLineupPayload(nowSec, { refreshing = false, updatedAt = 100 } = {}) {
  return {
    lineup: {
      provider: "Bell Fibe",
      market: "Montreal",
      lineup_id: "CAN-BELLFIBE-MTL-X",
      timezone: "UTC",
      lineup_updated_at: updatedAt,
    },
    epg_status: {
      refreshing,
    },
    categories: [
      { category_id: "1", category_name: "News" },
      { category_id: "2", category_name: "Sports" },
    ],
    channels: [
      {
        chno: 1101,
        sd_chno: 101,
        name: "ICI RDI",
        callsign: "RDI",
        category_id: "1",
        category_name: "News",
        logo: "https://example.com/rdi.png",
        quality_tier: "hd",
        epg_id: "rdi.ca",
        stream_url: "/api/stream/1101.ts",
        hls_url: "/api/hls/1101/index.m3u8",
        now_playing: {
          title: "Le Journal",
          start_timestamp: nowSec - 600,
          stop_timestamp: nowSec + 1200,
          progress_pct: 33.3,
        },
        up_next: null,
        schedule: [
          {
            title: "Le Journal",
            start_timestamp: nowSec - 600,
            stop_timestamp: nowSec + 1200,
          },
        ],
      },
      {
        chno: 1108,
        sd_chno: 108,
        name: "RDS",
        callsign: "RDS",
        category_id: "2",
        category_name: "Sports",
        logo: "https://example.com/rds.png",
        quality_tier: "fhd",
        epg_id: "rds.ca",
        stream_url: "/api/stream/1108.ts",
        hls_url: "/api/hls/1108/index.m3u8",
        now_playing: {
          title: "Hockey",
          start_timestamp: nowSec - 600,
          stop_timestamp: nowSec + 1200,
          progress_pct: 33.3,
        },
        up_next: {
          title: "Sports 30",
          start_timestamp: nowSec + 1200,
          stop_timestamp: nowSec + 3000,
        },
        schedule: [
          {
            title: "Hockey",
            start_timestamp: nowSec - 600,
            stop_timestamp: nowSec + 1200,
          },
          {
            title: "Sports 30",
            start_timestamp: nowSec + 1200,
            stop_timestamp: nowSec + 3000,
          },
        ],
      },
      {
        chno: 1120,
        sd_chno: 120,
        name: "No Guide TV",
        callsign: "NGTV",
        category_id: "2",
        category_name: "Sports",
        logo: "",
        quality_tier: "sd",
        epg_id: "",
        stream_url: "/api/stream/1120.ts",
        hls_url: "/api/hls/1120/index.m3u8",
        now_playing: null,
        up_next: null,
        schedule: [],
      },
    ],
  };
}

test("app.js initializes state from URL, supports filtering, timeline nav, shortcuts, ticks, and logout", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const fetchCalls = [];
  let epgPollCount = 0;

  const harness = buildAppHarness({
    search: "?cat=2&q=rds&view=grid&offset=3600&mode=hls&ch=1108",
    fetchImpl: async (url, init = {}) => {
      fetchCalls.push(`${init.method || "GET"} ${url}`);
      if (url === "/api/auth/status") {
        return {
          ok: true,
          status: 200,
          json: async () => ({ auth_required: true, authenticated: true }),
        };
      }
      if (url === "/api/lineup") {
        return {
          ok: true,
          status: 200,
          json: async () => sampleLineupPayload(nowSec, { refreshing: true, updatedAt: 100 }),
        };
      }
      if (url === "/api/health") {
        epgPollCount += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            lineup_updated_at: epgPollCount >= 2 ? 200 : 100,
            epg_status: { refreshing: epgPollCount < 2 },
          }),
        };
      }
      if (url === "/api/epg/refresh") {
        return { ok: true, status: 200, json: async () => ({ ok: true }) };
      }
      if (url.startsWith("/api/auth/logout")) {
        return { ok: true, status: 200, json: async () => ({ ok: true }) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      assert.equal(harness.getThemeBound(), harness.els.themeBtn);
      assert.equal(harness.els.logoutBtn.hidden, false);
      assert.equal(harness.els.lineupTitle.textContent, "Bell Fibe — Montreal");
      assert.equal(harness.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
      // Deep-link ch=1108 auto-opened the player overlay!
      assert.equal(harness.els.overlay.hidden, false);

      // Modal keyboard shortcuts while player overlay is open: Tab, f, ArrowDown, ArrowUp, Escape.
      await harness.win.dispatch("keydown", { key: "Tab", target: harness.els.overlay });
      await harness.win.dispatch("keydown", { key: "f", target: harness.els.overlay });
      await harness.win.dispatch("keydown", { key: "ArrowDown", target: harness.els.overlay });
      await harness.win.dispatch("keydown", { key: "ArrowUp", target: harness.els.overlay });
      const escEv = await harness.win.dispatch("keydown", { key: "Escape", target: harness.els.overlay });
      assert.equal(escEv.defaultPrevented, true);
      assert.equal(harness.els.overlay.hidden, true);

      // Trigger broken image fallback on document capture 'error' listener.
      const brokenImg = harness.doc.createElement("img");
      brokenImg.dataset.logoFallback = "RD";
      harness.els.cardsView.appendChild(brokenImg);
      await harness.doc.dispatch("error", { target: brokenImg }, true);
      assert.equal(harness.els.cardsView.children[0].className, "logo-fallback");
      assert.equal(harness.els.cardsView.children[0].textContent, "RD");

      // Settings overlay Escape & Tab traps when settingsOverlay is visible.
      harness.els.settingsOverlay.hidden = false;
      await harness.win.dispatch("keydown", { key: "Tab", target: harness.els.settingsOverlay });
      await harness.win.dispatch("keydown", { key: "Escape", target: harness.els.settingsOverlay });
      assert.equal(harness.els.settingsOverlay.hidden, true);

      // Timeline shift buttons (-3600, 0, +3600) & timeline keyboard navigation.
      harness.els.timelineView.scrollLeft = 90;
      const nowBtn = harness.els.timelineHeader.querySelector('[data-tl-shift="0"]');
      await harness.els.timelineHeader.dispatch("click", { target: nowBtn });
      assert.equal(harness.els.timelineView.scrollLeft, 0);

      const shiftPlus = harness.els.timelineHeader.querySelector('[data-tl-shift="3600"]');
      await harness.els.timelineHeader.dispatch("click", { target: shiftPlus });

      // Reset filters and switch to Cards view.
      await harness.els.resetFiltersBtn.dispatch("click");
      assert.equal(harness.els.searchInput.value, "");

      // Switch to grid and exercise ArrowRight/ArrowLeft/ArrowUp/ArrowDown on timeline rows.
      await harness.els.viewGridBtn.dispatch("click");
      const resetNowBtn = harness.els.timelineHeader.querySelector('[data-tl-shift="0"]');
      await harness.els.timelineHeader.dispatch("click", { target: resetNowBtn });
      const firstCell = harness.els.timelineBody.querySelector(".tl-ch-cell");
      firstCell.focus();
      await harness.els.timelineBody.dispatch("keydown", { key: "ArrowRight", target: firstCell });
      assert.notEqual(harness.doc.activeElement, firstCell);
      assert.ok(harness.doc.activeElement.classList.contains("tl-prog"));
      await harness.els.timelineBody.dispatch("keydown", { key: "ArrowLeft", target: harness.doc.activeElement });
      assert.equal(harness.doc.activeElement, firstCell);
      await harness.els.timelineBody.dispatch("keydown", { key: "ArrowDown", target: firstCell });
      await harness.els.timelineBody.dispatch("keydown", { key: "ArrowUp", target: harness.doc.activeElement });

      // Switch to cards, search, clear, toggle hideEmpty, click category, open via card Enter.
      await harness.els.viewCardsBtn.dispatch("click");
      await harness.win.dispatch("keydown", { key: "/", target: harness.doc.body });
      assert.equal(harness.doc.activeElement, harness.els.searchInput);

      harness.els.searchInput.value = "RDI";
      await harness.els.searchInput.dispatch("input");
      assert.equal(harness.els.searchClear.hidden, false);
      await harness.els.searchClear.dispatch("click");
      assert.equal(harness.els.searchClear.hidden, true);
      // With no missing_channels in this payload, Show Missing stays hidden.
      assert.equal(harness.els.showMissingBtn.hidden, true);

      const catBtn = harness.els.categoryList.querySelector('[data-cat="1"]');
      await harness.els.categoryList.dispatch("click", { target: catBtn });
      const cardEl = harness.els.cardsView.querySelector(".channel-card");
      await harness.els.cardsView.dispatch("keydown", { key: "Enter", target: cardEl });
      assert.equal(harness.els.overlay.hidden, false);

      // pagehide while player open fires tuner release beacon.
      await harness.win.dispatch("pagehide");
      assert.ok(harness.beacons.some((u) => u.startsWith("/api/tuner/release?client=")));

      // popstate without ?ch closes overlay, with ?ch re-opens it.
      harness.win.history.replaceState(null, "", "/?view=cards");
      await harness.win.dispatch("popstate");
      assert.equal(harness.els.overlay.hidden, true);
      harness.win.history.replaceState(null, "", "/?ch=1101");
      await harness.win.dispatch("popstate");
      assert.equal(harness.els.overlay.hidden, false);

      // Exercise registered intervals: 30s tick + EPG health poll + visibilitychange.
      for (const { fn } of [...harness.intervals.values()]) {
        await fn();
      }
      for (const { fn } of [...harness.intervals.values()]) {
        await fn();
      }
      await flushMicrotasks();
      assert.ok(fetchCalls.some((c) => c === "GET /api/health"));

      await harness.doc.dispatch("visibilitychange");
      await flushMicrotasks();

      // Refresh button triggers POST /api/epg/refresh + reload lineup.
      await harness.els.refreshBtn.dispatch("click");
      await flushMicrotasks();
      assert.ok(fetchCalls.includes("POST /api/epg/refresh"));

      // Logout triggers POST /api/auth/logout and redirects to /login.
      await harness.els.logoutBtn.dispatch("click");
      assert.ok(fetchCalls.some((c) => c.startsWith("POST /api/auth/logout")));
      assert.ok(harness.locationsReplaced.includes("/login"));
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js redirects to /login on 401 lineup responses and unauthenticated auth status", async () => {
  const harness = buildAppHarness({
    search: "?q=live",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return {
          ok: true,
          status: 200,
          json: async () => ({ auth_required: true, authenticated: false }),
        };
      }
      if (url === "/api/lineup") {
        return { ok: false, status: 401, json: async () => ({}) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.ok(
        harness.locationsReplaced.some((u) => u.startsWith("/login?next=")),
      );
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js switches lineups via sidebar dropdown, resets group to distinct, persists in settings, and displays subchannels", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const fetchedUrls = [];
  const harness = buildAppHarness({
    fetchImpl: async (url) => {
      fetchedUrls.push(url);
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: true, authenticated: true }) };
      }
      if (url === "/api/account") {
        return { ok: false, status: 404, json: async () => ({}) };
      }
      if (url.startsWith("/api/lineup")) {
        const isDtv = url.includes("lineup=directv_vt");
        return {
          ok: true,
          status: 200,
          json: async () => ({
            server_timestamp: nowSec,
            active_lineup: isDtv ? "directv_vt" : "bell_fibe",
            available_lineups: [
              { key: "bell_fibe", label: "Bell Fibe MTL", lineup_id: "CAN-0000001-X", provider: "Bell Fibe", market: "Montreal", channel_count: 2, is_default: true },
              { key: "directv_vt", label: "DirecTV Metro", lineup_id: "USA-DITV500-X", provider: "DIRECTV", market: "Metro", channel_count: 2, is_default: false },
            ],
            lineup: isDtv
              ? { lineup_id: "USA-DITV500-X", provider: "DIRECTV", market: "Metro", timezone: "America/New_York", lineup_updated_at: 200, total_channels: 2, category_channels: 2, filtered_channels: 2 }
              : { lineup_id: "CAN-0000001-X", provider: "Bell Fibe", market: "Montreal", timezone: "America/Toronto", lineup_updated_at: 100, total_channels: 2, category_channels: 2, filtered_channels: 2 },
            epg_status: { refreshing: false },
            categories: [
              { category_id: "1", category_name: "Broadcast", channel_count: 1 },
              { category_id: "2", category_name: "Sports", channel_count: 1 },
            ],
            channels: isDtv
              ? [
                  {
                    channel_id: "123",
                    chno: 1020601,
                    channel_number: "206-1",
                    sd_chno: null,
                    name: "ESPN Sub",
                    callsign: "ESPN-1",
                    logo: "",
                    category_id: "1",
                    category_name: "Broadcast",
                    language: "en",
                    quality_tier: "hd",
                    epg_channel_id: "sd.123",
                    stream_id: 901,
                    stream_url: "/api/stream/123.ts",
                    hls_url: "/api/hls/123/index.m3u8",
                    now_playing: null,
                    up_next: null,
                    schedule: [],
                  },
                  {
                    channel_id: "32645",
                    chno: 206,
                    channel_number: "206",
                    sd_chno: null,
                    name: "ESPN",
                    callsign: "ESPNHD",
                    logo: "",
                    category_id: "2",
                    category_name: "Sports",
                    language: "en",
                    quality_tier: "hd",
                    epg_channel_id: "sd.32645",
                    stream_id: 902,
                    stream_url: "/api/stream/32645.ts",
                    hls_url: "/api/hls/32645/index.m3u8",
                    now_playing: null,
                    up_next: null,
                    schedule: [],
                  },
                ]
              : [
                  {
                    channel_id: "id-icirdi.ca",
                    chno: 1101,
                    channel_number: "1101",
                    sd_chno: 101,
                    name: "ICI",
                    callsign: "CBFT",
                    logo: "",
                    category_id: "1",
                    category_name: "Broadcast",
                    language: "fr",
                    quality_tier: "hd",
                    epg_channel_id: "ICIRDI.ca",
                    stream_id: 101,
                    stream_url: "/api/stream/id-icirdi.ca.ts",
                    hls_url: "/api/hls/id-icirdi.ca/index.m3u8",
                    now_playing: null,
                    up_next: null,
                    schedule: [],
                  },
                  {
                    channel_id: "58592",
                    chno: 1108,
                    channel_number: "1108",
                    sd_chno: 108,
                    name: "RDS",
                    callsign: "RDS",
                    logo: "",
                    category_id: "2",
                    category_name: "Sports",
                    language: "fr",
                    quality_tier: "hd",
                    epg_channel_id: "sd.58592",
                    stream_id: 108,
                    stream_url: "/api/stream/58592.ts",
                    hls_url: "/api/hls/58592/index.m3u8",
                    now_playing: null,
                    up_next: null,
                    schedule: [],
                  },
                ],
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(harness.els.lineupSwitcherWrap.hidden, false);
      assert.equal(harness.els.lineupSelect.value, "bell_fibe");
      assert.equal(harness.els.lineupBadge.textContent, "CAN-0000001-X");

      // Select group "2" (Sports) before switching lineups.
      const cat2Btn = harness.els.categoryList.querySelector('[data-cat="2"]');
      await harness.els.categoryList.dispatch("click", { target: cat2Btn });
      assert.ok(harness.win.location.search.includes("cat=2"));
      assert.equal(
        harness.els.cardsView.querySelectorAll(".channel-card").length,
        1,
      );

      harness.els.lineupSelect.value = "directv_vt";
      await harness.els.lineupSelect.dispatch("change");
      await flushMicrotasks();
      await flushMicrotasks();

      assert.equal(harness.win.BellhopSettings.getLineup(), "directv_vt");
      assert.ok(fetchedUrls.includes("/api/lineup?lineup=directv_vt"));
      assert.equal(harness.els.lineupBadge.textContent, "USA-DITV500-X");
      // Switching lineup resets selected group back to "all" (and clears ?cat=),
      // while preserving ?lineup=<key> across subsequent filter changes.
      assert.ok(!harness.win.location.search.includes("cat="));
      assert.ok(harness.win.location.search.includes("lineup=directv_vt"));
      const dtvBadges = harness.els.cardsView
        .querySelectorAll(".chno-pill")
        .map((el) => el.textContent);
      assert.deepEqual(dtvBadges, ["206-1", "206"]);

      const dtvCat2 = harness.els.categoryList.querySelector('[data-cat="2"]');
      await harness.els.categoryList.dispatch("click", { target: dtvCat2 });
      assert.ok(harness.win.location.search.includes("lineup=directv_vt"));
      assert.ok(harness.win.location.search.includes("cat=2"));

      // Explicit ?lineup=bell_fibe in popstate switches displayed lineup WITHOUT overwriting localStorage.
      harness.win.location.search = "?lineup=bell_fibe";
      await harness.win.dispatch("popstate");
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(harness.win.BellhopSettings.getLineup(), "directv_vt");
      assert.equal(harness.els.lineupBadge.textContent, "CAN-0000001-X");
      const distinctBtn = harness.els.categoryList.querySelector(
        '[data-cat="distinct"]',
      );
      assert.ok(distinctBtn.classList.contains("active"));
      const badges = harness.els.cardsView
        .querySelectorAll(".chno-pill")
        .map((el) => el.textContent);
      assert.deepEqual(badges, ["1101", "1108"]);

      // Browser popstate back to bare `/` resolves saved localStorage lineup ("directv_vt").
      harness.win.location.search = "";
      await harness.win.dispatch("popstate");
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(harness.win.BellhopSettings.getLineup(), "directv_vt");
      assert.equal(harness.els.lineupBadge.textContent, "USA-DITV500-X");
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js preserves subchannel ?ch=206.1 deep links and HD simulcast selection on reload", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const fetchedUrls = [];
  let epgVersion = 1;
  const harness = buildAppHarness({
    search: "?lineup=ota_east&ch=206.1",
    fetchImpl: async (url) => {
      fetchedUrls.push(String(url));
      if (String(url).startsWith("/api/auth/status")) {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (String(url).startsWith("/api/account")) {
        return { ok: false, status: 404, json: async () => ({}) };
      }
      if (String(url).startsWith("/api/epg/")) {
        return { ok: true, status: 200, json: async () => ({ programs: [] }) };
      }
      if (String(url).startsWith("/api/lineup")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            server_timestamp: nowSec,
            active_lineup: "ota_east",
            available_lineups: [
              { key: "cable_a", label: "Cable A", lineup_id: "CAN-0000001-X", provider: "Cable", market: "Montreal", channel_count: 1, is_default: true },
              { key: "ota_east", label: "OTA East", lineup_id: "USA-OTA-10001", provider: "OTA", market: "Metro", channel_count: 3, is_default: false },
            ],
            lineup: { lineup_id: "USA-OTA-10001", provider: "OTA", market: "Metro", timezone: "America/New_York", lineup_updated_at: 100 + epgVersion, total_channels: 3, category_channels: 3, filtered_channels: 3 },
            epg_status: { refreshing: false },
            categories: [{ category_id: "1", category_name: "Broadcast", channel_count: 3 }],
            channels: [
              {
                channel_id: "200",
                chno: 200,
                channel_number: "200",
                sd_chno: 200,
                name: "NET SD",
                callsign: "NET",
                logo: "",
                category_id: "1",
                category_name: "Broadcast",
                language: "en",
                quality_tier: "sd",
                epg_channel_id: "sd.200",
                stream_id: 200,
                stream_url: "/api/stream/200.ts",
                hls_url: "/api/hls/200/index.m3u8",
                now_playing: null,
                up_next: null,
                schedule: [],
              },
              {
                channel_id: "200",
                chno: 1200,
                channel_number: "1200",
                sd_chno: 200,
                name: "NET HD",
                callsign: "NETHD",
                logo: "",
                category_id: "1",
                category_name: "Broadcast",
                language: "en",
                quality_tier: "hd",
                epg_channel_id: "sd.200",
                stream_id: 1200,
                stream_url: "/api/stream/200.ts",
                hls_url: "/api/hls/200/index.m3u8",
                now_playing: null,
                up_next: null,
                schedule: [],
              },
              {
                channel_id: "123",
                chno: 1020601,
                channel_number: "206.1",
                sd_chno: null,
                name: "SUB HD",
                callsign: "SUB",
                logo: "",
                category_id: "1",
                category_name: "Broadcast",
                language: "en",
                quality_tier: "hd",
                epg_channel_id: "sd.123",
                stream_id: 901,
                stream_url: "/api/stream/123.ts",
                hls_url: "/api/hls/123/index.m3u8",
                now_playing: null,
                up_next: null,
                schedule: [],
              },
            ],
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      // ?ch=206.1 opened overlay for 1020601 and passed ?lineup=ota_east to /api/epg/123
      assert.equal(harness.els.overlay.hidden, false);
      assert.equal(harness.doc.getElementById("player-chno").textContent, "206.1");
      assert.ok(fetchedUrls.includes("/api/epg/123?lineup=ota_east"));

      // Clicking HD simulcast 1200 under `both` mode updates URL to ?lineup=ota_east&ch=1200
      const hdCard = harness.els.cardsView.querySelector('.channel-card[data-chno="1200"]');
      assert.ok(hdCard !== null);
      await harness.els.cardsView.dispatch("click", { target: hdCard });
      assert.ok(harness.win.location.search.includes("ch=1200"));

      // Reloading lineup preserves HD chno=1200 instead of falling back to SD chno=200
      epgVersion += 1;
      await harness.els.refreshBtn.dispatch("click");
      await flushMicrotasks();
      await flushMicrotasks();
      await harness.els.modeHlsBtn.dispatch("click");
      assert.ok(harness.win.location.search.includes("ch=1200"));
      assert.ok(harness.win.location.search.includes("mode=hls"));
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js defaults guide clock, cards, and timeline to browser timezone instead of server lineup timezone", async () => {
  const origResolvedOptions = Intl.DateTimeFormat.prototype.resolvedOptions;
  const runCase = async ({ browserTz, lineupTz, expectedRange, expectedActiveTz }) => {
    Intl.DateTimeFormat.prototype.resolvedOptions = function () {
      return { ...origResolvedOptions.call(this), timeZone: browserTz };
    };
    const harness = buildAppHarness({
      fetchImpl: async (url) => {
        if (url === "/api/auth/status") {
          return { ok: true, status: 200, json: async () => ({ auth_required: true, authenticated: true }) };
        }
        if (url === "/api/account") {
          return { ok: false, status: 404, json: async () => ({}) };
        }
        if (String(url).startsWith("/api/lineup")) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              server_timestamp: Math.floor(Date.now() / 1000),
              active_lineup: "default",
              available_lineups: [],
              lineup: {
                lineup_id: "CAN-BELLFIBE-MTL-X",
                provider: "Bell Fibe",
                market: "Metro",
                timezone: lineupTz,
                lineup_updated_at: 100,
                total_channels: 1,
                category_channels: 1,
                filtered_channels: 1,
              },
              epg_status: { refreshing: false },
              categories: [{ category_id: "1", category_name: "News", channel_count: 1 }],
              channels: [
                {
                  channel_id: "100",
                  chno: 1100,
                  channel_number: "1100",
                  sd_chno: 100,
                  name: "News One",
                  callsign: "NEWS",
                  logo: "",
                  category_id: "1",
                  category_name: "News",
                  language: "en",
                  quality_tier: "hd",
                  epg_channel_id: "news.ca",
                  stream_id: 100,
                  stream_url: "/api/stream/100.ts",
                  hls_url: "/api/hls/100/index.m3u8",
                  now_playing: {
                    title: "Midday Update",
                    start_timestamp: 1704110400,
                    stop_timestamp: 1704114000,
                    progress_pct: 50,
                  },
                  up_next: null,
                  schedule: [],
                },
              ],
            }),
          };
        }
        return { ok: false, status: 404, json: async () => ({}) };
      },
    });

    await harness.runWithGlobals(async () => {
      const appHandle = initGuideApp();
      try {
        await flushMicrotasks();
        await flushMicrotasks();
        assert.equal(harness.els.liveClock.title, expectedActiveTz);
        assert.ok(harness.els.cardsView.innerHTML.includes(expectedRange));
        assert.ok(!harness.els.cardsView.innerHTML.includes("12:00–13:00"));

        // Verify timeline ruler renders in expectedActiveTz as well.
        await harness.els.viewGridBtn.dispatch("click");
        const slotTs = Math.floor(Math.floor(Date.now() / 1000) / 1800) * 1800;
        const expectedTick = new Intl.DateTimeFormat("en-CA", {
          hour: "2-digit",
          minute: "2-digit",
          hour12: false,
          timeZone: expectedActiveTz,
        }).format(new Date(slotTs * 1000));
        assert.ok(
          harness.els.timelineHeader.innerHTML.includes(`<div class="tl-tick">${expectedTick}</div>`),
        );
      } finally {
        appHandle.destroy();
      }
    });
  };

  try {
    // 1. Browser reports America/Los_Angeles while server lineup reports UTC -> uses 04:00–05:00 PST
    await runCase({
      browserTz: "America/Los_Angeles",
      lineupTz: "UTC",
      expectedRange: "04:00–05:00",
      expectedActiveTz: "America/Los_Angeles",
    });

    // 2. Browser reports empty timezone -> falls back to lineup.timezone (America/New_York -> 07:00–08:00 EST)
    await runCase({
      browserTz: "",
      lineupTz: "America/New_York",
      expectedRange: "07:00–08:00",
      expectedActiveTz: "America/New_York",
    });
  } finally {
    Intl.DateTimeFormat.prototype.resolvedOptions = origResolvedOptions;
  }
});

test("app.js swaps rendered channel logo variants live when theme changes", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const sample = sampleLineupPayload(nowSec);
  sample.channels[0].logo = "/logos/dark000000000001.png";
  sample.channels[0].logo_light = "/logos/light00000000002.png";
  const harness = buildAppHarness({
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return {
          ok: true,
          status: 200,
          json: async () => ({ auth_required: true, authenticated: true }),
        };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => sample };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      const imgs = harness.els.cardsView.querySelectorAll("img[data-logo-dark]");
      assert.ok(imgs.length >= 1);
      assert.equal(imgs[0].src, "/logos/dark000000000001.png");

      harness.triggerTheme("light");
      assert.equal(imgs[0].src, "/logos/light00000000002.png");

      harness.triggerTheme("dark");
      assert.equal(imgs[0].src, "/logos/dark000000000001.png");
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js toggles collapsible desktop sidebar and persists state via BellhopSettings", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const harness = buildAppHarness({
    initialSidebarCollapsed: true,
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => sampleLineupPayload(nowSec) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(harness.els.workspace.classList.contains("is-sidebar-collapsed"), true);
      assert.equal(harness.els.sidebarToggleBtn.getAttribute("aria-expanded"), "false");
      assert.equal(harness.els.categorySidebar.getAttribute("aria-hidden"), "true");

      await harness.els.sidebarToggleBtn.dispatch("click");
      assert.equal(harness.win.BellhopSettings.getSidebarCollapsed(), false);
      assert.equal(harness.els.workspace.classList.contains("is-sidebar-collapsed"), false);
      assert.equal(harness.els.sidebarToggleBtn.getAttribute("aria-expanded"), "true");
      assert.equal(harness.els.categorySidebar.getAttribute("aria-hidden"), null);

      await harness.els.sidebarToggleBtn.dispatch("click");
      assert.equal(harness.win.BellhopSettings.getSidebarCollapsed(), true);
      assert.equal(harness.els.workspace.classList.contains("is-sidebar-collapsed"), true);
      assert.equal(harness.els.sidebarToggleBtn.getAttribute("aria-expanded"), "false");
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js manages mobile overlay drawer, Escape/backdrop close, category auto-close, and lineup switch", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const harness = buildAppHarness({
    mobile: true,
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        const isDtv = String(url).includes("lineup=directv_vt");
        const base = sampleLineupPayload(nowSec);
        base.active_lineup = isDtv ? "directv_vt" : "bell_fibe";
        base.available_lineups = [
          { key: "bell_fibe", label: "Bell Fibe", lineup_id: "CAN-X", provider: "Bell", market: "MTL", channel_count: 3, is_default: true },
          { key: "directv_vt", label: "DirecTV", lineup_id: "USA-X", provider: "DIRECTV", market: "Metro", channel_count: 3, is_default: false },
        ];
        return { ok: true, status: 200, json: async () => base };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      // Mobile starts collapsed even if desktop isn't, backdrop hidden.
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), false);
      assert.equal(harness.els.workspace.classList.contains("is-sidebar-collapsed"), false);
      assert.equal(harness.els.sidebarBackdrop.hidden, true);
      assert.equal(harness.els.sidebarToggleBtn.getAttribute("aria-expanded"), "false");

      // Open drawer via toggle button.
      harness.els.sidebarToggleBtn.focus();
      await harness.els.sidebarToggleBtn.dispatch("click");
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), true);
      assert.equal(harness.els.sidebarBackdrop.hidden, false);
      assert.equal(harness.els.categorySidebar.getAttribute("role"), "dialog");
      assert.equal(harness.els.categorySidebar.getAttribute("aria-modal"), "true");
      assert.equal(harness.doc.activeElement, harness.els.sidebarCloseBtn);

      // Escape dismisses drawer and restores focus to toggle button.
      const escEv = await harness.win.dispatch("keydown", { key: "Escape", target: harness.els.sidebarCloseBtn });
      assert.equal(escEv.defaultPrevented, true);
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), false);
      assert.equal(harness.els.sidebarBackdrop.hidden, true);
      assert.equal(harness.doc.activeElement, harness.els.sidebarToggleBtn);

      // Re-open, switch lineup -> drawer stays open so new categories remain visible.
      await harness.els.sidebarToggleBtn.dispatch("click");
      harness.els.lineupSelect.value = "directv_vt";
      await harness.els.lineupSelect.dispatch("change");
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), true);

      // Selecting a category updates toggle label and auto-closes drawer.
      const cat2Btn = harness.els.categoryList.querySelector('[data-cat="2"]');
      await harness.els.categoryList.dispatch("click", { target: cat2Btn });
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), false);
      assert.equal(harness.els.sidebarToggleLabel.textContent, "Sports");
      assert.equal(harness.els.sidebarToggleBtn.classList.contains("has-active-filter"), true);

      // Opening again and clicking backdrop dismisses drawer.
      await harness.els.sidebarToggleBtn.dispatch("click");
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), true);
      await harness.els.sidebarBackdrop.dispatch("click");
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), false);

      // Expanding viewport past mobile breakpoint clears mobile drawer state.
      await harness.els.sidebarToggleBtn.dispatch("click");
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), true);
      harness.setMobile(false);
      assert.equal(harness.els.workspace.classList.contains("is-drawer-open"), false);
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js re-renders timeline geometry on debounced viewport resize when --tl-col-width changes", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const harness = buildAppHarness({
    search: "?view=grid",
    tlColWidth: "255px",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => sampleLineupPayload(nowSec) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      // At 255px column width and 8*240=1920px track, total row width is 2175px.
      assert.ok(harness.els.timelineBody.innerHTML.includes("width:2175px"));

      harness.setTlColWidth("124px");
      await harness.win.dispatch("resize");
      await new Promise((resolve) => setTimeout(resolve, 160));

      // After debounced resize, total row width recomputes to 124 + 1920 = 2044px.
      assert.ok(harness.els.timelineBody.innerHTML.includes("width:2044px"));
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js renders All Distinct vs Full Lineup without section headers and shows timeline category chip", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const basePayload = sampleLineupPayload(nowSec);
  const payloadWithDupe = {
    ...basePayload,
    lineup: {
      ...basePayload.lineup,
      total_channels: 3,
      category_channels: 3,
      filtered_channels: 3,
    },
    channels: [
      {
        ...basePayload.channels[0],
        chno: 108,
        channel_number: "108",
        sd_chno: null,
        name: "RDS SD",
        is_duplicate: true,
        stream_id: 901,
      },
      ...basePayload.channels.map((ch) => ({ ...ch, is_duplicate: false })),
    ],
  };

  const harness = buildAppHarness({
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return {
          ok: true,
          status: 200,
          json: async () => ({ auth_required: false, authenticated: true }),
        };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => payloadWithDupe };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      // Default view ("All Distinct") hides duplicate 108 and omits section headers.
      assert.ok(
        harness.els.categoryList
          .querySelector('[data-cat="distinct"]')
          .classList.contains("active"),
      );
      assert.deepEqual(
        harness.els.cardsView
          .querySelectorAll(".chno-pill")
          .map((el) => el.textContent),
        ["1101", "1108", "1120"],
      );
      assert.equal(
        harness.els.cardsView.querySelectorAll(".section-header").length,
        0,
      );

      // Switch to Timeline in flat distinct mode -> omits tl-category-row & renders tl-ch-cat chip.
      await harness.els.viewGridBtn.dispatch("click");
      assert.equal(
        harness.els.timelineBody.querySelectorAll(".tl-category-row").length,
        0,
      );
      assert.ok(harness.els.timelineBody.innerHTML.includes("tl-ch-cat"));

      // Switch to "Full Lineup" ("all") -> reveals duplicate 108 in dial order without headers.
      const fullBtn = harness.els.categoryList.querySelector('[data-cat="all"]');
      await harness.els.categoryList.dispatch("click", { target: fullBtn });
      await harness.els.viewCardsBtn.dispatch("click");
      assert.deepEqual(
        harness.els.cardsView
          .querySelectorAll(".chno-pill")
          .map((el) => el.textContent),
        ["108", "1101", "1108", "1120"],
      );
      assert.equal(
        harness.els.cardsView.querySelectorAll(".section-header").length,
        0,
      );
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js opens program detail pop-up from timeline entries and launches tuner only from channel identifier", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const fullDesc =
    "Extended championship broadcast coverage including pregame interviews and overtime rules breakdown.";
  const payload = {
    server_timestamp: nowSec,
    active_lineup: "bell_fibe",
    available_lineups: [
      { key: "bell_fibe", label: "Bell Fibe MTL", lineup_id: "CAN-BELLFIBE-MTL-X", provider: "Bell Fibe", market: "Montreal", channel_count: 2, is_default: true },
      { key: "directv_vt", label: "DirecTV", lineup_id: "USA-DITV500-X", provider: "DIRECTV", market: "US", channel_count: 1, is_default: false },
    ],
    lineup: {
      provider: "Bell Fibe",
      market: "Montreal",
      lineup_id: "CAN-BELLFIBE-MTL-X",
      timezone: "UTC",
      lineup_updated_at: 100,
    },
    epg_status: { refreshing: false },
    categories: [{ category_id: "2", category_name: "Sports" }],
    channels: [
      {
        channel_id: "58592",
        chno: 1108,
        channel_number: "1108",
        sd_chno: 108,
        name: "RDS",
        callsign: "RDS",
        category_id: "2",
        category_name: "Sports",
        language: "fr",
        logo: "https://example.com/rds.png",
        quality_tier: "fhd",
        epg_channel_id: "rds.ca",
        stream_id: 108,
        stream_url: "/api/stream/58592.ts",
        hls_url: "/api/hls/58592/index.m3u8",
        now_playing: {
          title: "Hockey",
          sub_title: "S04E02 · Match 1",
          description: fullDesc,
          category: "Hockey",
          episode_num: "S04E02",
          air_date: "2026-12-14",
          rating: "G",
          is_new: true,
          is_live_airing: true,
          start_timestamp: nowSec - 600,
          stop_timestamp: nowSec + 1200,
          progress_pct: 33.3,
        },
        up_next: null,
        schedule: [
          {
            title: "Hockey",
            sub_title: "S04E02 · Match 1",
            description: fullDesc,
            category: "Hockey",
            episode_num: "S04E02",
            air_date: "2026-12-14",
            rating: "G",
            is_new: true,
            is_live_airing: true,
            start_timestamp: nowSec - 600,
            stop_timestamp: nowSec + 1200,
          },
          {
            title: "Late Recap",
            description: "Highlight reel.",
            start_timestamp: nowSec + 1200,
            stop_timestamp: nowSec + 3000,
          },
        ],
      },
      {
        channel_id: "99999",
        chno: 1120,
        channel_number: "1120",
        sd_chno: null,
        name: "No Guide TV",
        callsign: "NGTV",
        category_id: "2",
        category_name: "Sports",
        language: "en",
        logo: "",
        quality_tier: "hd",
        epg_channel_id: "",
        stream_id: 120,
        stream_url: "/api/stream/99999.ts",
        hls_url: "/api/hls/99999/index.m3u8",
        now_playing: null,
        up_next: null,
        schedule: [],
      },
    ],
  };

  const harness = buildAppHarness({
    search: "?view=grid",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => payload };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      const progs = harness.els.timelineBody.querySelectorAll(".tl-prog");
      assert.equal(progs.length, 2);

      // 1. Clicking empty track or empty hint launches neither player nor program modal.
      const emptyHint = harness.els.timelineBody.querySelector(".tl-empty-hint");
      const emptyTrack = harness.els.timelineBody.querySelectorAll(".tl-track")[1];
      await harness.els.timelineBody.dispatch("click", { target: emptyHint });
      await harness.els.timelineBody.dispatch("click", { target: emptyTrack });
      assert.equal(harness.els.overlay.hidden, true);
      assert.equal(harness.els.programOverlay.hidden, true);

      // 2. Clicking a program title inside .tl-prog opens program detail modal, NOT player.
      const progTitleEl = progs[0].querySelector(".tl-prog-title");
      progs[0].focus();
      await harness.els.timelineBody.dispatch("click", { target: progTitleEl });
      assert.equal(harness.els.overlay.hidden, true);
      assert.equal(harness.els.programOverlay.hidden, false);
      assert.equal(harness.els.programTitle.textContent, "Hockey");
      assert.ok(harness.els.programChannelIdent.innerHTML.includes("RDS"));
      assert.ok(harness.els.programBody.innerHTML.includes(fullDesc));
      assert.ok(harness.els.programBody.innerHTML.includes("S04E02"));
      assert.ok(harness.els.programBody.innerHTML.includes("2026-12-14"));
      assert.ok(harness.els.programBody.innerHTML.includes("Match 1"));
      assert.equal(harness.doc.activeElement, harness.els.closeProgramBtn);

      // 30s tick updates open modal & Tab traps focus cleanly inside modal.
      for (const { fn } of [...harness.intervals.values()]) {
        await fn();
      }
      const tabEv = await harness.win.dispatch("keydown", {
        key: "Tab",
        target: harness.els.closeProgramBtn,
      });
      assert.equal(tabEv.defaultPrevented, true);

      // Escape closes program modal and restores focus to .tl-prog.
      const escEv = await harness.win.dispatch("keydown", {
        key: "Escape",
        target: harness.els.closeProgramBtn,
      });
      assert.equal(escEv.defaultPrevented, true);
      assert.equal(harness.els.programOverlay.hidden, true);
      assert.equal(harness.doc.activeElement, progs[0]);

      // 3. Keyboard Enter on second .tl-prog opens its modal; backdrop click closes it.
      const enterEv = await harness.els.timelineBody.dispatch("keydown", {
        key: "Enter",
        target: progs[1],
      });
      assert.equal(enterEv.defaultPrevented, true);
      assert.equal(harness.els.programOverlay.hidden, false);
      assert.equal(harness.els.programTitle.textContent, "Late Recap");
      assert.equal(harness.els.overlay.hidden, true);

      await harness.els.programBackdrop.dispatch("click");
      assert.equal(harness.els.programOverlay.hidden, true);

      // View switch also closes an open program modal.
      await harness.els.timelineBody.dispatch("click", { target: progs[0] });
      assert.equal(harness.els.programOverlay.hidden, false);
      await harness.els.viewCardsBtn.dispatch("click");
      assert.equal(harness.els.programOverlay.hidden, true);
      await harness.els.viewGridBtn.dispatch("click");

      // Close button works, and clicking .tl-ch-cell launches player overlay.
      const freshProg = harness.els.timelineBody.querySelector(".tl-prog");
      await harness.els.timelineBody.dispatch("click", { target: freshProg });
      assert.equal(harness.els.programOverlay.hidden, false);
      await harness.els.closeProgramBtn.dispatch("click");
      assert.equal(harness.els.programOverlay.hidden, true);

      const chCell = harness.els.timelineBody.querySelector(".tl-ch-cell");
      const chNameSpan = chCell.querySelector(".tl-ch-name");
      await harness.els.timelineBody.dispatch("click", { target: chNameSpan });
      assert.equal(harness.els.overlay.hidden, false);
      await harness.win.dispatch("keydown", { key: "Escape", target: harness.els.overlay });
      assert.equal(harness.els.overlay.hidden, true);

      // Lineup switch closes an open program modal.
      await harness.els.timelineBody.dispatch("click", { target: harness.els.timelineBody.querySelector(".tl-prog") });
      assert.equal(harness.els.programOverlay.hidden, false);
      harness.els.lineupSelect.value = "directv_vt";
      await harness.els.lineupSelect.dispatch("change");
      await flushMicrotasks();
      assert.equal(harness.els.programOverlay.hidden, true);
    } finally {
      appHandle.destroy();
    }
  });
});

test("player overlay uses shared program details body and updates in place on guide entry clicks", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const payload = {
    lineup: {
      provider: "Bell Fibe",
      market: "Montreal",
      lineup_id: "CAN-BELLFIBE-MTL-X",
      timezone: "UTC",
      lineup_updated_at: 100,
    },
    epg_status: { refreshing: false },
    categories: [{ category_id: "2", category_name: "Sports" }],
    channels: [
      {
        channel_id: "54321",
        chno: 1108,
        channel_number: "1108",
        sd_chno: 108,
        name: "RDS",
        callsign: "RDS",
        category_id: "2",
        category_name: "Sports",
        language: "fr",
        logo: "",
        quality_tier: "fhd",
        epg_channel_id: "RDS.ca",
        stream_id: 108,
        stream_url: "/api/stream/54321.ts",
        hls_url: "/api/hls/54321/index.m3u8",
        now_playing: {
          title: "Hockey Live",
          sub_title: "Match 1",
          description: "Live third period coverage.",
          category: "Sports",
          episode_num: "S04E02",
          air_date: "2026-12-14",
          rating: "PG",
          is_new: true,
          is_live_airing: true,
          start_timestamp: nowSec - 600,
          stop_timestamp: nowSec + 1200,
        },
        up_next: {
          title: "Late Recap",
          description: "Full nightly highlights.",
          category: "News",
          start_timestamp: nowSec + 1200,
          stop_timestamp: nowSec + 3000,
        },
        schedule: [
          {
            title: "Hockey Live",
            sub_title: "Match 1",
            description: "Live third period coverage.",
            category: "Sports",
            episode_num: "S04E02",
            air_date: "2026-12-14",
            rating: "PG",
            is_new: true,
            is_live_airing: true,
            start_timestamp: nowSec - 600,
            stop_timestamp: nowSec + 1200,
          },
          {
            title: "Late Recap",
            description: "Full nightly highlights.",
            category: "News",
            start_timestamp: nowSec + 1200,
            stop_timestamp: nowSec + 3000,
          },
        ],
      },
    ],
  };

  const harness = buildAppHarness({
    search: "?view=grid",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => payload };
      }
      if (url.startsWith("/api/epg/")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ programs: payload.channels[0].schedule }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  let videoLoadCount = 0;
  const origLoad = harness.els.videoEl.load.bind(harness.els.videoEl);
  harness.els.videoEl.load = () => {
    videoLoadCount += 1;
    origLoad();
  };

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      const chCell = harness.els.timelineBody.querySelector(".tl-ch-cell");
      await harness.els.timelineBody.dispatch("click", { target: chCell });
      await flushMicrotasks();

      assert.equal(harness.els.overlay.hidden, false);
      assert.equal(harness.els.playerNowTitle.textContent, "Hockey Live");
      assert.ok(harness.els.playerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(harness.els.playerProgramBody.innerHTML.includes("Live third period coverage."));
      assert.ok(harness.els.playerProgramBody.innerHTML.includes("S04E02"));

      const guideButtons = harness.els.playerUpcoming.querySelectorAll("[data-guide-idx]");
      assert.equal(guideButtons.length, 2);
      assert.equal(guideButtons[0].classList.contains("is-selected"), true);
      assert.equal(guideButtons[0].getAttribute("aria-pressed"), "true");
      assert.equal(guideButtons[1].classList.contains("is-selected"), false);
      assert.equal(guideButtons[1].getAttribute("aria-pressed"), "false");

      const loadsBeforeGuideClick = videoLoadCount;
      // Clicking child span inside second button uses real FakeElement.closest() & querySelectorAll()
      const secondTitleSpan = guideButtons[1].querySelector(".upcoming-title");
      await harness.els.playerUpcoming.dispatch("click", { target: secondTitleSpan });

      assert.equal(harness.els.playerNowTitle.textContent, "Late Recap");
      assert.ok(!harness.els.playerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(harness.els.playerProgramBody.innerHTML.includes("Full nightly highlights."));
      assert.equal(guideButtons[0].classList.contains("is-selected"), false);
      assert.equal(guideButtons[0].getAttribute("aria-pressed"), "false");
      assert.equal(guideButtons[1].classList.contains("is-selected"), true);
      assert.equal(guideButtons[1].getAttribute("aria-pressed"), "true");
      assert.equal(videoLoadCount, loadsBeforeGuideClick);

      // 30s tick preserves selected upcoming program without crashing or resetting back to NOW
      for (const { fn } of [...harness.intervals.values()]) {
        await fn();
      }
      assert.equal(harness.els.playerNowTitle.textContent, "Late Recap");

      // Clicking NOW row returns to Hockey Live
      const firstTimeSpan = guideButtons[0].querySelector(".upcoming-time");
      await harness.els.playerUpcoming.dispatch("click", { target: firstTimeSpan });
      assert.equal(harness.els.playerNowTitle.textContent, "Hockey Live");
      assert.ok(harness.els.playerProgramBody.innerHTML.includes("ON NOW"));
      assert.equal(guideButtons[0].classList.contains("is-selected"), true);
      assert.equal(guideButtons[1].classList.contains("is-selected"), false);
      assert.equal(videoLoadCount, loadsBeforeGuideClick);
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js manages Show Missing toggle, search, Full Lineup denominator, chips, and playback guards", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const payload = sampleLineupPayload(nowSec);
  payload.missing_channels = [
    {
      chno: 334,
      channel_number: "334",
      name: "Adult Swim",
      callsign: "ADSM",
      status: "failed_validation",
      reason: "Stream validation failed: HTTP 503",
    },
    {
      chno: 1105,
      channel_number: "1105",
      name: "Fireplace Channel",
      callsign: "FIRE",
      status: "unmatched",
      reason: "No match in iptv-org database",
    },
  ];

  // Deep link to a missing channel (?ch=334) must NOT open the player overlay.
  const harness = buildAppHarness({
    search: "?ch=334",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => payload };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const appHandle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      // ?ch=334 did not open the player; Show Missing is visible & inactive on All Distinct.
      assert.equal(harness.els.overlay.hidden, true);
      assert.equal(harness.els.showMissingBtn.hidden, false);
      assert.equal(harness.els.showMissingBtn.classList.contains("active"), false);
      assert.equal(harness.els.cardsView.querySelectorAll(".channel-card.is-missing").length, 0);

      // Search excludes missing channels when Show Missing is OFF.
      harness.els.searchInput.value = "Adult";
      await harness.els.searchInput.dispatch("input");
      assert.equal(harness.els.cardsView.hidden, true);
      assert.equal(harness.els.emptyState.hidden, false);

      // Toggling Show Missing ON clears to Full Lineup, reveals missing cards & search results,
      // and updates Full Lineup denominator (5 total: 3 playable + 2 missing).
      harness.els.searchInput.value = "";
      await harness.els.searchInput.dispatch("input");
      await harness.els.showMissingBtn.dispatch("click");
      assert.equal(harness.els.showMissingBtn.classList.contains("active"), true);
      const allBtn = harness.els.categoryList.querySelector('[data-cat="all"]');
      assert.equal(allBtn.classList.contains("active"), true);
      assert.equal(allBtn.querySelector(".cat-count").textContent, "3/5");
      assert.ok(harness.els.channelCounter.textContent.includes("3 of 5 channels (2 missing)"));
      assert.equal(harness.els.cardsView.querySelectorAll(".channel-card").length, 5);
      const missingCards = harness.els.cardsView.querySelectorAll(".channel-card.is-missing");
      assert.equal(missingCards.length, 2);
      assert.ok(harness.els.cardsView.innerHTML.includes("Failed Validation"));

      // Clicking a missing card does not open the player overlay.
      await harness.els.cardsView.dispatch("click", { target: missingCards[0] });
      assert.equal(harness.els.overlay.hidden, true);

      // Searching while Show Missing is ON finds missing channels.
      harness.els.searchInput.value = "adult";
      await harness.els.searchInput.dispatch("input");
      assert.equal(harness.els.cardsView.querySelectorAll(".channel-card.is-missing").length, 1);
      assert.ok(harness.els.channelCounter.textContent.includes("0 playable, 1 missing"));
      const allBtnSearched = harness.els.categoryList.querySelector('[data-cat="all"]');
      assert.equal(allBtnSearched.querySelector(".cat-count").textContent, "1/5");

      // Clear search and switch to Timeline view: verify missing rows + ArrowDown skips missing row 1105.
      harness.els.searchInput.value = "";
      await harness.els.searchInput.dispatch("input");
      await harness.els.viewGridBtn.dispatch("click");
      const missingRows = harness.els.timelineBody.querySelectorAll(".tl-row.is-missing");
      assert.equal(missingRows.length, 2);
      const missingCell = missingRows[0].querySelector(".tl-ch-cell.is-missing");
      await harness.els.timelineBody.dispatch("click", { target: missingCell });
      assert.equal(harness.els.overlay.hidden, true);

      const cell1101 = harness.els.timelineBody.querySelector('.tl-ch-cell[data-chno="1101"]');
      cell1101.focus();
      await harness.els.timelineBody.dispatch("keydown", { key: "ArrowDown", target: cell1101 });
      assert.equal(harness.doc.activeElement.dataset.chno, "1108");

      // Opening playable 1101 and pressing Ch+ (ArrowDown) skips missing 1105 and tunes 1108.
      await harness.els.timelineBody.dispatch("click", { target: cell1101 });
      assert.equal(harness.els.overlay.hidden, false);
      assert.equal(harness.doc.getElementById("player-chno").textContent, "1101");
      await harness.win.dispatch("keydown", { key: "ArrowDown", target: harness.els.overlay });
      assert.equal(harness.doc.getElementById("player-chno").textContent, "1108");
      await harness.win.dispatch("keydown", { key: "Escape", target: harness.els.overlay });

      // Switching away from Full Lineup clears Show Missing.
      const distinctBtn = harness.els.categoryList.querySelector('[data-cat="distinct"]');
      await harness.els.categoryList.dispatch("click", { target: distinctBtn });
      assert.equal(harness.els.showMissingBtn.classList.contains("active"), false);
      assert.equal(harness.els.timelineBody.querySelectorAll(".tl-row.is-missing").length, 0);
    } finally {
      appHandle.destroy();
    }
  });
});

test("app.js persists viewMode and lineup with URL > localStorage > default precedence and cross-tab sync", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const availableLineups = [
    {
      key: "bell_fibe",
      label: "Bell Fibe MTL",
      lineup_id: "CAN-BELLFIBE-MTL-X",
      provider: "Bell Fibe",
      market: "Montreal",
      channel_count: 1,
      is_default: true,
    },
    {
      key: "directv_vt",
      label: "DirecTV Vermont",
      lineup_id: "USA-DITV500-X",
      provider: "DirecTV",
      market: "Burlington",
      channel_count: 1,
      is_default: false,
    },
  ];
  const makeLineupResp = (key) => {
    const base = sampleLineupPayload(nowSec);
    if (key === "directv_vt") {
      return {
        ...base,
        active_lineup: "directv_vt",
        available_lineups: availableLineups,
        lineup: {
          ...base.lineup,
          lineup_id: "USA-DITV500-X",
          provider: "DirecTV",
          market: "Burlington",
        },
        channels: [base.channels[1]],
      };
    }
    return {
      ...base,
      active_lineup: "bell_fibe",
      available_lineups: availableLineups,
      channels: [base.channels[0]],
    };
  };

  // 1. Bare `/` hydrates persisted viewMode="grid" & lineup="directv_vt" from BellhopSettings.
  const hSaved = buildAppHarness({
    search: "",
    initialViewMode: "grid",
    initialLineup: "directv_vt",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        const lu = new URL(url, "http://127.0.0.1").searchParams.get("lineup") || "bell_fibe";
        return { ok: true, status: 200, json: async () => makeLineupResp(lu) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await hSaved.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hSaved.els.viewGridBtn.classList.contains("active"), true);
      assert.equal(hSaved.els.timelineView.hidden, false);
      assert.equal(hSaved.els.cardsView.hidden, true);
      assert.equal(hSaved.els.lineupBadge.textContent, "USA-DITV500-X");

      // Clicking Cards toggle updates BellhopSettings.viewMode to "cards" & shows cards.
      await hSaved.els.viewCardsBtn.dispatch("click");
      assert.equal(hSaved.win.BellhopSettings.getViewMode(), "cards");
      assert.equal(hSaved.els.cardsView.hidden, false);
      assert.equal(hSaved.els.timelineView.hidden, true);

      // Switching back to Timeline via button persists "grid".
      await hSaved.els.viewGridBtn.dispatch("click");
      assert.equal(hSaved.win.BellhopSettings.getViewMode(), "grid");

      // Cross-tab storage update changes bare `/` viewMode and lineup live.
      hSaved.win.history.replaceState(null, "", "/");
      hSaved.triggerStorageSettings({ viewMode: "cards", lineup: "bell_fibe" });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hSaved.els.viewCardsBtn.classList.contains("active"), true);
      assert.equal(hSaved.els.cardsView.hidden, false);
      assert.equal(hSaved.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
    } finally {
      handle.destroy();
    }
  });

  // 2. Explicit URL ?view=cards&lineup=bell_fibe overrides saved localStorage without mutating it.
  const hExplicit = buildAppHarness({
    search: "?view=cards&lineup=bell_fibe",
    initialViewMode: "grid",
    initialLineup: "directv_vt",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        const lu = new URL(url, "http://127.0.0.1").searchParams.get("lineup") || "bell_fibe";
        return { ok: true, status: 200, json: async () => makeLineupResp(lu) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await hExplicit.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hExplicit.els.viewCardsBtn.classList.contains("active"), true);
      assert.equal(hExplicit.els.cardsView.hidden, false);
      assert.equal(hExplicit.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
      // Persisted defaults were NOT overwritten by the explicit URL params.
      assert.equal(hExplicit.win.BellhopSettings.getViewMode(), "grid");
      assert.equal(hExplicit.win.BellhopSettings.getLineup(), "directv_vt");

      // Cross-tab storage updates do NOT clobber explicit ?view=cards or ?lineup=bell_fibe.
      hExplicit.triggerStorageSettings({ viewMode: "grid", lineup: "directv_vt" });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hExplicit.els.viewCardsBtn.classList.contains("active"), true);
      assert.equal(hExplicit.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
    } finally {
      handle.destroy();
    }
  });

  // 3. Explicit ?view=timeline overrides saved "cards" without mutating localStorage.
  const hTimelineUrl = buildAppHarness({
    search: "?view=timeline",
    initialViewMode: "cards",
    initialLineup: "",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => makeLineupResp("bell_fibe") };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await hTimelineUrl.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      // 3. Explicit ?view=timeline overrides saved "cards" without mutating localStorage.
      assert.equal(hTimelineUrl.els.viewGridBtn.classList.contains("active"), true);
      assert.equal(hTimelineUrl.els.timelineView.hidden, false);
      assert.equal(hTimelineUrl.win.BellhopSettings.getViewMode(), "cards");
    } finally {
      handle.destroy();
    }
  });

  // 4. Back navigation from Timeline -> bare `/` restores Cards via history.state despite saved "grid".
  const hBack = buildAppHarness({
    search: "",
    initialViewMode: "cards",
    initialLineup: "bell_fibe",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => makeLineupResp("bell_fibe") };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });
  await hBack.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hBack.els.cardsView.hidden, false);
      assert.deepEqual(hBack.win.history.state, { viewMode: "cards", lineup: "bell_fibe" });

      await hBack.els.viewGridBtn.dispatch("click");
      assert.equal(hBack.win.BellhopSettings.getViewMode(), "grid");
      assert.equal(hBack.win.location.search, "?view=timeline");
      assert.equal(hBack.els.timelineView.hidden, false);

      // Browser Back returns to `/` with prior history.state = { viewMode: "cards" }.
      hBack.win.history.replaceState({ viewMode: "cards", lineup: "bell_fibe" }, "", "/");
      await hBack.win.dispatch("popstate", { state: hBack.win.history.state });
      assert.equal(hBack.els.cardsView.hidden, false);
      assert.equal(hBack.els.timelineView.hidden, true);
    } finally {
      handle.destroy();
    }
  });

  // 5. Consecutive cross-tab lineup switches work on bare `/` without injecting ?lineup=,
  // and stale out-of-order /api/lineup responses are discarded.
  let deferFirst = null;
  let lineupReqCount = 0;
  const hConsec = buildAppHarness({
    search: "",
    initialViewMode: "cards",
    initialLineup: "bell_fibe",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: false, authenticated: true }) };
      }
      if (url.startsWith("/api/lineup")) {
        lineupReqCount += 1;
        const lu = new URL(url, "http://127.0.0.1").searchParams.get("lineup") || "bell_fibe";
        if (lineupReqCount === 2) {
          return new Promise((resolve) => {
            deferFirst = () => resolve({ ok: true, status: 200, json: async () => makeLineupResp(lu) });
          });
        }
        return { ok: true, status: 200, json: async () => makeLineupResp(lu) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });
  await hConsec.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();
      // First cross-tab switch -> directv_vt (deferred), keeps bare `/` without ?lineup=.
      hConsec.triggerStorageSettings({ lineup: "directv_vt" });
      assert.equal(hConsec.win.location.search, "");
      // Second cross-tab switch -> bell_fibe resolves immediately.
      hConsec.triggerStorageSettings({ lineup: "bell_fibe" });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hConsec.win.location.search, "");
      assert.equal(hConsec.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
      // Deferred stale response resolves late -> must be discarded!
      deferFirst();
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(hConsec.els.lineupBadge.textContent, "CAN-BELLFIBE-MTL-X");
    } finally {
      handle.destroy();
    }
  });
});

test("app.js opens admin Server Logs modal, traps focus on Tab, and closes overlays layer-by-layer on Escape", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const harness = buildAppHarness({
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            auth_required: true,
            authenticated: true,
            account_id: "admin",
            email: "admin@example.com",
            expires_at: nowSec + 3600,
          }),
        };
      }
      if (url === "/api/account?include_subscription=0" || url === "/api/account") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            account_id: "admin",
            email: "admin@example.com",
            is_admin: true,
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
          }),
        };
      }
      const sampleStreams = [
        { stream: "error", available: true, source: "file", label: "error.log", message: "" },
        { stream: "audit", available: true, source: "file", label: "audit.log", message: "" },
        { stream: "access", available: false, source: "none", label: "disabled", message: "Access log disabled." },
      ];
      if (url === "/api/admin/status" || url === "/api/admin/status?refresh=1") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            server_timestamp: nowSec,
            version: "0.3.1",
            pipeline_lock: { locked: false, pid: null, started_at: null, phases: [] },
            schedule: { enabled: true, time: "04:00", timezone: "UTC", next_run_at: nowSec + 3600, due_reasons: [], sync_in_progress: false },
            last_run: {
              has_run: true, status: "ok", trigger: "scheduled", started_at: "2026-12-17T04:00:00Z",
              finished_at: "2026-12-17T04:01:00Z", duration_sec: 60, executed_phases: ["lineup", "export"],
              skipped_phases: [], new_channels: 1, changed_channels: 0, unchanged_channels: 10, removed_channels: 0,
              probed_streams: 1, probed_ok: 1, probed_failed: 0, validation_due: 0, validation_skipped_reason: null, error: null,
            },
            coverage: {
              total_slots: 10, active_slots: 10, failed_slots: 0, unmatched_slots: 0, slot_coverage_percent: 100,
              total_stations: 10, active_stations: 10, failed_stations: 0, unmatched_stations: 0, station_coverage_percent: 100,
              active_feeds: 10, failed_feeds: 0, raw_catalog_streams: 10,
              matched_streams: 10, healthy_streams: 10, failed_streams: 0, unprobed_streams: 0,
            },
            lineups: [],
            probing: { validation_enabled: true, total_candidate_streams: 10, validated_ok: 10, validated_failed: 0, unprobed: 0, due_now: 0 },
            tuners: [],
            logs: sampleStreams,
            sync_supported: true,
          }),
        };
      }
      if (url === "/api/admin/logs/error") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            stream: "error",
            streams: sampleStreams,
            available: true,
            source: "file",
            label: "error.log",
            content: "2026-12-17T00:00:00Z ERROR bellhop: sample failure\n",
            truncated: false,
            total_bytes: 53,
            returned_bytes: 53,
            line_count: 1,
            modified_at: nowSec,
            message: "",
          }),
        };
      }
      if (url === "/api/admin/logs/audit") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            stream: "audit",
            streams: sampleStreams,
            available: true,
            source: "file",
            label: "audit.log",
            content: "2026-12-17T00:00:01Z BELLHOP_AUDIT outcome=ok event=login\n",
            truncated: false,
            total_bytes: 58,
            returned_bytes: 58,
            line_count: 1,
            modified_at: nowSec,
            message: "",
          }),
        };
      }
      if (url.startsWith("/api/lineup")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            server_timestamp: nowSec,
            active_lineup: "default",
            available_lineups: [],
            lineup: {
              lineup_id: "CAN-X",
              provider: "Bell",
              market: "MTL",
              postal_prefix: "H3B",
              timezone: "America/Toronto",
              lineup_updated_at: nowSec,
              total_channels: 0,
              category_channels: 0,
              filtered_channels: 0,
            },
            epg_status: {
              enabled: true,
              configured: true,
              refreshing: false,
              state: "ok",
              last_updated: nowSec,
              last_attempt: nowSec,
              last_reason: "startup",
              last_error: null,
              program_count: 0,
              active_program_count: 0,
              channels_with_epg: 0,
              max_stop_timestamp: 0,
              refresh_hours: 6,
            },
            categories: [],
            channels: [],
            missing_channels: [],
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      const settingsBtn = harness.doc.getElementById("settings-btn");
      const settingsOverlay = harness.doc.getElementById("settings-overlay");
      const logViewerOverlay = harness.doc.getElementById("log-viewer-overlay");
      assert.equal(settingsBtn.hidden, false);

      await settingsBtn.dispatch("click");
      await flushMicrotasks();
      assert.equal(settingsOverlay.hidden, false);

      const adminTab = harness.doc.getElementById("settings-tab-admin");
      assert.equal(adminTab.hidden, false);
      await harness.doc
        .getElementById("settings-tabs")
        .dispatch("click", { target: adminTab });
      await flushMicrotasks();
      await flushMicrotasks();

      const openLogBtn = harness.doc.getElementById("open-log-stream-error");
      await harness.doc
        .getElementById("settings-body")
        .dispatch("click", { target: openLogBtn });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(logViewerOverlay.hidden, false);
      assert.equal(
        harness.doc.getElementById("log-viewer-content").textContent,
        "2026-12-17T00:00:00Z ERROR bellhop: sample failure\n",
      );

      // Focus trap keeps Tab / Shift+Tab inside the open Server Logs modal.
      const closeLogBtn = harness.doc.getElementById("close-log-viewer-btn");
      const refreshBtn = harness.doc.getElementById("log-viewer-refresh-btn");
      refreshBtn.focus();
      const fwdTab = { key: "Tab", shiftKey: false, preventDefault() {} };
      await harness.win.dispatch("keydown", fwdTab);
      assert.equal(harness.doc.activeElement, closeLogBtn);
      const backTab = { key: "Tab", shiftKey: true, preventDefault() {} };
      await harness.win.dispatch("keydown", backTab);
      assert.equal(harness.doc.activeElement, refreshBtn);

      // Switching log stream tab inside modal loads Audit log in place.
      const streamTabsEl = harness.doc.getElementById("log-viewer-stream-tabs");
      const auditTabBtn = streamTabsEl.querySelector('[data-log-stream="audit"]');
      await streamTabsEl.dispatch("click", { target: auditTabBtn });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(
        harness.doc.getElementById("log-viewer-content").textContent,
        "2026-12-17T00:00:01Z BELLHOP_AUDIT outcome=ok event=login\n",
      );

      // First Escape closes the Server Logs modal only, keeping Settings open.
      await harness.win.dispatch("keydown", { key: "Escape", preventDefault() {} });
      assert.equal(logViewerOverlay.hidden, true);
      assert.equal(settingsOverlay.hidden, false);

      // Second Escape closes the Settings drawer.
      await harness.win.dispatch("keydown", { key: "Escape", preventDefault() {} });
      assert.equal(settingsOverlay.hidden, true);
    } finally {
      handle.destroy();
    }
  });
});

test("app.js handles admin missing-channel Rescan click and offline active-channel removal on reload", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const initialPayload = sampleLineupPayload(nowSec);
  initialPayload.missing_channels = [
    {
      channel_id: "500001",
      chno: 501,
      channel_number: "501",
      name: "Example Channel",
      callsign: "EXCH",
      status: "failed_validation",
      reason: "Stream validation failed: Offline placeholder stream",
    },
  ];
  let currentPayload = initialPayload;
  const rescanCalls = [];

  const harness = buildAppHarness({
    fetchImpl: async (url, init = {}) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: true, authenticated: true, email: "admin@example.com" }) };
      }
      if (url === "/api/account?include_subscription=0") {
        return { ok: true, status: 200, json: async () => ({ is_admin: true, email: "admin@example.com" }) };
      }
      if (url.startsWith("/api/admin/rescan/")) {
        rescanCalls.push({ url, method: init.method || "GET", body: init.body });
        return { ok: true, status: 200, json: async () => ({ ok: true, status: "active" }) };
      }
      if (url.startsWith("/api/lineup")) {
        return { ok: true, status: 200, json: async () => currentPayload };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    const handle = initGuideApp();
    try {
      await flushMicrotasks();
      await flushMicrotasks();

      // Open Show Missing to reveal the admin Rescan button.
      await harness.els.showMissingBtn.dispatch("click");
      const rescanBtn = harness.els.cardsView.querySelector(".missing-rescan-btn");
      assert.ok(rescanBtn);
      assert.equal(rescanBtn.dataset.rescanChannelId, "500001");

      await harness.els.cardsView.dispatch("click", { target: rescanBtn });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.equal(rescanCalls.length, 1);
      assert.equal(rescanCalls[0].url, "/api/admin/rescan/500001");
      assert.equal(rescanCalls[0].method, "POST");
      assert.equal(harness.els.overlay.hidden, true);

      // Open playable channel 1101, then reload lineup without 1101 -> overlay stays open in OFFLINE state.
      const card1101 = harness.els.cardsView.querySelector('.channel-card[data-chno="1101"]');
      await harness.els.cardsView.dispatch("click", { target: card1101 });
      assert.equal(harness.els.overlay.hidden, false);

      const without1101 = sampleLineupPayload(nowSec);
      without1101.channels = without1101.channels.filter((c) => c.chno !== 1101);
      currentPayload = without1101;
      await harness.els.refreshBtn.dispatch("click");
      await flushMicrotasks();
      await flushMicrotasks();

      assert.equal(harness.els.overlay.hidden, false);
      assert.equal(harness.doc.getElementById("player-live-pill").textContent, "OFFLINE");
    } finally {
      handle.destroy();
    }
  });
});

test("app.js handles Timeline Rescan, error feedback, failed reload unstick, early onAdminChange, and popstate scrub", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const payload = sampleLineupPayload(nowSec);
  payload.missing_channels = [
    {
      channel_id: "500001",
      chno: 501,
      channel_number: "501",
      name: "Example Channel",
      callsign: "EXCH",
      status: "failed_validation",
      reason: "Offline placeholder",
    },
  ];
  let failLineup = false;
  let resolveLineupGate = null;
  let rescanResp = {
    ok: false,
    status: 409,
    json: async () => ({ ok: false, status: "busy", message: "Tuner busy right now" }),
  };

  const harness = buildAppHarness({
    search: "?view=timeline&cat=all&missing=1",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: true, authenticated: true, email: "admin@example.com" }) };
      }
      if (url === "/api/account?include_subscription=0") {
        return { ok: true, status: 200, json: async () => ({ is_admin: true, email: "admin@example.com" }) };
      }
      if (url.startsWith("/api/admin/rescan/")) {
        return rescanResp;
      }
      if (url.startsWith("/api/lineup")) {
        if (resolveLineupGate) {
          await resolveLineupGate;
          resolveLineupGate = null;
        }
        if (failLineup) {
          return { ok: false, status: 500, json: async () => ({}) };
        }
        return { ok: true, status: 200, json: async () => payload };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });

  await harness.runWithGlobals(async () => {
    let releaseLineup;
    resolveLineupGate = new Promise((r) => {
      releaseLineup = r;
    });
    const handle = initGuideApp();
    try {
      // onAdminChange fires before loadLineup resolves: must NOT flash #empty-state.
      await flushMicrotasks();
      assert.equal(harness.els.emptyState.hidden, true);

      releaseLineup();
      await flushMicrotasks();
      await flushMicrotasks();

      // Timeline Rescan click -> 409 feedback shown inline.
      const tlBtn = harness.els.timelineBody.querySelector(".missing-rescan-btn");
      assert.ok(tlBtn);
      await harness.els.timelineBody.dispatch("click", { target: tlBtn });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.ok(harness.els.timelineBody.innerHTML.includes("Tuner busy right now"));

      // 503 feedback + failed reload unsticks Rescan button (not left as Rescanning…).
      rescanResp = {
        ok: false,
        status: 503,
        json: async () => ({ ok: false, status: "error", message: "Upstream error" }),
      };
      failLineup = true;
      const tlBtn2 = harness.els.timelineBody.querySelector(".missing-rescan-btn");
      await harness.els.timelineBody.dispatch("click", { target: tlBtn2 });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.ok(harness.els.timelineBody.innerHTML.includes("Upstream error"));
      assert.ok(!harness.els.timelineBody.innerHTML.includes("Rescanning…"));

      // 200 failed_validation shows server message.
      failLineup = false;
      rescanResp = {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          status: "failed_validation",
          message: "Still offline after probe",
        }),
      };
      const tlBtn3 = harness.els.timelineBody.querySelector(".missing-rescan-btn");
      await harness.els.timelineBody.dispatch("click", { target: tlBtn3 });
      await flushMicrotasks();
      await flushMicrotasks();
      assert.ok(harness.els.timelineBody.innerHTML.includes("Still offline after probe"));

      // popstate to a missing/nonexistent ?ch= scrubs ch from URL cleanly.
      harness.win.location.search = "?view=grid&cat=all&ch=9999";
      await harness.win.dispatch("popstate", { state: { viewMode: "grid" } });
      assert.ok(!harness.win.location.search.includes("ch=9999"));
      assert.equal(harness.els.overlay.hidden, true);
    } finally {
      handle.destroy();
    }
  });
});

test("handleMissingRescan reads payload.error on 403/400, skips reload on 401, restores focus, and 30s tick rolls timeline window", async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  let lineupCalls = 0;
  let rescanResp = {
    ok: false,
    status: 400,
    json: async () => ({ error: "Invalid channel identifier." }),
  };
  let origNow = Date.now;
  const baseMs = nowSec * 1000;
  Date.now = () => baseMs;
  const harness = buildAppHarness({
    search: "?cat=all&missing=1",
    fetchImpl: async (url) => {
      if (url === "/api/auth/status") {
        return { ok: true, status: 200, json: async () => ({ auth_required: true, authenticated: true }) };
      }
      if (url === "/api/account?include_subscription=0") {
        return { ok: true, status: 200, json: async () => ({ email: "admin@example.com", is_admin: true }) };
      }
      if (String(url).startsWith("/api/lineup")) {
        lineupCalls += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            server_timestamp: nowSec,
            lineup_updated_at: 100,
            categories: [{ category_id: "1", category_name: "News" }],
            channels: [
              {
                chno: 5,
                channel_id: "5",
                name: "Five",
                callsign: "FIVE",
                category_id: "1",
                category_name: "News",
                now_playing: {
                  title: "Long Show",
                  start_timestamp: nowSec - 1800,
                  stop_timestamp: nowSec + 5400,
                  progress_pct: 25,
                },
                schedule: [],
              },
            ],
            missing_channels: [
              {
                chno: 9,
                name: "Dead Nine",
                channel_id: "9",
                status: "failed_validation",
                reason: "dead",
              },
            ],
          }),
        };
      }
      if (String(url).startsWith("/api/admin/rescan/")) {
        return rescanResp;
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });
  try {
    await harness.runWithGlobals(async () => {
      const handle = initGuideApp();
      try {
        await flushMicrotasks();
        await flushMicrotasks();
        // 400 with {"error": ...} surfaces server error message.
        const btn = harness.els.cardsView.querySelector(".missing-rescan-btn");
        btn.focus();
        await harness.els.cardsView.dispatch("click", { target: btn });
        await flushMicrotasks();
        await flushMicrotasks();
        assert.ok(harness.els.cardsView.innerHTML.includes("Invalid channel identifier."));
        // Focus returns to re-enabled rescan button.
        assert.equal(harness.doc.activeElement?.dataset?.rescanChannelId, "9");

        // 401 redirects to /login and skips loadLineup().
        const lineupBefore401 = lineupCalls;
        rescanResp = { ok: false, status: 401, json: async () => ({}) };
        const btn2 = harness.els.cardsView.querySelector(".missing-rescan-btn");
        await harness.els.cardsView.dispatch("click", { target: btn2 });
        await flushMicrotasks();
        await flushMicrotasks();
        assert.equal(lineupCalls, lineupBefore401);
        assert.ok(harness.locationsReplaced.some((u) => u.includes("/login")));

        // 30s tick re-renders timeline when half-hour windowStart advances.
        const gridBtn = harness.doc.querySelector('[data-view="grid"]');
        gridBtn.dispatch("click");
        const beforeHeader = harness.els.timelineHeader.innerHTML;
        Date.now = () => baseMs + 1800 * 1000;
        const tickEntry = [...harness.intervals.values()].find(
          (i) => i.ms === 30000,
        );
        assert.ok(tickEntry);
        tickEntry.fn();
        assert.notEqual(harness.els.timelineHeader.innerHTML, beforeHeader);
      } finally {
        handle.destroy();
      }
    });
  } finally {
    Date.now = origNow;
  }
});
