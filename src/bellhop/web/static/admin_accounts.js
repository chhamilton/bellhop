/**
 * Admin Accounts, Invites, Upstream Validity & Audited Credential Reveal
 * controller (`/api/admin/accounts*`).
 */
import { adminFetchJson } from "./admin.js";
import { errorMessage, escapeHtml, formatSubscriptionExpiry, } from "./guide_logic.js";
import { createClipboardCopyHelper, replaceHtmlPreservingFocus, restoreFocus, setPasswordFieldVisibility, } from "./render.js";
export const REVEAL_TTL_MS = 30_000;
const DEFAULT_INVITE_TTL_SEC = 48 * 3600;
const SLUG_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
export const formatInviteTtlLabel = (ttlSec) => {
    const sec = typeof ttlSec === "number" && Number.isFinite(ttlSec) && ttlSec > 0
        ? Math.round(ttlSec)
        : DEFAULT_INVITE_TTL_SEC;
    if (sec % 3600 === 0)
        return `${String(sec / 3600)}h`;
    if (sec >= 60)
        return `${String(Math.round(sec / 60))}m`;
    return `${String(sec)}s`;
};
export const formatRelativeTimestamp = (epochSec, nowMs = Date.now()) => {
    if (epochSec === null || !Number.isFinite(epochSec) || epochSec <= 0) {
        return "Never";
    }
    const diffSec = Math.round(epochSec - nowMs / 1000);
    const absSec = Math.abs(diffSec);
    if (absSec < 60) {
        return diffSec >= 0 ? "in <1m" : "just now";
    }
    const formatUnit = (val, unit) => diffSec >= 0 ? `in ${String(val)}${unit}` : `${String(val)}${unit} ago`;
    if (absSec < 3600)
        return formatUnit(Math.floor(absSec / 60), "m");
    if (absSec < 86_400)
        return formatUnit(Math.floor(absSec / 3600), "h");
    if (absSec < 86_400 * 14)
        return formatUnit(Math.floor(absSec / 86_400), "d");
    try {
        return new Intl.DateTimeFormat(undefined, {
            year: "numeric",
            month: "short",
            day: "numeric",
        }).format(new Date(epochSec * 1000));
    }
    catch {
        return new Date(epochSec * 1000).toISOString().slice(0, 10);
    }
};
export const formatAbsoluteTimestamp = (epochSec) => {
    if (epochSec === null || !Number.isFinite(epochSec) || epochSec <= 0) {
        return "—";
    }
    try {
        return new Intl.DateTimeFormat(undefined, {
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit",
        }).format(new Date(epochSec * 1000));
    }
    catch {
        return new Date(epochSec * 1000).toISOString().slice(0, 16);
    }
};
export const formatUpstreamValidity = (acct, nowMs = Date.now()) => {
    const exp = formatSubscriptionExpiry(acct.upstream_exp_date, nowMs);
    switch (acct.upstream_validity) {
        case "ok":
            return { label: "Upstream OK", tone: "ok", detail: exp.label };
        case "expiring_soon":
            return { label: "Expires Soon", tone: "warn", detail: exp.label };
        case "expired":
            return {
                label: "Expired",
                tone: "error",
                detail: exp.severity === "expired"
                    ? exp.label
                    : acct.upstream_status || "Expired",
            };
        case "invalid":
            return {
                label: "Invalid",
                tone: "error",
                detail: acct.upstream_status &&
                    acct.upstream_status.toLowerCase() !== "invalid"
                    ? `Status: ${acct.upstream_status}`
                    : "auth=0 · invalid credentials",
            };
        case "unreachable":
            return {
                label: "Unreachable",
                tone: "neutral",
                detail: "Upstream query failed",
            };
        default:
            return {
                label: acct.upstream_status || "Unknown",
                tone: "neutral",
                detail: acct.upstream_error ? "Upstream query failed" : exp.label,
            };
    }
};
export const formatStreamingSummary = (acct) => {
    const suffix = acct.releasing ? " (releasing…)" : "";
    if (acct.bellhop_web_active > 0) {
        const ch = acct.web_channel
            ? `${acct.web_channel}${acct.web_mode ? ` (${acct.web_mode})` : ""}`
            : `${String(acct.active_connections)}/${String(acct.max_connections)}`;
        return { label: `Web · ${ch}${suffix}`, tone: "web" };
    }
    if (acct.validator_active > 0) {
        return { label: `Validator · Probing${suffix}`, tone: "external" };
    }
    if (acct.xtream_redirect_pending > 0 || acct.external_active > 0) {
        const hint = acct.last_xtream_channel
            ? ` · last: ${acct.last_xtream_channel}`
            : "";
        return {
            label: `External · ${String(acct.active_connections)}/${String(acct.max_connections)}${hint}${suffix}`,
            tone: "external",
        };
    }
    if (acct.active_connections > 0) {
        return {
            label: `Active · ${String(acct.active_connections)}/${String(acct.max_connections)}${suffix}`,
            tone: "external",
        };
    }
    return {
        label: `Idle · 0/${String(acct.max_connections)}${suffix}`,
        tone: "idle",
    };
};
export const renderInviteDeliveryBannerMarkup = (email, invite) => {
    if (invite.email_status === "sent") {
        return `
      <div class="admin-delivery-title">Email sent to ${escapeHtml(email)}</div>
      <div class="admin-delivery-body">SMTP accepted the invite message. The one-time link below is also shown for convenience or alternate delivery.</div>
    `;
    }
    if (invite.email_status === "skipped") {
        return `
      <div class="admin-delivery-title">Account created &mdash; invite email skipped</div>
      <div class="admin-delivery-body">No email was sent to ${escapeHtml(email)}. Copy the one-time link below to test or share manually.</div>
    `;
    }
    if (invite.email_status === "not_configured") {
        return `
      <div class="admin-delivery-title">Email not sent &mdash; SMTP is not configured</div>
      <div class="admin-delivery-body">Copy the one-time link below and send it directly to ${escapeHtml(email)}.</div>
    `;
    }
    const errTail = invite.email_error
        ? ` (${escapeHtml(invite.email_error)})`
        : "";
    return `
    <div class="admin-delivery-title">Email delivery failed for ${escapeHtml(email)}</div>
    <div class="admin-delivery-body">The account and invite token are still valid${errTail}. Copy the one-time link below to share manually.</div>
  `;
};
const deliveryToneClass = (emailStatus) => {
    if (emailStatus === "sent")
        return "is-ok";
    if (emailStatus === "skipped")
        return "";
    if (emailStatus === "not_configured")
        return "is-warn";
    return "is-error";
};
const validityBadgeHtml = (badge) => `<span class="admin-validity-badge is-${badge.tone}" title="${escapeHtml(badge.detail)}">${escapeHtml(badge.label)}</span>`;
const COPY_ICON_SVG = `
  <svg class="icon-copy" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
  </svg>
  <svg class="icon-check" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <polyline points="20 6 9 17 4 12"></polyline>
  </svg>
`.trim();
const renderCredentialBoxMarkup = (accountId, field, label, username, rev, nowMs) => {
    const key = `${accountId}:${field}`;
    const shown = Boolean(rev && rev.expiresAtMs > nowMs);
    const secs = shown && rev ? Math.ceil((rev.expiresAtMs - nowMs) / 1000) : 0;
    const escId = escapeHtml(accountId);
    const escKey = escapeHtml(key);
    const escLabel = escapeHtml(label);
    return `
    <div class="admin-cred-box">
      <div class="admin-cred-inline">
        <span class="admin-meta-label">${escLabel}</span>
        <span class="admin-cred-pair">
          <code class="admin-cred-val">${escapeHtml(username)}</code>
          <button class="admin-copy-icon-btn" type="button" data-focus-key="copy-user:${escKey}" data-copy-username="${escId}" data-copy-field="${field}" aria-label="Copy ${escLabel} username" title="Copy ${escLabel} username">${COPY_ICON_SVG}</button>
        </span>
        <span class="admin-cred-sep">/</span>
        <span class="admin-cred-pair">
          <code class="admin-cred-val${shown ? " is-revealed" : " is-masked"}">${shown && rev ? escapeHtml(rev.value) : "••••••••"}</code>
          ${shown && rev ? `<button class="admin-copy-icon-btn" type="button" data-focus-key="copy:${escKey}" data-copy-secret="${escKey}" aria-label="Copy ${escLabel} password" title="Copy ${escLabel} password">${COPY_ICON_SVG}</button>` : ""}
        </span>
        ${shown ? `<span class="admin-reveal-timer" data-reveal-key="${escKey}">(${String(secs)}s)</span>` : ""}
      </div>
      <div class="admin-cred-actions">
        <button class="modal-btn" type="button" data-focus-key="rev:${escKey}" data-reveal-account="${escId}" data-reveal-field="${field}" aria-pressed="${shown ? "true" : "false"}">${shown ? "Hide" : "Reveal"}</button>
      </div>
    </div>
  `;
};
const renderInviteStripMarkup = (acct, writable, nowMs) => {
    if (!acct.invite_pending)
        return "";
    const escId = escapeHtml(acct.account_id);
    const disabledAttr = writable ? "" : ' disabled title="Read-only mode"';
    if (acct.invite_expired) {
        return `
      <div class="admin-invite-strip is-expired">
        <div class="admin-invite-meta">
          <strong>Invite Expired</strong>
          <span>Sent: ${escapeHtml(formatAbsoluteTimestamp(acct.invite_sent_at))}</span>
          <span>Expired: ${escapeHtml(formatAbsoluteTimestamp(acct.invite_expires_at))} (${escapeHtml(formatRelativeTimestamp(acct.invite_expires_at, nowMs))})</span>
        </div>
        <button class="modal-btn danger-btn" type="button" data-focus-key="resend:${escId}" data-resend-invite="${escId}"${disabledAttr}>Resend Invite</button>
      </div>
    `;
    }
    return `
    <div class="admin-invite-strip is-pending">
      <div class="admin-invite-meta">
        <strong>Pending Invite</strong>
        <span>Sent: ${escapeHtml(formatAbsoluteTimestamp(acct.invite_sent_at))} (${escapeHtml(formatRelativeTimestamp(acct.invite_sent_at, nowMs))})</span>
        <span>Expires: ${escapeHtml(formatAbsoluteTimestamp(acct.invite_expires_at))} (${escapeHtml(formatRelativeTimestamp(acct.invite_expires_at, nowMs))})</span>
      </div>
      <button class="modal-btn" type="button" data-focus-key="resend:${escId}" data-resend-invite="${escId}"${disabledAttr}>Resend Invite</button>
    </div>
  `;
};
const renderAccountCardMarkup = (acct, opts) => {
    const { writable, lineupsByKey, reveals, nowMs } = opts;
    const escId = escapeHtml(acct.account_id);
    const validity = formatUpstreamValidity(acct, nowMs);
    const streaming = formatStreamingSummary(acct);
    const lineupLabel = lineupsByKey.get(acct.effective_xtream_lineup) ||
        acct.effective_xtream_lineup ||
        "Default";
    const lastLoginText = formatRelativeTimestamp(acct.last_login_at, nowMs);
    const logoLabel = acct.effective_xtream_logo_theme === "light"
        ? "Light BG icons"
        : "Dark BG icons";
    const prefixLabel = acct.effective_xtream_prefix_channel_numbers
        ? "# Prefix On"
        : "# Prefix Off";
    const cardStateCls = acct.invite_pending
        ? acct.invite_expired
            ? " is-invite-expired"
            : " is-invite-pending"
        : "";
    const roAttr = writable ? "" : ' disabled title="Read-only mode"';
    const delDisabledAttr = !writable || !acct.can_delete
        ? ` disabled title="${escapeHtml(acct.delete_blocked_reason || "Read-only mode")}"`
        : "";
    return `
    <article class="admin-account-card${cardStateCls}" data-account-id="${escId}">
      <div class="admin-row-top">
        <div class="admin-account-ident">
          <div class="admin-row-title">
            <span>${escapeHtml(acct.email)}</span>
            <span class="meta-pill">${escId}</span>
            ${acct.is_admin ? '<span class="sub-badge is-ok">Admin / Pipeline</span>' : ""}
            ${acct.is_self ? '<span class="admin-self-pill">You</span>' : ""}
            ${validityBadgeHtml(validity)}
          </div>
          <div class="admin-account-meta">
            <span>${escapeHtml(validity.detail)}</span>
            <span>&bull;</span>
            <span>Last login: <strong>${escapeHtml(lastLoginText)}</strong></span>
            <span>&bull;</span>
            <span>${escapeHtml(lineupLabel)}</span>
            <span>&bull;</span>
            <span>${escapeHtml(logoLabel)}</span>
            <span>&bull;</span>
            <span>${escapeHtml(prefixLabel)}</span>
          </div>
        </div>
        <div class="admin-header-controls">
          <span class="admin-stream-pill is-${streaming.tone}">${escapeHtml(streaming.label)}</span>
          <button class="modal-btn" type="button" data-focus-key="edit:${escId}" data-edit-account="${escId}"${roAttr}>Edit</button>
          <button class="modal-btn danger-outline-btn" type="button" data-focus-key="del:${escId}" data-delete-account="${escId}"${delDisabledAttr}>Delete</button>
        </div>
      </div>
      ${renderInviteStripMarkup(acct, writable, nowMs)}
      <div class="admin-cred-grid">
        ${renderCredentialBoxMarkup(acct.account_id, "xtream_password", "Xtream", acct.xtream_username, reveals?.get(`${acct.account_id}:xtream_password`), nowMs)}
        ${renderCredentialBoxMarkup(acct.account_id, "upstream_password", "Upstream", acct.upstream_username, reveals?.get(`${acct.account_id}:upstream_password`), nowMs)}
      </div>
    </article>
  `;
};
export const renderAdminAccountsSectionMarkup = (data, opts = {}) => {
    const nowMs = opts.nowMs ?? Date.now();
    if (!data) {
        return `
      <div class="settings-group" id="admin-accounts-card">
        <div class="admin-section-header">
          <h3>Accounts &amp; Tuners</h3>
          <span class="field-hint">${opts.loadError ? "Unavailable" : "Loading…"}</span>
        </div>
        ${opts.loadError
            ? `<div class="settings-alert-note">${escapeHtml(opts.loadError)}</div>`
            : `<p class="field-hint">Loading accounts and validating upstream status…</p>`}
      </div>
    `;
    }
    const lineupsByKey = new Map(data.available_lineups.map((lu) => [lu.key, lu.label]));
    const total = data.accounts.length;
    const activeCount = data.accounts.filter((a) => a.active_connections > 0).length;
    const pendingCount = data.accounts.filter((a) => a.invite_pending && !a.invite_expired).length;
    const expiredInviteCount = data.accounts.filter((a) => a.invite_pending && a.invite_expired).length;
    const issueCount = data.accounts.filter((a) => ["expiring_soon", "expired", "invalid", "unreachable"].includes(a.upstream_validity)).length;
    const summaryPills = [
        `<span class="admin-stat-pill">${String(total)} account${total === 1 ? "" : "s"}</span>`,
        `<span class="admin-stat-pill${activeCount > 0 ? " is-web" : ""}">${String(activeCount)} streaming</span>`,
    ];
    if (pendingCount > 0) {
        summaryPills.push(`<span class="admin-stat-pill is-warn">${String(pendingCount)} pending invite${pendingCount === 1 ? "" : "s"}</span>`);
    }
    if (expiredInviteCount > 0) {
        summaryPills.push(`<span class="admin-stat-pill is-error">${String(expiredInviteCount)} expired invite${expiredInviteCount === 1 ? "" : "s"}</span>`);
    }
    if (issueCount > 0) {
        summaryPills.push(`<span class="admin-stat-pill is-error">${String(issueCount)} upstream alert${issueCount === 1 ? "" : "s"}</span>`);
    }
    const rowsHtml = data.accounts
        .map((acct) => renderAccountCardMarkup(acct, {
        writable: data.writable,
        lineupsByKey,
        reveals: opts.reveals,
        nowMs,
    }))
        .join("");
    const roHint = data.writable
        ? "Upstream checked automatically on load &middot; secrets auto-mask after 30s"
        : "Read-only mode &middot; account creation and mutations are disabled";
    const inviteBtnAttr = data.writable ? "" : ' disabled title="Read-only mode"';
    return `
    <div class="settings-group" id="admin-accounts-card">
      <div class="admin-section-header">
        <div class="admin-title-with-pills">
          <h3>Accounts &amp; Tuners</h3>
          <div class="admin-pills-row">${summaryPills.join("")}</div>
        </div>
        <div class="admin-header-controls">
          <span class="field-hint">${roHint}</span>
          <button id="admin-open-invite-card-btn" class="modal-btn primary-btn" type="button"${inviteBtnAttr}>+ Invite Account</button>
        </div>
      </div>
      <div class="admin-accounts-list">${rowsHtml || '<p class="field-hint">No accounts configured.</p>'}</div>
    </div>
  `;
};
/** Controller managing Accounts list, Invites, Edit/Validate, Reveal & Delete. */
export const createAdminAccountsController = (deps) => {
    const { elAccountsSlot, clipboard = createClipboardCopyHelper(), setStatus, handleUnauthorized, onAdminDemoted, onAccountsLoaded, getFallbackFocusEl, } = deps;
    const listenerAbort = typeof AbortController === "function" ? new AbortController() : null;
    const listenerOpts = listenerAbort
        ? { signal: listenerAbort.signal }
        : undefined;
    const fetchHooks = { handleUnauthorized, onAdminDemoted };
    const byId = (id) => typeof document !== "undefined"
        ? document.getElementById(id)
        : null;
    // Invite modal elements
    const elInvOverlay = byId("admin-invite-overlay");
    const elInvBackdrop = byId("admin-invite-backdrop");
    const elInvCloseBtn = byId("admin-invite-close-btn");
    const elInvStepper = byId("admin-invite-stepper");
    const elInvUpUser = byId("inv-up-user");
    const elInvUpPass = byId("inv-up-pass");
    const elInvTogglePassBtn = byId("inv-toggle-pass-btn");
    const elInvValidateBtn = byId("inv-validate-btn");
    const elInvValResult = byId("inv-validation-result");
    const elInvEmail = byId("inv-email");
    const elInvSlug = byId("inv-slug");
    const elInvLineup = byId("inv-lineup");
    const elInvLogoTheme = byId("inv-logo-theme");
    const elInvPrefix = byId("inv-prefix");
    const elInvPrefixPreview = byId("inv-prefix-preview");
    const elInvAdmin = byId("inv-admin");
    const elInvStep2Err = byId("inv-step2-error");
    const elInvReviewSummary = byId("inv-review-summary");
    const elInvSendEmail = byId("inv-send-email");
    const elInvSendEmailHint = byId("inv-send-email-hint");
    const elInvStep3Err = byId("inv-step3-error");
    const elInvDeliveryBanner = byId("inv-delivery-banner");
    const elInvCreatedUrl = byId("inv-created-url");
    const elInvCopyLinkBtn = byId("inv-copy-link-btn");
    const elInvBackBtn = byId("inv-back-btn");
    const elInvCancelBtn = byId("inv-cancel-btn");
    const elInvNextBtn = byId("inv-next-btn");
    const elInvSubmitBtn = byId("inv-submit-btn");
    const elInvDoneBtn = byId("inv-done-btn");
    // Resend modal elements
    const elResendOverlay = byId("admin-resend-overlay");
    const elResendBackdrop = byId("admin-resend-backdrop");
    const elResendCloseBtn = byId("admin-resend-close-btn");
    const elResendTitle = byId("admin-resend-title");
    const elResendDeliveryBanner = byId("resend-delivery-banner");
    const elResendUrlInput = byId("resend-url-input");
    const elResendCopyBtn = byId("resend-copy-link-btn");
    const elResendDoneBtn = byId("resend-done-btn");
    // Edit modal elements
    const elEditOverlay = byId("admin-edit-overlay");
    const elEditBackdrop = byId("admin-edit-backdrop");
    const elEditCloseBtn = byId("admin-edit-close-btn");
    const elEditTitle = byId("admin-edit-title");
    const elEditEmail = byId("edit-email");
    const elEditLineup = byId("edit-lineup");
    const elEditLogoTheme = byId("edit-logo-theme");
    const elEditPrefix = byId("edit-prefix");
    const elEditAdmin = byId("edit-admin");
    const elEditAdminGuard = byId("edit-admin-guard");
    const elEditCurrentValidity = byId("edit-current-validity");
    const elEditUpUser = byId("edit-up-user");
    const elEditUpPass = byId("edit-up-pass");
    const elEditRevealUpBtn = byId("edit-reveal-up-btn");
    const elEditValidateBtn = byId("edit-validate-btn");
    const elEditValidateHint = byId("edit-validate-hint");
    const elEditValResult = byId("edit-validation-result");
    const elEditRotateXtBtn = byId("edit-rotate-xt-btn");
    const elEditSendResetBtn = byId("edit-send-reset-btn");
    const elEditResetResult = byId("edit-reset-result");
    const elEditXtUser = byId("edit-xt-user");
    const elEditXtPass = byId("edit-xt-pass");
    const elEditXtTimer = byId("edit-xt-timer");
    const elEditCopyXtUserBtn = byId("edit-copy-xt-user-btn");
    const elEditRevealXtBtn = byId("edit-reveal-xt-btn");
    const elEditCopyXtPassBtn = byId("edit-copy-xt-pass-btn");
    const elEditAuxResult = byId("edit-aux-result");
    const elEditError = byId("edit-error");
    const elEditCancelBtn = byId("edit-cancel-btn");
    const elEditSaveBtn = byId("edit-save-btn");
    // Delete modal elements
    const elDelOverlay = byId("admin-delete-overlay");
    const elDelBackdrop = byId("admin-delete-backdrop");
    const elDelCloseBtn = byId("admin-delete-close-btn");
    const elDelMessage = byId("del-message");
    const elDelStreamWarn = byId("del-stream-warn");
    const elDelError = byId("del-error");
    const elDelCancelBtn = byId("del-cancel-btn");
    const elDelConfirmBtn = byId("del-confirm-btn");
    let lastData = null;
    let loadError = "";
    let requestSeq = 0;
    let destroyed = false;
    let lastFocused = null;
    let lastFocusedKey = "";
    const reveals = new Map();
    let revealTickId = null;
    // Invite wizard state
    let inviteStep = 1;
    let invValidation = null;
    let invSlugTouched = false;
    let invSessionSeq = 0;
    let invValidateSeq = 0;
    // Edit modal state
    let editAccountId = null;
    let editInitialUpUser = "";
    let editRevealedUpPass = null;
    let editSessionSeq = 0;
    let editValidateSeq = 0;
    // Delete & Resend state
    let deleteAccountId = null;
    let delSessionSeq = 0;
    let resendSeq = 0;
    const findAccount = (aid) => aid ? lastData?.accounts.find((a) => a.account_id === aid) : undefined;
    const isOverlayOpen = (overlay) => Boolean(overlay && !overlay.hidden);
    const setBanner = (el, msg, tone) => {
        if (!el)
            return;
        if (!msg) {
            el.hidden = true;
            el.textContent = "";
            return;
        }
        el.className = `admin-result-banner${tone ? ` is-${tone}` : ""}`;
        el.textContent = msg;
        el.hidden = false;
    };
    const copyAndFlash = async (btn, text, opts = {}) => {
        if (!text)
            return;
        try {
            await clipboard.copyText(text, opts.fallbackInput ?? null);
            if (opts.iconBtn) {
                clipboard.flashButtonClass(btn, "is-copied");
            }
            else {
                clipboard.flashButtonLabel(btn, opts.tempLabel);
            }
            if (opts.statusMsg)
                setStatus(opts.statusMsg, "ok");
        }
        catch (err) {
            setStatus(`Copy failed (${errorMessage(err)}). Select and copy manually.`, "error");
        }
    };
    const populateInviteDeliveryPane = (bannerEl, urlInputEl, email, invite) => {
        if (bannerEl) {
            const tone = deliveryToneClass(invite.email_status);
            bannerEl.className = `admin-delivery-banner${tone ? ` ${tone}` : ""}`;
            bannerEl.innerHTML = renderInviteDeliveryBannerMarkup(email, invite);
        }
        if (urlInputEl) {
            urlInputEl.value = invite.invite_url;
        }
    };
    const renderAccounts = () => {
        if (!elAccountsSlot)
            return;
        replaceHtmlPreservingFocus(elAccountsSlot, renderAdminAccountsSectionMarkup(lastData, {
            loadError,
            reveals,
        }));
    };
    const maskEditUpPassIfUnedited = () => {
        if (!elEditUpPass || editRevealedUpPass === null)
            return;
        if (elEditUpPass.value === editRevealedUpPass) {
            elEditUpPass.value = "";
            setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, false, {
                showLabel: "Reveal",
            });
        }
        editRevealedUpPass = null;
        syncEditValidateState();
    };
    const syncEditXtreamRevealDom = () => {
        if (!editAccountId || !isOverlayOpen(elEditOverlay))
            return;
        const rev = reveals.get(`${editAccountId}:xtream_password`);
        const now = Date.now();
        if (rev && rev.expiresAtMs > now) {
            const secs = Math.ceil((rev.expiresAtMs - now) / 1000);
            if (elEditXtPass)
                elEditXtPass.textContent = rev.value;
            if (elEditXtTimer)
                elEditXtTimer.textContent = `(${String(secs)}s)`;
            if (elEditRevealXtBtn) {
                elEditRevealXtBtn.textContent = "Hide";
                elEditRevealXtBtn.setAttribute("aria-pressed", "true");
            }
            if (elEditCopyXtPassBtn)
                elEditCopyXtPassBtn.hidden = false;
        }
        else {
            if (elEditXtPass)
                elEditXtPass.textContent = "••••••••";
            if (elEditXtTimer)
                elEditXtTimer.textContent = "";
            if (elEditRevealXtBtn) {
                elEditRevealXtBtn.textContent = "Reveal";
                elEditRevealXtBtn.setAttribute("aria-pressed", "false");
            }
            if (elEditCopyXtPassBtn)
                elEditCopyXtPassBtn.hidden = true;
        }
    };
    const updateRevealTimersInPlace = (now) => {
        if (elAccountsSlot) {
            for (const el of elAccountsSlot.querySelectorAll(".admin-reveal-timer[data-reveal-key]")) {
                const key = el.dataset["revealKey"] || "";
                const entry = reveals.get(key);
                if (entry && entry.expiresAtMs > now) {
                    el.textContent = `(${String(Math.ceil((entry.expiresAtMs - now) / 1000))}s)`;
                }
            }
        }
        if (editAccountId && isOverlayOpen(elEditOverlay) && elEditXtTimer) {
            const rev = reveals.get(`${editAccountId}:xtream_password`);
            if (rev && rev.expiresAtMs > now) {
                elEditXtTimer.textContent = `(${String(Math.ceil((rev.expiresAtMs - now) / 1000))}s)`;
            }
        }
    };
    const ensureRevealTicker = () => {
        if (reveals.size === 0) {
            if (revealTickId !== null) {
                clearInterval(revealTickId);
                revealTickId = null;
            }
            return;
        }
        if (revealTickId !== null || typeof setInterval !== "function")
            return;
        revealTickId = setInterval(() => {
            const now = Date.now();
            let expiredAny = false;
            for (const [k, v] of reveals.entries()) {
                if (v.expiresAtMs <= now) {
                    reveals.delete(k);
                    expiredAny = true;
                    if (editAccountId &&
                        k === `${editAccountId}:upstream_password`) {
                        maskEditUpPassIfUnedited();
                    }
                }
            }
            if (expiredAny) {
                renderAccounts();
                syncEditXtreamRevealDom();
            }
            else {
                updateRevealTimersInPlace(now);
            }
            if (reveals.size === 0 && revealTickId !== null) {
                clearInterval(revealTickId);
                revealTickId = null;
            }
        }, 1000);
    };
    const requestReveal = async (accountId, field) => {
        try {
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(accountId)}/reveal`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ field }),
            }, fetchHooks);
            if (res.kind === "unauthorized" || res.kind === "forbidden")
                return null;
            if (!res.ok || !res.data.value) {
                setStatus(res.data.error || `Reveal failed (HTTP ${res.status}).`, "error");
                return null;
            }
            if (destroyed)
                return null;
            reveals.set(`${accountId}:${field}`, {
                value: res.data.value,
                expiresAtMs: Date.now() + REVEAL_TTL_MS,
            });
            ensureRevealTicker();
            renderAccounts();
            syncEditXtreamRevealDom();
            return res.data.value;
        }
        catch (err) {
            setStatus(`Reveal failed: ${errorMessage(err)}`, "error");
            return null;
        }
    };
    const toggleReveal = async (accountId, field) => {
        const key = `${accountId}:${field}`;
        const existing = reveals.get(key);
        if (existing && existing.expiresAtMs > Date.now()) {
            reveals.delete(key);
            if (editAccountId === accountId && field === "upstream_password") {
                maskEditUpPassIfUnedited();
            }
            renderAccounts();
            syncEditXtreamRevealDom();
            ensureRevealTicker();
            return;
        }
        await requestReveal(accountId, field);
    };
    const populateLineupSelect = (selectEl, includeDefaultLabel) => {
        if (!selectEl)
            return;
        const lineups = lastData?.available_lineups ?? [];
        selectEl.innerHTML = [
            `<option value="">${escapeHtml(includeDefaultLabel)}</option>`,
            ...lineups.map((lu) => `<option value="${escapeHtml(lu.key)}">${escapeHtml(lu.label)}${lu.lineup_id ? ` [${escapeHtml(lu.lineup_id)}]` : ""}</option>`),
        ].join("");
    };
    const validateUpstreamCredentials = async (payload) => {
        const res = await adminFetchJson("/api/admin/accounts/validate-upstream", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        }, fetchHooks);
        if (res.kind === "unauthorized" || res.kind === "forbidden") {
            return { kind: "abort" };
        }
        if (!res.ok || typeof res.data.valid !== "boolean") {
            return {
                kind: "error",
                message: res.data.error || `Validation failed (HTTP ${res.status}).`,
            };
        }
        return { kind: "result", data: res.data };
    };
    const loadAccounts = async (forceRefresh = false, preserveStatus = false) => {
        if (destroyed)
            return false;
        const mySeq = ++requestSeq;
        if (!lastData)
            renderAccounts();
        try {
            const url = forceRefresh
                ? "/api/admin/accounts?refresh=1"
                : "/api/admin/accounts";
            const res = await adminFetchJson(url, {}, fetchHooks);
            if (res.kind === "unauthorized" || res.kind === "forbidden") {
                return false;
            }
            if (!res.ok) {
                throw new Error(`HTTP ${res.status}`);
            }
            if (destroyed || mySeq !== requestSeq)
                return false;
            const data = res.data;
            lastData = data;
            loadError = "";
            renderAccounts();
            onAccountsLoaded?.(data);
            return true;
        }
        catch (err) {
            if (destroyed || mySeq !== requestSeq)
                return false;
            const msg = `Unable to load accounts: ${errorMessage(err)}`;
            loadError = msg;
            renderAccounts();
            if (!preserveStatus || forceRefresh)
                setStatus(msg, "error");
            return false;
        }
    };
    // ---- Shared Modal Lifecycle ----
    const captureFocus = (trigger) => {
        const el = trigger ?? document.activeElement;
        lastFocused = el;
        lastFocusedKey = el?.dataset?.["focusKey"] || "";
    };
    const setInvitePassVisible = (visible) => {
        setPasswordFieldVisibility(elInvUpPass, elInvTogglePassBtn, visible);
    };
    const resetOverlaySecrets = (overlay) => {
        if (overlay === elInvOverlay) {
            invSessionSeq += 1;
            invValidateSeq += 1;
            if (elInvUpPass)
                elInvUpPass.value = "";
            setInvitePassVisible(false);
            if (elInvCreatedUrl)
                elInvCreatedUrl.value = "";
        }
        else if (overlay === elResendOverlay) {
            if (elResendUrlInput)
                elResendUrlInput.value = "";
        }
        else if (overlay === elEditOverlay) {
            editSessionSeq += 1;
            editValidateSeq += 1;
            editAccountId = null;
            editRevealedUpPass = null;
            if (elEditUpPass)
                elEditUpPass.value = "";
            setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, false, {
                showLabel: "Reveal",
            });
        }
        else if (overlay === elDelOverlay) {
            delSessionSeq += 1;
            deleteAccountId = null;
        }
    };
    const closeOverlay = (overlay, restore = true) => {
        if (!overlay || overlay.hidden)
            return;
        overlay.hidden = true;
        resetOverlaySecrets(overlay);
        if (!restore)
            return;
        let target = lastFocused;
        if (lastFocusedKey && elAccountsSlot) {
            const refetched = elAccountsSlot.querySelector(`[data-focus-key="${lastFocusedKey.replace(/"/g, '\\"')}"]`);
            if (refetched)
                target = refetched;
        }
        restoreFocus(target, getFallbackFocusEl());
        lastFocused = null;
        lastFocusedKey = "";
    };
    const closeAllModals = () => {
        for (const ov of [
            elDelOverlay,
            elEditOverlay,
            elResendOverlay,
            elInvOverlay,
        ]) {
            closeOverlay(ov, false);
        }
    };
    // ---- Invite Modal ----
    const syncInviteUi = () => {
        if (elInvStepper) {
            const labels = [
                "1. Upstream",
                "2. Account",
                "3. Review",
                "4. Share Link",
            ];
            elInvStepper.innerHTML = labels
                .map((lbl, idx) => {
                const step = idx + 1;
                const cls = inviteStep === step
                    ? "is-active"
                    : inviteStep > step
                        ? "is-done"
                        : "";
                const currentAttr = inviteStep === step ? ' aria-current="step"' : "";
                return `<div class="admin-step ${cls}"${currentAttr}>${escapeHtml(lbl)}</div>`;
            })
                .join("");
        }
        for (let s = 1; s <= 4; s += 1) {
            const pane = byId(`admin-invite-step-${String(s)}`);
            if (pane)
                pane.hidden = inviteStep !== s;
        }
        if (elInvBackBtn)
            elInvBackBtn.hidden = inviteStep === 1 || inviteStep === 4;
        if (elInvCancelBtn)
            elInvCancelBtn.hidden = inviteStep === 4;
        if (elInvNextBtn) {
            elInvNextBtn.hidden = inviteStep >= 3;
            elInvNextBtn.disabled = inviteStep === 1 && !invValidation?.valid;
        }
        if (elInvSubmitBtn)
            elInvSubmitBtn.hidden = inviteStep !== 3;
        if (elInvDoneBtn)
            elInvDoneBtn.hidden = inviteStep !== 4;
    };
    const syncInviteSubmitLabel = () => {
        if (!elInvSubmitBtn)
            return;
        elInvSubmitBtn.textContent =
            elInvSendEmail?.checked !== false
                ? "Create & Send Invite"
                : "Create Account";
    };
    const openInviteModal = () => {
        if (!elInvOverlay || !lastData?.writable)
            return;
        captureFocus();
        closeAllModals();
        invSessionSeq += 1;
        invValidateSeq += 1;
        inviteStep = 1;
        invValidation = null;
        invSlugTouched = false;
        if (elInvUpUser)
            elInvUpUser.value = "";
        if (elInvUpPass)
            elInvUpPass.value = "";
        setInvitePassVisible(false);
        if (elInvEmail)
            elInvEmail.value = "";
        if (elInvSlug)
            elInvSlug.value = "";
        if (elInvCreatedUrl)
            elInvCreatedUrl.value = "";
        populateLineupSelect(elInvLineup, "Server Default");
        if (elInvLineup)
            elInvLineup.value = "";
        if (elInvLogoTheme)
            elInvLogoTheme.value = "";
        if (elInvPrefix)
            elInvPrefix.checked = true;
        if (elInvPrefixPreview) {
            elInvPrefixPreview.textContent = 'Displays as "202 - RDS"';
        }
        if (elInvAdmin)
            elInvAdmin.checked = false;
        const smtpConfigured = Boolean(lastData.email_configured);
        if (elInvSendEmail) {
            elInvSendEmail.checked = smtpConfigured;
            elInvSendEmail.disabled = !smtpConfigured;
        }
        if (elInvSendEmailHint) {
            elInvSendEmailHint.textContent = smtpConfigured
                ? "Emails the 48h one-time invite link. Uncheck for manual testing (link is still shown to copy)."
                : "SMTP email is not configured on this server — the one-time invite link will be shown to copy.";
        }
        syncInviteSubmitLabel();
        setBanner(elInvValResult, "", "");
        setBanner(elInvStep2Err, "", "");
        setBanner(elInvStep3Err, "", "");
        syncInviteUi();
        elInvOverlay.hidden = false;
        elInvUpUser?.focus();
    };
    const runInviteValidate = async () => {
        const username = elInvUpUser?.value.trim() || "";
        const password = elInvUpPass?.value || "";
        if (!username || !password) {
            invValidation = null;
            setBanner(elInvValResult, "Enter both upstream username and password before validating.", "warn");
            syncInviteUi();
            return;
        }
        const mySession = invSessionSeq;
        const mySeq = ++invValidateSeq;
        if (elInvValidateBtn) {
            elInvValidateBtn.disabled = true;
            elInvValidateBtn.textContent = "Checking…";
        }
        try {
            const outcome = await validateUpstreamCredentials({
                upstream_username: username,
                upstream_password: password,
            });
            if (destroyed ||
                mySession !== invSessionSeq ||
                mySeq !== invValidateSeq ||
                !isOverlayOpen(elInvOverlay) ||
                outcome.kind === "abort") {
                return;
            }
            if (outcome.kind === "error") {
                invValidation = null;
                setBanner(elInvValResult, outcome.message, "error");
                return;
            }
            invValidation = outcome.data;
            const tone = invValidation.valid
                ? invValidation.validity === "expiring_soon"
                    ? "warn"
                    : "ok"
                : "error";
            setBanner(elInvValResult, invValidation.message, tone);
        }
        catch (err) {
            if (destroyed ||
                mySession !== invSessionSeq ||
                mySeq !== invValidateSeq) {
                return;
            }
            invValidation = null;
            setBanner(elInvValResult, `Validation error: ${errorMessage(err)}`, "error");
        }
        finally {
            if (mySession === invSessionSeq && mySeq === invValidateSeq) {
                if (elInvValidateBtn) {
                    elInvValidateBtn.disabled = false;
                    elInvValidateBtn.textContent = "Validate";
                }
                syncInviteUi();
            }
        }
    };
    const renderInviteReview = () => {
        if (!elInvReviewSummary || !invValidation)
            return;
        const email = elInvEmail?.value.trim() || "";
        const slug = elInvSlug?.value.trim().toLowerCase() || "";
        const lineupVal = elInvLineup?.value || "";
        const lineupLabel = lastData?.available_lineups.find((lu) => lu.key === lineupVal)?.label ||
            "Server Default";
        const rawLogo = elInvLogoTheme?.value || "";
        const logoVal = rawLogo === "light"
            ? "Light BG"
            : rawLogo === "dark"
                ? "Dark BG"
                : "Server Default (Dark)";
        const prefixText = elInvPrefix?.checked
            ? 'On ("202 - RDS")'
            : 'Off ("RDS")';
        const roleText = elInvAdmin?.checked ? "Admin / Pipeline" : "Viewer";
        const sendEmailText = !lastData?.email_configured
            ? "SMTP not configured (copy link only)"
            : elInvSendEmail?.checked !== false
                ? "Send via SMTP"
                : "Skipped (copy link only)";
        elInvReviewSummary.innerHTML = `
      <div class="admin-review-grid">
        <span class="admin-meta-label">Email</span><span>${escapeHtml(email)}</span>
        <span class="admin-meta-label">Account Slug</span><code>${escapeHtml(slug)}</code>
        <span class="admin-meta-label">Upstream User</span><code>${escapeHtml(elInvUpUser?.value.trim() || "")}</code>
        <span class="admin-meta-label">Upstream Status</span><span>${validityBadgeHtml(formatUpstreamValidity({ upstream_validity: invValidation.validity, upstream_status: invValidation.status, upstream_exp_date: invValidation.exp_date, upstream_error: false }))}</span>
        <span class="admin-meta-label">Xtream Lineup</span><span>${escapeHtml(lineupLabel)}</span>
        <span class="admin-meta-label">Logo Icons</span><span>${escapeHtml(logoVal)}</span>
        <span class="admin-meta-label">Channel Prefix</span><span>${escapeHtml(prefixText)}</span>
        <span class="admin-meta-label">Role</span><span>${escapeHtml(roleText)}</span>
        <span class="admin-meta-label">Invite Email</span><span>${escapeHtml(sendEmailText)}</span>
      </div>
    `;
    };
    const submitInvite = async () => {
        if (!invValidation?.valid)
            return;
        const mySession = invSessionSeq;
        setBanner(elInvStep3Err, "", "");
        if (elInvSubmitBtn) {
            elInvSubmitBtn.disabled = true;
            elInvSubmitBtn.textContent = "Creating…";
        }
        try {
            const bodyPayload = {
                account_id: (elInvSlug?.value || "").trim().toLowerCase(),
                email: (elInvEmail?.value || "").trim(),
                upstream_username: (elInvUpUser?.value || "").trim(),
                upstream_password: elInvUpPass?.value || "",
                lineup_id: elInvLineup?.value || null,
                logo_theme: elInvLogoTheme?.value || null,
                prefix_channel_numbers: Boolean(elInvPrefix?.checked),
                pipeline: Boolean(elInvAdmin?.checked),
                send_email: elInvSendEmail ? Boolean(elInvSendEmail.checked) : true,
            };
            const res = await adminFetchJson("/api/admin/accounts", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(bodyPayload),
            }, fetchHooks);
            if (destroyed ||
                mySession !== invSessionSeq ||
                !isOverlayOpen(elInvOverlay) ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok || !res.data.account || !res.data.invite) {
                setBanner(elInvStep3Err, res.data.error || `Invite failed (HTTP ${res.status}).`, "error");
                return;
            }
            populateInviteDeliveryPane(elInvDeliveryBanner, elInvCreatedUrl, res.data.account.email, res.data.invite);
            if (elInvUpPass)
                elInvUpPass.value = "";
            setInvitePassVisible(false);
            inviteStep = 4;
            syncInviteUi();
            elInvCopyLinkBtn?.focus();
            await loadAccounts(false, true);
            setStatus(`Created account ${res.data.account.account_id} (${formatInviteTtlLabel(lastData?.invite_ttl_sec)} invite).`, "ok");
        }
        catch (err) {
            if (destroyed || mySession !== invSessionSeq)
                return;
            setBanner(elInvStep3Err, `Network error: ${errorMessage(err)}`, "error");
        }
        finally {
            if (mySession === invSessionSeq && elInvSubmitBtn) {
                elInvSubmitBtn.disabled = false;
                syncInviteSubmitLabel();
            }
        }
    };
    // ---- Resend Invite ----
    const handleResendInvite = async (accountId, btn) => {
        const mySeq = ++resendSeq;
        btn.disabled = true;
        const origLabel = btn.textContent || "Resend Invite";
        btn.textContent = "Sending…";
        try {
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(accountId)}/resend-invite`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: "{}",
            }, fetchHooks);
            if (destroyed ||
                mySeq !== resendSeq ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok || !res.data.account || !res.data.invite) {
                setStatus(res.data.error || `Resend failed (HTTP ${res.status}).`, "error");
                return;
            }
            if (getActiveModalOverlay()) {
                setStatus(`Invite rotated for ${res.data.account.account_id}.`, "ok");
                await loadAccounts(false, true);
                return;
            }
            captureFocus(btn);
            if (elResendTitle) {
                elResendTitle.textContent = `Invite Rotated — ${res.data.account.account_id} (${formatInviteTtlLabel(lastData?.invite_ttl_sec)} TTL)`;
            }
            populateInviteDeliveryPane(elResendDeliveryBanner, elResendUrlInput, res.data.account.email, res.data.invite);
            if (elResendOverlay) {
                elResendOverlay.hidden = false;
                elResendCopyBtn?.focus();
            }
            await loadAccounts(false, true);
        }
        catch (err) {
            if (!destroyed && mySeq === resendSeq) {
                setStatus(`Resend error: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            btn.disabled = false;
            btn.textContent = origLabel;
        }
    };
    // ---- Edit Modal (Dirty-Gated Inline Validate) ----
    const isEditUpstreamDirty = () => {
        const userChanged = (elEditUpUser?.value.trim() || "") !== editInitialUpUser;
        const rawPass = elEditUpPass?.value || "";
        const passChanged = rawPass.length > 0 &&
            !(editRevealedUpPass !== null && rawPass === editRevealedUpPass);
        return userChanged || passChanged;
    };
    const syncEditValidateState = () => {
        const dirty = isEditUpstreamDirty();
        if (elEditValidateBtn) {
            elEditValidateBtn.disabled = !dirty;
        }
        if (elEditValidateHint) {
            elEditValidateHint.innerHTML = dirty
                ? "Upstream field changed &mdash; click <strong>Validate</strong> to test candidate credentials (advisory; does not block Save)."
                : "<strong>Validate</strong> activates when you modify Upstream Username or Upstream Password (advisory; does not block Save).";
        }
    };
    const openEditModal = (accountId, trigger) => {
        const acct = findAccount(accountId);
        if (!acct || !elEditOverlay)
            return;
        captureFocus(trigger);
        closeAllModals();
        editSessionSeq += 1;
        editValidateSeq += 1;
        editAccountId = acct.account_id;
        editInitialUpUser = acct.upstream_username;
        editRevealedUpPass = null;
        if (elEditTitle) {
            elEditTitle.textContent = `Edit Account — ${acct.account_id}`;
        }
        if (elEditEmail)
            elEditEmail.value = acct.email;
        populateLineupSelect(elEditLineup, "Server Default");
        if (elEditLineup)
            elEditLineup.value = acct.xtream_lineup || "";
        if (elEditLogoTheme)
            elEditLogoTheme.value = acct.xtream_logo_theme || "";
        if (elEditPrefix) {
            elEditPrefix.checked = acct.effective_xtream_prefix_channel_numbers;
        }
        if (elEditAdmin) {
            elEditAdmin.checked = acct.is_admin;
            elEditAdmin.disabled = !acct.can_demote;
        }
        if (elEditAdminGuard)
            elEditAdminGuard.hidden = acct.can_demote;
        if (elEditCurrentValidity) {
            elEditCurrentValidity.innerHTML = validityBadgeHtml(formatUpstreamValidity(acct));
        }
        if (elEditUpUser)
            elEditUpUser.value = acct.upstream_username;
        if (elEditUpPass)
            elEditUpPass.value = "";
        setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, false, {
            showLabel: "Reveal",
        });
        if (elEditRevealUpBtn)
            elEditRevealUpBtn.disabled = false;
        if (elEditXtUser)
            elEditXtUser.textContent = acct.xtream_username;
        if (elEditSendResetBtn) {
            elEditSendResetBtn.hidden = acct.invite_pending;
        }
        setBanner(elEditValResult, "", "");
        setBanner(elEditResetResult, "", "");
        setBanner(elEditAuxResult, "", "");
        setBanner(elEditError, "", "");
        syncEditValidateState();
        syncEditXtreamRevealDom();
        elEditOverlay.hidden = false;
        elEditEmail?.focus();
    };
    const runEditValidate = async () => {
        if (!editAccountId || !isEditUpstreamDirty())
            return;
        const candidateUser = elEditUpUser?.value.trim() || "";
        const candidatePass = elEditUpPass?.value || "";
        if (!candidateUser) {
            setBanner(elEditValResult, "Upstream username cannot be empty.", "warn");
            return;
        }
        const targetId = editAccountId;
        const mySession = editSessionSeq;
        const mySeq = ++editValidateSeq;
        if (elEditValidateBtn) {
            elEditValidateBtn.disabled = true;
            elEditValidateBtn.textContent = "Checking…";
        }
        try {
            const outcome = await validateUpstreamCredentials({
                upstream_username: candidateUser,
                upstream_password: candidatePass,
                exclude_account_id: targetId,
            });
            if (destroyed ||
                editAccountId !== targetId ||
                mySession !== editSessionSeq ||
                mySeq !== editValidateSeq ||
                !isOverlayOpen(elEditOverlay) ||
                outcome.kind === "abort") {
                return;
            }
            if (outcome.kind === "error") {
                setBanner(elEditValResult, outcome.message, "error");
                return;
            }
            const tone = outcome.data.valid
                ? outcome.data.validity === "expiring_soon"
                    ? "warn"
                    : "ok"
                : "error";
            setBanner(elEditValResult, outcome.data.message || "Validated.", tone);
        }
        catch (err) {
            if (destroyed ||
                editAccountId !== targetId ||
                mySession !== editSessionSeq ||
                mySeq !== editValidateSeq) {
                return;
            }
            setBanner(elEditValResult, `Validation error: ${errorMessage(err)}`, "error");
        }
        finally {
            if (mySession === editSessionSeq && mySeq === editValidateSeq) {
                if (elEditValidateBtn)
                    elEditValidateBtn.textContent = "Validate";
                syncEditValidateState();
            }
        }
    };
    const handleEditRevealUpstream = async () => {
        if (!editAccountId || !elEditUpPass || !elEditRevealUpBtn)
            return;
        const rawPass = elEditUpPass.value;
        if (elEditUpPass.type === "password") {
            if (rawPass.length > 0 && rawPass !== editRevealedUpPass) {
                setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, true, {
                    showLabel: "Reveal",
                });
                return;
            }
            const targetId = editAccountId;
            const mySession = editSessionSeq;
            elEditRevealUpBtn.disabled = true;
            try {
                const val = await requestReveal(targetId, "upstream_password");
                if (!val ||
                    destroyed ||
                    editAccountId !== targetId ||
                    mySession !== editSessionSeq ||
                    !isOverlayOpen(elEditOverlay)) {
                    return;
                }
                editRevealedUpPass = val;
                elEditUpPass.value = val;
                setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, true, {
                    showLabel: "Reveal",
                });
                syncEditValidateState();
            }
            finally {
                if (mySession === editSessionSeq && elEditRevealUpBtn) {
                    elEditRevealUpBtn.disabled = false;
                }
            }
        }
        else if (editRevealedUpPass !== null &&
            elEditUpPass.value === editRevealedUpPass) {
            reveals.delete(`${editAccountId}:upstream_password`);
            maskEditUpPassIfUnedited();
            renderAccounts();
            ensureRevealTicker();
        }
        else {
            setPasswordFieldVisibility(elEditUpPass, elEditRevealUpBtn, false, {
                showLabel: "Reveal",
            });
        }
    };
    const handleEditRotateXtream = async () => {
        if (!editAccountId || !elEditRotateXtBtn)
            return;
        const targetId = editAccountId;
        const mySession = editSessionSeq;
        elEditRotateXtBtn.disabled = true;
        try {
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(targetId)}/rotate-xtream`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: "{}",
            }, fetchHooks);
            if (destroyed ||
                editAccountId !== targetId ||
                mySession !== editSessionSeq ||
                !isOverlayOpen(elEditOverlay) ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok || !res.data.account) {
                setBanner(elEditAuxResult, res.data.error || "Rotation failed.", "error");
                return;
            }
            reveals.delete(`${targetId}:xtream_password`);
            if (elEditXtUser)
                elEditXtUser.textContent = res.data.account.xtream_username;
            syncEditXtreamRevealDom();
            setBanner(elEditAuxResult, "Bellhop Xtream credentials rotated. Reveal to view the new password.", "ok");
            await loadAccounts(false, true);
        }
        catch (err) {
            if (!destroyed &&
                editAccountId === targetId &&
                mySession === editSessionSeq) {
                setBanner(elEditAuxResult, `Rotation error: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            if (mySession === editSessionSeq && elEditRotateXtBtn) {
                elEditRotateXtBtn.disabled = false;
            }
        }
    };
    const handleEditSendReset = async () => {
        if (!editAccountId || !elEditSendResetBtn)
            return;
        const targetId = editAccountId;
        const mySession = editSessionSeq;
        const resetBanner = elEditResetResult ?? elEditAuxResult;
        elEditSendResetBtn.disabled = true;
        try {
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(targetId)}/send-reset`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: "{}",
            }, fetchHooks);
            if (destroyed ||
                editAccountId !== targetId ||
                mySession !== editSessionSeq ||
                !isOverlayOpen(elEditOverlay) ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok) {
                setBanner(resetBanner, res.data.error || "Reset send failed.", "error");
                return;
            }
            const tone = res.data.email_status === "sent"
                ? "ok"
                : res.data.email_status === "not_configured"
                    ? "warn"
                    : "error";
            setBanner(resetBanner, res.data.message || "Done.", tone);
        }
        catch (err) {
            if (!destroyed &&
                editAccountId === targetId &&
                mySession === editSessionSeq) {
                setBanner(resetBanner, `Reset error: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            if (mySession === editSessionSeq && elEditSendResetBtn) {
                elEditSendResetBtn.disabled = false;
            }
        }
    };
    const submitEdit = async () => {
        if (!editAccountId)
            return;
        const targetId = editAccountId;
        const mySession = editSessionSeq;
        setBanner(elEditError, "", "");
        if (elEditSaveBtn) {
            elEditSaveBtn.disabled = true;
            elEditSaveBtn.textContent = "Saving…";
        }
        try {
            const payload = {
                email: (elEditEmail?.value || "").trim(),
                upstream_username: (elEditUpUser?.value || "").trim(),
                lineup_id: elEditLineup?.value || null,
                logo_theme: elEditLogoTheme?.value || null,
                prefix_channel_numbers: Boolean(elEditPrefix?.checked),
            };
            if (elEditAdmin && !elEditAdmin.disabled) {
                payload["pipeline"] = Boolean(elEditAdmin.checked);
            }
            const rawPass = elEditUpPass?.value || "";
            if (rawPass.length > 0 &&
                !(editRevealedUpPass !== null && rawPass === editRevealedUpPass)) {
                payload["upstream_password"] = rawPass;
            }
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(targetId)}`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            }, fetchHooks);
            if (destroyed ||
                editAccountId !== targetId ||
                mySession !== editSessionSeq ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok || !res.data.account) {
                setBanner(elEditError, res.data.error || `Save failed (HTTP ${res.status}).`, "error");
                return;
            }
            closeOverlay(elEditOverlay);
            await loadAccounts(false, true);
            setStatus(`Updated account ${res.data.account.account_id}.`, "ok");
        }
        catch (err) {
            if (!destroyed &&
                editAccountId === targetId &&
                mySession === editSessionSeq) {
                setBanner(elEditError, `Network error: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            if (elEditSaveBtn) {
                elEditSaveBtn.disabled = false;
                elEditSaveBtn.textContent = "Save Changes";
            }
        }
    };
    // ---- Delete Modal ----
    const openDeleteModal = (accountId, trigger) => {
        const acct = findAccount(accountId);
        if (!acct || !elDelOverlay || !acct.can_delete)
            return;
        captureFocus(trigger);
        closeAllModals();
        delSessionSeq += 1;
        deleteAccountId = acct.account_id;
        if (elDelMessage) {
            elDelMessage.textContent = `Permanently delete account "${acct.account_id}" (${acct.email}) from credentials.yaml and clear its activity record?`;
        }
        if (elDelStreamWarn) {
            elDelStreamWarn.hidden = acct.active_connections === 0;
        }
        setBanner(elDelError, "", "");
        elDelOverlay.hidden = false;
        elDelCancelBtn?.focus();
    };
    const confirmDelete = async () => {
        if (!deleteAccountId)
            return;
        const targetId = deleteAccountId;
        const mySession = delSessionSeq;
        setBanner(elDelError, "", "");
        if (elDelConfirmBtn) {
            elDelConfirmBtn.disabled = true;
            elDelConfirmBtn.textContent = "Deleting…";
        }
        try {
            const res = await adminFetchJson(`/api/admin/accounts/${encodeURIComponent(targetId)}`, {
                method: "DELETE",
                headers: { "Content-Type": "application/json" },
                body: "{}",
            }, fetchHooks);
            if (destroyed ||
                deleteAccountId !== targetId ||
                mySession !== delSessionSeq ||
                res.kind === "unauthorized" ||
                res.kind === "forbidden") {
                return;
            }
            if (!res.ok || !res.data.ok) {
                setBanner(elDelError, res.data.error || `Delete failed (HTTP ${res.status}).`, "error");
                return;
            }
            reveals.delete(`${targetId}:xtream_password`);
            reveals.delete(`${targetId}:upstream_password`);
            ensureRevealTicker();
            closeOverlay(elDelOverlay);
            await loadAccounts(false, true);
            setStatus(`Deleted account ${targetId}.`, "ok");
        }
        catch (err) {
            if (!destroyed &&
                deleteAccountId === targetId &&
                mySession === delSessionSeq) {
                setBanner(elDelError, `Network error: ${errorMessage(err)}`, "error");
            }
        }
        finally {
            if (elDelConfirmBtn) {
                elDelConfirmBtn.disabled = false;
                elDelConfirmBtn.textContent = "Delete Account";
            }
        }
    };
    // ---- Event Wiring ----
    const bind = (el, type, fn) => {
        el?.addEventListener(type, fn, listenerOpts);
    };
    bind(elAccountsSlot, "click", (evt) => {
        const e = evt;
        const target = e.target;
        const btn = target ? target.closest("button") : null;
        if (!btn || btn.disabled)
            return;
        if (btn.id === "admin-open-invite-card-btn") {
            openInviteModal();
            return;
        }
        const revAid = btn.dataset["revealAccount"];
        const revField = btn.dataset["revealField"];
        if (revAid &&
            (revField === "xtream_password" || revField === "upstream_password")) {
            void toggleReveal(revAid, revField);
            return;
        }
        const copyUserAid = btn.dataset["copyUsername"];
        const copyField = btn.dataset["copyField"];
        if (copyUserAid &&
            (copyField === "xtream_password" || copyField === "upstream_password")) {
            const acct = findAccount(copyUserAid);
            if (acct) {
                const isXtream = copyField === "xtream_password";
                const val = isXtream ? acct.xtream_username : acct.upstream_username;
                void copyAndFlash(btn, val, {
                    iconBtn: true,
                    statusMsg: `Copied ${isXtream ? "Xtream" : "Upstream"} username to clipboard.`,
                });
            }
            return;
        }
        const copySecretKey = btn.dataset["copySecret"];
        if (copySecretKey) {
            const entry = reveals.get(copySecretKey);
            if (entry && entry.expiresAtMs > Date.now()) {
                void copyAndFlash(btn, entry.value, {
                    iconBtn: true,
                    statusMsg: "Copied credential to clipboard.",
                });
            }
            return;
        }
        const resendAid = btn.dataset["resendInvite"];
        if (resendAid) {
            void handleResendInvite(resendAid, btn);
            return;
        }
        const editAid = btn.dataset["editAccount"];
        if (editAid) {
            openEditModal(editAid, btn);
            return;
        }
        const delAid = btn.dataset["deleteAccount"];
        if (delAid) {
            openDeleteModal(delAid, btn);
        }
    });
    // Invite listeners
    bind(elInvBackdrop, "click", () => closeOverlay(elInvOverlay));
    bind(elInvCloseBtn, "click", () => closeOverlay(elInvOverlay));
    bind(elInvCancelBtn, "click", () => closeOverlay(elInvOverlay));
    bind(elInvDoneBtn, "click", () => closeOverlay(elInvOverlay));
    bind(elInvTogglePassBtn, "click", () => {
        setInvitePassVisible(elInvUpPass?.type === "password");
    });
    bind(elInvSendEmail, "change", () => {
        syncInviteSubmitLabel();
        if (inviteStep === 3)
            renderInviteReview();
    });
    bind(elInvValidateBtn, "click", () => void runInviteValidate());
    const invalidateInvite = () => {
        invValidateSeq += 1;
        invValidation = null;
        setBanner(elInvValResult, "", "");
        if (elInvValidateBtn) {
            elInvValidateBtn.disabled = false;
            elInvValidateBtn.textContent = "Validate";
        }
        syncInviteUi();
    };
    bind(elInvUpUser, "input", invalidateInvite);
    bind(elInvUpPass, "input", invalidateInvite);
    bind(elInvEmail, "input", () => {
        setBanner(elInvStep2Err, "", "");
        if (!invSlugTouched && elInvSlug && elInvEmail) {
            const rawLocal = (elInvEmail.value.split("@")[0] || "").toLowerCase();
            elInvSlug.value = rawLocal
                .replace(/[^a-z0-9_-]+/g, "_")
                .replace(/^[_-]+|[_-]+$/g, "")
                .slice(0, 64);
        }
    });
    bind(elInvSlug, "input", () => {
        invSlugTouched = true;
        setBanner(elInvStep2Err, "", "");
    });
    bind(elInvPrefix, "change", () => {
        if (elInvPrefixPreview && elInvPrefix) {
            elInvPrefixPreview.textContent = elInvPrefix.checked
                ? 'Displays as "202 - RDS"'
                : 'Displays as "RDS"';
        }
    });
    bind(elInvBackBtn, "click", () => {
        if (inviteStep > 1 && inviteStep < 4) {
            setBanner(elInvStep3Err, "", "");
            inviteStep -= 1;
            syncInviteUi();
            if (inviteStep === 1)
                elInvUpUser?.focus();
            else if (inviteStep === 2)
                elInvEmail?.focus();
        }
    });
    bind(elInvNextBtn, "click", () => {
        if (inviteStep === 1) {
            if (!invValidation?.valid)
                return;
            inviteStep = 2;
            syncInviteUi();
            elInvEmail?.focus();
        }
        else if (inviteStep === 2) {
            const email = (elInvEmail?.value || "").trim().toLowerCase();
            const slug = (elInvSlug?.value || "").trim().toLowerCase();
            if (!EMAIL_RE.test(email)) {
                setBanner(elInvStep2Err, "Enter a valid email address.", "error");
                return;
            }
            if (!SLUG_RE.test(slug)) {
                setBanner(elInvStep2Err, "Account slug must start with a letter/digit and contain only lowercase letters, digits, '_', or '-'.", "error");
                return;
            }
            if (slug === "validate-upstream") {
                setBanner(elInvStep2Err, 'Account slug "validate-upstream" is reserved.', "error");
                return;
            }
            if (lastData?.accounts.some((a) => a.account_id.toLowerCase() === slug)) {
                setBanner(elInvStep2Err, `Account slug "${slug}" already exists.`, "error");
                return;
            }
            if (lastData?.accounts.some((a) => a.email.toLowerCase() === email)) {
                setBanner(elInvStep2Err, `Email "${email}" is already in use.`, "error");
                return;
            }
            setBanner(elInvStep2Err, "", "");
            renderInviteReview();
            inviteStep = 3;
            syncInviteUi();
            elInvSubmitBtn?.focus();
        }
    });
    bind(elInvSubmitBtn, "click", () => void submitInvite());
    bind(elInvCopyLinkBtn, "click", () => {
        if (!elInvCreatedUrl?.value)
            return;
        void copyAndFlash(elInvCopyLinkBtn, elInvCreatedUrl.value, {
            fallbackInput: elInvCreatedUrl,
            tempLabel: "Copied!",
            statusMsg: "Copied invite link to clipboard.",
        });
    });
    // Resend listeners
    bind(elResendBackdrop, "click", () => closeOverlay(elResendOverlay));
    bind(elResendCloseBtn, "click", () => closeOverlay(elResendOverlay));
    bind(elResendDoneBtn, "click", () => closeOverlay(elResendOverlay));
    bind(elResendCopyBtn, "click", () => {
        if (!elResendUrlInput?.value)
            return;
        void copyAndFlash(elResendCopyBtn, elResendUrlInput.value, {
            fallbackInput: elResendUrlInput,
            tempLabel: "Copied!",
            statusMsg: "Copied invite link to clipboard.",
        });
    });
    // Edit listeners
    bind(elEditBackdrop, "click", () => closeOverlay(elEditOverlay));
    bind(elEditCloseBtn, "click", () => closeOverlay(elEditOverlay));
    bind(elEditCancelBtn, "click", () => closeOverlay(elEditOverlay));
    const onEditUpInput = () => {
        editValidateSeq += 1;
        setBanner(elEditValResult, "", "");
        if (elEditValidateBtn)
            elEditValidateBtn.textContent = "Validate";
        syncEditValidateState();
    };
    bind(elEditUpUser, "input", onEditUpInput);
    bind(elEditUpPass, "input", onEditUpInput);
    bind(elEditValidateBtn, "click", () => void runEditValidate());
    bind(elEditRevealUpBtn, "click", () => void handleEditRevealUpstream());
    bind(elEditRevealXtBtn, "click", () => {
        if (!editAccountId)
            return;
        void toggleReveal(editAccountId, "xtream_password");
    });
    bind(elEditCopyXtUserBtn, "click", () => {
        void copyAndFlash(elEditCopyXtUserBtn, elEditXtUser?.textContent || "");
    });
    bind(elEditCopyXtPassBtn, "click", () => {
        if (!editAccountId)
            return;
        const rev = reveals.get(`${editAccountId}:xtream_password`);
        if (!rev || rev.expiresAtMs <= Date.now())
            return;
        void copyAndFlash(elEditCopyXtPassBtn, rev.value);
    });
    bind(elEditRotateXtBtn, "click", () => void handleEditRotateXtream());
    bind(elEditSendResetBtn, "click", () => void handleEditSendReset());
    bind(elEditSaveBtn, "click", () => void submitEdit());
    // Delete listeners
    bind(elDelBackdrop, "click", () => closeOverlay(elDelOverlay));
    bind(elDelCloseBtn, "click", () => closeOverlay(elDelOverlay));
    bind(elDelCancelBtn, "click", () => closeOverlay(elDelOverlay));
    bind(elDelConfirmBtn, "click", () => void confirmDelete());
    const getActiveModalOverlay = () => {
        for (const overlay of [
            elDelOverlay,
            elEditOverlay,
            elResendOverlay,
            elInvOverlay,
        ]) {
            if (isOverlayOpen(overlay))
                return overlay;
        }
        return null;
    };
    const closeTopModal = () => {
        const active = getActiveModalOverlay();
        if (!active)
            return false;
        closeOverlay(active);
        return true;
    };
    const hasActiveReveals = () => {
        const now = Date.now();
        for (const entry of reveals.values()) {
            if (entry.expiresAtMs > now)
                return true;
        }
        return false;
    };
    const destroy = () => {
        destroyed = true;
        requestSeq += 1;
        invSessionSeq += 1;
        invValidateSeq += 1;
        editSessionSeq += 1;
        editValidateSeq += 1;
        delSessionSeq += 1;
        resendSeq += 1;
        if (revealTickId !== null) {
            clearInterval(revealTickId);
            revealTickId = null;
        }
        clipboard.clearTimers();
        reveals.clear();
        closeAllModals();
        listenerAbort?.abort();
    };
    return {
        loadAccounts,
        openInviteModal,
        closeTopModal,
        getActiveModalOverlay,
        hasActiveReveals,
        destroy,
    };
};
