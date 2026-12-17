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
