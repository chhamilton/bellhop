/**
 * Unit tests for Bellhop's Account & Player Setup drawer (`settings.js`).
 */
import assert from "node:assert/strict";
import test from "node:test";

import { FakeDocument } from "./_dom_stub.mjs";
import {
  SETTINGS_REFRESH_INTERVAL_MS,
  SETTINGS_RELEASING_REFRESH_INTERVAL_MS,
  createSettingsController,
  formatSubscriptionExpiry,
} from "../../src/bellhop/web/static/settings.js";

test("createSettingsController manages tabs, stream creds, and 3-box password change flow", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsBtn = doc.createElement("button");
  elSettingsBtn.id = "settings-btn";
  elSettingsBtn.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.id = "settings-overlay";
  elSettingsOverlay.hidden = true;
  const elSettingsBackdrop = doc.createElement("div");
  elSettingsBackdrop.id = "settings-backdrop";
  const elSettingsCloseBtn = doc.createElement("button");
  elSettingsCloseBtn.id = "close-settings-btn";
  const elSettingsEmailBadge = doc.createElement("span");
  elSettingsEmailBadge.id = "settings-email-badge";
  const elSettingsTabs = doc.createElement("div");
  elSettingsTabs.id = "settings-tabs";
  elSettingsTabs.setAttribute("role", "tablist");
  elSettingsTabs.innerHTML = `
    <button
      id="settings-tab-stream"
      class="settings-tab active"
      type="button"
      role="tab"
      aria-selected="true"
      aria-controls="settings-pane-stream"
      data-settings-tab="stream"
    >Stream &amp; Player Setup</button>
    <button
      id="settings-tab-password"
      class="settings-tab"
      type="button"
      role="tab"
      aria-selected="false"
      aria-controls="settings-pane-password"
      tabindex="-1"
      data-settings-tab="password"
    >Change Password</button>
  `;
  const elSettingsBody = doc.createElement("div");
  elSettingsBody.id = "settings-body";
  const elSettingsStatus = doc.createElement("div");
  elSettingsStatus.id = "settings-status";
  const elSettingsReloadBtn = doc.createElement("button");
  elSettingsReloadBtn.id = "settings-reload-btn";

  for (const el of [
    elPlayerOverlay,
    elSettingsBtn,
    elSettingsOverlay,
  ]) {
    doc.body.appendChild(el);
  }
  elSettingsOverlay.appendChild(elSettingsBackdrop);
  elSettingsOverlay.appendChild(elSettingsCloseBtn);
  elSettingsOverlay.appendChild(elSettingsEmailBadge);
  elSettingsOverlay.appendChild(elSettingsTabs);
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);

  const accountSample = {
    account_id: "alice",
    email: "alice@example.com",
    xtream_username: "ab12cd34",
    xtream_password: "ef56gh78",
    player_urls: {
      xtream_server_url: "http://127.0.0.1:8080",
      m3u_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=ts",
      m3u_hls_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=hls",
      xmltv_url: "http://127.0.0.1:8080/xmltv.php?username=ab12cd34&password=ef56gh78",
    },
  };

  let confirmAnswer = true;
  let loginRedirects = 0;
  let copiedTexts = [];
  let postedRegen = 0;
  let postedPasswordBodies = [];
  let nextPasswordStatus = 200;
  let nextPasswordBody = { ok: true, email: "alice@example.com" };

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origNav = globalThis.navigator;
  const origFetch = globalThis.fetch;
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    confirm() {
      return confirmAnswer;
    },
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      clipboard: {
        async writeText(text) {
          copiedTexts.push(text);
        },
      },
    },
  });
  const accountGetUrls = [];
  globalThis.fetch = async (url, init = {}) => {
    const method = init.method || "GET";
    if (
      (url === "/api/account" || url === "/api/account?include_subscription=0") &&
      method === "GET"
    ) {
      accountGetUrls.push(String(url));
      return { ok: true, status: 200, json: async () => accountSample };
    }
    if (
      url === "/api/account/stream-credentials/regenerate" &&
      method === "POST"
    ) {
      postedRegen += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ...accountSample,
          xtream_username: "zz99yy88",
          xtream_password: "ww77vv66",
          player_urls: {
            ...accountSample.player_urls,
            m3u_url: "http://127.0.0.1:8080/get.php?username=zz99yy88&password=ww77vv66&type=m3u_plus&output=ts",
          },
        }),
      };
    }
    if (url === "/api/account/password" && method === "POST") {
      postedPasswordBodies.push(JSON.parse(init.body));
      return {
        ok: nextPasswordStatus >= 200 && nextPasswordStatus < 300,
        status: nextPasswordStatus,
        json: async () => nextPasswordBody,
      };
    }
    throw new Error(`Unexpected fetch: ${method} ${url}`);
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn,
      elSettingsOverlay,
      elSettingsBackdrop,
      elSettingsCloseBtn,
      elSettingsEmailBadge,
      elSettingsTabs,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {
        loginRedirects += 1;
      },
      confirmRegenerate: () => confirmAnswer,
    });

    await ctrl.checkSettingsAvailability();
    assert.deepEqual(accountGetUrls, ["/api/account?include_subscription=0"]);
    assert.equal(elSettingsBtn.hidden, false);
    assert.equal(elSettingsEmailBadge.textContent, "alice@example.com");

    await ctrl.openSettingsDrawer();
    assert.equal(elSettingsOverlay.hidden, false);

    const tabStream = doc.getElementById("settings-tab-stream");
    const tabPassword = doc.getElementById("settings-tab-password");
    let streamPane = doc.getElementById("settings-pane-stream");
    let pwdPane = doc.getElementById("settings-pane-password");

    // Stream tab active initially; Password tabpane & reload button states match.
    assert.equal(tabStream.classList.contains("active"), true);
    assert.equal(tabStream.getAttribute("aria-selected"), "true");
    assert.equal(tabPassword.getAttribute("aria-selected"), "false");
    assert.equal(tabPassword.getAttribute("tabindex"), "-1");
    assert.equal(streamPane.hidden, false);
    assert.equal(pwdPane.hidden, true);
    assert.equal(elSettingsReloadBtn.hidden, false);

    // Readonly Xtream credential inputs opt out of password manager autofill.
    assert.equal(doc.getElementById("acct-xt-user").getAttribute("autocomplete"), "off");
    assert.equal(doc.getElementById("acct-xt-pass").getAttribute("autocomplete"), "off");

    // Password form isolates autofill username and renders 3 vertical password inputs.
    const pwdUsername = doc.getElementById("pwd-username");
    assert.equal(pwdUsername.value, "alice@example.com");
    assert.equal(pwdUsername.getAttribute("autocomplete"), "username");
    assert.equal(pwdUsername.getAttribute("tabindex"), "-1");

    const flush = () => new Promise((r) => setTimeout(r, 0));

    // Show / Hide Xtream password toggle
    const toggleBtn = doc.getElementById("toggle-xt-pass-btn");
    assert.equal(toggleBtn.getAttribute("aria-pressed"), "false");
    assert.equal(toggleBtn.getAttribute("aria-label"), "Show Xtream Password");
    await elSettingsBody.dispatch("click", { target: toggleBtn });
    assert.equal(doc.getElementById("acct-xt-pass").type, "text");
    assert.equal(toggleBtn.textContent, "Hide");
    assert.equal(toggleBtn.getAttribute("aria-pressed"), "true");
    assert.equal(toggleBtn.getAttribute("aria-label"), "Hide Xtream Password");
    await elSettingsBody.dispatch("click", { target: toggleBtn });
    assert.equal(doc.getElementById("acct-xt-pass").type, "password");
    assert.equal(toggleBtn.textContent, "Show");
    assert.equal(toggleBtn.getAttribute("aria-pressed"), "false");
    assert.equal(toggleBtn.getAttribute("aria-label"), "Show Xtream Password");

    // Copy button uses clipboard API cleanly
    const copyBtn = elSettingsBody.querySelector('[data-copy-target="player-m3u-ts"]');
    await elSettingsBody.dispatch("click", { target: copyBtn });
    await flush();
    assert.deepEqual(copiedTexts, [accountSample.player_urls.m3u_url]);
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    // Copy password input without clipboard API falls back to select() safely
    const origClip = globalThis.navigator.clipboard;
    globalThis.navigator.clipboard = undefined;
    const copyPassBtn = elSettingsBody.querySelector('[data-copy-target="acct-xt-pass"]');
    await elSettingsBody.dispatch("click", { target: copyPassBtn });
    await flush();
    assert.equal(doc.getElementById("acct-xt-pass").selected, true);
    assert.equal(doc.getElementById("acct-xt-pass").type, "password");
    globalThis.navigator.clipboard = origClip;

    // Cancelled regeneration does not hit POST
    confirmAnswer = false;
    await elSettingsBody.dispatch("click", {
      target: doc.getElementById("regen-stream-creds-btn"),
    });
    await flush();
    assert.equal(postedRegen, 0);

    // Confirmed regeneration calls POST and re-renders new credentials
    confirmAnswer = true;
    await elSettingsBody.dispatch("click", {
      target: doc.getElementById("regen-stream-creds-btn"),
    });
    await flush();
    assert.equal(postedRegen, 1);
    assert.equal(doc.getElementById("acct-xt-user").value, "zz99yy88");
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    // Click Password tab: clears transient status, toggles panes & hides Refresh btn.
    await elSettingsTabs.dispatch("click", { target: tabPassword });
    streamPane = doc.getElementById("settings-pane-stream");
    pwdPane = doc.getElementById("settings-pane-password");
    assert.equal(tabPassword.classList.contains("active"), true);
    assert.equal(tabPassword.getAttribute("aria-selected"), "true");
    assert.equal(tabPassword.getAttribute("tabindex"), "0");
    assert.equal(tabStream.getAttribute("aria-selected"), "false");
    assert.equal(tabStream.getAttribute("tabindex"), "-1");
    assert.equal(streamPane.hidden, true);
    assert.equal(pwdPane.hidden, false);
    assert.equal(elSettingsReloadBtn.hidden, true);
    assert.equal(elSettingsStatus.textContent, "");

    // ArrowLeft/Home/End/ArrowRight keyboard tab navigation + unrelated key no-op
    await elSettingsTabs.dispatch("keydown", { key: "Enter" });
    assert.equal(tabPassword.classList.contains("active"), true);
    await elSettingsTabs.dispatch("keydown", { key: "ArrowLeft" });
    assert.equal(tabStream.classList.contains("active"), true);
    assert.equal(doc.activeElement, tabStream);
    await elSettingsTabs.dispatch("keydown", { key: "End" });
    assert.equal(tabPassword.classList.contains("active"), true);
    assert.equal(doc.activeElement, tabPassword);
    await elSettingsTabs.dispatch("keydown", { key: "Home" });
    assert.equal(tabStream.classList.contains("active"), true);
    await elSettingsTabs.dispatch("keydown", { key: "ArrowRight" });
    assert.equal(tabPassword.classList.contains("active"), true);

    // Client-side password validation: empty, short, >256 chars, mismatch, unchanged
    const pwdForm = doc.getElementById("password-change-form");
    const pwdCurrent = doc.getElementById("pwd-current");
    const pwdNew = doc.getElementById("pwd-new");
    const pwdConfirm = doc.getElementById("pwd-confirm");

    // Show / Hide buttons toggle each Change Password field independently.
    const pwdCurToggle = elSettingsBody.querySelector('[data-toggle-password="pwd-current"]');
    const pwdNewToggle = elSettingsBody.querySelector('[data-toggle-password="pwd-new"]');
    const pwdConfToggle = elSettingsBody.querySelector('[data-toggle-password="pwd-confirm"]');
    assert.ok(pwdCurToggle && pwdNewToggle && pwdConfToggle);
    await elSettingsBody.dispatch("click", { target: pwdCurToggle });
    assert.equal(pwdCurrent.type, "text");
    assert.equal(pwdCurToggle.textContent, "Hide");
    assert.equal(pwdCurToggle.getAttribute("aria-pressed"), "true");
    assert.equal(pwdCurToggle.getAttribute("aria-label"), "Hide Current Password");
    assert.equal(pwdNew.type, "password");
    await elSettingsBody.dispatch("click", { target: pwdNewToggle });
    assert.equal(pwdNew.type, "text");
    assert.equal(pwdNewToggle.textContent, "Hide");
    await elSettingsBody.dispatch("click", { target: pwdConfToggle });
    assert.equal(pwdConfirm.type, "text");
    assert.equal(pwdConfToggle.textContent, "Hide");
    await elSettingsBody.dispatch("click", { target: pwdCurToggle });
    assert.equal(pwdCurrent.type, "password");
    assert.equal(pwdCurToggle.textContent, "Show");
    assert.equal(pwdCurToggle.getAttribute("aria-pressed"), "false");

    pwdCurrent.value = "";
    pwdNew.value = "";
    pwdConfirm.value = "";
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 0);
    assert.equal(elSettingsStatus.className, "settings-status is-error");

    pwdCurrent.value = "oldpassword1";
    pwdNew.value = "short";
    pwdConfirm.value = "short";
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 0);
    assert.equal(elSettingsStatus.className, "settings-status is-error");

    pwdNew.value = "a".repeat(257);
    pwdConfirm.value = "a".repeat(257);
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 0);
    assert.match(elSettingsStatus.textContent, /256/);

    pwdNew.value = "newpassword1";
    pwdConfirm.value = "mismatch123";
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 0);
    assert.equal(elSettingsStatus.className, "settings-status is-error");

    pwdNew.value = "oldpassword1";
    pwdConfirm.value = "oldpassword1";
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 0);
    assert.match(elSettingsStatus.textContent, /different/);

    // Valid 3-box password update submits POST and clears inputs
    pwdNew.value = "newpassword1";
    pwdConfirm.value = "newpassword1";
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(postedPasswordBodies.length, 1);
    assert.deepEqual(postedPasswordBodies[0], {
      current_password: "oldpassword1",
      new_password: "newpassword1",
    });
    assert.equal(pwdCurrent.value, "");
    assert.equal(pwdNew.value, "");
    assert.equal(pwdConfirm.value, "");
    // Submitting valid password resets Show/Hide toggles back to masked.
    assert.equal(pwdNew.type, "password");
    assert.equal(pwdNewToggle.textContent, "Show");
    assert.equal(pwdConfirm.type, "password");
    assert.equal(pwdConfToggle.textContent, "Show");
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    // Closing the drawer also re-masks any revealed Change Password inputs.
    await elSettingsBody.dispatch("click", { target: pwdNewToggle });
    assert.equal(pwdNew.type, "text");
    ctrl.closeSettingsDrawer();
    assert.equal(pwdNew.type, "password");
    assert.equal(pwdNewToggle.textContent, "Show");
    assert.equal(pwdNewToggle.getAttribute("aria-pressed"), "false");
    elSettingsOverlay.hidden = false;

    // Server 403 & 429 surface API error message cleanly
    pwdCurrent.value = "wrongpass";
    pwdNew.value = "anotherpass1";
    pwdConfirm.value = "anotherpass1";
    nextPasswordStatus = 403;
    nextPasswordBody = { error: "Current password is incorrect." };
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(elSettingsStatus.textContent, "Current password is incorrect.");
    assert.equal(elSettingsStatus.className, "settings-status is-error");

    nextPasswordStatus = 429;
    nextPasswordBody = {
      error: "Too many failed password attempts. Retry in 60s.",
    };
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.match(elSettingsStatus.textContent, /Too many failed/);

    // Session expiry (`401`) on password change triggers redirectToLogin()
    nextPasswordStatus = 401;
    await elSettingsBody.dispatch("submit", { target: pwdForm });
    await flush();
    assert.equal(loginRedirects, 1);

    // Clicking Stream tab restores stream pane and reload button; opening with
    // explicit "password" initialTab selects Change Password immediately.
    await elSettingsTabs.dispatch("click", { target: tabStream });
    assert.equal(elSettingsReloadBtn.hidden, false);
    await elSettingsReloadBtn.dispatch("click");
    await flush();
    await elSettingsBackdrop.dispatch("click");
    assert.equal(elSettingsOverlay.hidden, true);
    await ctrl.openSettingsDrawer("password");
    assert.equal(doc.getElementById("settings-pane-password").hidden, false);
    assert.equal(elSettingsReloadBtn.hidden, true);
    await elSettingsCloseBtn.dispatch("click");
    assert.equal(elSettingsOverlay.hidden, true);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    if (origNav !== undefined) {
      Object.defineProperty(globalThis, "navigator", {
        configurable: true,
        value: origNav,
      });
    }
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController renders and updates Xtream API lineup selector", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const postedLineups = [];
  let currentXtreamLineup = "bell_fibe";

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/account/lineup" && init.method === "POST") {
      const parsed = JSON.parse(init.body);
      postedLineups.push(parsed.lineup);
      if (parsed.lineup === "bad_key") {
        return {
          ok: false,
          status: 400,
          json: async () => ({ error: "Unknown lineup 'bad_key'." }),
        };
      }
      currentXtreamLineup = parsed.lineup;
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        account_id: "alice",
        email: "alice@example.com",
        xtream_username: "ab12cd34",
        xtream_password: "ef56gh78",
        xtream_lineup: currentXtreamLineup,
        effective_xtream_lineup: currentXtreamLineup || "bell_fibe",
        available_lineups: [
          {
            key: "bell_fibe",
            label: "Bell Fibe MTL",
            lineup_id: "CAN-0000001-X",
            provider: "Bell Fibe",
            market: "Montreal",
            channel_count: 10,
            is_default: true,
          },
          {
            key: "directv_vt",
            label: "DirecTV Metro",
            lineup_id: "USA-DITV500-X",
            provider: "DIRECTV",
            market: "Metro",
            channel_count: 12,
            is_default: false,
          },
        ],
        player_urls: {
          xtream_server_url: "http://127.0.0.1:8080",
          m3u_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=ts",
          m3u_hls_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=hls",
          xmltv_url: "http://127.0.0.1:8080/xmltv.php?username=ab12cd34&password=ef56gh78",
        },
      }),
    };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn: null,
      redirectToLogin: () => {},
    });
    await ctrl.openSettingsDrawer();
    const sel = doc.getElementById("acct-xtream-lineup-select");
    assert.ok(sel !== null);
    assert.equal(sel.value, "bell_fibe");

    sel.value = "directv_vt";
    await elSettingsBody.dispatch("change", { target: sel });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(postedLineups, ["directv_vt"]);
    assert.equal(doc.getElementById("acct-xtream-lineup-select").value, "directv_vt");
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    // Resetting to empty sends `null` (server default)
    const sel2 = doc.getElementById("acct-xtream-lineup-select");
    sel2.value = "";
    await elSettingsBody.dispatch("change", { target: sel2 });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(postedLineups, ["directv_vt", null]);

    // Error response reverts selection cleanly
    const sel3 = doc.getElementById("acct-xtream-lineup-select");
    sel3.value = "bad_key";
    await elSettingsBody.dispatch("change", { target: sel3 });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(sel3.value, "");
    assert.equal(elSettingsStatus.className, "settings-status is-error");
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController renders disabled notice when xtream_server_url is empty", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origFetch = globalThis.fetch;
  globalThis.document = doc;
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      account_id: "bob",
      email: "bob@example.com",
      xtream_username: "aa11bb22",
      xtream_password: "cc33dd44",
      player_urls: {
        xtream_server_url: "",
        m3u_url: "",
        m3u_hls_url: "",
        xmltv_url: "",
      },
    }),
  });

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn: null,
      redirectToLogin: () => {},
    });
    await ctrl.openSettingsDrawer();
    assert.ok(doc.getElementById("player-xtream-disabled-note") !== null);
  } finally {
    globalThis.document = origDoc;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController renders and updates Xtream API logo style selector", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  let currentLogoTheme = null;
  const postedLogoThemes = [];
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/account/logo-theme" && init.method === "POST") {
      const parsed = JSON.parse(init.body);
      postedLogoThemes.push(parsed.logo_theme);
      if (parsed.logo_theme === "invalid") {
        return {
          ok: false,
          status: 400,
          json: async () => ({ error: "Invalid logo_theme." }),
        };
      }
      currentLogoTheme = parsed.logo_theme;
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        account_id: "alice",
        email: "alice@example.com",
        xtream_username: "ab12cd34",
        xtream_password: "ef56gh78",
        xtream_logo_theme: currentLogoTheme,
        effective_xtream_logo_theme: currentLogoTheme || "dark",
        player_urls: {
          xtream_server_url: "http://127.0.0.1:8080",
          m3u_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=ts",
          m3u_hls_url: "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=hls",
          xmltv_url: "http://127.0.0.1:8080/xmltv.php?username=ab12cd34&password=ef56gh78",
        },
      }),
    };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn: null,
      redirectToLogin: () => {},
    });
    await ctrl.openSettingsDrawer();
    const sel = doc.getElementById("acct-xtream-logo-theme-select");
    assert.ok(sel !== null);
    assert.equal(sel.value, "");

    sel.value = "light";
    await elSettingsBody.dispatch("change", { target: sel });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(postedLogoThemes, ["light"]);
    assert.equal(
      doc.getElementById("acct-xtream-logo-theme-select").value,
      "light",
    );
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    const selErr = doc.getElementById("acct-xtream-logo-theme-select");
    selErr.value = "invalid";
    await elSettingsBody.dispatch("change", { target: selErr });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(selErr.value, "light");
    assert.equal(elSettingsStatus.className, "settings-status is-error");
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController renders and updates Xtream API channel number prefix selector", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  let currentPrefix = null;
  let forceError = false;
  const postedPrefixes = [];
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/account/channel-prefix" && init.method === "POST") {
      const parsed = JSON.parse(init.body);
      postedPrefixes.push(parsed.prefix_channel_numbers);
      if (forceError) {
        return {
          ok: false,
          status: 400,
          json: async () => ({ error: "Invalid prefix_channel_numbers." }),
        };
      }
      currentPrefix = parsed.prefix_channel_numbers;
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        account_id: "alice",
        email: "alice@example.com",
        xtream_username: "ab12cd34",
        xtream_password: "ef56gh78",
        xtream_prefix_channel_numbers: currentPrefix,
        effective_xtream_prefix_channel_numbers:
          currentPrefix === null ? true : currentPrefix,
        player_urls: {
          xtream_server_url: "http://127.0.0.1:8080",
          m3u_url:
            "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=ts",
          m3u_hls_url:
            "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=hls",
          xmltv_url:
            "http://127.0.0.1:8080/xmltv.php?username=ab12cd34&password=ef56gh78",
        },
      }),
    };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn: null,
      redirectToLogin: () => {},
    });
    await ctrl.openSettingsDrawer();
    const sel = doc.getElementById("acct-xtream-prefix-select");
    assert.ok(sel !== null);
    assert.equal(sel.value, "");

    sel.value = "false";
    await elSettingsBody.dispatch("change", { target: sel });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(postedPrefixes, [false]);
    assert.equal(doc.getElementById("acct-xtream-prefix-select").value, "false");
    assert.equal(elSettingsStatus.className, "settings-status is-ok");

    sel.value = "";
    await elSettingsBody.dispatch("change", { target: sel });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(postedPrefixes, [false, null]);

    forceError = true;
    const selErr = doc.getElementById("acct-xtream-prefix-select");
    selErr.value = "true";
    await elSettingsBody.dispatch("change", { target: selErr });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(selErr.value, "");
    assert.equal(elSettingsStatus.className, "settings-status is-error");
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("formatSubscriptionExpiry formats empty, ISO, ok, warn, and expired states", () => {
  assert.deepEqual(formatSubscriptionExpiry(null, 1_700_000_000_000), {
    label: "Unlimited / No expiry",
    severity: "neutral",
  });
  assert.deepEqual(formatSubscriptionExpiry("", 1_700_000_000_000), {
    label: "Unlimited / No expiry",
    severity: "neutral",
  });
  assert.deepEqual(formatSubscriptionExpiry("2027-01-01", 1_700_000_000_000), {
    label: "2027-01-01",
    severity: "neutral",
  });

  const baseMs = 1_700_000_000_000;
  const okRes = formatSubscriptionExpiry(
    String(Math.floor(baseMs / 1000) + 30 * 86_400 + 3_600),
    baseMs,
  );
  assert.equal(okRes.severity, "ok");
  assert.ok(okRes.label.includes("in 30 days"));

  const warnDaysRes = formatSubscriptionExpiry(
    String(Math.floor(baseMs / 1000) + 3 * 86_400 + 3_600),
    baseMs,
  );
  assert.equal(warnDaysRes.severity, "warn");
  assert.ok(warnDaysRes.label.includes("in 3 days"));

  const warnTodayRes = formatSubscriptionExpiry(
    String(Math.floor(baseMs / 1000) + 3 * 3_600),
    baseMs,
  );
  assert.equal(warnTodayRes.severity, "warn");
  assert.ok(warnTodayRes.label.includes("Expires today"));

  const expiredRes = formatSubscriptionExpiry(
    String(Math.floor(baseMs / 1000) - 60),
    baseMs,
  );
  assert.equal(expiredRes.severity, "expired");
  assert.ok(expiredRes.label.includes("(Expired)"));

  assert.deepEqual(formatSubscriptionExpiry("999999999999999", baseMs), {
    label: "999999999999999",
    severity: "neutral",
  });
});

test("createSettingsController renders upstream subscription summary and reloads with ?refresh=1", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  const elSettingsOverlay = doc.createElement("div");
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  const requestedUrls = [];
  let subscriptionPayload = {
    status: "Active",
    exp_date: "1893456000",
    is_trial: true,
    active_connections: 1,
    max_connections: 2,
  };
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url) => {
    requestedUrls.push(String(url));
    return {
      ok: true,
      status: 200,
      json: async () => ({
        account_id: "alice",
        email: "alice@example.com",
        xtream_username: "ab12cd34",
        xtream_password: "ef56gh78",
        upstream_subscription: subscriptionPayload,
        player_urls: {
          xtream_server_url: "http://127.0.0.1:8080",
          m3u_url:
            "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=ts",
          m3u_hls_url:
            "http://127.0.0.1:8080/get.php?username=ab12cd34&password=ef56gh78&type=m3u_plus&output=hls",
          xmltv_url:
            "http://127.0.0.1:8080/xmltv.php?username=ab12cd34&password=ef56gh78",
        },
      }),
    };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {},
    });

    await ctrl.openSettingsDrawer();
    assert.deepEqual(requestedUrls, ["/api/account"]);
    assert.ok(doc.getElementById("acct-upstream-subscription") !== null);
    assert.equal(doc.getElementById("acct-sub-status").textContent, "Active (Trial)");
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "1 active / 2 max",
    );

    subscriptionPayload = {
      status: "Expired",
      exp_date: "1577836800",
      is_trial: false,
      active_connections: 0,
      max_connections: 1,
    };
    await elSettingsReloadBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(requestedUrls, [
      "/api/account",
      "/api/account?refresh=1",
    ]);
    assert.equal(doc.getElementById("acct-sub-status").textContent, "Expired");
    assert.ok(
      doc.getElementById("acct-sub-expiry").textContent.includes("(Expired)"),
    );
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "0 active / 1 max",
    );

    subscriptionPayload = null;
    await elSettingsReloadBtn.dispatch("click");
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(doc.getElementById("acct-upstream-subscription"), null);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController auto-refreshes subscription every 30s in place while open and visible", async () => {
  assert.equal(SETTINGS_REFRESH_INTERVAL_MS, 30_000);

  const doc = new FakeDocument();
  doc.visibilityState = "visible";
  const docListeners = new Map();
  doc.addEventListener = (type, fn) => {
    if (!docListeners.has(type)) docListeners.set(type, new Set());
    docListeners.get(type).add(fn);
  };
  doc.removeEventListener = (type, fn) => {
    docListeners.get(type)?.delete(fn);
  };
  const emitDoc = async (type) => {
    for (const fn of [...(docListeners.get(type) || [])]) {
      await fn({ type });
    }
  };

  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  const intervals = new Map();
  let nextIntervalId = 1;
  const requestedUrls = [];
  let nextStatus = 200;
  let redirects = 0;
  let subscriptionPayload = {
    status: "Active",
    exp_date: "1893456000",
    is_trial: false,
    active_connections: 0,
    max_connections: 2,
  };

  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    setInterval(fn, ms) {
      const id = nextIntervalId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url) => {
    requestedUrls.push(String(url));
    return {
      ok: nextStatus >= 200 && nextStatus < 300,
      status: nextStatus,
      json: async () => ({
        account_id: "alice",
        email: "alice@example.com",
        xtream_username: "ab12cd34",
        xtream_password: "ef56gh78",
        available_lineups: [
          {
            key: "primary",
            label: "Fibe",
            lineup_id: "CAN-01",
            channel_count: 100,
            is_default: true,
          },
        ],
        player_urls: {
          xtream_server_url: "http://127.0.0.1:8080",
          m3u_url: "http://127.0.0.1:8080/get.php?ts",
          m3u_hls_url: "http://127.0.0.1:8080/get.php?hls",
          xmltv_url: "http://127.0.0.1:8080/xmltv.php",
        },
        upstream_subscription: subscriptionPayload,
      }),
    };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {
        redirects += 1;
      },
    });

    await ctrl.openSettingsDrawer();
    assert.equal(intervals.size, 1);
    const activeTimer = [...intervals.values()][0];
    assert.equal(activeTimer.ms, 30_000);
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "0 active / 2 max",
    );

    // Simulate user editing password input & changing select in-flight.
    const pwdInput = doc.getElementById("pwd-new");
    const themeSel = doc.getElementById("acct-xtream-logo-theme-select");
    pwdInput.value = "DraftSecret99";
    themeSel.value = "light";

    // Tick 1: upstream count rises to 2/2 -> DOM patches in place cleanly.
    subscriptionPayload = {
      status: "Active",
      exp_date: "1893456000",
      is_trial: true,
      active_connections: 2,
      max_connections: 2,
    };
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(requestedUrls.length, 2);
    assert.equal(doc.getElementById("acct-sub-status").textContent, "Active (Trial)");
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "2 active / 2 max",
    );
    // Must preserve untouched form controls & status text!
    assert.equal(doc.getElementById("pwd-new"), pwdInput);
    assert.equal(pwdInput.value, "DraftSecret99");
    assert.equal(themeSel.value, "light");

    // Tick 2 while hidden tab: skips fetch.
    doc.visibilityState = "hidden";
    subscriptionPayload = {
      status: "Active",
      exp_date: "1893456000",
      is_trial: false,
      active_connections: 1,
      max_connections: 2,
    };
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(requestedUrls.length, 2);

    // Tab becomes visible again: immediate refresh patches to 1/2.
    doc.visibilityState = "visible";
    await emitDoc("visibilitychange");
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(requestedUrls.length, 3);
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "1 active / 2 max",
    );

    // Transitions to null -> removes box; non-null -> inserts box in place.
    subscriptionPayload = null;
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(doc.getElementById("acct-upstream-subscription"), null);
    assert.equal(doc.getElementById("pwd-new"), pwdInput);

    subscriptionPayload = {
      status: "Active",
      exp_date: "1893456000",
      is_trial: false,
      active_connections: 1,
      max_connections: 2,
    };
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "1 active / 2 max",
    );

    // Close drawer cleans up timer and listener.
    ctrl.closeSettingsDrawer();
    assert.equal(intervals.size, 0);
    assert.equal((docListeners.get("visibilitychange") || new Set()).size, 0);

    // 401 during poll stops interval and redirects.
    await ctrl.openSettingsDrawer();
    assert.equal(intervals.size, 1);
    const timer2 = [...intervals.values()][0];
    nextStatus = 401;
    timer2.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(redirects, 1);
    assert.equal(intervals.size, 0);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController guards request races, tab pause/resume, decoupled badge severity, and destroy()", async () => {
  const doc = new FakeDocument();
  doc.visibilityState = "visible";
  const docListeners = new Map();
  doc.addEventListener = (type, fn) => {
    if (!docListeners.has(type)) docListeners.set(type, new Set());
    docListeners.get(type).add(fn);
  };
  doc.removeEventListener = (type, fn) => {
    docListeners.get(type)?.delete(fn);
  };

  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elTriggerBtn = doc.createElement("button");
  elTriggerBtn.id = "trigger-open-btn";
  const elSettingsBtn = doc.createElement("button");
  elSettingsBtn.id = "settings-btn";
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsCloseBtn = doc.createElement("button");
  elSettingsCloseBtn.id = "close-settings-btn";
  const elSettingsTabs = doc.createElement("div");
  elSettingsTabs.innerHTML = `
    <button id="settings-tab-stream" data-settings-tab="stream">Stream</button>
    <button id="settings-tab-password" data-settings-tab="password">Password</button>
  `;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");
  elSettingsReloadBtn.id = "settings-reload-btn";
  elSettingsOverlay.appendChild(elSettingsCloseBtn);
  elSettingsOverlay.appendChild(elSettingsTabs);
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elTriggerBtn);
  doc.body.appendChild(elSettingsBtn);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  const intervals = new Map();
  let nextIntervalId = 1;
  const requestedUrls = [];
  let resolvePoll = null;
  let mode = "init-500";
  let currentSub = {
    status: "Active",
    exp_date: null,
    is_trial: false,
    active_connections: 1,
    max_connections: 2,
  };

  const makePayload = () => ({
    account_id: "alice",
    email: "alice@example.com",
    xtream_username: "ab12cd34",
    xtream_password: "ef56gh78",
    available_lineups: [
      { key: "bell_fibe", label: "Bell Fibe", lineup_id: "CAN-01", channel_count: 100, is_default: true },
      { key: "directv_vt", label: "DirecTV", lineup_id: "USA-01", channel_count: 80, is_default: false },
    ],
    player_urls: {
      xtream_server_url: "http://127.0.0.1:8080",
      m3u_url: "http://127.0.0.1:8080/get.php?ts",
      m3u_hls_url: "http://127.0.0.1:8080/get.php?hls",
      xmltv_url: "http://127.0.0.1:8080/xmltv.php",
    },
    upstream_subscription: currentSub,
  });

  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    setInterval(fn, ms) {
      const id = nextIntervalId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    confirm: () => true,
  };
  globalThis.fetch = async (url, init = {}) => {
    requestedUrls.push(String(url));
    if (mode === "init-500") {
      return { ok: false, status: 500, json: async () => ({}) };
    }
    if (url === "/api/account" && mode === "defer-poll") {
      return new Promise((resolve) => {
        resolvePoll = resolve;
      });
    }
    if (url === "/api/account/lineup" && init.method === "POST") {
      return { ok: true, status: 200, json: async () => ({ ...makePayload(), xtream_lineup: "directv_vt" }) };
    }
    return { ok: true, status: 200, json: async () => makePayload() };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn,
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn,
      elSettingsEmailBadge: null,
      elSettingsTabs,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {},
    });

    // 1. Failed initial open recovers completely on next poll + Active/null decoupled severity.
    elTriggerBtn.focus();
    await ctrl.openSettingsDrawer();
    assert.ok(elSettingsStatus.textContent.includes("HTTP 500"));
    assert.equal(doc.getElementById("acct-upstream-subscription-slot"), null);

    // Re-opening while already open preserves original lastFocusedBeforeSettings (`elTriggerBtn`).
    await ctrl.openSettingsDrawer();
    mode = "ok";
    const activeTimer = [...intervals.values()][0];
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(elSettingsStatus.textContent, "");
    assert.ok(doc.getElementById("acct-upstream-subscription-slot") !== null);
    assert.equal(doc.getElementById("acct-sub-status").className, "sub-badge is-ok");
    assert.equal(doc.getElementById("acct-sub-expiry").className, "sub-meta-value is-neutral");

    // 2. Expired status with future expiry keeps badge red (is-expired) and expiry ok (is-ok).
    currentSub = {
      status: "Expired",
      exp_date: "4102444800",
      is_trial: false,
      active_connections: 0,
      max_connections: 1,
    };
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(doc.getElementById("acct-sub-status").className, "sub-badge is-expired");
    assert.equal(doc.getElementById("acct-sub-expiry").className, "sub-meta-value is-ok");

    // 3. Stale background poll superseded by manual reload; reload button disables while pending.
    mode = "defer-poll";
    const pollPromise = activeTimer.fn();
    currentSub = {
      status: "Active",
      exp_date: "4102444800",
      is_trial: false,
      active_connections: 2,
      max_connections: 2,
    };
    const manualPromise = elSettingsReloadBtn.dispatch("click");
    await manualPromise;
    assert.equal(elSettingsReloadBtn.disabled, false);
    assert.equal(doc.getElementById("acct-sub-conns").textContent, "2 active / 2 max");
    // Now resolve the earlier stale background poll with old 0/1 connections: must be ignored!
    resolvePoll({
      ok: true,
      status: 200,
      json: async () => ({
        ...makePayload(),
        upstream_subscription: {
          status: "Active",
          exp_date: "4102444800",
          is_trial: false,
          active_connections: 0,
          max_connections: 1,
        },
      }),
    });
    await pollPromise;
    assert.equal(doc.getElementById("acct-sub-conns").textContent, "2 active / 2 max");

    // 4. Switching to Password tab pauses background polling; returning to Stream triggers refresh; focus stays.
    mode = "ok";
    const beforeUrls = requestedUrls.length;
    ctrl.setActiveTab("password");
    activeTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(requestedUrls.length, beforeUrls);
    ctrl.setActiveTab("stream");
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(requestedUrls.length, beforeUrls + 1);

    // 5. Select change preserves focus on regenerated element by ID.
    const lineupSel = doc.getElementById("acct-xtream-lineup-select");
    lineupSel.focus();
    lineupSel.value = "directv_vt";
    await elSettingsBody.dispatch("change", { target: lineupSel });
    assert.equal(doc.activeElement?.id, "acct-xtream-lineup-select");

    // 6. Close restores original `elTriggerBtn`, and `destroy()` clears interval & visibility listener.
    ctrl.closeSettingsDrawer();
    assert.equal(doc.activeElement, elTriggerBtn);

    await ctrl.openSettingsDrawer();
    assert.equal(intervals.size, 1);
    assert.equal((docListeners.get("visibilitychange") || new Set()).size, 1);
    ctrl.destroy();
    assert.equal(intervals.size, 0);
    assert.equal((docListeners.get("visibilitychange") || new Set()).size, 0);
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController renders releasing state and uses fast polling until cleared", async () => {
  assert.equal(SETTINGS_RELEASING_REFRESH_INTERVAL_MS, 4_000);

  const doc = new FakeDocument();
  doc.visibilityState = "visible";
  const docListeners = new Map();
  doc.addEventListener = (type, fn) => {
    if (!docListeners.has(type)) docListeners.set(type, new Set());
    docListeners.get(type).add(fn);
  };
  doc.removeEventListener = (type, fn) => {
    docListeners.get(type)?.delete(fn);
  };

  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  const intervals = new Map();
  let nextIntervalId = 1;
  let currentSub = {
    status: "Active",
    exp_date: "1893456000",
    is_trial: false,
    active_connections: 1,
    max_connections: 1,
    releasing: true,
  };

  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    setInterval(fn, ms) {
      const id = nextIntervalId++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    confirm: () => true,
  };
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      account_id: "alice",
      email: "alice@example.com",
      xtream_username: "ab12cd34",
      xtream_password: "ef56gh78",
      available_lineups: [],
      player_urls: {
        xtream_server_url: "",
        m3u_url: "",
        m3u_hls_url: "",
        xmltv_url: "",
      },
      upstream_subscription: currentSub,
    }),
  });

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn: doc.createElement("button"),
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {},
    });

    await ctrl.openSettingsDrawer();
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "1 active / 1 max (releasing…)",
    );
    assert.equal(intervals.size, 1);
    const fastTimer = [...intervals.values()][0];
    assert.equal(fastTimer.ms, SETTINGS_RELEASING_REFRESH_INTERVAL_MS);

    currentSub = {
      status: "Active",
      exp_date: "1893456000",
      is_trial: false,
      active_connections: 0,
      max_connections: 1,
      releasing: false,
    };
    fastTimer.fn();
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(
      doc.getElementById("acct-sub-conns").textContent,
      "0 active / 1 max",
    );
    assert.equal(intervals.size, 1);
    const slowTimer = [...intervals.values()][0];
    assert.equal(slowTimer.ms, SETTINGS_REFRESH_INTERVAL_MS);

    ctrl.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});

test("createSettingsController fires onAdminChange on transitions only", async () => {
  const doc = new FakeDocument();
  const elPlayerOverlay = doc.createElement("div");
  elPlayerOverlay.hidden = true;
  const elSettingsOverlay = doc.createElement("div");
  elSettingsOverlay.hidden = true;
  const elSettingsBody = doc.createElement("div");
  const elSettingsStatus = doc.createElement("div");
  const elSettingsReloadBtn = doc.createElement("button");
  const elSettingsBtn = doc.createElement("button");
  const elSettingsTabs = doc.createElement("div");
  elSettingsOverlay.appendChild(elSettingsTabs);
  elSettingsOverlay.appendChild(elSettingsBody);
  elSettingsOverlay.appendChild(elSettingsStatus);
  elSettingsOverlay.appendChild(elSettingsReloadBtn);
  doc.body.appendChild(elPlayerOverlay);
  doc.body.appendChild(elSettingsOverlay);

  const origDoc = globalThis.document;
  const origWin = globalThis.window;
  const origFetch = globalThis.fetch;

  let nextAdmin = true;
  const changes = [];
  globalThis.document = doc;
  globalThis.window = {
    setTimeout(fn) {
      fn();
      return 1;
    },
    setInterval() {
      return 1;
    },
    clearInterval() {},
    confirm: () => true,
  };
  globalThis.fetch = async (url) => {
    if (url === "/api/account?include_subscription=0") {
      return { ok: true, status: 200, json: async () => ({ is_admin: nextAdmin }) };
    }
    if (url === "/api/account") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          account_id: "u",
          email: "u@example.com",
          is_admin: nextAdmin,
          xtream_username: "ab12cd34",
          xtream_password: "ef56gh78",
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
    return { ok: true, status: 200, json: async () => ({}) };
  };

  try {
    const ctrl = createSettingsController({
      elPlayerOverlay,
      elSettingsBtn,
      elSettingsOverlay,
      elSettingsBackdrop: null,
      elSettingsCloseBtn: null,
      elSettingsEmailBadge: null,
      elSettingsTabs,
      elSettingsBody,
      elSettingsStatus,
      elSettingsReloadBtn,
      redirectToLogin: () => {},
      onAdminChange: (flag) => changes.push(flag),
    });

    assert.equal(ctrl.isAdmin(), false);
    await ctrl.checkSettingsAvailability();
    assert.equal(ctrl.isAdmin(), true);
    assert.deepEqual(changes, [true]);

    // Same admin flag does not re-fire callback.
    await ctrl.checkSettingsAvailability();
    assert.deepEqual(changes, [true]);

    // applyAccountMeta transition to false fires once.
    nextAdmin = false;
    await ctrl.openSettingsDrawer("stream");
    assert.equal(ctrl.isAdmin(), false);
    assert.deepEqual(changes, [true, false]);

    // Re-promote via checkSettingsAvailability.
    nextAdmin = true;
    await ctrl.checkSettingsAvailability();
    assert.equal(ctrl.isAdmin(), true);
    assert.deepEqual(changes, [true, false, true]);
    ctrl.destroy();
  } finally {
    globalThis.document = origDoc;
    globalThis.window = origWin;
    globalThis.fetch = origFetch;
  }
});
