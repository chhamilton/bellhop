/**
 * Unit tests for Bellhop's single-tuner live player controller (`player.js`).
 *
 * Exercises MPEG-TS absolute URL creation, automatic fallback to HLS when
 * `mpegts.js` is unsupported, autoplay-blocked -> muted retry -> unmute button,
 * fatal HLS error reporting, `stepChannel` wraparound, clickable guide entry
 * selection, and `/api/tuner/release` teardown beacons on `closeOverlay()`.
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  MPEGTS_PREROLL_POLL_MS,
  MPEGTS_PREROLL_TIMEOUT_MS,
  MPEGTS_STASH_INITIAL_BYTES,
  createPlayerController,
  getBufferedRunwaySec,
} from "../../src/bellhop/web/static/player.js";

const OVERLAY_BUTTON_IDS = [
  "close-player-btn",
  "fullscreen-btn",
  "prev-ch-btn",
  "next-ch-btn",
  "pip-btn",
  "retry-stream-btn",
  "switch-mode-btn",
];

function makeEl(id = "") {
  const listeners = new Map();
  const classes = new Set();
  return {
    id,
    hidden: false,
    muted: false,
    paused: true,
    src: "",
    textContent: "",
    innerHTML: "",
    className: "",
    dataset: {},
    style: { width: "", overflow: "" },
    classList: {
      add(...items) {
        for (const it of items) classes.add(it);
      },
      remove(...items) {
        for (const it of items) classes.delete(it);
      },
      contains(it) {
        return classes.has(it);
      },
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, ev = {}) {
      for (const fn of listeners.get(type) || []) {
        fn(ev);
      }
    },
    removeAttribute(attr) {
      if (attr === "src") this.src = "";
    },
    pause() {
      this.paused = true;
    },
    load() {},
    play() {
      this.paused = false;
      return Promise.resolve();
    },
    canPlayType() {
      return "";
    },
    focus() {},
  };
}

function makePlayerChannel(overrides = {}) {
  const chno = overrides.chno ?? 1101;
  return {
    chno,
    sd_chno: 101,
    name: "ICI RDI",
    callsign: "RDI",
    category_id: "1",
    category_name: "News",
    logo: "",
    quality_tier: "HD",
    epg_id: "ICIRDI.ca",
    stream_url: `/api/stream/${chno}.ts`,
    hls_url: `/api/hls/${chno}/index.m3u8`,
    now_playing: null,
    up_next: null,
    schedule: [],
    ...overrides,
  };
}

function createFakeHlsClass({ onCreate } = {}) {
  return class FakeHls {
    static isSupported() {
      return true;
    }
    static Events = {
      MANIFEST_PARSED: "manifestParsed",
      ERROR: "hlsError",
    };
    constructor(config) {
      this.config = config;
      this.handlers = new Map();
      this.loadedUrl = "";
      this.destroyed = false;
      if (onCreate) onCreate(this);
    }
    loadSource(url) {
      this.loadedUrl = url;
    }
    attachMedia() {}
    on(ev, cb) {
      this.handlers.set(ev, cb);
    }
    emit(ev, payload) {
      const cb = this.handlers.get(ev);
      if (cb) cb(ev, payload);
    }
    destroy() {
      this.destroyed = true;
    }
  };
}

function createPlayerDom() {
  const buttons = new Map();
  for (const id of OVERLAY_BUTTON_IDS) {
    buttons.set(id, makeEl(id));
  }
  const elOverlay = makeEl("player-overlay");
  elOverlay.hidden = true;
  const elUnmuteBtn = makeEl("unmute");
  elUnmuteBtn.hidden = true;
  const elClickPlayBox = makeEl("click-play-box");
  elClickPlayBox.hidden = true;
  const elErrorBox = makeEl("error-box");
  elErrorBox.hidden = true;

  const els = {
    elOverlay,
    elBackdrop: makeEl("backdrop"),
    elPlayerStage: makeEl("stage"),
    elVideo: makeEl("video"),
    elUnmuteBtn,
    elClickPlayBox,
    elClickPlayBtn: makeEl("click-play-btn"),
    elSpinner: makeEl("spinner"),
    elStatusText: makeEl("status-text"),
    elErrorBox,
    elErrorText: makeEl("error-text"),
    elPlayerLogoWrap: makeEl("logo-wrap"),
    elPlayerChno: makeEl("player-chno"),
    elPlayerName: makeEl("player-name"),
    elPlayerQuality: makeEl("quality"),
    elPlayerLivePill: makeEl("live-pill"),
    elPlayerCategory: makeEl("cat"),
    elPlayerNowTitle: makeEl("now-title"),
    elPlayerProgramBody: makeEl("program-body"),
    elPlayerUpcomingList: makeEl("upcoming"),
  };

  return {
    buttons,
    els,
    createController({
      pageClientId,
      state,
      syncUrlFromState = () => {},
      syncModeButtons = () => {},
      elSettingsOverlay = null,
      onChannelTakenOffline,
    }) {
      return createPlayerController({
        pageClientId,
        state,
        ...els,
        elSettingsOverlay,
        requireEl: (id) => buttons.get(id),
        syncUrlFromState,
        syncModeButtons,
        onChannelTakenOffline,
      });
    },
  };
}

async function withPlayerGlobals(
  { window, document, fetch, htmlElement = class FakeHTMLElement {} },
  fn,
) {
  const origWindow = globalThis.window;
  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;
  const origHtmlElement = globalThis.HTMLElement;
  globalThis.HTMLElement = htmlElement;
  if (window !== undefined) globalThis.window = window;
  if (document !== undefined) globalThis.document = document;
  if (fetch !== undefined) globalThis.fetch = fetch;
  try {
    return await fn();
  } finally {
    globalThis.window = origWindow;
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
    globalThis.HTMLElement = origHtmlElement;
  }
}

function makeTimeRanges(ranges = []) {
  return {
    get length() {
      return ranges.length;
    },
    start(idx) {
      return ranges[idx][0];
    },
    end(idx) {
      return ranges[idx][1];
    },
  };
}

test("createPlayerController handles MPEG-TS -> HLS failover, autoplay mute retry, and tuner release", async () => {
  const dom = createPlayerDom();
  const { elOverlay, elVideo, elUnmuteBtn, elClickPlayBox, elErrorBox, elErrorText, elPlayerChno } =
    dom.els;
  const state = {
    channels: [
      makePlayerChannel(),
      makePlayerChannel({
        chno: 1108,
        sd_chno: 108,
        name: "RDS",
        callsign: "RDS",
        category_id: "2",
        category_name: "Sports",
        quality_tier: "FHD",
        epg_id: "RDS.ca",
      }),
    ],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "mpegts",
    timezone: "UTC",
  };

  const createdMpegtsUrls = [];
  let mpegtsSupported = true;
  let lastHlsInstance = null;
  const fetchCalls = [];
  const FakeHls = createFakeHlsClass({
    onCreate(inst) {
      lastHlsInstance = inst;
    },
  });

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: {
          Events: { ERROR: "error" },
          isSupported: () => mpegtsSupported,
          createPlayer(mediaDataSource) {
            createdMpegtsUrls.push(mediaDataSource.url);
            return {
              attachMediaElement() {},
              on() {},
              load() {},
              play: () => elVideo.play(),
              pause() {},
              unload() {},
              detachMediaElement() {},
              destroy() {},
            };
          },
        },
        Hls: FakeHls,
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        pictureInPictureElement: null,
        body: { style: { overflow: "" } },
        querySelectorAll: () => [],
      },
      fetch: async (url, init = {}) => {
        fetchCalls.push({ url, method: init.method || "GET" });
        return { ok: true, status: 200, json: async () => ({ programs: [] }) };
      },
    },
    async () => {
      let modeSyncCount = 0;
      const ctrl = dom.createController({
        pageClientId: "tab-abc",
        state,
        syncModeButtons: () => {
          modeSyncCount += 1;
        },
      });

      // 1. MPEG-TS playback passes an absolute URL (required for blob: Web Workers)
      ctrl.openChannelOverlay(1101);
      assert.equal(elOverlay.hidden, false);
      assert.equal(elPlayerChno.textContent, "1101");
      assert.equal(createdMpegtsUrls.length, 1);
      assert.ok(
        createdMpegtsUrls[0].startsWith("http://bellhop.local:8080/api/stream/1101.ts?"),
      );
      assert.ok(createdMpegtsUrls[0].includes("client=tab-abc"));

      // 2. When mpegts.isSupported() is false, stepChannel(-1) wraps to 1108 and falls back to HLS!
      mpegtsSupported = false;
      let firstPlayAttempt = true;
      elVideo.play = () => {
        if (firstPlayAttempt) {
          firstPlayAttempt = false;
          const err = new Error("Autoplay blocked without user gesture");
          err.name = "NotAllowedError";
          return Promise.reject(err);
        }
        elVideo.paused = false;
        return Promise.resolve();
      };

      ctrl.stepChannel(-1);
      assert.equal(state.activeChannel.chno, 1108);
      assert.equal(state.streamMode, "hls");
      assert.ok(modeSyncCount >= 1);
      assert.ok(lastHlsInstance);
      assert.ok(lastHlsInstance.loadedUrl.startsWith("/api/hls/1108/index.m3u8?"));

      // 3. HLS MANIFEST_PARSED triggers autoplay -> NotAllowedError -> auto-mutes & shows unmute button
      lastHlsInstance.emit(FakeHls.Events.MANIFEST_PARSED);
      await new Promise((r) => setTimeout(r, 10));
      assert.equal(elVideo.muted, true);
      assert.equal(elUnmuteBtn.hidden, false);

      // 4. Fatal HLS error surfaces user-facing mode-switch guidance
      lastHlsInstance.emit(FakeHls.Events.ERROR, {
        fatal: true,
        details: "manifestLoadError",
      });
      assert.equal(elErrorBox.hidden, false);
      assert.ok(elErrorText.textContent.includes("manifestLoadError"));

      // 5. Exercise overlay controls: unmute, click-play, retry, mode switch, PiP, fullscreen
      await elUnmuteBtn.dispatch("click");
      await elClickPlayBox.dispatch("click");
      mpegtsSupported = true;
      dom.buttons.get("retry-stream-btn").dispatch("click");
      dom.buttons.get("switch-mode-btn").dispatch("click");
      assert.equal(state.streamMode, "mpegts");
      await dom.buttons.get("pip-btn").dispatch("click");
      globalThis.document.pictureInPictureElement = elVideo;
      globalThis.document.exitPictureInPicture = async () => {
        globalThis.document.pictureInPictureElement = null;
      };
      await dom.buttons.get("pip-btn").dispatch("click");
      dom.buttons.get("fullscreen-btn").dispatch("click");
      await ctrl.toggleFullscreen();

      // 6. closeOverlay() destroys active players and sends POST /api/tuner/release?client=tab-abc
      await ctrl.closeOverlay();
      assert.equal(elOverlay.hidden, true);
      assert.equal(lastHlsInstance.destroyed, true);
      assert.ok(
        fetchCalls.some(
          (c) => c.method === "POST" && c.url === "/api/tuner/release?client=tab-abc",
        ),
      );
    },
  );
});

test("createPlayerController supports native HLS video playback and unknown channel no-op", async () => {
  const dom = createPlayerDom();
  const { elOverlay, elVideo } = dom.els;
  elVideo.canPlayType = (mime) =>
    mime === "application/vnd.apple.mpegurl" ? "maybe" : "";

  const state = {
    channels: [
      makePlayerChannel({
        chno: 1108,
        sd_chno: null,
        name: "RDS",
        callsign: "",
        category_id: "2",
        category_name: "Sports",
        logo: "https://example.com/rds.png",
        quality_tier: "unknown",
        epg_id: "RDS.ca",
        now_playing: {
          title: "Hockey",
          start_timestamp: 1000,
          stop_timestamp: 2000,
          progress_pct: 50,
          description: "Period 2",
        },
        schedule: [
          { title: "Future Show", start_timestamp: 3000, stop_timestamp: 4000 },
        ],
      }),
    ],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "hls",
    timezone: "UTC",
  };

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: { isSupported: () => false },
        Hls: { isSupported: () => false },
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        body: { style: { overflow: "" } },
        querySelectorAll: () => [],
      },
      fetch: async () => ({ ok: false, status: 500, json: async () => ({}) }),
    },
    () => {
      const ctrl = dom.createController({ pageClientId: "tab-native", state });
      ctrl.openChannelOverlay(9999);
      assert.equal(elOverlay.hidden, true);
      ctrl.openChannelOverlay(1108);
      assert.equal(elOverlay.hidden, false);
      assert.ok(elVideo.src.startsWith("/api/hls/1108/index.m3u8?"));
      ctrl.destroyActivePlayers(false);
      assert.equal(elVideo.src, "");
    },
  );
});

test("createPlayerController hides pip-btn when document.pictureInPictureEnabled is false", async () => {
  const dom = createPlayerDom();
  const state = {
    channels: [],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "hls",
    timezone: "UTC",
  };
  await withPlayerGlobals(
    {
      window: { location: { origin: "http://bellhop.local:8080" } },
      document: {
        activeElement: null,
        fullscreenElement: null,
        pictureInPictureEnabled: false,
        body: { style: { overflow: "" } },
        querySelectorAll: () => [],
      },
    },
    () => {
      dom.createController({ pageClientId: "tab-nopip", state });
      assert.equal(dom.buttons.get("pip-btn").hidden, true);
    },
  );
});

test("getBufferedRunwaySec handles empty ranges, active ranges, and MSE leading gaps", () => {
  assert.equal(getBufferedRunwaySec({ currentTime: 0, buffered: null }), 0);
  assert.equal(
    getBufferedRunwaySec({ currentTime: 0, buffered: makeTimeRanges([]) }),
    0,
  );
  assert.equal(
    getBufferedRunwaySec({
      currentTime: 2.0,
      buffered: makeTimeRanges([[1.0, 4.5]]),
    }),
    2.5,
  );
  assert.equal(
    getBufferedRunwaySec({
      currentTime: 0,
      buffered: makeTimeRanges([[1.4, 3.3]]),
    }),
    1.9,
  );
  assert.equal(
    getBufferedRunwaySec({
      currentTime: 5.0,
      buffered: makeTimeRanges([[1.0, 4.0]]),
    }),
    0,
  );
});

test("createPlayerController configures v1.8.2 liveSync, gates MPEG-TS pre-roll, aligns leading gap, and configures HLS", async () => {
  const dom = createPlayerDom();
  const { elVideo } = dom.els;
  elVideo.currentTime = 0;
  elVideo.buffered = makeTimeRanges([]);
  let videoPlayCalls = 0;
  elVideo.play = () => {
    videoPlayCalls += 1;
    elVideo.paused = false;
    return Promise.resolve();
  };

  let nextTimerId = 1;
  const intervals = new Map();
  const timeouts = new Map();
  const clearedIntervals = [];
  const clearedTimeouts = [];
  const createdMpegtsConfigs = [];
  let mpegtsPlayCalls = 0;
  let lastHlsInstance = null;
  const FakeHls = createFakeHlsClass({
    onCreate(inst) {
      lastHlsInstance = inst;
    },
  });

  const origSetInterval = globalThis.setInterval;
  const origClearInterval = globalThis.clearInterval;
  const origSetTimeout = globalThis.setTimeout;
  const origClearTimeout = globalThis.clearTimeout;

  globalThis.setInterval = (fn, ms) => {
    const id = nextTimerId++;
    intervals.set(id, { fn, ms });
    return id;
  };
  globalThis.clearInterval = (id) => {
    clearedIntervals.push(id);
    intervals.delete(id);
  };
  globalThis.setTimeout = (fn, ms) => {
    const id = nextTimerId++;
    timeouts.set(id, { fn, ms });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    clearedTimeouts.push(id);
    timeouts.delete(id);
  };

  try {
    const state = {
      channels: [
        makePlayerChannel(),
        makePlayerChannel({
          chno: 1108,
          sd_chno: 108,
          name: "RDS",
          callsign: "RDS",
          category_id: "2",
          category_name: "Sports",
          quality_tier: "FHD",
          epg_id: "RDS.ca",
        }),
      ],
      filteredChannels: [],
      activeChannel: null,
      streamMode: "mpegts",
      timezone: "UTC",
    };

    await withPlayerGlobals(
      {
        window: {
          location: { origin: "http://bellhop.local:8080" },
          mpegts: {
            Events: { ERROR: "error" },
            isSupported: () => true,
            createPlayer(_source, config) {
              createdMpegtsConfigs.push(config);
              return {
                attachMediaElement() {},
                on() {},
                load() {},
                play() {
                  mpegtsPlayCalls += 1;
                  return elVideo.play();
                },
                pause() {},
                unload() {},
                detachMediaElement() {},
                destroy() {},
              };
            },
          },
          Hls: FakeHls,
        },
        document: {
          activeElement: null,
          fullscreenElement: null,
          pictureInPictureElement: null,
          body: { style: { overflow: "" } },
          querySelectorAll: () => [],
        },
        fetch: async () => ({
          ok: true,
          status: 200,
          json: async () => ({ programs: [] }),
        }),
      },
      async () => {
        const ctrl = dom.createController({ pageClientId: "tab-sync", state });

        // 1. Verify v1.8.2 config & delayed playback while runway < 1.8s (even on canplay)
        ctrl.openChannelOverlay(1101);
        assert.deepEqual(createdMpegtsConfigs[0], {
          enableWorker: true,
          enableStashBuffer: true,
          stashInitialSize: MPEGTS_STASH_INITIAL_BYTES,
          liveSync: true,
          liveSyncMaxLatency: 8.0,
          liveSyncTargetLatency: 4.0,
          liveSyncPlaybackRate: 1.05,
          liveBufferLatencyChasing: true,
          liveBufferLatencyMaxLatency: 25.0,
          liveBufferLatencyMinRemain: 5.0,
          autoCleanupSourceBuffer: true,
          autoCleanupMaxBackwardDuration: 60,
          autoCleanupMinBackwardDuration: 30,
        });
        assert.equal(mpegtsPlayCalls, 0);
        assert.equal(videoPlayCalls, 0);
        assert.equal(intervals.size, 1);
        assert.equal([...intervals.values()][0].ms, MPEGTS_PREROLL_POLL_MS);
        assert.equal(timeouts.size, 1);
        assert.equal([...timeouts.values()][0].ms, MPEGTS_PREROLL_TIMEOUT_MS);

        elVideo.buffered = makeTimeRanges([[1.4, 2.5]]); // 1.1s < 1.8s
        elVideo.dispatch("canplay");
        elVideo.dispatch("progress");
        assert.equal(mpegtsPlayCalls, 0);
        assert.equal(videoPlayCalls, 0);

        // 2. Once buffered reaches >= 1.8s, align currentTime to buffered.start(0) and play()
        elVideo.buffered = makeTimeRanges([[1.4, 3.25]]); // 1.85s >= 1.8s
        elVideo.dispatch("loadeddata");
        assert.equal(elVideo.currentTime, 1.4);
        assert.equal(mpegtsPlayCalls, 1);
        assert.equal(intervals.size, 0);
        assert.equal(timeouts.size, 0);

        elVideo.dispatch("playing");
        elVideo.pause();
        elVideo.dispatch("canplay");
        assert.equal(videoPlayCalls, 1); // manual pause not overridden after playback starts

        // 3a. Fallback timeout starts playback if buffer stays < 1.8s
        elVideo.currentTime = 0;
        elVideo.buffered = makeTimeRanges([[0.5, 1.1]]); // 0.6s < 1.8s
        ctrl.openChannelOverlay(1108);
        assert.equal(mpegtsPlayCalls, 1);
        assert.equal(timeouts.size, 1);
        const timeoutEntry = [...timeouts.values()][0];
        timeoutEntry.fn();
        assert.equal(elVideo.currentTime, 0.5);
        assert.equal(mpegtsPlayCalls, 2);
        assert.equal(intervals.size, 0);

        // 3b. destroyActivePlayers cancels pending timers and neutralizes stale callbacks
        elVideo.currentTime = 0;
        elVideo.buffered = makeTimeRanges([]);
        ctrl.openChannelOverlay(1101);
        assert.equal(intervals.size, 1);
        assert.equal(timeouts.size, 1);
        const stalePollFn = [...intervals.values()][0].fn;
        const staleTimeoutFn = [...timeouts.values()][0].fn;
        ctrl.destroyActivePlayers(false);
        assert.equal(intervals.size, 0);
        assert.equal(timeouts.size, 0);
        assert.ok(clearedIntervals.length >= 2);
        assert.ok(clearedTimeouts.length >= 2);
        elVideo.buffered = makeTimeRanges([[0, 5.0]]);
        stalePollFn();
        staleTimeoutFn();
        assert.equal(mpegtsPlayCalls, 2);

        // 4. HLS mode uses standard IPTV live buffering without LL-HLS mode
        state.streamMode = "hls";
        ctrl.openChannelOverlay(1108);
        assert.deepEqual(lastHlsInstance.config, {
          lowLatencyMode: false,
          maxBufferLength: 30,
          liveBackBufferLength: 30,
        });
        await ctrl.closeOverlay();
      },
    );
  } finally {
    globalThis.setInterval = origSetInterval;
    globalThis.clearInterval = origClearInterval;
    globalThis.setTimeout = origSetTimeout;
    globalThis.clearTimeout = origClearTimeout;
  }
});

test("createPlayerController targets video element for fullscreen, supports WebKit exit, and exits on fatal errors", async () => {
  const dom = createPlayerDom();
  const { elVideo, elPlayerStage } = dom.els;
  let videoFsReqCount = 0;
  let stageFsReqCount = 0;
  let stdExitCount = 0;
  let webkitDocExitCount = 0;
  let webkitVideoEnterCount = 0;
  let webkitVideoExitCount = 0;
  let lastHlsInstance = null;
  const FakeHls = createFakeHlsClass({
    onCreate(inst) {
      lastHlsInstance = inst;
    },
  });

  elVideo.requestFullscreen = async () => {
    videoFsReqCount += 1;
    globalThis.document.fullscreenElement = elVideo;
  };
  elPlayerStage.requestFullscreen = async () => {
    stageFsReqCount += 1;
    globalThis.document.fullscreenElement = elPlayerStage;
  };

  const state = {
    channels: [
      makePlayerChannel({
        chno: 1108,
        sd_chno: 108,
        name: "RDS",
        callsign: "RDS",
        category_id: "2",
        category_name: "Sports",
        quality_tier: "FHD",
        epg_id: "RDS.ca",
      }),
    ],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "hls",
    timezone: "UTC",
  };

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: { isSupported: () => false },
        Hls: FakeHls,
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        webkitFullscreenElement: null,
        exitFullscreen: async () => {
          stdExitCount += 1;
          globalThis.document.fullscreenElement = null;
        },
        webkitExitFullscreen: async () => {
          webkitDocExitCount += 1;
          globalThis.document.webkitFullscreenElement = null;
        },
        body: { style: { overflow: "" } },
        querySelectorAll: () => [],
      },
      fetch: async () => ({
        ok: true,
        status: 200,
        json: async () => ({ programs: [] }),
      }),
    },
    async () => {
      const ctrl = dom.createController({ pageClientId: "tab-fs", state });
      ctrl.openChannelOverlay(1108);

      // 1. Standard Fullscreen API prefers elVideo over elPlayerStage and exits via document.exitFullscreen()
      await ctrl.toggleFullscreen();
      assert.equal(videoFsReqCount, 1);
      assert.equal(stageFsReqCount, 0);
      assert.equal(globalThis.document.fullscreenElement, elVideo);
      await ctrl.toggleFullscreen();
      assert.equal(stdExitCount, 1);
      assert.equal(globalThis.document.fullscreenElement, null);

      // 2. Fatal HLS error while fullscreen is active automatically exits fullscreen
      await ctrl.toggleFullscreen();
      assert.equal(globalThis.document.fullscreenElement, elVideo);
      lastHlsInstance.emit(FakeHls.Events.ERROR, {
        fatal: true,
        details: "manifestLoadError",
      });
      await new Promise((r) => setTimeout(r, 0));
      assert.equal(stdExitCount, 2);
      assert.equal(globalThis.document.fullscreenElement, null);

      // 3. WebKit iOS video fullscreen enter & exit via webkitDisplayingFullscreen / webkitExitFullscreen
      delete elVideo.requestFullscreen;
      elVideo.webkitDisplayingFullscreen = false;
      elVideo.webkitEnterFullscreen = () => {
        webkitVideoEnterCount += 1;
        elVideo.webkitDisplayingFullscreen = true;
      };
      elVideo.webkitExitFullscreen = () => {
        webkitVideoExitCount += 1;
        elVideo.webkitDisplayingFullscreen = false;
      };

      await ctrl.toggleFullscreen();
      assert.equal(webkitVideoEnterCount, 1);
      assert.equal(elVideo.webkitDisplayingFullscreen, true);
      await ctrl.toggleFullscreen();
      assert.equal(webkitVideoExitCount, 1);
      assert.equal(elVideo.webkitDisplayingFullscreen, false);

      // 4. document.webkitFullscreenElement exits via document.webkitExitFullscreen()
      globalThis.document.webkitFullscreenElement = elVideo;
      await ctrl.toggleFullscreen();
      assert.equal(webkitDocExitCount, 1);
      assert.equal(globalThis.document.webkitFullscreenElement, null);

      await ctrl.closeOverlay();
    },
  );
});

test("createPlayerController renders shared program details and supports clickable guide selection without re-tuning", async () => {
  const dom = createPlayerDom();
  const { elPlayerNowTitle, elPlayerProgramBody, elPlayerUpcomingList } = dom.els;

  const nowSec = Math.floor(Date.now() / 1000);
  const liveProg = {
    title: "Live Hockey",
    sub_title: "Finals Game 1",
    description: "Initial live hockey description.",
    category: "Sports, Hockey",
    episode_num: "S04E02",
    air_date: "2026-12-14",
    rating: "TV-PG",
    is_new: true,
    is_live_airing: true,
    start_timestamp: nowSec - 600,
    stop_timestamp: nowSec + 1200,
  };
  const nextProgInitial = {
    title: "Late Night Film",
    description: "Short initial synopsis.",
    category: "Movies",
    air_date: "1999",
    start_timestamp: nowSec + 1200,
    stop_timestamp: nowSec + 4800,
  };
  const ch2Live = {
    title: "News Tonight",
    description: "Evening headlines.",
    category: "News",
    start_timestamp: nowSec - 300,
    stop_timestamp: nowSec + 1500,
  };

  const state = {
    channels: [
      makePlayerChannel({
        chno: 1101,
        sd_chno: 101,
        name: "TSN 1",
        callsign: "TSN1",
        category_id: "2",
        category_name: "Sports",
        language: "en",
        quality_tier: "FHD",
        epg_id: "TSN1.ca",
        now_playing: liveProg,
        up_next: nextProgInitial,
        schedule: [liveProg, nextProgInitial],
      }),
      makePlayerChannel({
        chno: 1108,
        sd_chno: 108,
        name: "CBC News",
        callsign: "CBCN",
        category_id: "3",
        category_name: "News",
        language: "fr",
        quality_tier: "HD",
        epg_id: "CBCN.ca",
        now_playing: ch2Live,
        schedule: [ch2Live],
      }),
    ],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "mpegts",
    timezone: "UTC",
  };

  const createdMpegtsUrls = [];
  const epgFetchUrls = [];
  let resolveDeferredEpg = null;

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: {
          Events: { ERROR: "error" },
          isSupported: () => true,
          createPlayer(mediaDataSource) {
            createdMpegtsUrls.push(mediaDataSource.url);
            return {
              attachMediaElement() {},
              on() {},
              load() {},
              play: () => Promise.resolve(),
              pause() {},
              unload() {},
              detachMediaElement() {},
              destroy() {},
            };
          },
        },
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        pictureInPictureElement: null,
        body: { style: { overflow: "" } },
        querySelectorAll: () => [],
      },
      fetch: (url, init = {}) => {
        if ((init.method || "GET") === "GET" && String(url).includes("/api/epg/1101")) {
          epgFetchUrls.push(String(url));
          return new Promise((resolve) => {
            resolveDeferredEpg = () =>
              resolve({
                ok: true,
                status: 200,
                json: async () => ({
                  programs: [
                    liveProg,
                    {
                      ...nextProgInitial,
                      description: "Enriched extended movie synopsis.",
                      category: "Sci-Fi",
                    },
                  ],
                }),
              });
          });
        }
        if ((init.method || "GET") === "GET" && String(url).includes("/api/epg/1108")) {
          epgFetchUrls.push(String(url));
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => ({ programs: [ch2Live] }),
          });
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
      },
    },
    async () => {
      const ctrl = dom.createController({ pageClientId: "tab-guide", state });

      // 1. Opening channel renders shared detail layout and clickable schedule buttons (NOW + upcoming)
      ctrl.openChannelOverlay(1101);
      assert.equal(createdMpegtsUrls.length, 1);
      assert.equal(elPlayerNowTitle.textContent, "Live Hockey");
      assert.ok(elPlayerProgramBody.innerHTML.includes("program-badges"));
      assert.ok(elPlayerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(elPlayerProgramBody.innerHTML.includes(">LIVE</span>"));
      assert.ok(elPlayerProgramBody.innerHTML.includes(">NEW</span>"));
      assert.ok(elPlayerProgramBody.innerHTML.includes(">S04E02</span>"));
      assert.ok(elPlayerProgramBody.innerHTML.includes(">TV-PG</span>"));
      assert.ok(elPlayerProgramBody.innerHTML.includes("program-schedule-block"));
      assert.ok(elPlayerProgramBody.innerHTML.includes("progress-fill"));
      assert.ok(
        elPlayerProgramBody.innerHTML.includes("Initial live hockey description."),
      );
      assert.ok(elPlayerProgramBody.innerHTML.includes("program-meta-grid"));
      assert.ok(
        elPlayerUpcomingList.innerHTML.includes(
          'class="upcoming-item is-selected is-live" data-guide-idx="0" aria-pressed="true"',
        ),
      );
      assert.ok(
        elPlayerUpcomingList.innerHTML.includes(
          'class="upcoming-item" data-guide-idx="1" aria-pressed="false"',
        ),
      );

      // 2. Clicking upcoming entry switches detail box without re-tuning video
      await elPlayerUpcomingList.dispatch("click", {
        target: {
          dataset: { guideIdx: "1" },
          closest: (sel) => (sel === "[data-guide-idx]" ? { dataset: { guideIdx: "1" } } : null),
        },
      });
      assert.equal(elPlayerNowTitle.textContent, "Late Night Film");
      assert.ok(!elPlayerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(!elPlayerProgramBody.innerHTML.includes("progress-fill"));
      assert.ok(elPlayerProgramBody.innerHTML.includes("Short initial synopsis."));
      assert.ok(
        elPlayerUpcomingList.innerHTML.includes(
          'class="upcoming-item is-selected" data-guide-idx="1" aria-pressed="true"',
        ),
      );
      assert.equal(createdMpegtsUrls.length, 1);

      // 3. Async /api/epg resolution preserves user's selected upcoming entry and enriches it
      resolveDeferredEpg();
      await new Promise((r) => setTimeout(r, 0));
      assert.equal(elPlayerNowTitle.textContent, "Late Night Film");
      assert.ok(
        elPlayerProgramBody.innerHTML.includes("Enriched extended movie synopsis."),
      );
      assert.ok(elPlayerProgramBody.innerHTML.includes("Sci-Fi"));
      assert.equal(createdMpegtsUrls.length, 1);

      // 4. tickOverlayEpg refreshes detail without triggering an extra /api/epg fetch
      const fetchCountBeforeTick = epgFetchUrls.length;
      ctrl.tickOverlayEpg(nowSec + 60);
      assert.equal(epgFetchUrls.length, fetchCountBeforeTick);
      assert.equal(elPlayerNowTitle.textContent, "Late Night Film");

      // 5. Clicking NOW row (index 0) returns to live program with progress bar
      await elPlayerUpcomingList.dispatch("click", {
        target: {
          closest: (sel) => (sel === "[data-guide-idx]" ? { dataset: { guideIdx: "0" } } : null),
        },
      });
      assert.equal(elPlayerNowTitle.textContent, "Live Hockey");
      assert.ok(elPlayerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(elPlayerProgramBody.innerHTML.includes("progress-fill"));

      ctrl.tickOverlayEpg(nowSec + 600);
      assert.ok(elPlayerProgramBody.innerHTML.includes("width:66.7%"));
      assert.equal(createdMpegtsUrls.length, 1);

      // 6. Switching channels resets guide selection to the new channel's ON NOW show
      ctrl.stepChannel(1);
      assert.equal(elPlayerNowTitle.textContent, "News Tonight");
      assert.ok(elPlayerProgramBody.innerHTML.includes("ON NOW"));
      assert.ok(elPlayerProgramBody.innerHTML.includes(">FR</dd>"));
      assert.equal(createdMpegtsUrls.length, 2);

      await ctrl.closeOverlay();
    },
  );
});

test("createPlayerController transitions smoothly to offline state on 410 in MPEG-TS and HLS", async () => {
  const dom = createPlayerDom();
  const elCloseOfflineBtn = makeEl("close-offline-btn");
  elCloseOfflineBtn.hidden = true;
  const elModeTs = makeEl("mode-ts");
  const elModeHls = makeEl("mode-hls");
  const state = {
    channels: [
      makePlayerChannel({ chno: 501, name: "Example Channel", epg_id: "EXCH.ca" }),
    ],
    filteredChannels: [],
    activeChannel: null,
    streamMode: "mpegts",
    timezone: "UTC",
  };
  let mpegtsErrHandler = null;
  let hlsErrHandler = null;
  let offlineCallbackChannels = [];
  let syncUrlCalls = 0;

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: {
          Events: { ERROR: "error" },
          isSupported: () => true,
          createPlayer() {
            return {
              attachMediaElement() {},
              on(ev, fn) {
                if (ev === "error") mpegtsErrHandler = fn;
              },
              load() {},
              play: () => Promise.resolve(),
              pause() {},
              unload() {},
              detachMediaElement() {},
              destroy() {},
            };
          },
        },
        Hls: class FakeHls {
          static Events = { MANIFEST_PARSED: "parsed", ERROR: "error" };
          static isSupported() {
            return true;
          }
          loadSource() {}
          attachMedia() {}
          destroy() {}
          on(ev, fn) {
            if (ev === "error") hlsErrHandler = fn;
          }
        },
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        pictureInPictureElement: null,
        body: { style: { overflow: "" } },
        getElementById: (id) => (id === "close-offline-btn" ? elCloseOfflineBtn : null),
        querySelectorAll: (sel) => (sel === "[data-mode]" ? [elModeTs, elModeHls] : []),
      },
      fetch: () => Promise.resolve({ ok: true, status: 200, json: async () => ({}) }),
    },
    async () => {
      const offlineCtrl = dom.createController({
        pageClientId: "tab-offline",
        state,
        syncUrlFromState: () => {
          syncUrlCalls += 1;
        },
        onChannelTakenOffline: (ch) => {
          offlineCallbackChannels.push(ch.chno);
        },
      });

      offlineCtrl.openChannelOverlay(501);
      assert.equal(offlineCtrl.isActiveChannelOffline(), false);
      mpegtsErrHandler("NetworkError", "HttpStatusCodeInvalid", { code: 410, msg: "Gone" });

      assert.equal(offlineCtrl.isActiveChannelOffline(), true);
      assert.equal(dom.els.elOverlay.hidden, false);
      assert.equal(dom.els.elPlayerLivePill.textContent, "OFFLINE");
      assert.equal(dom.els.elErrorBox.hidden, false);
      assert.equal(dom.buttons.get("retry-stream-btn").hidden, true);
      assert.equal(dom.buttons.get("switch-mode-btn").hidden, true);
      assert.equal(elCloseOfflineBtn.hidden, false);
      assert.equal(elModeTs.disabled, true);
      assert.equal(elModeHls.disabled, true);
      assert.deepEqual(offlineCallbackChannels, [501]);
      assert.ok(syncUrlCalls >= 2);

      // Reopen in HLS mode and verify HLS 410 response triggers same offline transition.
      state.streamMode = "hls";
      offlineCtrl.openChannelOverlay(501);
      assert.equal(offlineCtrl.isActiveChannelOffline(), false);
      assert.equal(elModeTs.disabled, false);
      assert.equal(elCloseOfflineBtn.hidden, true);
      hlsErrHandler("hlsError", { fatal: true, response: { code: 410, text: "Gone" } });
      assert.equal(offlineCtrl.isActiveChannelOffline(), true);
      assert.equal(dom.els.elPlayerLivePill.textContent, "OFFLINE");
      assert.deepEqual(offlineCallbackChannels, [501, 501]);

      // Clicking Back to Guide closes overlay and resets offline flag.
      await elCloseOfflineBtn.dispatch("click");
      assert.equal(dom.els.elOverlay.hidden, true);
      assert.equal(offlineCtrl.isActiveChannelOffline(), false);
    },
  );
});

test("createPlayerController guards offline controls, handles 502 copy, steps neighbors, and avoids duplicate release", async () => {
  const dom = createPlayerDom();
  const elCloseOfflineBtn = makeEl("close-offline-btn");
  elCloseOfflineBtn.hidden = true;
  const elRefreshFallback = makeEl("refresh-btn");
  elRefreshFallback.isConnected = true;
  elRefreshFallback.getAttribute = () => null;
  elRefreshFallback.closest = () => null;
  let fallbackFocused = 0;
  elRefreshFallback.focus = () => {
    fallbackFocused += 1;
  };
  const elModeTs = makeEl("mode-ts");
  const elModeHls = makeEl("mode-hls");
  const ch10 = makePlayerChannel({ chno: 10, name: "Ten" });
  const ch20 = makePlayerChannel({ chno: 20, name: "Twenty" });
  const ch30 = makePlayerChannel({ chno: 30, name: "Thirty" });
  const state = {
    channels: [ch10, ch20, ch30],
    filteredChannels: [ch10, ch20, ch30],
    activeChannel: null,
    streamMode: "mpegts",
    timezone: "UTC",
  };
  let mpegtsErrHandler = null;
  let hlsErrHandler = null;
  const releaseCalls = [];
  let fullscreenCalls = 0;
  dom.els.elVideo.requestFullscreen = () => {
    fullscreenCalls += 1;
    return Promise.resolve();
  };

  await withPlayerGlobals(
    {
      window: {
        location: { origin: "http://bellhop.local:8080" },
        mpegts: {
          Events: { ERROR: "error" },
          isSupported: () => true,
          createPlayer() {
            return {
              attachMediaElement() {},
              on(ev, fn) {
                if (ev === "error") mpegtsErrHandler = fn;
              },
              load() {},
              play: () => Promise.resolve(),
              pause() {},
              unload() {},
              detachMediaElement() {},
              destroy() {},
            };
          },
        },
        Hls: class FakeHls {
          static Events = { MANIFEST_PARSED: "parsed", ERROR: "error" };
          static isSupported() {
            return true;
          }
          loadSource() {}
          attachMedia() {}
          destroy() {}
          on(ev, fn) {
            if (ev === "error") hlsErrHandler = fn;
          }
        },
      },
      document: {
        activeElement: null,
        fullscreenElement: null,
        pictureInPictureElement: null,
        body: { style: { overflow: "" } },
        getElementById: (id) => {
          if (id === "close-offline-btn") return elCloseOfflineBtn;
          if (id === "refresh-btn") return elRefreshFallback;
          return null;
        },
        querySelectorAll: (sel) => (sel === "[data-mode]" ? [elModeTs, elModeHls] : []),
      },
      fetch: (url) => {
        if (String(url).startsWith("/api/tuner/release")) {
          releaseCalls.push(String(url));
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
      },
    },
    async () => {
      const ctrl = dom.createController({
        pageClientId: "tab-guards",
        state,
      });

      // 502 error message in MPEG-TS and HLS.
      ctrl.openChannelOverlay(20);
      mpegtsErrHandler("NetworkError", "HttpStatusCodeInvalid", { code: 502 });
      assert.ok(dom.els.elErrorText.textContent.includes("Retry"));
      assert.ok(dom.els.elErrorText.textContent.includes("HLS"));

      state.streamMode = "hls";
      ctrl.openChannelOverlay(20);
      hlsErrHandler("hlsError", { fatal: true, response: { code: 502 } });
      assert.ok(dom.els.elErrorText.textContent.includes("MPEG-TS"));

      // Transition to offline: disables fullscreen/pip/mode & blocks late playing/error/fullscreen/dblclick.
      ctrl.markActiveChannelOffline("Channel gone");
      assert.equal(releaseCalls.length, 1);
      assert.equal(dom.buttons.get("fullscreen-btn").disabled, true);
      assert.equal(dom.buttons.get("pip-btn").disabled, true);

      dom.els.elVideo.dispatch("playing");
      assert.equal(dom.els.elPlayerLivePill.textContent, "OFFLINE");
      mpegtsErrHandler("NetworkError", "late", { code: 500 });
      assert.equal(dom.els.elPlayerLivePill.textContent, "OFFLINE");
      await ctrl.toggleFullscreen();
      dom.els.elPlayerStage.dispatch("dblclick");
      assert.equal(fullscreenCalls, 0);

      // stepChannel skips offline channel 20 even while still in pool.
      ctrl.stepChannel(1);
      assert.equal(state.activeChannel?.chno, 30);

      // Mark 20 offline after it is removed from pool -> nearest neighbor with wraparound.
      state.activeChannel = ch20;
      state.channels = [ch10, ch30];
      state.filteredChannels = [ch10, ch30];
      ctrl.markActiveChannelOffline("Removed");
      ctrl.stepChannel(-1);
      assert.equal(state.activeChannel?.chno, 10);

      // Closing offline overlay skips duplicate release beacon & focuses fallback control.
      const releasesBeforeClose = releaseCalls.length;
      ctrl.markActiveChannelOffline("Closing offline");
      assert.equal(releaseCalls.length, releasesBeforeClose + 1);
      await ctrl.closeOverlay();
      assert.equal(releaseCalls.length, releasesBeforeClose + 1);
      assert.ok(fallbackFocused >= 1);

      // Subchannel neighbor stepping follows dial order when active channel is removed.
      const ch2_2 = makePlayerChannel({ chno: 1000202, channel_number: "2.2", name: "Two Two" });
      const ch5 = makePlayerChannel({ chno: 5, channel_number: "5", name: "Five" });
      const ch7_1 = makePlayerChannel({ chno: 1000701, channel_number: "7.1", name: "Seven One" });
      state.activeChannel = ch2_2;
      state.channels = [ch5, ch7_1];
      state.filteredChannels = [ch5, ch7_1];
      ctrl.markActiveChannelOffline("Subchannel removed");
      ctrl.stepChannel(1);
      assert.equal(state.activeChannel?.channel_number, "5");
      state.activeChannel = ch2_2;
      ctrl.markActiveChannelOffline("Subchannel removed");
      ctrl.stepChannel(-1);
      assert.equal(state.activeChannel?.channel_number, "7.1");
    },
  );
});
