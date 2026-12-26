/**
 * DOM rendering, focus-trap utilities, and in-place 30s live progress updates
 * for the Bellhop Web Guide (Cards & 2D Timeline).
 */

import {
  type CategorySummaryItem,
  type ChannelCategoryGroup,
  type GuideEntry,
  TIMELINE_SLOT_COUNT,
  TIMELINE_SLOT_SEC,
  TIMELINE_STICKY_COL_DEFAULT_PX,
  computeProgramProgressPct,
  computeTimelineGeometry,
  describeMissingStatus,
  escapeHtml,
  formatAirDateMeta,
  formatChannelNumber,
  formatDurationMinutes,
  formatProgramDate,
  formatProgramSubtitle,
  formatTime,
  formatTimeRange,
  isMissingChannel,
  isProgramLive,
  makeInitials,
  programKey,
  qualityBadgeClass,
} from "./guide_logic.js";

const FOCUSABLE_SELECTOR = [
  "button:not([disabled]):not([tabindex='-1'])",
  "[href]",
  "input:not([disabled]):not([type='hidden']):not([tabindex='-1'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "video[controls]",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

export const escapeCssAttrValue = (raw: string): string =>
  typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(raw)
    : raw.replace(/["\\]/g, "\\$&");

const safeLogoUrl = (raw: string): string => {
  const trimmed = raw.trim();
  return /^(?:\/(?!\/)|https?:\/\/)/i.test(trimmed) ? trimmed : "";
};

const clampProgressPct = (raw: unknown): number =>
  typeof raw === "number" && Number.isFinite(raw)
    ? Math.max(0, Math.min(100, raw))
    : 0;

export const handleTablistKeydown = <T>(
  e: KeyboardEvent,
  opts: {
    items: readonly T[];
    activeItem: T;
    onSelect: (item: T) => void;
  },
): boolean => {
  if (
    e.key !== "ArrowRight" &&
    e.key !== "ArrowLeft" &&
    e.key !== "Home" &&
    e.key !== "End"
  ) {
    return false;
  }
  const { items, activeItem, onSelect } = opts;
  if (items.length === 0) return false;
  e.preventDefault();
  let target: T | undefined;
  if (e.key === "Home") {
    target = items[0];
  } else if (e.key === "End") {
    target = items[items.length - 1];
  } else {
    const curIdx = items.indexOf(activeItem);
    const delta = e.key === "ArrowRight" ? 1 : -1;
    const nextIdx =
      ((curIdx >= 0 ? curIdx : 0) + delta + items.length) % items.length;
    target = items[nextIdx];
  }
  if (target !== undefined) {
    onSelect(target);
  }
  return true;
};

export const getVisibleFocusable = (container: HTMLElement): HTMLElement[] =>
  Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => !el.hidden && !el.closest("[hidden]"),
  );

export const trapFocusInContainer = (
  container: HTMLElement,
  e: KeyboardEvent,
): void => {
  if (e.key !== "Tab") return;
  const focusable = getVisibleFocusable(container);
  if (focusable.length === 0) {
    e.preventDefault();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (!first || !last) return;
  const active = document.activeElement as HTMLElement | null;
  if (e.shiftKey) {
    if (!active || active === first || !container.contains(active)) {
      e.preventDefault();
      last.focus();
    }
  } else if (!active || active === last || !container.contains(active)) {
    e.preventDefault();
    first.focus();
  }
};

const isFocusableControl = (el: HTMLElement | null): el is HTMLElement =>
  Boolean(
    el &&
      el.isConnected &&
      !el.hidden &&
      !el.closest("[hidden]") &&
      !(el as { disabled?: boolean }).disabled &&
      el.getAttribute("aria-disabled") !== "true",
  );

export const restoreFocus = (
  saved: HTMLElement | null,
  fallback?: HTMLElement | null,
): void => {
  const candidate = isFocusableControl(saved)
    ? saved
    : isFocusableControl(fallback ?? null)
      ? fallback!
      : null;
  candidate?.focus();
};

/**
 * Replace `container.innerHTML` while keeping keyboard focus inside `container`
 * by matching the previously focused element's `id`, `data-focus-key`, or
 * `data-open-log-stream`.
 */
export const replaceHtmlPreservingFocus = (
  container: HTMLElement,
  html: string,
): void => {
  const active =
    typeof document !== "undefined"
      ? (document.activeElement as HTMLElement | null)
      : null;
  const inContainer = Boolean(active && container.contains(active));
  const focusedId = inContainer && active?.id ? active.id : "";
  const focusedKey =
    inContainer && active ? active.dataset?.["focusKey"] || "" : "";
  const focusedLogStream =
    inContainer && active ? active.dataset?.["openLogStream"] || "" : "";

  container.innerHTML = html;

  if (!inContainer || typeof document === "undefined") return;
  let nextFocus: HTMLElement | null = focusedId
    ? document.getElementById(focusedId)
    : null;
  if (!nextFocus && focusedKey) {
    nextFocus = container.querySelector<HTMLElement>(
      `[data-focus-key="${escapeCssAttrValue(focusedKey)}"]`,
    );
  }
  if (!nextFocus && focusedLogStream) {
    nextFocus = container.querySelector<HTMLElement>(
      `[data-open-log-stream="${escapeCssAttrValue(focusedLogStream)}"]`,
    );
  }
  if (nextFocus && container.contains(nextFocus) && isFocusableControl(nextFocus)) {
    nextFocus.focus();
  }
};

/** Handle Escape close & Tab focus-trap for an active modal overlay. */
export const handleModalOverlayKeydown = (
  overlay: HTMLElement,
  e: KeyboardEvent,
  onClose: () => void,
): boolean => {
  if (e.key === "Escape") {
    e.preventDefault();
    onClose();
    return true;
  }
  if (e.key === "Tab") {
    trapFocusInContainer(overlay, e);
    return true;
  }
  return false;
};

/** Set a password input's visibility and synchronize its Show/Hide button ARIA. */
export const setPasswordFieldVisibility = (
  input: HTMLInputElement | null,
  btn: HTMLButtonElement | null,
  visible: boolean,
  opts: { showLabel?: string; hideLabel?: string } = {},
): void => {
  const showLabel = opts.showLabel ?? "Show";
  const hideLabel = opts.hideLabel ?? "Hide";
  if (input) input.type = visible ? "text" : "password";
  if (!btn) return;
  const action = visible ? hideLabel : showLabel;
  btn.textContent = action;
  btn.setAttribute("aria-pressed", visible ? "true" : "false");
  const fieldLabel = btn.dataset?.["toggleLabel"];
  if (fieldLabel) {
    btn.setAttribute("aria-label", `${action} ${fieldLabel}`);
  }
};

/**
 * Toggle the password `<input>` referenced by `btn.dataset.togglePassword`
 * between `"password"` and `"text"`. Returns the new visibility state.
 */
export const togglePasswordFieldVisibility = (
  btn: HTMLButtonElement | null,
  opts: { showLabel?: string; hideLabel?: string } = {},
): boolean => {
  if (!btn || typeof document === "undefined") return false;
  const targetId = btn.dataset?.["togglePassword"] || "";
  if (!targetId) return false;
  const input = document.getElementById(targetId) as HTMLInputElement | null;
  if (!input) return false;
  const visible = input.type === "password";
  setPasswordFieldVisibility(input, btn, visible, opts);
  return visible;
};

/** Reset every `[data-toggle-password]` input + button inside `root` to masked. */
export const resetPasswordFieldToggles = (root: ParentNode | null): void => {
  if (!root || typeof document === "undefined") return;
  for (const toggleBtn of root.querySelectorAll<HTMLButtonElement>(
    "[data-toggle-password]",
  )) {
    const targetId = toggleBtn.dataset?.["togglePassword"] || "";
    const input = targetId
      ? (document.getElementById(targetId) as HTMLInputElement | null)
      : null;
    setPasswordFieldVisibility(input, toggleBtn, false);
  }
};

export interface ClipboardCopyHelper {
  copyText(text: string, fallbackInput?: HTMLInputElement | null): Promise<void>;
  flashButtonLabel(
    btn: HTMLButtonElement | null | undefined,
    tempLabel?: string,
    durationMs?: number,
  ): void;
  flashButtonClass(
    btn: HTMLButtonElement | null | undefined,
    className?: string,
    durationMs?: number,
  ): void;
  clearTimers(): void;
}

const copyViaTextareaExecCommand = (text: string): boolean => {
  if (typeof document === "undefined" || !document.body) return false;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  if (ta.style) {
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
  }
  const prevActive = document.activeElement as HTMLElement | null;
  document.body.appendChild(ta);
  try {
    if (typeof ta.focus === "function") ta.focus();
    if (typeof ta.select === "function") ta.select();
    const docCompat = document as Document & {
      execCommand?: (commandId: string) => boolean;
    };
    return typeof docCompat.execCommand === "function"
      ? Boolean(docCompat.execCommand("copy"))
      : false;
  } finally {
    const parent = ta.parentNode as { removeChild?: (node: Node) => void } | null;
    if (typeof (ta as { remove?: () => void }).remove === "function") {
      ta.remove();
    } else if (parent && typeof parent.removeChild === "function") {
      parent.removeChild(ta);
    }
    if (prevActive && prevActive.isConnected && typeof prevActive.focus === "function") {
      prevActive.focus();
    }
  }
};

/**
 * Clipboard copy + double-click-safe temporary button-label helper.
 * Uses `navigator.clipboard.writeText` when available and falls back to an
 * offscreen `<textarea>` + `execCommand("copy")` on plain HTTP origins.
 */
export const createClipboardCopyHelper = (): ClipboardCopyHelper => {
  const activeTimers = new Map<
    HTMLButtonElement,
    { defaultLabel: string; timerId: number }
  >();
  const activeClassTimers = new Map<
    HTMLButtonElement,
    { className: string; timerId: number }
  >();

  const setTimerFn = (cb: () => void, ms: number): number =>
    typeof window !== "undefined" && typeof window.setTimeout === "function"
      ? window.setTimeout(cb, ms)
      : (globalThis.setTimeout(cb, ms) as unknown as number);
  const clearTimerFn = (id: number): void => {
    if (typeof window !== "undefined" && typeof window.clearTimeout === "function") {
      window.clearTimeout(id);
    } else {
      globalThis.clearTimeout(id);
    }
  };

  return {
    async copyText(
      text: string,
      fallbackInput?: HTMLInputElement | null,
    ): Promise<void> {
      if (
        typeof navigator !== "undefined" &&
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === "function"
      ) {
        await navigator.clipboard.writeText(text);
        return;
      }
      if (fallbackInput) {
        const prevType = fallbackInput.type;
        if (prevType === "password") fallbackInput.type = "text";
        fallbackInput.select();
        if (typeof document !== "undefined") {
          const docCompat = document as Document & {
            execCommand?: (commandId: string) => boolean;
          };
          if (typeof docCompat.execCommand === "function") {
            docCompat.execCommand("copy");
          }
        }
        if (prevType === "password") fallbackInput.type = prevType;
        return;
      }
      if (!copyViaTextareaExecCommand(text)) {
        throw new Error(
          "Clipboard access unavailable; copy manually over HTTPS or grant permission.",
        );
      }
    },
    flashButtonLabel(
      btn: HTMLButtonElement | null | undefined,
      tempLabel = "Copied",
      durationMs = 1500,
    ): void {
      if (!btn) return;
      const existing = activeTimers.get(btn);
      const defaultLabel = existing
        ? existing.defaultLabel
        : btn.textContent || "Copy";
      if (existing) {
        clearTimerFn(existing.timerId);
        activeTimers.delete(btn);
      }
      btn.textContent = tempLabel;
      const timerId = setTimerFn(() => {
        activeTimers.delete(btn);
        btn.textContent = defaultLabel;
      }, durationMs);
      // Guard synchronous test stubs (where `setTimeout` invokes cb before returning).
      if (btn.textContent === tempLabel) {
        activeTimers.set(btn, { defaultLabel, timerId });
      }
    },
    flashButtonClass(
      btn: HTMLButtonElement | null | undefined,
      className = "is-copied",
      durationMs = 1500,
    ): void {
      if (!btn) return;
      const existing = activeClassTimers.get(btn);
      if (existing) {
        clearTimerFn(existing.timerId);
        btn.classList.remove(existing.className);
        activeClassTimers.delete(btn);
      }
      btn.classList.add(className);
      const timerId = setTimerFn(() => {
        activeClassTimers.delete(btn);
        btn.classList.remove(className);
      }, durationMs);
      if (btn.classList.contains(className)) {
        activeClassTimers.set(btn, { className, timerId });
      }
    },
    clearTimers(): void {
      for (const entry of activeTimers.values()) {
        clearTimerFn(entry.timerId);
      }
      activeTimers.clear();
      for (const entry of activeClassTimers.values()) {
        clearTimerFn(entry.timerId);
      }
      activeClassTimers.clear();
    },
  };
};

export const readTimelineStickyColWidthPx = (): number => {
  try {
    const raw = window
      .getComputedStyle(document.documentElement)
      .getPropertyValue("--tl-col-width")
      .trim();
    const parsed = parseFloat(raw);
    return Number.isFinite(parsed) && parsed > 0
      ? parsed
      : TIMELINE_STICKY_COL_DEFAULT_PX;
  } catch {
    return TIMELINE_STICKY_COL_DEFAULT_PX;
  }
};

export const currentUiTheme = (): ThemeMode => {
  if (
    typeof document !== "undefined" &&
    document.documentElement?.dataset["theme"] === "light"
  ) {
    return "light";
  }
  if (
    typeof window !== "undefined" &&
    window.BellhopSettings?.getTheme?.() === "light"
  ) {
    return "light";
  }
  return "dark";
};

export const resolveChannelLogo = (
  ch: Pick<PublicChannel, "logo" | "logo_light">,
  theme: ThemeMode = currentUiTheme(),
): string =>
  theme === "light" ? ch.logo_light || ch.logo : ch.logo || ch.logo_light;

export const syncRenderedLogoThemes = (
  root: ParentNode,
  theme: ThemeMode,
): void => {
  root
    .querySelectorAll<HTMLImageElement>("img[data-logo-dark]")
    .forEach((img) => {
      const next = safeLogoUrl(
        theme === "light"
          ? img.dataset["logoLight"] || img.dataset["logoDark"] || ""
          : img.dataset["logoDark"] || img.dataset["logoLight"] || "",
      );
      if (next && img.getAttribute("src") !== next) {
        img.setAttribute("src", next);
      }
    });
};

export const renderLogoHtml = (
  ch: PublicChannel,
  theme: ThemeMode = currentUiTheme(),
): string => {
  const fallback = escapeHtml(makeInitials(ch.callsign || ch.name));
  const darkLogo = safeLogoUrl(ch.logo || ch.logo_light || "");
  const lightLogo = safeLogoUrl(ch.logo_light || ch.logo || "");
  const src = resolveChannelLogo({ logo: darkLogo, logo_light: lightLogo }, theme);
  if (!src) {
    return `<span class="logo-fallback">${fallback}</span>`;
  }
  return `<img src="${escapeHtml(src)}" alt="${escapeHtml(ch.name)}" loading="lazy" data-logo-dark="${escapeHtml(darkLogo)}" data-logo-light="${escapeHtml(lightLogo)}" data-logo-fallback="${fallback}" />`;
};

export const renderCategoriesHtml = (
  summaries: readonly CategorySummaryItem[],
): string =>
  summaries
    .map(
      (item) => `
      <button class="cat-item ${item.isActive ? "active" : ""}${item.isEmpty ? " is-empty" : ""}" data-cat="${escapeHtml(item.category_id)}">
        <span>${escapeHtml(item.category_name)}</span>
        <span class="${escapeHtml(item.countClass)}">${escapeHtml(String(item.badge))}</span>
      </button>
    `,
    )
    .join("");

const renderQualityBadgeHtml = (tier: string | null | undefined): string => {
  const qTier = tier && tier !== "unknown" ? tier.toUpperCase() : "";
  return qTier
    ? `<span class="quality-badge ${qualityBadgeClass(tier)}">${escapeHtml(qTier)}</span>`
    : "";
};

export interface RescanFeedback {
  channelId: string;
  kind: "ok" | "error";
  text: string;
}

export interface MissingRenderOpts {
  isAdmin?: boolean;
  rescanningChannelId?: string | null;
  rescanFeedback?: RescanFeedback | null;
}

const renderMissingRescanBtnHtml = (
  ch: MissingChannel,
  opts?: MissingRenderOpts,
): string => {
  const cid = (ch.channel_id || "").trim();
  if (!opts?.isAdmin || ch.status !== "failed_validation" || !cid) {
    return "";
  }
  const chLabel = formatChannelNumber(ch);
  const anyBusy = Boolean(opts.rescanningChannelId);
  const isBusy = opts.rescanningChannelId === cid;
  const label = isBusy ? "Rescanning…" : "Rescan";
  const ariaLabel = `Rescan ${chLabel} ${ch.name}`;
  const title = isBusy
    ? `Rescanning ${chLabel} ${ch.name}…`
    : `Rescan ${chLabel} ${ch.name}`;
  return `<button type="button" class="missing-rescan-btn${isBusy ? " is-busy" : ""}" data-rescan-channel-id="${escapeHtml(cid)}" aria-label="${escapeHtml(ariaLabel)}" title="${escapeHtml(title)}"${anyBusy ? " disabled" : ""}>${label}</button>`;
};

const renderMissingFeedbackHtml = (
  ch: MissingChannel,
  opts?: MissingRenderOpts,
): string => {
  const cid = (ch.channel_id || "").trim();
  const fb = opts?.rescanFeedback;
  if (!fb || !cid || fb.channelId !== cid) {
    return "";
  }
  const kindClass = fb.kind === "ok" ? "is-ok" : "is-error";
  return `<span class="missing-rescan-status ${kindClass}" role="status">${escapeHtml(fb.text)}</span>`;
};

export const renderMissingCardHtml = (
  ch: MissingChannel,
  opts?: MissingRenderOpts,
): string => {
  const chLabel = formatChannelNumber(ch);
  const meta = describeMissingStatus(ch.status);
  const reasonText = (ch.reason || meta.defaultHint).trim();
  const csSpan = ch.callsign
    ? `<span class="card-callsign">${escapeHtml(ch.callsign)}</span><span class="card-sub-sep" aria-hidden="true">&bull;</span>`
    : "";
  const initials = escapeHtml(makeInitials(ch.callsign || ch.name));
  const rescanBtnHtml = renderMissingRescanBtnHtml(ch, opts);
  const feedbackHtml = renderMissingFeedbackHtml(ch, opts);
  return `
    <article class="channel-card is-missing" data-missing-chno="${escapeHtml(String(ch.chno))}" aria-label="${escapeHtml(ch.name)} — ${escapeHtml(meta.label)}">
      <div class="card-top">
        <div class="logo-tile is-missing"><span class="logo-fallback">${initials}</span></div>
        <div class="card-ident">
          <div class="card-title-row">
            <span class="chno-pill">${escapeHtml(chLabel)}</span>
            <span class="ch-name" title="${escapeHtml(ch.name)}">${escapeHtml(ch.name)}</span>
          </div>
          <div class="card-sub-row">${csSpan}<span class="missing-chip ${meta.cssModifier}" title="${escapeHtml(reasonText)}">${escapeHtml(meta.label)}</span></div>
        </div>
      </div>
      <div class="card-epg is-missing">
        <div class="epg-empty" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</div>
        ${feedbackHtml}
        ${rescanBtnHtml}
      </div>
    </article>
  `;
};

export const renderCardHtml = (
  ch: GuideEntry,
  timezone: string,
  theme: ThemeMode = currentUiTheme(),
  opts?: MissingRenderOpts,
): string => {
  if (isMissingChannel(ch)) {
    return renderMissingCardHtml(ch, opts);
  }
  const qBadge = renderQualityBadgeHtml(ch.quality_tier);
  const csText = ch.callsign ? `${escapeHtml(ch.callsign)} • ` : "";

  let epgHtml = `<div class="epg-empty">Live stream ready — no schedule listing at this hour</div>`;
  if (ch.now_playing) {
    const np = ch.now_playing;
    const pct = clampProgressPct(np.progress_pct);
    const nextRow = ch.up_next
      ? `<div class="epg-next-row"><strong>Next ${formatTime(ch.up_next.start_timestamp, timezone)}:</strong> ${escapeHtml(ch.up_next.title)}</div>`
      : "";
    const descRow = np.description
      ? `<div class="epg-desc-snippet">${escapeHtml(np.description)}</div>`
      : "";
    epgHtml = `
      <div class="epg-now-header">
        <div class="epg-now-title" title="${escapeHtml(np.title)}">${escapeHtml(np.title)}</div>
        <div class="epg-now-time">${formatTimeRange(np.start_timestamp, np.stop_timestamp, timezone)}</div>
      </div>
      <div class="progress-track"><div class="progress-fill" style="width:${pct.toFixed(1)}%"></div></div>
      ${descRow}
      ${nextRow}
    `;
  } else if (ch.up_next) {
    epgHtml = `
      <div class="epg-next-row">
        <strong>Upcoming ${formatTime(ch.up_next.start_timestamp, timezone)}:</strong> ${escapeHtml(ch.up_next.title)}
      </div>
    `;
  }

  return `
    <article class="channel-card" data-chno="${ch.chno}" tabindex="0" role="button" aria-label="Watch ${escapeHtml(ch.name)}">
      <div class="card-top">
        <div class="logo-tile">${renderLogoHtml(ch, theme)}</div>
        <div class="card-ident">
          <div class="card-title-row">
            <span class="chno-pill">${escapeHtml(formatChannelNumber(ch))}</span>
            <span class="ch-name" title="${escapeHtml(ch.name)}">${escapeHtml(ch.name)}</span>
            ${qBadge}
          </div>
          <div class="card-sub-row">${csText}${escapeHtml(ch.category_name)}</div>
        </div>
        <div class="play-hint" title="Watch Live">&#9654;</div>
      </div>
      <div class="card-epg">${epgHtml}</div>
    </article>
  `;
};

export const renderCardsSectionsHtml = (
  groups: readonly ChannelCategoryGroup[],
  timezone: string,
  theme: ThemeMode = currentUiTheme(),
  opts: MissingRenderOpts & {
    hideHeaders?: boolean;
  } = {},
): string => {
  const hideHeaders = Boolean(opts.hideHeaders);
  let html = "";
  for (const grp of groups) {
    const cardsHtml = grp.channels
      .map((ch) => renderCardHtml(ch, timezone, theme, opts))
      .join("");
    if (hideHeaders || !grp.category_name) {
      html += `<div class="cards-grid">${cardsHtml}</div>`;
      continue;
    }
    html += `
      <div class="category-section">
        <div class="category-section-header">
          <span class="category-section-title">${escapeHtml(grp.category_name)}</span>
          <span class="category-section-count">${grp.channels.length} ${grp.channels.length === 1 ? "channel" : "channels"}</span>
        </div>
        <div class="cards-grid">${cardsHtml}</div>
      </div>
    `;
  }
  return html;
};

export const renderTimelineViewDom = (opts: {
  elTimelineView: HTMLElement;
  elTimelineHeader: HTMLElement;
  elTimelineBody: HTMLElement;
  groups: readonly ChannelCategoryGroup[];
  timezone: string;
  timelineOffsetSec: number;
  nowSec: number;
  theme?: ThemeMode;
  hideCategoryHeaders?: boolean;
  showCategoryChip?: boolean;
  isAdmin?: boolean;
  rescanningChannelId?: string | null;
  rescanFeedback?: RescanFeedback | null;
}): void => {
  const {
    elTimelineView,
    elTimelineHeader,
    elTimelineBody,
    groups,
    timezone,
    timelineOffsetSec,
    nowSec,
    theme = currentUiTheme(),
    hideCategoryHeaders = false,
    showCategoryChip = false,
    isAdmin = false,
    rescanningChannelId = null,
    rescanFeedback = null,
  } = opts;
  const prevScrollLeft = elTimelineView.scrollLeft;
  const prevScrollTop = elTimelineView.scrollTop;
  const stickyWidthPx = readTimelineStickyColWidthPx();
  const geom = computeTimelineGeometry(nowSec, timelineOffsetSec);

  let ticksHtml = "";
  for (let i = 0; i < TIMELINE_SLOT_COUNT; i += 1) {
    const slotTs = geom.windowStart + i * TIMELINE_SLOT_SEC;
    ticksHtml += `<div class="tl-tick">${formatTime(slotTs, timezone)}</div>`;
  }

  const headerNowHtml = geom.showNowLine
    ? `<div class="tl-now-badge" style="left:${geom.nowOffsetPx.toFixed(1)}px">NOW</div>
       <div class="tl-now-line" style="left:${geom.nowOffsetPx.toFixed(1)}px"></div>`
    : "";

  elTimelineHeader.innerHTML = `
    <div class="tl-corner">
      <span>Channel</span>
      <div class="tl-nav-btns">
        <button type="button" class="tl-nav-btn" data-tl-shift="-3600" title="Back 1 hour">&#9664;</button>
        <button type="button" class="tl-nav-btn" data-tl-shift="0" title="Jump to Current Time">Now</button>
        <button type="button" class="tl-nav-btn" data-tl-shift="3600" title="Forward 1 hour">&#9654;</button>
      </div>
    </div>
    <div class="tl-slots-ruler" style="width:${geom.trackWidthPx}px;min-width:${geom.trackWidthPx}px">
      ${ticksHtml}
      ${headerNowHtml}
    </div>
  `;

  const totalRowWidth = stickyWidthPx + geom.trackWidthPx;
  let rowsHtml = "";

  for (const grp of groups) {
    if (!hideCategoryHeaders && grp.category_name) {
      rowsHtml += `
        <div class="tl-category-row" style="width:${totalRowWidth}px;min-width:${totalRowWidth}px">
          <div class="tl-cat-sticky">
            <span>${escapeHtml(grp.category_name)}</span>
            <span class="tl-cat-count">${grp.channels.length}</span>
          </div>
        </div>
      `;
    }

    for (const ch of grp.channels) {
      const chLabel = formatChannelNumber(ch);
      if (isMissingChannel(ch)) {
        const meta = describeMissingStatus(ch.status);
        const reasonText = (ch.reason || meta.defaultHint).trim();
        const subText = ch.callsign ? escapeHtml(ch.callsign) : "&mdash;";
        const missingOpts: MissingRenderOpts = {
          isAdmin,
          rescanningChannelId,
          rescanFeedback,
        };
        const rescanBtnHtml = renderMissingRescanBtnHtml(ch, missingOpts);
        const feedbackHtml = renderMissingFeedbackHtml(ch, missingOpts);
        rowsHtml += `
          <div class="tl-row is-missing" style="width:${totalRowWidth}px;min-width:${totalRowWidth}px">
            <div class="tl-ch-cell is-missing" title="${escapeHtml(`${chLabel} ${ch.name} — ${reasonText}`)}">
              <span class="tl-ch-num">${escapeHtml(chLabel)}</span>
              <div class="tl-logo is-missing"><span class="logo-fallback">${escapeHtml(makeInitials(ch.callsign || ch.name))}</span></div>
              <div class="tl-ch-meta">
                <div class="tl-ch-name">${escapeHtml(ch.name)}</div>
                <div class="tl-ch-sub">${subText}</div>
                <div class="tl-ch-cat-row"><span class="tl-ch-cat missing-chip ${meta.cssModifier}" title="${escapeHtml(reasonText)}">${escapeHtml(meta.label)}</span></div>
              </div>
            </div>
            <div class="tl-track is-missing" style="width:${geom.trackWidthPx}px;min-width:${geom.trackWidthPx}px">
              <div class="tl-empty-hint is-missing">
                ${rescanBtnHtml}
                <span class="tl-missing-reason" title="${escapeHtml(reasonText)}">${escapeHtml(reasonText)}</span>
                ${feedbackHtml}
              </div>
            </div>
          </div>
        `;
        continue;
      }

      let blocksHtml = "";
      const sched = ch.schedule || [];
      let renderedAny = false;

      for (let schedIdx = 0; schedIdx < sched.length; schedIdx += 1) {
        const p = sched[schedIdx];
        if (!p || !p.start_timestamp || !p.stop_timestamp) continue;
        if (
          p.stop_timestamp <= geom.windowStart ||
          p.start_timestamp >= geom.windowEnd
        ) {
          continue;
        }

        renderedAny = true;
        const clampedStart = Math.max(geom.windowStart, p.start_timestamp);
        const clampedStop = Math.min(geom.windowEnd, p.stop_timestamp);
        const leftPx = (clampedStart - geom.windowStart) * geom.pxPerSec;
        const widthPx = Math.max(
          28,
          (clampedStop - clampedStart) * geom.pxPerSec - 3,
        );
        const isLive = isProgramLive(p, nowSec);
        const timeRange = formatTimeRange(
          p.start_timestamp,
          p.stop_timestamp,
          timezone,
        );
        const tip = `${p.title} (${timeRange})${p.description ? `\n${p.description}` : ""}`;

        blocksHtml += `
          <div class="tl-prog ${isLive ? "is-live" : ""}" style="left:${leftPx.toFixed(1)}px;width:${widthPx.toFixed(1)}px" title="${escapeHtml(tip)}" data-chno="${ch.chno}" data-prog-idx="${schedIdx}" tabindex="0" role="button" aria-haspopup="dialog" aria-label="${escapeHtml(`Program details: ${p.title} on ${ch.name}`)}">
            <div class="tl-prog-title">${escapeHtml(p.title)}</div>
            <div class="tl-prog-time">${timeRange}</div>
          </div>
        `;
      }

      if (!renderedAny) {
        blocksHtml += `<div class="tl-empty-hint">No guide listings for this time window</div>`;
      }

      const subLabel = ch.callsign
        ? escapeHtml(ch.callsign)
        : escapeHtml(
            ch.quality_tier && ch.quality_tier !== "unknown"
              ? ch.quality_tier.toUpperCase()
              : "LIVE",
          );
      const catChipHtml =
        showCategoryChip && ch.category_name
          ? `<div class="tl-ch-cat-row"><span class="tl-ch-cat" title="${escapeHtml(ch.category_name)}">${escapeHtml(ch.category_name)}</span></div>`
          : "";

      rowsHtml += `
        <div class="tl-row" style="width:${totalRowWidth}px;min-width:${totalRowWidth}px">
          <div class="tl-ch-cell" data-chno="${ch.chno}" tabindex="0" role="button" aria-label="Watch ${escapeHtml(ch.name)} (channel ${escapeHtml(chLabel)})" title="Watch ${escapeHtml(`${chLabel} ${ch.name}`)}">
            <span class="tl-ch-num">${escapeHtml(chLabel)}</span>
            <div class="tl-logo">${renderLogoHtml(ch, theme)}</div>
            <div class="tl-ch-meta">
              <div class="tl-ch-name">${escapeHtml(ch.name)}</div>
              <div class="tl-ch-sub">${subLabel}</div>
              ${catChipHtml}
            </div>
          </div>
          <div class="tl-track" style="width:${geom.trackWidthPx}px;min-width:${geom.trackWidthPx}px">${blocksHtml}</div>
        </div>
      `;
    }
  }

  const bodyNowHtml = geom.showNowLine
    ? `<div class="tl-now-line" style="left:${(stickyWidthPx + geom.nowOffsetPx).toFixed(1)}px"></div>`
    : "";
  elTimelineBody.innerHTML = `${rowsHtml}${bodyNowHtml}`;
  elTimelineView.scrollLeft = prevScrollLeft;
  elTimelineView.scrollTop = prevScrollTop;
};

/**
 * Update live progress bars and timeline NOW markers in place on the 30s tick
 * without replacing `innerHTML` (preserving keyboard focus and hover state).
 */
export const updateLiveProgressInPlace = (opts: {
  viewMode: ViewMode;
  elCardsView: HTMLElement;
  elTimelineHeader: HTMLElement;
  elTimelineBody: HTMLElement;
  channels: readonly PublicChannel[];
  timelineOffsetSec: number;
  nowSec: number;
}): void => {
  if (opts.viewMode !== "grid") {
    const pctByChno = new Map<number, number>();
    for (const ch of opts.channels) {
      if (ch.now_playing && typeof ch.now_playing.progress_pct === "number") {
        pctByChno.set(ch.chno, clampProgressPct(ch.now_playing.progress_pct));
      }
    }
    opts.elCardsView
      .querySelectorAll<HTMLElement>(".channel-card[data-chno]")
      .forEach((card) => {
        const chno = Number(card.dataset["chno"]);
        const pct = pctByChno.get(chno);
        if (pct === undefined) return;
        const fill = card.querySelector<HTMLElement>(".progress-fill");
        if (fill) {
          fill.style.width = `${pct.toFixed(1)}%`;
        }
      });
    return;
  }

  const stickyWidthPx = readTimelineStickyColWidthPx();
  const geom = computeTimelineGeometry(opts.nowSec, opts.timelineOffsetSec);
  const headerBadge =
    opts.elTimelineHeader.querySelector<HTMLElement>(".tl-now-badge");
  const headerLine =
    opts.elTimelineHeader.querySelector<HTMLElement>(".tl-now-line");
  const bodyLine =
    opts.elTimelineBody.querySelector<HTMLElement>(":scope > .tl-now-line");

  if (geom.showNowLine) {
    if (headerBadge) {
      headerBadge.hidden = false;
      headerBadge.style.left = `${geom.nowOffsetPx.toFixed(1)}px`;
    }
    if (headerLine) {
      headerLine.hidden = false;
      headerLine.style.left = `${geom.nowOffsetPx.toFixed(1)}px`;
    }
    if (bodyLine) {
      bodyLine.hidden = false;
      bodyLine.style.left = `${(stickyWidthPx + geom.nowOffsetPx).toFixed(1)}px`;
    }
  } else {
    if (headerBadge) headerBadge.hidden = true;
    if (headerLine) headerLine.hidden = true;
    if (bodyLine) bodyLine.hidden = true;
  }
};

export const renderProgramChannelIdentHtml = (
  ch: PublicChannel,
  theme: ThemeMode = currentUiTheme(),
): string => {
  const chLabel = formatChannelNumber(ch);
  const qBadge = renderQualityBadgeHtml(ch.quality_tier);
  const subParts = [ch.callsign, ch.category_name].filter(
    (part): part is string => Boolean(part && part.trim()),
  );
  const subHtml = subParts.length
    ? `<div class="program-ch-sub">${escapeHtml(subParts.join(" • "))}</div>`
    : "";

  return `
    <div class="program-logo-box">${renderLogoHtml(ch, theme)}</div>
    <div class="program-ch-meta">
      <div class="program-ch-title-row">
        <span class="chno-pill">${escapeHtml(chLabel)}</span>
        <span class="program-ch-name">${escapeHtml(ch.name)}</span>
        ${qBadge}
      </div>
      ${subHtml}
    </div>
  `;
};

const renderProgramBadgesHtml = (
  p: ProgramItem,
  isLiveNow: boolean,
): string => {
  const badges: string[] = [];
  if (isLiveNow) {
    badges.push('<span class="program-badge is-on-now">ON NOW</span>');
  }
  if (p.is_live_airing) {
    badges.push('<span class="program-badge is-live-event">LIVE</span>');
  }
  if (p.is_new) {
    badges.push('<span class="program-badge is-new">NEW</span>');
  }
  if (p.episode_num && p.episode_num.trim()) {
    badges.push(
      `<span class="program-badge is-episode">${escapeHtml(p.episode_num.trim())}</span>`,
    );
  }
  if (p.rating && p.rating.trim()) {
    badges.push(
      `<span class="program-badge is-rating">${escapeHtml(p.rating.trim())}</span>`,
    );
  }
  return badges.length ? `<div class="program-badges">${badges.join("")}</div>` : "";
};

const collectProgramMetaItems = (
  channel: PublicChannel,
  p: ProgramItem | null,
): Array<{ label: string; value: string }> => {
  const metaItems: Array<{ label: string; value: string }> = [];
  if (p?.category && p.category.trim()) {
    metaItems.push({ label: "Genre", value: p.category.trim() });
  }
  const airMeta = p ? formatAirDateMeta(p.air_date) : null;
  if (airMeta) {
    metaItems.push(airMeta);
  }
  if (channel.language && channel.language.trim()) {
    metaItems.push({
      label: "Language",
      value: channel.language.trim().toUpperCase(),
    });
  }
  return metaItems;
};

const renderProgramMetaGridHtml = (
  items: readonly { label: string; value: string }[],
): string => {
  if (items.length === 0) return "";
  return `<dl class="program-meta-grid">${items
    .map(
      (item) =>
        `<div class="program-meta-item"><dt>${escapeHtml(item.label)}</dt><dd>${escapeHtml(item.value)}</dd></div>`,
    )
    .join("")}</dl>`;
};

export const renderProgramDetailBodyHtml = (opts: {
  channel: PublicChannel;
  program: ProgramItem | null;
  timezone: string;
  nowSec: number;
}): string => {
  const { channel, program: p, timezone, nowSec } = opts;
  const metaHtml = renderProgramMetaGridHtml(
    collectProgramMetaItems(channel, p),
  );

  if (!p) {
    return `
      <div class="program-schedule-block">
        <div class="program-schedule-row">
          <span class="program-schedule-time">Live Broadcast</span>
        </div>
      </div>
      <p class="program-desc-empty">No program description listed for this time slot.</p>
      ${metaHtml}
    `;
  }

  const subtitle = formatProgramSubtitle(p.sub_title, p.episode_num, p.air_date);
  const subtitleHtml = subtitle
    ? `<div class="program-modal-subtitle">${escapeHtml(subtitle)}</div>`
    : "";

  const isLiveNow = isProgramLive(p, nowSec);
  const badgesHtml = renderProgramBadgesHtml(p, isLiveNow);

  const dateStr = formatProgramDate(p.start_timestamp, timezone);
  const timeRange = formatTimeRange(
    p.start_timestamp,
    p.stop_timestamp,
    timezone,
  );
  const durStr = formatDurationMinutes(p.start_timestamp, p.stop_timestamp);
  const windowLabel = [dateStr, timeRange].filter(Boolean).join(" • ");
  const timingSummary = durStr ? `${windowLabel} (${durStr})` : windowLabel;

  let liveProgressHtml = "";
  let remainingHtml = "";
  if (isLiveNow) {
    const pct = computeProgramProgressPct(p, nowSec);
    const leftMin = Math.max(1, Math.ceil((p.stop_timestamp - nowSec) / 60));
    remainingHtml = `<span class="program-time-remaining">${leftMin} min left</span>`;
    liveProgressHtml = `<div class="progress-track"><div class="progress-fill" style="width:${pct.toFixed(1)}%"></div></div>`;
  }

  const descText = (p.description || "").trim();
  const descHtml = descText
    ? `<p class="program-desc-full">${escapeHtml(descText)}</p>`
    : '<p class="program-desc-empty">No program description available.</p>';

  return `
    ${subtitleHtml}
    ${badgesHtml}
    <div class="program-schedule-block">
      <div class="program-schedule-row">
        <span class="program-schedule-time">${escapeHtml(timingSummary)}</span>
        ${remainingHtml}
      </div>
      ${liveProgressHtml}
    </div>
    ${descHtml}
    ${metaHtml}
  `;
};

export const renderProgramDetailInto = (opts: {
  elTitle: HTMLElement | null;
  elBody: HTMLElement | null;
  channel: PublicChannel;
  program: ProgramItem | null;
  timezone: string;
  nowSec: number;
}): void => {
  const { elTitle, elBody, channel, program, timezone, nowSec } = opts;
  if (elTitle) {
    elTitle.textContent = program ? program.title : channel.name;
  }
  if (elBody) {
    elBody.innerHTML = renderProgramDetailBodyHtml({
      channel,
      program,
      timezone,
      nowSec,
    });
  }
};

export const renderPlayerGuideListHtml = (opts: {
  entries: readonly ProgramItem[];
  nowProgram: ProgramItem | null;
  selectedIndex: number;
  timezone: string;
  nowSec: number;
}): string => {
  const { entries, nowProgram, selectedIndex, timezone, nowSec } = opts;
  if (entries.length === 0) {
    return '<div class="epg-empty">No upcoming listings available.</div>';
  }
  const nowKey = nowProgram ? programKey(nowProgram) : null;
  return entries
    .map((p, idx) => {
      const timeRange = formatTimeRange(
        p.start_timestamp,
        p.stop_timestamp,
        timezone,
      );
      const isLive =
        (nowKey !== null && programKey(p) === nowKey) ||
        isProgramLive(p, nowSec);
      const isSelected = idx === selectedIndex;
      return `
        <button type="button" class="upcoming-item${isSelected ? " is-selected" : ""}${isLive ? " is-live" : ""}" data-guide-idx="${idx}" aria-pressed="${isSelected ? "true" : "false"}">
          <span class="upcoming-time">${escapeHtml(timeRange)}</span>
          ${isLive ? '<span class="upcoming-now-pill">NOW</span>' : ""}
          <span class="upcoming-title" title="${escapeHtml(p.title)}">${escapeHtml(p.title)}</span>
        </button>`;
    })
    .join("");
};
