/**
 * AUTO-GENERATED FILE — DO NOT EDIT DIRECTLY.
 *
 * Generated from Python `TypedDict` definitions in
 * `src/bellhop/common/api_contracts.py` via `render_typescript_api_contracts()`.
 */

interface LineupOption {
  key: string;
  label: string;
  lineup_id: string;
  provider: string;
  market: string;
  channel_count: number;
  is_default: boolean;
}

interface LineupMeta {
  lineup_id: string;
  provider: string;
  market: string;
  postal_prefix: string;
  timezone: string;
  lineup_updated_at: number;
  total_channels: number;
  category_channels: number;
  filtered_channels: number;
}

interface GuideCategory {
  category_id: string;
  category_name: string;
  channel_count: number;
}

interface ProgramItem {
  title: string;
  start_timestamp: number;
  stop_timestamp: number;
  id?: string;
  channel_id?: string;
  sub_title?: string;
  description?: string;
  category?: string;
  episode_num?: string;
  air_date?: string;
  rating?: string;
  is_new?: boolean;
  is_live_airing?: boolean;
  progress_pct?: number;
  is_live?: boolean;
}

interface PublicChannel {
  channel_id: string;
  chno: number;
  channel_number: string;
  sd_chno: number | null;
  name: string;
  callsign: string | null;
  logo: string;
  logo_light: string;
  category_id: string;
  category_name: string;
  language: string;
  quality_tier: string;
  epg_channel_id: string;
  is_duplicate: boolean;
  stream_id: number;
  stream_url: string;
  hls_url: string;
  now_playing: ProgramItem | null;
  up_next: ProgramItem | null;
  schedule: ProgramItem[];
}

interface MissingChannel {
  chno: number;
  channel_number: string;
  name: string;
  callsign: string | null;
  status: string;
  reason: string;
  channel_id?: string;
}

interface EpgStatus {
  enabled: boolean;
  configured: boolean;
  refreshing: boolean;
  state: string;
  last_updated: number | null;
  last_attempt: number | null;
  last_reason: string;
  last_error: string | null;
  program_count: number;
  active_program_count: number;
  channels_with_epg: number;
  max_stop_timestamp: number;
  refresh_hours: number | null;
}

interface TunerActiveInfo {
  session_id: number;
  channel_id: string;
  chno: number;
  channel_name: string;
  mode: string;
  uptime_sec: number;
}

interface LineupApiResponse {
  server_timestamp: number;
  active_lineup: string;
  available_lineups: LineupOption[];
  lineup: LineupMeta;
  epg_status: EpgStatus;
  categories: GuideCategory[];
  channels: PublicChannel[];
  missing_channels: MissingChannel[];
}

interface HealthApiResponse {
  status: string;
  active_lineup: string;
  lineup_id: string;
  provider: string;
  market: string;
  lineup_updated_at: number;
  channel_count: number;
  category_count: number;
  epg_program_count: number;
  epg_active_program_count: number;
  epg_status: EpgStatus;
  active_tuner: TunerActiveInfo | null;
  auth_required: boolean;
}

interface AuthStatusResponse {
  auth_required: boolean;
  authenticated: boolean;
  account_id: string | null;
  email: string | null;
  expires_at: number | null;
}

interface ChannelEpgResponse {
  channel_id: string;
  chno: number;
  channel_number: string;
  name: string;
  epg_channel_id: string;
  programs: ProgramItem[];
}

interface PlayerUrls {
  xtream_server_url: string;
  m3u_url: string;
  m3u_hls_url: string;
  xmltv_url: string;
}

interface UpstreamSubscription {
  status: string;
  exp_date: string | null;
  is_trial: boolean;
  active_connections: number;
  max_connections: number;
  releasing?: boolean;
}

interface AccountInfoResponse {
  account_id: string;
  email: string;
  is_admin: boolean;
  xtream_username: string;
  xtream_password: string;
  xtream_lineup: string | null;
  effective_xtream_lineup: string;
  xtream_logo_theme: string | null;
  effective_xtream_logo_theme: string;
  xtream_prefix_channel_numbers: boolean | null;
  effective_xtream_prefix_channel_numbers: boolean;
  available_lineups: LineupOption[];
  player_urls: PlayerUrls;
  upstream_subscription: UpstreamSubscription | null;
}

interface AdminLogStreamInfo {
  stream: string;
  available: boolean;
  source: string;
  label: string;
  message: string;
}

interface AdminLogResponse {
  stream: string;
  streams: AdminLogStreamInfo[];
  available: boolean;
  source: string;
  label: string;
  content: string;
  truncated: boolean;
  total_bytes: number;
  returned_bytes: number;
  line_count: number;
  modified_at: number | null;
  message: string;
}

interface AdminPipelineLock {
  locked: boolean;
  pid: number | null;
  started_at: string | null;
  phases: string[];
}

interface AdminSchedule {
  enabled: boolean;
  time: string;
  timezone: string | null;
  next_run_at: number | null;
  due_reasons: string[];
  sync_in_progress: boolean;
}

interface AdminLastRun {
  has_run: boolean;
  status: string;
  trigger: string;
  started_at: string | null;
  finished_at: string | null;
  duration_sec: number | null;
  executed_phases: string[];
  skipped_phases: string[];
  new_channels: number;
  changed_channels: number;
  unchanged_channels: number;
  removed_channels: number;
  probed_streams: number;
  probed_ok: number;
  probed_failed: number;
  validation_due: number;
  validation_skipped_reason: string | null;
  error: string | null;
}

interface AdminLineupHealth {
  key: string;
  label: string;
  lineup_id: string;
  total_channels: number;
  active_channels: number;
  failed_validation: number;
  unmatched: number;
  coverage_percent: number;
  total_stations: number;
  active_stations: number;
  failed_stations: number;
  unmatched_stations: number;
  active_feeds: number;
  failed_feeds: number;
  matched_streams: number;
  healthy_streams: number;
  failed_streams: number;
  unprobed_streams: number;
  generated_at: string | null;
}

interface AdminGlobalCoverage {
  total_slots: number;
  active_slots: number;
  failed_slots: number;
  unmatched_slots: number;
  slot_coverage_percent: number;
  total_stations: number;
  active_stations: number;
  failed_stations: number;
  unmatched_stations: number;
  station_coverage_percent: number;
  active_feeds: number;
  failed_feeds: number;
  raw_catalog_streams: number;
  matched_streams: number;
  healthy_streams: number;
  failed_streams: number;
  unprobed_streams: number;
}

interface AdminProbingHealth {
  validation_enabled: boolean;
  total_candidate_streams: number;
  validated_ok: number;
  validated_failed: number;
  unprobed: number;
  due_now: number;
}

interface AdminTunerAccount {
  account_id: string;
  email: string;
  is_pipeline: boolean;
  status: string;
  active_connections: number;
  max_connections: number;
  free_slots: number;
  bellhop_web_active: number;
  validator_active: number;
  xtream_redirect_pending: number;
  external_active: number;
  releasing: boolean;
  web_channel: string | null;
  web_mode: string | null;
  upstream_fetched_at: number | null;
  upstream_error: boolean;
}

interface AdminUpstreamServiceHealth {
  id: string;
  kind: string;
  name: string;
  target: string;
  status: string;
  summary: string;
  detail: string;
  checked_at: number | null;
}

interface AdminActiveAlert {
  key: string;
  category: string;
  severity: string;
  title: string;
  detail: string;
  first_seen_at: number;
  last_seen_at: number;
  last_sent_at: number | null;
  pending_delivery: boolean;
}

interface AdminUpstreamHealth {
  enabled: boolean;
  alerts_enabled: boolean;
  email_configured: boolean;
  interval_minutes: number;
  checking: boolean;
  last_checked_at: number | null;
  services: AdminUpstreamServiceHealth[];
  active_alerts: AdminActiveAlert[];
}

interface AdminHealthCheckResponse {
  ok: boolean;
  upstream_health: AdminUpstreamHealth;
  message: string;
}

interface AdminStatusResponse {
  server_timestamp: number;
  version: string;
  pipeline_lock: AdminPipelineLock;
  schedule: AdminSchedule;
  last_run: AdminLastRun;
  coverage: AdminGlobalCoverage;
  lineups: AdminLineupHealth[];
  probing: AdminProbingHealth;
  tuners: AdminTunerAccount[];
  upstream_health: AdminUpstreamHealth;
  logs: AdminLogStreamInfo[];
  sync_supported: boolean;
}

interface AdminSyncTriggerResponse {
  ok: boolean;
  started: boolean;
  message: string;
}

interface AdminChannelRescanResponse {
  ok: boolean;
  channel_id: string;
  started: boolean;
  status: string;
  probed_streams: number;
  probed_ok: number;
  probed_failed: number;
  previous_stream_id: number | null;
  selected_stream_id: number | null;
  changed: boolean;
  message: string;
}

interface PasswordChangeResponse {
  ok: boolean;
  email: string;
}

interface ForgotPasswordResponse {
  ok: boolean;
  message: string;
}

interface ResetPasswordResponse {
  ok: boolean;
  authenticated: boolean;
  account_id: string;
  email: string;
  expires_at: number;
}

interface AdminAccount {
  account_id: string;
  email: string;
  is_admin: boolean;
  is_self: boolean;
  can_delete: boolean;
  delete_blocked_reason: string | null;
  can_demote: boolean;
  xtream_username: string;
  upstream_username: string;
  xtream_lineup: string | null;
  effective_xtream_lineup: string;
  xtream_logo_theme: string | null;
  effective_xtream_logo_theme: string;
  xtream_prefix_channel_numbers: boolean | null;
  effective_xtream_prefix_channel_numbers: boolean;
  upstream_status: string;
  upstream_validity: string;
  upstream_exp_date: string | null;
  upstream_is_trial: boolean;
  upstream_fetched_at: number | null;
  upstream_error: boolean;
  active_connections: number;
  max_connections: number;
  free_slots: number;
  bellhop_web_active: number;
  validator_active: number;
  xtream_redirect_pending: number;
  external_active: number;
  releasing: boolean;
  web_channel: string | null;
  web_mode: string | null;
  last_login_at: number | null;
  invite_pending: boolean;
  invite_sent_at: number | null;
  invite_expires_at: number | null;
  invite_expired: boolean;
  last_xtream_channel: string | null;
  last_xtream_at: number | null;
}

interface AdminAccountsListResponse {
  server_timestamp: number;
  writable: boolean;
  email_configured: boolean;
  invite_ttl_sec: number;
  upstream_server_url: string;
  available_lineups: LineupOption[];
  accounts: AdminAccount[];
}

interface AdminValidateUpstreamResponse {
  ok: boolean;
  valid: boolean;
  duplicate: boolean;
  duplicate_account_id: string | null;
  status: string;
  validity: string;
  exp_date: string | null;
  is_trial: boolean;
  active_connections: number;
  max_connections: number;
  message: string;
}

interface AdminInviteDelivery {
  invite_url: string;
  invite_sent_at: number;
  invite_expires_at: number;
  email_status: string;
  email_error: string | null;
}

interface AdminAccountCreateResponse {
  ok: boolean;
  account: AdminAccount;
  invite: AdminInviteDelivery;
}

interface AdminAccountMutationResponse {
  ok: boolean;
  account: AdminAccount;
}

interface AdminAccountResendInviteResponse {
  ok: boolean;
  account: AdminAccount;
  invite: AdminInviteDelivery;
}

interface AdminAccountRevealResponse {
  ok: boolean;
  account_id: string;
  field: string;
  value: string;
}

interface AdminAccountDeleteResponse {
  ok: boolean;
  account_id: string;
}

interface AdminAccountResetEmailResponse {
  ok: boolean;
  account_id: string;
  email: string;
  email_status: string;
  message: string;
}
