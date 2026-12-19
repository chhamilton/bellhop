/**
 * Bellhop — Live TV Guide & Player Frontend Entry Module (`type="module"`).
 *
 * Coordinates URL/history state, category/search filtering, Cards & 2D
 * Timeline views, in-place 30s live progress updates, keyboard navigation,
 * the single-tuner video player (`player.ts`), and Settings (`settings.ts`).
 */

import {
  type ChannelCategoryGroup,
  DEFAULT_UPDATE_CHECK_INTERVAL_MS,
  type GuideEntry,
  buildUrlQueryString,
  computeCategorySummaries,
  computeTimelineGeometry,
  createLineupUpdatePoller,
  errorMessage,
  escapeHtml,
  groupChannelsByCategory,
  matchesCategory,
  matchesMissingSearch,
  matchesSecondaryFilters,
  mergeFullLineupEntries,
  parseUrlState,
  refreshScheduleWindows,
  resolveBrowserTimezone,
  resolveDisplayTimezone,
  resolveSelectedCategory,
} from "./guide_logic.js";
import {
  type PlayerController,
  createPlayerController,
} from "./player.js";
import {
  type RescanFeedback,
  escapeCssAttrValue,
  readTimelineStickyColWidthPx,
  renderCardsSectionsHtml,
  renderCategoriesHtml,
  renderProgramChannelIdentHtml,
  renderProgramDetailInto,
  renderTimelineViewDom,
  restoreFocus,
  syncRenderedLogoThemes,
  trapFocusInContainer,
  updateLiveProgressInPlace,
} from "./render.js";
import {
  type SettingsController,
  createSettingsController,
} from "./settings.js";

const PAGE_CLIENT_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

interface AppState {
  activeLineup: string;
  availableLineups: LineupOption[];
  lineupMeta: LineupMeta | null;
  categories: GuideCategory[];
  channels: PublicChannel[];
  missingChannels: MissingChannel[];
  filteredChannels: PublicChannel[];
  selectedCategory: string;
  showMissing: boolean;
  searchRaw: string;
  searchQuery: string;
  viewMode: ViewMode;
  activeChannel: PublicChannel | null;
  pendingChannel: number | null;
  streamMode: StreamMode;
  timezone: string;
  timelineOffsetSec: number;
  lineupUpdatedAt: number | null;
  epgStatus: EpgStatus | null;
  epgPollTimer: number | null;
}

export interface GuideAppHandle {
  destroy: () => void;
}

interface ProgramModalControllerDeps {
  elOverlay: HTMLElement | null;
  elBackdrop: HTMLElement | null;
  elCloseBtn: HTMLButtonElement | null;
  elChannelIdent: HTMLElement | null;
  elTitle: HTMLElement | null;
  elBody: HTMLElement | null;
  elTimelineBody: HTMLElement;
  getChannels: () => readonly PublicChannel[];
  getTimezone: () => string;
}

class ProgramModalController {
  private readonly deps: ProgramModalControllerDeps;
  private activeDetail: { chno: number; program: ProgramItem } | null = null;
  private lastFocused: HTMLElement | null = null;

  constructor(deps: ProgramModalControllerDeps) {
    this.deps = deps;
    this.deps.elBackdrop?.addEventListener("click", () => {
      this.close();
    });
    this.deps.elCloseBtn?.addEventListener("click", () => {
      this.close();
    });
  }

  isOpen(): boolean {
    return Boolean(this.deps.elOverlay && !this.deps.elOverlay.hidden);
  }

  render(nowSec = Math.floor(Date.now() / 1000)): void {
    if (!this.activeDetail) return;
    const detail = this.activeDetail;
    const ch = this.deps.getChannels().find((c) => c.chno === detail.chno);
    if (!ch) return;
    if (this.deps.elChannelIdent) {
      this.deps.elChannelIdent.innerHTML = renderProgramChannelIdentHtml(ch);
    }
    renderProgramDetailInto({
      elTitle: this.deps.elTitle,
      elBody: this.deps.elBody,
      channel: ch,
      program: detail.program,
      timezone: this.deps.getTimezone(),
      nowSec,
    });
  }

  open(
    chno: number,
    progIdx: number,
    triggerEl?: HTMLElement | null,
  ): void {
    if (!this.deps.elOverlay) return;
    const ch = this.deps.getChannels().find((c) => c.chno === chno);
    if (!ch) return;
    const prog = ch.schedule[progIdx];
    if (!prog) return;
    if (this.deps.elOverlay.hidden) {
      this.lastFocused =
        triggerEl || (document.activeElement as HTMLElement | null);
    }
    this.activeDetail = { chno, program: prog };
    this.render();
    this.deps.elOverlay.hidden = false;
    this.deps.elCloseBtn?.focus();
  }

  close({ restore = true }: { restore?: boolean } = {}): void {
    if (!this.deps.elOverlay || this.deps.elOverlay.hidden) return;
    const prevChno = this.activeDetail?.chno;
    this.deps.elOverlay.hidden = true;
    this.activeDetail = null;
    if (restore) {
      const fallbackEl =
        prevChno !== undefined
          ? this.deps.elTimelineBody.querySelector<HTMLElement>(
              `.tl-ch-cell[data-chno="${escapeCssAttrValue(String(prevChno))}"]`,
            )
          : null;
      restoreFocus(this.lastFocused, fallbackEl);
    }
    this.lastFocused = null;
  }
}

export const initGuideApp = (): GuideAppHandle => {
  const initialSearchParams = new URLSearchParams(window.location.search);
  let urlLockedView = initialSearchParams.has("view");
  let urlLockedLineup = initialSearchParams.has("lineup");

  const getSavedLineup = (): string =>
    (window.BellhopSettings?.getLineup?.() || "").trim();
  const getSavedViewMode = (): ViewMode =>
    window.BellhopSettings?.getViewMode?.() === "grid" ? "grid" : "cards";
  const initialUrlState = parseUrlState(
    window.location.search,
    window.location.hash,
    [],
    { viewMode: getSavedViewMode(), lineup: getSavedLineup() },
  );
  const browserTimezone = resolveBrowserTimezone();
  const resolveActiveTimezone = (fallbackTz?: string | null): string => {
    const savedTz = window.BellhopSettings?.get?.("ui.timezone", "");
    return resolveDisplayTimezone({
      preferredTimezone: typeof savedTz === "string" ? savedTz : "",
      browserTimezone,
      fallbackTimezone: fallbackTz,
    });
  };
  const state: AppState = {
    activeLineup: initialUrlState.lineup,
    availableLineups: [],
    lineupMeta: null,
    categories: [],
    channels: [],
    missingChannels: [],
    filteredChannels: [],
    selectedCategory: "distinct",
    showMissing: false,
    searchRaw: "",
    searchQuery: "",
    viewMode: "cards",
    activeChannel: null,
    pendingChannel: null,
    streamMode: "mpegts",
    timezone: resolveActiveTimezone(),
    timelineOffsetSec: 0,
    lineupUpdatedAt: null,
    epgStatus: null,
    epgPollTimer: null,
  };
  let rescanningChannelId: string | null = null;
  let rescanFeedback: RescanFeedback | null = null;
  let pendingRescanFocus: { channelId: string; chno: number | null } | null =
    null;
  let lastTimelineWindowStart: number | null = null;
  let epgPollInFlight = false;
  let epgRefreshInFlight = false;
  let destroyed = false;
  let playerRef: PlayerController | null = null;
  let settingsRef: SettingsController | null = null;
  const isAdmin = (): boolean => settingsRef?.isAdmin() ?? false;

  const requireEl = <T extends HTMLElement>(id: string): T => {
    const el = document.getElementById(id);
    if (!el) {
      throw new Error(`Missing required DOM element #${id}`);
    }
    return el as T;
  };

  // Core Guide DOM
  const elWorkspace = document.getElementById("workspace");
  const elSidebar = document.getElementById("category-sidebar");
  const elSidebarBackdrop = document.getElementById("sidebar-backdrop");
  const elSidebarToggleBtn = document.getElementById(
    "sidebar-toggle-btn",
  ) as HTMLButtonElement | null;
  const elSidebarToggleLabel = document.getElementById("sidebar-toggle-label");
  const elSidebarCloseBtn = document.getElementById(
    "sidebar-close-btn",
  ) as HTMLButtonElement | null;
  const elGuideMain = requireEl<HTMLElement>("guide-main");
  const elLineupTitle = requireEl<HTMLElement>("lineup-title");
  const elLineupBadge = requireEl<HTMLElement>("lineup-id-badge");
  const elLineupSwitcherWrap = document.getElementById("lineup-switcher-wrap");
  const elLineupSelect = document.getElementById(
    "lineup-select",
  ) as HTMLSelectElement | null;
  const elChannelCounter = requireEl<HTMLElement>("channel-counter");
  const elClock = requireEl<HTMLElement>("live-clock");
  const elSearchInput = requireEl<HTMLInputElement>("search-input");
  const elSearchClear = requireEl<HTMLButtonElement>("search-clear");
  const elCategoryList = requireEl<HTMLElement>("category-list");
  const elCardsView = requireEl<HTMLElement>("cards-view");
  const elTimelineView = requireEl<HTMLElement>("timeline-view");
  const elTimelineHeader = requireEl<HTMLElement>("timeline-header");
  const elTimelineBody = requireEl<HTMLElement>("timeline-body");
  const elEmptyState = requireEl<HTMLElement>("empty-state");
  const elResetFiltersBtn = requireEl<HTMLButtonElement>("reset-filters-btn");
  const elShowMissingBtn = document.getElementById(
    "show-missing-btn",
  ) as HTMLButtonElement | null;
  const elRefreshBtn = requireEl<HTMLButtonElement>("refresh-btn");
  const elLogoutBtn = document.getElementById(
    "logout-btn",
  ) as HTMLButtonElement | null;
  const elThemeToggleBtn = document.getElementById(
    "theme-toggle-btn",
  ) as HTMLButtonElement | null;
  const elSettingsBtn = document.getElementById(
    "settings-btn",
  ) as HTMLButtonElement | null;
  const elSettingsOverlay = document.getElementById("settings-overlay");
  const elOverlay = requireEl<HTMLElement>("player-overlay");
  const elProgramOverlay = document.getElementById("program-overlay");
  const programModal = new ProgramModalController({
    elOverlay: elProgramOverlay,
    elBackdrop: document.getElementById("program-backdrop"),
    elCloseBtn: document.getElementById(
      "close-program-btn",
    ) as HTMLButtonElement | null,
    elChannelIdent: document.getElementById("program-channel-ident"),
    elTitle: document.getElementById("program-modal-title"),
    elBody: document.getElementById("program-modal-body"),
    elTimelineBody,
    getChannels: () => state.channels,
    getTimezone: () => state.timezone,
  });

  const updateClock = (): void => {
    try {
      const clockOpts: Intl.DateTimeFormatOptions = {
        weekday: "short",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      };
      if (state.timezone) {
        clockOpts.timeZone = state.timezone;
      }
      elClock.textContent = new Intl.DateTimeFormat("en-CA", clockOpts).format(
        new Date(),
      );
      elClock.title = state.timezone;
    } catch {
      elClock.textContent = new Date().toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      });
      elClock.title = state.timezone;
    }
  };

  const readStateFromUrl = (
    saved: { viewMode?: ViewMode; lineup?: string } = {},
  ): number | null => {
    const parsed = parseUrlState(
      window.location.search,
      window.location.hash,
      state.categories,
      {
        viewMode: saved.viewMode ?? getSavedViewMode(),
        lineup: saved.lineup ?? getSavedLineup(),
      },
    );
    state.selectedCategory = parsed.selectedCategory;
    state.showMissing = parsed.showMissing;
    state.searchRaw = parsed.searchRaw;
    state.searchQuery = parsed.searchQuery;
    state.viewMode = parsed.viewMode;
    state.timelineOffsetSec = parsed.timelineOffsetSec;
    state.streamMode = parsed.streamMode;
    return parsed.pendingChannel;
  };

  const syncModeButtons = (): void => {
    requireEl<HTMLElement>("mode-ts-btn").classList.toggle(
      "active",
      state.streamMode === "mpegts",
    );
    requireEl<HTMLElement>("mode-hls-btn").classList.toggle(
      "active",
      state.streamMode === "hls",
    );
  };

  const syncControlsFromState = (): void => {
    elSearchInput.value = state.searchRaw;
    elSearchClear.hidden = !state.searchQuery;

    if (elShowMissingBtn) {
      elShowMissingBtn.hidden = state.missingChannels.length === 0;
      const showMissingActive =
        state.missingChannels.length > 0 &&
        state.showMissing &&
        state.selectedCategory === "all";
      elShowMissingBtn.classList.toggle("active", showMissingActive);
      elShowMissingBtn.setAttribute(
        "aria-pressed",
        showMissingActive ? "true" : "false",
      );
    }
    document.querySelectorAll<HTMLElement>("[data-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset["view"] === state.viewMode);
    });
    syncModeButtons();
  };

  const syncUrlFromState = ({
    replace = false,
    omitLineup = false,
  }: { replace?: boolean; omitLineup?: boolean } = {}): void => {
    const urlHasLineup = new URLSearchParams(window.location.search).has(
      "lineup",
    );
    const activeOpt = state.availableLineups.find(
      (opt) => opt.key === state.activeLineup,
    );
    const includeLineup =
      !omitLineup &&
      Boolean(state.activeLineup) &&
      state.activeLineup !== "default" &&
      (state.availableLineups.length > 1
        ? urlHasLineup || !activeOpt || !activeOpt.is_default
        : state.availableLineups.length === 0 && urlHasLineup);
    const qs = buildUrlQueryString({
      lineup: includeLineup ? state.activeLineup : "",
      selectedCategory: state.selectedCategory,
      showMissing: state.showMissing,
      searchRaw: state.searchRaw,
      viewMode: state.viewMode,
      timelineOffsetSec: state.timelineOffsetSec,
      streamMode: state.streamMode,
      activeChannel: playerRef?.isActiveChannelOffline()
        ? null
        : state.activeChannel,
    });
    const targetUrl = `${window.location.pathname}${qs ? `?${qs}` : ""}`;
    const currentUrl = `${window.location.pathname}${window.location.search}`;
    const histState = {
      viewMode: state.viewMode,
      lineup: state.activeLineup,
    };
    const sameUrl = targetUrl === currentUrl && !window.location.hash;
    try {
      if (replace) {
        if (sameUrl && window.history.state) return;
        window.history.replaceState(histState, "", targetUrl);
      } else {
        if (sameUrl) {
          const curHist = window.history.state as
            | { viewMode?: unknown; lineup?: unknown }
            | null
            | undefined;
          if (
            curHist &&
            curHist.viewMode === histState.viewMode &&
            curHist.lineup === histState.lineup
          ) {
            return;
          }
          window.history.replaceState(histState, "", targetUrl);
          return;
        }
        window.history.pushState(histState, "", targetUrl);
      }
    } catch {
      // Ignore history errors in restricted frames.
    }
  };

  const redirectToLogin = (): void => {
    const nextTarget = `${window.location.pathname}${window.location.search}`;
    const q =
      nextTarget && nextTarget !== "/"
        ? `?next=${encodeURIComponent(nextTarget)}`
        : "";
    window.location.replace(`/login${q}`);
  };

  let lastTimelineStickyWidthPx = readTimelineStickyColWidthPx();

  const isFlatCategoryView = (): boolean =>
    state.selectedCategory === "distinct" || state.selectedCategory === "all";

  const resolveDisplayedEntries = (): {
    includeMissing: boolean;
    filteredMissing: MissingChannel[];
    displayEntries: GuideEntry[];
  } => {
    const includeMissing =
      state.selectedCategory === "all" &&
      state.showMissing &&
      state.missingChannels.length > 0;
    const filteredMissing = includeMissing
      ? state.missingChannels.filter((m) =>
          matchesMissingSearch(m, state.searchQuery),
        )
      : [];
    const displayEntries: GuideEntry[] = includeMissing
      ? mergeFullLineupEntries(state.filteredChannels, filteredMissing)
      : state.filteredChannels;
    return { includeMissing, filteredMissing, displayEntries };
  };

  const buildDisplayedGroups = (
    entries: GuideEntry[],
  ): ChannelCategoryGroup[] =>
    isFlatCategoryView()
      ? [
          {
            category_id: state.selectedCategory,
            category_name: "",
            channels: entries,
          },
        ]
      : groupChannelsByCategory(state.filteredChannels, state.categories);

  const renderTimeline = (
    entries = resolveDisplayedEntries().displayEntries,
  ): void => {
    const nowSec = Math.floor(Date.now() / 1000);
    lastTimelineWindowStart = computeTimelineGeometry(
      nowSec,
      state.timelineOffsetSec,
    ).windowStart;
    lastTimelineStickyWidthPx = readTimelineStickyColWidthPx();
    const flatView = isFlatCategoryView();
    const groups = buildDisplayedGroups(entries);
    renderTimelineViewDom({
      elTimelineView,
      elTimelineHeader,
      elTimelineBody,
      groups,
      timezone: state.timezone,
      timelineOffsetSec: state.timelineOffsetSec,
      nowSec,
      hideCategoryHeaders: flatView,
      showCategoryChip: flatView,
      isAdmin: isAdmin(),
      rescanningChannelId,
      rescanFeedback,
    });
  };

  // Responsive collapsible sidebar (desktop push + mobile overlay drawer).
  const mobileMediaQuery =
    typeof window.matchMedia === "function"
      ? window.matchMedia("(max-width: 900px)")
      : null;
  const isMobileViewport = (): boolean => Boolean(mobileMediaQuery?.matches);
  let desktopSidebarCollapsed = Boolean(
    window.BellhopSettings?.getSidebarCollapsed?.(),
  );
  let mobileDrawerOpen = false;
  let sidebarTriggerEl: HTMLElement | null = null;

  const syncSidebarUi = (): void => {
    const mobile = isMobileViewport();
    const isOpen = mobile ? mobileDrawerOpen : !desktopSidebarCollapsed;

    elWorkspace?.classList.toggle(
      "is-sidebar-collapsed",
      !mobile && desktopSidebarCollapsed,
    );
    elWorkspace?.classList.toggle("is-drawer-open", mobile && mobileDrawerOpen);
    if (elSidebarBackdrop) {
      elSidebarBackdrop.hidden = !(mobile && mobileDrawerOpen);
    }
    if (elSidebar) {
      if (mobile && mobileDrawerOpen) {
        elSidebar.setAttribute("role", "dialog");
        elSidebar.setAttribute("aria-modal", "true");
        elSidebar.removeAttribute("aria-hidden");
      } else {
        elSidebar.removeAttribute("role");
        elSidebar.removeAttribute("aria-modal");
        if (isOpen) {
          elSidebar.removeAttribute("aria-hidden");
        } else {
          elSidebar.setAttribute("aria-hidden", "true");
        }
      }
    }
    if (elSidebarToggleBtn) {
      elSidebarToggleBtn.setAttribute(
        "aria-expanded",
        isOpen ? "true" : "false",
      );
      elSidebarToggleBtn.classList.toggle("is-collapsed", !isOpen);
      elSidebarToggleBtn.classList.toggle(
        "has-active-filter",
        state.selectedCategory !== "distinct",
      );
    }
    if (elSidebarToggleLabel) {
      if (state.selectedCategory === "all") {
        elSidebarToggleLabel.textContent = "Full Lineup";
      } else {
        const activeCatObj =
          state.selectedCategory !== "distinct"
            ? state.categories.find(
                (c) => c.category_id === state.selectedCategory,
              )
            : null;
        elSidebarToggleLabel.textContent = activeCatObj
          ? activeCatObj.category_name
          : "Categories";
      }
    }
  };

  const openMobileDrawer = (): void => {
    sidebarTriggerEl = document.activeElement as HTMLElement | null;
    mobileDrawerOpen = true;
    syncSidebarUi();
    const activeCatBtn =
      elCategoryList.querySelector<HTMLElement>(".cat-item.active");
    const focusTarget =
      elSidebarCloseBtn && !elSidebarCloseBtn.hidden
        ? elSidebarCloseBtn
        : activeCatBtn;
    focusTarget?.focus();
  };

  const closeMobileDrawer = ({
    restore = true,
  }: { restore?: boolean } = {}): void => {
    if (!mobileDrawerOpen) return;
    mobileDrawerOpen = false;
    syncSidebarUi();
    if (restore) {
      restoreFocus(sidebarTriggerEl, elSidebarToggleBtn);
    }
    sidebarTriggerEl = null;
  };

  const applyFiltersAndRender = (): void => {
    const nowSec = Math.floor(Date.now() / 1000);
    refreshScheduleWindows(state.channels, nowSec);

    // Preserve focused channel or rescan button across full re-renders.
    const activeEl = document.activeElement as HTMLElement | null;
    const inGuide = Boolean(
      activeEl &&
        (elCardsView.contains(activeEl) || elTimelineBody.contains(activeEl)),
    );
    const focusedChno = inGuide
      ? activeEl?.closest<HTMLElement>("[data-chno]")?.dataset["chno"] || null
      : null;
    const focusedRescanCid = inGuide
      ? activeEl?.closest<HTMLElement>(".missing-rescan-btn")?.dataset[
          "rescanChannelId"
        ] || null
      : null;

    const categoryChannels = state.channels.filter((ch) =>
      matchesCategory(ch, state.selectedCategory),
    );
    state.filteredChannels = categoryChannels.filter((ch) =>
      matchesSecondaryFilters(ch, state.searchQuery),
    );
    const { includeMissing, filteredMissing, displayEntries } =
      resolveDisplayedEntries();

    const epgSuffix =
      state.epgStatus && state.epgStatus.refreshing ? " • Updating guide…" : "";
    const activeCatLabel =
      state.selectedCategory === "distinct"
        ? "All Distinct"
        : state.selectedCategory === "all"
          ? "Full Lineup"
          : state.categories.find(
              (c) => c.category_id === state.selectedCategory,
            )?.category_name || "";
    if (includeMissing) {
      const combinedTotal =
        categoryChannels.length + state.missingChannels.length;
      const counterBase = state.searchQuery
        ? `${displayEntries.length} of ${combinedTotal} channels (${state.filteredChannels.length} playable, ${filteredMissing.length} missing)`
        : `${categoryChannels.length} of ${combinedTotal} channels (${state.missingChannels.length} missing)`;
      elChannelCounter.textContent = `${counterBase}${epgSuffix}`;
      elChannelCounter.title = activeCatLabel
        ? `${counterBase} in ${activeCatLabel}`
        : counterBase;
    } else {
      elChannelCounter.textContent = `${state.filteredChannels.length} of ${categoryChannels.length} channels${epgSuffix}`;
      elChannelCounter.title = activeCatLabel
        ? `${state.filteredChannels.length} of ${categoryChannels.length} channels in ${activeCatLabel}`
        : `${state.filteredChannels.length} of ${categoryChannels.length} channels`;
    }

    elCategoryList.innerHTML = renderCategoriesHtml(
      computeCategorySummaries(
        state.categories,
        state.channels,
        state.selectedCategory,
        state.searchQuery,
        {
          showMissing: state.showMissing,
          missingChannels: state.missingChannels,
        },
      ),
    );

    const isEmpty = displayEntries.length === 0;
    elEmptyState.hidden = !isEmpty;

    const isTimeline = state.viewMode === "grid";
    elGuideMain.classList.toggle("is-timeline", isTimeline && !isEmpty);

    const restoreRescanFocus = (container: HTMLElement): void => {
      if (rescanningChannelId) return;
      const targetCid = focusedRescanCid || pendingRescanFocus?.channelId || "";
      if (!targetCid) return;
      const escapedCid = escapeCssAttrValue(targetCid);
      const btn = container.querySelector<HTMLElement>(
        `.missing-rescan-btn[data-rescan-channel-id="${escapedCid}"]`,
      );
      if (btn) {
        btn.focus();
        pendingRescanFocus = null;
        return;
      }
      if (pendingRescanFocus) {
        const promotedChno =
          state.channels.find((c) => c.channel_id === targetCid)?.chno ??
          pendingRescanFocus.chno;
        if (promotedChno !== null) {
          const sel = isTimeline
            ? `.tl-ch-cell[data-chno="${escapeCssAttrValue(String(promotedChno))}"]`
            : `.channel-card[data-chno="${escapeCssAttrValue(String(promotedChno))}"]`;
          container.querySelector<HTMLElement>(sel)?.focus();
        }
        pendingRescanFocus = null;
      }
    };

    if (!isTimeline) {
      elCardsView.hidden = isEmpty;
      elTimelineView.hidden = true;
      if (!isEmpty) {
        const flatView = isFlatCategoryView();
        const cardGroups = buildDisplayedGroups(displayEntries);
        elCardsView.innerHTML = renderCardsSectionsHtml(
          cardGroups,
          state.timezone,
          undefined,
          {
            hideHeaders: flatView,
            isAdmin: isAdmin(),
            rescanningChannelId,
            rescanFeedback,
          },
        );
        if (focusedChno) {
          elCardsView
            .querySelector<HTMLElement>(
              `.channel-card[data-chno="${escapeCssAttrValue(focusedChno)}"]`,
            )
            ?.focus();
        } else {
          restoreRescanFocus(elCardsView);
        }
      }
    } else {
      elCardsView.hidden = true;
      elTimelineView.hidden = isEmpty;
      if (!isEmpty) {
        renderTimeline(displayEntries);
        if (focusedChno) {
          elTimelineBody
            .querySelector<HTMLElement>(
              `.tl-ch-cell[data-chno="${escapeCssAttrValue(focusedChno)}"]`,
            )
            ?.focus();
        } else {
          restoreRescanFocus(elTimelineBody);
        }
      }
    }
    syncSidebarUi();
  };

  const withLineupQuery = (basePath: string): string => {
    if (!state.activeLineup || state.activeLineup === "default") {
      return basePath;
    }
    const sep = basePath.includes("?") ? "&" : "?";
    return `${basePath}${sep}lineup=${encodeURIComponent(state.activeLineup)}`;
  };

  // Instantiate Player & Settings controllers
  const player = createPlayerController({
    pageClientId: PAGE_CLIENT_ID,
    state,
    elOverlay,
    elBackdrop: requireEl<HTMLElement>("player-backdrop"),
    elPlayerStage: requireEl<HTMLElement>("player-stage"),
    elVideo: requireEl<WebkitHTMLVideoElement>("video-el"),
    elUnmuteBtn: requireEl<HTMLButtonElement>("video-unmute-btn"),
    elClickPlayBox: requireEl<HTMLElement>("video-click-play"),
    elClickPlayBtn: requireEl<HTMLButtonElement>("video-click-play-btn"),
    elSpinner: requireEl<HTMLElement>("video-spinner"),
    elStatusText: requireEl<HTMLElement>("video-status-text"),
    elErrorBox: requireEl<HTMLElement>("video-error"),
    elErrorText: requireEl<HTMLElement>("video-error-text"),
    elPlayerLogoWrap: requireEl<HTMLElement>("player-logo-wrap"),
    elPlayerChno: requireEl<HTMLElement>("player-chno"),
    elPlayerName: requireEl<HTMLElement>("player-name"),
    elPlayerQuality: requireEl<HTMLElement>("player-quality"),
    elPlayerLivePill: requireEl<HTMLElement>("player-live-pill"),
    elPlayerCategory: requireEl<HTMLElement>("player-category"),
    elPlayerNowTitle: requireEl<HTMLElement>("player-now-title"),
    elPlayerProgramBody: requireEl<HTMLElement>("player-program-body"),
    elPlayerUpcomingList: requireEl<HTMLElement>("player-upcoming-list"),
    elSettingsOverlay,
    requireEl,
    syncUrlFromState,
    syncModeButtons,
    withLineupQuery,
    onChannelTakenOffline: () => {
      void loadLineup();
    },
  });
  playerRef = player;

  const elSettingsEmailBadge = document.getElementById("settings-email-badge");
  const elLogViewerOverlay = document.getElementById("log-viewer-overlay");

  const settings = createSettingsController({
    elPlayerOverlay: elOverlay,
    elSettingsBtn,
    elSettingsOverlay,
    elSettingsBackdrop: document.getElementById("settings-backdrop"),
    elSettingsCloseBtn: document.getElementById("close-settings-btn"),
    elSettingsEmailBadge,
    elSettingsTabs: document.getElementById("settings-tabs"),
    elSettingsBody: document.getElementById("settings-body"),
    elSettingsStatus: document.getElementById("settings-status"),
    elSettingsReloadBtn: document.getElementById(
      "settings-reload-btn",
    ) as HTMLButtonElement | null,
    logViewer: {
      elLogViewerOverlay,
      elLogViewerBackdrop: document.getElementById("log-viewer-backdrop"),
      elLogViewerCloseBtn: document.getElementById("close-log-viewer-btn"),
      elLogViewerStreamTabs: document.getElementById("log-viewer-stream-tabs"),
      elLogViewerSourceBadge: document.getElementById(
        "log-viewer-source-badge",
      ),
      elLogViewerMeta: document.getElementById("log-viewer-meta"),
      elLogViewerBanner: document.getElementById("log-viewer-banner"),
      elLogViewerScroll: document.getElementById("log-viewer-scroll"),
      elLogViewerContent: document.getElementById("log-viewer-content"),
      elLogViewerStatus: document.getElementById("log-viewer-status"),
      elLogViewerStats: document.getElementById("log-viewer-stats"),
      elLogViewerWrapBtn: document.getElementById(
        "log-viewer-wrap-btn",
      ) as HTMLButtonElement | null,
      elLogViewerBottomBtn: document.getElementById(
        "log-viewer-bottom-btn",
      ) as HTMLButtonElement | null,
      elLogViewerCopyBtn: document.getElementById(
        "log-viewer-copy-btn",
      ) as HTMLButtonElement | null,
      elLogViewerRefreshBtn: document.getElementById(
        "log-viewer-refresh-btn",
      ) as HTMLButtonElement | null,
    },
    redirectToLogin,
    onAdminChange: () => {
      if (state.lineupMeta !== null) {
        applyFiltersAndRender();
      }
    },
  });
  settingsRef = settings;

  const syncLineupSwitcher = (): void => {
    if (!elLineupSwitcherWrap || !elLineupSelect) return;
    if (state.availableLineups.length <= 1) {
      elLineupSwitcherWrap.hidden = true;
      return;
    }
    elLineupSelect.innerHTML = state.availableLineups
      .map(
        (opt) =>
          `<option value="${escapeHtml(opt.key)}">${escapeHtml(opt.label)} (${opt.channel_count})</option>`,
      )
      .join("");
    elLineupSelect.value = state.activeLineup;
    elLineupSwitcherWrap.hidden = false;
  };

  const scheduleEpgCompletionPoll = (): void => {
    if (state.epgPollTimer !== null || destroyed) return;
    state.epgPollTimer = window.setInterval(async () => {
      if (destroyed || epgPollInFlight) return;
      epgPollInFlight = true;
      try {
        const resp = await fetch(withLineupQuery("/api/health"));
        if (destroyed) return;
        if (resp.status === 401) {
          if (state.epgPollTimer !== null) {
            window.clearInterval(state.epgPollTimer);
            state.epgPollTimer = null;
          }
          redirectToLogin();
          return;
        }
        if (!resp.ok) return;
        const health = (await resp.json()) as HealthApiResponse;
        if (destroyed) return;
        state.epgStatus = health.epg_status || null;
        if (!state.epgStatus || !state.epgStatus.refreshing) {
          if (state.epgPollTimer !== null) {
            window.clearInterval(state.epgPollTimer);
            state.epgPollTimer = null;
          }
          await loadLineup();
        }
      } catch {
        // Retry on next tick.
      } finally {
        epgPollInFlight = false;
      }
    }, 2500);
  };

  const checkAuthStatus = async (): Promise<void> => {
    try {
      const resp = await fetch("/api/auth/status");
      if (!resp.ok) return;
      const data = (await resp.json()) as AuthStatusResponse;
      if (elLogoutBtn) {
        elLogoutBtn.hidden = !data.auth_required;
      }
      if (elSettingsEmailBadge && data.email) {
        elSettingsEmailBadge.textContent = data.email;
      }
      if (data.auth_required && !data.authenticated) {
        redirectToLogin();
      }
    } catch {
      // Ignore transient offline status checks.
    }
  };

  let lineupLoadSeq = 0;

  const loadLineup = async (): Promise<boolean> => {
    const reqSeq = ++lineupLoadSeq;
    elRefreshBtn.disabled = true;
    try {
      const resp = await fetch(withLineupQuery("/api/lineup"));
      if (reqSeq !== lineupLoadSeq) return false;
      if (resp.status === 401) {
        redirectToLogin();
        return false;
      }
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = (await resp.json()) as LineupApiResponse;
      if (reqSeq !== lineupLoadSeq) return false;
      state.availableLineups = Array.isArray(data.available_lineups)
        ? data.available_lineups
        : [];
      if (data.active_lineup) {
        state.activeLineup = data.active_lineup;
      }
      syncLineupSwitcher();
      state.lineupMeta = data.lineup || {};
      state.lineupUpdatedAt =
        typeof state.lineupMeta.lineup_updated_at === "number"
          ? state.lineupMeta.lineup_updated_at
          : null;
      state.epgStatus = data.epg_status || null;
      state.timezone = resolveActiveTimezone(state.lineupMeta.timezone);
      state.categories = data.categories || [];
      state.channels = data.channels || [];
      state.missingChannels = Array.isArray(data.missing_channels)
        ? data.missing_channels
        : [];
      if (state.missingChannels.length === 0 && state.showMissing) {
        state.showMissing = false;
        syncUrlFromState({ replace: true });
      }

      const resolvedCat = resolveSelectedCategory(
        state.selectedCategory,
        state.categories,
      );
      if (resolvedCat !== state.selectedCategory) {
        state.selectedCategory = resolvedCat;
        if (resolvedCat !== "all") {
          state.showMissing = false;
        }
        syncUrlFromState({ replace: true });
      }

      if (state.activeChannel) {
        const prevId = state.activeChannel.channel_id;
        const activeChno = state.activeChannel.chno;
        const refreshedCh =
          state.channels.find(
            (c) => prevId && c.channel_id === prevId && c.chno === activeChno,
          ) ||
          state.channels.find((c) =>
            prevId && c.channel_id
              ? c.channel_id === prevId
              : c.chno === activeChno,
          );
        if (refreshedCh) {
          state.activeChannel = refreshedCh;
        } else if (!player.isActiveChannelOffline()) {
          player.markActiveChannelOffline();
        }
      }

      const providerLabel = state.lineupMeta.provider || "Bellhop";
      const marketLabel = state.lineupMeta.market || "";
      elLineupTitle.textContent = marketLabel
        ? `${providerLabel} — ${marketLabel}`
        : providerLabel;
      elLineupBadge.textContent = state.lineupMeta.lineup_id || "LIVE GUIDE";
      document.title = marketLabel
        ? `Bellhop — ${providerLabel} (${marketLabel})`
        : `Bellhop — ${providerLabel}`;

      updateClock();
      syncControlsFromState();
      applyFiltersAndRender();

      if (state.pendingChannel !== null) {
        const targetCh = state.pendingChannel;
        state.pendingChannel = null;
        if (state.channels.some((c) => c.chno === targetCh)) {
          player.openChannelOverlay(targetCh, {
            updateUrl: false,
            fromDeepLink: true,
          });
        } else {
          syncUrlFromState({ replace: true });
        }
      }

      if (state.epgStatus && state.epgStatus.refreshing) {
        scheduleEpgCompletionPoll();
      } else if (state.epgPollTimer !== null) {
        window.clearInterval(state.epgPollTimer);
        state.epgPollTimer = null;
      }
      return true;
    } catch (err: unknown) {
      if (reqSeq !== lineupLoadSeq) return false;
      elChannelCounter.textContent = `Error loading lineup: ${errorMessage(err)}`;
      return false;
    } finally {
      if (reqSeq === lineupLoadSeq && !epgRefreshInFlight) {
        elRefreshBtn.disabled = false;
      }
    }
  };

  const switchActiveLineup = (
    nextKey: string,
    {
      replaceUrl = true,
      omitLineupParam = false,
      parsed = null,
    }: {
      replaceUrl?: boolean;
      omitLineupParam?: boolean;
      parsed?: ReturnType<typeof parseUrlState> | null;
    } = {},
  ): void => {
    programModal.close({ restore: false });
    if (!elOverlay.hidden) {
      state.activeChannel = null;
      void player.closeOverlay({
        updateUrl: false,
        restoreFocusOnClose: false,
      });
    }
    state.activeLineup = nextKey;
    rescanFeedback = null;
    if (parsed) {
      state.selectedCategory = parsed.selectedCategory;
      state.showMissing = parsed.showMissing;
      state.searchRaw = parsed.searchRaw;
      state.searchQuery = parsed.searchQuery;
      state.viewMode = parsed.viewMode;
      state.timelineOffsetSec = parsed.timelineOffsetSec;
      state.streamMode = parsed.streamMode;
      state.pendingChannel = parsed.pendingChannel;
    } else {
      state.selectedCategory = "distinct";
      state.showMissing = false;
      state.timelineOffsetSec = 0;
      state.pendingChannel = null;
    }
    elTimelineView.scrollLeft = 0;
    syncControlsFromState();
    if (!parsed) {
      syncUrlFromState({ replace: replaceUrl, omitLineup: omitLineupParam });
    }
    void loadLineup();
  };

  const triggerEpgRefresh = async (): Promise<void> => {
    if (epgRefreshInFlight) return;
    epgRefreshInFlight = true;
    const labelSpan = elRefreshBtn.querySelector("span");
    elRefreshBtn.disabled = true;
    if (labelSpan) labelSpan.textContent = "Updating…";
    try {
      await fetch("/api/epg/refresh", { method: "POST" });
    } catch {
      // Still reload lineup below even if remote refresh fails.
    } finally {
      epgRefreshInFlight = false;
      if (labelSpan) labelSpan.textContent = "Refresh EPG";
    }
    if (!destroyed) {
      await loadLineup();
    }
  };

  if (elSidebarToggleBtn) {
    elSidebarToggleBtn.addEventListener("click", () => {
      if (isMobileViewport()) {
        if (mobileDrawerOpen) {
          closeMobileDrawer();
        } else {
          openMobileDrawer();
        }
        return;
      }
      desktopSidebarCollapsed = !desktopSidebarCollapsed;
      window.BellhopSettings?.setSidebarCollapsed?.(desktopSidebarCollapsed);
      syncSidebarUi();
    });
  }

  if (elSidebarCloseBtn) {
    elSidebarCloseBtn.addEventListener("click", () => {
      closeMobileDrawer();
    });
  }

  if (elSidebarBackdrop) {
    elSidebarBackdrop.addEventListener("click", () => {
      closeMobileDrawer();
    });
  }

  const onMobileMediaChange = (): void => {
    if (!isMobileViewport() && mobileDrawerOpen) {
      mobileDrawerOpen = false;
      sidebarTriggerEl = null;
    }
    syncSidebarUi();
  };
  mobileMediaQuery?.addEventListener?.("change", onMobileMediaChange);

  // Guide filter & view listeners
  elSearchInput.addEventListener("input", () => {
    state.searchRaw = elSearchInput.value;
    state.searchQuery = state.searchRaw.trim().toLowerCase();
    elSearchClear.hidden = !state.searchQuery;
    syncUrlFromState({ replace: true });
    applyFiltersAndRender();
  });

  elSearchClear.addEventListener("click", () => {
    elSearchInput.value = "";
    state.searchRaw = "";
    state.searchQuery = "";
    elSearchClear.hidden = true;
    syncUrlFromState({ replace: true });
    applyFiltersAndRender();
    elSearchInput.focus();
  });

  elCategoryList.addEventListener("click", (e: MouseEvent) => {
    const target = e.target as HTMLElement | null;
    const btn = target ? target.closest<HTMLElement>(".cat-item") : null;
    const cat = btn?.dataset["cat"];
    if (!cat) return;
    state.selectedCategory = cat;
    rescanFeedback = null;
    if (cat !== "all") {
      state.showMissing = false;
      syncControlsFromState();
    }
    syncUrlFromState();
    applyFiltersAndRender();
    if (isMobileViewport() && mobileDrawerOpen) {
      closeMobileDrawer({ restore: false });
    }
  });

  if (elShowMissingBtn) {
    elShowMissingBtn.addEventListener("click", () => {
      if (state.missingChannels.length === 0) return;
      if (!state.showMissing) {
        state.showMissing = true;
        state.selectedCategory = "all";
      } else {
        state.showMissing = false;
        rescanFeedback = null;
      }
      syncControlsFromState();
      syncUrlFromState();
      applyFiltersAndRender();
    });
  }

  document.querySelectorAll<HTMLElement>("[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      programModal.close({ restore: false });
      const nextView: ViewMode =
        btn.dataset["view"] === "grid" ? "grid" : "cards";
      urlLockedView = false;
      state.viewMode = nextView;
      window.BellhopSettings?.setViewMode?.(nextView);
      syncControlsFromState();
      syncUrlFromState();
      applyFiltersAndRender();
    });
  });

  elResetFiltersBtn.addEventListener("click", () => {
    state.selectedCategory = "distinct";
    state.showMissing = false;
    state.searchRaw = "";
    state.searchQuery = "";
    rescanFeedback = null;
    syncControlsFromState();
    syncUrlFromState();
    applyFiltersAndRender();
  });

  elRefreshBtn.addEventListener("click", () => {
    void triggerEpgRefresh();
  });

  if (elLineupSelect) {
    elLineupSelect.addEventListener("change", () => {
      const nextKey = elLineupSelect.value.trim();
      if (!nextKey || nextKey === state.activeLineup) return;
      urlLockedLineup = false;
      window.BellhopSettings?.setLineup?.(nextKey);
      switchActiveLineup(nextKey, { replaceUrl: true });
    });
  }

  if (elLogoutBtn) {
    elLogoutBtn.addEventListener("click", async () => {
      player.destroyActivePlayers(true);
      try {
        await fetch(
          `/api/auth/logout?client=${encodeURIComponent(PAGE_CLIENT_ID)}`,
          { method: "POST" },
        );
      } catch {
        // Proceed to login screen even if logout beacon fails.
      }
      window.location.replace("/login");
    });
  }

  const handleMissingRescan = async (channelId: string): Promise<void> => {
    const cleaned = channelId.trim();
    if (!isAdmin() || !cleaned || rescanningChannelId) return;
    const activeEl = document.activeElement as HTMLElement | null;
    const focusedBtn = activeEl?.closest<HTMLElement>(".missing-rescan-btn");
    if (focusedBtn?.dataset["rescanChannelId"] === cleaned) {
      const missingCh = state.missingChannels.find(
        (m) => (m.channel_id || "").trim() === cleaned,
      );
      pendingRescanFocus = {
        channelId: cleaned,
        chno: missingCh ? missingCh.chno : null,
      };
    }
    rescanFeedback = null;
    rescanningChannelId = cleaned;
    applyFiltersAndRender();
    let didRedirect = false;
    try {
      const resp = await fetch(
        `/api/admin/rescan/${encodeURIComponent(cleaned)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        },
      );
      if (destroyed) return;
      if (resp.status === 401) {
        didRedirect = true;
        pendingRescanFocus = null;
        redirectToLogin();
        return;
      }
      let payload: (Partial<AdminChannelRescanResponse> & {
        error?: string;
      }) | null = null;
      try {
        payload = (await resp.json()) as Partial<AdminChannelRescanResponse> & {
          error?: string;
        };
      } catch {
        payload = null;
      }
      if (destroyed) return;
      const serverMsg =
        typeof payload?.message === "string" && payload.message.trim()
          ? payload.message.trim()
          : typeof payload?.error === "string"
            ? payload.error.trim()
            : "";
      if (resp.status === 403) {
        rescanFeedback = {
          channelId: cleaned,
          kind: "error",
          text: serverMsg || "Admin access required.",
        };
        void settings.checkSettingsAvailability();
      } else if (!resp.ok) {
        rescanFeedback = {
          channelId: cleaned,
          kind: "error",
          text: serverMsg || `Rescan failed (HTTP ${resp.status}).`,
        };
      } else if (payload?.status === "active") {
        rescanFeedback = null;
      } else {
        const isFailure =
          payload?.status === "failed_validation" ||
          payload?.status === "busy" ||
          payload?.ok === false;
        rescanFeedback = {
          channelId: cleaned,
          kind: isFailure ? "error" : "ok",
          text: serverMsg || "No working stream found.",
        };
      }
    } catch (err: unknown) {
      if (destroyed) return;
      rescanFeedback = {
        channelId: cleaned,
        kind: "error",
        text: errorMessage(err) || "Rescan request failed.",
      };
    } finally {
      rescanningChannelId = null;
      if (!didRedirect && !destroyed) {
        const reloaded = await loadLineup();
        if (!reloaded && !destroyed) {
          applyFiltersAndRender();
        }
      }
    }
  };

  const maybeHandleMissingRescanClick = (e: MouseEvent): boolean => {
    const el = e.target as HTMLElement | null;
    const rescanBtn = el
      ? el.closest<HTMLButtonElement>(".missing-rescan-btn")
      : null;
    if (!rescanBtn) return false;
    e.preventDefault();
    e.stopPropagation();
    const cid = rescanBtn.dataset["rescanChannelId"] || "";
    if (cid) void handleMissingRescan(cid);
    return true;
  };

  const handleChannelClick = (e: MouseEvent): void => {
    if (maybeHandleMissingRescanClick(e)) return;
    const el = e.target as HTMLElement | null;
    const target = el ? el.closest<HTMLElement>("[data-chno]") : null;
    if (target) {
      player.openChannelOverlay(target.dataset["chno"]);
    }
  };
  elCardsView.addEventListener("click", handleChannelClick);
  elCardsView.addEventListener("keydown", (e: KeyboardEvent) => {
    if (e.key === "Enter" || e.key === " ") {
      const el = e.target as HTMLElement | null;
      const card = el ? el.closest<HTMLElement>("[data-chno]") : null;
      if (card) {
        e.preventDefault();
        player.openChannelOverlay(card.dataset["chno"]);
      }
    }
  });

  const activateTimelineItem = (item: HTMLElement): boolean => {
    if (item.classList.contains("is-missing")) {
      return false;
    }
    if (item.classList.contains("tl-prog")) {
      const chno = Number(item.dataset["chno"]);
      const progIdx = Number(item.dataset["progIdx"]);
      if (Number.isFinite(chno) && Number.isInteger(progIdx) && progIdx >= 0) {
        programModal.open(chno, progIdx, item);
        return true;
      }
      return false;
    }
    if (item.classList.contains("tl-ch-cell") && item.dataset["chno"]) {
      programModal.close({ restore: false });
      player.openChannelOverlay(item.dataset["chno"]);
      return true;
    }
    return false;
  };

  elTimelineBody.addEventListener("click", (e: MouseEvent) => {
    if (maybeHandleMissingRescanClick(e)) return;
    const el = e.target as HTMLElement | null;
    const item = el ? el.closest<HTMLElement>(".tl-prog, .tl-ch-cell") : null;
    if (item) {
      activateTimelineItem(item);
    }
  });
  elTimelineBody.addEventListener("keydown", (e: KeyboardEvent) => {
    const el = e.target as HTMLElement | null;
    const item = el ? el.closest<HTMLElement>(".tl-ch-cell, .tl-prog") : null;
    if (!item) return;

    if (e.key === "Enter" || e.key === " ") {
      if (activateTimelineItem(item)) {
        e.preventDefault();
      }
      return;
    }

    const row = item.closest<HTMLElement>(".tl-row");
    if (!row) return;

    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      const rowItems = Array.from(
        row.querySelectorAll<HTMLElement>(".tl-ch-cell, .tl-prog"),
      );
      const idx = rowItems.indexOf(item);
      if (idx === -1) return;
      const next = rowItems[idx + (e.key === "ArrowRight" ? 1 : -1)];
      if (next) {
        e.preventDefault();
        next.focus();
      }
      return;
    }

    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const allRows = Array.from(
        elTimelineBody.querySelectorAll<HTMLElement>(".tl-row:not(.is-missing)"),
      );
      const rIdx = allRows.indexOf(row);
      if (rIdx === -1) return;
      const targetRow = allRows[rIdx + (e.key === "ArrowDown" ? 1 : -1)];
      const targetCell = targetRow?.querySelector<HTMLElement>(
        ".tl-ch-cell:not(.is-missing)",
      );
      if (targetCell) {
        e.preventDefault();
        targetCell.focus();
      }
    }
  });

  elTimelineHeader.addEventListener("click", (e: MouseEvent) => {
    const el = e.target as HTMLElement | null;
    const shiftBtn = el ? el.closest<HTMLElement>("[data-tl-shift]") : null;
    if (!shiftBtn) return;
    const val = Number(shiftBtn.dataset["tlShift"]);
    if (val === 0) {
      state.timelineOffsetSec = 0;
      elTimelineView.scrollLeft = 0;
    } else {
      state.timelineOffsetSec = Math.max(
        -7200,
        Math.min(8 * 3600, state.timelineOffsetSec + val),
      );
    }
    syncUrlFromState({ replace: true });
    renderTimeline();
  });

  const onPopState = (event?: PopStateEvent): void => {
    const histState =
      (event?.state as { viewMode?: unknown; lineup?: unknown } | null) ??
      null;
    const params = new URLSearchParams(window.location.search);
    urlLockedView = params.has("view");
    urlLockedLineup = params.has("lineup");
    const viewFallback: ViewMode =
      !urlLockedView &&
      (histState?.viewMode === "cards" || histState?.viewMode === "grid")
        ? histState.viewMode
        : getSavedViewMode();
    const lineupFallback: string =
      !urlLockedLineup &&
      typeof histState?.lineup === "string" &&
      histState.lineup.trim()
        ? histState.lineup.trim()
        : getSavedLineup();

    const rawParsed = parseUrlState(
      window.location.search,
      window.location.hash,
      [],
      { viewMode: viewFallback, lineup: lineupFallback },
    );
    if (state.availableLineups.length > 1) {
      const nextLineup =
        rawParsed.lineup ||
        state.availableLineups.find((l) => l.is_default)?.key ||
        state.activeLineup;
      if (nextLineup && nextLineup !== state.activeLineup) {
        switchActiveLineup(nextLineup, { parsed: rawParsed });
        return;
      }
    }

    const targetChno = readStateFromUrl({
      viewMode: viewFallback,
      lineup: lineupFallback,
    });
    syncControlsFromState();
    applyFiltersAndRender();

    if (targetChno !== null) {
      const targetExists = state.channels.some((c) => c.chno === targetChno);
      const targetIsOffline =
        player.isActiveChannelOffline() &&
        state.activeChannel?.chno === targetChno;
      if (!targetExists || targetIsOffline) {
        syncUrlFromState({ replace: true });
      } else {
        programModal.close({ restore: false });
        if (!state.activeChannel || state.activeChannel.chno !== targetChno) {
          player.openChannelOverlay(targetChno, { updateUrl: false });
        }
      }
    } else if (state.activeChannel) {
      void player.closeOverlay({ updateUrl: false });
    }
  };
  window.addEventListener("popstate", onPopState);

  // Delegated capture-phase fallback for broken channel logo images (CSP-safe).
  const onDocumentImageError = (event: Event): void => {
    const target = event.target;
    if (!(target instanceof HTMLImageElement)) return;
    const fallback = target.dataset["logoFallback"];
    if (fallback === undefined) return;
    const span = document.createElement("span");
    span.className = "logo-fallback";
    span.textContent = fallback || "TV";
    target.replaceWith(span);
  };
  document.addEventListener("error", onDocumentImageError, true);

  // Global keyboard shortcuts & modal focus traps.
  const onWindowKeydown = (e: KeyboardEvent): void => {
    const target = e.target as HTMLElement | null;
    const tag = target?.tagName || "";
    const inInput = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";

    if (elLogViewerOverlay && settings.isLogViewerOpen()) {
      if (e.key === "Escape") {
        e.preventDefault();
        settings.closeLogViewerModal();
      } else if (e.key === "Tab") {
        trapFocusInContainer(elLogViewerOverlay, e);
      }
      return;
    }

    if (elSettingsOverlay && !elSettingsOverlay.hidden) {
      if (e.key === "Escape") {
        e.preventDefault();
        settings.closeSettingsDrawer();
      } else if (e.key === "Tab") {
        trapFocusInContainer(elSettingsOverlay, e);
      }
      return;
    }

    if (!elOverlay.hidden) {
      if (e.key === "Escape") {
        e.preventDefault();
        void player.closeOverlay();
      } else if (e.key === "Tab") {
        trapFocusInContainer(elOverlay, e);
      } else if ((e.key === "f" || e.key === "F") && !inInput) {
        e.preventDefault();
        void player.toggleFullscreen();
      } else if (e.key === "ArrowUp" && !inInput) {
        e.preventDefault();
        player.stepChannel(-1);
      } else if (e.key === "ArrowDown" && !inInput) {
        e.preventDefault();
        player.stepChannel(1);
      }
      return;
    }

    if (elProgramOverlay && programModal.isOpen()) {
      if (e.key === "Escape") {
        e.preventDefault();
        programModal.close();
      } else if (e.key === "Tab") {
        trapFocusInContainer(elProgramOverlay, e);
      }
      return;
    }

    if (isMobileViewport() && mobileDrawerOpen && elSidebar) {
      if (e.key === "Escape") {
        e.preventDefault();
        closeMobileDrawer();
      } else if (e.key === "Tab") {
        trapFocusInContainer(elSidebar, e);
      }
      return;
    }

    if (e.key === "/" && !inInput) {
      e.preventDefault();
      elSearchInput.focus();
    }
  };
  window.addEventListener("keydown", onWindowKeydown);

  const onPageHide = (): void => {
    if (state.activeChannel && !player.isActiveChannelOffline()) {
      navigator.sendBeacon(
        `/api/tuner/release?client=${encodeURIComponent(PAGE_CLIENT_ID)}`,
      );
    }
  };
  window.addEventListener("pagehide", onPageHide);

  // 30s tick: update clock + progress bars in place (re-render on boundary or
  // timeline half-hour window rollover).
  const tickTimerId = window.setInterval(() => {
    updateClock();
    if (state.channels.length === 0) return;
    const nowSec = Math.floor(Date.now() / 1000);
    const boundaryCrossed = refreshScheduleWindows(state.channels, nowSec);
    const timelineWindowRolled =
      state.viewMode === "grid" &&
      computeTimelineGeometry(nowSec, state.timelineOffsetSec).windowStart !==
        lastTimelineWindowStart;
    if (boundaryCrossed) {
      applyFiltersAndRender();
      player.refreshActiveOverlayEpg();
    } else if (timelineWindowRolled) {
      renderTimeline();
      player.tickOverlayEpg(nowSec);
    } else {
      updateLiveProgressInPlace({
        viewMode: state.viewMode,
        elCardsView,
        elTimelineHeader,
        elTimelineBody,
        channels: state.filteredChannels,
        timelineOffsetSec: state.timelineOffsetSec,
        nowSec,
      });
      player.tickOverlayEpg(nowSec);
    }
    if (programModal.isOpen()) {
      programModal.render(nowSec);
    }
  }, 30000);

  const updatePoller = createLineupUpdatePoller({
    intervalMs:
      window.BellhopUpdateCheckIntervalMs ?? DEFAULT_UPDATE_CHECK_INTERVAL_MS,
    getKnownUpdatedAt: () => state.lineupUpdatedAt,
    getKnownEpgUpdatedAt: () => state.epgStatus?.last_updated ?? null,
    fetchHealth: async () => {
      const resp = await fetch(withLineupQuery("/api/health"));
      if (resp.status === 401) {
        redirectToLogin();
        return null;
      }
      if (!resp.ok) return null;
      return (await resp.json()) as HealthApiResponse;
    },
    onHealthChecked: (health) => {
      if (health.epg_status) {
        state.epgStatus = health.epg_status;
        if (state.epgStatus.refreshing) {
          scheduleEpgCompletionPoll();
        }
      }
    },
    onUpdateDetected: async (health) => {
      if (
        typeof health.lineup_updated_at === "number" &&
        health.lineup_updated_at !== state.lineupUpdatedAt
      ) {
        rescanFeedback = null;
      }
      await loadLineup();
    },
  });
  updatePoller.start();

  const onVisibilityChange = (): void => {
    if (document.visibilityState === "visible") {
      void updatePoller.checkNow();
    }
  };
  document.addEventListener("visibilitychange", onVisibilityChange);

  let resizeTimerId: ReturnType<typeof setTimeout> | null = null;
  const onViewportResize = (): void => {
    if (resizeTimerId !== null) {
      clearTimeout(resizeTimerId);
    }
    resizeTimerId = setTimeout(() => {
      resizeTimerId = null;
      const nextStickyWidthPx = readTimelineStickyColWidthPx();
      if (nextStickyWidthPx === lastTimelineStickyWidthPx) return;
      lastTimelineStickyWidthPx = nextStickyWidthPx;
      if (
        state.viewMode === "grid" &&
        resolveDisplayedEntries().displayEntries.length > 0
      ) {
        renderTimeline();
      }
    }, 120);
  };
  window.addEventListener("resize", onViewportResize);
  window.addEventListener("orientationchange", onViewportResize);

  const unsubThemeLogos =
    window.BellhopSettings?.subscribe?.((next, source) => {
      const nextTheme: ThemeMode =
        next.ui.theme === "light" ? "light" : "dark";
      syncRenderedLogoThemes(document, nextTheme);
      desktopSidebarCollapsed = Boolean(next.ui.sidebarCollapsed);
      syncSidebarUi();
      if (source !== "storage") return;

      if (!urlLockedView) {
        const nextView: ViewMode =
          next.ui.viewMode === "grid" ? "grid" : "cards";
        if (state.viewMode !== nextView) {
          programModal.close({ restore: false });
          state.viewMode = nextView;
          syncControlsFromState();
          applyFiltersAndRender();
        }
      }
      if (!urlLockedLineup && state.availableLineups.length > 1) {
        const savedKey =
          typeof next.ui.lineup === "string" ? next.ui.lineup.trim() : "";
        const targetLineup =
          savedKey ||
          state.availableLineups.find((l) => l.is_default)?.key ||
          "";
        if (
          targetLineup &&
          targetLineup !== state.activeLineup &&
          state.availableLineups.some((l) => l.key === targetLineup)
        ) {
          switchActiveLineup(targetLineup, {
            replaceUrl: true,
            omitLineupParam: true,
          });
        }
      }
    }) ?? null;
  const unsubThemeToggle =
    window.BellhopSettings && elThemeToggleBtn
      ? window.BellhopSettings.bindThemeToggle(elThemeToggleBtn)
      : null;
  state.pendingChannel = readStateFromUrl();
  try {
    if (!window.history.state) {
      window.history.replaceState(
        { viewMode: state.viewMode, lineup: state.activeLineup },
        "",
        `${window.location.pathname}${window.location.search}${window.location.hash}`,
      );
    }
  } catch {
    // Ignore history errors in restricted frames.
  }
  syncControlsFromState();
  syncSidebarUi();
  updateClock();
  void checkAuthStatus();
  void settings.checkSettingsAvailability();
  void loadLineup();

  const destroy = (): void => {
    destroyed = true;
    unsubThemeLogos?.();
    unsubThemeToggle?.();
    player.destroyActivePlayers(false);
    settings.destroy();
    window.clearInterval(tickTimerId);
    if (resizeTimerId !== null) {
      clearTimeout(resizeTimerId);
      resizeTimerId = null;
    }
    if (state.epgPollTimer !== null) {
      window.clearInterval(state.epgPollTimer);
      state.epgPollTimer = null;
    }
    updatePoller.stop();
    window.removeEventListener("popstate", onPopState);
    document.removeEventListener("error", onDocumentImageError, true);
    window.removeEventListener("keydown", onWindowKeydown);
    window.removeEventListener("pagehide", onPageHide);
    window.removeEventListener("resize", onViewportResize);
    window.removeEventListener("orientationchange", onViewportResize);
    mobileMediaQuery?.removeEventListener?.("change", onMobileMediaChange);
    document.removeEventListener("visibilitychange", onVisibilityChange);
  };

  return { destroy };
};

if (typeof document !== "undefined" && document.getElementById("guide-main")) {
  initGuideApp();
}
