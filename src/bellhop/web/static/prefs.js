"use strict";
/**
 * Bellhop client-side settings store (localStorage JSON) & theme bootstrapper.
 *
 * Persists a single structured, versioned JSON object under `bellhop.settings`
 * supporting arbitrarily nested dicts, arrays, strings, numbers, and booleans:
 *
 *   {
 *     "version": 1,
 *     "ui": {
 *       "theme": "dark",
 *       "viewMode": "cards",
 *       "lineup": "default",
 *       "sidebarCollapsed": false
 *     }
 *   }
 *
 * Loaded synchronously in `<head>` on `/`, `/login`, and `/reset-password` so
 * the saved theme applies before first paint with zero flash.
 */
(() => {
    "use strict";
    const STORAGE_KEY = "bellhop.settings";
    const SCHEMA_VERSION = 1;
    const DEFAULTS = Object.freeze({
        version: SCHEMA_VERSION,
        ui: Object.freeze({
            theme: "dark",
            lineup: "",
            sidebarCollapsed: false,
            viewMode: "cards",
        }),
    });
    const listeners = new Set();
    const FORBIDDEN_KEYS = new Set(["__proto__", "constructor", "prototype"]);
    const LINEUP_KEY_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/i;
    const isValidTheme = (val) => val === "dark" || val === "light";
    const normalizeLineupKey = (val) => {
        if (typeof val !== "string")
            return "";
        const cleaned = val.trim();
        return LINEUP_KEY_RE.test(cleaned) ? cleaned : "";
    };
    const normalizeViewMode = (val) => {
        if (typeof val !== "string")
            return "cards";
        const norm = val.trim().toLowerCase();
        return norm === "grid" || norm === "timeline" ? "grid" : "cards";
    };
    const isPlainObject = (val) => val !== null && typeof val === "object" && !Array.isArray(val);
    const cloneJson = (val) => {
        if (Array.isArray(val)) {
            return val.map((item) => cloneJson(item));
        }
        if (isPlainObject(val)) {
            const out = {};
            for (const [k, v] of Object.entries(val)) {
                if (FORBIDDEN_KEYS.has(k))
                    continue;
                out[k] = cloneJson(v);
            }
            return out;
        }
        return val;
    };
    const deepMerge = (base, override) => {
        const result = cloneJson(base);
        for (const [key, val] of Object.entries(override)) {
            if (FORBIDDEN_KEYS.has(key))
                continue;
            const existing = Object.prototype.hasOwnProperty.call(result, key)
                ? result[key]
                : undefined;
            if (isPlainObject(val) && isPlainObject(existing)) {
                result[key] = deepMerge(existing, val);
            }
            else if (val !== undefined) {
                result[key] = cloneJson(val);
            }
        }
        return result;
    };
    const normalizeState = (raw) => {
        const merged = deepMerge(DEFAULTS, isPlainObject(raw) ? raw : {});
        if (typeof merged["version"] !== "number" || merged["version"] < 1) {
            merged["version"] = SCHEMA_VERSION;
        }
        const uiRaw = merged["ui"];
        const uiObj = isPlainObject(uiRaw) ? uiRaw : {};
        uiObj["theme"] = isValidTheme(uiObj["theme"]) ? uiObj["theme"] : "dark";
        uiObj["lineup"] = normalizeLineupKey(uiObj["lineup"]);
        uiObj["sidebarCollapsed"] =
            typeof uiObj["sidebarCollapsed"] === "boolean"
                ? uiObj["sidebarCollapsed"]
                : false;
        uiObj["viewMode"] = normalizeViewMode(uiObj["viewMode"]);
        merged["ui"] = uiObj;
        return merged;
    };
    const readState = () => {
        try {
            const raw = window.localStorage.getItem(STORAGE_KEY);
            if (!raw)
                return normalizeState({});
            return normalizeState(JSON.parse(raw));
        }
        catch {
            return normalizeState({});
        }
    };
    let cache = readState();
    const notify = (nextState, source) => {
        const snap = cloneJson(nextState);
        for (const fn of listeners) {
            try {
                fn(snap, source);
            }
            catch {
                // Ignore individual subscriber errors so one callback never breaks others.
            }
        }
    };
    const writeState = (nextState) => {
        cache = normalizeState(nextState);
        try {
            window.localStorage.setItem(STORAGE_KEY, JSON.stringify(cache));
        }
        catch {
            // Private browsing or storage quota exceeded: keep in-memory state.
        }
        notify(cache, "local");
        return cloneJson(cache);
    };
    const parsePath = (path) => {
        const rawParts = Array.isArray(path)
            ? path.filter((p) => typeof p === "string" && p.length > 0)
            : typeof path === "string"
                ? path.split(".").filter(Boolean)
                : [];
        if (rawParts.some((p) => FORBIDDEN_KEYS.has(p))) {
            return null;
        }
        return rawParts;
    };
    function getValue(path, fallback) {
        const parts = parsePath(path);
        if (parts === null)
            return fallback;
        let cur = cache;
        for (const key of parts) {
            if (!isPlainObject(cur) ||
                !Object.prototype.hasOwnProperty.call(cur, key) ||
                FORBIDDEN_KEYS.has(key)) {
                return fallback;
            }
            const next = cur[key];
            if (next === undefined)
                return fallback;
            cur = next;
        }
        return cloneJson(cur);
    }
    const setValue = (path, value) => {
        const parts = parsePath(path);
        if (parts === null || parts.length === 0)
            return cloneJson(cache);
        const next = cloneJson(cache);
        let cur = next;
        for (let i = 0; i < parts.length - 1; i += 1) {
            const key = parts[i];
            if (key === undefined || FORBIDDEN_KEYS.has(key)) {
                return cloneJson(cache);
            }
            const existing = Object.prototype.hasOwnProperty.call(cur, key)
                ? cur[key]
                : undefined;
            if (!isPlainObject(existing)) {
                const created = {};
                cur[key] = created;
                cur = created;
            }
            else {
                cur = existing;
            }
        }
        const leafKey = parts[parts.length - 1];
        if (leafKey === undefined || FORBIDDEN_KEYS.has(leafKey)) {
            return cloneJson(cache);
        }
        cur[leafKey] = cloneJson(value);
        return writeState(next);
    };
    const patchState = (partial) => {
        if (!isPlainObject(partial))
            return cloneJson(cache);
        return writeState(deepMerge(cache, partial));
    };
    const resetState = () => writeState(DEFAULTS);
    const subscribe = (listener) => {
        listeners.add(listener);
        return () => {
            listeners.delete(listener);
        };
    };
    // Theme application & toggle helpers backed by `ui.theme`.
    const applyTheme = (theme) => {
        const resolved = isValidTheme(theme) ? theme : "dark";
        const root = document.documentElement;
        if (root) {
            root.dataset["theme"] = resolved;
            root.style.colorScheme = resolved;
        }
        return resolved;
    };
    const getTheme = () => {
        const t = getValue("ui.theme", "dark");
        return isValidTheme(t) ? t : "dark";
    };
    const setTheme = (theme) => {
        const resolved = isValidTheme(theme) ? theme : "dark";
        applyTheme(resolved);
        setValue("ui.theme", resolved);
        return resolved;
    };
    const toggleTheme = () => setTheme(getTheme() === "light" ? "dark" : "light");
    const getLineup = () => normalizeLineupKey(getValue("ui.lineup", ""));
    const setLineup = (lineupKey) => {
        const cleaned = normalizeLineupKey(lineupKey);
        setValue("ui.lineup", cleaned);
        return cleaned;
    };
    const getSidebarCollapsed = () => Boolean(getValue("ui.sidebarCollapsed", false));
    const setSidebarCollapsed = (collapsed) => {
        const resolved = Boolean(collapsed);
        setValue("ui.sidebarCollapsed", resolved);
        return resolved;
    };
    const getViewMode = () => normalizeViewMode(getValue("ui.viewMode", "cards"));
    const setViewMode = (viewMode) => {
        const resolved = normalizeViewMode(viewMode);
        setValue("ui.viewMode", resolved);
        return resolved;
    };
    const syncToggleButton = (btn, theme) => {
        if (!btn)
            return;
        const isLight = theme === "light";
        const label = isLight ? "Switch to dark mode" : "Switch to light mode";
        btn.setAttribute("aria-pressed", isLight ? "true" : "false");
        btn.setAttribute("aria-label", label);
        btn.setAttribute("title", label);
        btn.dataset["themeState"] = theme;
    };
    const bindThemeToggle = (btn) => {
        if (!btn)
            return () => { };
        syncToggleButton(btn, getTheme());
        const onClick = () => {
            toggleTheme();
        };
        btn.addEventListener("click", onClick);
        const unsub = subscribe((next) => {
            const theme = isValidTheme(next.ui.theme)
                ? next.ui.theme
                : "dark";
            applyTheme(theme);
            syncToggleButton(btn, theme);
        });
        return () => {
            btn.removeEventListener("click", onClick);
            unsub();
        };
    };
    // Sync across open tabs when localStorage changes.
    window.addEventListener("storage", (event) => {
        if (event.key !== null && event.key !== STORAGE_KEY)
            return;
        cache = readState();
        applyTheme(getTheme());
        notify(cache, "storage");
    });
    // Apply persisted theme immediately before first paint.
    applyTheme(getTheme());
    window.BellhopSettings = Object.freeze({
        STORAGE_KEY,
        SCHEMA_VERSION,
        DEFAULTS,
        read: () => cloneJson(cache),
        write: writeState,
        get: getValue,
        set: setValue,
        patch: patchState,
        reset: resetState,
        subscribe,
        getTheme,
        setTheme,
        toggleTheme,
        applyTheme,
        bindThemeToggle,
        getLineup,
        setLineup,
        getSidebarCollapsed,
        setSidebarCollapsed,
        getViewMode,
        setViewMode,
    });
})();
