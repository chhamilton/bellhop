"""Unified `bellhop serve` HTTP server combining the Web Guide and Xtream API.

Both internal applications can share a single `aiohttp` listener (co-existing
without route collisions) OR bind dedicated ports / interfaces inside the same
asyncio event loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from bellhop import __version__
from bellhop.common.account_activity import (
  ACCOUNT_ACTIVITY_FILENAME,
  AccountActivityStore,
)
from bellhop.common.accounts import (
  LogoTheme,
  UserAccount,
  effective_logo_theme,
  normalize_upstream_host_key,
  select_pipeline_accounts,
)
from bellhop.common.api_contracts import (
  AdminLogStreamInfoDict,
  AdminStatusResponseDict,
  AdminTunerAccountDict,
  AdminUpstreamHealthDict,
  EpgStatusDict,
  TunerActiveInfoDict,
  UpstreamSubscriptionDict,
)
from bellhop.common.export_bundle import MultiExportBundleReader
from bellhop.common.http_utils import (
  ClientSessionFactory,
  create_web_app,
  default_session_factory,
  json_response,
  redact_url_secrets,
  resolve_bind_host,
  start_site,
)
from bellhop.common.ipc import ServeIpcServer, empty_admin_upstream_health
from bellhop.common.logging_utils import (
  LogStreamName,
  StreamDestination,
  inspect_log_streams,
)
from bellhop.common.mailer import (
  EmailSenderProtocol,
  MailerConfigError,
  SmtpConfig,
  SmtpMailer,
)
from bellhop.common.tuner_usage import (
  DEFAULT_HOST_MIN_GAP_SEC,
  TunerUsageSnapshot,
  TunerUsageTracker,
  UpstreamTunerInfo,
  summarize_tuner_usage,
)
from bellhop.config import (
  DEFAULT_SD_BASE_URL,
  AppConfig,
  ConfigManager,
)
from bellhop.epg.models import (
  DEFAULT_LINEUP_KEY,
  GuideChannelProto,
  GuideSnapshotProto,
  MultiGuideStoreProto,
)
from bellhop.epg.refresh import EpgRefreshService, EpgRefreshStatus
from bellhop.epg.sd_client import (
  SD_USER_AGENT,
  SchedulesDirectApiError,
  SchedulesDirectSession,
)
from bellhop.epg.sync import (
  ExportBundleGuideStore,
  build_epg_refresher_from_config,
)
from bellhop.epg.xmltv import build_passthrough_xmltv_url
from bellhop.logos import add_logo_routes, resolve_logo_url
from bellhop.scheduler import (
  EXIT_PIPELINE_LOCK_BUSY,
  AdminPipelineSnapshot,
  AlertManager,
  PipelineScheduler,
  SdProbeResult,
  UpstreamHealthMonitor,
  XtreamAccountProbeResult,
  inspect_admin_pipeline_status,
)
from bellhop.scheduler import (
  check_startup_data_freshness as check_startup_data_freshness,
)
from bellhop.scheduler.status import read_admin_last_run
from bellhop.web.auth import WebAuthConfig, WebAuthManager
from bellhop.web.server import WebGuideApp
from bellhop.web.store import LineupGuideStore
from bellhop.xtream.client import (
  DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
  XtreamAccountInfo,
  make_upstream_tuner_fetcher,
  upstream_tuner_to_account_info,
  validate_upstream_credentials,
)
from bellhop.xtream.server import (
  XtreamExportStore,
  XtreamPassthroughServer,
)

logger = logging.getLogger("bellhop.serve")

DEFAULT_SD_STATUS_TIMEOUT_SEC = 15.0
_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _resolve_guide_channel_logo(
  ch: GuideChannelProto, *, logo_base_url: str, logo_theme: LogoTheme
) -> str:
  """Select and absolutize dark or light logo URL for XMLTV `<icon>`."""
  raw_light = getattr(ch, "logo_light", "")
  light = raw_light if isinstance(raw_light, str) else ""
  dark = ch.logo
  selected = (
    (light or dark)
    if effective_logo_theme(logo_theme) == "light"
    else (dark or light)
  )
  return resolve_logo_url(selected, base_url=logo_base_url)


def _build_epg_providers(
  epg_refresher: EpgRefreshService,
  web_store: LineupGuideStore | None,
  headless_store: ExportBundleGuideStore | None,
) -> tuple[
  Callable[[str, str, LogoTheme], Awaitable[Iterator[bytes] | None]],
  Callable[[int, str, str, int, str], Awaitable[list[dict[str, Any]]]],
]:
  async def _provide_xmltv_chunks(
    lineup_key: str = DEFAULT_LINEUP_KEY,
    logo_base_url: str = "",
    logo_theme: LogoTheme = "dark",
  ) -> Iterator[bytes] | None:
    epg_refresher.trigger_background_if_needed(reason_prefix="xmltv")
    snap: GuideSnapshotProto
    if web_store is not None:
      snap = await web_store.async_get_snapshot(lineup_key=lineup_key)
    elif headless_store is not None:
      all_snaps = await asyncio.to_thread(headless_store.get_all_snapshots)
      snap = all_snaps.get(lineup_key) or next(iter(all_snaps.values()))
    else:
      snap = await asyncio.to_thread(epg_refresher.store.get_snapshot)
    now_epoch = epg_refresher.current_epoch()
    await asyncio.to_thread(epg_refresher.sync_external_if_needed, now_epoch)
    cov = epg_refresher.db.cached_coverage_stats(now_ts=now_epoch)
    if cov.active_programs == 0 and epg_refresher.db.db_path.is_file():
      cov = await asyncio.to_thread(
        epg_refresher.db.coverage_stats, now_ts=now_epoch
      )
    if cov.active_programs > 0:
      return epg_refresher.db.iter_xmltv_chunks(
        snap,
        logo_resolver=lambda ch: _resolve_guide_channel_logo(
          ch, logo_base_url=logo_base_url, logo_theme=logo_theme
        ),
      )
    return None

  async def _provide_short_epg(
    chno: int,
    epg_channel_id: str,
    language: str,
    limit: int,
    channel_id: str = "",
  ) -> list[dict[str, Any]]:
    epg_refresher.trigger_background_if_needed(reason_prefix="short_epg")
    now_epoch = epg_refresher.current_epoch()

    def _load_short() -> list[dict[str, Any]]:
      epg_refresher.sync_external_if_needed(now_epoch)
      return epg_refresher.db.query_xtream_epg_listings(
        channel_id=channel_id,
        chno=chno,
        epg_channel_id=epg_channel_id,
        language=language,
        now_ts=now_epoch,
        limit=limit,
      )

    return await asyncio.to_thread(_load_short)

  return _provide_xmltv_chunks, _provide_short_epg


def _make_email_sender_provider(
  mgr: ConfigManager,
) -> Callable[[], EmailSenderProtocol | None]:
  """Build a cached outbound mailer supplier keyed on `mgr.get().email`."""
  cached_email_cfg: SmtpConfig | None = None
  cached_mailer: SmtpMailer | None = None

  def _provider() -> EmailSenderProtocol | None:
    nonlocal cached_email_cfg, cached_mailer
    cur_cfg = mgr.get().email
    if not cur_cfg.enabled:
      return None
    try:
      cur_cfg.validate(require_enabled=True)
    except MailerConfigError:
      return None
    if cached_mailer is None or cached_email_cfg != cur_cfg:
      cached_email_cfg = cur_cfg
      cached_mailer = SmtpMailer(cur_cfg)
    return cached_mailer

  return _provider


def _build_admin_tuner_row(
  acct: UserAccount,
  snap: TunerUsageSnapshot,
  *,
  is_pipeline: bool,
  active_web: TunerActiveInfoDict | None,
) -> AdminTunerAccountDict:
  metrics = summarize_tuner_usage(
    snap, web_active_fallback=active_web is not None
  )
  web_channel, web_mode = WebGuideApp.format_active_web_channel(active_web)
  return {
    "account_id": acct.account_id,
    "email": acct.email,
    "is_pipeline": is_pipeline,
    "status": metrics.status,
    "active_connections": metrics.active_connections,
    "max_connections": metrics.max_connections,
    "free_slots": metrics.free_slots,
    "bellhop_web_active": metrics.bellhop_web_active,
    "validator_active": metrics.validator_active,
    "xtream_redirect_pending": metrics.xtream_redirect_pending,
    "external_active": metrics.external_active,
    "releasing": metrics.releasing,
    "web_channel": web_channel,
    "web_mode": web_mode,
    "upstream_fetched_at": metrics.fetched_at,
    "upstream_error": metrics.upstream_error,
  }


def _build_admin_status_provider(
  *,
  mgr: ConfigManager,
  scheduler: PipelineScheduler,
  tuner_usage: TunerUsageTracker,
  log_sources_provider: Callable[[], dict[LogStreamName, StreamDestination]],
  active_web_lookup: Callable[[str], TunerActiveInfoDict | None],
  upstream_health_provider: Callable[[AppConfig], AdminUpstreamHealthDict]
  | None = None,
) -> Callable[[bool], Awaitable[AdminStatusResponseDict]]:
  async def _admin_status_provider(
    force_refresh: bool,
  ) -> AdminStatusResponseDict:
    def _load_snapshot() -> tuple[
      AppConfig, AdminPipelineSnapshot, list[AdminLogStreamInfoDict]
    ]:
      cur = mgr.get()
      pipe_snap = inspect_admin_pipeline_status(cur, scheduler=scheduler)
      log_rows = inspect_log_streams(log_sources_provider())
      return cur, pipe_snap, log_rows

    cur, pipe_snap, log_rows = await asyncio.to_thread(_load_snapshot)
    snapshots = await asyncio.gather(
      *(
        tuner_usage.get_usage(
          cur.xtream.server_url,
          acct,
          purpose="status",
          force_refresh=force_refresh,
        )
        for acct in cur.accounts
      )
    )
    pipeline_ids = {
      a.account_id for a in select_pipeline_accounts(cur.accounts)
    }
    tuner_rows = [
      _build_admin_tuner_row(
        acct,
        snap,
        is_pipeline=(acct.account_id in pipeline_ids),
        active_web=active_web_lookup(acct.account_id),
      )
      for acct, snap in zip(cur.accounts, snapshots, strict=True)
    ]
    upstream_health = (
      upstream_health_provider(cur)
      if upstream_health_provider is not None
      else empty_admin_upstream_health()
    )
    return {
      "server_timestamp": int(time.time()),
      "version": __version__,
      "pipeline_lock": pipe_snap.pipeline_lock,
      "schedule": pipe_snap.schedule,
      "last_run": pipe_snap.last_run,
      "coverage": pipe_snap.coverage,
      "lineups": list(pipe_snap.lineups),
      "probing": pipe_snap.probing,
      "tuners": tuner_rows,
      "upstream_health": upstream_health,
      "logs": log_rows,
      "sync_supported": True,
    }

  return _admin_status_provider


def _make_sd_status_probe(
  *,
  tuner_usage: TunerUsageTracker,
  sd_base_url: str,
  session_factory: ClientSessionFactory | None,
) -> Callable[[AppConfig], Awaitable[SdProbeResult]]:
  """Build a rate-limited Schedules Direct `/status` probe callable."""
  factory = session_factory or default_session_factory

  async def _probe(cur_cfg: AppConfig) -> SdProbeResult:
    sd_raw = next(
      (
        lu.schedules_direct
        for lu in (cur_cfg.lineup, *cur_cfg.lineups.values())
        if lu.schedules_direct.has_credentials
      ),
      None,
    )
    if sd_raw is None:
      return SdProbeResult(configured=False, reachable=False)

    sd_sess = SchedulesDirectSession(
      username=sd_raw.username,
      password=sd_raw.password,
      base_url=sd_base_url,
      token_cache_path=cur_cfg.resolve_path(cur_cfg.cache_dir)
      / "sd_token.json",
    )
    timeout = aiohttp.ClientTimeout(total=DEFAULT_SD_STATUS_TIMEOUT_SEC)
    try:
      async with (
        tuner_usage.pace_host_request(sd_base_url),
        factory(
          timeout=timeout,
          headers={"User-Agent": SD_USER_AGENT},
        ) as client,
      ):
        snap = await sd_sess.fetch_status(client)
      return SdProbeResult(
        configured=True,
        reachable=True,
        online=snap.online,
        system_status=snap.system_status,
        system_message=snap.system_message,
        account_expires=snap.account_expires,
        lineup_count=snap.lineup_count,
      )
    except (
      SchedulesDirectApiError,
      aiohttp.ClientError,
      TimeoutError,
      OSError,
    ) as exc:
      safe_err = redact_url_secrets(
        f"{type(exc).__name__}: {exc}",
        secrets=cur_cfg.all_secrets(),
      )
      return SdProbeResult(
        configured=True,
        reachable=False,
        online=False,
        system_status="Unreachable",
        error=safe_err,
      )

  return _probe


class UnifiedServeServer:
  """aiohttp server hosting `WebGuideApp` and `XtreamPassthroughServer`.

  - When both servers resolve to the same `(bind_host, port)`, a single shared
    `aiohttp.web.Application` mounts both route sets without collisions.
  - When configured on different ports or bind addresses, each server starts
    its own `web.AppRunner` inside the same asyncio event loop.
  """

  def __init__(
    self,
    web_app: WebGuideApp | None,
    xtream_app: XtreamPassthroughServer,
    *,
    epg_refresher: EpgRefreshService | None = None,
    config_manager: ConfigManager | None = None,
    web_enabled: bool = True,
    web_host: str = "0.0.0.0",
    web_port: int = 8080,
    xtream_enabled: bool = True,
    xtream_host: str = "0.0.0.0",
    xtream_port: int = 8080,
    server_protocol: str = "http",
    separate_listeners: bool = False,
    logos_dir: Path | None = None,
    ipc_socket_path: Path | None = None,
    scheduler: PipelineScheduler | None = None,
    tuner_usage: TunerUsageTracker | None = None,
    alert_manager: AlertManager | None = None,
    health_monitor: UpstreamHealthMonitor | None = None,
  ) -> None:
    self.web_app: WebGuideApp | None = web_app
    self.xtream_app = xtream_app
    self.epg_refresher: EpgRefreshService | None = epg_refresher or (
      web_app.epg_refresher if web_app is not None else None
    )
    self.config_manager = config_manager
    self.web_enabled = web_enabled
    self.web_bind_host = resolve_bind_host(web_host)
    self.web_port = web_port
    self.xtream_enabled = xtream_enabled
    self.xtream_bind_host = resolve_bind_host(xtream_host)
    self.xtream_port = xtream_port
    self.server_protocol = server_protocol
    self._force_separate = separate_listeners
    self.logos_dir = logos_dir.resolve() if logos_dir is not None else None
    self.ipc_socket_path = ipc_socket_path
    self.scheduler: PipelineScheduler | None = scheduler
    self._tuner_usage = tuner_usage
    self.alert_manager: AlertManager | None = alert_manager
    self.health_monitor: UpstreamHealthMonitor | None = health_monitor

    self._runners: list[web.AppRunner] = []
    self._ipc_server: ServeIpcServer | None = None
    self._web_bound_port: int | None = None
    self._xtream_bound_port: int | None = None

  @classmethod
  def from_config(
    cls,
    config: AppConfig,
    *,
    config_manager: ConfigManager | None = None,
    session_factory: ClientSessionFactory | None = None,
    epg_session_factory: ClientSessionFactory | None = None,
    email_sender: EmailSenderProtocol | None = None,
    separate_listeners: bool = False,
    sd_base_url: str = DEFAULT_SD_BASE_URL,
  ) -> UnifiedServeServer:
    mgr = config_manager or ConfigManager(
      config.config_file, initial_config=config
    )
    xtream_dir = config.resolve_path(config.output.xtream_dir)
    cache_dir = config.resolve_path(config.cache_dir)
    logos_dir = config.logos_dir()

    def _accounts_provider() -> tuple[UserAccount, ...]:
      return mgr.get().accounts

    def _upstream_config_provider() -> tuple[str, str]:
      cur = mgr.get()
      return cur.xtream.server_url, cur.xtream.stream_format

    tuner_usage = TunerUsageTracker(
      config.tuner_usage_path(),
      upstream_fetcher=make_upstream_tuner_fetcher(
        timeout_sec=DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
        session_factory=session_factory,
      ),
      host_min_gap_sec=DEFAULT_HOST_MIN_GAP_SEC,
      auto_reconcile=True,
    )

    async def _provide_xtream_account(
      account: UserAccount,
    ) -> XtreamAccountInfo | None:
      server_url, _ = _upstream_config_provider()
      snap = await tuner_usage.get_usage(
        server_url, account, purpose="status", force_refresh=False
      )
      if snap.upstream is None:
        return None
      return upstream_tuner_to_account_info(
        account.upstream_username,
        snap.upstream,
        active_connections=snap.effective_active,
      )

    async def _fetch_web_upstream_subscription(
      account: UserAccount, force_refresh: bool
    ) -> UpstreamSubscriptionDict | None:
      server_url, _ = _upstream_config_provider()
      snap = await tuner_usage.get_usage(
        server_url, account, purpose="status", force_refresh=force_refresh
      )
      return snap.to_subscription_dict()

    def _fallback_xmltv_url_provider() -> str:
      return build_passthrough_xmltv_url(mgr.get(), redact_secret=False)

    email_sender_supplier = _make_email_sender_provider(mgr)

    alert_manager = AlertManager(
      mgr,
      email_sender=email_sender,
      email_sender_provider=None
      if email_sender is not None
      else email_sender_supplier,
    )

    async def _probe_xtream_for_health(
      server_url: str, account: UserAccount
    ) -> XtreamAccountProbeResult:
      host_label = normalize_upstream_host_key(server_url) or "upstream"
      snap = await tuner_usage.get_usage(
        server_url, account, purpose="status", force_refresh=True
      )
      if snap.upstream_error or snap.upstream is None:
        return XtreamAccountProbeResult(
          account_id=account.account_id,
          reachable=False,
          error=f"player_api.php request failed on {host_label}",
        )
      return XtreamAccountProbeResult(
        account_id=account.account_id,
        reachable=True,
        status=snap.upstream.status,
        exp_date=snap.upstream.exp_date,
      )

    health_monitor = UpstreamHealthMonitor(
      mgr,
      alert_manager,
      xtream_probe=_probe_xtream_for_health,
      sd_probe=_make_sd_status_probe(
        tuner_usage=tuner_usage,
        sd_base_url=sd_base_url,
        session_factory=epg_session_factory or session_factory,
      ),
    )

    async def _on_sync_outcome(
      cur_cfg: AppConfig, trigger: str, rc: int, err_tail: str
    ) -> None:
      if rc == 0:
        if trigger in {"scheduled", "manual"}:
          await alert_manager.resolve_incident(
            key="pipeline:scheduled_sync",
            title="Pipeline sync recovered",
            detail=f"Pipeline sync ({trigger}) completed successfully.",
          )
        return
      if rc == EXIT_PIPELINE_LOCK_BUSY or trigger != "scheduled":
        return
      last = await asyncio.to_thread(read_admin_last_run, cur_cfg)
      detail = (
        last["error"]
        or err_tail
        or f"Scheduled `bellhop run` exited with code {rc}."
      )
      await alert_manager.report_incident(
        key="pipeline:scheduled_sync",
        category="pipeline",
        severity="error",
        title="Scheduled pipeline sync failed",
        detail=detail,
      )

    epg_refresher_box: list[EpgRefreshService | None] = [None]

    async def _on_epg_refresh_outcome(
      succeeded: bool,
      err_message: str | None,
      consecutive_failures: int,
      status_snap: EpgStatusDict,
    ) -> None:
      if succeeded:
        await alert_manager.resolve_incident(
          key="epg:refresh",
          title="EPG guide refresh recovered",
          detail=(
            f"EPG refresh succeeded ({status_snap['active_program_count']} "
            f"active listings across {status_snap['channels_with_epg']} "
            "channels)."
          ),
        )
        return
      cur_cfg = await asyncio.to_thread(mgr.get)
      ref = epg_refresher_box[0]
      now_ts = ref.current_epoch() if ref is not None else time.time()
      max_stop = int(status_snap["max_stop_timestamp"] or 0)
      low_coverage = max_stop > 0 and (max_stop - now_ts) < (6.0 * 3600.0)
      if (
        consecutive_failures >= cur_cfg.alerts.epg_consecutive_failures
        or low_coverage
      ):
        cov_note = (
          " Remaining guide coverage is under 6h." if low_coverage else ""
        )
        await alert_manager.report_incident(
          key="epg:refresh",
          category="epg",
          severity="error",
          title="EPG guide refresh failing",
          detail=(
            f"EPG refresh failed {consecutive_failures} consecutive time(s)."
            f"{cov_note}\nLast error: {err_message or 'Unknown EPG error'}"
          ),
        )

    def _public_base_urls_provider() -> tuple[str, ...]:
      return tuple(mgr.get().serve.web.public_base_urls)

    scheduler = PipelineScheduler(mgr, on_sync_outcome=_on_sync_outcome)

    def _log_sources_provider() -> dict[LogStreamName, StreamDestination]:
      cur = mgr.get()
      return cur.logging.resolve_all_destinations(
        log_dir=cur.log_dir,
        project_root=cur.project_root,
      )

    shared_reader = MultiExportBundleReader(
      specs_provider=lambda: mgr.get().lineup_bundle_specs(),
      fallback_xmltv_url_provider=_fallback_xmltv_url_provider,
      extra_watched_files=(
        mgr.target_path,
        config.resolve_path(config.credentials_file),
      ),
      default_xtream_dir=xtream_dir,
    )
    xtream_store = XtreamExportStore(
      xtream_dir,
      multi_reader=shared_reader,
    )

    web_store: LineupGuideStore | None = None
    headless_store: ExportBundleGuideStore | None = None
    if config.serve.web.enabled:
      if not config.accounts:
        raise ValueError(
          "Web Guide login requires at least one configured account under "
          "`accounts:` in credentials.yaml."
        )
      web_store = LineupGuideStore(
        xtream_dir,
        multi_reader=shared_reader,
      )
      guide_store: MultiGuideStoreProto = web_store
      epg_enabled = True
    else:
      headless_store = ExportBundleGuideStore(
        xtream_dir,
        multi_reader=shared_reader,
      )
      guide_store = headless_store
      epg_enabled = config.serve.xtream.enabled

    epg_refresher = build_epg_refresher_from_config(
      config,
      guide_store,
      session_factory=epg_session_factory or session_factory,
      enabled=epg_enabled,
      sd_base_url=sd_base_url,
      xmltv_url_provider=_fallback_xmltv_url_provider,
      on_refresh_outcome=_on_epg_refresh_outcome,
    )
    epg_refresher_box[0] = epg_refresher

    provide_xmltv_chunks, provide_short_epg = _build_epg_providers(
      epg_refresher, web_store, headless_store
    )

    epg_active = epg_refresher.config.enabled and epg_refresher.is_configured
    account_activity = AccountActivityStore(
      cache_dir / ACCOUNT_ACTIVITY_FILENAME
    )

    def _record_xtream_redirect(account_id: str, label: str) -> None:
      now_ts = int(time.time())
      try:
        loop = asyncio.get_running_loop()
      except RuntimeError:
        account_activity.record_xtream_redirect(
          account_id, label, now_ts=now_ts
        )
        return
      loop.create_task(
        asyncio.to_thread(
          account_activity.record_xtream_redirect,
          account_id,
          label,
          now_ts=now_ts,
        )
      )

    xtream_app = XtreamPassthroughServer(
      xtream_store,
      accounts=config.accounts,
      accounts_provider=_accounts_provider,
      upstream_server_url=config.xtream.server_url,
      upstream_stream_format=config.xtream.stream_format,
      upstream_config_provider=_upstream_config_provider,
      upstream_account_provider=_provide_xtream_account,
      tuner_usage=tuner_usage,
      host=config.serve.xtream_host,
      port=config.serve.xtream_port,
      public_host=config.serve.xtream.public_host,
      public_port=config.serve.xtream.public_port,
      server_protocol=config.serve.xtream.server_protocol,
      trust_proxy_headers=config.serve.web.trust_proxy_headers,
      trusted_proxy_ips=config.serve.web.trusted_proxy_ips,
      logos_dir=logos_dir,
      epg_xmltv_chunks_provider=provide_xmltv_chunks if epg_active else None,
      epg_short_provider=provide_short_epg if epg_active else None,
      on_redirect=_record_xtream_redirect,
    )

    web_app: WebGuideApp | None = None
    if config.serve.web.enabled:
      assert web_store is not None
      web_auth = WebAuthManager(
        WebAuthConfig(
          accounts=config.accounts,
          accounts_provider=_accounts_provider,
          session_ttl_hours=config.serve.web.session_ttl_hours,
          secret_file=cache_dir / "session_secret.key",
        )
      )

      def _active_web_for(account_id: str) -> TunerActiveInfoDict | None:
        return (
          web_app.active_tuner_for(account_id) if web_app is not None else None
        )

      async def _validate_admin_upstream(
        username: str, password: str
      ) -> tuple[bool, UpstreamTunerInfo | None, str]:
        # Per-host pacing is applied by `admin_accounts.py` around this call.
        server_url, _fmt = _upstream_config_provider()
        return await validate_upstream_credentials(
          server_url,
          username,
          password,
          timeout_sec=DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
          session_factory=session_factory,
        )

      admin_status_provider = _build_admin_status_provider(
        mgr=mgr,
        scheduler=scheduler,
        tuner_usage=tuner_usage,
        log_sources_provider=_log_sources_provider,
        active_web_lookup=_active_web_for,
        upstream_health_provider=lambda cur_cfg: health_monitor.snapshot(
          cfg=cur_cfg
        ),
      )

      async def _run_manual_health_check() -> AdminUpstreamHealthDict:
        return await health_monitor.run_check_now(
          trigger="manual", allow_confirm_delay=False
        )

      web_app = WebGuideApp(
        web_store,
        settle_sec=max(0, config.serve.web.settle_ms) / 1000.0,
        session_factory=session_factory,
        epg_refresher=epg_refresher,
        auth=web_auth,
        trust_proxy_headers=config.serve.web.trust_proxy_headers,
        trusted_proxy_ips=config.serve.web.trusted_proxy_ips,
        upstream_server_url=config.xtream.server_url,
        upstream_stream_format=config.xtream.stream_format,
        upstream_config_provider=_upstream_config_provider,
        xtream_api_enabled=config.serve.xtream.enabled,
        player_base_url_provider=xtream_app.format_public_base_url,
        password_changer=mgr.change_account_web_password,
        password_resetter=mgr.set_account_web_password,
        stream_creds_regenerator=mgr.regenerate_account_stream_credentials,
        account_lineup_setter=mgr.set_account_xtream_lineup,
        account_logo_theme_setter=mgr.set_account_logo_theme,
        account_prefix_setter=mgr.set_account_prefix_channel_numbers,
        account_activity=account_activity,
        admin_account_creator=mgr.create_account,
        admin_account_updater=mgr.update_account,
        admin_account_deleter=mgr.delete_account,
        admin_invite_lock_rotator=mgr.rotate_invite_lock_password,
        admin_upstream_validator=_validate_admin_upstream,
        upstream_account_provider=_fetch_web_upstream_subscription,
        tuner_usage=tuner_usage,
        logos_dir=logos_dir,
        email_sender=email_sender,
        email_sender_provider=None
        if email_sender is not None
        else email_sender_supplier,
        public_base_urls=config.serve.web.public_base_urls,
        public_base_urls_provider=_public_base_urls_provider,
        log_sources_provider=_log_sources_provider,
        admin_status_provider=admin_status_provider,
        admin_sync_trigger=scheduler.trigger_manual_run,
        admin_rescan_failed_trigger=scheduler.trigger_failed_rescan,
        playback_failover_handler=scheduler.trigger_playback_failover,
        admin_rescan_handler=scheduler.trigger_channel_rescan,
        admin_health_check_handler=_run_manual_health_check,
        server_protocol=config.serve.xtream.server_protocol,
      )

    return cls(
      web_app,
      xtream_app,
      epg_refresher=epg_refresher,
      config_manager=mgr,
      web_enabled=config.serve.web.enabled,
      web_host=config.serve.web_host,
      web_port=config.serve.web_port,
      xtream_enabled=config.serve.xtream.enabled,
      xtream_host=config.serve.xtream_host,
      xtream_port=config.serve.xtream_port,
      server_protocol=config.serve.xtream.server_protocol,
      separate_listeners=separate_listeners,
      logos_dir=logos_dir,
      ipc_socket_path=config.serve_socket_path(),
      scheduler=scheduler,
      tuner_usage=tuner_usage,
      alert_manager=alert_manager,
      health_monitor=health_monitor,
    )

  @property
  def shared_listener(self) -> bool:
    return (
      not self._force_separate
      and self.web_enabled
      and self.xtream_enabled
      and self.web_bind_host == self.xtream_bind_host
      and self.web_port == self.xtream_port
    )

  @property
  def web_bound_port(self) -> int:
    return (
      self._web_bound_port
      if self._web_bound_port is not None
      else self.web_port
    )

  @property
  def xtream_bound_port(self) -> int:
    return (
      self._xtream_bound_port
      if self._xtream_bound_port is not None
      else self.xtream_port
    )

  @property
  def bound_port(self) -> int:
    """Primary bound port (convenience property when sharing one listener)."""
    if self.web_enabled:
      return self.web_bound_port
    return self.xtream_bound_port

  @property
  def bind_host(self) -> str:
    return self.web_bind_host if self.web_enabled else self.xtream_bind_host

  @property
  def port(self) -> int:
    return self.web_port if self.web_enabled else self.xtream_port

  @property
  def web_auth_enabled(self) -> bool:
    return bool(
      self.web_enabled
      and self.web_app is not None
      and self.web_app.auth is not None
      and self.web_app.auth.enabled
    )

  @property
  def xtream_auth_configured(self) -> bool:
    return self.xtream_enabled and self.xtream_app.auth_configured

  def _build_listener_app(
    self, *, serve_web: bool, serve_xtream: bool
  ) -> web.Application:
    ip_resolver = (
      self.web_app.resolve_client_ip
      if (serve_web and self.web_app is not None)
      else self.xtream_app.resolve_client_ip
    )
    app = create_web_app(client_ip_resolver=ip_resolver)
    app.router.add_get(
      "/health",
      self._make_health_handler(serve_web=serve_web, serve_xtream=serve_xtream),
    )
    if serve_web and self.web_app is not None:
      self.web_app.add_routes(app)
    if serve_xtream:
      self.xtream_app.add_routes(app, include_health=False)
    if self.logos_dir is not None:
      add_logo_routes(app, self.logos_dir)
    return app

  def _primary_web_updated_at(
    self, snapshots: Mapping[str, Any] | None
  ) -> float:
    if not snapshots or not self.web_enabled or self.web_app is None:
      return 0.0
    default_key = self.web_app.store.default_lineup_key()
    primary = snapshots.get(default_key) or next(iter(snapshots.values()))
    return float(primary.loaded_at)

  async def reload_from_disk(
    self,
    *,
    source: str = "ipc",
    phases: Sequence[str] = (),
    lineups: Sequence[str] = (),
  ) -> dict[str, Any]:
    """Reload configuration, export bundles, and SQLite EPG state from disk."""
    _ = lineups
    if self.config_manager is not None:
      await asyncio.to_thread(self.config_manager.get)
    if self._tuner_usage is not None:
      self._tuner_usage.invalidate_upstream()

    lineup_updated_at = 0.0
    reloaded_lineups: list[str] = []

    if self.web_enabled and self.web_app is not None:
      web_snaps = await asyncio.to_thread(
        self.web_app.store.get_all_snapshots, force_reload=True
      )
      reloaded_lineups = list(web_snaps.keys())
      lineup_updated_at = self._primary_web_updated_at(web_snaps)

    xt_snaps = await asyncio.to_thread(
      self.xtream_app.store.get_all_snapshots, force_reload=True
    )
    if not reloaded_lineups:
      reloaded_lineups = list(xt_snaps.keys())
    if lineup_updated_at <= 0.0 and xt_snaps:
      lineup_updated_at = next(iter(xt_snaps.values())).loaded_at

    epg_programs = 0
    epg_active_programs = 0
    if self.epg_refresher is not None:
      if not self.web_enabled and isinstance(
        self.epg_refresher.store, MultiGuideStoreProto
      ):
        await asyncio.to_thread(
          self.epg_refresher.store.get_all_snapshots, force_reload=True
        )
      now_ts = int(self.epg_refresher.current_epoch())
      await asyncio.to_thread(
        self.epg_refresher.sync_external_if_needed, now_ts
      )
      if self.web_enabled and self.web_app is not None:
        refreshed_ts = self._primary_web_updated_at(
          self.web_app.store.cached_snapshots()
        )
        if refreshed_ts > 0.0:
          lineup_updated_at = refreshed_ts
      self.epg_refresher.trigger_background_if_needed(
        reason_prefix="ipc_reload"
      )
      epg_st = self.epg_refresher.status_dict(now_ts=now_ts)
      epg_programs = int(epg_st["program_count"])
      epg_active_programs = int(epg_st["active_program_count"])

    logger.info(
      "IPC reload from %s completed (lineups=%s, epg_programs=%d, phases=%s).",
      source,
      ",".join(reloaded_lineups) or "default",
      epg_programs,
      ",".join(phases) or "none",
    )
    return {
      "ok": True,
      "op": "reload",
      "reloaded_lineups": reloaded_lineups,
      "epg_programs": epg_programs,
      "epg_active_programs": epg_active_programs,
      "lineup_updated_at": lineup_updated_at,
    }

  async def _handle_ipc_request(
    self, payload: dict[str, Any]
  ) -> dict[str, Any]:
    op = str(payload.get("op") or "").strip().lower()
    if op == "reload":
      source = str(payload.get("source") or "ipc")
      raw_phases = payload.get("phases")
      raw_lineups = payload.get("lineups")
      phases = (
        [str(p) for p in raw_phases] if isinstance(raw_phases, list) else []
      )
      lineups = (
        [str(k) for k in raw_lineups] if isinstance(raw_lineups, list) else []
      )
      return await self.reload_from_disk(
        source=source, phases=phases, lineups=lineups
      )
    return {"ok": False, "error": f"Unsupported IPC operation {op!r}."}

  async def start(self) -> UnifiedServeServer:
    if not self.web_enabled and not self.xtream_enabled:
      raise ValueError(
        "At least one of `serve.web.enabled` or `serve.xtream.enabled` must be true."
      )

    if self.config_manager is not None:
      cfg = await asyncio.to_thread(self.config_manager.get)
      for warning in await asyncio.to_thread(check_startup_data_freshness, cfg):
        logger.warning("%s", warning)

    if self.alert_manager is not None:
      await self.alert_manager.load()

    if self.web_enabled and self.web_app is not None:
      await self.web_app.startup()
    elif self.epg_refresher is not None and self.epg_refresher.config.enabled:
      await self.epg_refresher.start()

    self._runners = []
    if self.shared_listener:
      app = self._build_listener_app(serve_web=True, serve_xtream=True)
      runner, bound = await start_site(app, self.web_bind_host, self.web_port)
      self._runners.append(runner)
      self._web_bound_port = bound
      self._xtream_bound_port = bound
      self.web_port = bound
      self.xtream_port = bound
      self.xtream_app.port = bound
      logger.info(
        "Bellhop server listening on %s:%d (Web Guide + Xtream API).",
        self.web_bind_host,
        bound,
      )
    else:
      if self.web_enabled:
        web_only = self._build_listener_app(serve_web=True, serve_xtream=False)
        web_runner, web_bound = await start_site(
          web_only, self.web_bind_host, self.web_port
        )
        self._runners.append(web_runner)
        self._web_bound_port = web_bound
        self.web_port = web_bound
        logger.info(
          "Bellhop Web Guide listening on %s:%d.", self.web_bind_host, web_bound
        )

      if self.xtream_enabled:
        xt_only = self._build_listener_app(serve_web=False, serve_xtream=True)
        xt_runner, xt_bound = await start_site(
          xt_only, self.xtream_bind_host, self.xtream_port
        )
        self._runners.append(xt_runner)
        self._xtream_bound_port = xt_bound
        self.xtream_port = xt_bound
        self.xtream_app.port = xt_bound
        logger.info(
          "Bellhop Xtream API listening on %s:%d.",
          self.xtream_bind_host,
          xt_bound,
        )

    if self.ipc_socket_path is not None:
      ipc_srv = ServeIpcServer(self.ipc_socket_path, self._handle_ipc_request)
      if await ipc_srv.start():
        self._ipc_server = ipc_srv
        logger.info("Bellhop IPC socket listening at %s.", self.ipc_socket_path)

    if self.scheduler is not None:
      await self.scheduler.start()
    if self.health_monitor is not None:
      await self.health_monitor.start()

    return self

  async def stop(self) -> None:
    if self.health_monitor is not None:
      await self.health_monitor.stop()
    if self.scheduler is not None:
      await self.scheduler.stop()
    if self._ipc_server is not None:
      ipc_srv = self._ipc_server
      self._ipc_server = None
      await ipc_srv.stop()
    runners = list(self._runners)
    self._runners = []
    self._web_bound_port = None
    self._xtream_bound_port = None
    for runner in runners:
      await runner.cleanup()
    if self.web_enabled and self.web_app is not None:
      await self.web_app.shutdown()
    elif self.epg_refresher is not None:
      await self.epg_refresher.stop()
    if self._tuner_usage is not None:
      await self._tuner_usage.close()
    if runners:
      logger.info("Bellhop server stopped.")

  async def serve_forever(self) -> None:
    await self.start()
    try:
      await asyncio.Event().wait()
    finally:
      await self.stop()

  def _make_health_handler(
    self, *, serve_web: bool, serve_xtream: bool
  ) -> _Handler:
    async def _handle_health(request: web.Request) -> web.StreamResponse:
      session = (
        self.web_app.session_for(request)
        if self.web_enabled and self.web_app is not None
        else None
      )
      is_authed = session is not None
      epg_st = (
        self.epg_refresher.status_dict()
        if self.epg_refresher is not None
        else EpgRefreshStatus.disabled().to_dict()
      )
      if self.web_enabled and self.web_app is not None:
        snap = await self.web_app.store.async_get_snapshot()
        lineup_id = snap.lineup_id
        provider = snap.provider
        market = snap.market
        channel_count = len(snap.channels)
        category_count = len(snap.categories)
        active_tuner = (
          self.web_app.active_tuner_for(session.account_id)
          if session is not None
          else None
        )
      else:
        xt_snap = await self.xtream_app.store.async_get_snapshot()
        lineup_id = xt_snap.lineup_id
        provider = xt_snap.provider
        market = xt_snap.market
        channel_count = len(xt_snap.streams)
        category_count = len(xt_snap.categories)
        active_tuner = None

      payload: dict[str, Any] = {
        "status": "ok",
        "channel_count": channel_count,
        "category_count": category_count,
        "epg_program_count": epg_st["program_count"],
        "epg_active_program_count": epg_st["active_program_count"],
        "web_guide_enabled": serve_web,
        "web_auth_enabled": serve_web and self.web_auth_enabled,
        "xtream_api_enabled": serve_xtream and self.xtream_auth_configured,
        "shared_listener": self.shared_listener,
        "active_tuner": active_tuner,
      }
      if is_authed:
        payload["lineup_id"] = lineup_id
        payload["provider"] = provider
        payload["market"] = market
      return json_response(payload)

    return _handle_health
