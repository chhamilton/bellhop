"""Pure semantic `(Language x Genre)` grouping, dedup, and canonical selection.

Replaces 1D dial-contiguous segmentation with deterministic semantic buckets:
  - Fixed opinionated genre precedence over `iptv-org` channel categories.
  - Primary language always retains all non-empty macro genres (including small
    `Shopping` and `Religious` categories).
  - Non-primary languages reaching `SEMANTIC_GROUP_MIN_COUNT` (`>= 4`) distinct
    channels earn dedicated groups; themes reaching `>= 4` within that language
    split into `<Language> - <Genre>` and smaller themes fold into
    `<Language> - Other` (or `<Language>` when no theme splits).
  - Minority languages below threshold merge into
    `"International & Multicultural"`, or `<Language>` when only a single
    minority language is present.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from bellhop.common.dial import SUBCHANNEL_CHNO_BASE, dial_sort_key
from bellhop.common.text_utils import ISO1_TO_ISO3, ISO3_TO_ISO1
from bellhop.pipeline.iptv_org import normalize_country_iso2
from bellhop.pipeline.matching.engine import ThreeBandMatcher, feed_res_stem
from bellhop.pipeline.matching.side_caches import SideACacheEntry
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  PipelineProgressCallback,
  PipelineProgressEvent,
)

SEMANTIC_GROUP_MIN_COUNT = 4

GENRE_EDITORIAL_ORDER: tuple[str, ...] = (
  "Broadcast & Networks",
  "News & Info",
  "Sports",
  "Movies",
  "Entertainment & Lifestyle",
  "Science & Docs",
  "Kids & Family",
  "Music & Audio",
  "Shopping",
  "Religious",
  "Adult",
)

LEAF_GENRE_PRIORITY: tuple[tuple[str, str], ...] = (
  ("sports", "Sports"),
  ("sports_overflow", "Sports"),
  ("outdoor", "Sports"),
  ("auto", "Sports"),
  ("news", "News & Info"),
  ("business", "News & Info"),
  ("weather", "News & Info"),
  ("legislative", "News & Info"),
  ("kids", "Kids & Family"),
  ("animation", "Kids & Family"),
  ("family", "Kids & Family"),
  ("movies", "Movies"),
  ("classic", "Movies"),
  ("documentary", "Science & Docs"),
  ("science", "Science & Docs"),
  ("education", "Science & Docs"),
  ("music", "Music & Audio"),
  ("relax", "Music & Audio"),
  ("shop", "Shopping"),
  ("religious", "Religious"),
  ("entertainment", "Entertainment & Lifestyle"),
  ("series", "Entertainment & Lifestyle"),
  ("comedy", "Entertainment & Lifestyle"),
  ("lifestyle", "Entertainment & Lifestyle"),
  ("cooking", "Entertainment & Lifestyle"),
  ("travel", "Entertainment & Lifestyle"),
  ("culture", "Entertainment & Lifestyle"),
  ("fashion", "Entertainment & Lifestyle"),
  ("health", "Entertainment & Lifestyle"),
  ("general", "Broadcast & Networks"),
  ("public", "Broadcast & Networks"),
  ("xxx", "Adult"),
)

_PRIORITY_BY_LEAF: dict[str, tuple[int, str]] = {
  leaf: (idx, macro) for idx, (leaf, macro) in enumerate(LEAF_GENRE_PRIORITY)
}
MACRO_GENRE_MAP: dict[str, str] = {
  leaf: macro for leaf, macro in LEAF_GENRE_PRIORITY
}
_GENRE_ORDER_INDEX: dict[str, int] = {
  name: idx for idx, name in enumerate(GENRE_EDITORIAL_ORDER)
}

LANG_DISPLAY_NAMES: dict[str, str] = {
  "eng": "English",
  "fra": "French",
  "spa": "Spanish",
  "ita": "Italian",
  "ara": "Arabic",
  "por": "Portuguese",
  "deu": "German",
  "ell": "Greek",
  "zho": "Chinese",
  "cmn": "Mandarin",
  "yue": "Cantonese",
  "hin": "Hindi",
  "pan": "Punjabi",
  "urd": "Urdu",
  "tgl": "Filipino",
  "rus": "Russian",
  "ukr": "Ukrainian",
  "pol": "Polish",
  "ron": "Romanian",
  "tur": "Turkish",
  "vie": "Vietnamese",
  "jpn": "Japanese",
  "kor": "Korean",
  "tam": "Tamil",
  "ben": "Bengali",
  "heb": "Hebrew",
  "fas": "Persian",
  "nld": "Dutch",
  "mal": "Malayalam",
  "mar": "Marathi",
  "tel": "Telugu",
  "hrv": "Croatian",
  "srp": "Serbian",
  "iku": "Inuktitut",
}

SPORTS_OVERFLOW_RE = re.compile(
  r"\b(?:center\s+ice|centre\s+ice|league\s+pass|extra\s+innings|sunday\s+ticket|direct\s+kick|sports\s+programming)\b",
  re.IGNORECASE,
)

# Whole-word fallback applied only when `iptv-org` lacks category tags
WORD_GENRE_FALLBACK: tuple[tuple[re.Pattern[str], str], ...] = (
  (SPORTS_OVERFLOW_RE, "sports_overflow"),
  (
    re.compile(
      r"\b(?:sports?|rds\d*|tsn\d*|sportsnet|espn\d*|fs1|fs2|nhl|nba|nfl|mlb|golf|hpitv|bein|dazn|eurosport|nesn|msg)\b",
      re.IGNORECASE,
    ),
    "sports",
  ),
  (
    re.compile(
      r"\b(?:movies?|movietime|cinema|cinepop|super\s*ecran|crave\d*|hbo\d*|starz\d*|showtime|cinemax|tcm|amc|sundance|ifc|super\s+channel|hollywood\s+suite|silver\s+screen|frissons)\b",
      re.IGNORECASE,
    ),
    "movies",
  ),
  (
    re.compile(
      r"\b(?:news|nouvelles|cnn|hln|fox\s+business|rdi|lcn|cp24|cnbc|msnbc|bloomberg|weather|meteo|meteomedia|legislature|assemblee|parliament|c-span|cspan|cpac|qub|euronews|france\s*24|al\s+jazeera)\b",
      re.IGNORECASE,
    ),
    "news",
  ),
  (
    re.compile(
      r"\b(?:kids?|youth\s+television|ytv|treehouse|disney|cartoon|boomerang|nickelodeon|nickjr|nicktoons|teletoon|tiji|yoopa|gulli|babytv)\b",
      re.IGNORECASE,
    ),
    "kids",
  ),
  (
    re.compile(
      r"\b(?:nature|wild|science|smithsonian|history|historia|explora|discovery|national\s+geographic|nat\s+geo|animal\s+planet|planete|canal\s+d|savoir)\b",
      re.IGNORECASE,
    ),
    "documentary",
  ),
  (
    re.compile(
      r"\b(?:stingray|music\s+choice|music|musique|much|cmt|axs|mezzo|mtv\s+live|mtv\s+classic|ami-audio|canal\s+m)\b",
      re.IGNORECASE,
    ),
    "music",
  ),
  (
    re.compile(
      r"\b(?:shopping|qvc\d*|hsn\d*|shop\s*hq|tsc\b|jewelry\s*tv)\b",
      re.IGNORECASE,
    ),
    "shop",
  ),
  (
    re.compile(
      r"\b(?:ewtn|daystar|tbn|faith|religious|christian|catholic|gospel|islam|muslim)\b",
      re.IGNORECASE,
    ),
    "religious",
  ),
  (
    re.compile(
      r"\b(?:slice|w\s+network|ctv\s+life|home\s+network|flavour|hgtv|food\s+network|cooking|magnolia|tlc|bravo|casa|zeste|canal\s+vie|cottage|makeful)\b",
      re.IGNORECASE,
    ),
    "lifestyle",
  ),
  (
    re.compile(
      r"\b(?:ctv\s+drama|ctv\s+comedy|ctv\s+sci-fi|showcase|e!|a&e|usa\s+network|tnt|tbs|trutv|syfy|comedy|bet|vh1|mtv|hallmark|game\s+tv|game\s+show|gsn|evasion|prise\s*2|adult\s+swim|fx|fxx|lifetime|addik|series|temoin|elle\s+fictions)\b",
      re.IGNORECASE,
    ),
    "entertainment",
  ),
  (
    re.compile(
      r"\b(?:radio-canada|cbc|ctv|global|citytv|noovo|tva|tele-quebec|abc|cbs|nbc|fox|pbs|cw|ion|metv|omni|unis|tv5|artv|ami-tv|ami-tele|tfo)\b",
      re.IGNORECASE,
    ),
    "general",
  ),
)

_EXPLICIT_SD_RE = re.compile(r"\bSD\b", re.IGNORECASE)
_SLOT_HD_NAME_RE = re.compile(r"\b(?:HD|FHD|4K|UHD)\b", re.IGNORECASE)
_SLOT_HD_CALLSIGN_RE = re.compile(
  r"(?:HD|HDA|HDP|HDW|FHD|-HD|-DT)$", re.IGNORECASE
)
_QUALITY_TIER_RANK: dict[str, int] = {
  "4k": 4,
  "fhd": 3,
  "hd": 2,
  "unknown": 1,
  "sd": 0,
}


@dataclass(slots=True)
class EmittedGroupingPlan:
  """Deduplication and semantic category plan for Phase (5) export."""

  semantic_categories: list[str]
  canonical_by_chno: dict[int, MappedChannel]
  semantic_group_by_chno: dict[int, str]
  is_duplicate_by_chno: dict[int, bool]


def _normalize_iso3_lang(lang: str | None) -> str | None:
  if not lang:
    return None
  low = lang.strip().lower()
  if not low:
    return None
  if low in ISO1_TO_ISO3:
    return ISO1_TO_ISO3[low]
  if low in ISO3_TO_ISO1:
    return ISO1_TO_ISO3.get(ISO3_TO_ISO1[low], low)
  return low[:3] if len(low) >= 3 else None


def _fallback_genre_from_title(name: str, callsign: str | None) -> str | None:
  hay = f"{name} {callsign or ''}"
  for pattern, genre_key in WORD_GENRE_FALLBACK:
    if pattern.search(hay):
      return genre_key
  return None


def select_macro_genre(categories: Sequence[str]) -> str | None:
  """Select canonical macro genre using `LEAF_GENRE_PRIORITY` precedence."""
  best: tuple[int, str] | None = None
  for cat in categories:
    hit = _PRIORITY_BY_LEAF.get(cat.strip().lower())
    if hit is not None and (best is None or hit[0] < best[0]):
      best = hit
  return best[1] if best is not None else None


def enrich_channel_semantics(
  channels: Sequence[LineupChannel],
  *,
  side_a_matches: Mapping[str, SideACacheEntry] | None = None,
  matcher: ThreeBandMatcher | None = None,
  country: str = "CAN",
  on_step: Callable[[int, int, str], None] | None = None,
) -> None:
  """Populate canonical `tvg_id`, `iptv_feed_id`, `lang_iso3`, & `macro_genre`.

  Mutates the channel metadata fields in place from `iptv-org` & fallbacks.
  """
  iso2_country = normalize_country_iso2(country)
  total_ch = len(channels)
  step = max(1, min(25, total_ch // 20)) if total_ch else 1

  for idx, ch in enumerate(channels, start=1):
    if on_step is not None and (idx % step == 0 or idx == total_ch):
      on_step(idx, total_ch, ch.name)

    sa_entry: SideACacheEntry | None = None
    if side_a_matches is not None:
      sid_key = ch.gracenote_station_id or ch.channel_id
      sa_entry = side_a_matches.get(sid_key)

    matched_cid: str | None = None
    matched_fid: str | None = ch.iptv_feed_id
    if (
      sa_entry is not None
      and sa_entry.status == "matched"
      and sa_entry.channel_id
    ):
      matched_cid = sa_entry.channel_id
      matched_fid = sa_entry.feed_id
      ch.iptv_feed_id = matched_fid
    elif ch.tvg_id and matcher is not None and matcher.has_id(ch.tvg_id):
      matched_cid = matcher.resolve_canonical(ch.tvg_id)

    info = (
      matcher.channels.get(matched_cid)
      if (matcher is not None and matched_cid is not None)
      else None
    )

    macro_genre: str | None = None
    if SPORTS_OVERFLOW_RE.search(ch.name):
      macro_genre = "Sports"

    lang_iso3: str | None = _normalize_iso3_lang(ch.lang_iso3) or None

    if info is not None and info.closed is None and matcher is not None:
      if ch.tvg_id and info.id != ch.tvg_id:
        ch.tvg_id = info.id
      if macro_genre is None:
        macro_genre = select_macro_genre(info.categories)

      feed_langs: tuple[str, ...] = ()
      if matched_fid is not None:
        fobj = matcher.feeds_by_key.get((info.id, matched_fid))
        if fobj is not None and fobj.languages:
          feed_langs = fobj.languages
      if not feed_langs:
        for fobj in matcher.feeds_by_ch.get(info.id, ()):
          if fobj.languages:
            feed_langs = fobj.languages
            break

      if feed_langs:
        matched_iso3 = _normalize_iso3_lang(feed_langs[0]) or feed_langs[0]
        matched_iso1 = ISO3_TO_ISO1.get(matched_iso3) or ISO3_TO_ISO1.get(
          feed_langs[0]
        )
        name_low = ch.name.lower()
        has_domestic_lang_hint = any(
          w in name_low
          for w in (
            "english",
            "canada",
            "canadian",
            "usa",
            "francais",
            "french",
          )
        )
        lang_conflicts = (
          matched_iso1 is not None
          and matched_iso1 != ch.language
          and (
            ch.language != "en"
            or has_domestic_lang_hint
            or info.country == "FR"
          )
        )
        if not lang_conflicts:
          lang_iso3 = matched_iso3
          if matched_iso1:
            ch.language = matched_iso1

    if macro_genre is None:
      if ch.macro_genre and ch.macro_genre in _GENRE_ORDER_INDEX:
        macro_genre = ch.macro_genre
      else:
        fb_leaf = _fallback_genre_from_title(ch.name, ch.callsign)
        if fb_leaf is not None:
          macro_genre = MACRO_GENRE_MAP.get(fb_leaf)
        elif ch.group in _GENRE_ORDER_INDEX:
          macro_genre = ch.group

    if macro_genre is None:
      macro_genre = "Broadcast & Networks"

    if (
      ch.language == "fr"
      and lang_iso3 in (None, "eng")
      and (info is None or info.country in {iso2_country, "CA", "FR"})
    ):
      lang_iso3 = "fra"
    if lang_iso3 is None:
      lang_iso3 = _normalize_iso3_lang(ch.language) or "eng"

    ch.macro_genre = macro_genre
    ch.lang_iso3 = lang_iso3


def _genre_sort_key(macro_genre: str) -> tuple[int, str]:
  idx = _GENRE_ORDER_INDEX.get(macro_genre)
  return (idx if idx is not None else len(GENRE_EDITORIAL_ORDER), macro_genre)


def _lang_display(iso3: str) -> str:
  return LANG_DISPLAY_NAMES.get(iso3, iso3.upper())


def assign_semantic_groups(
  channels: Sequence[LineupChannel],
  *,
  min_group_count: int = SEMANTIC_GROUP_MIN_COUNT,
  side_a_matches: Mapping[str, SideACacheEntry] | None = None,
  matcher: ThreeBandMatcher | None = None,
  country: str = "CAN",
  on_progress: PipelineProgressCallback | None = None,
  label: str = "",
) -> list[str]:
  """Assign pure semantic `(Language x Genre)` groups and return ordering."""
  if not channels:
    return []

  n = len(channels)
  msg = f"Grouping {label}" if label else "Grouping channels"
  if on_progress is not None:
    on_progress(
      PipelineProgressEvent(
        stage="group",
        message=msg,
        completed=0,
        total=n,
        detail=f"enriching 0/{n}",
      )
    )

  needs_enrich = (
    side_a_matches is not None
    or matcher is not None
    or any((not ch.macro_genre or not ch.lang_iso3) for ch in channels)
  )
  if needs_enrich:

    def _on_enrich(done: int, total: int, ch_name: str) -> None:
      if on_progress is not None:
        on_progress(
          PipelineProgressEvent(
            stage="group",
            message=msg,
            completed=done,
            total=total,
            detail=f"enriching {done}/{total} ({ch_name[:20]})",
          )
        )

    enrich_channel_semantics(
      channels,
      side_a_matches=side_a_matches,
      matcher=matcher,
      country=country,
      on_step=_on_enrich if on_progress is not None else None,
    )

  threshold = max(1, min_group_count)
  norm_langs = [
    _normalize_iso3_lang(ch.lang_iso3 or ch.language) or "eng"
    for ch in channels
  ]
  lang_counts = Counter(norm_langs)
  primary_lang = min(
    lang_counts.items(),
    key=lambda kv: (-kv[1], 0 if kv[0] == "eng" else 1, kv[0]),
  )[0]

  secondary_langs = sorted(
    (
      lg
      for lg, cnt in lang_counts.items()
      if lg != primary_lang and cnt >= threshold
    ),
    key=lambda lg: (-lang_counts[lg], _lang_display(lg)),
  )
  secondary_set = set(secondary_langs)

  minor_langs = sorted(
    lg
    for lg, cnt in lang_counts.items()
    if lg != primary_lang and cnt < threshold
  )
  if len(minor_langs) == 1:
    minor_label = _lang_display(minor_langs[0])
  else:
    minor_label = "International & Multicultural"

  # Track genres per language so ordering and splitting are fully deterministic
  primary_genres: set[str] = set()
  lang_theme_counts: dict[str, Counter[str]] = {
    lg: Counter() for lg in secondary_langs
  }
  for ch, lg in zip(channels, norm_langs, strict=True):
    macro = ch.macro_genre or "Broadcast & Networks"
    if lg == primary_lang:
      primary_genres.add(macro)
    elif lg in secondary_set:
      lang_theme_counts[lg][macro] += 1

  secondary_splits: dict[str, set[str]] = {}
  secondary_has_other: dict[str, bool] = {}
  for lg in secondary_langs:
    counts = lang_theme_counts[lg]
    split = {g for g, cnt in counts.items() if cnt >= threshold}
    secondary_splits[lg] = split
    secondary_has_other[lg] = any(g not in split for g in counts)

  for ch, lg in zip(channels, norm_langs, strict=True):
    macro = ch.macro_genre or "Broadcast & Networks"
    if lg == primary_lang:
      ch.group = macro
    elif lg in secondary_set:
      lang_name = _lang_display(lg)
      split = secondary_splits[lg]
      if macro in split:
        ch.group = f"{lang_name} - {macro}"
      elif split:
        ch.group = f"{lang_name} - Other"
      else:
        ch.group = lang_name
    else:
      ch.group = minor_label

  ordered_categories: list[str] = sorted(primary_genres, key=_genre_sort_key)
  for lg in secondary_langs:
    lang_name = _lang_display(lg)
    split = secondary_splits[lg]
    for g in sorted(split, key=_genre_sort_key):
      ordered_categories.append(f"{lang_name} - {g}")
    if secondary_has_other[lg]:
      ordered_categories.append(f"{lang_name} - Other" if split else lang_name)
  if minor_langs:
    ordered_categories.append(minor_label)

  if on_progress is not None:
    on_progress(
      PipelineProgressEvent(
        stage="group",
        message=msg,
        completed=n,
        total=n,
        detail=f"{len(ordered_categories)} groups",
        finished=True,
      )
    )
  return ordered_categories


def dedup_cluster_key(ch: LineupChannel) -> tuple[str, str, bool]:
  """Build deduplication & EPG-coalescing cluster key for an emitted slot.

  Preserves event-only 4K feeds (`is_4k=True`) and distinct time-shift feeds
  (`feed_res_stem(iptv_feed_id)`) as independent channels while merging SD,
  HD, and dial-mirror simulcasts onto a single cluster key.
  """
  if ch.tvg_id:
    stem = feed_res_stem(ch.iptv_feed_id) if ch.iptv_feed_id else ""
    return (ch.tvg_id, stem, bool(ch.is_4k))
  return (
    f"sid:{ch.gracenote_station_id or ch.channel_id}",
    "",
    bool(ch.is_4k),
  )


def _slot_is_hd_like(ch: LineupChannel) -> bool:
  return bool(
    ch.is_hd
    or _SLOT_HD_NAME_RE.search(ch.name)
    or (ch.callsign and _SLOT_HD_CALLSIGN_RE.search(ch.callsign))
  )


def _select_canonical_winner(cluster: Sequence[MappedChannel]) -> MappedChannel:
  sd_chnos = {
    m.channel.chno
    for m in cluster
    if not _slot_is_hd_like(m.channel) and m.channel.chno < SUBCHANNEL_CHNO_BASE
  }

  def _rank(
    m: MappedChannel,
  ) -> tuple[int, int, int, int, tuple[int, int, int]]:
    ch = m.channel
    cand_tier = m.selected.quality_tier if m.selected is not None else "unknown"
    is_hd_flag = 1 if _slot_is_hd_like(ch) else 0
    not_explicit_sd = (
      0
      if (
        _EXPLICIT_SD_RE.search(ch.name)
        or (ch.callsign and ch.callsign.upper().endswith("SD"))
      )
      else 1
    )
    matches_sd_offset = (
      1
      if (
        (is_hd_flag or ch.chno >= 600)
        and ((ch.chno - 1000) in sd_chnos or (ch.chno - 600) in sd_chnos)
      )
      else 0
    )
    tier_rank = _QUALITY_TIER_RANK.get(cand_tier, 1)
    return (
      -is_hd_flag,
      -not_explicit_sd,
      -matches_sd_offset,
      -tier_rank,
      dial_sort_key(ch.chno, ch.channel_number),
    )

  return min(cluster, key=_rank)


def resolve_emitted_groups_and_dedup(
  mappings: Sequence[MappedChannel],
  *,
  min_group_count: int = SEMANTIC_GROUP_MIN_COUNT,
) -> EmittedGroupingPlan:
  """Cluster duplicate slots, pick canonical winners, and order groups."""
  active = sorted(
    (m for m in mappings if m.selected is not None),
    key=lambda m: dial_sort_key(m.channel.chno, m.channel.channel_number),
  )
  clusters: dict[tuple[str, str, bool], list[MappedChannel]] = {}
  for m in active:
    clusters.setdefault(dedup_cluster_key(m.channel), []).append(m)

  winners: list[MappedChannel] = []
  canonical_by_chno: dict[int, MappedChannel] = {}
  is_duplicate_by_chno: dict[int, bool] = {}

  for cluster in clusters.values():
    winner = _select_canonical_winner(cluster)
    winners.append(winner)
    for m in cluster:
      canonical_by_chno[m.channel.chno] = winner
      is_duplicate_by_chno[m.channel.chno] = m is not winner

  winners.sort(
    key=lambda m: dial_sort_key(m.channel.chno, m.channel.channel_number)
  )

  has_semantic_meta = any(
    bool(m.channel.macro_genre or m.channel.lang_iso3) for m in winners
  )
  if has_semantic_meta:
    semantic_categories = assign_semantic_groups(
      [m.channel for m in winners],
      min_group_count=min_group_count,
    )
  else:
    seen_cats: dict[str, None] = {}
    for m in winners:
      grp = m.channel.group.strip() or "General"
      seen_cats.setdefault(grp, None)
    semantic_categories = list(seen_cats)

  semantic_group_by_chno: dict[int, str] = {}
  for m in active:
    winner = canonical_by_chno[m.channel.chno]
    grp = winner.channel.group.strip() or "Broadcast & Networks"
    m.channel.group = grp
    semantic_group_by_chno[m.channel.chno] = grp

  return EmittedGroupingPlan(
    semantic_categories=semantic_categories,
    canonical_by_chno=canonical_by_chno,
    semantic_group_by_chno=semantic_group_by_chno,
    is_duplicate_by_chno=is_duplicate_by_chno,
  )
