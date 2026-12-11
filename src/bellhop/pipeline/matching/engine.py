"""Three-Band pure-predicate channel & feed matcher over `iptv-org`."""

from __future__ import annotations

import collections
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bellhop.pipeline.iptv_org import (
  IptvOrgManifest,
  IptvOrgStore,
  register_cache_clear_hook,
)
from bellhop.pipeline.matching.languages import (
  LanguageStripRegistry,
  compute_languages_digest,
  default_languages_data_dir,
)
from bellhop.pipeline.matching.models import (
  ALWAYS_NON_CALLSIGN_WORDS,
  FAST_NETWORKS,
  FAST_URL_DOMAINS,
  NON_CALLSIGN_WORDS,
  BindingHint,
  ChannelInfo,
  ChannelStatusGroup,
  FeedInfo,
  LogoInfo,
  MatchQuery,
  MatchResult,
  callsign_keys,
  compact_norm,
  exact_norm,
  folded_norm,
)
from bellhop.pipeline.matching.overrides import PlaylistOverrides
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

_ALNUM_STRIP_RE = re.compile(r"[^A-Z0-9]+")

_BROADCAST_NETWORK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
  (
    re.compile(
      r"(?i)\b(?:ici\s+radio[- ]canada(?:\s+t[eé]l[eé])?|radio[- ]canada)\b"
    ),
    "IciRadioCanadaTele.ca",
  ),
  (re.compile(r"(?i)\bmynetwork\s*tv\b|\bmynetwork\b|\bmnt\b"), "MNT.us"),
  (re.compile(r"(?i)\bctv\s*2\b"), "CTV2.ca"),
  (re.compile(r"(?i)\bcity\s*tv\b|\bcitytv\b"), "Citytv.ca"),
  (re.compile(r"(?i)\bthe\s+cw\b|\bcw\b"), "TheCW.us"),
  (re.compile(r"(?i)\bunim[aá]s\b"), "UniMas.us"),
  (re.compile(r"(?i)\bunivision\b|\bunivisi[oó]n\b"), "Univision.us"),
  (re.compile(r"(?i)\btelemundo\b"), "Telemundo.us"),
  (re.compile(r"(?i)\bnbc\b"), "NBC.us"),
  (re.compile(r"(?i)\bcbs\b"), "CBS.us"),
  (re.compile(r"(?i)\babc\b"), "ABC.us"),
  (re.compile(r"(?i)\bfox\b"), "Fox.us"),
  (re.compile(r"(?i)\bpbs\b"), "PBS.us"),
  (re.compile(r"(?i)\bctv\b"), "CTV.ca"),
  (
    re.compile(r"(?i)\bglobal(?:\s+tv|\s+television(?:\s+network)?)?\b"),
    "GlobalTelevisionNetwork.ca",
  ),
  (
    re.compile(r"(?i)\bcbc(?:\s+television|\s+tv)?\b"),
    "CBCTelevision.ca",
  ),
  (re.compile(r"(?i)\btva\b"), "TVA.ca"),
  (re.compile(r"(?i)\bnoovo\b"), "Noovo.ca"),
)

_CALLSIGN_US_RE = re.compile(r"\b([KW][A-Z]{2,3})(?:-(TV|DT\d*|CD|LP|LD))?\b")
_CALLSIGN_CA_RE = re.compile(r"\b(C[FHIJKTV][A-Z]{2})(?:-(TV|DT\d*))?\b")
_FOX_LOCAL_FAST_CID_RE = re.compile(r"^FOX\d+Local[A-Za-z]+\.us$")
_OTA_FEED_ID_RE = re.compile(r"^[CWK][A-Z]{2,4}(?:DT\d*|TV|CD|LP|LD|HD|SD)?$")
_SPINOFF_MODIFIER_RE = re.compile(
  r"(?i)\b(?:Plus|Xtra|Extra|News|Sports|Sport|Comedy|Weather|Live|"
  r"Soul|Hits|Cine|Action|24/7)\b"
)
_BRACKET_CITY_RE = re.compile(r"\[([^\]]+)\]")
_PARENS_OR_BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_CHANNEL_NUM_RE = re.compile(r"\b\d{1,3}\b")
_OTA_NOISE_TOKENS_RE = re.compile(
  r"(?i)\b(?:East|West|Central|Mountain|Pacific|Network|TV|DT|D|HD|SD)\b"
)
_SEP_CHARS_RE = re.compile(r"[-/,.:]+")
_B3_DIR_ECHO_RE = re.compile(
  r"(?i)(?:\s*\((?:East|West|Central|Mountain|Pacific|CA|US|USA|FR|UK|"
  r"EN|French|English)\)|\s+(?:East|West|Central|Mountain|Pacific|24/7|"
  r"Canada|USA|U\.S\.|US|France|FR|UK|EN|English|French)"
  r"|\s+\+\d{1,2})\s*$"
)
_B3_SPA_ECHO_RE = re.compile(
  r"(?i)(?:\s*\((?:(?:En\s+)?Espa[nñ]ol|Latino|Latin)\)"
  r"|\s+(?:(?:En\s+)?Espa[nñ]ol|Latino|Latin))\s*$"
)

_RES_FEED_IDS: frozenset[str] = frozenset({"HD", "SD", "FHD", "4K", "UHD"})
_RES_FEED_SUFFIX_RE = re.compile(r"(?:FHD|UHD|HD|SD|4K)$")
_RES_FEED_PREFIX_RE = re.compile(r"^(?:FHD|UHD|HD|SD|4K)(.+)$")
_RES_PREFIX_STEMS: frozenset[str] = frozenset(
  {
    "EAST",
    "WEST",
    "CENTRAL",
    "MOUNTAIN",
    "PACIFIC",
    "ATLANTIC",
    "NORTH",
    "SOUTH",
    "NATIONAL",
    "US",
    "USA",
    "CANADA",
    "FRENCH",
    "ENGLISH",
    "SPANISH",
  }
)
_NON_DEFAULT_TZ_STEMS: frozenset[str] = frozenset(
  {"WEST", "PACIFIC", "MOUNTAIN", "ATLANTIC"}
)


def feed_res_stem(fid: str) -> str:
  """Normalize bare, trailing, or leading resolution markers from `fid`."""
  upper = fid.upper()
  if upper in _RES_FEED_IDS:
    return ""
  m = _RES_FEED_SUFFIX_RE.search(upper)
  if m and len(upper[: m.start()]) >= 3:
    upper = upper[: m.start()]
  m_pre = _RES_FEED_PREFIX_RE.match(upper)
  if m_pre and m_pre.group(1) in _RES_PREFIX_STEMS:
    upper = m_pre.group(1)
  return upper


class ThreeBandMatcher:
  """Pure-predicate Three-Band matcher evaluated over `iptv-org` datasets."""

  _BAND1_LEVELS: tuple[str, ...] = (
    "L0_exact_primary",
    "L1_exact_alt",
    "L2_folded_primary",
    "L2_folded_alt",
    "L3_compact_primary",
    "L3_compact_alt",
  )
  _STATUS_GROUPS: tuple[ChannelStatusGroup, ...] = (
    ChannelStatusGroup.ACTIVE,
    ChannelStatusGroup.REPLACED,
    ChannelStatusGroup.CLOSED,
  )
  _ACTIVE_STATUS_GROUPS: tuple[ChannelStatusGroup, ...] = (
    ChannelStatusGroup.ACTIVE,
    ChannelStatusGroup.REPLACED,
  )
  _BAND3_LEVELS: tuple[str, ...] = (
    "L2_folded_primary",
    "L3_compact_primary",
    "L2_folded_alt",
    "L3_compact_alt",
  )

  def __init__(
    self,
    *,
    tax: IptvOrgTaxonomy,
    lang_registry: LanguageStripRegistry,
    raw_channels: list[dict[str, Any]],
    raw_feeds: list[dict[str, Any]],
    raw_logos: list[dict[str, Any]] | None = None,
    max_band3_step: int = 2,
    enable_band2: bool = True,
    overrides: PlaylistOverrides | None = None,
    revision: str = "",
  ) -> None:
    self._tax = tax
    self._lang_registry = lang_registry
    self.max_band3_step = max_band3_step
    self.enable_band2 = enable_band2
    self.overrides = overrides
    self.revision = revision
    self._non_global_regions: frozenset[str] = frozenset(
      c for c in tax.region_countries if c not in {"WW", "UN", "INT"}
    )

    self._ch_is_fast: dict[str, bool] = {}
    self.channels: dict[str, ChannelInfo] = {}
    for c in raw_channels:
      cid = str(c["id"])
      name = str(c["name"])
      net_l = str(c.get("network") or "").casefold()
      web_l = str(c.get("website") or "").casefold()
      name_l = name.casefold()
      self.channels[cid] = ChannelInfo(
        id=cid,
        name=name,
        alt_names=tuple(
          str(a) for a in (c.get("alt_names") or []) if str(a).strip()
        ),
        country=str(c["country"]).upper(),
        categories=tuple(str(cat) for cat in (c.get("categories") or [])),
        closed=c.get("closed"),
        replaced_by=c.get("replaced_by"),
      )
      self._ch_is_fast[cid] = (
        net_l in FAST_NETWORKS
        or any(dom in web_l for dom in FAST_URL_DOMAINS)
        or bool(_FOX_LOCAL_FAST_CID_RE.match(cid))
        or (
          cid.startswith("CBSNews")
          and cid.endswith(".us")
          and cid != "CBSNews.us"
        )
        or (cid.startswith("CityNews") and cid.endswith(".ca"))
        or (
          cid.startswith("GlobalNews")
          and cid.endswith(".ca")
          and cid != "GlobalNewsBC1.ca"
        )
        or cid in {"KGODT1247News.us", "WLSDT1247News.us"}
        or "24/7" in name_l
        or cid.endswith(("Now.us", "NOW.us"))
        or (
          cid.endswith(".us")
          and (cid.startswith("NBC") or "Local" in cid or "DT1247" in cid)
          and cid.endswith("News.us")
        )
      )

    self.feeds_by_ch: dict[str, list[FeedInfo]] = collections.defaultdict(list)
    self.feeds_by_key: dict[tuple[str, str], FeedInfo] = {}
    self._feed_is_fast: dict[tuple[str, str], bool] = {}
    for f in raw_feeds:
      info = FeedInfo(
        channel=str(f["channel"]),
        id=str(f["id"]),
        name=str(f.get("name") or f.get("id") or ""),
        alt_names=tuple(
          str(a) for a in (f.get("alt_names") or []) if str(a).strip()
        ),
        is_main=bool(f.get("is_main")),
        broadcast_area=tuple(str(a) for a in (f.get("broadcast_area") or [])),
        languages=tuple(str(lg).lower() for lg in (f.get("languages") or [])),
        format_tag=str(f.get("format") or ""),
      )
      self.feeds_by_ch[info.channel].append(info)
      self.feeds_by_key[(info.channel, info.id)] = info
      self._feed_is_fast[(info.channel, info.id)] = (
        self._ch_is_fast.get(info.channel, False)
        or info.id.upper() == "FAST"
        or "FAST" in info.name.upper()
      )

    self.logos_by_ch: dict[str, list[LogoInfo]] = collections.defaultdict(list)
    for lg in raw_logos or ():
      ch_id = str(lg.get("channel") or "").strip()
      url = str(lg.get("url") or "").strip()
      if not ch_id or not url:
        continue
      feed_raw = lg.get("feed")
      feed_id = str(feed_raw).strip() if feed_raw else None
      in_use_raw = lg.get("in_use")
      in_use = True if in_use_raw is None else bool(in_use_raw)
      raw_tags = lg.get("tags") or ()
      tags = tuple(str(t).strip().lower() for t in raw_tags if str(t).strip())
      w_raw = lg.get("width")
      h_raw = lg.get("height")
      self.logos_by_ch[ch_id].append(
        LogoInfo(
          channel=ch_id,
          feed=feed_id or None,
          in_use=in_use,
          tags=tags,
          width=int(w_raw) if isinstance(w_raw, (int, float)) else 0,
          height=int(h_raw) if isinstance(h_raw, (int, float)) else 0,
          fmt=str(lg.get("format") or "").strip().upper(),
          url=url,
        )
      )

    # Precompute replaced_by canonical resolution (preserving @Feed if given).
    self._resolved_target: dict[
      str, tuple[str, str | None, ChannelStatusGroup]
    ] = {}
    for cid in self.channels:
      self._resolved_target[cid] = self._compute_target(cid)

    self._idx: dict[tuple[ChannelStatusGroup, str], dict[str, set[str]]] = {
      (status_group, lvl): collections.defaultdict(set)
      for status_group in self._STATUS_GROUPS
      for lvl in self._BAND1_LEVELS
    }
    for ch in self.channels.values():
      status_group = self._status_group_of(ch)
      self._add_name_variants(
        status_group,
        "L0_exact_primary",
        "L2_folded_primary",
        "L3_compact_primary",
        ch.id,
        [ch.name],
      )
      self._add_name_variants(
        status_group,
        "L1_exact_alt",
        "L2_folded_alt",
        "L3_compact_alt",
        ch.id,
        list(ch.alt_names),
      )

    # Band 2 <channel.name> + <feed.name> combined index.
    self._ch_feed_idx: dict[
      tuple[ChannelStatusGroup, str], list[tuple[str, str]]
    ] = collections.defaultdict(list)
    for ch in self.channels.values():
      status_group = self._status_group_of(ch)
      if status_group == ChannelStatusGroup.CLOSED:
        continue
      fds = self.feeds_by_ch.get(ch.id, [])
      if len(fds) <= 1:
        continue
      cnames = (ch.name, *ch.alt_names)
      for fi in fds:
        for fn in (fi.name, *fi.alt_names):
          if not fn or fn.upper() in ("SD", "HD", "FHD", "UHD", "4K", "MAIN"):
            continue
          for cn in cnames:
            combo = folded_norm(f"{cn} {fn}")
            if combo:
              self._ch_feed_idx[(status_group, combo)].append((ch.id, fi.id))

    # Precompute symmetric Band 3 DB index keyed by (status_group, lang, kind)
    self._sym_kinds: tuple[str, ...] = (
      "lead_article",
      "lead_media",
      "trail_media",
      "both_lead_trail",
    )
    self._sym_idx: dict[
      tuple[ChannelStatusGroup, str, str], dict[str, set[str]]
    ] = {
      (status_group, lang_code, kind): collections.defaultdict(set)
      for status_group in self._ACTIVE_STATUS_GROUPS
      for lang_code in self._lang_registry.profiles
      for kind in self._sym_kinds
    }
    for ch in self.channels.values():
      status_group = self._status_group_of(ch)
      if status_group == ChannelStatusGroup.CLOSED:
        continue
      ch_langs = self._lang_registry.channel_languages(
        ch, self.feeds_by_ch.get(ch.id, [])
      )
      for lang_code in ch_langs:
        prof = self._lang_registry.profiles[lang_code]
        for nm in (ch.name, *ch.alt_names):
          for kind, variant in prof.strip_variants(nm):
            fn = folded_norm(variant)
            if fn:
              self._sym_idx[(status_group, lang_code, kind)][fn].add(ch.id)

    self._feed_cities: dict[tuple[str, str], frozenset[str]] = {}
    self._feed_subdivs: dict[tuple[str, str], frozenset[str]] = {}
    self._feed_callsigns: dict[str, dict[str, set[str]]] = {}
    self._global_feed_callsigns: dict[str, set[tuple[str, str]]] = (
      collections.defaultdict(set)
    )
    self._net_subdiv_feeds: dict[tuple[str, str], set[str]] = (
      collections.defaultdict(set)
    )
    self._build_ota_indices()

  @property
  def taxonomy(self) -> IptvOrgTaxonomy:
    """Return underlying `IptvOrgTaxonomy` instance."""
    return self._tax

  @classmethod
  def from_payloads(
    cls,
    *,
    tax: IptvOrgTaxonomy,
    lang_registry: LanguageStripRegistry,
    raw_channels: list[dict[str, Any]],
    raw_feeds: list[dict[str, Any]],
    raw_logos: list[dict[str, Any]] | None = None,
    max_band3_step: int = 2,
    enable_band2: bool = True,
    overrides: PlaylistOverrides | None = None,
    revision: str = "",
  ) -> ThreeBandMatcher:
    """Construct `ThreeBandMatcher` directly from in-memory JSON payloads."""
    return cls(
      tax=tax,
      lang_registry=lang_registry,
      raw_channels=raw_channels,
      raw_feeds=raw_feeds,
      raw_logos=raw_logos,
      max_band3_step=max_band3_step,
      enable_band2=enable_band2,
      overrides=overrides,
      revision=revision,
    )

  @classmethod
  def from_store(
    cls,
    store: IptvOrgStore | None = None,
    *,
    languages_dir: Path | None = None,
    verify_manifest: bool = False,
  ) -> ThreeBandMatcher:
    """Load and cache `ThreeBandMatcher` from a static `IptvOrgStore`."""
    active_store = store or IptvOrgStore()
    lang_dir = (
      languages_dir
      if languages_dir is not None
      else default_languages_data_dir()
    )
    rev = active_store.revision(verify_manifest=verify_manifest)
    lang_digest = compute_languages_digest(lang_dir)
    cache_key = (
      active_store.data_dir.resolve(),
      rev,
      lang_dir.resolve(),
      lang_digest,
    )
    cached = _MATCHER_CACHE.get(cache_key)
    if cached is not None:
      return cached

    manifest: IptvOrgManifest | None = (
      active_store.load_manifest() if verify_manifest else None
    )

    def _load(name: str) -> list[dict[str, Any]]:
      sha: str | None = None
      if manifest is not None:
        p = active_store.resolve_dataset_path(name)
        sha = manifest.files.get(p.name) or manifest.files.get(name)
      return active_store.load_dataset(name, verify_sha256=sha)

    tax = IptvOrgTaxonomy.from_store(
      active_store, verify_manifest=verify_manifest
    )
    lang_registry = LanguageStripRegistry.from_dir(lang_dir, tax)
    raw_channels = _load("channels")
    raw_feeds = _load("feeds")
    raw_logos = _load("logos") if active_store.has_dataset("logos") else []
    inst = cls(
      tax=tax,
      lang_registry=lang_registry,
      raw_channels=raw_channels,
      raw_feeds=raw_feeds,
      raw_logos=raw_logos,
      revision=rev,
    )
    _MATCHER_CACHE[cache_key] = inst
    return inst

  def has_id(self, channel_id: str) -> bool:
    """Return True if `channel_id` is present and active/replaceable."""
    ch = self.channels.get(channel_id)
    if ch is None:
      return False
    _, _, sg = self._resolved_target.get(
      channel_id, (channel_id, None, ChannelStatusGroup.ACTIVE)
    )
    return sg != ChannelStatusGroup.CLOSED

  def feeds_compatible(
    self,
    channel_id: str,
    f1: str | None,
    f2: str | None,
  ) -> bool:
    """Return True when two feed IDs represent compatible editions."""
    if f1 == f2:
      return True
    if f1 is None or f2 is None:
      other = f2 if f1 is None else f1
      assert other is not None
      fds = self.feeds_by_ch.get(channel_id, [])
      if len(fds) <= 1:
        return True
      fobj = self.feeds_by_key.get((channel_id, other))
      if (
        fobj is not None
        and not fobj.is_main
        and fobj.broadcast_area
        and all(ba.startswith("ct/") for ba in fobj.broadcast_area)
      ):
        return False
      return not (
        feed_res_stem(other) in _NON_DEFAULT_TZ_STEMS
        and any(feed_res_stem(f.id) == "EAST" for f in fds)
      )
    return feed_res_stem(f1) == feed_res_stem(f2)

  def logos_for_channel(
    self,
    channel_id: str,
    feed_id: str | None = None,
  ) -> list[LogoInfo]:
    """Return `LogoInfo` candidates for `channel_id`, preferring `feed_id`."""
    all_logos = self.logos_by_ch.get(channel_id, [])
    if not all_logos:
      return []
    if feed_id is None:
      return list(all_logos)
    return [
      lg for lg in all_logos if lg.feed is None or lg.feed == feed_id
    ] or list(all_logos)

  def _status_group_of(self, ch: ChannelInfo) -> ChannelStatusGroup:
    if not ch.closed:
      return ChannelStatusGroup.ACTIVE
    if ch.replaced_by:
      return ChannelStatusGroup.REPLACED
    return ChannelStatusGroup.CLOSED

  def _compute_target(
    self, cid: str
  ) -> tuple[str, str | None, ChannelStatusGroup]:
    cur_cid = cid
    feed_override: str | None = None
    seen: set[str] = set()
    was_replaced = False
    while cur_cid not in seen:
      seen.add(cur_cid)
      ch = self.channels.get(cur_cid)
      if ch is None:
        break
      if not ch.closed:
        resolved_status_group = (
          ChannelStatusGroup.REPLACED
          if was_replaced
          else ChannelStatusGroup.ACTIVE
        )
        return (cur_cid, feed_override, resolved_status_group)
      if not ch.replaced_by:
        return (cur_cid, None, ChannelStatusGroup.CLOSED)
      was_replaced = True
      rep = ch.replaced_by.split("#", 1)[0]
      if "@" in rep:
        rep_cid, rep_fid = rep.split("@", 1)
        cur_cid = rep_cid
        feed_override = rep_fid
      else:
        cur_cid = rep
        feed_override = None
    return (cid, None, self._status_group_of(self.channels[cid]))

  def resolve_canonical(self, cid: str) -> str:
    """Resolve `cid` forward through active `replaced_by` chain if any."""
    tgt, _, status_group = self._resolved_target.get(
      cid, (cid, None, ChannelStatusGroup.ACTIVE)
    )
    if status_group == ChannelStatusGroup.REPLACED:
      return tgt
    return cid

  def _add_name_variants(
    self,
    status_group: ChannelStatusGroup,
    lvl_exact: str,
    lvl_folded: str,
    lvl_compact: str,
    cid: str,
    names: list[str],
  ) -> None:
    for raw in names:
      ex = exact_norm(raw)
      if ex:
        self._idx[(status_group, lvl_exact)][ex].add(cid)
      fl = folded_norm(raw)
      if fl:
        self._idx[(status_group, lvl_folded)][fl].add(cid)
      cp = compact_norm(raw)
      if len(cp) >= 3:
        self._idx[(status_group, lvl_compact)][cp].add(cid)

  def _build_ota_indices(self) -> None:
    net_cids = {cid for _, cid in _BROADCAST_NETWORK_PATTERNS} | {
      "TheCWPlus.us"
    }
    for key, f in self.feeds_by_key.items():
      cities: set[str] = set()
      subdivs: set[str] = set()
      for ba in f.broadcast_area:
        if ba.startswith("ct/"):
          city_code = ba[3:]
          cities.add(city_code)
          sub = self._tax.city_subdivision.get(city_code)
          if sub:
            subdivs.add(sub)
        elif ba.startswith("s/"):
          subdivs.add(ba[2:].upper())
      self._feed_cities[key] = frozenset(cities)
      self._feed_subdivs[key] = frozenset(subdivs)

    for cid in net_cids:
      cmap: dict[str, set[str]] = collections.defaultdict(set)
      for f in self.feeds_by_ch.get(cid, []):
        for tok in (f.id, f.name, *f.alt_names):
          for key_str in callsign_keys(tok, min_norm_len=4, min_stem_len=4):
            cmap[key_str].add(f.id)
      self._feed_callsigns[cid] = cmap
      for f in self.feeds_by_ch.get(cid, []):
        for sub in self._feed_subdivs.get((cid, f.id), frozenset()):
          self._net_subdiv_feeds[(cid, sub)].add(f.id)

    primary_us_ota = frozenset(
      {
        "ABC.us",
        "CBS.us",
        "NBC.us",
        "Fox.us",
        "PBS.us",
        "TheCW.us",
        "MNT.us",
        "Univision.us",
        "UniMas.us",
      }
    )
    for ch in self.channels.values():
      sg = self._status_group_of(ch)
      if sg == ChannelStatusGroup.CLOSED:
        continue
      if sg == ChannelStatusGroup.REPLACED:
        tgt_cid, f_ov, tgt_sg = self._resolved_target[ch.id]
        if tgt_sg == ChannelStatusGroup.CLOSED:
          continue
      else:
        tgt_cid, f_ov = ch.id, None
      if ch.country != "CA" and tgt_cid not in primary_us_ota:
        continue
      for f in self.feeds_by_ch.get(ch.id, []):
        fid_norm = _ALNUM_STRIP_RE.sub("", f.id.upper())
        if not _OTA_FEED_ID_RE.match(fid_norm):
          continue
        resolved_fid = (
          f_ov if (f_ov and (tgt_cid, f_ov) in self.feeds_by_key) else f.id
        )
        for key_str in callsign_keys(fid_norm, min_norm_len=1, min_stem_len=4):
          self._global_feed_callsigns[key_str].add((tgt_cid, resolved_fid))

  def _tier_feeds_for_channel(
    self,
    cid: str,
    tier: BindingHint,
  ) -> list[FeedInfo]:
    ch = self.channels.get(cid)
    if ch is None:
      return []
    return [
      f
      for f in self.feeds_by_ch.get(cid, [])
      if tier.matches_feed(ch, f, self._tax, feed_is_fast=self._feed_is_fast)
    ]

  @staticmethod
  def _match_direction_feeds(
    eligible: list[FeedInfo],
    dir_terms: set[str],
    tech_tag: str | None = None,
  ) -> list[FeedInfo]:
    if not dir_terms:
      return []
    if tech_tag:
      tl = tech_tag.casefold()
      targets = (
        {f"{d}{tl}" for d in dir_terms}
        | {f"{d} {tl}" for d in dir_terms}
        | {f"{tl}{d}" for d in dir_terms}
        | {f"{tl} {d}" for d in dir_terms}
      )
    else:
      targets = dir_terms
    return [
      f
      for f in eligible
      if f.id.casefold() in targets or f.name.casefold() in targets
    ]

  def _upgrade_channel_feed_tech(
    self,
    target_cid: str,
    base_fid: str,
    tier: BindingHint,
    parsed: MatchQuery,
  ) -> str:
    tech_upper = {
      unicodedata.normalize("NFKC", t).upper() for t in parsed.tech_tags
    }
    wanted: str | None = None
    if tech_upper & {"4K", "UHD", "FHD", "HD"}:
      wanted = "HD"
    elif "SD" in tech_upper:
      wanted = "SD"
    if (
      wanted is None
      or base_fid.upper().endswith(wanted)
      or base_fid.upper().startswith(wanted)
    ):
      return base_fid
    want_names = {
      f"{base_fid}{wanted}".casefold(),
      f"{wanted}{base_fid}".casefold(),
    }
    eligible = self._tier_feeds_for_channel(target_cid, tier)
    hits = [f.id for f in eligible if f.id.casefold() in want_names]
    return hits[0] if len(hits) == 1 else base_fid

  def _pick_direction_feed(
    self,
    eligible: list[FeedInfo],
    dirs: set[str],
    is_hd: bool,
    is_sd: bool,
    *,
    allow_narrow: bool = False,
  ) -> str | None:
    if is_hd:
      hits = self._match_direction_feeds(eligible, dirs, "hd")
      if len(hits) == 1:
        return hits[0].id
    elif is_sd:
      hits = self._match_direction_feeds(eligible, dirs, "sd")
      if len(hits) == 1:
        return hits[0].id
    dir_hits = self._match_direction_feeds(eligible, dirs)
    if len(dir_hits) == 1:
      return dir_hits[0].id
    if allow_narrow and len(dir_hits) > 1 and (is_hd or is_sd):
      narrow = self._match_direction_feeds(
        dir_hits, dirs, "hd" if is_hd else "sd"
      )
      if len(narrow) == 1:
        return narrow[0].id
    return None

  def pick_feed(
    self,
    target_cid: str,
    tier: BindingHint,
    parsed: MatchQuery,
    *,
    feed_override: str | None = None,
  ) -> str | None:
    """Select the single best feed ID for `(target_cid, tier, parsed)`."""
    if feed_override:
      ov = self.feeds_by_key.get((target_cid, feed_override))
      tgt_ch = self.channels.get(target_cid)
      if (
        ov is not None
        and tgt_ch is not None
        and tier.matches_feed(
          tgt_ch, ov, self._tax, feed_is_fast=self._feed_is_fast
        )
      ):
        return ov.id
    eligible = self._tier_feeds_for_channel(target_cid, tier)
    if not eligible:
      eligible = self.feeds_by_ch.get(target_cid, [])
    if len(eligible) == 1:
      sole = eligible[0]
      if (
        not sole.is_main
        and sole.broadcast_area
        and all(ba.startswith("ct/") for ba in sole.broadcast_area)
        and not parsed.callsign_hints
        and not parsed.location_hints
        and not parsed.subdivision_hint
        and any(
          mf.is_main
          and not (
            mf.broadcast_area
            and all(ba.startswith("ct/") for ba in mf.broadcast_area)
          )
          for mf in self.feeds_by_ch.get(target_cid, [])
        )
      ):
        return None
      return sole.id

    if parsed.callsign_hints:
      cs_keys = {
        k
        for chint in parsed.callsign_hints
        for k in callsign_keys(chint, min_norm_len=3, min_stem_len=4)
      }
      if cs_keys:
        cs_hits = [
          f
          for f in eligible
          if any(
            k in cs_keys
            for k in callsign_keys(f.id, min_norm_len=1, min_stem_len=4)
          )
        ]
        if len(cs_hits) == 1:
          return cs_hits[0].id

    tech_upper = {
      unicodedata.normalize("NFKC", t).upper() for t in parsed.tech_tags
    }
    is_hd_want = bool(tech_upper & {"4K", "UHD", "FHD", "HD"})
    is_sd_want = not is_hd_want and ("SD" in tech_upper)

    if parsed.direction_tags:
      dir_primary = {d.casefold() for d in parsed.direction_tags}
      dir_fallback = {"west"} if "pacific" in dir_primary else set()
      for dirs in (dir_primary, dir_fallback):
        if dirs:
          dfid = self._pick_direction_feed(
            eligible, dirs, is_hd_want, is_sd_want, allow_narrow=True
          )
          if dfid is not None:
            return dfid

    if (
      not parsed.direction_tags and parsed.location_hints and len(eligible) > 1
    ):
      city_codes: set[str] = set()
      allowed_c = {tier.country} if tier.country else None
      for loc in parsed.location_hints:
        for cinfo in self._tax.find_cities(
          loc, countries=allowed_c, subdivision=parsed.subdivision_hint
        ):
          city_codes.add(cinfo.code)
      if city_codes:
        loc_hits = [
          f
          for f in eligible
          if self._feed_cities.get((target_cid, f.id), frozenset()) & city_codes
        ]
        if len(loc_hits) == 1:
          return loc_hits[0].id

    if tier.country is not None:
      cc_tag = f"c/{tier.country}"
      cc_exact = [f for f in eligible if cc_tag in f.broadcast_area]
      if len(cc_exact) == 1:
        return cc_exact[0].id
      if 1 < len(cc_exact) < len(eligible):
        eligible = cc_exact

    if is_hd_want:
      hd_hits = [
        f
        for f in eligible
        if f.id.upper() in {"HD", "EASTHD", "WESTHD"}
        or f.name.upper() in {"HD", "EAST HD", "WEST HD"}
      ]
      if len(hd_hits) == 1:
        return hd_hits[0].id
      ids_upper = {f.id.upper() for f in eligible}
      hd_paired = [
        f
        for f in eligible
        if f.id.upper().endswith("HD")
        and len(f.id) > 2
        and f.id.upper()[:-2] in ids_upper
      ]
      if len(hd_paired) == 1:
        return hd_paired[0].id
    elif is_sd_want:
      sd_hits = [
        f for f in eligible if f.id.upper() == "SD" or f.name.upper() == "SD"
      ]
      if len(sd_hits) == 1:
        return sd_hits[0].id
      ids_upper = {f.id.upper() for f in eligible}
      sd_paired = [f for f in eligible if f"{f.id.upper()}HD" in ids_upper]
      if len(sd_paired) == 1:
        return sd_paired[0].id

    if not parsed.direction_tags and parsed.default_direction:
      tz_prefixes = (
        "east",
        "west",
        "pacific",
        "mountain",
        "central",
        "atlantic",
      )
      tz_seen: set[str] = set()
      for f in eligible:
        fid_l = f.id.casefold()
        for pref in tz_prefixes:
          if (
            fid_l == pref
            or fid_l.startswith(f"{pref}hd")
            or fid_l.startswith(f"{pref}sd")
          ):
            tz_seen.add(pref)
            break
      if len(tz_seen) >= 2:
        dfid = self._pick_direction_feed(
          eligible,
          {parsed.default_direction.casefold()},
          is_hd_want,
          is_sd_want,
        )
        if dfid is not None:
          return dfid

    if "event" not in parsed.raw_title.casefold():
      non_event = [
        f
        for f in eligible
        if "event" not in f.id.casefold() and "event" not in f.name.casefold()
      ]
      if len(non_event) == 1 and len(non_event) < len(eligible):
        return non_event[0].id
    return None

  def _resolve_cids(
    self,
    raw_cids: Iterable[str],
    status_group: ChannelStatusGroup,
    tier: BindingHint,
    *,
    regional: bool = False,
  ) -> list[tuple[str, str | None, str]]:
    resolved: dict[str, tuple[str, str | None, str]] = {}
    for raw_cid in sorted(raw_cids):
      if regional:
        ch = self.channels[raw_cid]
        if not any(
          self._feed_matches_tier_regional(tier, ch, f)
          for f in self.feeds_by_ch.get(raw_cid, [])
        ):
          continue
      elif not self._tier_feeds_for_channel(raw_cid, tier):
        continue
      if status_group == ChannelStatusGroup.REPLACED:
        tgt_cid, f_ov, tgt_sg = self._resolved_target[raw_cid]
        if tgt_sg == ChannelStatusGroup.CLOSED:
          continue
      else:
        tgt_cid, f_ov = raw_cid, None
      if tgt_cid not in resolved:
        resolved[tgt_cid] = (tgt_cid, f_ov, raw_cid)
    return list(resolved.values())

  def _lookup_level(
    self,
    query_key: str,
    status_group: ChannelStatusGroup,
    level: str,
    tier: BindingHint,
    *,
    regional: bool = False,
  ) -> list[tuple[str, str | None, str]]:
    if not query_key:
      return []
    raw_hits = self._idx[(status_group, level)].get(query_key)
    if not raw_hits:
      return []
    return self._resolve_cids(raw_hits, status_group, tier, regional=regional)

  def _narrow_domestic(
    self,
    hits: list[tuple[str, str | None, str]],
    tier: BindingHint,
  ) -> list[tuple[str, str | None, str]]:
    if len(hits) > 1 and tier.country is not None:
      domestic = [
        h for h in hits if self.channels[h[2]].country == tier.country
      ]
      if len(domestic) == 1:
        return domestic
    return hits

  def _build_match_result(
    self,
    hit: tuple[str, str | None, str],
    tier: BindingHint,
    parsed: MatchQuery,
    *,
    band: str,
    step: str,
    tier_index: int,
    is_closed: bool = False,
    regional: bool = False,
  ) -> MatchResult:
    tgt_cid, f_ov, _ = hit
    feed_id = (
      self._pick_feed_regional(tgt_cid, tier, parsed, feed_override=f_ov)
      if regional
      else self.pick_feed(tgt_cid, tier, parsed, feed_override=f_ov)
    )
    return MatchResult(
      status="matched",
      channel_id=tgt_cid,
      feed_id=feed_id,
      band=band,
      step=step,
      tier_index=tier_index,
      is_closed=is_closed,
    )

  def _primary_scope_tiers(
    self,
    parsed: MatchQuery,
    *,
    require_lang: bool = True,
    strict_non_eng_lang: bool = False,
  ) -> list[tuple[int, BindingHint]]:
    p_cc, p_reg, p_lang = (
      parsed.primary_country,
      parsed.primary_region,
      parsed.primary_has_lang,
    )
    if p_cc is None and p_reg is None:
      return []
    p0_lang = (
      parsed.preferences[0].lang
      if (strict_non_eng_lang and p_lang and parsed.preferences)
      else None
    )
    out: list[tuple[int, BindingHint]] = []
    for idx, tier in enumerate(parsed.preferences):
      geo_ok = (
        tier.country == p_cc if p_cc is not None else tier.region == p_reg
      )
      if not geo_ok:
        continue
      if require_lang and p_lang and tier.lang is None:
        continue
      if p0_lang is not None and p0_lang != "eng" and tier.lang != p0_lang:
        continue
      out.append((idx, tier))
    return out

  def _lookup_channel_feed(
    self,
    q_fl: str,
    tiers: list[tuple[int, BindingHint]],
    parsed: MatchQuery,
    *,
    status_groups: tuple[ChannelStatusGroup, ...] | None = None,
    regional: bool = False,
  ) -> MatchResult | None:
    if not self.enable_band2 or not q_fl:
      return None
    sgs = status_groups or self._ACTIVE_STATUS_GROUPS
    prefix = "reg_ba:channel_feed_" if regional else "channel_feed_"
    for t_idx, tier in tiers:
      for status_group in sgs:
        cf_hits = self._ch_feed_idx.get((status_group, q_fl), [])
        if not cf_hits:
          continue
        matched_cf: list[tuple[str, str]] = []
        for raw_cid, fid in cf_hits:
          ch = self.channels[raw_cid]
          fobj = self.feeds_by_key.get((raw_cid, fid))
          if fobj is None:
            continue
          ok = (
            self._feed_matches_tier_regional(tier, ch, fobj)
            if regional
            else tier.matches_feed(
              ch, fobj, self._tax, feed_is_fast=self._feed_is_fast
            )
          )
          if ok:
            tgt_cid = (
              self.resolve_canonical(raw_cid)
              if status_group == ChannelStatusGroup.REPLACED
              else raw_cid
            )
            matched_cf.append((tgt_cid, fid))
        uniq = sorted(set(matched_cf))
        if len(uniq) == 1:
          cid, fid = uniq[0]
          if not regional:
            fid = self._upgrade_channel_feed_tech(cid, fid, tier, parsed)
          return MatchResult(
            status="matched",
            channel_id=cid,
            feed_id=fid,
            band="Band2",
            step=f"{prefix}{status_group.value}",
            tier_index=t_idx,
          )
    return None

  @staticmethod
  def _group_tiers_by_geo(
    prefs: tuple[BindingHint, ...],
  ) -> list[
    tuple[
      tuple[str | None, str | None, str | None], list[tuple[int, BindingHint]]
    ]
  ]:
    runs: list[
      tuple[
        tuple[str | None, str | None, str | None], list[tuple[int, BindingHint]]
      ]
    ] = []
    for idx, tier in enumerate(prefs):
      gk = tier.geo_key()
      if runs and runs[-1][0] == gk:
        runs[-1][1].append((idx, tier))
      else:
        runs.append((gk, [(idx, tier)]))
    return runs

  def _feed_matches_tier_regional(
    self,
    tier: BindingHint,
    ch: ChannelInfo,
    feed: FeedInfo,
  ) -> bool:
    if tier.country is None:
      return False
    if (
      tier.fast is not None
      and self._feed_is_fast.get((ch.id, feed.id), False) != tier.fast
    ):
      return False
    if tier.lang is not None and tier.lang not in feed.languages:
      return False
    c_code = tier.country
    for ba in feed.broadcast_area:
      if ba.startswith("r/"):
        rc = ba[2:].upper()
        if (
          rc in self._non_global_regions
          and c_code in self._tax.region_countries.get(rc, frozenset())
        ):
          return True
    return False

  def _pick_feed_regional(
    self,
    target_cid: str,
    tier: BindingHint,
    parsed: MatchQuery,
    *,
    feed_override: str | None = None,
  ) -> str | None:
    tgt_ch = self.channels.get(target_cid)
    if tgt_ch is None:
      return None
    if feed_override:
      ov = self.feeds_by_key.get((target_cid, feed_override))
      if ov is not None and self._feed_matches_tier_regional(tier, tgt_ch, ov):
        return ov.id
    fds = self.feeds_by_ch.get(target_cid, [])
    if len(fds) == 1:
      return fds[0].id
    matching = [
      f for f in fds if self._feed_matches_tier_regional(tier, tgt_ch, f)
    ]
    if len(matching) == 1:
      return matching[0].id
    if len(matching) > 1 and tier.country is not None:
      c_code = tier.country
      scored: list[tuple[int, bool, str]] = []
      for f in matching:
        min_sz = min(
          (
            len(self._tax.region_countries.get(ba[2:].upper(), ()))
            for ba in f.broadcast_area
            if ba.startswith("r/")
            and ba[2:].upper() in self._non_global_regions
            and c_code
            in self._tax.region_countries.get(ba[2:].upper(), frozenset())
          ),
          default=999,
        )
        scored.append((min_sz, not f.is_main, f.id))
      scored.sort()
      if len(scored) == 1 or scored[0][0] < scored[1][0]:
        return scored[0][2]
    return self.pick_feed(target_cid, tier, parsed, feed_override=feed_override)

  def _run_regional_ba_title(
    self,
    parsed: MatchQuery,
    level_queries: dict[str, str],
    q_fl: str,
  ) -> MatchResult | None:
    p_lang = (
      parsed.preferences[0].lang
      if (parsed.primary_has_lang and parsed.preferences)
      else None
    )
    for t_idx, tier in enumerate(parsed.preferences):
      if tier.country is None:
        continue
      if p_lang == "fra" and tier.lang and tier.lang != "fra":
        continue
      for status_group in self._ACTIVE_STATUS_GROUPS:
        for lvl in self._BAND1_LEVELS:
          hits = self._lookup_level(
            level_queries[lvl], status_group, lvl, tier, regional=True
          )
          if len(hits) == 1:
            return self._build_match_result(
              hits[0],
              tier,
              parsed,
              band="Band1",
              step=f"reg_ba:{lvl}_{status_group.value}",
              tier_index=t_idx,
              regional=True,
            )
        cf_hit = self._lookup_channel_feed(
          q_fl,
          [(t_idx, tier)],
          parsed,
          status_groups=(status_group,),
          regional=True,
        )
        if cf_hit is not None:
          return cf_hit
    return None

  def _run_band1_title(
    self,
    title: str,
    parsed: MatchQuery,
  ) -> MatchResult | None:
    q_ex = exact_norm(title)
    q_fl = folded_norm(title)
    q_cp = compact_norm(title)

    level_queries = {
      "L0_exact_primary": q_ex,
      "L1_exact_alt": q_ex,
      "L2_folded_primary": q_fl,
      "L2_folded_alt": q_fl,
      "L3_compact_primary": q_cp if len(q_cp) >= 3 else "",
      "L3_compact_alt": q_cp if len(q_cp) >= 3 else "",
    }
    level_passes: tuple[tuple[str, ...], ...] = (
      ("L0_exact_primary", "L1_exact_alt"),
      (
        "L2_folded_primary",
        "L3_compact_primary",
        "L2_folded_alt",
        "L3_compact_alt",
      ),
    )

    for _, run_tiers in self._group_tiers_by_geo(parsed.preferences):
      for pass_levels in level_passes:
        for t_idx, tier in run_tiers:
          for status_group in self._ACTIVE_STATUS_GROUPS:
            for lvl in pass_levels:
              hits = self._narrow_domestic(
                self._lookup_level(level_queries[lvl], status_group, lvl, tier),
                tier,
              )
              if len(hits) == 1:
                return self._build_match_result(
                  hits[0],
                  tier,
                  parsed,
                  band="Band1",
                  step=f"{lvl}_{status_group.value}",
                  tier_index=t_idx,
                )
              if len(hits) > 1:
                break

      cf_hit = self._lookup_channel_feed(q_fl, run_tiers, parsed)
      if cf_hit is not None:
        return cf_hit

    reg_hit = self._run_regional_ba_title(parsed, level_queries, q_fl)
    if reg_hit is not None:
      return reg_hit

    prim_tiers = self._primary_scope_tiers(parsed, require_lang=False)
    for pass_levels in level_passes:
      for t_idx, tier in prim_tiers:
        for lvl in pass_levels:
          hits = self._narrow_domestic(
            self._lookup_level(
              level_queries[lvl], ChannelStatusGroup.CLOSED, lvl, tier
            ),
            tier,
          )
          if len(hits) == 1:
            return self._build_match_result(
              hits[0],
              tier,
              parsed,
              band="Band1",
              step=f"{lvl}_{ChannelStatusGroup.CLOSED.value}",
              tier_index=t_idx,
              is_closed=True,
            )
          if len(hits) > 1:
            break
    return None

  def _extract_ota_signals(
    self, parsed: MatchQuery
  ) -> tuple[str | None, list[str], str | None, str | None]:
    title = parsed.raw_title
    upper_title = title.upper()

    callsigns: list[str] = []
    for raw_hint in parsed.callsign_hints:
      for cand in callsign_keys(raw_hint, min_norm_len=1, min_stem_len=4):
        if cand not in callsigns:
          callsigns.append(cand)

    for regex in (_CALLSIGN_US_RE, _CALLSIGN_CA_RE):
      for m in regex.finditer(upper_title):
        stem = m.group(1)
        suf = m.group(2)
        in_parens = m.start() > 0 and upper_title[m.start() - 1] == "("
        if not suf and (
          stem in ALWAYS_NON_CALLSIGN_WORDS
          or (not in_parens and stem in NON_CALLSIGN_WORDS)
        ):
          continue
        full = f"{stem}{suf}" if suf else stem
        for cand in (full, stem):
          if cand not in callsigns:
            callsigns.append(cand)

    net_cid: str | None = parsed.affiliate_channel_id
    if net_cid is None:
      for pat, cid in _BROADCAST_NETWORK_PATTERNS:
        if pat.search(title):
          net_cid = cid
          break

    if net_cid is not None and not any(
      self._tier_feeds_for_channel(net_cid, tier) for tier in parsed.preferences
    ):
      net_cid = None

    subdiv_code = parsed.subdivision_hint
    city_phrase: str | None = None
    if parsed.location_hints:
      city_phrase = parsed.location_hints[-1]
    else:
      bm = _BRACKET_CITY_RE.search(title)
      if bm:
        city_phrase = bm.group(1).strip()
      else:
        rem = title
        for pat, _ in _BROADCAST_NETWORK_PATTERNS:
          rem = pat.sub(" ", rem)
        rem = _PARENS_OR_BRACKETS_RE.sub(" ", rem)
        for regex in (_CALLSIGN_US_RE, _CALLSIGN_CA_RE):
          rem = regex.sub(" ", rem)
        rem = _CHANNEL_NUM_RE.sub(" ", rem)
        rem = _OTA_NOISE_TOKENS_RE.sub(" ", rem)
        rem = " ".join(_SEP_CHARS_RE.sub(" ", rem).split()).strip()
        if rem:
          tokens = rem.split()
          if len(tokens) >= 2 and len(tokens[-1]) == 2 and tokens[-1].isalpha():
            tail = tokens[-1].upper()
            resolved_sub = None
            for cc in ("US", "CA"):
              try:
                resolved_sub = self._tax.resolve_subdivision(tail, country=cc)
                break
              except ValueError:
                pass
            if resolved_sub:
              subdiv_code = subdiv_code or resolved_sub
              rem = " ".join(tokens[:-1]).strip()
          city_phrase = rem or None

    if (
      _SPINOFF_MODIFIER_RE.search(title)
      and parsed.affiliate_channel_id is None
      and not callsigns
    ):
      return (None, [], None, None)

    return (net_cid, callsigns, city_phrase, subdiv_code)

  def _resolve_independent_by_callsign(
    self,
    callsigns: list[str],
    parsed: MatchQuery,
    *,
    allow_global_feed_callsigns: bool = True,
  ) -> MatchResult | None:
    cs_levels = (
      "L0_exact_primary",
      "L1_exact_alt",
      "L2_folded_primary",
      "L2_folded_alt",
    )
    for t_idx, tier in enumerate(parsed.preferences):
      for status_group in self._ACTIVE_STATUS_GROUPS:
        for call in callsigns:
          c_ex = call.casefold()
          c_fl = folded_norm(call)
          for lvl in cs_levels:
            q = c_ex if lvl.startswith(("L0", "L1")) else c_fl
            hits = self._narrow_domestic(
              self._lookup_level(q, status_group, lvl, tier), tier
            )
            if len(hits) == 1:
              return self._build_match_result(
                hits[0],
                tier,
                parsed,
                band="Band2",
                step=f"standalone_callsign_{call}",
                tier_index=t_idx,
              )

      if not allow_global_feed_callsigns:
        continue

      matched_pairs: set[tuple[str, str]] = set()
      first_call = ""
      for call in callsigns:
        c_norm = _ALNUM_STRIP_RE.sub("", call.upper())
        for cid, fid in self._global_feed_callsigns.get(c_norm, set()):
          ch = self.channels.get(cid)
          fobj = self.feeds_by_key.get((cid, fid))
          if (
            ch is not None
            and fobj is not None
            and tier.matches_feed(
              ch, fobj, self._tax, feed_is_fast=self._feed_is_fast
            )
          ):
            matched_pairs.add((cid, fid))
            if not first_call:
              first_call = call
      if len(matched_pairs) == 1:
        tgt_cid, fid = next(iter(matched_pairs))
        return MatchResult(
          status="matched",
          channel_id=tgt_cid,
          feed_id=fid,
          band="Band2",
          step=f"unique_feed_callsign_{first_call}",
          tier_index=t_idx,
        )
    return None

  def _run_band2(self, parsed: MatchQuery) -> MatchResult | None:
    if not self.enable_band2:
      return None
    net_cid, callsigns, city_phrase, subdiv_code = self._extract_ota_signals(
      parsed
    )

    if net_cid is None:
      if callsigns:
        return self._resolve_independent_by_callsign(
          callsigns,
          parsed,
          allow_global_feed_callsigns=not bool(
            _SPINOFF_MODIFIER_RE.search(parsed.raw_title)
          ),
        )
      return None

    if callsigns:
      feed_cands: set[str] = set()
      cmap = self._feed_callsigns.get(net_cid, {})
      for call in callsigns:
        c_norm = _ALNUM_STRIP_RE.sub("", call.upper())
        for try_key in (c_norm, f"{c_norm}DT", f"{c_norm}TV", f"{c_norm}CD"):
          feed_cands |= cmap.get(try_key, set())
      if len(feed_cands) == 1:
        return MatchResult(
          status="matched",
          channel_id=net_cid,
          feed_id=next(iter(feed_cands)),
          band="Band2",
          step="network_callsign",
          tier_index=0,
        )
      if len(feed_cands) > 1:
        raw_cs = _ALNUM_STRIP_RE.sub("", callsigns[0].upper())
        exact_hits = [
          fid
          for fid in feed_cands
          if _ALNUM_STRIP_RE.sub("", fid.upper()) == raw_cs
        ]
        if len(exact_hits) == 1:
          return MatchResult(
            status="matched",
            channel_id=net_cid,
            feed_id=exact_hits[0],
            band="Band2",
            step="network_callsign",
            tier_index=0,
          )
      indep = self._resolve_independent_by_callsign(
        callsigns, parsed, allow_global_feed_callsigns=False
      )
      if indep is not None:
        return indep

    matched_city_codes: set[str] = set()
    resolved_geo_qualifier = bool(parsed.location_hints or subdiv_code)
    allowed_countries: set[str] = set()
    for tier in parsed.preferences:
      if tier.country:
        allowed_countries.add(tier.country)
      if tier.region:
        allowed_countries |= self._tax.region_countries.get(
          tier.region, frozenset()
        )

    if city_phrase:
      sub_phrases = [city_phrase] + [
        p.strip() for p in re.split(r"[-/]", city_phrase) if p.strip()
      ]
      for cand_name in sub_phrases:
        found = self._tax.find_cities(
          cand_name,
          countries=allowed_countries or None,
          subdivision=subdiv_code,
        )
        if found:
          matched_city_codes |= {c.code for c in found}
          resolved_geo_qualifier = True
          break

    if not callsigns and not resolved_geo_qualifier:
      return None

    if matched_city_codes or subdiv_code:
      feed_hits: list[FeedInfo] = []
      city_fl = folded_norm(city_phrase or "")
      for f in self.feeds_by_ch.get(net_cid, []):
        key = (net_cid, f.id)
        f_cities = self._feed_cities.get(key, frozenset())
        f_subs = self._feed_subdivs.get(key, frozenset())
        if (
          matched_city_codes
          and (f_cities & matched_city_codes)
          and (subdiv_code is None or subdiv_code in f_subs or not f_subs)
        ):
          feed_hits.append(f)
          continue
        if city_fl and any(
          folded_norm(fn) == city_fl for fn in (f.name, *f.alt_names)
        ):
          feed_hits.append(f)
      if len(feed_hits) == 1:
        return MatchResult(
          status="matched",
          channel_id=net_cid,
          feed_id=feed_hits[0].id,
          band="Band2",
          step="network_city",
          tier_index=0,
        )

    if not callsigns:
      if subdiv_code:
        subdivs = {subdiv_code}
      elif city_phrase:
        subdivs = {
          c.subdivision
          for c in self._tax.find_cities(
            city_phrase, countries=allowed_countries or None
          )
          if c.subdivision
        }
      else:
        subdivs = set()
      if len(subdivs) == 1:
        sfids = self._net_subdiv_feeds.get(
          (net_cid, next(iter(subdivs))), set()
        )
        if len(sfids) == 1:
          return MatchResult(
            status="matched",
            channel_id=net_cid,
            feed_id=next(iter(sfids)),
            band="Band2",
            step="network_unique_subdiv",
            tier_index=0,
          )

    return MatchResult(
      status="missing_affiliate_feed",
      band="Band2",
      step="missing_affiliate_feed",
      candidate_channel_id=net_cid,
      detail=f"calls={callsigns} city={city_phrase!r} sub={subdiv_code!r}",
    )

  def _band3_candidates(
    self,
    title: str,
    lang_codes: tuple[str, ...],
  ) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    seen: set[str] = {folded_norm(title)}

    def emit(step_num: int, step_name: str, s: str) -> str:
      cleaned = " ".join(s.split()).strip(" -:./")
      fl = folded_norm(cleaned)
      if len(fl) >= 3 and fl not in seen:
        seen.add(fl)
        out.append((step_num, step_name, cleaned))
      return cleaned

    s1 = title
    spa_echo = _B3_SPA_ECHO_RE if "spa" in lang_codes else None
    for _ in range(4):
      nxt = _B3_DIR_ECHO_RE.sub("", s1).strip()
      if nxt == s1 and spa_echo is not None:
        nxt = spa_echo.sub("", s1).strip()
      if nxt == s1 or len(folded_norm(nxt)) < 3:
        break
      s1 = emit(1, "B3_1_dir_echo", nxt)

    if self.max_band3_step < 2:
      return out

    for lang_code in lang_codes:
      prof = self._lang_registry.profiles.get(lang_code)
      if prof is None:
        continue
      s2 = s1
      if prof.trail_media_re is not None:
        for _ in range(2):
          nxt = prof.trail_media_re.sub("", s2).strip()
          if nxt == s2 or len(folded_norm(nxt)) < 3:
            break
          s2 = emit(2, "B3_2_media_suffix", nxt)

      bases = (s1, s2) if s2 != s1 else (s1,)
      lead_art_forms: list[str] = []
      if prof.lead_article_re is not None:
        for base in bases:
          nxt = prof.lead_article_re.sub("", base.strip()).strip()
          if nxt != base.strip() and len(folded_norm(nxt)) >= 3:
            lead_art_forms.append(emit(2, "B3_2_lead_article", nxt))

      if prof.lead_media_re is not None:
        for base in (*bases, *lead_art_forms):
          nxt = prof.lead_media_re.sub("", base.strip()).strip()
          if nxt != base.strip() and len(folded_norm(nxt)) >= 3:
            emit(2, "B3_2_lead_media", nxt)

    return out

  def _match_band3_candidate(
    self,
    cand: str,
    step_name: str,
    t_idx: int,
    tier: BindingHint,
    parsed: MatchQuery,
  ) -> MatchResult | None:
    q_fl = folded_norm(cand)
    q_cp = compact_norm(cand)
    q_map = {
      "L2_folded_primary": q_fl,
      "L2_folded_alt": q_fl,
      "L3_compact_primary": q_cp if len(q_cp) >= 3 else "",
      "L3_compact_alt": q_cp if len(q_cp) >= 3 else "",
    }
    for status_group in self._ACTIVE_STATUS_GROUPS:
      for lvl in self._BAND3_LEVELS:
        hits = self._narrow_domestic(
          self._lookup_level(q_map[lvl], status_group, lvl, tier), tier
        )
        if len(hits) == 1:
          return self._build_match_result(
            hits[0],
            tier,
            parsed,
            band="Band3",
            step=f"{step_name}:{lvl}_{status_group.value}",
            tier_index=t_idx,
          )
        if len(hits) > 1:
          break
    return None

  def _run_band3(self, parsed: MatchQuery) -> MatchResult | None:
    if self.max_band3_step <= 0:
      return None

    lossy_tiers = self._primary_scope_tiers(parsed)
    if not lossy_tiers:
      return None

    tier_langs = [
      (t_idx, tier, self._lang_registry.active_languages_for_tier(tier))
      for t_idx, tier in lossy_tiers
    ]
    all_same_langs = len({langs for _, _, langs in tier_langs}) == 1

    for title_src in (parsed.raw_title, *parsed.fallback_titles):
      cands_by_langs: dict[tuple[str, ...], list[tuple[int, str, str]]] = {}
      for _, _, langs in tier_langs:
        if langs not in cands_by_langs:
          cands_by_langs[langs] = self._band3_candidates(title_src, langs)

      if all_same_langs:
        for step_num, step_name, cand in cands_by_langs[tier_langs[0][2]]:
          if step_num > self.max_band3_step:
            continue
          for t_idx, tier, _ in tier_langs:
            hit = self._match_band3_candidate(
              cand, step_name, t_idx, tier, parsed
            )
            if hit is not None:
              return hit
      else:
        for step_target in range(1, self.max_band3_step + 1):
          for t_idx, tier, langs in tier_langs:
            for step_num, step_name, cand in cands_by_langs[langs]:
              if step_num == step_target:
                hit = self._match_band3_candidate(
                  cand, step_name, t_idx, tier, parsed
                )
                if hit is not None:
                  return hit

    if parsed.callsign_fallbacks:
      cs_hit = self._run_unambiguous_callsign_fallbacks(parsed, compact=False)
      if cs_hit is not None:
        return cs_hit

    if self.max_band3_step >= 2:
      sym_hit = self._run_symmetric_band3(parsed)
      if sym_hit is not None:
        return sym_hit

    if parsed.callsign_fallbacks:
      return self._run_unambiguous_callsign_fallbacks(parsed, compact=True)
    return None

  def _run_unambiguous_callsign_fallbacks(
    self, parsed: MatchQuery, *, compact: bool = False
  ) -> MatchResult | None:
    primary_tiers = self._primary_scope_tiers(parsed)
    if not primary_tiers:
      return None

    primary_lvl = "L3_compact_primary" if compact else "L0_exact_primary"
    alt_lvl = "L3_compact_alt" if compact else "L1_exact_alt"
    for cs_fb in parsed.callsign_fallbacks:
      q = compact_norm(cs_fb) if compact else exact_norm(cs_fb)
      if not q or (compact and len(q) < 3):
        continue
      for t_idx, tier in primary_tiers:
        primary_hits = self._lookup_level(
          q, ChannelStatusGroup.ACTIVE, primary_lvl, tier
        )
        alt_hits = self._lookup_level(
          q, ChannelStatusGroup.ACTIVE, alt_lvl, tier
        )
        primary_cids = {h[0] for h in primary_hits}
        union_map: dict[str, tuple[str, str | None, str]] = {}
        for h in (*primary_hits, *alt_hits):
          if h[0] not in union_map:
            union_map[h[0]] = h
        hits = self._narrow_domestic(list(union_map.values()), tier)
        if len(hits) == 1:
          tgt_cid = hits[0][0]
          if compact and tgt_cid not in primary_cids:
            break
          lvl = primary_lvl if tgt_cid in primary_cids else alt_lvl
          return self._build_match_result(
            hits[0],
            tier,
            parsed,
            band="Band1",
            step=f"cs_fallback:{lvl}_active",
            tier_index=t_idx,
          )
        if len(hits) > 1:
          break
    return None

  def _run_symmetric_band3(self, parsed: MatchQuery) -> MatchResult | None:
    sym_tiers = self._primary_scope_tiers(parsed, strict_non_eng_lang=True)
    if not sym_tiers:
      return None

    is_fast_cat = bool(
      parsed.preferences and parsed.preferences[0].fast is True
    )
    for title_src in (parsed.raw_title, *parsed.fallback_titles):
      for kind in self._sym_kinds:
        tiers_here = [
          (orig_idx, t)
          for orig_idx, t in sym_tiers
          if not (is_fast_cat and kind != "lead_article" and t.fast is not True)
        ]
        for t_idx, tier in tiers_here:
          for lang_code in self._lang_registry.active_languages_for_tier(tier):
            prof = self._lang_registry.profiles.get(lang_code)
            if prof is None:
              continue
            for q in prof.query_stripped_variants(title_src, kind):
              for status_group in self._ACTIVE_STATUS_GROUPS:
                raw_cids = self._sym_idx[(status_group, lang_code, kind)].get(q)
                if not raw_cids:
                  continue
                hits = self._narrow_domestic(
                  self._resolve_cids(raw_cids, status_group, tier), tier
                )
                if len(hits) == 1:
                  return self._build_match_result(
                    hits[0],
                    tier,
                    parsed,
                    band="Band3",
                    step=f"B3_sym_{lang_code}_{kind}_{status_group.value}",
                    tier_index=t_idx,
                  )
                if len(hits) > 1:
                  break
    return None

  def match(
    self,
    parsed: MatchQuery,
    *,
    overrides: PlaylistOverrides | None = None,
  ) -> MatchResult:
    """Execute Band 0 overrides -> Band 1 -> Band 2 -> optional -> Band 3."""
    if parsed.is_separator:
      return MatchResult(status="unmatched")

    active_overrides = overrides if overrides is not None else self.overrides
    is_dropped = parsed.dropped or not parsed.raw_title
    if active_overrides is not None and (
      not is_dropped or parsed.source_id is not None
    ):
      r0 = active_overrides.match(
        parsed,
        self.pick_feed,
        source_id_only=is_dropped,
      )
      if r0 is not None:
        return r0

    if is_dropped:
      return MatchResult(status="unmatched")

    r1 = self._run_band1_title(parsed.raw_title, parsed)
    if r1 is not None:
      return r1

    if parsed.ota_affiliates:
      r2 = self._run_band2(parsed)
      if r2 is not None:
        return r2

    for fb_title in parsed.fallback_titles:
      r1_fb = self._run_band1_title(fb_title, parsed)
      if r1_fb is not None:
        return MatchResult(
          status=r1_fb.status,
          channel_id=r1_fb.channel_id,
          feed_id=r1_fb.feed_id,
          band=r1_fb.band,
          step=f"opt_strip:{r1_fb.step}",
          tier_index=r1_fb.tier_index,
          is_closed=r1_fb.is_closed,
        )

    r3 = self._run_band3(parsed)
    if r3 is not None:
      return r3

    return MatchResult(status="unmatched")


_MATCHER_CACHE: dict[tuple[Path, str, Path, str], ThreeBandMatcher] = {}


def _clear_matcher_cache() -> None:
  _MATCHER_CACHE.clear()


register_cache_clear_hook(_clear_matcher_cache)
