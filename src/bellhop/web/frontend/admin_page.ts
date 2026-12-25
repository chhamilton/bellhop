/**
 * Bellhop — Dedicated Full-Page `/admin` Console Entry Module.
 *
 * Coordinates Sync/Coverage Health & Server Logs (`admin.ts`), Account &
 * Credential Management (`admin_accounts.ts`), topbar actions, Escape/Tab modal
 * trapping, and theme toggling.
 */

import { createAdminDashboardController } from "./admin.js";
import { createAdminAccountsController } from "./admin_accounts.js";
import {
  createClipboardCopyHelper,
  handleModalOverlayKeydown,
} from "./render.js";

export interface AdminPageHandle {
  destroy(): void;
}

export const initAdminPage = (): AdminPageHandle => {
  const elThemeBtn = document.getElementById("theme-toggle-btn");
  const unbindTheme =
    window.BellhopSettings && elThemeBtn
      ? window.BellhopSettings.bindThemeToggle(elThemeBtn)
      : null;

  const elVersionBadge = document.getElementById("admin-version-badge");
  const elEmailBadge = document.getElementById("admin-email-badge");
  const elStatus = document.getElementById("admin-page-status");
  const elRefreshBtn = document.getElementById(
    "admin-refresh-btn",
  ) as HTMLButtonElement | null;
  const elInviteTopBtn = document.getElementById(
    "admin-open-invite-top-btn",
  ) as HTMLButtonElement | null;
  const elLogoutBtn = document.getElementById(
    "admin-logout-btn",
  ) as HTMLButtonElement | null;
  const elSyncSlot = document.getElementById("admin-sync-slot");
  const elAccountsSlot = document.getElementById("admin-accounts-slot");
  const elLogsSlot = document.getElementById("admin-logs-slot");
  const elLogViewerOverlay = document.getElementById("log-viewer-overlay");
  let headerEmailLoaded = false;

  const redirectToLogin = (): void => {
    window.location.replace(
      `/login?next=${encodeURIComponent(window.location.pathname || "/admin")}`,
    );
  };

  const redirectToGuide = (): void => {
    window.location.replace("/");
  };

  const handleUnauthorized = (resp: Response): boolean => {
    if (resp.status !== 401) return false;
    redirectToLogin();
    return true;
  };

  const setStatus = (msg: string, kind: SettingsStatusKind = ""): void => {
    if (!elStatus) return;
    if (!msg) {
      elStatus.hidden = true;
      elStatus.textContent = "";
      return;
    }
    elStatus.textContent = msg;
    elStatus.className = `admin-page-status${kind ? ` is-${kind}` : ""}`;
    elStatus.hidden = false;
  };

  const clipboard = createClipboardCopyHelper();

  const accounts = createAdminAccountsController({
    elAccountsSlot,
    elInviteTopBtn,
    clipboard,
    setStatus,
    handleUnauthorized,
    onAdminDemoted: redirectToGuide,
    onAccountsLoaded: (data) => {
      if (!headerEmailLoaded && elEmailBadge) {
        const selfAcct = data.accounts.find((a) => a.is_self);
        if (selfAcct?.email) {
          elEmailBadge.textContent = selfAcct.email;
          headerEmailLoaded = true;
        }
      }
    },
    getFallbackFocusEl: (): HTMLElement | null => elRefreshBtn,
  });

  const dashboard = createAdminDashboardController({
    elSyncSlot,
    elLogsSlot,
    clipboard,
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
    setStatus,
    handleUnauthorized,
    onAdminDemoted: redirectToGuide,
    onVersionLoaded: (version) => {
      if (elVersionBadge && version) {
        elVersionBadge.textContent = `v${version}`;
      }
    },
    onBackgroundPollTick: () => {
      if (!accounts.getActiveModalOverlay() && !accounts.hasActiveReveals()) {
        void accounts.loadAccounts(false, true);
      }
    },
    getFallbackFocusEl: (): HTMLElement | null => elRefreshBtn,
  });

  const refreshAll = async (forceRefresh: boolean): Promise<void> => {
    if (forceRefresh && elRefreshBtn) elRefreshBtn.disabled = true;
    try {
      await Promise.all([
        dashboard.loadAdminStatus(forceRefresh, false),
        accounts.loadAccounts(forceRefresh, true),
      ]);
    } finally {
      if (forceRefresh && elRefreshBtn) elRefreshBtn.disabled = false;
    }
  };

  const loadHeaderIdentity = async (): Promise<void> => {
    try {
      const resp = await fetch("/api/auth/status");
      if (!resp.ok) return;
      const data = (await resp.json()) as AuthStatusResponse;
      if (!data.authenticated) {
        redirectToLogin();
        return;
      }
      if (elEmailBadge && data.email) {
        elEmailBadge.textContent = data.email;
        headerEmailLoaded = true;
      }
    } catch {
      // Non-fatal identity banner fetch; onAccountsLoaded fills fallback email.
    }
  };

  const onRefreshClick = (): void => {
    void refreshAll(true);
  };
  elRefreshBtn?.addEventListener("click", onRefreshClick);

  const onLogoutClick = (): void => {
    void fetch("/api/auth/logout", { method: "POST" }).finally(() => {
      redirectToLogin();
    });
  };
  elLogoutBtn?.addEventListener("click", onLogoutClick);

  const onKeydown = (e: KeyboardEvent): void => {
    if (elLogViewerOverlay && dashboard.isLogViewerOpen()) {
      handleModalOverlayKeydown(elLogViewerOverlay, e, () => {
        dashboard.closeLogViewerModal();
      });
      return;
    }
    const activeModal = accounts.getActiveModalOverlay();
    if (activeModal) {
      handleModalOverlayKeydown(activeModal, e, () => {
        accounts.closeTopModal();
      });
    }
  };
  window.addEventListener("keydown", onKeydown);

  const onVisibilityChange = (): void => {
    if (document.visibilityState === "visible") {
      if (!dashboard.isLogViewerOpen()) {
        void dashboard.refreshAdminStatusInPlace();
      }
      if (!accounts.getActiveModalOverlay() && !accounts.hasActiveReveals()) {
        void accounts.loadAccounts(false, true);
      }
    }
  };
  document.addEventListener("visibilitychange", onVisibilityChange);

  void loadHeaderIdentity();
  void refreshAll(false);

  return {
    destroy: (): void => {
      window.removeEventListener("keydown", onKeydown);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      elRefreshBtn?.removeEventListener("click", onRefreshClick);
      elLogoutBtn?.removeEventListener("click", onLogoutClick);
      if (typeof unbindTheme === "function") unbindTheme();
      dashboard.destroy();
      accounts.destroy();
      clipboard.clearTimers();
    },
  };
};

if (
  typeof document !== "undefined" &&
  document.getElementById("admin-page-root")
) {
  initAdminPage();
}
