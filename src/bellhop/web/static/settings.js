/**
 * Account & Player Setup drawer controller (`/api/account*`), composing the
 * Admin Operations & Server Logs controller (`admin.ts`).
 */
import { createAdminPanelController, normalizeLogStream, } from "./admin.js";
import { createAdaptivePoller, errorMessage, escapeHtml, } from "./guide_logic.js";
import { createClipboardCopyHelper, handleTablistKeydown, replaceHtmlPreservingFocus, restoreFocus, } from "./render.js";
export const SETTINGS_REFRESH_INTERVAL_MS = 30_000;
export const SETTINGS_RELEASING_REFRESH_INTERVAL_MS = 4_000;
const MAX_PASSWORD_CHARS = 256;
const MAX_PASSWORD_BYTES = 1024;
const MAX_VALID_EPOCH_SEC = 8_640_000_000_000;
/** Format upstream provider expiry timestamp into relative status + severity. */
export const formatSubscriptionExpiry = (expDate, nowMs = Date.now()) => {
    const cleaned = (expDate || "").trim();
    if (!cleaned) {
        return { label: "Unlimited / No expiry", severity: "neutral" };
    }
    if (/^\d+$/.test(cleaned)) {
        const epochSec = Number(cleaned);
        if (Number.isFinite(epochSec) &&
            epochSec > 0 &&
            epochSec <= MAX_VALID_EPOCH_SEC) {
            const targetMs = epochSec * 1000;
            let dateStr;
            try {
                dateStr = new Intl.DateTimeFormat(undefined, {
                    year: "numeric",
                    month: "short",
                    day: "numeric",
                }).format(new Date(targetMs));
            }
            catch {
                return { label: cleaned, severity: "neutral" };
            }
            const diffMs = targetMs - nowMs;
            if (diffMs <= 0) {
                return { label: `${dateStr} (Expired)`, severity: "expired" };
            }
            const daysLeft = Math.floor(diffMs / 86_400_000);
            const rel = daysLeft === 0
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
const defaultConfirmRegenerate = () => window.confirm("Regenerate both your Bellhop Xtream username and password? " +
    "Any external IPTV players using the old credentials must be updated.");
export const createSettingsController = (deps) => {
    const { elPlayerOverlay, elSettingsBtn, elSettingsOverlay, elSettingsBackdrop, elSettingsCloseBtn, elSettingsEmailBadge, elSettingsTabs = null, elSettingsBody, elSettingsStatus, elSettingsReloadBtn, logViewer = {}, redirectToLogin, confirmRegenerate = defaultConfirmRegenerate, onAdminChange, pollIntervalMs = SETTINGS_REFRESH_INTERVAL_MS, releasingPollIntervalMs = SETTINGS_RELEASING_REFRESH_INTERVAL_MS, adminPollIntervalMs, adminActivePollIntervalMs, } = deps;
    let lastFocusedBeforeSettings = null;
    let revealPassword = false;
    let activeTab = "stream";
    let tabSwitchSeq = 0;
    let isAdmin = false;
    const setAdmin = (next) => {
        const normalized = Boolean(next);
        if (isAdmin === normalized)
            return;
        isAdmin = normalized;
        onAdminChange?.(isAdmin);
    };
    let lastAccountInfo = null;
    let visibilityListenerAttached = false;
    let backgroundRefreshInFlight = false;
    let accountRequestSeq = 0;
    let openSeq = 0;
    let reloadBusyCount = 0;
    let mutationInFlight = false;
    const beginReloadBusy = () => {
        reloadBusyCount += 1;
        if (elSettingsReloadBtn) {
            elSettingsReloadBtn.disabled = true;
        }
    };
    const endReloadBusy = () => {
        reloadBusyCount = Math.max(0, reloadBusyCount - 1);
        if (reloadBusyCount === 0 && elSettingsReloadBtn) {
            elSettingsReloadBtn.disabled = false;
        }
    };
    const clipboard = createClipboardCopyHelper();
    const visibleTabs = () => isAdmin ? ["stream", "password", "admin"] : ["stream", "password"];
    const normalizeTab = (tab) => {
        if (tab === "admin" && isAdmin)
            return "admin";
        if (tab === "password")
            return "password";
        return "stream";
    };
    const isDrawerOpen = () => Boolean(elSettingsOverlay && !elSettingsOverlay.hidden);
    const isDrawerOpenAndVisible = () => {
        if (!isDrawerOpen())
            return false;
        if (typeof document !== "undefined" &&
            document.visibilityState === "hidden") {
            return false;
        }
        return true;
    };
    const setSettingsStatus = (msg, kind = "") => {
        if (!elSettingsStatus)
            return;
        elSettingsStatus.textContent = msg;
        elSettingsStatus.className = `settings-status${kind ? ` is-${kind}` : ""}`;
    };
    const syncTabDom = () => {
        activeTab = normalizeTab(activeTab);
        if (elSettingsTabs) {
            elSettingsTabs
                .querySelectorAll("[data-settings-tab]")
                .forEach((btn) => {
                const btnTab = btn.dataset["settingsTab"];
                if (btnTab === "admin") {
                    btn.hidden = !isAdmin;
                }
                const isMatch = btnTab === activeTab && (btnTab !== "admin" || isAdmin);
                btn.classList.toggle("active", isMatch);
                btn.setAttribute("aria-selected", isMatch ? "true" : "false");
                btn.setAttribute("tabindex", isMatch ? "0" : "-1");
            });
        }
        if (elSettingsBody) {
            const streamPane = elSettingsBody.querySelector("#settings-pane-stream");
            const pwdPane = elSettingsBody.querySelector("#settings-pane-password");
            const adminPane = elSettingsBody.querySelector("#settings-pane-admin");
            if (streamPane)
                streamPane.hidden = activeTab !== "stream";
            if (pwdPane)
                pwdPane.hidden = activeTab !== "password";
            if (adminPane)
                adminPane.hidden = !isAdmin || activeTab !== "admin";
        }
        if (elSettingsReloadBtn) {
            elSettingsReloadBtn.hidden =
                activeTab !== "stream" && activeTab !== "admin";
        }
    };
    const desiredPollIntervalMs = () => {
        if (pollIntervalMs <= 0)
            return 0;
        if (lastAccountInfo?.upstream_subscription?.releasing) {
            return Math.min(pollIntervalMs, Math.max(500, releasingPollIntervalMs));
        }
        return pollIntervalMs;
    };
    const syncVisibilityListener = () => {
        const anyActive = subscriptionPoller.isActive() || admin.isPollingActive();
        if (anyActive &&
            !visibilityListenerAttached &&
            typeof document !== "undefined" &&
            typeof document.addEventListener === "function") {
            document.addEventListener("visibilitychange", onVisibilityChange);
            visibilityListenerAttached = true;
        }
        else if (!anyActive &&
            visibilityListenerAttached &&
            typeof document !== "undefined" &&
            typeof document.removeEventListener === "function") {
            document.removeEventListener("visibilitychange", onVisibilityChange);
            visibilityListenerAttached = false;
        }
    };
    const subscriptionPoller = createAdaptivePoller({
        shouldPoll: () => isDrawerOpen() && activeTab === "stream",
        getIntervalMs: desiredPollIntervalMs,
        onTick: () => refreshSubscriptionInPlace(),
    });
    const syncSubscriptionPolling = () => {
        subscriptionPoller.sync();
        syncVisibilityListener();
    };
    const stopSubscriptionPolling = () => {
        subscriptionPoller.stop();
        syncVisibilityListener();
    };
    const stopAllPolling = () => {
        stopSubscriptionPolling();
        admin.stopAdminPolling();
    };
    const handleUnauthorizedResponse = (resp) => {
        if (resp.status !== 401)
            return false;
        stopAllPolling();
        redirectToLogin();
        return true;
    };
    const admin = createAdminPanelController({
        elSettingsOverlay,
        elSettingsBody,
        elSettingsReloadBtn,
        logViewer,
        clipboard,
        isAdmin: () => isAdmin,
        getActiveTab: () => activeTab,
        isDrawerOpen,
        isDrawerOpenAndVisible,
        setSettingsStatus,
        handleUnauthorized: handleUnauthorizedResponse,
        onAdminDemoted: () => {
            if (!isAdmin)
                return;
            setAdmin(false);
            admin.reset();
            syncTabDom();
            syncSubscriptionPolling();
            setSettingsStatus("Administrator privileges required.", "error");
        },
        onRenderFallbackRequired: () => {
            if (lastAccountInfo) {
                renderAccountView(lastAccountInfo);
            }
        },
        onSyncVisibilityListener: syncVisibilityListener,
        getFallbackFocusEl: () => elSettingsCloseBtn,
        beginReloadBusy,
        endReloadBusy,
        adminPollIntervalMs,
        adminActivePollIntervalMs,
    });
    const onVisibilityChange = () => {
        if (!isDrawerOpenAndVisible())
            return;
        if (activeTab === "stream") {
            void refreshSubscriptionInPlace();
        }
        else if (activeTab === "admin" && isAdmin && !admin.isLogViewerOpen()) {
            void admin.refreshAdminStatusInPlace();
        }
    };
    const setActiveTab = (nextTab, opts = {}) => {
        const prevTab = activeTab;
        tabSwitchSeq += 1;
        activeTab = normalizeTab(nextTab);
        syncTabDom();
        if (opts.focusTab && elSettingsTabs) {
            const targetBtn = elSettingsTabs.querySelector(`[data-settings-tab="${activeTab}"]`);
            targetBtn?.focus();
        }
        if (opts.clearStatus !== false) {
            setSettingsStatus("");
        }
        if (activeTab === "admin" && isAdmin) {
            if (prevTab !== "admin" && isDrawerOpen() && !admin.isLoading()) {
                void admin.loadAdminStatus(false);
            }
        }
        else if (prevTab === "admin") {
            admin.stopAdminPolling();
        }
        if (activeTab === "stream" &&
            prevTab !== "stream" &&
            isDrawerOpenAndVisible()) {
            void refreshSubscriptionInPlace();
        }
        syncSubscriptionPolling();
        admin.syncAdminPolling();
    };
    const renderCopyField = (id, label, value, { inputType = "text", hint = "", span2 = false, toggleReveal = false, } = {}) => `
    <div class="settings-field${span2 ? " span-2" : ""}">
      <label for="${id}">${escapeHtml(label)}</label>
      <div class="copy-row">
        <input id="${id}" type="${inputType}" value="${escapeHtml(value)}" autocomplete="off" spellcheck="false" readonly />
        ${toggleReveal
        ? `<button id="toggle-xt-pass-btn" class="modal-btn" type="button">${inputType === "password" ? "Show" : "Hide"}</button>`
        : ""}
        <button class="modal-btn" type="button" data-copy-target="${id}"${value ? "" : " disabled"}>Copy</button>
      </div>
      ${hint ? `<span class="field-hint">${escapeHtml(hint)}</span>` : ""}
    </div>
  `;
    const computeSubscriptionView = (sub) => {
        const exp = formatSubscriptionExpiry(sub.exp_date);
        const statusText = (sub.status || "Active").trim() || "Active";
        const statusActive = statusText.toLowerCase() === "active";
        const badgeSeverity = !statusActive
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
    const renderSubscriptionMarkup = (sub) => {
        if (!sub)
            return "";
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
    const patchSubscriptionDom = (sub) => {
        if (!elSettingsBody)
            return;
        const slotEl = elSettingsBody.querySelector("#acct-upstream-subscription-slot");
        if (!slotEl)
            return;
        if (!sub) {
            if (slotEl.querySelector("#acct-upstream-subscription")) {
                slotEl.innerHTML = "";
            }
            return;
        }
        const statusEl = elSettingsBody.querySelector("#acct-sub-status");
        const expiryEl = elSettingsBody.querySelector("#acct-sub-expiry");
        const connsEl = elSettingsBody.querySelector("#acct-sub-conns");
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
    const applyAccountMeta = (info) => {
        lastAccountInfo = info;
        setAdmin(Boolean(info.is_admin));
        activeTab = normalizeTab(activeTab);
        if (!isAdmin) {
            admin.reset();
        }
        if (elSettingsEmailBadge) {
            elSettingsEmailBadge.textContent = info.email;
        }
        syncSubscriptionPolling();
    };
    const renderAccountView = (info) => {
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
            ...lineups.map((lu) => `<option value="${escapeHtml(lu.key)}">${escapeHtml(lu.label)}${lu.lineup_id ? ` [${escapeHtml(lu.lineup_id)}]` : ""} (${lu.channel_count} ch)</option>`),
        ].join("");
        const xtreamLineupField = lineups.length > 0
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
        const adminPaneHtml = isAdmin
            ? `
      <section id="settings-pane-admin" class="settings-pane" role="tabpanel" aria-labelledby="settings-tab-admin"${activeTab === "admin" ? "" : " hidden"}>
        <div id="admin-dashboard-slot">${admin.renderDashboardSlot()}</div>
      </section>
    `
            : "";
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
              <input id="pwd-current" type="password" autocomplete="current-password" maxlength="${MAX_PASSWORD_CHARS}" required />
            </div>
            <div class="settings-field">
              <label for="pwd-new">New Password</label>
              <input id="pwd-new" type="password" autocomplete="new-password" minlength="8" maxlength="${MAX_PASSWORD_CHARS}" required />
            </div>
            <div class="settings-field">
              <label for="pwd-confirm">Confirm New Password</label>
              <input id="pwd-confirm" type="password" autocomplete="new-password" minlength="8" maxlength="${MAX_PASSWORD_CHARS}" required />
            </div>
          </div>
          <div class="settings-actions-row">
            <span class="field-hint">8–${MAX_PASSWORD_CHARS} characters. Other signed-in web browsers will be signed out.</span>
            <button id="pwd-save-btn" class="modal-btn primary-btn" type="submit">Update Password</button>
          </div>
        </form>
      </section>
      ${adminPaneHtml}
    `;
        replaceHtmlPreservingFocus(elSettingsBody, bodyHtml);
        syncTabDom();
        const lineupSelect = elSettingsBody.querySelector("#acct-xtream-lineup-select");
        if (lineupSelect) {
            lineupSelect.value = info.xtream_lineup || "";
        }
        const logoThemeSelect = elSettingsBody.querySelector("#acct-xtream-logo-theme-select");
        if (logoThemeSelect) {
            logoThemeSelect.value = info.xtream_logo_theme || "";
        }
        const prefixSelect = elSettingsBody.querySelector("#acct-xtream-prefix-select");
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
    const loadAccountIntoDrawer = async (forceRefresh = false) => {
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
            if (handleUnauthorizedResponse(resp))
                return;
            if (!resp.ok) {
                throw new Error(`HTTP ${resp.status}`);
            }
            const data = (await resp.json());
            if (reqSeq !== accountRequestSeq || !isDrawerOpen()) {
                return;
            }
            // Preserve in-progress Password form inputs if the user switched tabs
            // while a background/reload `/api/account` fetch was in flight.
            const preservePwdDraft = activeTab === "password" &&
                Boolean(elSettingsBody?.querySelector("#password-change-form"));
            if (preservePwdDraft) {
                applyAccountMeta(data);
                patchSubscriptionDom(data.upstream_subscription);
                syncTabDom();
            }
            else {
                renderAccountView(data);
            }
            if (activeTab === "stream") {
                setSettingsStatus("");
            }
        }
        catch (err) {
            if (reqSeq !== accountRequestSeq || !isDrawerOpen()) {
                return;
            }
            if (activeTab === "stream" || !lastAccountInfo) {
                setSettingsStatus(`Unable to load account details: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            if (forceRefresh) {
                endReloadBusy();
            }
        }
    };
    const refreshSubscriptionInPlace = async () => {
        if (backgroundRefreshInFlight ||
            mutationInFlight ||
            activeTab !== "stream" ||
            !isDrawerOpenAndVisible()) {
            return;
        }
        const seqAtStart = accountRequestSeq;
        backgroundRefreshInFlight = true;
        try {
            const resp = await fetch("/api/account");
            if (handleUnauthorizedResponse(resp))
                return;
            if (!resp.ok)
                return;
            if (seqAtStart !== accountRequestSeq ||
                mutationInFlight ||
                activeTab !== "stream" ||
                !isDrawerOpen()) {
                return;
            }
            const data = (await resp.json());
            if (seqAtStart !== accountRequestSeq ||
                mutationInFlight ||
                activeTab !== "stream" ||
                !isDrawerOpen()) {
                return;
            }
            const nextAdmin = Boolean(data.is_admin);
            if (!elSettingsBody ||
                !elSettingsBody.querySelector("#acct-upstream-subscription-slot") ||
                nextAdmin !== isAdmin) {
                renderAccountView(data);
                setSettingsStatus("");
                return;
            }
            lastAccountInfo = lastAccountInfo
                ? {
                    ...lastAccountInfo,
                    upstream_subscription: data.upstream_subscription,
                }
                : data;
            patchSubscriptionDom(data.upstream_subscription);
            syncSubscriptionPolling();
        }
        catch {
            // Transient background polling errors are ignored silently.
        }
        finally {
            backgroundRefreshInFlight = false;
        }
    };
    const openSettingsDrawer = async (initialTab = "stream") => {
        if (!elSettingsOverlay)
            return;
        if (elSettingsOverlay.hidden) {
            lastFocusedBeforeSettings = document.activeElement;
        }
        const myOpenSeq = ++openSeq;
        const requestedTab = initialTab;
        const seqAtOpen = tabSwitchSeq;
        activeTab = normalizeTab(initialTab);
        syncTabDom();
        elSettingsOverlay.hidden = false;
        elSettingsCloseBtn?.focus();
        await loadAccountIntoDrawer();
        if (myOpenSeq !== openSeq || !isDrawerOpen())
            return;
        // Only apply deferred cold-open `admin` routing if the user didn't pick
        // another tab while `/api/account` was in flight.
        if (tabSwitchSeq === seqAtOpen &&
            requestedTab === "admin" &&
            isAdmin &&
            activeTab !== "admin") {
            activeTab = "admin";
            syncTabDom();
        }
        if (activeTab === "admin" && isAdmin && !admin.isLoading()) {
            await admin.loadAdminStatus(false);
        }
        if (myOpenSeq !== openSeq || !isDrawerOpen())
            return;
        syncSubscriptionPolling();
        admin.syncAdminPolling();
    };
    const closeSettingsDrawer = () => {
        openSeq += 1;
        admin.closeLogViewerModal(false);
        if (!elSettingsOverlay)
            return;
        stopAllPolling();
        clipboard.clearTimers();
        elSettingsOverlay.hidden = true;
        restoreFocus(lastFocusedBeforeSettings, !elPlayerOverlay.hidden ? elPlayerOverlay : elSettingsBtn);
        lastFocusedBeforeSettings = null;
    };
    const checkSettingsAvailability = async () => {
        if (!elSettingsBtn)
            return;
        try {
            const resp = await fetch("/api/account?include_subscription=0");
            if (!resp.ok)
                return;
            const data = (await resp.json());
            setAdmin(Boolean(data.is_admin));
            syncTabDom();
            if (elSettingsEmailBadge && data.email) {
                elSettingsEmailBadge.textContent = data.email;
            }
            elSettingsBtn.hidden = false;
        }
        catch {
            // Keep Account button hidden if account endpoint is unreachable.
        }
    };
    const handleCopyTarget = async (targetId, btn) => {
        const input = document.getElementById(targetId);
        if (!input || !input.value)
            return;
        try {
            await clipboard.copyText(input.value, input);
            clipboard.flashButtonLabel(btn);
            setSettingsStatus("Copied to clipboard.", "ok");
        }
        catch (err) {
            setSettingsStatus(`Copy failed: ${errorMessage(err)}`, "error");
        }
    };
    const handleRegenerateCredentials = async (btn) => {
        if (mutationInFlight || !confirmRegenerate())
            return;
        mutationInFlight = true;
        const reqSeq = ++accountRequestSeq;
        btn.disabled = true;
        setSettingsStatus("Regenerating stream credentials…");
        try {
            const resp = await fetch("/api/account/stream-credentials/regenerate", {
                method: "POST",
            });
            if (handleUnauthorizedResponse(resp))
                return;
            const data = (await resp.json().catch(() => ({})));
            if (reqSeq !== accountRequestSeq || !isDrawerOpen())
                return;
            if (!resp.ok || !data.xtream_username) {
                setSettingsStatus(data.error || `Regeneration failed (HTTP ${resp.status})`, "error");
                return;
            }
            renderAccountView(data);
            setSettingsStatus("New Bellhop Xtream credentials saved. Update your external IPTV players.", "ok");
        }
        catch (err) {
            if (reqSeq !== accountRequestSeq || !isDrawerOpen())
                return;
            setSettingsStatus(`Network error regenerating credentials: ${errorMessage(err)}`, "error");
        }
        finally {
            mutationInFlight = false;
            btn.disabled = false;
        }
    };
    const postAccountSelectUpdate = async (selectEl, { prevValue, endpoint, payloadKey, pendingMsg, errPrefix, serializeValue, formatSuccessMsg, }) => {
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
            if (handleUnauthorizedResponse(resp))
                return;
            const data = (await resp.json().catch(() => ({})));
            if (reqSeq !== accountRequestSeq || !isDrawerOpen())
                return;
            if (!resp.ok || !data.xtream_username) {
                selectEl.value = prevValue;
                setSettingsStatus(data.error || `${errPrefix} (HTTP ${resp.status})`, "error");
                return;
            }
            const fullData = data;
            renderAccountView(fullData);
            setSettingsStatus(formatSuccessMsg(fullData, nextValue), "ok");
        }
        catch (err) {
            if (reqSeq !== accountRequestSeq || !isDrawerOpen())
                return;
            selectEl.value = prevValue;
            setSettingsStatus(`${errPrefix}: ${errorMessage(err)}`, "error");
        }
        finally {
            mutationInFlight = false;
            selectEl.disabled = false;
        }
    };
    const handleXtreamLineupChange = (selectEl) => postAccountSelectUpdate(selectEl, {
        prevValue: lastAccountInfo?.xtream_lineup || "",
        endpoint: "/api/account/lineup",
        payloadKey: "lineup",
        pendingMsg: "Updating Xtream API lineup…",
        errPrefix: "Failed to update Xtream lineup",
        formatSuccessMsg: (data, nextValue) => {
            const chosen = (data.available_lineups || []).find((lu) => lu.key === (data.effective_xtream_lineup || nextValue));
            const label = data.xtream_lineup
                ? chosen?.label || data.xtream_lineup
                : `Server Default (${chosen?.label || data.effective_xtream_lineup || "Default"})`;
            return `Xtream API lineup set to ${label}.`;
        },
    });
    const handleXtreamLogoThemeChange = (selectEl) => postAccountSelectUpdate(selectEl, {
        prevValue: lastAccountInfo?.xtream_logo_theme || "",
        endpoint: "/api/account/logo-theme",
        payloadKey: "logo_theme",
        pendingMsg: "Updating Xtream API logo style…",
        errPrefix: "Failed to update Xtream logo style",
        formatSuccessMsg: (data) => {
            const label = data.xtream_logo_theme === "light"
                ? "Light Backgrounds"
                : data.xtream_logo_theme === "dark"
                    ? "Dark Backgrounds"
                    : "Default (Dark Backgrounds)";
            return `Xtream API logo style set to ${label}.`;
        },
    });
    const handleXtreamPrefixChange = (selectEl) => {
        const curPref = lastAccountInfo?.xtream_prefix_channel_numbers;
        const prevValue = curPref === null || curPref === undefined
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
                const label = data.xtream_prefix_channel_numbers === true
                    ? "On (Prepend Numbers)"
                    : data.xtream_prefix_channel_numbers === false
                        ? "Off (Channel Name Only)"
                        : "Default (On — Prepend Numbers)";
                return `Xtream API channel number prefix set to ${label}.`;
            },
        });
    };
    const handlePasswordSubmit = async (form) => {
        const curInput = form.querySelector("#pwd-current");
        const newInput = form.querySelector("#pwd-new");
        const confInput = form.querySelector("#pwd-confirm");
        const saveBtn = form.querySelector("#pwd-save-btn");
        if (!curInput || !newInput || !confInput)
            return;
        const currentPassword = curInput.value;
        const newPassword = newInput.value;
        const confirmPassword = confInput.value;
        if (!currentPassword || !newPassword) {
            setSettingsStatus("Enter current and new passwords.", "error");
            return;
        }
        if (newPassword.trim().length < 8) {
            setSettingsStatus("New password must be at least 8 non-space characters.", "error");
            return;
        }
        if (newPassword.length > MAX_PASSWORD_CHARS ||
            new TextEncoder().encode(newPassword).length > MAX_PASSWORD_BYTES) {
            setSettingsStatus(`New password must not exceed ${MAX_PASSWORD_CHARS} characters.`, "error");
            return;
        }
        if (newPassword !== confirmPassword) {
            setSettingsStatus("New password and confirmation do not match.", "error");
            return;
        }
        if (newPassword === currentPassword) {
            setSettingsStatus("New password must be different from your current password.", "error");
            return;
        }
        if (saveBtn)
            saveBtn.disabled = true;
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
            if (handleUnauthorizedResponse(resp))
                return;
            const data = (await resp.json().catch(() => ({})));
            if (!resp.ok || !data.ok) {
                setSettingsStatus(data.error || `Password update failed (HTTP ${resp.status})`, "error");
                return;
            }
            curInput.value = "";
            newInput.value = "";
            confInput.value = "";
            setSettingsStatus("Web password updated.", "ok");
        }
        catch (err) {
            setSettingsStatus(`Network error updating password: ${errorMessage(err)}`, "error");
        }
        finally {
            if (saveBtn)
                saveBtn.disabled = false;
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
            if (activeTab === "admin" && isAdmin) {
                void admin.loadAdminStatus(true);
                return;
            }
            void loadAccountIntoDrawer(true);
        });
    }
    if (elSettingsTabs) {
        elSettingsTabs.addEventListener("click", (e) => {
            const target = e.target;
            const btn = target
                ? target.closest("[data-settings-tab]")
                : null;
            const tab = btn?.dataset["settingsTab"];
            if (tab === "stream" ||
                tab === "password" ||
                (tab === "admin" && isAdmin)) {
                setActiveTab(tab);
            }
        });
        elSettingsTabs.addEventListener("keydown", (e) => {
            handleTablistKeydown(e, {
                items: visibleTabs(),
                activeItem: activeTab,
                onSelect: (targetTab) => {
                    setActiveTab(targetTab, { focusTab: true });
                },
            });
        });
    }
    if (elSettingsBody) {
        elSettingsBody.addEventListener("click", (e) => {
            const target = e.target;
            const btn = target ? target.closest("button") : null;
            if (!btn)
                return;
            if (btn.id === "admin-force-sync-btn") {
                if (!btn.disabled) {
                    void admin.handleForceSyncNow(btn);
                }
                return;
            }
            if (btn.id === "admin-rescan-failed-btn") {
                if (!btn.disabled) {
                    void admin.handleRescanFailed(btn);
                }
                return;
            }
            const openLogStream = btn.dataset["openLogStream"];
            if (openLogStream) {
                if (!btn.disabled &&
                    !btn.classList.contains("is-disabled") &&
                    btn.getAttribute("aria-disabled") !== "true") {
                    void admin.openLogViewerModal(normalizeLogStream(openLogStream));
                }
                return;
            }
            if (btn.id === "toggle-xt-pass-btn") {
                revealPassword = !revealPassword;
                const passEl = document.getElementById("acct-xt-pass");
                if (passEl) {
                    passEl.type = revealPassword ? "text" : "password";
                }
                btn.textContent = revealPassword ? "Hide" : "Show";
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
        elSettingsBody.addEventListener("change", (e) => {
            const target = e.target;
            if (!target)
                return;
            if (target.id === "acct-xtream-lineup-select") {
                void handleXtreamLineupChange(target);
            }
            else if (target.id === "acct-xtream-logo-theme-select") {
                void handleXtreamLogoThemeChange(target);
            }
            else if (target.id === "acct-xtream-prefix-select") {
                void handleXtreamPrefixChange(target);
            }
        });
        elSettingsBody.addEventListener("submit", (e) => {
            const form = e.target;
            if (form && form.id === "password-change-form") {
                e.preventDefault();
                void handlePasswordSubmit(form);
            }
        });
    }
    const destroy = () => {
        stopAllPolling();
        clipboard.clearTimers();
        admin.closeLogViewerModal(false);
    };
    return {
        openSettingsDrawer,
        closeSettingsDrawer,
        checkSettingsAvailability,
        setActiveTab,
        isAdmin: () => isAdmin,
        openLogViewerModal: admin.openLogViewerModal,
        closeLogViewerModal: () => admin.closeLogViewerModal(true),
        isLogViewerOpen: admin.isLogViewerOpen,
        destroy,
    };
};
