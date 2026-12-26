"use strict";
/**
 * Bellhop authentication pages controller (`/login`, `/reset-password`, &
 * `/accept-invite`).
 *
 * Binds the theme toggle button to `window.BellhopSettings`, handles email +
 * password login, optional Forgot Password initiation, and token-based
 * password reset submission without inline scripts so a strict
 * `script-src 'self' blob:` Content-Security-Policy is enforced.
 */
(() => {
    "use strict";
    const SIGN_IN_SUBTITLE = "Sign in to access your live TV guide & player";
    const FORGOT_SUBTITLE = "Enter your email for a password reset link";
    const MAX_PASSWORD_CHARS = 256;
    const MAX_PASSWORD_BYTES = 1024;
    const themeBtn = document.getElementById("theme-toggle-btn");
    if (window.BellhopSettings && themeBtn) {
        window.BellhopSettings.bindThemeToggle(themeBtn);
    }
    const errEl = document.getElementById("login-error");
    const noticeEl = document.getElementById("login-notice");
    const subtitleEl = document.getElementById("login-subtitle");
    const clearAlerts = () => {
        if (errEl)
            errEl.hidden = true;
        if (noticeEl)
            noticeEl.hidden = true;
    };
    const showError = (msg) => {
        if (noticeEl)
            noticeEl.hidden = true;
        if (errEl) {
            errEl.textContent = msg;
            errEl.hidden = false;
        }
    };
    const showNotice = (msg) => {
        if (errEl)
            errEl.hidden = true;
        if (noticeEl) {
            noticeEl.textContent = msg;
            noticeEl.hidden = false;
        }
    };
    const utf8ByteLength = (value) => {
        if (typeof TextEncoder === "function") {
            return new TextEncoder().encode(value).length;
        }
        let bytes = 0;
        for (let i = 0; i < value.length; i += 1) {
            const code = value.charCodeAt(i);
            if (code < 0x80)
                bytes += 1;
            else if (code < 0x800)
                bytes += 2;
            else if (code >= 0xd800 && code <= 0xdbff) {
                bytes += 4;
                i += 1;
            }
            else
                bytes += 3;
        }
        return bytes;
    };
    const setPasswordVisibility = (input, toggleBtn, visible) => {
        if (input)
            input.type = visible ? "text" : "password";
        if (!toggleBtn)
            return;
        const action = visible ? "Hide" : "Show";
        toggleBtn.textContent = action;
        toggleBtn.setAttribute("aria-pressed", visible ? "true" : "false");
        const label = toggleBtn.dataset?.["toggleLabel"];
        if (label) {
            toggleBtn.setAttribute("aria-label", `${action} ${label}`);
        }
    };
    if (typeof document.querySelectorAll === "function") {
        for (const toggleBtn of document.querySelectorAll("[data-toggle-password]")) {
            toggleBtn.addEventListener("click", () => {
                const targetId = toggleBtn.dataset["togglePassword"] || "";
                if (!targetId)
                    return;
                const input = document.getElementById(targetId);
                if (!input)
                    return;
                setPasswordVisibility(input, toggleBtn, input.type === "password");
            });
        }
    }
    const form = document.getElementById("login-form");
    const btn = document.getElementById("login-submit");
    const emailInput = document.getElementById("email");
    const passInput = document.getElementById("password");
    if (form && errEl && btn && emailInput && passInput) {
        const nextInput = form.querySelector('input[name="next"]');
        const rawNext = nextInput?.value || "/";
        const nextUrl = /^\/(?!\/)/.test(rawNext) ? rawNext : "/";
        const forgotLink = document.getElementById("forgot-password-link");
        const forgotForm = document.getElementById("forgot-password-form");
        const forgotEmail = document.getElementById("forgot-email");
        const forgotBtn = document.getElementById("forgot-submit");
        const backLink = document.getElementById("back-to-login-link");
        const showLoginMode = (preserveNotice) => {
            if (!preserveNotice)
                clearAlerts();
            else if (errEl)
                errEl.hidden = true;
            form.hidden = false;
            if (forgotForm)
                forgotForm.hidden = true;
            if (subtitleEl)
                subtitleEl.textContent = SIGN_IN_SUBTITLE;
        };
        if (forgotLink && forgotForm && forgotEmail && forgotBtn && backLink) {
            forgotLink.addEventListener("click", () => {
                clearAlerts();
                setPasswordVisibility(passInput, form.querySelector('[data-toggle-password="password"]'), false);
                if (!forgotEmail.value.trim() && emailInput.value.trim()) {
                    forgotEmail.value = emailInput.value.trim();
                }
                form.hidden = true;
                forgotForm.hidden = false;
                if (subtitleEl)
                    subtitleEl.textContent = FORGOT_SUBTITLE;
                forgotEmail.focus();
            });
            backLink.addEventListener("click", () => {
                showLoginMode(false);
                emailInput.focus();
            });
            forgotForm.addEventListener("submit", async (e) => {
                e.preventDefault();
                clearAlerts();
                forgotBtn.disabled = true;
                forgotBtn.textContent = "Sending…";
                try {
                    const resp = await fetch("/api/auth/forgot-password", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            email: forgotEmail.value.trim(),
                        }),
                    });
                    const data = (await resp.json().catch(() => ({})));
                    if (!resp.ok) {
                        showError(data.error || "Unable to send reset link. Please try again.");
                        return;
                    }
                    showLoginMode(true);
                    showNotice(data.message ||
                        "If an account with that email exists, we've sent a password reset link.");
                }
                catch {
                    showError("Unable to reach server. Please try again.");
                }
                finally {
                    forgotBtn.disabled = false;
                    forgotBtn.textContent = "Send Reset Link";
                }
            });
        }
        form.addEventListener("submit", async (e) => {
            e.preventDefault();
            clearAlerts();
            btn.disabled = true;
            btn.textContent = "Signing in…";
            try {
                const resp = await fetch("/api/auth/login", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        email: emailInput.value,
                        password: passInput.value,
                    }),
                });
                const data = (await resp
                    .json()
                    .catch(() => ({})));
                if (!resp.ok) {
                    showError(data.error || "Invalid email or password.");
                    btn.disabled = false;
                    btn.textContent = "Sign In";
                    return;
                }
                const candidateNext = !nextUrl.includes("#") && window.location.hash
                    ? `${nextUrl}${window.location.hash}`
                    : nextUrl;
                const finalNext = /^\/(?!\/)/.test(candidateNext) ? candidateNext : "/";
                window.location.replace(finalNext);
            }
            catch {
                showError("Unable to reach server. Please try again.");
                btn.disabled = false;
                btn.textContent = "Sign In";
            }
        });
    }
    // Strip any emailed reset token from browser history/Referer immediately.
    if (typeof window.history?.replaceState === "function" &&
        typeof window.location?.search === "string" &&
        window.location.search.includes("token=")) {
        const pathname = window.location.pathname || "/reset-password";
        if (typeof URLSearchParams === "function") {
            const params = new URLSearchParams(window.location.search);
            params.delete("token");
            const queryStr = params.toString();
            const nextHref = `${pathname}${queryStr ? `?${queryStr}` : ""}${window.location.hash || ""}`;
            window.history.replaceState(null, "", nextHref);
        }
        else {
            window.history.replaceState(null, "", `${pathname}${window.location.hash || ""}`);
        }
    }
    const bindTokenPasswordForm = (opts) => {
        const targetForm = document.getElementById(opts.formId);
        const tokenInput = document.getElementById(opts.tokenId);
        const newInput = document.getElementById(opts.newId);
        const confirmInput = document.getElementById(opts.confirmId);
        const submitBtn = document.getElementById(opts.submitId);
        if (!targetForm ||
            !errEl ||
            !tokenInput ||
            !newInput ||
            !confirmInput ||
            !submitBtn) {
            return;
        }
        targetForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            clearAlerts();
            const token = tokenInput.value;
            const newPassword = newInput.value;
            const confirmPassword = confirmInput.value;
            if (!token) {
                showError(opts.invalidMsg);
                return;
            }
            if (newPassword.trim().length < 8) {
                showError("New password must contain at least 8 non-space characters.");
                return;
            }
            if (newPassword.length > MAX_PASSWORD_CHARS ||
                utf8ByteLength(newPassword) > MAX_PASSWORD_BYTES) {
                showError(`New password must not exceed ${MAX_PASSWORD_CHARS} characters.`);
                return;
            }
            if (newPassword !== confirmPassword) {
                showError("New password and confirmation do not match.");
                return;
            }
            submitBtn.disabled = true;
            submitBtn.textContent = opts.busyLabel;
            try {
                const resp = await fetch(opts.endpoint, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        token,
                        new_password: newPassword,
                    }),
                });
                const data = (await resp.json().catch(() => ({})));
                if (!resp.ok) {
                    showError(data.error || opts.errorFallback);
                    submitBtn.disabled = false;
                    submitBtn.textContent = opts.idleLabel;
                    return;
                }
                window.location.replace("/");
            }
            catch {
                showError("Unable to reach server. Please try again.");
                submitBtn.disabled = false;
                submitBtn.textContent = opts.idleLabel;
            }
        });
    };
    bindTokenPasswordForm({
        formId: "reset-password-form",
        tokenId: "reset-token",
        newId: "reset-new-password",
        confirmId: "reset-confirm-password",
        submitId: "reset-submit",
        endpoint: "/api/auth/reset-password",
        busyLabel: "Resetting…",
        idleLabel: "Reset Password",
        invalidMsg: "This password reset link is invalid or has expired.",
        errorFallback: "Unable to reset password. Please try again.",
    });
    bindTokenPasswordForm({
        formId: "accept-invite-form",
        tokenId: "invite-token",
        newId: "invite-new-password",
        confirmId: "invite-confirm-password",
        submitId: "invite-submit",
        endpoint: "/api/auth/accept-invite",
        busyLabel: "Creating Account…",
        idleLabel: "Create Password & Sign In",
        invalidMsg: "This invite link is invalid or has expired.",
        errorFallback: "Unable to accept invite. Please try again.",
    });
})();
