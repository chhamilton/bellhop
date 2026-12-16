/**
 * Unit tests for Bellhop's pure ES module guide logic (`guide_logic.js`).
 *
 * Exercises HTML escaping, badge/initials helpers, live EPG schedule window
 * progression & boundary detection, category-relative filter counts, and URL state
 * round-tripping.
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_UPDATE_CHECK_INTERVAL_MS,
  MAX_PLAYER_GUIDE_ENTRIES,
  TIMELINE_STICKY_COL_DEFAULT_PX,
  buildPlayerGuideEntries,
  buildUrlQueryString,
  computeCategorySummaries,
  computeProgramProgressPct,
  computeTimelineGeometry,
  createLineupUpdatePoller,
  escapeHtml,
  formatAirDateMeta,
  formatChannelParam,
  formatDurationMinutes,
  formatProgramDate,
  formatProgramSubtitle,
  formatTime,
  formatTimeRange,
  groupChannelsByCategory,
  hasEpgUpdated,
  hasLineupUpdated,
  isProgramLive,
  isValidTimezone,
  makeInitials,
  matchesCategory,
  matchesSecondaryFilters,
  parseChannelParam,
  parseUrlState,
  programKey,
  qualityBadgeClass,
  refreshScheduleWindows,
  resolveBrowserTimezone,
  resolveDisplayTimezone,
  resolveSelectedProgramIndex,
} from "../../src/bellhop/web/static/guide_logic.js";

test("escapeHtml, makeInitials, and qualityBadgeClass format safely", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(""), "");
  assert.equal(
    escapeHtml(`O'Connor & <script>"alert"</script>`),
    "O&#39;Connor &amp; &lt;script&gt;&quot;alert&quot;&lt;/script&gt;",
  );

  assert.equal(makeInitials("RDS (Montréal)"), "R");
  assert.equal(makeInitials("ICI Radio Canada (Montréal)"), "IRC");
  assert.equal(makeInitials("CTV News Channel HD"), "CNC");
  assert.equal(makeInitials(""), "T");

  assert.equal(qualityBadgeClass("4K"), "q-4k");
  assert.equal(qualityBadgeClass("fhd"), "q-fhd");
  assert.equal(qualityBadgeClass("HD"), "q-hd");
  assert.equal(qualityBadgeClass("SD"), "");
  assert.equal(TIMELINE_STICKY_COL_DEFAULT_PX, 255);
});

test("refreshScheduleWindows updates progress_pct and detects boundary crossings", () => {
  const channels = [
    {
      chno: 1108,
      sd_chno: 108,
      name: "RDS",
      callsign: "RDS",
      category_id: "2",
      category_name: "Sports",
      logo: "",
      quality_tier: "FHD",
      epg_id: "rds.ca",
      stream_path: "/api/stream/1108.ts",
      hls_path: "/api/hls/1108/index.m3u8",
      now_playing: {
        title: "Hockey",
        start_timestamp: 1000,
        stop_timestamp: 2000,
        progress_pct: 10,
      },
      up_next: null,
      schedule: [
        {
          title: "Hockey",
          start_timestamp: 1000,
          stop_timestamp: 2000,
        },
        {
          title: "Sports 30",
          start_timestamp: 2000,
          stop_timestamp: 3800,
        },
      ],
    },
  ];

  // Advancing within the same program updates progress_pct in-place without boundary crossing.
  const crossedMidShow = refreshScheduleWindows(channels, 1500);
  assert.equal(crossedMidShow, false);
  assert.equal(channels[0].now_playing.title, "Hockey");
  assert.equal(channels[0].now_playing.progress_pct, 50);
  assert.equal(channels[0].up_next.title, "Sports 30");

  // Crossing stop_timestamp flips boundaryCrossed === true and advances now_playing.
  const crossedNextShow = refreshScheduleWindows(channels, 2450);
  assert.equal(crossedNextShow, true);
  assert.equal(channels[0].now_playing.title, "Sports 30");
  assert.equal(channels[0].now_playing.progress_pct, 25);
  assert.equal(channels[0].up_next, null);
});

test("computeCategorySummaries and groupChannelsByCategory preserve category-relative counts", () => {
  const categories = [
    { category_id: "1", category_name: "News" },
    { category_id: "2", category_name: "Sports" },
    { category_id: "3", category_name: "Movies" },
  ];
  const channels = [
    {
      chno: 1001,
      sd_chno: null,
      name: "CBC News",
      callsign: "CBCNN",
      category_id: "1",
      category_name: "News",
      now_playing: { title: "The National", start_timestamp: 0, stop_timestamp: 100 },
      up_next: null,
      schedule: [],
    },
    {
      chno: 1002,
      sd_chno: null,
      name: "CPAC",
      callsign: "CPAC",
      category_id: "1",
      category_name: "News",
      now_playing: null,
      up_next: null,
      schedule: [],
    },
    {
      chno: 1108,
      sd_chno: 108,
      name: "RDS",
      callsign: "RDS",
      category_id: "2",
      category_name: "Sports",
      now_playing: { title: "Canadiens", start_timestamp: 0, stop_timestamp: 100 },
      up_next: null,
      schedule: [],
    },
    {
      chno: 108,
      sd_chno: null,
      is_duplicate: true,
      name: "RDS SD",
      callsign: "RDS",
      category_id: "2",
      category_name: "Sports",
      now_playing: { title: "Canadiens", start_timestamp: 0, stop_timestamp: 100 },
      up_next: null,
      schedule: [],
    },
  ];

  // Unfiltered badges exclude duplicates in All Distinct & semantic groups,
  // while Full Lineup ("all") includes all dial slots.
  const unfiltered = computeCategorySummaries(
    categories,
    channels,
    "distinct",
    false,
    "",
  );
  assert.equal(unfiltered[0].category_id, "distinct");
  assert.equal(unfiltered[0].badge, "3");
  assert.equal(unfiltered[0].countClass, "cat-count");
  assert.equal(unfiltered[1].category_id, "all");
  assert.equal(unfiltered[1].badge, "4");
  assert.equal(unfiltered[2].badge, "2");
  assert.equal(unfiltered[3].badge, "1");
  assert.equal(unfiltered[4].badge, "0");
  assert.equal(unfiltered[4].isEmpty, true);
  assert.equal(unfiltered[4].countClass, "cat-count is-empty");

  assert.equal(matchesCategory(channels[3], "all"), true);
  assert.equal(matchesCategory(channels[3], "distinct"), false);
  assert.equal(matchesCategory(channels[3], "2"), false);

  // With EPG-only filter active AND Sports selected, News still reports 1/2 matched!
  const filtered = computeCategorySummaries(categories, channels, "2", true, "");
  assert.equal(filtered[0].badge, "2/3");
  assert.equal(filtered[0].countClass, "cat-count is-matched");
  assert.equal(filtered[1].badge, "3/4");
  assert.equal(filtered[2].badge, "1/2");
  assert.equal(filtered[3].badge, "1/1");
  assert.equal(filtered[3].isActive, true);
  assert.equal(filtered[4].badge, "0/0");
  assert.equal(filtered[4].countClass, "cat-count is-empty");

  const groups = groupChannelsByCategory(
    channels.filter((c) => !c.is_duplicate),
    categories,
  );
  assert.deepEqual(
    groups.map((g) => [g.category_id, g.channels.length]),
    [
      ["1", 2],
      ["2", 1],
    ],
  );
});

test("parseUrlState, buildUrlQueryString, and computeTimelineGeometry round-trip cleanly", () => {
  const categories = [
    { category_id: "1", category_name: "News" },
    { category_id: "2", category_name: "Sports" },
  ];

  const parsed = parseUrlState(
    "?cat=Sports&epg=1&q= RDS &view=timeline&offset=-60&mode=hls&ch=1108",
    "",
    categories,
  );
  assert.deepEqual(parsed, {
    lineup: "",
    selectedCategory: "2",
    hideEmptyGuide: true,
    searchRaw: " RDS ",
    searchQuery: "rds",
    viewMode: "grid",
    timelineOffsetSec: -3600,
    streamMode: "hls",
    pendingChannel: 1108,
  });

  const qs = buildUrlQueryString({
    selectedCategory: parsed.selectedCategory,
    hideEmptyGuide: parsed.hideEmptyGuide,
    searchRaw: parsed.searchRaw,
    viewMode: parsed.viewMode,
    timelineOffsetSec: parsed.timelineOffsetSec,
    streamMode: parsed.streamMode,
    activeChno: parsed.pendingChannel,
  });
  assert.equal(qs, "cat=2&epg=1&q=RDS&view=timeline&offset=-60&mode=hls&ch=1108");

  // Multi-lineup & fractional broadcast subchannel deep-link round-trip
  assert.equal(parseChannelParam("206.1"), 1020601);
  assert.equal(parseChannelParam("206.0"), null);
  assert.equal(
    formatChannelParam({ chno: 1020601, channel_number: "206.1" }),
    "206.1",
  );
  assert.equal(
    formatChannelParam({ chno: 1020601, channel_number: "206-1" }),
    "206.1",
  );
  const subParsed = parseUrlState("?lineup=ota_east&ch=206.1", "", categories);
  assert.equal(subParsed.lineup, "ota_east");
  assert.equal(subParsed.selectedCategory, "distinct");
  assert.equal(subParsed.pendingChannel, 1020601);
  assert.equal(
    parseUrlState("?cat=all", "", categories).selectedCategory,
    "all",
  );
  assert.equal(
    buildUrlQueryString({
      lineup: "ota_east",
      selectedCategory: "all",
      hideEmptyGuide: false,
      searchRaw: "",
      viewMode: "cards",
      timelineOffsetSec: 0,
      streamMode: "mpegts",
      activeChannel: { chno: 1020601, channel_number: "206.1" },
    }),
    "lineup=ota_east&cat=all&ch=206.1",
  );
  assert.equal(
    buildUrlQueryString({
      lineup: "ota_east",
      selectedCategory: "distinct",
      hideEmptyGuide: false,
      searchRaw: "",
      viewMode: "cards",
      timelineOffsetSec: 0,
      streamMode: "mpegts",
      activeChannel: { chno: 1020601, channel_number: "206.1" },
    }),
    "lineup=ota_east&ch=206.1",
  );
  assert.equal(
    buildUrlQueryString({
      lineup: "default",
      selectedCategory: "distinct",
      hideEmptyGuide: false,
      searchRaw: "",
      viewMode: "cards",
      timelineOffsetSec: 0,
      streamMode: "mpegts",
      activeChno: null,
    }),
    "",
  );

  // Legacy hash fallback (#cat=1&epg=only) still parses when search string is empty.
  const fromHash = parseUrlState("", "#cat=1&epg=only", categories);
  assert.equal(fromHash.selectedCategory, "1");
  assert.equal(fromHash.hideEmptyGuide, true);

  const geom = computeTimelineGeometry(3700, 0);
  assert.equal(geom.windowStart, 3600);
  assert.equal(geom.windowEnd, 3600 + 8 * 1800);
  assert.equal(geom.trackWidthPx, 1920);
  assert.equal(geom.showNowLine, true);
});

test("createLineupUpdatePoller checks lightweight timestamp and only reloads when changed", async () => {
  assert.equal(DEFAULT_UPDATE_CHECK_INTERVAL_MS, 60000);
  assert.equal(hasLineupUpdated(null, 1700000000.1), false);
  assert.equal(hasLineupUpdated(1700000000.1, 1700000000.1), false);
  assert.equal(hasLineupUpdated(1700000000.1, 1700000002.5), true);

  let clientKnownTs = 1700000000.123;
  let serverTs = 1700000000.123;
  let healthChecks = 0;
  let fullReloads = 0;
  let scheduledTick = null;
  let scheduledInterval = 0;
  let clearedTimerId = null;

  const poller = createLineupUpdatePoller({
    intervalMs: 60000,
    getKnownUpdatedAt: () => clientKnownTs,
    fetchHealth: async () => {
      healthChecks += 1;
      return {
        lineup_updated_at: serverTs,
        epg_status: { refreshing: false },
      };
    },
    onUpdateDetected: async (health) => {
      fullReloads += 1;
      clientKnownTs = health.lineup_updated_at;
    },
    setIntervalFn: (cb, ms) => {
      scheduledTick = cb;
      scheduledInterval = ms;
      return 42;
    },
    clearIntervalFn: (id) => {
      clearedTimerId = id;
    },
  });

  poller.start();
  assert.equal(scheduledInterval, 60000);
  assert.ok(typeof scheduledTick === "function");

  // Unchanged server timestamp -> lightweight check returns false, 0 full reloads!
  assert.equal(await poller.checkNow(), false);
  assert.equal(healthChecks, 1);
  assert.equal(fullReloads, 0);

  // Server updates catalog/lineup -> timestamp advances -> triggers exactly 1 full reload!
  serverTs = 1700000060.789;
  assert.equal(await poller.checkNow(), true);
  assert.equal(healthChecks, 2);
  assert.equal(fullReloads, 1);
  assert.equal(clientKnownTs, 1700000060.789);

  // Next minute tick with no further changes -> 0 additional full reloads!
  assert.equal(await poller.checkNow(), false);
  assert.equal(healthChecks, 3);
  assert.equal(fullReloads, 1);

  poller.stop();
  assert.equal(clearedTimerId, 42);
});

test("createLineupUpdatePoller triggers reload when epg_status.last_updated advances", async () => {
  assert.equal(hasEpgUpdated(null, null), false);
  assert.equal(hasEpgUpdated(null, 0), false);
  assert.equal(hasEpgUpdated(1700000100, 1700000100), false);
  assert.equal(hasEpgUpdated(null, 1700000100), true);
  assert.equal(hasEpgUpdated(1700000100, 1700000200), true);

  let clientKnownTs = null;
  let clientKnownEpg = null;
  let serverLineupTs = 1700000000.0;
  let serverEpgTs = 1700000100;
  let reloads = 0;

  const poller = createLineupUpdatePoller({
    getKnownUpdatedAt: () => clientKnownTs,
    getKnownEpgUpdatedAt: () => clientKnownEpg,
    fetchHealth: async () => ({
      lineup_updated_at: serverLineupTs,
      epg_status: { last_updated: serverEpgTs, refreshing: false },
    }),
    onHealthChecked: (health) => {
      clientKnownEpg = health.epg_status?.last_updated ?? null;
    },
    onUpdateDetected: async () => {
      reloads += 1;
    },
  });

  // Before initial lineup load (`clientKnownTs === null`), do not trigger reload.
  assert.equal(await poller.checkNow(), false);
  assert.equal(reloads, 0);

  // Simulate initial lineup load completed.
  clientKnownTs = serverLineupTs;
  assert.equal(await poller.checkNow(), false);
  assert.equal(reloads, 0);

  // External EPG-only update advances `last_updated` without changing lineup ts.
  serverEpgTs = 1700000250;
  assert.equal(await poller.checkNow(), true);
  assert.equal(reloads, 1);

  // Next tick with same EPG timestamp does not reload again.
  assert.equal(await poller.checkNow(), false);
  assert.equal(reloads, 1);
});

test("timezone helpers prefer browser timezone, honor override, and fall back safely", () => {
  assert.equal(isValidTimezone("America/Los_Angeles"), true);
  assert.equal(isValidTimezone("UTC"), true);
  assert.equal(isValidTimezone(""), false);
  assert.equal(isValidTimezone(null), false);
  assert.equal(isValidTimezone("Not/A_Zone"), false);

  assert.equal(typeof resolveBrowserTimezone(), "string");
  assert.equal(
    resolveDisplayTimezone({
      browserTimezone: "America/Los_Angeles",
      fallbackTimezone: "UTC",
    }),
    "America/Los_Angeles",
  );
  assert.equal(
    resolveDisplayTimezone({
      preferredTimezone: "Europe/Paris",
      browserTimezone: "America/Los_Angeles",
      fallbackTimezone: "UTC",
    }),
    "Europe/Paris",
  );
  assert.equal(
    resolveDisplayTimezone({
      preferredTimezone: "Not/A_Zone",
      browserTimezone: "",
      fallbackTimezone: "America/New_York",
    }),
    "America/New_York",
  );
  assert.equal(
    resolveDisplayTimezone({
      preferredTimezone: "",
      browserTimezone: "Not/A_Zone",
      fallbackTimezone: "",
    }),
    "UTC",
  );

  // 2024-01-01T12:00:00Z -> 12:00 UTC / 07:00 America/Toronto (EST)
  assert.equal(formatTime(1704110400, "UTC"), "12:00");
  assert.equal(formatTime(1704110400, "America/Toronto"), "07:00");
  assert.match(formatTime(1704110400, ""), /^\d{2}:\d{2}$/);
});

test("program detail formatting helpers deduplicate episode/year metadata cleanly", () => {
  assert.equal(
    formatProgramSubtitle("S02E05 · Multiple Sclerosis", "S02E05", "2020-11-06"),
    "Multiple Sclerosis",
  );
  assert.equal(
    formatProgramSubtitle("s02e05: Part Two", "S02E05", "2020-11-06"),
    "Part Two",
  );
  assert.equal(formatProgramSubtitle("S02E05", "S02E05", ""), "");
  assert.equal(formatProgramSubtitle("2008", "", "2008"), "");
  assert.equal(formatProgramSubtitle("Stand by Your Man", "", ""), "Stand by Your Man");
  assert.equal(formatProgramSubtitle("", "S01E01", ""), "");

  assert.equal(formatDurationMinutes(1000, 1000), "");
  assert.equal(formatDurationMinutes(1000, 2800), "30 min");
  assert.equal(formatDurationMinutes(1000, 4600), "1 hr");
  assert.equal(formatDurationMinutes(1000, 6400), "1 hr 30 min");

  assert.equal(formatProgramDate(0, "UTC"), "");
  assert.ok(formatProgramDate(1704110400, "UTC").includes("Jan"));

  assert.equal(formatAirDateMeta(""), null);
  assert.deepEqual(formatAirDateMeta("2008"), {
    label: "Release Year",
    value: "2008",
  });
  assert.deepEqual(formatAirDateMeta("2020-11-06"), {
    label: "Original Air Date",
    value: "2020-11-06",
  });
});

test("canonical program helpers evaluate live windows, progress, guide entries, and selection cleanly", () => {
  const nowSec = 1_704_110_700; // 12:05 UTC on 2024-01-01
  const liveProg = {
    title: "Midday News",
    start_timestamp: nowSec - 300,
    stop_timestamp: nowSec + 900,
  };
  const nextProg = {
    title: "Afternoon Game",
    start_timestamp: nowSec + 900,
    stop_timestamp: nowSec + 4500,
  };
  const zeroStart = {
    title: "Invalid",
    start_timestamp: 0,
    stop_timestamp: nowSec + 500,
  };

  assert.equal(programKey(liveProg), `${liveProg.start_timestamp}:${liveProg.stop_timestamp}:Midday News`);
  assert.equal(isProgramLive(liveProg, nowSec), true);
  assert.equal(isProgramLive(liveProg, liveProg.start_timestamp), true);
  assert.equal(isProgramLive(liveProg, liveProg.stop_timestamp), false);
  assert.equal(isProgramLive(nextProg, nowSec), false);
  assert.equal(isProgramLive(zeroStart, nowSec), false);

  assert.equal(computeProgramProgressPct(liveProg, nowSec), 25);
  assert.equal(computeProgramProgressPct(liveProg, liveProg.start_timestamp - 100), 0);
  assert.equal(computeProgramProgressPct(liveProg, liveProg.stop_timestamp + 100), 100);

  assert.equal(formatTimeRange(1704110400, 1704114000, "UTC"), "12:00–13:00");
  assert.equal(formatTimeRange(1704110400, 0, "UTC"), "12:00");
  assert.equal(formatTimeRange(0, 0, "UTC"), "");

  // Deduplicates nowProgram from future schedule and enforces MAX_PLAYER_GUIDE_ENTRIES
  const manyFuture = Array.from({ length: MAX_PLAYER_GUIDE_ENTRIES + 4 }, (_, i) => ({
    title: `Future ${i}`,
    start_timestamp: nowSec + 1000 + i * 1800,
    stop_timestamp: nowSec + 2800 + i * 1800,
  }));
  const pastProg = {
    title: "Past",
    start_timestamp: nowSec - 3600,
    stop_timestamp: nowSec - 1800,
  };
  const entries = buildPlayerGuideEntries(
    [pastProg, liveProg, ...manyFuture],
    liveProg,
    nowSec,
  );
  assert.equal(entries.length, MAX_PLAYER_GUIDE_ENTRIES);
  assert.equal(entries[0].title, "Midday News");
  assert.equal(entries[1].title, "Future 0");

  // Selection resolution keeps valid selectedKey, else falls back to nowProgram or -1
  assert.equal(resolveSelectedProgramIndex(entries, programKey(entries[2]), liveProg), 2);
  assert.equal(resolveSelectedProgramIndex(entries, "missing:key", liveProg), 0);
  assert.equal(resolveSelectedProgramIndex([entries[1]], "missing:key", liveProg), -1);
  assert.equal(resolveSelectedProgramIndex([entries[1]], null, null), -1);

  const sportsCh = {
    chno: 1108,
    channel_number: "1108",
    sd_chno: 108,
    name: "RDS",
    callsign: "RDS",
    category_name: "Sports",
    now_playing: {
      title: "Hockey LNH",
      sub_title: "Oilers d'Edmonton c. Canadiens de Montréal",
      start_timestamp: nowSec - 300,
      stop_timestamp: nowSec + 900,
    },
    up_next: null,
    schedule: [],
  };
  assert.equal(matchesSecondaryFilters(sportsCh, false, "canadiens"), true);
  assert.equal(matchesSecondaryFilters(sportsCh, false, "leafs"), false);
});
