"""Single-source-of-truth HTTP JSON contracts, JSON Schema, and TS codegen.

Defines the wire `TypedDict` schemas shared across `bellhop.web`, `bellhop.epg`,
and `bellhop.pipeline`, generates
`src/bellhop/web/frontend/api_contracts.d.ts`, emits Draft 2020-12 JSON
Schemas, and validates live HTTP responses against those schemas in tests.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from typing import (
  Any,
  TypedDict,
  Union,
  get_args,
  get_origin,
  get_type_hints,
)


class _ProgramItemRequiredDict(TypedDict):
  title: str
  start_timestamp: int
  stop_timestamp: int


class ProgramItemDict(_ProgramItemRequiredDict, total=False):
  """Program schedule entry in `/api/lineup` and `/api/epg/<channel_id>`."""

  id: str
  channel_id: str
  sub_title: str
  description: str
  category: str
  episode_num: str
  air_date: str
  rating: str
  is_new: bool
  is_live_airing: bool
  progress_pct: float
  is_live: bool


class GuideCategoryDict(TypedDict):
  """Serialized lineup category returned in `/api/lineup`."""

  category_id: str
  category_name: str
  channel_count: int


class PublicChannelDict(TypedDict):
  """Browser-safe channel payload returned in `/api/lineup`."""

  channel_id: str
  chno: int
  channel_number: str
  sd_chno: int | None
  name: str
  callsign: str | None
  logo: str
  logo_light: str
  category_id: str
  category_name: str
  language: str
  quality_tier: str
  epg_channel_id: str
  is_duplicate: bool
  stream_id: int
  stream_url: str
  hls_url: str
  now_playing: ProgramItemDict | None
  up_next: ProgramItemDict | None
  schedule: list[ProgramItemDict]


class _MissingChannelRequiredDict(TypedDict):
  chno: int
  channel_number: str
  name: str
  callsign: str | None
  status: str
  reason: str


class MissingChannelDict(_MissingChannelRequiredDict, total=False):
  """Unavailable lineup slot surfaced in the Web Guide Full Lineup view."""

  channel_id: str


class LineupOptionDict(TypedDict):
  """Summary metadata for one configured TV lineup option."""

  key: str
  label: str
  lineup_id: str
  provider: str
  market: str
  channel_count: int
  is_default: bool


class EpgStatusDict(TypedDict):
  """EPG refresh and coverage telemetry in `/api/lineup` and `/api/health`."""

  enabled: bool
  configured: bool
  refreshing: bool
  state: str
  last_updated: float | None
  last_attempt: float | None
  last_reason: str
  last_error: str | None
  program_count: int
  active_program_count: int
  channels_with_epg: int
  max_stop_timestamp: int
  refresh_hours: float | None


class LineupMetaDict(TypedDict):
  """Lineup summary block returned inside `GET /api/lineup`."""

  lineup_id: str
  provider: str
  market: str
  postal_prefix: str
  timezone: str
  lineup_updated_at: float
  total_channels: int
  category_channels: int
  filtered_channels: int


class LineupApiResponseDict(TypedDict):
  """Top-level response payload for `GET /api/lineup`."""

  server_timestamp: int
  active_lineup: str
  available_lineups: list[LineupOptionDict]
  lineup: LineupMetaDict
  epg_status: EpgStatusDict
  categories: list[GuideCategoryDict]
  channels: list[PublicChannelDict]
  missing_channels: list[MissingChannelDict]


class TunerActiveInfoDict(TypedDict):
  """Active single-tuner relay session telemetry exposed on `/api/health`."""

  session_id: int
  channel_id: str
  chno: int
  channel_name: str
  mode: str
  uptime_sec: float


class HealthApiResponseDict(TypedDict):
  """Response payload for `GET /api/health`."""

  status: str
  active_lineup: str
  lineup_id: str
  provider: str
  market: str
  lineup_updated_at: float
  channel_count: int
  category_count: int
  epg_program_count: int
  epg_active_program_count: int
  epg_status: EpgStatusDict
  active_tuner: TunerActiveInfoDict | None
  auth_required: bool


class AuthStatusResponseDict(TypedDict):
  """Response payload for `GET /api/auth/status`."""

  auth_required: bool
  authenticated: bool
  account_id: str | None
  email: str | None
  expires_at: int | None


class ChannelEpgResponseDict(TypedDict):
  """Response payload for `GET /api/epg/<channel_id>`."""

  channel_id: str
  chno: int
  channel_number: str
  name: str
  epg_channel_id: str
  programs: list[ProgramItemDict]


class PlayerUrlsDict(TypedDict):
  """Ready-to-paste external IPTV player URLs scoped to the signed-in user."""

  xtream_server_url: str
  m3u_url: str
  m3u_hls_url: str
  xmltv_url: str


class _UpstreamSubscriptionRequiredDict(TypedDict):
  status: str
  exp_date: str | None
  is_trial: bool
  active_connections: int
  max_connections: int


class UpstreamSubscriptionDict(_UpstreamSubscriptionRequiredDict, total=False):
  """Upstream provider subscription & expiry metadata (secrets omitted)."""

  releasing: bool


class AccountInfoResponseDict(TypedDict):
  """Self-service account & external player setup payload (`/api/account`)."""

  account_id: str
  email: str
  is_admin: bool
  xtream_username: str
  xtream_password: str
  xtream_lineup: str | None
  effective_xtream_lineup: str
  xtream_logo_theme: str | None
  effective_xtream_logo_theme: str
  xtream_prefix_channel_numbers: bool | None
  effective_xtream_prefix_channel_numbers: bool
  available_lineups: list[LineupOptionDict]
  player_urls: PlayerUrlsDict
  upstream_subscription: UpstreamSubscriptionDict | None


class AdminLogStreamInfoDict(TypedDict):
  """Availability metadata for one Bellhop logging stream."""

  stream: str
  available: bool
  source: str
  label: str
  message: str


class AdminLogResponseDict(TypedDict):
  """Admin-only log tail snapshot payload (`/api/admin/logs/{stream}`)."""

  stream: str
  streams: list[AdminLogStreamInfoDict]
  available: bool
  source: str
  label: str
  content: str
  truncated: bool
  total_bytes: int
  returned_bytes: int
  line_count: int
  modified_at: float | None
  message: str


class AdminPipelineLockDict(TypedDict):
  """Non-destructive status snapshot of `state/pipeline.lock`."""

  locked: bool
  pid: int | None
  started_at: str | None
  phases: list[str]


class AdminScheduleDict(TypedDict):
  """Scheduler configuration, next-run timestamp, and due cache reasons."""

  enabled: bool
  time: str
  timezone: str | None
  next_run_at: float | None
  due_reasons: list[str]
  sync_in_progress: bool


class AdminLastRunDict(TypedDict):
  """Summary of the latest pipeline sync execution (`state/last_run.json`)."""

  has_run: bool
  status: str
  trigger: str
  started_at: str | None
  finished_at: str | None
  duration_sec: float | None
  executed_phases: list[str]
  skipped_phases: list[str]
  new_channels: int
  changed_channels: int
  unchanged_channels: int
  removed_channels: int
  probed_streams: int
  probed_ok: int
  probed_failed: int
  validation_due: int
  validation_skipped_reason: str | None
  error: str | None


class AdminLineupHealthDict(TypedDict):
  """Per-lineup slots, stations, feeds, & streams coverage counters."""

  key: str
  label: str
  lineup_id: str
  total_channels: int
  active_channels: int
  failed_validation: int
  unmatched: int
  coverage_percent: float
  total_stations: int
  active_stations: int
  failed_stations: int
  unmatched_stations: int
  active_feeds: int
  failed_feeds: int
  matched_streams: int
  healthy_streams: int
  failed_streams: int
  unprobed_streams: int
  generated_at: str | None


class AdminGlobalCoverageDict(TypedDict):
  """Global coverage rollup across slots, stations, feeds, & streams."""

  total_slots: int
  active_slots: int
  failed_slots: int
  unmatched_slots: int
  slot_coverage_percent: float
  total_stations: int
  active_stations: int
  failed_stations: int
  unmatched_stations: int
  station_coverage_percent: float
  active_feeds: int
  failed_feeds: int
  raw_catalog_streams: int
  matched_streams: int
  healthy_streams: int
  failed_streams: int
  unprobed_streams: int


class AdminProbingHealthDict(TypedDict):
  """Overall stream probe freshness & revalidation backlog."""

  validation_enabled: bool
  total_candidate_streams: int
  validated_ok: int
  validated_failed: int
  unprobed: int
  due_now: int


class AdminTunerAccountDict(TypedDict):
  """Secret-free per-account tuner occupancy and claim breakdown."""

  account_id: str
  email: str
  is_pipeline: bool
  status: str
  active_connections: int
  max_connections: int
  free_slots: int
  bellhop_web_active: int
  validator_active: int
  xtream_redirect_pending: int
  external_active: int
  releasing: bool
  web_channel: str | None
  web_mode: str | None
  upstream_fetched_at: float | None
  upstream_error: bool


class AdminUpstreamServiceHealthDict(TypedDict):
  """Latest health status for one upstream provider service."""

  id: str
  kind: str
  name: str
  target: str
  status: str
  summary: str
  detail: str
  checked_at: float | None


class AdminActiveAlertDict(TypedDict):
  """Secret-free summary of an active or pending-delivery admin alert."""

  key: str
  category: str
  severity: str
  title: str
  detail: str
  first_seen_at: float
  last_seen_at: float
  last_sent_at: float | None
  pending_delivery: bool


class AdminUpstreamHealthDict(TypedDict):
  """Consolidated upstream service health & email alert telemetry."""

  enabled: bool
  alerts_enabled: bool
  email_configured: bool
  interval_minutes: float
  checking: bool
  last_checked_at: float | None
  services: list[AdminUpstreamServiceHealthDict]
  active_alerts: list[AdminActiveAlertDict]


class AdminHealthCheckResponseDict(TypedDict):
  """Response payload for `POST /api/admin/health-check`."""

  ok: bool
  upstream_health: AdminUpstreamHealthDict
  message: str


class AdminStatusResponseDict(TypedDict):
  """Consolidated admin diagnostics & control payload (`/api/admin/status`)."""

  server_timestamp: int
  version: str
  pipeline_lock: AdminPipelineLockDict
  schedule: AdminScheduleDict
  last_run: AdminLastRunDict
  coverage: AdminGlobalCoverageDict
  lineups: list[AdminLineupHealthDict]
  probing: AdminProbingHealthDict
  tuners: list[AdminTunerAccountDict]
  upstream_health: AdminUpstreamHealthDict
  logs: list[AdminLogStreamInfoDict]
  sync_supported: bool


class AdminSyncTriggerResponseDict(TypedDict):
  """Response payload for `POST /api/admin/sync` and `rescan-failed`."""

  ok: bool
  started: bool
  message: str


class AdminChannelRescanResponseDict(TypedDict):
  """Response payload for `POST /api/admin/rescan/{channel_id}`."""

  ok: bool
  channel_id: str
  started: bool
  status: str
  probed_streams: int
  probed_ok: int
  probed_failed: int
  previous_stream_id: int | None
  selected_stream_id: int | None
  changed: bool
  message: str


class PasswordChangeResponseDict(TypedDict):
  """Response payload for `POST /api/account/password`."""

  ok: bool
  email: str


class ForgotPasswordResponseDict(TypedDict):
  """Response payload for `POST /api/auth/forgot-password`."""

  ok: bool
  message: str


class ResetPasswordResponseDict(TypedDict):
  """Response payload for `POST /api/auth/reset-password`."""

  ok: bool
  authenticated: bool
  account_id: str
  email: str
  expires_at: int


class AdminAccountDict(TypedDict):
  """Secret-free admin account record joined with tuner & activity state."""

  account_id: str
  email: str
  is_admin: bool
  is_self: bool
  can_delete: bool
  delete_blocked_reason: str | None
  can_demote: bool
  xtream_username: str
  upstream_username: str
  xtream_lineup: str | None
  effective_xtream_lineup: str
  xtream_logo_theme: str | None
  effective_xtream_logo_theme: str
  xtream_prefix_channel_numbers: bool | None
  effective_xtream_prefix_channel_numbers: bool
  upstream_status: str
  upstream_validity: str
  upstream_exp_date: str | None
  upstream_is_trial: bool
  upstream_fetched_at: float | None
  upstream_error: bool
  active_connections: int
  max_connections: int
  free_slots: int
  bellhop_web_active: int
  validator_active: int
  xtream_redirect_pending: int
  external_active: int
  releasing: bool
  web_channel: str | None
  web_mode: str | None
  last_login_at: int | None
  invite_pending: bool
  invite_sent_at: int | None
  invite_expires_at: int | None
  invite_expired: bool
  last_xtream_channel: str | None
  last_xtream_at: int | None


class AdminAccountsListResponseDict(TypedDict):
  """Response payload for `GET /api/admin/accounts`."""

  server_timestamp: int
  writable: bool
  email_configured: bool
  invite_ttl_sec: int
  upstream_server_url: str
  available_lineups: list[LineupOptionDict]
  accounts: list[AdminAccountDict]


class AdminValidateUpstreamResponseDict(TypedDict):
  """Response payload for `POST /api/admin/accounts/validate-upstream`."""

  ok: bool
  valid: bool
  duplicate: bool
  duplicate_account_id: str | None
  status: str
  validity: str
  exp_date: str | None
  is_trial: bool
  active_connections: int
  max_connections: int
  message: str


class AdminInviteDeliveryDict(TypedDict):
  """One-time invite URL and SMTP delivery result returned on invite/resend."""

  invite_url: str
  invite_sent_at: int
  invite_expires_at: int
  email_status: str
  email_error: str | None


class AdminAccountCreateResponseDict(TypedDict):
  """Response payload for `POST /api/admin/accounts`."""

  ok: bool
  account: AdminAccountDict
  invite: AdminInviteDeliveryDict


class AdminAccountMutationResponseDict(TypedDict):
  """Response payload for account update and Xtream rotation mutations."""

  ok: bool
  account: AdminAccountDict


class AdminAccountResendInviteResponseDict(TypedDict):
  """Response payload for `POST /api/admin/accounts/{id}/resend-invite`."""

  ok: bool
  account: AdminAccountDict
  invite: AdminInviteDeliveryDict


class AdminAccountRevealResponseDict(TypedDict):
  """Audited one-shot credential reveal payload (`Cache-Control: no-store`)."""

  ok: bool
  account_id: str
  field: str
  value: str


class AdminAccountDeleteResponseDict(TypedDict):
  """Response payload for `DELETE /api/admin/accounts/{id}`."""

  ok: bool
  account_id: str


class AdminAccountResetEmailResponseDict(TypedDict):
  """Response payload for `POST /api/admin/accounts/{id}/send-reset`."""

  ok: bool
  account_id: str
  email: str
  email_status: str
  message: str


# Ordered mapping from Python TypedDict class -> TypeScript interface name.
API_CONTRACT_TYPES: tuple[tuple[type[Any], str], ...] = (
  (LineupOptionDict, "LineupOption"),
  (LineupMetaDict, "LineupMeta"),
  (GuideCategoryDict, "GuideCategory"),
  (ProgramItemDict, "ProgramItem"),
  (PublicChannelDict, "PublicChannel"),
  (MissingChannelDict, "MissingChannel"),
  (EpgStatusDict, "EpgStatus"),
  (TunerActiveInfoDict, "TunerActiveInfo"),
  (LineupApiResponseDict, "LineupApiResponse"),
  (HealthApiResponseDict, "HealthApiResponse"),
  (AuthStatusResponseDict, "AuthStatusResponse"),
  (ChannelEpgResponseDict, "ChannelEpgResponse"),
  (PlayerUrlsDict, "PlayerUrls"),
  (UpstreamSubscriptionDict, "UpstreamSubscription"),
  (AccountInfoResponseDict, "AccountInfoResponse"),
  (AdminLogStreamInfoDict, "AdminLogStreamInfo"),
  (AdminLogResponseDict, "AdminLogResponse"),
  (AdminPipelineLockDict, "AdminPipelineLock"),
  (AdminScheduleDict, "AdminSchedule"),
  (AdminLastRunDict, "AdminLastRun"),
  (AdminLineupHealthDict, "AdminLineupHealth"),
  (AdminGlobalCoverageDict, "AdminGlobalCoverage"),
  (AdminProbingHealthDict, "AdminProbingHealth"),
  (AdminTunerAccountDict, "AdminTunerAccount"),
  (AdminUpstreamServiceHealthDict, "AdminUpstreamServiceHealth"),
  (AdminActiveAlertDict, "AdminActiveAlert"),
  (AdminUpstreamHealthDict, "AdminUpstreamHealth"),
  (AdminHealthCheckResponseDict, "AdminHealthCheckResponse"),
  (AdminStatusResponseDict, "AdminStatusResponse"),
  (AdminSyncTriggerResponseDict, "AdminSyncTriggerResponse"),
  (AdminChannelRescanResponseDict, "AdminChannelRescanResponse"),
  (PasswordChangeResponseDict, "PasswordChangeResponse"),
  (ForgotPasswordResponseDict, "ForgotPasswordResponse"),
  (ResetPasswordResponseDict, "ResetPasswordResponse"),
  (AdminAccountDict, "AdminAccount"),
  (AdminAccountsListResponseDict, "AdminAccountsListResponse"),
  (AdminValidateUpstreamResponseDict, "AdminValidateUpstreamResponse"),
  (AdminInviteDeliveryDict, "AdminInviteDelivery"),
  (AdminAccountCreateResponseDict, "AdminAccountCreateResponse"),
  (AdminAccountMutationResponseDict, "AdminAccountMutationResponse"),
  (AdminAccountResendInviteResponseDict, "AdminAccountResendInviteResponse"),
  (AdminAccountRevealResponseDict, "AdminAccountRevealResponse"),
  (AdminAccountDeleteResponseDict, "AdminAccountDeleteResponse"),
  (AdminAccountResetEmailResponseDict, "AdminAccountResetEmailResponse"),
)

_TS_NAME_BY_CLASS: dict[type[Any], str] = dict(API_CONTRACT_TYPES)


def _is_union_origin(origin: Any) -> bool:
  return origin is Union or origin is types.UnionType


def _is_typed_dict_cls(tp: Any) -> bool:
  return isinstance(tp, type) and hasattr(tp, "__required_keys__")


def _type_to_ts(tp: Any) -> str:
  if tp is type(None):
    return "null"
  if tp is str:
    return "string"
  if tp in (int, float):
    return "number"
  if tp is bool:
    return "boolean"
  if tp in _TS_NAME_BY_CLASS:
    return _TS_NAME_BY_CLASS[tp]

  origin = get_origin(tp)
  args = get_args(tp)
  if _is_union_origin(origin):
    return " | ".join(_type_to_ts(arg) for arg in args)
  if origin is list and len(args) == 1:
    inner = _type_to_ts(args[0])
    return f"({inner})[]" if " | " in inner else f"{inner}[]"
  if origin is dict and len(args) == 2:
    return f"Record<{_type_to_ts(args[0])}, {_type_to_ts(args[1])}>"
  raise TypeError(f"Unsupported type annotation for TS codegen: {tp!r}")


def _type_to_json_schema(tp: Any) -> dict[str, Any]:
  if tp is type(None):
    return {"type": "null"}
  if tp is str:
    return {"type": "string"}
  if tp is bool:
    return {"type": "boolean"}
  if tp is int:
    return {"type": "integer"}
  if tp is float:
    return {"type": "number"}
  if tp in _TS_NAME_BY_CLASS:
    return {"$ref": f"#/$defs/{_TS_NAME_BY_CLASS[tp]}"}

  origin = get_origin(tp)
  args = get_args(tp)
  if _is_union_origin(origin):
    return {"anyOf": [_type_to_json_schema(arg) for arg in args]}
  if origin is list and len(args) == 1:
    return {"type": "array", "items": _type_to_json_schema(args[0])}
  if origin is dict and len(args) == 2 and args[0] is str:
    return {
      "type": "object",
      "additionalProperties": _type_to_json_schema(args[1]),
    }
  raise TypeError(f"Unsupported type annotation for JSON Schema: {tp!r}")


def build_api_json_schemas() -> dict[str, Any]:
  """Build a Draft 2020-12 JSON Schema `$defs` bundle for API contracts."""
  defs: dict[str, Any] = {}
  for td_cls, ts_name in API_CONTRACT_TYPES:
    hints = get_type_hints(td_cls)
    req_keys: frozenset[str] = getattr(td_cls, "__required_keys__", frozenset())
    props = {
      field_name: _type_to_json_schema(field_tp)
      for field_name, field_tp in hints.items()
    }
    schema_obj: dict[str, Any] = {
      "type": "object",
      "properties": props,
      "additionalProperties": False,
    }
    required_sorted = [k for k in hints if k in req_keys]
    if required_sorted:
      schema_obj["required"] = required_sorted
    defs[ts_name] = schema_obj
  return {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$defs": defs,
  }


def render_typescript_api_contracts() -> str:
  """Render `src/bellhop/web/frontend/api_contracts.d.ts` from `TypedDict`s."""
  lines = [
    "/**",
    " * AUTO-GENERATED FILE — DO NOT EDIT DIRECTLY.",
    " *",
    " * Generated from Python `TypedDict` definitions in",
    " * `src/bellhop/common/api_contracts.py` via `render_typescript_api_contracts()`.",
    " */",
    "",
  ]
  for td_cls, ts_name in API_CONTRACT_TYPES:
    hints = get_type_hints(td_cls)
    opt_keys: frozenset[str] = getattr(td_cls, "__optional_keys__", frozenset())
    lines.append(f"interface {ts_name} {{")
    for field_name, field_tp in hints.items():
      opt_suffix = "?" if field_name in opt_keys else ""
      ts_type = _type_to_ts(field_tp)
      lines.append(f"  {field_name}{opt_suffix}: {ts_type};")
    lines.append("}")
    lines.append("")
  return "\n".join(lines)


def validate_typed_dict_payload(
  value: object,
  expected_type: Any,
  *,
  path: str = "$",
) -> None:
  """Validate a JSON-decoded payload recursively against a `TypedDict` type.

  Args:
    value: Decoded JSON value to validate.
    expected_type: Target `TypedDict` or field annotation.
    path: Dot-path prefix used in `AssertionError` diagnostics.

  Raises:
    AssertionError: If `value` violates any key or type constraint.
  """
  if expected_type is type(None):
    assert value is None, f"{path}: expected None, got {value!r}"
    return
  if expected_type is bool:
    assert isinstance(value, bool), f"{path}: expected bool, got {value!r}"
    return
  if expected_type is int:
    assert isinstance(value, int) and not isinstance(value, bool), (
      f"{path}: expected int, got {value!r}"
    )
    return
  if expected_type is float:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
      f"{path}: expected float, got {value!r}"
    )
    return
  if expected_type is str:
    assert isinstance(value, str), f"{path}: expected str, got {value!r}"
    return

  origin = get_origin(expected_type)
  args = get_args(expected_type)
  if _is_union_origin(origin):
    errors: list[str] = []
    for branch in args:
      try:
        validate_typed_dict_payload(value, branch, path=path)
        return
      except AssertionError as exc:
        errors.append(str(exc))
    raise AssertionError(
      f"{path}: value {value!r} matched no union member ({'; '.join(errors)})"
    )

  if origin is list and len(args) == 1:
    assert isinstance(value, list), f"{path}: expected list, got {value!r}"
    for idx, item in enumerate(value):
      validate_typed_dict_payload(item, args[0], path=f"{path}[{idx}]")
    return

  if origin is dict and len(args) == 2:
    assert isinstance(value, Mapping), f"{path}: expected dict, got {value!r}"
    for k, v in value.items():
      validate_typed_dict_payload(k, args[0], path=f"{path}.<key:{k!r}>")
      validate_typed_dict_payload(v, args[1], path=f"{path}[{k!r}]")
    return

  if _is_typed_dict_cls(expected_type):
    assert isinstance(value, Mapping), (
      f"{path}: expected mapping for {expected_type.__name__}, got {value!r}"
    )
    hints = get_type_hints(expected_type)
    req_keys: frozenset[str] = getattr(
      expected_type, "__required_keys__", frozenset()
    )
    missing = sorted(set(req_keys) - set(value.keys()))
    extra = sorted(set(value.keys()) - set(hints.keys()))
    assert not missing, (
      f"{path} ({expected_type.__name__}): missing required keys {missing}"
    )
    assert not extra, (
      f"{path} ({expected_type.__name__}): unexpected keys {extra}"
    )
    for k, v in value.items():
      validate_typed_dict_payload(v, hints[k], path=f"{path}.{k}")
    return

  raise TypeError(f"Unsupported schema type at {path}: {expected_type!r}")
