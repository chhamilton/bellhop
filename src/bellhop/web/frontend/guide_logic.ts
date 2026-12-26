/**
 * Pure, DOM-free channel filtering, EPG progress, URL state, and polling helpers.
 *
 * Imported directly by both the browser UI (`app.ts`, `render.ts`, `player.ts`,
 * `settings.ts`, `admin.ts`) and Node unit tests (`tests/frontend/guide.test.mjs`).
 */

export const errorMessage = (err: unknown): string =>
  err instanceof Error ? err.message : String(err);

export const TIMELINE_STICKY_COL_DEFAULT_PX = 255;
export const TIMELINE_SLOT_COUNT = 8;
export const TIMELINE_SLOT_WIDTH_PX = 240;
export const TIMELINE_SLOT_SEC = 1800;
export const DEFAULT_UPDATE_CHECK_INTERVAL_MS = 60000;
export const SUBCHANNEL_CHNO_BASE = 1_000_000;
export const MAX_PLAYER_GUIDE_ENTRIES = 12;
export const MIN_PASSWORD_CHARS = 8;
export const MAX_PASSWORD_CHARS = 256;
export const MAX_PASSWORD_BYTES = 1024;

export const utf8ByteLength = (value: string): number => {
  if (typeof TextEncoder === "function") {
    return new TextEncoder().encode(value).length;
  }
  let bytes = 0;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x80) bytes += 1;
    else if (code < 0x800) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdbff) {
      bytes += 4;
      i += 1;
    } else bytes += 3;
  }
  return bytes;
};

/**
 * Validate a candidate new password + confirmation (and optional current
 * password). Returns a user-facing error message or `null` when valid.
 */
export const validateNewPassword = ({
  newPassword,
  confirmPassword,
  currentPassword,
}: {
  newPassword: string;
  confirmPassword: string;
  currentPassword?: string;
}): string | null => {
  if (currentPassword !== undefined && (!currentPassword || !newPassword)) {
    return "Enter current and new passwords.";
  }
  if (newPassword.trim().length < MIN_PASSWORD_CHARS) {
    return `New password must be at least ${MIN_PASSWORD_CHARS} non-space characters.`;
  }
  if (
    newPassword.length > MAX_PASSWORD_CHARS ||
    utf8ByteLength(newPassword) > MAX_PASSWORD_BYTES
  ) {
    return `New password must not exceed ${MAX_PASSWORD_CHARS} characters.`;
  }
  if (newPassword !== confirmPassword) {
    return "New password and confirmation do not match.";
  }
  if (currentPassword !== undefined && newPassword === currentPassword) {
    return "New password must be different from your current password.";
  }
  return null;
};

export interface HealthUpdateSnapshot {
  lineup_updated_at?: number;
  epg_status?: EpgStatus | null;
}

export interface LineupUpdatePollerOptions {
  intervalMs?: number;
  getKnownUpdatedAt: () => number | null;
  getKnownEpgUpdatedAt?: () => number | null;
  fetchHealth: () => Promise<HealthUpdateSnapshot | null>;
  onUpdateDetected: (health: HealthUpdateSnapshot) => Promise<void> | void;
  onHealthChecked?: (health: HealthUpdateSnapshot) => void;
  setIntervalFn?: (cb: () => void, ms: number) => number;
  clearIntervalFn?: (id: number) => void;
}

export interface LineupUpdatePoller {
  checkNow(): Promise<boolean>;
  start(): void;
  stop(): void;
}

export interface AdaptivePollerOptions {
  shouldPoll: () => boolean;
  getIntervalMs: () => number;
  onTick: () => Promise<void> | void;
  setIntervalFn?: (cb: () => void, ms: number) => number;
  clearIntervalFn?: (id: number) => void;
}

export interface AdaptivePoller {
  sync(): void;
  stop(): void;
  isActive(): boolean;
}

export type GuideEntry = PublicChannel | MissingChannel;

export const isMissingChannel = (entry: GuideEntry): entry is MissingChannel =>
  !("stream_url" in entry);

export interface ChannelCategoryGroup {
  category_id: string;
  category_name: string;
  channels: GuideEntry[];
}

export interface MissingStatusMeta {
  label: string;
  cssModifier: string;
  defaultHint: string;
}

export const describeMissingStatus = (status: string): MissingStatusMeta => {
  switch (String(status || "").trim().toLowerCase()) {
    case "no_stream":
      return {
        label: "No Stream",
        cssModifier: "is-no-stream",
        defaultHint: "No matching stream in provider catalog",
      };
    case "unmatched":
      return {
        label: "Unmatched",
        cssModifier: "is-unmatched",
        defaultHint: "No match in channel database",
      };
    case "failed_validation":
      return {
        label: "Failed Validation",
        cssModifier: "is-failed-validation",
        defaultHint: "Candidate stream(s) failed validation",
      };
    case "dropped":
      return {
        label: "Dropped",
        cssModifier: "is-dropped",
        defaultHint: "Dropped by lineup filter or override",
      };
    case "excluded":
      return {
        label: "Excluded",
        cssModifier: "is-excluded",
        defaultHint: "Excluded by lineup configuration",
      };
    default:
      return {
        label: "Unavailable",
        cssModifier: "is-unmatched",
        defaultHint: "Channel unavailable",
      };
  }
};

export interface CategorySummaryItem {
  category_id: string;
  category_name: string;
  total: number;
  matched: number;
  badge: string;
  countClass: string;
  isActive: boolean;
  isEmpty: boolean;
}

export interface ParsedUrlGuideState {
  lineup: string;
  selectedCategory: string;
  showMissing: boolean;
  searchRaw: string;
  searchQuery: string;
  viewMode: ViewMode;
  timelineOffsetSec: number;
  streamMode: StreamMode;
  pendingChannel: number | null;
}

export interface TimelineGeometry {
  windowStart: number;
  windowEnd: number;
  trackWidthPx: number;
  pxPerSec: number;
  showNowLine: boolean;
  nowOffsetPx: number;
}

export const escapeHtml = (
  str: string | number | null | undefined,
): string => {
  if (str === null || str === undefined || str === "") return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
};

export const makeInitials = (name: string | null | undefined): string => {
  const words = String(name || "TV")
    .replace(/\([^)]*\)/g, "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  return words
    .slice(0, 3)
    .map((w) => w.charAt(0))
    .join("")
    .toUpperCase()
    .slice(0, 4);
};

export const qualityBadgeClass = (tier: string | null | undefined): string => {
  const t = String(tier || "").toLowerCase();
  if (t === "4k") return "q-4k";
  if (t === "fhd") return "q-fhd";
  if (t === "hd") return "q-hd";
  return "";
};

export const isValidTimezone = (tz: string | null | undefined): boolean => {
  const trimmed = String(tz || "").trim();
  if (!trimmed) return false;
  try {
    new Intl.DateTimeFormat("en-CA", { timeZone: trimmed });
    return true;
  } catch {
    return false;
  }
};

export const resolveBrowserTimezone = (): string => {
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const trimmed = typeof tz === "string" ? tz.trim() : "";
    return isValidTimezone(trimmed) ? trimmed : "";
  } catch {
    return "";
  }
};

export interface DisplayTimezoneOptions {
  preferredTimezone?: string | null;
  browserTimezone?: string | null;
  fallbackTimezone?: string | null;
}

export const resolveDisplayTimezone = (
  opts?: DisplayTimezoneOptions,
): string => {
  const browserTz =
    opts?.browserTimezone !== undefined
      ? opts.browserTimezone
      : resolveBrowserTimezone();
  const candidates = [
    opts?.preferredTimezone,
    browserTz,
    opts?.fallbackTimezone,
    "UTC",
  ];
  for (const candidate of candidates) {
    const trimmed = String(candidate || "").trim();
    if (trimmed && isValidTimezone(trimmed)) {
      return trimmed;
    }
  }
  return "UTC";
};

const formatTimestampWithIntl = (
  ts: number | null | undefined,
  baseOpts: Intl.DateTimeFormatOptions,
  timezone: string | undefined,
  fallback: (d: Date) => string,
): string => {
  if (!ts) return "";
  try {
    const fmtOpts: Intl.DateTimeFormatOptions = { ...baseOpts };
    const tz = String(timezone || "").trim();
    if (tz) {
      fmtOpts.timeZone = tz;
    }
    return new Intl.DateTimeFormat("en-CA", fmtOpts).format(
      new Date(ts * 1000),
    );
  } catch {
    return fallback(new Date(ts * 1000));
  }
};

export const formatTime = (
  ts: number | null | undefined,
  timezone?: string,
): string =>
  formatTimestampWithIntl(
    ts,
    { hour: "2-digit", minute: "2-digit", hour12: false },
    timezone,
    (d) => d.toTimeString().slice(0, 5),
  );

export const formatProgramDate = (
  ts: number | null | undefined,
  timezone?: string,
): string =>
  formatTimestampWithIntl(
    ts,
    { weekday: "short", month: "short", day: "numeric" },
    timezone,
    (d) => d.toDateString(),
  );

export const formatTimeRange = (
  startTs: number | null | undefined,
  stopTs: number | null | undefined,
  timezone?: string,
): string => {
  const startStr = formatTime(startTs, timezone);
  const stopStr = formatTime(stopTs, timezone);
  return startStr && stopStr ? `${startStr}–${stopStr}` : startStr || stopStr;
};

export const programKey = (
  p: Pick<ProgramItem, "start_timestamp" | "stop_timestamp" | "title">,
): string => `${p.start_timestamp}:${p.stop_timestamp}:${p.title}`;

export const isProgramLive = (
  p: Pick<ProgramItem, "start_timestamp" | "stop_timestamp">,
  nowSec: number,
): boolean =>
  p.start_timestamp > 0 &&
  p.stop_timestamp > p.start_timestamp &&
  p.start_timestamp <= nowSec &&
  nowSec < p.stop_timestamp;

export const computeProgramProgressPct = (
  p: Pick<ProgramItem, "start_timestamp" | "stop_timestamp">,
  nowSec: number,
): number => {
  const pct =
    ((nowSec - p.start_timestamp) /
      Math.max(1, p.stop_timestamp - p.start_timestamp)) *
    100;
  return Math.min(100, Math.max(0, pct));
};

export const buildPlayerGuideEntries = (
  programs: readonly ProgramItem[],
  nowProgram: ProgramItem | null,
  nowSec: number,
  maxEntries = MAX_PLAYER_GUIDE_ENTRIES,
): ProgramItem[] => {
  const entries: ProgramItem[] = [];
  const nowKey = nowProgram ? programKey(nowProgram) : null;
  if (nowProgram && maxEntries > 0) {
    entries.push(nowProgram);
  }
  for (const p of programs) {
    if (entries.length >= maxEntries) break;
    if (p.start_timestamp > nowSec && programKey(p) !== nowKey) {
      entries.push(p);
    }
  }
  return entries;
};

export const resolveSelectedProgramIndex = (
  entries: readonly ProgramItem[],
  selectedKey: string | null,
  nowProgram: ProgramItem | null,
): number => {
  if (selectedKey !== null) {
    const matchIdx = entries.findIndex((p) => programKey(p) === selectedKey);
    if (matchIdx !== -1) {
      return matchIdx;
    }
  }
  if (nowProgram !== null) {
    return entries.findIndex((p) => programKey(p) === programKey(nowProgram));
  }
  return -1;
};

export const formatDurationMinutes = (
  startTs: number,
  stopTs: number,
): string => {
  if (!Number.isFinite(startTs) || !Number.isFinite(stopTs) || stopTs <= startTs) {
    return "";
  }
  const mins = Math.round((stopTs - startTs) / 60);
  if (!(mins > 0)) return "";
  if (mins < 60) return `${mins} min`;
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem === 0 ? `${hrs} hr` : `${hrs} hr ${rem} min`;
};

export const formatProgramSubtitle = (
  subTitle?: string | null,
  episodeNum?: string | null,
  airDate?: string | null,
): string => {
  const sub = String(subTitle || "").trim();
  if (!sub) return "";
  const air = String(airDate || "").trim();
  if (air && sub === air) return "";
  const ep = String(episodeNum || "").trim();
  if (ep) {
    if (sub.toLowerCase() === ep.toLowerCase()) return "";
    if (sub.toLowerCase().startsWith(ep.toLowerCase())) {
      const rem = sub.slice(ep.length);
      const sepMatch = /^\s*[·•:\-–—]\s*/.exec(rem);
      if (sepMatch) {
        return rem.slice(sepMatch[0].length).trim();
      }
    }
  }
  return sub;
};

export const formatAirDateMeta = (
  airDate?: string | null,
): { label: string; value: string } | null => {
  const trimmed = String(airDate || "").trim();
  if (!trimmed) return null;
  if (/^\d{4}$/.test(trimmed)) {
    return { label: "Release Year", value: trimmed };
  }
  return { label: "Original Air Date", value: trimmed };
};

export const computeTimelineGeometry = (
  nowSec: number,
  timelineOffsetSec: number,
): TimelineGeometry => {
  const baseHalfHour =
    Math.floor(nowSec / TIMELINE_SLOT_SEC) * TIMELINE_SLOT_SEC;
  const windowStart = baseHalfHour + timelineOffsetSec;
  const trackWidthPx = TIMELINE_SLOT_COUNT * TIMELINE_SLOT_WIDTH_PX;
  const windowDuration = TIMELINE_SLOT_COUNT * TIMELINE_SLOT_SEC;
  const windowEnd = windowStart + windowDuration;
  const pxPerSec = trackWidthPx / windowDuration;
  const showNowLine = nowSec >= windowStart && nowSec <= windowEnd;
  const nowOffsetPx = (nowSec - windowStart) * pxPerSec;
  return {
    windowStart,
    windowEnd,
    trackWidthPx,
    pxPerSec,
    showNowLine,
    nowOffsetPx,
  };
};

/**
 * Recompute `now_playing` (`progress_pct`) and `up_next` from `ch.schedule`.
 * Returns `true` if any channel crossed a program boundary (requiring a full
 * card/timeline re-render rather than an in-place progress bar width update).
 */
export const refreshScheduleWindows = (
  channels: PublicChannel[],
  nowSec: number,
): boolean => {
  let boundaryCrossed = false;
  for (const ch of channels) {
    const sched = ch.schedule || [];
    if (sched.length === 0) continue;

    const prevKey = ch.now_playing ? programKey(ch.now_playing) : "";
    let nowP: ProgramItem | null = null;
    let nextP: ProgramItem | null = null;
    for (const p of sched) {
      if (p.stop_timestamp && p.stop_timestamp <= nowSec) continue;
      if (!nowP && isProgramLive(p, nowSec)) {
        nowP = { ...p, progress_pct: computeProgramProgressPct(p, nowSec) };
      } else if (!nextP && p.start_timestamp >= nowSec) {
        nextP = p;
      }
    }
    const nextKey = nowP ? programKey(nowP) : "";
    if (prevKey !== nextKey) {
      boundaryCrossed = true;
    }
    ch.now_playing = nowP;
    ch.up_next = nextP;
  }
  return boundaryCrossed;
};

export const formatChannelNumber = (
  ch: Pick<PublicChannel | MissingChannel, "chno" | "channel_number">,
): string => ch.channel_number || String(ch.chno);

export const dialSortTuple = (
  entry: Pick<PublicChannel | MissingChannel, "chno" | "channel_number">,
): [number, number, number] => {
  const cleaned = (entry.channel_number || "").trim();
  if (cleaned) {
    const m = /^0*(\d+)(?:[.-]0*(\d+))?$/.exec(cleaned);
    if (m) {
      const major = Number(m[1]);
      const minor = m[2] !== undefined ? Number(m[2]) : 0;
      if (major > 0) return [major, minor, entry.chno];
    }
  }
  if (entry.chno >= SUBCHANNEL_CHNO_BASE) {
    const rem = entry.chno - SUBCHANNEL_CHNO_BASE;
    return [Math.floor(rem / 100), rem % 100, entry.chno];
  }
  return [entry.chno, 0, entry.chno];
};

export const mergeFullLineupEntries = (
  playable: readonly PublicChannel[],
  missing: readonly MissingChannel[],
): GuideEntry[] => {
  const playableChnos = new Set(playable.map((c) => c.chno));
  const merged: GuideEntry[] = [
    ...playable,
    ...missing.filter((m) => !playableChnos.has(m.chno)),
  ];
  merged.sort((a, b) => {
    const ka = dialSortTuple(a);
    const kb = dialSortTuple(b);
    return ka[0] - kb[0] || ka[1] - kb[1] || ka[2] - kb[2];
  });
  return merged;
};

export const parseChannelParam = (
  raw: string | null | undefined,
): number | null => {
  const trimmed = (raw || "").trim();
  if (!trimmed) return null;
  const subMatch = /^(\d+)\.(\d{1,2})$/.exec(trimmed);
  if (subMatch) {
    const major = Number(subMatch[1]);
    const minor = Number(subMatch[2]);
    if (major >= 1 && major <= 9999 && minor >= 1 && minor <= 99) {
      return SUBCHANNEL_CHNO_BASE + major * 100 + minor;
    }
    return null;
  }
  if (/^\d+$/.test(trimmed)) {
    const parsed = Number(trimmed);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
};

export const formatChannelParam = (
  ch: Pick<PublicChannel, "chno" | "channel_number"> | number | null | undefined,
): string => {
  if (ch === null || ch === undefined) return "";
  if (typeof ch === "number") {
    if (!Number.isSafeInteger(ch) || ch <= 0) return "";
    if (ch >= SUBCHANNEL_CHNO_BASE) {
      const rem = ch - SUBCHANNEL_CHNO_BASE;
      const major = Math.floor(rem / 100);
      const minor = rem % 100;
      return minor > 0 ? `${major}.${minor}` : String(ch);
    }
    return String(ch);
  }
  const rawLabel = (ch.channel_number || "").trim();
  if (/^\d+\.\d+$/.test(rawLabel)) {
    return rawLabel;
  }
  return formatChannelParam(ch.chno);
};

export const matchesCategory = (
  ch: PublicChannel,
  catFilter: string,
): boolean => {
  if (catFilter === "all") return true;
  if (catFilter === "distinct") return !ch.is_duplicate;
  return !ch.is_duplicate && ch.category_id === catFilter;
};

export const matchesSecondaryFilters = (
  ch: PublicChannel,
  searchQuery: string,
): boolean => {
  if (searchQuery) {
    const nowTitle = ch.now_playing ? ch.now_playing.title.toLowerCase() : "";
    const nowSub = (ch.now_playing?.sub_title || "").toLowerCase();
    const chLabel = formatChannelNumber(ch).toLowerCase();
    const hay = `${chLabel} ${ch.chno} ${ch.sd_chno ?? ""} ${ch.name.toLowerCase()} ${(ch.callsign || "").toLowerCase()} ${ch.category_name.toLowerCase()} ${nowTitle} ${nowSub}`;
    if (!hay.includes(searchQuery)) return false;
  }
  return true;
};

export const matchesMissingSearch = (
  ch: MissingChannel,
  searchQuery: string,
): boolean => {
  if (!searchQuery) return true;
  const meta = describeMissingStatus(ch.status);
  const chLabel = formatChannelNumber(ch).toLowerCase();
  const hay = `${chLabel} ${ch.chno} ${ch.name.toLowerCase()} ${(ch.callsign || "").toLowerCase()} ${ch.status.toLowerCase()} ${meta.label.toLowerCase()} ${(ch.reason || "").toLowerCase()}`;
  return hay.includes(searchQuery);
};

export interface CategorySummaryOptions {
  showMissing?: boolean;
  missingChannels?: readonly MissingChannel[];
}

export const computeCategorySummaries = (
  categories: readonly GuideCategory[],
  channels: readonly PublicChannel[],
  selectedCategory: string,
  searchQuery: string,
  opts: CategorySummaryOptions = {},
): CategorySummaryItem[] => {
  const filtering = Boolean(searchQuery);
  const countClassFor = (matched: number): string => {
    if (matched === 0) return "cat-count is-empty";
    if (filtering) return "cat-count is-matched";
    return "cat-count";
  };

  const distinctChannels = channels.filter((ch) => !ch.is_duplicate);
  const distinctTotal = distinctChannels.length;
  const distinctMatched = filtering
    ? distinctChannels.filter((ch) =>
        matchesSecondaryFilters(ch, searchQuery),
      ).length
    : distinctTotal;

  const allTotal = channels.length;
  const allMatched = filtering
    ? channels.filter((ch) => matchesSecondaryFilters(ch, searchQuery)).length
    : allTotal;

  const missingList = opts.missingChannels || [];
  const showMissingInAll = Boolean(
    opts.showMissing && selectedCategory === "all" && missingList.length > 0,
  );
  let fullLineupTotal = allTotal;
  let fullLineupMatched = allMatched;
  let fullLineupBadge = filtering ? `${allMatched}/${allTotal}` : String(allTotal);
  let fullLineupCountClass = countClassFor(allMatched);
  if (showMissingInAll) {
    fullLineupTotal = allTotal + missingList.length;
    if (filtering) {
      const missingMatched = missingList.filter((m) =>
        matchesMissingSearch(m, searchQuery),
      ).length;
      fullLineupMatched = allMatched + missingMatched;
      fullLineupBadge = `${fullLineupMatched}/${fullLineupTotal}`;
      fullLineupCountClass = countClassFor(fullLineupMatched);
    } else {
      fullLineupMatched = allTotal;
      fullLineupBadge = `${allTotal}/${fullLineupTotal}`;
      fullLineupCountClass = allTotal === 0 ? "cat-count is-empty" : "cat-count";
    }
  }

  const items: CategorySummaryItem[] = [
    {
      category_id: "distinct",
      category_name: "All Distinct",
      total: distinctTotal,
      matched: distinctMatched,
      badge: filtering
        ? `${distinctMatched}/${distinctTotal}`
        : String(distinctTotal),
      countClass: countClassFor(distinctMatched),
      isActive: selectedCategory === "distinct",
      isEmpty: distinctMatched === 0,
    },
    {
      category_id: "all",
      category_name: "Full Lineup",
      total: fullLineupTotal,
      matched: fullLineupMatched,
      badge: fullLineupBadge,
      countClass: fullLineupCountClass,
      isActive: selectedCategory === "all",
      isEmpty: fullLineupMatched === 0 && !(showMissingInAll && !filtering),
    },
  ];

  for (const cat of categories) {
    const inCat = channels.filter((ch) =>
      matchesCategory(ch, cat.category_id),
    );
    const catTotal = inCat.length;
    const catMatched = filtering
      ? inCat.filter((ch) => matchesSecondaryFilters(ch, searchQuery)).length
      : catTotal;
    items.push({
      category_id: cat.category_id,
      category_name: cat.category_name,
      total: catTotal,
      matched: catMatched,
      badge: filtering ? `${catMatched}/${catTotal}` : String(catTotal),
      countClass: countClassFor(catMatched),
      isActive: selectedCategory === cat.category_id,
      isEmpty: catMatched === 0,
    });
  }
  return items;
};

export const groupChannelsByCategory = (
  channels: readonly PublicChannel[],
  categories: readonly GuideCategory[],
): ChannelCategoryGroup[] => {
  const byCat = new Map<string, ChannelCategoryGroup>();
  for (const ch of channels) {
    const cid = String(ch.category_id || "default");
    let group = byCat.get(cid);
    if (!group) {
      group = {
        category_id: cid,
        category_name: ch.category_name || "General",
        channels: [],
      };
      byCat.set(cid, group);
    }
    group.channels.push(ch);
  }

  const ordered: ChannelCategoryGroup[] = [];
  const seen = new Set<string>();
  for (const cat of categories) {
    const cid = String(cat.category_id);
    const grp = byCat.get(cid);
    if (grp && grp.channels.length > 0) {
      ordered.push(grp);
      seen.add(cid);
    }
  }
  for (const [cid, grp] of byCat.entries()) {
    if (!seen.has(cid) && grp.channels.length > 0) {
      ordered.push(grp);
    }
  }
  return ordered;
};

export const resolveSelectedCategory = (
  rawCat: string,
  categories: readonly GuideCategory[],
): string => {
  if (!rawCat || rawCat === "distinct") return "distinct";
  if (rawCat === "all") return "all";
  if (categories.length === 0) return rawCat;
  const byId = categories.find((c) => String(c.category_id) === rawCat);
  if (byId) return String(byId.category_id);
  const byName = categories.find(
    (c) =>
      String(c.category_name || "").toLowerCase() === rawCat.toLowerCase(),
  );
  return byName ? String(byName.category_id) : "distinct";
};

export const parseUrlState = (
  search: string,
  hash: string,
  categories: readonly GuideCategory[],
  defaults?: { viewMode?: ViewMode; lineup?: string },
): ParsedUrlGuideState => {
  const searchStr = search.startsWith("?") ? search.slice(1) : search;
  const hashStr = hash.replace(/^#\/?/, "");
  const params = new URLSearchParams(
    searchStr || (hashStr.includes("=") ? hashStr : ""),
  );

  const rawLineup = (params.get("lineup") || "").trim();
  const lineup = rawLineup || (defaults?.lineup || "").trim();

  const rawMissing = (params.get("missing") || "").trim().toLowerCase();
  const showMissing = rawMissing === "1" || rawMissing === "true";

  const rawCat = (params.get("cat") || "").trim();
  const selectedCategory = showMissing
    ? "all"
    : rawCat
      ? resolveSelectedCategory(rawCat, categories)
      : "distinct";

  const searchRaw = params.get("q") || "";
  const searchQuery = searchRaw.trim().toLowerCase();

  const rawView = (params.get("view") || "").trim().toLowerCase();
  const fallbackView: ViewMode =
    defaults?.viewMode === "grid" ? "grid" : "cards";
  const viewMode: ViewMode =
    rawView === "timeline" || rawView === "grid"
      ? "grid"
      : rawView === "cards"
        ? "cards"
        : fallbackView;

  let timelineOffsetSec = 0;
  const rawOffset = params.get("offset");
  if (rawOffset !== null && rawOffset !== "") {
    const parsedMin = Number(rawOffset);
    if (Number.isFinite(parsedMin)) {
      timelineOffsetSec = Math.max(
        -7200,
        Math.min(8 * 3600, Math.round(parsedMin) * 60),
      );
    }
  }

  const rawMode = (params.get("mode") || "").trim().toLowerCase();
  const streamMode: StreamMode = rawMode === "hls" ? "hls" : "mpegts";

  const pendingChannel = parseChannelParam(params.get("ch"));

  return {
    lineup,
    selectedCategory,
    showMissing,
    searchRaw,
    searchQuery,
    viewMode,
    timelineOffsetSec,
    streamMode,
    pendingChannel,
  };
};

export const buildUrlQueryString = (opts: {
  lineup?: string;
  selectedCategory: string;
  showMissing: boolean;
  searchRaw: string;
  viewMode: ViewMode;
  timelineOffsetSec: number;
  streamMode: StreamMode;
  activeChannel?: Pick<PublicChannel, "chno" | "channel_number"> | null;
  activeChno?: number | null;
}): string => {
  const params = new URLSearchParams();
  const lineup = (opts.lineup || "").trim();
  if (lineup && lineup !== "default") {
    params.set("lineup", lineup);
  }
  if (opts.selectedCategory && opts.selectedCategory !== "distinct") {
    params.set("cat", opts.selectedCategory);
  }
  if (opts.showMissing && opts.selectedCategory === "all") {
    params.set("missing", "1");
  }
  if (opts.searchRaw.trim()) {
    params.set("q", opts.searchRaw.trim());
  }
  if (opts.viewMode === "grid") {
    params.set("view", "timeline");
    if (opts.timelineOffsetSec !== 0) {
      params.set("offset", String(Math.round(opts.timelineOffsetSec / 60)));
    }
  }
  if (opts.streamMode === "hls") {
    params.set("mode", "hls");
  }
  const chParam = formatChannelParam(
    opts.activeChannel ?? opts.activeChno ?? null,
  );
  if (chParam) {
    params.set("ch", chParam);
  }
  return params.toString();
};

export const hasLineupUpdated = (
  knownUpdatedAt: number | null,
  nextUpdatedAt: number | null | undefined,
): boolean => {
  if (knownUpdatedAt === null) return false;
  if (typeof nextUpdatedAt !== "number" || nextUpdatedAt <= 0) return false;
  return nextUpdatedAt !== knownUpdatedAt;
};

export const hasEpgUpdated = (
  knownEpgUpdatedAt: number | null | undefined,
  nextEpgUpdatedAt: number | null | undefined,
): boolean => {
  if (typeof nextEpgUpdatedAt !== "number" || nextEpgUpdatedAt <= 0) {
    return false;
  }
  return nextEpgUpdatedAt !== (knownEpgUpdatedAt ?? null);
};

export const createLineupUpdatePoller = (
  opts: LineupUpdatePollerOptions,
): LineupUpdatePoller => {
  const intervalMs = Math.max(
    10,
    opts.intervalMs ?? DEFAULT_UPDATE_CHECK_INTERVAL_MS,
  );
  const setTimer =
    opts.setIntervalFn ?? ((cb, ms) => globalThis.setInterval(cb, ms) as unknown as number);
  const clearTimer =
    opts.clearIntervalFn ?? ((id) => globalThis.clearInterval(id));

  let timerId: number | null = null;
  let inFlight = false;

  const checkNow = async (): Promise<boolean> => {
    if (inFlight) return false;
    inFlight = true;
    try {
      const knownLineupTs = opts.getKnownUpdatedAt();
      const knownEpgTs = opts.getKnownEpgUpdatedAt
        ? opts.getKnownEpgUpdatedAt()
        : undefined;
      const health = await opts.fetchHealth();
      if (!health) return false;
      if (opts.onHealthChecked) {
        opts.onHealthChecked(health);
      }
      const lineupChanged = hasLineupUpdated(
        knownLineupTs,
        health.lineup_updated_at,
      );
      const epgChanged =
        knownLineupTs !== null &&
        knownEpgTs !== undefined &&
        hasEpgUpdated(knownEpgTs, health.epg_status?.last_updated ?? null);
      if (lineupChanged || epgChanged) {
        await opts.onUpdateDetected(health);
        return true;
      }
      return false;
    } catch {
      return false;
    } finally {
      inFlight = false;
    }
  };

  return {
    checkNow,
    start(): void {
      if (timerId !== null) return;
      timerId = setTimer(() => {
        void checkNow();
      }, intervalMs);
    },
    stop(): void {
      if (timerId !== null) {
        clearTimer(timerId);
        timerId = null;
      }
    },
  };
};

/**
 * Dual-cadence interval coordinator for subscription & admin polling.
 * Keeps the active interval running while `shouldPoll()` is true and seamlessly
 * reschedules if `getIntervalMs()` changes (e.g. releasing/busy -> idle).
 */
export const createAdaptivePoller = (
  opts: AdaptivePollerOptions,
): AdaptivePoller => {
  const setTimer =
    opts.setIntervalFn ??
    ((cb, ms): number | null =>
      typeof window !== "undefined" && typeof window.setInterval === "function"
        ? window.setInterval(cb, ms)
        : null);
  const clearTimer =
    opts.clearIntervalFn ??
    ((id: number): void => {
      if (
        typeof window !== "undefined" &&
        typeof window.clearInterval === "function"
      ) {
        window.clearInterval(id);
      }
    });

  let timerId: number | null = null;
  let activeIntervalMs: number | null = null;

  const stop = (): void => {
    if (timerId !== null) {
      clearTimer(timerId);
    }
    timerId = null;
    activeIntervalMs = null;
  };

  const sync = (): void => {
    if (!opts.shouldPoll()) {
      stop();
      return;
    }
    const desired = opts.getIntervalMs();
    if (!Number.isFinite(desired) || desired <= 0) {
      stop();
      return;
    }
    if (timerId !== null && activeIntervalMs === desired) {
      return;
    }
    if (timerId !== null) {
      clearTimer(timerId);
      timerId = null;
    }
    const nextId = setTimer(() => {
      void opts.onTick();
    }, desired);
    if (nextId !== null) {
      timerId = nextId;
      activeIntervalMs = desired;
    } else {
      activeIntervalMs = null;
    }
  };

  return {
    sync,
    stop,
    isActive: (): boolean => timerId !== null,
  };
};

const MAX_VALID_EPOCH_SEC = 8_640_000_000_000;

export type SubscriptionSeverity = "ok" | "warn" | "expired" | "neutral";

export interface FormattedSubscriptionExpiry {
  label: string;
  severity: SubscriptionSeverity;
}

/** Format upstream provider expiry timestamp into relative status + severity. */
export const formatSubscriptionExpiry = (
  expDate: string | null,
  nowMs: number = Date.now(),
): FormattedSubscriptionExpiry => {
  const cleaned = (expDate || "").trim();
  if (!cleaned) {
    return { label: "Unlimited / No expiry", severity: "neutral" };
  }
  if (/^\d+$/.test(cleaned)) {
    const epochSec = Number(cleaned);
    if (
      Number.isFinite(epochSec) &&
      epochSec > 0 &&
      epochSec <= MAX_VALID_EPOCH_SEC
    ) {
      const targetMs = epochSec * 1000;
      let dateStr: string;
      try {
        dateStr = new Intl.DateTimeFormat(undefined, {
          year: "numeric",
          month: "short",
          day: "numeric",
        }).format(new Date(targetMs));
      } catch {
        return { label: cleaned, severity: "neutral" };
      }
      const diffMs = targetMs - nowMs;
      if (diffMs <= 0) {
        return { label: `${dateStr} (Expired)`, severity: "expired" };
      }
      const daysLeft = Math.floor(diffMs / 86_400_000);
      const rel =
        daysLeft === 0
          ? "Expires today"
          : daysLeft === 1
            ? "in 1 day"
            : `in ${daysLeft} days`;
      return {
        label: `${dateStr} (${rel})`,
        severity: daysLeft <= 7 ? "warn" : "ok",
      };
    }
  }
  return { label: cleaned, severity: "neutral" };
};
