/**
 * Account & Player Setup drawer controller (`/api/account*`).
 */

import {
  type FormattedSubscriptionExpiry,
  MAX_PASSWORD_CHARS,
  type SubscriptionSeverity,
  createAdaptivePoller,
  errorMessage,
  escapeHtml,
  formatSubscriptionExpiry,
  validateNewPassword,
} from "./guide_logic.js";
export {
  type FormattedSubscriptionExpiry,
  type SubscriptionSeverity,
  formatSubscriptionExpiry,
};
import {
  createClipboardCopyHelper,
  handleTablistKeydown,
  replaceHtmlPreservingFocus,
  resetPasswordFieldToggles,
  restoreFocus,
  setPasswordFieldVisibility,
  togglePasswordFieldVisibility,
} from "./render.js";

export const SETTINGS_REFRESH_INTERVAL_MS = 30_000;
export const SETTINGS_RELEASING_REFRESH_INTERVAL_MS = 4_000;

export interface SettingsControllerDeps {
  elPlayerOverlay: HTMLElement;
  elSettingsBtn: HTMLButtonElement | null;
  elSettingsOverlay: HTMLElement | null;
  elSettingsBackdrop: HTMLElement | null;
  elSettingsCloseBtn: HTMLElement | null;
  elSettingsEmailBadge: HTMLElement | null;
  elSettingsTabs?: HTMLElement | null;
  elSettingsBody: HTMLElement | null;
  elSettingsStatus: HTMLElement | null;
  elSettingsReloadBtn: HTMLButtonElement | null;
  redirectToLogin: () => void;
  confirmRegenerate?: () => boolean;
  onAdminChange?: (isAdmin: boolean) => void;
  pollIntervalMs?: number;
  releasingPollIntervalMs?: number;
}

export interface SettingsController {
  openSettingsDrawer(initialTab?: SettingsTabId): Promise<void>;
  closeSettingsDrawer(): void;
  checkSettingsAvailability(): Promise<void>;
  setActiveTab(tab: SettingsTabId): void;
  isAdmin(): boolean;
  destroy(): void;
}

const defaultConfirmRegenerate = (): boolean =>
  window.confirm(
    "Regenerate both your Bellhop Xtream username and password? " +
      "Any external IPTV players using the old credentials must be updated.",
  );

export const createSettingsController = (
  deps: SettingsControllerDeps,
): SettingsController => {
  const {
    elPlayerOverlay,
    elSettingsBtn,
    elSettingsOverlay,
    elSettingsBackdrop,
    elSettingsCloseBtn,
    elSettingsEmailBadge,
    elSettingsTabs = null,
    elSettingsBody,
    elSettingsStatus,
    elSettingsReloadBtn,
    redirectToLogin,
    confirmRegenerate = defaultConfirmRegenerate,
    onAdminChange,
    pollIntervalMs = SETTINGS_REFRESH_INTERVAL_MS,
    releasingPollIntervalMs = SETTINGS_RELEASING_REFRESH_INTERVAL_MS,
  } = deps;

  let lastFocusedBeforeSettings: HTMLElement | null = null;
  let revealPassword = false;
  let activeTab: SettingsTabId = "stream";
  let isAdmin = false;
  const setAdmin = (next: boolean): void => {
    const normalized = Boolean(next);
    if (isAdmin === normalized) return;
    isAdmin = normalized;
    onAdminChange?.(isAdmin);
  };
  let lastAccountInfo: AccountInfoResponse | null = null;
  let visibilityListenerAttached = false;
  let backgroundRefreshInFlight = false;
  let accountRequestSeq = 0;
  let openSeq = 0;
  let reloadBusyCount = 0;
  let mutationInFlight = false;

  const beginReloadBusy = (): void => {
    reloadBusyCount += 1;
    if (elSettingsReloadBtn) {
      elSettingsReloadBtn.disabled = true;
    }
  };
  const endReloadBusy = (): void => {
    reloadBusyCount = Math.max(0, reloadBusyCount - 1);
    if (reloadBusyCount === 0 && elSettingsReloadBtn) {
      elSettingsReloadBtn.disabled = false;
    }
  };

  const clipboard = createClipboardCopyHelper();

  const SETTINGS_TABS: readonly SettingsTabId[] = ["stream", "password"];

  const normalizeTab = (tab: SettingsTabId): SettingsTabId =>
    tab === "password" ? "password" : "stream";

  const isDrawerOpen = (): boolean =>
    Boolean(elSettingsOverlay && !elSettingsOverlay.hidden);

  const isDrawerOpenAndVisible = (): boolean => {
    if (!isDrawerOpen()) return false;
    if (
      typeof document !== "undefined" &&
      document.visibilityState === "hidden"
    ) {
      return false;
    }
    return true;
  };

  const setSettingsStatus = (
    msg: string,
    kind: SettingsStatusKind = "",
  ): void => {
    if (!elSettingsStatus) return;
    elSettingsStatus.textContent = msg;
    elSettingsStatus.className = `settings-status${kind ? ` is-${kind}` : ""}`;
  };

  const syncTabDom = (): void => {
    activeTab = normalizeTab(activeTab);
    if (elSettingsTabs) {
      elSettingsTabs
        .querySelectorAll<HTMLButtonElement>("[data-settings-tab]")
        .forEach((btn) => {
          const isMatch = btn.dataset["settingsTab"] === activeTab;
          btn.classList.toggle("active", isMatch);
          btn.setAttribute("aria-selected", isMatch ? "true" : "false");
          btn.setAttribute("tabindex", isMatch ? "0" : "-1");
        });
    }
    if (elSettingsBody) {
      const streamPane = elSettingsBody.querySelector<HTMLElement>(
        "#settings-pane-stream",
      );
      const pwdPane = elSettingsBody.querySelector<HTMLElement>(
        "#settings-pane-password",
      );
      if (streamPane) streamPane.hidden = activeTab !== "stream";
      if (pwdPane) pwdPane.hidden = activeTab !== "password";
    }
    if (elSettingsReloadBtn) {
      elSettingsReloadBtn.hidden = activeTab !== "stream";
    }
  };

  const desiredPollIntervalMs = (): number => {
    if (pollIntervalMs <= 0) return 0;
    if (lastAccountInfo?.upstream_subscription?.releasing) {
      return Math.min(pollIntervalMs, Math.max(500, releasingPollIntervalMs));
    }
    return pollIntervalMs;
  };

  const syncVisibilityListener = (): void => {
    const anyActive = subscriptionPoller.isActive();
    if (
      anyActive &&
      !visibilityListenerAttached &&
      typeof document !== "undefined" &&
      typeof document.addEventListener === "function"
    ) {
      document.addEventListener("visibilitychange", onVisibilityChange);
      visibilityListenerAttached = true;
    } else if (
      !anyActive &&
      visibilityListenerAttached &&
      typeof document !== "undefined" &&
      typeof document.removeEventListener === "function"
    ) {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      visibilityListenerAttached = false;
    }
  };

  const subscriptionPoller = createAdaptivePoller({
    shouldPoll: (): boolean => isDrawerOpen() && activeTab === "stream",
    getIntervalMs: desiredPollIntervalMs,
    onTick: () => refreshSubscriptionInPlace(),
  });

  const syncSubscriptionPolling = (): void => {
    subscriptionPoller.sync();
    syncVisibilityListener();
  };

  const stopSubscriptionPolling = (): void => {
    subscriptionPoller.stop();
    syncVisibilityListener();
  };

  const handleUnauthorizedResponse = (resp: Response): boolean => {
    if (resp.status !== 401) return false;
    stopSubscriptionPolling();
    redirectToLogin();
    return true;
  };

  const onVisibilityChange = (): void => {
    if (!isDrawerOpenAndVisible()) return;
    if (activeTab === "stream") {
      void refreshSubscriptionInPlace();
    }
  };

  const setActiveTab = (
    nextTab: SettingsTabId,
    opts: { focusTab?: boolean; clearStatus?: boolean } = {},
  ): void => {
    const prevTab = activeTab;
    activeTab = normalizeTab(nextTab);
    syncTabDom();
    if (opts.focusTab && elSettingsTabs) {
      const targetBtn = elSettingsTabs.querySelector<HTMLButtonElement>(
        `[data-settings-tab="${activeTab}"]`,
      );
      targetBtn?.focus();
    }
    if (opts.clearStatus !== false) {
      setSettingsStatus("");
    }
    if (
      activeTab === "stream" &&
      prevTab !== "stream" &&
      isDrawerOpenAndVisible()
    ) {
      void refreshSubscriptionInPlace();
    }
    syncSubscriptionPolling();
  };

  const renderCopyField = (
    id: string,
    label: string,
    value: string,
    {
      inputType = "text",
      hint = "",
      span2 = false,
      toggleReveal = false,
    }: {
      inputType?: "text" | "password";
      hint?: string;
      span2?: boolean;
      toggleReveal?: boolean;
    } = {},
  ): string => `
    <div class="settings-field${span2 ? " span-2" : ""}">
      <label for="${id}">${escapeHtml(label)}</label>
      <div class="copy-row">
        <input id="${id}" type="${inputType}" value="${escapeHtml(value)}" autocomplete="off" spellcheck="false" readonly />
        ${
          toggleReveal
            ? `<button id="toggle-xt-pass-btn" class="modal-btn" type="button" data-toggle-label="${escapeHtml(label)}" aria-pressed="${inputType === "password" ? "false" : "true"}" aria-label="${inputType === "password" ? "Show" : "Hide"} ${escapeHtml(label)}">${inputType === "password" ? "Show" : "Hide"}</button>`
            : ""
        }
        <button class="modal-btn" type="button" data-copy-target="${id}"${value ? "" : " disabled"}>Copy</button>
      </div>
      ${hint ? `<span class="field-hint">${escapeHtml(hint)}</span>` : ""}
    </div>
  `;

  interface ComputedSubscriptionView {
    badgeLabel: string;
    badgeSeverity: SubscriptionSeverity;
    expiryLabel: string;
    expirySeverity: SubscriptionSeverity;
    connsLabel: string;
  }

  const computeSubscriptionView = (
    sub: UpstreamSubscription,
  ): ComputedSubscriptionView => {
    const exp = formatSubscriptionExpiry(sub.exp_date);
    const statusText = (sub.status || "Active").trim() || "Active";
    const statusActive = statusText.toLowerCase() === "active";
    const badgeSeverity: SubscriptionSeverity = !statusActive
      ? "expired"
      : exp.severity === "neutral"
        ? "ok"
        : exp.severity;
    const badgeLabel = sub.is_trial ? `${statusText} (Trial)` : statusText;
    const connsBase = `${String(sub.active_connections)} active / ${String(sub.max_connections)} max`;
    const connsLabel = sub.releasing
      ? `${connsBase} (releasing…)`
      : connsBase;
    return {
      badgeLabel,
      badgeSeverity,
      expiryLabel: exp.label,
      expirySeverity: exp.severity,
      connsLabel,
    };
  };

  const renderSubscriptionMarkup = (
    sub: UpstreamSubscription | null | undefined,
  ): string => {
    if (!sub) return "";
    const view = computeSubscriptionView(sub);
    return `
      <div class="settings-group" id="acct-upstream-subscription">
        <h3>Upstream Provider Subscription</h3>
        <div class="sub-summary-row">
          <div class="sub-meta-item">
            <span class="sub-meta-label">Status</span>
            <span id="acct-sub-status" class="sub-badge is-${view.badgeSeverity}">${escapeHtml(view.badgeLabel)}</span>
          </div>
          <div class="sub-meta-item">
            <span class="sub-meta-label">Expires</span>
            <span id="acct-sub-expiry" class="sub-meta-value is-${view.expirySeverity}">${escapeHtml(view.expiryLabel)}</span>
          </div>
          <div class="sub-meta-item">
            <span class="sub-meta-label">Connections</span>
            <span id="acct-sub-conns" class="sub-meta-value">${escapeHtml(view.connsLabel)}</span>
          </div>
        </div>
      </div>
    `;
  };

  const patchSubscriptionDom = (
    sub: UpstreamSubscription | null | undefined,
  ): void => {
    if (!elSettingsBody) return;
    const slotEl = elSettingsBody.querySelector<HTMLElement>(
      "#acct-upstream-subscription-slot",
    );
    if (!slotEl) return;
    if (!sub) {
      if (slotEl.querySelector("#acct-upstream-subscription")) {
        slotEl.innerHTML = "";
      }
      return;
    }
    const statusEl = elSettingsBody.querySelector<HTMLElement>("#acct-sub-status");
    const expiryEl = elSettingsBody.querySelector<HTMLElement>("#acct-sub-expiry");
    const connsEl = elSettingsBody.querySelector<HTMLElement>("#acct-sub-conns");
    if (!statusEl || !expiryEl || !connsEl) {
      slotEl.innerHTML = renderSubscriptionMarkup(sub);
      return;
    }
    const view = computeSubscriptionView(sub);
    statusEl.className = `sub-badge is-${view.badgeSeverity}`;
    statusEl.textContent = view.badgeLabel;
    expiryEl.className = `sub-meta-value is-${view.expirySeverity}`;
    expiryEl.textContent = view.expiryLabel;
    connsEl.textContent = view.connsLabel;
  };

  const applyAccountMeta = (info: AccountInfoResponse): void => {
    lastAccountInfo = info;
    setAdmin(Boolean(info.is_admin));
    if (elSettingsEmailBadge) {
      elSettingsEmailBadge.textContent = info.email;
    }
    syncSubscriptionPolling();
  };

  const renderAccountView = (info: AccountInfoResponse): void => {
    applyAccountMeta(info);
    if (!elSettingsBody) {
      syncTabDom();
      return;
    }
    const lineups = Array.isArray(info.available_lineups)
      ? info.available_lineups
      : [];
    const defaultOpt = lineups.find((lu) => lu.is_default) || lineups[0];
    const defaultOptLabel = defaultOpt
      ? `${defaultOpt.label} [${defaultOpt.lineup_id || defaultOpt.key}]`
      : info.effective_xtream_lineup || "Default";
    const lineupOptionsHtml = [
      `<option value="">Server Default (${escapeHtml(defaultOptLabel)})</option>`,
      ...lineups.map(
        (lu) =>
          `<option value="${escapeHtml(lu.key)}">${escapeHtml(lu.label)}${lu.lineup_id ? ` [${escapeHtml(lu.lineup_id)}]` : ""} (${lu.channel_count} ch)</option>`,
      ),
    ].join("");
    const xtreamLineupField =
      lineups.length > 0
        ? `
          <div class="settings-field span-2" id="acct-xtream-lineup-field">
            <label for="acct-xtream-lineup-select">Xtream API &amp; M3U Lineup</label>
            <select id="acct-xtream-lineup-select" aria-label="Xtream API & M3U Lineup">${lineupOptionsHtml}</select>
            <span class="field-hint">Lineup delivered to external IPTV apps via /player_api.php, /get.php, and /xmltv.php for this account.</span>
          </div>
        `
        : "";

    const xtreamLogoThemeField = `
      <div class="settings-field span-2" id="acct-xtream-logo-theme-field">
        <label for="acct-xtream-logo-theme-select">Xtream API &amp; M3U Logo Style</label>
        <select id="acct-xtream-logo-theme-select" aria-label="Xtream API & M3U Logo Style">
          <option value="">Default (Dark Backgrounds)</option>
          <option value="dark">Dark Backgrounds</option>
          <option value="light">Light Backgrounds</option>
        </select>
        <span class="field-hint">Logo contrast served via /player_api.php, /get.php, and /xmltv.php for external players.</span>
      </div>
    `;

    const xtreamPrefixField = `
      <div class="settings-field span-2" id="acct-xtream-prefix-field">
        <label for="acct-xtream-prefix-select">Xtream API &amp; M3U Channel Number Prefix</label>
        <select id="acct-xtream-prefix-select" aria-label="Xtream API & M3U Channel Number Prefix">
          <option value="">Default (On — e.g. 1108 - RDS HD)</option>
          <option value="true">On — Prepend Numbers (1108 - RDS HD)</option>
          <option value="false">Off — Channel Name Only (RDS HD)</option>
        </select>
        <span class="field-hint">Prepend dial numbers to channel names in /player_api.php and /get.php playlists.</span>
      </div>
    `;

    const urls = info.player_urls;
    const xtreamEnabled = Boolean(urls.xtream_server_url);
    const urlsSection = xtreamEnabled
      ? `
        <div class="settings-grid">
          ${renderCopyField("player-xt-server", "Xtream Codes Server URL", urls.xtream_server_url, { span2: true })}
          ${renderCopyField("player-m3u-ts", "M3U8 Playlist URL (MPEG-TS)", urls.m3u_url, { span2: true })}
          ${renderCopyField("player-m3u-hls", "M3U8 Playlist URL (HLS)", urls.m3u_hls_url, { span2: true })}
          ${renderCopyField("player-xmltv-url", "XMLTV EPG Guide URL", urls.xmltv_url, { span2: true })}
        </div>
      `
      : `
        <div id="player-xtream-disabled-note" class="settings-alert-note">
          Xtream API listener is disabled (<code>xtream_server.enabled: false</code> in <code>config.yaml</code>). Enable it to connect external IPTV players.
        </div>
      `;

    const subscriptionSlot = `<div id="acct-upstream-subscription-slot">${renderSubscriptionMarkup(info.upstream_subscription)}</div>`;

    const bodyHtml = `
      <section id="settings-pane-stream" class="settings-pane" role="tabpanel" aria-labelledby="settings-tab-stream"${activeTab === "stream" ? "" : " hidden"}>
        ${subscriptionSlot}
        <div class="settings-group">
          <h3>Bellhop Xtream Stream Credentials</h3>
          <div class="settings-grid">
            ${xtreamLineupField}
            ${xtreamLogoThemeField}
            ${xtreamPrefixField}
            ${renderCopyField("acct-xt-user", "Xtream Username", info.xtream_username)}
            ${renderCopyField("acct-xt-pass", "Xtream Password", info.xtream_password, {
              inputType: revealPassword ? "text" : "password",
              toggleReveal: true,
            })}
          </div>
          <div class="settings-actions-row">
            <span class="field-hint">Used by external IPTV players (TiviMate, VLC, IPTV Smarters) on your dedicated tuner.</span>
            <button id="regen-stream-creds-btn" class="modal-btn" type="button">Regenerate Stream Credentials</button>
          </div>
        </div>

        <div class="settings-group">
          <h3>External Player Setup</h3>
          ${urlsSection}
        </div>
      </section>

      <section id="settings-pane-password" class="settings-pane" role="tabpanel" aria-labelledby="settings-tab-password"${activeTab === "password" ? "" : " hidden"}>
        <form id="password-change-form" class="settings-group">
          <h3>Change Web Password</h3>
          <input
            id="pwd-username"
            class="sr-only"
            type="email"
            name="username"
            value="${escapeHtml(info.email)}"
            autocomplete="username"
            readonly
            tabindex="-1"
            aria-hidden="true"
          />
          <div class="settings-stack">
            <div class="settings-field">
              <label for="pwd-current">Current Password</label>
              <div class="copy-row">
                <input id="pwd-current" type="password" autocomplete="current-password" maxlength="${MAX_PASSWORD_CHARS}" required />
                <button class="modal-btn" type="button" data-toggle-password="pwd-current" data-toggle-label="Current Password" aria-pressed="false" aria-label="Show Current Password">Show</button>
              </div>
            </div>
            <div class="settings-field">
              <label for="pwd-new">New Password</label>
              <div class="copy-row">
                <input id="pwd-new" type="password" autocomplete="new-password" minlength="8" maxlength="${MAX_PASSWORD_CHARS}" required />
                <button class="modal-btn" type="button" data-toggle-password="pwd-new" data-toggle-label="New Password" aria-pressed="false" aria-label="Show New Password">Show</button>
              </div>
            </div>
            <div class="settings-field">
              <label for="pwd-confirm">Confirm New Password</label>
              <div class="copy-row">
                <input id="pwd-confirm" type="password" autocomplete="new-password" minlength="8" maxlength="${MAX_PASSWORD_CHARS}" required />
                <button class="modal-btn" type="button" data-toggle-password="pwd-confirm" data-toggle-label="Confirm New Password" aria-pressed="false" aria-label="Show Confirm New Password">Show</button>
              </div>
            </div>
          </div>
          <div class="settings-actions-row">
            <span class="field-hint">8–${MAX_PASSWORD_CHARS} characters. Other signed-in web browsers will be signed out.</span>
            <button id="pwd-save-btn" class="modal-btn primary-btn" type="submit">Update Password</button>
          </div>
        </form>
      </section>
    `;

    replaceHtmlPreservingFocus(elSettingsBody, bodyHtml);
    syncTabDom();

    const lineupSelect = elSettingsBody.querySelector<HTMLSelectElement>(
      "#acct-xtream-lineup-select",
    );
    if (lineupSelect) {
      lineupSelect.value = info.xtream_lineup || "";
    }
    const logoThemeSelect = elSettingsBody.querySelector<HTMLSelectElement>(
      "#acct-xtream-logo-theme-select",
    );
    if (logoThemeSelect) {
      logoThemeSelect.value = info.xtream_logo_theme || "";
    }
    const prefixSelect = elSettingsBody.querySelector<HTMLSelectElement>(
      "#acct-xtream-prefix-select",
    );
    if (prefixSelect) {
      prefixSelect.value =
        info.xtream_prefix_channel_numbers === null ||
        info.xtream_prefix_channel_numbers === undefined
          ? ""
          : info.xtream_prefix_channel_numbers
            ? "true"
            : "false";
    }
  };

  const loadAccountIntoDrawer = async (
    forceRefresh = false,
  ): Promise<void> => {
    const reqSeq = ++accountRequestSeq;
    if (forceRefresh) {
      beginReloadBusy();
    }
    if (activeTab === "stream" || !lastAccountInfo) {
      setSettingsStatus("Loading account details…");
    }
    try {
      const url = forceRefresh ? "/api/account?refresh=1" : "/api/account";
      const resp = await fetch(url);
      if (handleUnauthorizedResponse(resp)) return;
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      const data = (await resp.json()) as AccountInfoResponse;
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) {
        return;
      }
      // Preserve in-progress Password form inputs if the user switched tabs
      // while a background/reload `/api/account` fetch was in flight.
      const preservePwdDraft =
        activeTab === "password" &&
        Boolean(elSettingsBody?.querySelector("#password-change-form"));
      if (preservePwdDraft) {
        applyAccountMeta(data);
        patchSubscriptionDom(data.upstream_subscription);
        syncTabDom();
      } else {
        renderAccountView(data);
      }
      if (activeTab === "stream") {
        setSettingsStatus("");
      }
    } catch (err: unknown) {
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) {
        return;
      }
      if (activeTab === "stream" || !lastAccountInfo) {
        setSettingsStatus(
          `Unable to load account details: ${errorMessage(err)}`,
          "error",
        );
      }
    } finally {
      if (forceRefresh) {
        endReloadBusy();
      }
    }
  };

  const refreshSubscriptionInPlace = async (): Promise<void> => {
    if (
      backgroundRefreshInFlight ||
      mutationInFlight ||
      activeTab !== "stream" ||
      !isDrawerOpenAndVisible()
    ) {
      return;
    }
    const seqAtStart = accountRequestSeq;
    backgroundRefreshInFlight = true;
    try {
      const resp = await fetch("/api/account");
      if (handleUnauthorizedResponse(resp)) return;
      if (!resp.ok) return;
      if (
        seqAtStart !== accountRequestSeq ||
        mutationInFlight ||
        activeTab !== "stream" ||
        !isDrawerOpen()
      ) {
        return;
      }
      const data = (await resp.json()) as AccountInfoResponse;
      if (
        seqAtStart !== accountRequestSeq ||
        mutationInFlight ||
        activeTab !== "stream" ||
        !isDrawerOpen()
      ) {
        return;
      }
      const nextAdmin = Boolean(data.is_admin);
      if (nextAdmin !== isAdmin) {
        setAdmin(nextAdmin);
      }
      if (
        !elSettingsBody ||
        !elSettingsBody.querySelector("#acct-upstream-subscription-slot")
      ) {
        renderAccountView(data);
        setSettingsStatus("");
        return;
      }
      lastAccountInfo = lastAccountInfo
        ? {
            ...lastAccountInfo,
            is_admin: nextAdmin,
            upstream_subscription: data.upstream_subscription,
          }
        : data;
      patchSubscriptionDom(data.upstream_subscription);
      syncSubscriptionPolling();
    } catch {
      // Transient background polling errors are ignored silently.
    } finally {
      backgroundRefreshInFlight = false;
    }
  };

  const openSettingsDrawer = async (
    initialTab: SettingsTabId = "stream",
  ): Promise<void> => {
    if (!elSettingsOverlay) return;
    if (elSettingsOverlay.hidden) {
      lastFocusedBeforeSettings = document.activeElement as HTMLElement | null;
    }
    const myOpenSeq = ++openSeq;
    activeTab = normalizeTab(initialTab);
    syncTabDom();
    elSettingsOverlay.hidden = false;
    elSettingsCloseBtn?.focus();
    await loadAccountIntoDrawer();
    if (myOpenSeq !== openSeq || !isDrawerOpen()) return;
    syncSubscriptionPolling();
  };

  const closeSettingsDrawer = (): void => {
    openSeq += 1;
    if (!elSettingsOverlay) return;
    stopSubscriptionPolling();
    clipboard.clearTimers();
    resetPasswordFieldToggles(elSettingsBody);
    elSettingsOverlay.hidden = true;
    restoreFocus(
      lastFocusedBeforeSettings,
      !elPlayerOverlay.hidden ? elPlayerOverlay : elSettingsBtn,
    );
    lastFocusedBeforeSettings = null;
  };

  const checkSettingsAvailability = async (): Promise<void> => {
    if (!elSettingsBtn) return;
    try {
      const resp = await fetch("/api/account?include_subscription=0");
      if (!resp.ok) return;
      const data = (await resp.json()) as AccountInfoResponse;
      setAdmin(Boolean(data.is_admin));
      if (elSettingsEmailBadge && data.email) {
        elSettingsEmailBadge.textContent = data.email;
      }
      elSettingsBtn.hidden = false;
    } catch {
      // Keep Account button hidden if account endpoint is unreachable.
    }
  };

  const handleCopyTarget = async (
    targetId: string,
    btn: HTMLButtonElement,
  ): Promise<void> => {
    const input = document.getElementById(targetId) as HTMLInputElement | null;
    if (!input || !input.value) return;
    try {
      await clipboard.copyText(input.value, input);
      clipboard.flashButtonLabel(btn);
      setSettingsStatus("Copied to clipboard.", "ok");
    } catch (err: unknown) {
      setSettingsStatus(`Copy failed: ${errorMessage(err)}`, "error");
    }
  };

  const handleRegenerateCredentials = async (
    btn: HTMLButtonElement,
  ): Promise<void> => {
    if (mutationInFlight || !confirmRegenerate()) return;
    mutationInFlight = true;
    const reqSeq = ++accountRequestSeq;
    btn.disabled = true;
    setSettingsStatus("Regenerating stream credentials…");
    try {
      const resp = await fetch("/api/account/stream-credentials/regenerate", {
        method: "POST",
      });
      if (handleUnauthorizedResponse(resp)) return;
      const data = (await resp.json().catch(() => ({}))) as Partial<
        AccountInfoResponse
      > & { error?: string };
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) return;
      if (!resp.ok || !data.xtream_username) {
        setSettingsStatus(
          data.error || `Regeneration failed (HTTP ${resp.status})`,
          "error",
        );
        return;
      }
      renderAccountView(data as AccountInfoResponse);
      setSettingsStatus(
        "New Bellhop Xtream credentials saved. Update your external IPTV players.",
        "ok",
      );
    } catch (err: unknown) {
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) return;
      setSettingsStatus(
        `Network error regenerating credentials: ${errorMessage(err)}`,
        "error",
      );
    } finally {
      mutationInFlight = false;
      btn.disabled = false;
    }
  };

  const postAccountSelectUpdate = async (
    selectEl: HTMLSelectElement,
    {
      prevValue,
      endpoint,
      payloadKey,
      pendingMsg,
      errPrefix,
      serializeValue,
      formatSuccessMsg,
    }: {
      prevValue: string;
      endpoint: string;
      payloadKey: string;
      pendingMsg: string;
      errPrefix: string;
      serializeValue?: (raw: string) => unknown;
      formatSuccessMsg: (data: AccountInfoResponse, nextVal: string) => string;
    },
  ): Promise<void> => {
    if (mutationInFlight) {
      selectEl.value = prevValue;
      return;
    }
    const nextValue = selectEl.value.trim();
    const wireVal = serializeValue
      ? serializeValue(nextValue)
      : nextValue || null;
    mutationInFlight = true;
    const reqSeq = ++accountRequestSeq;
    selectEl.disabled = true;
    setSettingsStatus(pendingMsg);
    try {
      const resp = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [payloadKey]: wireVal }),
      });
      if (handleUnauthorizedResponse(resp)) return;
      const data = (await resp.json().catch(() => ({}))) as Partial<
        AccountInfoResponse
      > & { error?: string };
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) return;
      if (!resp.ok || !data.xtream_username) {
        selectEl.value = prevValue;
        setSettingsStatus(
          data.error || `${errPrefix} (HTTP ${resp.status})`,
          "error",
        );
        return;
      }
      const fullData = data as AccountInfoResponse;
      renderAccountView(fullData);
      setSettingsStatus(formatSuccessMsg(fullData, nextValue), "ok");
    } catch (err: unknown) {
      if (reqSeq !== accountRequestSeq || !isDrawerOpen()) return;
      selectEl.value = prevValue;
      setSettingsStatus(
        `${errPrefix}: ${errorMessage(err)}`,
        "error",
      );
    } finally {
      mutationInFlight = false;
      selectEl.disabled = false;
    }
  };

  const handleXtreamLineupChange = (selectEl: HTMLSelectElement): Promise<void> =>
    postAccountSelectUpdate(selectEl, {
      prevValue: lastAccountInfo?.xtream_lineup || "",
      endpoint: "/api/account/lineup",
      payloadKey: "lineup",
      pendingMsg: "Updating Xtream API lineup…",
      errPrefix: "Failed to update Xtream lineup",
      formatSuccessMsg: (data, nextValue) => {
        const chosen = (data.available_lineups || []).find(
          (lu) => lu.key === (data.effective_xtream_lineup || nextValue),
        );
        const label = data.xtream_lineup
          ? chosen?.label || data.xtream_lineup
          : `Server Default (${chosen?.label || data.effective_xtream_lineup || "Default"})`;
        return `Xtream API lineup set to ${label}.`;
      },
    });

  const handleXtreamLogoThemeChange = (
    selectEl: HTMLSelectElement,
  ): Promise<void> =>
    postAccountSelectUpdate(selectEl, {
      prevValue: lastAccountInfo?.xtream_logo_theme || "",
      endpoint: "/api/account/logo-theme",
      payloadKey: "logo_theme",
      pendingMsg: "Updating Xtream API logo style…",
      errPrefix: "Failed to update Xtream logo style",
      formatSuccessMsg: (data) => {
        const label =
          data.xtream_logo_theme === "light"
            ? "Light Backgrounds"
            : data.xtream_logo_theme === "dark"
              ? "Dark Backgrounds"
              : "Default (Dark Backgrounds)";
        return `Xtream API logo style set to ${label}.`;
      },
    });

  const handleXtreamPrefixChange = (
    selectEl: HTMLSelectElement,
  ): Promise<void> => {
    const curPref = lastAccountInfo?.xtream_prefix_channel_numbers;
    const prevValue =
      curPref === null || curPref === undefined
        ? ""
        : curPref
          ? "true"
          : "false";
    return postAccountSelectUpdate(selectEl, {
      prevValue,
      endpoint: "/api/account/channel-prefix",
      payloadKey: "prefix_channel_numbers",
      pendingMsg: "Updating Xtream API channel number prefix…",
      errPrefix: "Failed to update channel number prefix",
      serializeValue: (raw) => (raw === "" ? null : raw === "true"),
      formatSuccessMsg: (data) => {
        const label =
          data.xtream_prefix_channel_numbers === true
            ? "On (Prepend Numbers)"
            : data.xtream_prefix_channel_numbers === false
              ? "Off (Channel Name Only)"
              : "Default (On — Prepend Numbers)";
        return `Xtream API channel number prefix set to ${label}.`;
      },
    });
  };

  const handlePasswordSubmit = async (
    form: HTMLFormElement,
  ): Promise<void> => {
    const curInput = form.querySelector<HTMLInputElement>("#pwd-current");
    const newInput = form.querySelector<HTMLInputElement>("#pwd-new");
    const confInput = form.querySelector<HTMLInputElement>("#pwd-confirm");
    const saveBtn = form.querySelector<HTMLButtonElement>("#pwd-save-btn");
    if (!curInput || !newInput || !confInput) return;

    const currentPassword = curInput.value;
    const newPassword = newInput.value;
    const confirmPassword = confInput.value;
    const validationErr = validateNewPassword({
      currentPassword,
      newPassword,
      confirmPassword,
    });
    if (validationErr) {
      setSettingsStatus(validationErr, "error");
      return;
    }

    if (saveBtn) saveBtn.disabled = true;
    setSettingsStatus("Updating password…");
    try {
      const resp = await fetch("/api/account/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      });
      if (handleUnauthorizedResponse(resp)) return;
      const data = (await resp.json().catch(() => ({}))) as Partial<
        PasswordChangeResponse
      > & { error?: string };
      if (!resp.ok || !data.ok) {
        setSettingsStatus(
          data.error || `Password update failed (HTTP ${resp.status})`,
          "error",
        );
        return;
      }
      curInput.value = "";
      newInput.value = "";
      confInput.value = "";
      resetPasswordFieldToggles(form);
      setSettingsStatus("Web password updated.", "ok");
    } catch (err: unknown) {
      setSettingsStatus(
        `Network error updating password: ${errorMessage(err)}`,
        "error",
      );
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  };

  if (elSettingsBtn) {
    elSettingsBtn.addEventListener("click", () => {
      void openSettingsDrawer();
    });
  }
  if (elSettingsBackdrop) {
    elSettingsBackdrop.addEventListener("click", closeSettingsDrawer);
  }
  if (elSettingsCloseBtn) {
    elSettingsCloseBtn.addEventListener("click", closeSettingsDrawer);
  }
  if (elSettingsReloadBtn) {
    elSettingsReloadBtn.addEventListener("click", () => {
      void loadAccountIntoDrawer(true);
    });
  }
  if (elSettingsTabs) {
    elSettingsTabs.addEventListener("click", (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      const btn = target
        ? target.closest<HTMLButtonElement>("[data-settings-tab]")
        : null;
      const tab = btn?.dataset["settingsTab"];
      if (tab === "stream" || tab === "password") {
        setActiveTab(tab);
      }
    });
    elSettingsTabs.addEventListener("keydown", (e: KeyboardEvent) => {
      handleTablistKeydown(e, {
        items: SETTINGS_TABS,
        activeItem: activeTab,
        onSelect: (targetTab) => {
          setActiveTab(targetTab, { focusTab: true });
        },
      });
    });
  }

  if (elSettingsBody) {
    elSettingsBody.addEventListener("click", (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      const btn = target ? target.closest<HTMLButtonElement>("button") : null;
      if (!btn) return;
      if (btn.id === "toggle-xt-pass-btn") {
        revealPassword = !revealPassword;
        const passEl = document.getElementById(
          "acct-xt-pass",
        ) as HTMLInputElement | null;
        setPasswordFieldVisibility(passEl, btn, revealPassword);
        return;
      }
      if (btn.dataset["togglePassword"]) {
        togglePasswordFieldVisibility(btn);
        return;
      }
      if (btn.id === "regen-stream-creds-btn") {
        void handleRegenerateCredentials(btn);
        return;
      }
      const copyTarget = btn.dataset["copyTarget"];
      if (copyTarget) {
        void handleCopyTarget(copyTarget, btn);
      }
    });
    elSettingsBody.addEventListener("change", (e: Event) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (target.id === "acct-xtream-lineup-select") {
        void handleXtreamLineupChange(target as HTMLSelectElement);
      } else if (target.id === "acct-xtream-logo-theme-select") {
        void handleXtreamLogoThemeChange(target as HTMLSelectElement);
      } else if (target.id === "acct-xtream-prefix-select") {
        void handleXtreamPrefixChange(target as HTMLSelectElement);
      }
    });
    elSettingsBody.addEventListener("submit", (e: SubmitEvent) => {
      const form = e.target as HTMLFormElement | null;
      if (form && form.id === "password-change-form") {
        e.preventDefault();
        void handlePasswordSubmit(form);
      }
    });
  }

  const destroy = (): void => {
    stopSubscriptionPolling();
    clipboard.clearTimers();
  };

  return {
    openSettingsDrawer,
    closeSettingsDrawer,
    checkSettingsAvailability,
    setActiveTab,
    isAdmin: (): boolean => isAdmin,
    destroy,
  };
};
