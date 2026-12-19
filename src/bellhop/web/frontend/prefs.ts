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

  const DEFAULTS: Readonly<BellhopClientSettings> = Object.freeze({
    version: SCHEMA_VERSION,
    ui: Object.freeze({
      theme: "dark" as ThemeMode,
      lineup: "",
      sidebarCollapsed: false,
      viewMode: "cards" as ViewMode,
    }),
  });

  const listeners = new Set<SettingsListener>();

  const FORBIDDEN_KEYS = new Set(["__proto__", "constructor", "prototype"]);
  const LINEUP_KEY_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/i;

  const isValidTheme = (val: unknown): val is ThemeMode =>
    val === "dark" || val === "light";

  const normalizeLineupKey = (val: unknown): string => {
    if (typeof val !== "string") return "";
    const cleaned = val.trim();
    return LINEUP_KEY_RE.test(cleaned) ? cleaned : "";
  };

  const normalizeViewMode = (val: unknown): ViewMode => {
    if (typeof val !== "string") return "cards";
    const norm = val.trim().toLowerCase();
    return norm === "grid" || norm === "timeline" ? "grid" : "cards";
  };

  const isPlainObject = (val: unknown): val is JsonObject =>
    val !== null && typeof val === "object" && !Array.isArray(val);

  const cloneJson = <T extends JsonValue>(val: T): T => {
    if (Array.isArray(val)) {
      return val.map((item) => cloneJson(item)) as T;
    }
    if (isPlainObject(val)) {
      const out: JsonObject = {};
      for (const [k, v] of Object.entries(val)) {
        if (FORBIDDEN_KEYS.has(k)) continue;
        out[k] = cloneJson(v);
      }
      return out as T;
    }
    return val;
  };

  const deepMerge = (base: JsonObject, override: JsonObject): JsonObject => {
    const result = cloneJson(base);
    for (const [key, val] of Object.entries(override)) {
      if (FORBIDDEN_KEYS.has(key)) continue;
      const existing = Object.prototype.hasOwnProperty.call(result, key)
        ? result[key]
        : undefined;
      if (isPlainObject(val) && isPlainObject(existing)) {
        result[key] = deepMerge(existing, val);
      } else if (val !== undefined) {
        result[key] = cloneJson(val);
      }
    }
    return result;
  };

  const normalizeState = (raw: unknown): BellhopClientSettings => {
    const merged = deepMerge(
      DEFAULTS as unknown as JsonObject,
      isPlainObject(raw) ? raw : {},
    );
    if (typeof merged["version"] !== "number" || merged["version"] < 1) {
      merged["version"] = SCHEMA_VERSION;
    }
    const uiRaw = merged["ui"];
    const uiObj: JsonObject = isPlainObject(uiRaw) ? uiRaw : {};
    uiObj["theme"] = isValidTheme(uiObj["theme"]) ? uiObj["theme"] : "dark";
    uiObj["lineup"] = normalizeLineupKey(uiObj["lineup"]);
    uiObj["sidebarCollapsed"] =
      typeof uiObj["sidebarCollapsed"] === "boolean"
        ? uiObj["sidebarCollapsed"]
        : false;
    uiObj["viewMode"] = normalizeViewMode(uiObj["viewMode"]);
    merged["ui"] = uiObj;
    return merged as BellhopClientSettings;
  };

  const readState = (): BellhopClientSettings => {
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return normalizeState({});
      return normalizeState(JSON.parse(raw) as unknown);
    } catch {
      return normalizeState({});
    }
  };

  let cache: BellhopClientSettings = readState();

  const notify = (
    nextState: BellhopClientSettings,
    source: SettingsChangeSource,
  ): void => {
    const snap = cloneJson(nextState);
    for (const fn of listeners) {
      try {
        fn(snap, source);
      } catch {
        // Ignore individual subscriber errors so one callback never breaks others.
      }
    }
  };

  const writeState = (nextState: JsonObject): BellhopClientSettings => {
    cache = normalizeState(nextState);
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(cache));
    } catch {
      // Private browsing or storage quota exceeded: keep in-memory state.
    }
    notify(cache, "local");
    return cloneJson(cache);
  };

  const parsePath = (path: string | readonly string[]): string[] | null => {
    const rawParts = Array.isArray(path)
      ? path.filter((p): p is string => typeof p === "string" && p.length > 0)
      : typeof path === "string"
        ? path.split(".").filter(Boolean)
        : [];
    if (rawParts.some((p) => FORBIDDEN_KEYS.has(p))) {
      return null;
    }
    return rawParts;
  };

  function getValue<T extends JsonValue = JsonValue>(
    path: string | readonly string[],
    fallback: T,
  ): T;
  function getValue(
    path: string | readonly string[],
  ): JsonValue | undefined;
  function getValue(
    path: string | readonly string[],
    fallback?: JsonValue,
  ): JsonValue | undefined {
    const parts = parsePath(path);
    if (parts === null) return fallback;
    let cur: JsonValue = cache;
    for (const key of parts) {
      if (
        !isPlainObject(cur) ||
        !Object.prototype.hasOwnProperty.call(cur, key) ||
        FORBIDDEN_KEYS.has(key)
      ) {
        return fallback;
      }
      const next: JsonValue | undefined = cur[key];
      if (next === undefined) return fallback;
      cur = next;
    }
    return cloneJson(cur);
  }

  const setValue = (
    path: string | readonly string[],
    value: JsonValue,
  ): BellhopClientSettings => {
    const parts = parsePath(path);
    if (parts === null || parts.length === 0) return cloneJson(cache);
    const next = cloneJson(cache) as JsonObject;
    let cur: JsonObject = next;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const key = parts[i];
      if (key === undefined || FORBIDDEN_KEYS.has(key)) {
        return cloneJson(cache);
      }
      const existing = Object.prototype.hasOwnProperty.call(cur, key)
        ? cur[key]
        : undefined;
      if (!isPlainObject(existing)) {
        const created: JsonObject = {};
        cur[key] = created;
        cur = created;
      } else {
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

  const patchState = (partial: JsonObject): BellhopClientSettings => {
    if (!isPlainObject(partial)) return cloneJson(cache);
    return writeState(deepMerge(cache, partial));
  };

  const resetState = (): BellhopClientSettings =>
    writeState(DEFAULTS as unknown as JsonObject);

  const subscribe = (listener: SettingsListener): (() => void) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };

  // Theme application & toggle helpers backed by `ui.theme`.
  const applyTheme = (theme: string): ThemeMode => {
    const resolved: ThemeMode = isValidTheme(theme) ? theme : "dark";
    const root = document.documentElement;
    if (root) {
      root.dataset["theme"] = resolved;
      root.style.colorScheme = resolved;
    }
    return resolved;
  };

  const getTheme = (): ThemeMode => {
    const t = getValue("ui.theme", "dark");
    return isValidTheme(t) ? t : "dark";
  };

  const setTheme = (theme: string): ThemeMode => {
    const resolved: ThemeMode = isValidTheme(theme) ? theme : "dark";
    applyTheme(resolved);
    setValue("ui.theme", resolved);
    return resolved;
  };

  const toggleTheme = (): ThemeMode =>
    setTheme(getTheme() === "light" ? "dark" : "light");

  const getLineup = (): string => normalizeLineupKey(getValue("ui.lineup", ""));

  const setLineup = (lineupKey: string): string => {
    const cleaned = normalizeLineupKey(lineupKey);
    setValue("ui.lineup", cleaned);
    return cleaned;
  };

  const getSidebarCollapsed = (): boolean =>
    Boolean(getValue("ui.sidebarCollapsed", false));

  const setSidebarCollapsed = (collapsed: boolean): boolean => {
    const resolved = Boolean(collapsed);
    setValue("ui.sidebarCollapsed", resolved);
    return resolved;
  };

  const getViewMode = (): ViewMode =>
    normalizeViewMode(getValue("ui.viewMode", "cards"));

  const setViewMode = (viewMode: string): ViewMode => {
    const resolved = normalizeViewMode(viewMode);
    setValue("ui.viewMode", resolved);
    return resolved;
  };

  const syncToggleButton = (btn: HTMLElement | null, theme: ThemeMode): void => {
    if (!btn) return;
    const isLight = theme === "light";
    const label = isLight ? "Switch to dark mode" : "Switch to light mode";
    btn.setAttribute("aria-pressed", isLight ? "true" : "false");
    btn.setAttribute("aria-label", label);
    btn.setAttribute("title", label);
    btn.dataset["themeState"] = theme;
  };

  const bindThemeToggle = (btn: HTMLElement | null): (() => void) => {
    if (!btn) return () => {};
    syncToggleButton(btn, getTheme());
    const onClick = (): void => {
      toggleTheme();
    };
    btn.addEventListener("click", onClick);
    const unsub = subscribe((next) => {
      const theme: ThemeMode = isValidTheme(next.ui.theme)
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
  window.addEventListener("storage", (event: StorageEvent) => {
    if (event.key !== null && event.key !== STORAGE_KEY) return;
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
