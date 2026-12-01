"""Unit tests for `ChannelMatcher` scoring, EPG plausibility, & filters."""

from __future__ import annotations

from pathlib import Path

from bellhop.config import (
  AppConfig,
  LineupConfig,
  StateConfig,
  ValidationConfig,
  XtreamConfig,
)
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import reconcile_rough_mapping
from bellhop.pipeline.matcher import ChannelMatcher, _is_plausible_native_epg
from bellhop.pipeline.models import (
  LineupChannel,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.providers.normalizer import (
  RawProviderSlot,
  normalize_provider_slots,
)
from bellhop.xtream.client import XtreamCatalog
from tests.conftest import make_test_account


def test_native_epg_plausibility_rejects_typos_and_accepts_matches() -> None:
  """Verify `_is_plausible_native_epg` filters panel EPG typos."""
  alias_specs: list[tuple[int, str, tuple[str, ...]]] = [
    (0, "Discovery Channel", ("discovery", "channel"))
  ]
  assert (
    _is_plausible_native_epg(
      "discovery.ca",
      tvg_id_lower="discoverychannel.ca",
      callsign_tok=None,
      alias_specs=alias_specs,
    )
    is True
  )
  assert (
    _is_plausible_native_epg(
      "cartoonnetwork.us",
      tvg_id_lower="discoverychannel.ca",
      callsign_tok=None,
      alias_specs=alias_specs,
    )
    is False
  )


def test_matcher_quality_tiers_backup_timeshift_and_nonlinear_filters() -> None:
  """Verify 4K > FHD > HD > SD, timeshift penalties, & 24/7 rejection."""
  streams = [
    XtreamStream(stream_id=1, name="CA | TSN 1 SD", category_name="Sports"),
    XtreamStream(stream_id=2, name="CA | TSN 1 HD", category_name="Sports"),
    XtreamStream(stream_id=3, name="CA | TSN 1 FHD", category_name="Sports"),
    XtreamStream(stream_id=4, name="CA | TSN 1 4K UHD", category_name="Sports"),
    XtreamStream(
      stream_id=5, name="CA | TSN 1 FHD (BACKUP)", category_name="Sports"
    ),
    XtreamStream(stream_id=6, name="CA | TSN 1 FHD +1", category_name="Sports"),
    XtreamStream(stream_id=8, name="[CA +1] TSN 1 FHD", category_name="Sports"),
    XtreamStream(stream_id=7, name="24/7 | TSN 1 FHD", category_name="24/7"),
  ]
  ch = LineupChannel(
    chno=1401,
    name="TSN1",
    group="Sports",
    language="en",
    regions=["ca", "us"],
    aliases=["TSN 1", "TSN1"],
  )
  cands = ChannelMatcher(streams).find_candidates(ch, limit=10)
  ranked_ids = [c.stream.stream_id for c in cands]
  # 24/7 stream (#7) is completely excluded; 4K > FHD > HD > backup/timeshift/SD
  assert 7 not in ranked_ids
  assert ranked_ids[:3] == [4, 3, 2]
  assert cands[0].quality_tier == "4k"
  ts_cand = next(c for c in cands if c.stream.stream_id == 8)
  assert "penalty:timeshift" in ts_cand.reasons


def test_matcher_foreign_region_penalties_and_spinoff_isolation() -> None:
  """Verify UK/France/foreign penalties and spinoff rejection."""
  streams = [
    XtreamStream(
      stream_id=10, name="UK | Comedy Central FHD", category_name="UK"
    ),
    XtreamStream(
      stream_id=11, name="AU | Comedy Central FHD", category_name="AU"
    ),
    XtreamStream(
      stream_id=12, name="US | Comedy Central FHD", category_name="US"
    ),
    XtreamStream(
      stream_id=20, name="FR | Canal Vie FHD", category_name="France"
    ),
    XtreamStream(
      stream_id=21, name="CA-FR | Canal Vie FHD", category_name="Canada FR"
    ),
  ]
  matcher = ChannelMatcher(streams)

  comedy = LineupChannel(
    chno=1625,
    name="Comedy Central",
    group="Entertainment",
    language="en",
    regions=["ca", "us"],
    aliases=["Comedy Central"],
  )
  cc_cands = matcher.find_candidates(comedy)
  assert cc_cands[0].stream.stream_id == 12

  canal_vie = LineupChannel(
    chno=1124,
    name="Canal Vie",
    group="Francophone",
    language="fr",
    regions=["montreal", "qc", "ca"],
    aliases=["Canal Vie"],
  )
  cv_cands = matcher.find_candidates(canal_vie)
  assert cv_cands[0].stream.stream_id == 21


def test_weighted_edit_distance_compounds_symbols_decades_and_multipass_claiming() -> (
  None
):
  """Verify brand-stem typo matching, symbol folding, & multipass claiming."""
  streams = [
    XtreamStream(
      stream_id=101,
      name="CA: CTV SCIFI HD",
      epg_channel_id="ctvscifichannel.ca",
    ),
    XtreamStream(
      stream_id=102, name="CA: DEJAVIEW", epg_channel_id="DejaView.ca"
    ),
    XtreamStream(
      stream_id=103,
      name="CA: CRIME & INVESTIGATION",
      epg_channel_id="CrimeInvestigation.ca",
    ),
    XtreamStream(
      stream_id=104,
      name="CA EN: WEATHER NETWORK HD",
      epg_channel_id="TheWeatherNetwork.ca",
    ),
    XtreamStream(stream_id=105, name="PRIME: HOLLYWOOD SUITE 70S+ ᴿᴬᵂ"),
    XtreamStream(stream_id=106, name="PRIME: HOLLYWOOD SUITE 80S & 90S ᴿᴬᵂ"),
    XtreamStream(stream_id=107, name="PRIME: HOLLYWOOD SUITE 2000S ᴿᴬᵂ"),
    XtreamStream(
      stream_id=108,
      name="CA: BNN",
      epg_channel_id="BusinessNewsNetworkBloomberg.ca",
    ),
    XtreamStream(stream_id=109, name="CA FR: CANAL Z HD"),
    XtreamStream(stream_id=110, name="CA FR: ZESTE HD"),
    XtreamStream(
      stream_id=111, name="CA EN: CTV2 BARRIE HD", epg_channel_id="CKVR.ca"
    ),
    XtreamStream(
      stream_id=112,
      name="CA FR: TELETOON HD",
      epg_channel_id="TeletoonFrench.ca",
    ),
    XtreamStream(
      stream_id=113,
      name="CA EN: CARTOON NETWORK HD",
      epg_channel_id="CartoonNetwork.ca",
    ),
    XtreamStream(stream_id=114, name="US: CNN FHD", epg_channel_id="CNN.us"),
    XtreamStream(
      stream_id=115, name="CA EN: CRAVE 1 FHD", epg_channel_id="Crave1.ca"
    ),
  ]
  matcher = ChannelMatcher(streams)

  channels = [
    LineupChannel(
      chno=1627,
      name="CTV Sci-Fi",
      group="Entertainment",
      language="en",
      regions=["ca", "us"],
      aliases=["CTV Sci-Fi"],
    ),
    LineupChannel(
      chno=636,
      name="Deja View",
      group="Entertainment",
      language="en",
      regions=["ca", "us"],
      aliases=["Deja View"],
    ),
    LineupChannel(
      chno=1638,
      name="Crime + Investigation",
      group="Entertainment",
      language="en",
      regions=["ca", "us"],
      aliases=["Crime + Investigation"],
    ),
    LineupChannel(
      chno=1505,
      name="The Weather Network",
      group="News",
      language="en",
      regions=["ca", "us"],
      aliases=["The Weather Network"],
    ),
    LineupChannel(
      chno=1315,
      name="Hollywood Suite 70s+ Movies",
      group="Movies",
      language="en",
      regions=["ca", "us"],
      aliases=["Hollywood Suite 70s+ Movies"],
    ),
    LineupChannel(
      chno=1316,
      name="Hollywood Suite 80s & 90s Movies",
      group="Movies",
      language="en",
      regions=["ca", "us"],
      aliases=["Hollywood Suite 80s & 90s Movies"],
    ),
    LineupChannel(
      chno=1317,
      name="Hollywood Suite 00s Movies",
      group="Movies",
      language="en",
      regions=["ca", "us"],
      aliases=["Hollywood Suite 00s Movies"],
    ),
    LineupChannel(
      chno=1504,
      name="BNN Bloomberg",
      group="News",
      language="en",
      regions=["ca", "us"],
      aliases=["BNN Bloomberg"],
    ),
    LineupChannel(
      chno=1121,
      name="Z",
      group="French",
      language="fr",
      regions=["qc", "ca"],
      aliases=["Z"],
    ),
    LineupChannel(
      chno=1126,
      name="Zeste",
      group="French",
      language="fr",
      regions=["qc", "ca"],
      aliases=["Zeste"],
    ),
    LineupChannel(
      chno=1259,
      name="CTV Two (Barrie)",
      group="Broadcast",
      language="en",
      callsign="CKVR",
      regions=["on", "ca"],
      aliases=["CTV Two Barrie", "CTV Two"],
    ),
    # Multipass test 1: 153 Teletoon Francais locks #112 away from English 1554
    # Cartoon Network
    LineupChannel(
      chno=153,
      name="Teletoon Francais",
      group="French — Kids",
      language="fr",
      regions=["qc", "ca"],
      aliases=["Télétoon", "Teletoon Francais"],
    ),
    LineupChannel(
      chno=1554,
      name="Cartoon Network",
      group="Kids",
      language="en",
      regions=["ca", "us"],
      aliases=["Cartoon Network", "Teletoon"],
    ),
    # Multipass test 2: 1500 CNN locks domestic #114 away from 511 CNN
    # International
    LineupChannel(
      chno=1500,
      name="CNN",
      group="News",
      language="en",
      regions=["ca", "us"],
      aliases=["CNN"],
    ),
    LineupChannel(
      chno=511,
      name="CNN International",
      group="News",
      language="en",
      regions=["ca", "us"],
      aliases=["CNN International"],
    ),
    # Multipass test 3: Dual-dial twins sharing gracenote_station_id BOTH keep
    # #115!
    LineupChannel(
      chno=1300,
      name="Crave1",
      group="Movies",
      language="en",
      gracenote_station_id="9266071088",
      regions=["ca"],
      aliases=["Crave 1"],
    ),
    LineupChannel(
      chno=1310,
      name="Crave1",
      group="Movies",
      language="en",
      gracenote_station_id="9266071088",
      regions=["ca"],
      aliases=["Crave 1"],
    ),
  ]

  mapped = {
    m.channel.chno: m.candidates for m in matcher.match_lineup(channels)
  }
  assert mapped[1627][0].stream.stream_id == 101
  assert mapped[636][0].stream.stream_id == 102
  assert mapped[1638][0].stream.stream_id == 103
  assert mapped[1505][0].stream.stream_id == 104
  assert [c.stream.stream_id for c in mapped[1315]] == [105]
  assert [c.stream.stream_id for c in mapped[1316]] == [106]
  assert [c.stream.stream_id for c in mapped[1317]] == [107]
  assert mapped[1504][0].stream.stream_id == 108
  assert [c.stream.stream_id for c in mapped[1121]] == [109]
  assert [c.stream.stream_id for c in mapped[1126]] == [110]
  assert mapped[1259][0].stream.stream_id == 111
  assert mapped[153][0].stream.stream_id == 112
  assert [c.stream.stream_id for c in mapped[1554]] == [113]
  assert mapped[1500][0].stream.stream_id == 114
  assert mapped[511] == []
  assert mapped[1300][0].stream.stream_id == 115
  assert mapped[1310][0].stream.stream_id == 115


def test_callsign_epg_stem_ota_virtual_channel_tail_and_rare_feed_suffixes() -> (
  None
):
  """Verify callsign EPG stems, OTA tails, `YTVW`, `ATN`, and rare feeds.

  Includes `ASN.ca` EPG stem matching and `WPIX` -> `PIX 11` OTA resolution.
  """
  norm_slots = normalize_provider_slots(
    [
      RawProviderSlot(
        chno=552,
        raw_name="Youth Television Pacific",
        callsign="YTVW",
        country="CAN",
      ),
      RawProviderSlot(
        chno=727,
        raw_name="New Tang Dynasty Television",
        callsign="NTDTV",
        country="CAN",
      ),
      RawProviderSlot(
        chno=793,
        raw_name="ATN Aastha",
        callsign="ATNASTH",
        country="CAN",
      ),
      RawProviderSlot(
        chno=795,
        raw_name="ATN B4U Music",
        callsign="ATNB4UM",
        country="CAN",
      ),
      RawProviderSlot(
        chno=808,
        raw_name="Aaj Tak TV",
        callsign="AAJTAK",
        country="CAN",
      ),
      RawProviderSlot(
        chno=1258,
        raw_name="A Atlantic",
        callsign="ASN-C",
        country="CAN",
      ),
      RawProviderSlot(
        chno=1277,
        raw_name="CHAN Burnaby, British Columbia (Global)",
        callsign="CHAN",
        country="CAN",
      ),
      RawProviderSlot(
        chno=1297,
        raw_name="WPIX New York, New York (CW)",
        callsign="WPIX",
        country="USA",
      ),
      RawProviderSlot(
        chno=220,
        raw_name="WPTZ Plattsburg, New York (NBC)",
        callsign="WPTZ",
        country="USA",
      ),
      RawProviderSlot(
        chno=221,
        raw_name="WCAX Burlington, Vermont (CBS)",
        callsign="WCAX",
        country="USA",
      ),
    ],
    postal_code="H3B",
    market="Montréal, QC",
    provider_name="Bell Fibe TV",
    lineup_id="TVG-9100000001",
  )

  streams = [
    XtreamStream(stream_id=5520, name="CA: YTV"),
    XtreamStream(stream_id=7270, name="AT&T: NTD NEWS ᴿᴬᵂ"),
    XtreamStream(stream_id=7930, name="AT&T: AASTHA TV ᴿᴬᵂ"),
    XtreamStream(stream_id=7950, name="AT&T: B4U MUSIC ᴿᴬᵂ"),
    XtreamStream(stream_id=8080, name="AT&T: AAJTAK INTERNATIONAL ᴿᴬᵂ"),
    XtreamStream(
      stream_id=12580,
      name="CA EN: CTV2 ATLANTIC HD",
      epg_channel_id="ASN.ca",
    ),
    XtreamStream(stream_id=12770, name="US: JACKIE CHAN ADVENTURES 4K"),
    XtreamStream(stream_id=12970, name="US: CW PIX 11 HD"),
    XtreamStream(stream_id=2200, name="US: NBC 5 PLATTSBURGH NY (WPTZ) HD"),
    XtreamStream(stream_id=2210, name="US: CBS NEWS HD"),
  ]
  matcher = ChannelMatcher(streams)
  mapped = {
    m.channel.chno: m.candidates for m in matcher.match_lineup(norm_slots)
  }

  assert mapped[552] and mapped[552][0].stream.stream_id == 5520
  assert mapped[727] and mapped[727][0].stream.stream_id == 7270
  assert mapped[793] and mapped[793][0].stream.stream_id == 7930
  assert mapped[795] and mapped[795][0].stream.stream_id == 7950
  assert mapped[808] and mapped[808][0].stream.stream_id == 8080
  assert mapped[1258] and mapped[1258][0].stream.stream_id == 12580
  # OTA callsign "CHAN" must not match surname inside "JACKIE CHAN ADVENTURES"
  assert mapped[1277] == []
  assert mapped[1297] and mapped[1297][0].stream.stream_id == 12970
  assert mapped[220] and mapped[220][0].stream.stream_id == 2200
  # Mainstream umbrella brands ("CBS") must NEVER collapse into "<Brand> News"
  assert mapped[221] == []


def test_matcher_pass1_top1_claiming_and_alias_claim() -> None:
  """Pass 1 claims only #1 per channel and honors alias & callsign tokens."""
  ch_ami = LineupChannel(
    chno=280,
    name="Accessible Media Inc.",
    callsign="AMITV",
    group="Entertainment",
    language="en",
    regions=["ca"],
    aliases=["Accessible Media Inc.", "AMITV", "AMI-tv"],
  )
  ch_cnbc = LineupChannel(
    chno=501,
    name="CNBC",
    callsign="CNBC",
    group="News",
    language="en",
    regions=["us"],
    aliases=["CNBC"],
  )
  ch_cnbc_world = LineupChannel(
    chno=502,
    name="CNBC World",
    callsign="CNBCW",
    group="News",
    language="en",
    regions=["us"],
    aliases=["CNBC World"],
  )
  streams = [
    XtreamStream(stream_id=101, name="CA EN: AMI-TV HD"),
    XtreamStream(stream_id=201, name="US: CNBC FHD"),
    XtreamStream(stream_id=202, name="US: CNBC WORLD HD"),
  ]
  matcher = ChannelMatcher(streams)
  by_no = {
    row.channel.chno: row.candidates
    for row in matcher.match_lineup([ch_ami, ch_cnbc, ch_cnbc_world])
  }
  assert by_no[280] and by_no[280][0].stream.stream_id == 101
  assert by_no[501] and by_no[501][0].stream.stream_id == 201
  assert by_no[502] and by_no[502][0].stream.stream_id == 202


def test_matcher_bare_callsign_and_ota_guards() -> None:
  """Block bare word callsign collisions, major OTA tails, & .2 diginets."""
  channels = [
    LineupChannel(
      chno=10,
      name="Magnolia Network",
      callsign="MA",
      group="Lifestyle",
      language="en",
      regions=["us"],
      aliases=["Magnolia Network"],
    ),
    LineupChannel(
      chno=11,
      name="Salt + Light",
      callsign="SALT",
      group="Religion",
      language="en",
      regions=["ca"],
      aliases=["Salt + Light"],
    ),
    LineupChannel(
      chno=12,
      name="Tele-Quebec",
      callsign="TELE",
      group="Francophone",
      language="fr",
      regions=["qc", "ca"],
      aliases=["Tele-Quebec"],
    ),
    LineupChannel(
      chno=13,
      name="Future TV",
      callsign="FUTURE",
      group="General",
      language="en",
      regions=["us"],
      aliases=["Future TV"],
    ),
    LineupChannel(
      chno=14,
      name="Revolt TV",
      callsign="REV",
      group="Music",
      language="en",
      regions=["us"],
      aliases=["Revolt TV"],
    ),
    LineupChannel(
      chno=15,
      name="KING",
      callsign="KING",
      group="Local",
      language="en",
      regions=["seattle", "us"],
      aliases=["KING", "KING-TV"],
    ),
    LineupChannel(
      chno=16,
      name="ABC (WABC)",
      callsign="WABC",
      group="Local",
      language="en",
      regions=["newyork", "ny", "us"],
      aliases=["WABC", "ABC New York"],
    ),
    LineupChannel(
      chno=1_004_402,
      name="Grit (WFFF-2)",
      callsign="WFFFDT2",
      group="Local",
      language="en",
      regions=["burlington", "vt", "us"],
      aliases=["Grit", "WFFFDT2"],
    ),
  ]
  streams = [
    XtreamStream(stream_id=1, name="US: MA NEWS HD"),
    XtreamStream(stream_id=2, name="US: HIMALAYAN SALT TV HD"),
    XtreamStream(stream_id=3, name="FR: TELEFOOT HD"),
    XtreamStream(stream_id=4, name="US: BACK TO THE FUTURE"),
    XtreamStream(stream_id=5, name="US: REV ENGINE HD"),
    XtreamStream(stream_id=6, name="US: KING 5 SEATTLE HD"),
    XtreamStream(stream_id=7, name="US: KING OF QUEENS"),
    XtreamStream(stream_id=8, name="US: ABC NEWS LIVE HD"),
    XtreamStream(
      stream_id=9,
      name="US: FOX 44 WFFF HD",
      epg_channel_id="WFFF.us",
    ),
    XtreamStream(stream_id=10, name="US: GRIT TV (WFFFDT2) HD"),
  ]
  matcher = ChannelMatcher(streams)
  by_no = {c.chno: matcher.find_candidates(c) for c in channels}

  assert by_no[10] == []
  assert by_no[11] == []
  assert by_no[12] == []
  assert by_no[13] == []
  assert by_no[14] == []
  assert [c.stream.stream_id for c in by_no[15]] == [6]
  assert by_no[16] == []
  assert [c.stream.stream_id for c in by_no[1_004_402]] == [10]


def test_matcher_spinoff_music_atn_and_region_language_guards() -> None:
  """Verify prefix tail, ATN non-spinoff, EN/FR Montreal, & US/CA priority."""
  matcher = ChannelMatcher(
    [
      XtreamStream(stream_id=301, name="US: MUSIC CHOICE MAX"),
      XtreamStream(stream_id=302, name="US: MUSIC CHOICE BLUES"),
      XtreamStream(stream_id=303, name="CA: ATN AASTHA HD"),
      XtreamStream(stream_id=304, name="CA: ATN MOVIES HD"),
      XtreamStream(stream_id=311, name="AT&T: AT THE MOVIES ᴿᴬᵂ"),
      XtreamStream(stream_id=305, name="CA FR: TSN 1 HD"),
      XtreamStream(stream_id=306, name="CA EN: TSN 1 HD"),
      XtreamStream(stream_id=307, name="CA EN: HALLMARK CHANNEL HD"),
      XtreamStream(stream_id=308, name="US: HALLMARK CHANNEL HD"),
      XtreamStream(stream_id=309, name="CA EN: CTV NEWS MONTREAL HD"),
      XtreamStream(stream_id=310, name="CA EN: CTV NEWS CHANNEL HD"),
    ]
  )

  mc_blues = LineupChannel(
    chno=901,
    name="Music Choice Blues",
    group="Music",
    language="en",
    regions=["us"],
    aliases=["Music Choice Blues"],
  )
  assert [c.stream.stream_id for c in matcher.find_candidates(mc_blues)] == [
    302
  ]

  atn_movies = LineupChannel(
    chno=810,
    name="ATN Movies",
    group="South Asian",
    language="en",
    regions=["ca"],
    aliases=["ATN Movies"],
  )
  assert [c.stream.stream_id for c in matcher.find_candidates(atn_movies)] == [
    304
  ]

  tsn1_mtl = LineupChannel(
    chno=1401,
    name="TSN1",
    callsign="TSN1",
    group="Sports",
    language="en",
    regions=["montreal", "qc", "ca"],
    aliases=["TSN1", "TSN 1"],
  )
  assert matcher.find_candidates(tsn1_mtl)[0].stream.stream_id == 306

  hallmark_us = LineupChannel(
    chno=160,
    name="Hallmark Channel",
    group="Entertainment",
    language="en",
    regions=["us"],
    aliases=["Hallmark Channel"],
  )
  assert matcher.find_candidates(hallmark_us)[0].stream.stream_id == 308

  ctv_news_nat = LineupChannel(
    chno=1502,
    name="CTV News Channel",
    callsign="CTVNEWS",
    group="News",
    language="en",
    regions=["montreal", "qc", "ca"],
    aliases=["CTV News Channel", "CTV News"],
  )
  assert matcher.find_candidates(ctv_news_nat)[0].stream.stream_id == 310


def test_matcher_rebrand_phrase_epg_and_cross_city_ota_guards() -> None:
  """Verify rebrand preference, 1-word phrase tightening, & OTA city guards."""
  matcher = ChannelMatcher(
    [
      XtreamStream(stream_id=401, name="US: NBC USA NETWORK (EAST) ᴿᴬᵂ"),
      XtreamStream(stream_id=402, name="US: GREAT AMERICAN COUNTRY 4K"),
      XtreamStream(
        stream_id=403,
        name="TV: GREAT AMERICAN FAMILY ᴿᴬᵂ",
        category_name="US| TV ᴿᴬᵂ",
      ),
      XtreamStream(
        stream_id=404,
        name="US: EPIX HITS",
        epg_channel_id="EpixHits.us",
      ),
      XtreamStream(stream_id=405, name="PRIME: MGM+ MARQUEE ᴿᴬᵂ"),
      XtreamStream(
        stream_id=406,
        name="US: REELZ FAMUS HD",
        epg_channel_id="reelzchannel.us",
      ),
      XtreamStream(stream_id=407, name="US: REELZ ᴿᴬᵂ"),
      XtreamStream(
        stream_id=408,
        name="CA FR: DISNEY HD",
        epg_channel_id="DisneyChannel.ca",
      ),
      XtreamStream(stream_id=409, name="CA EN: DISNEY CHANNEL HD"),
      XtreamStream(stream_id=410, name="AT&T: PAM GRIER'S SOUL FLIX ᴿᴬᵂ"),
      XtreamStream(stream_id=411, name="AT&T: AT THE MOVIES ᴿᴬᵂ"),
      XtreamStream(
        stream_id=412,
        name="CA EN: APTN HD (CA)",
        epg_channel_id="APTN.ca",
      ),
      XtreamStream(
        stream_id=413,
        name="CA EN: GLOBAL CALAGRY SD",
        epg_channel_id="GlobalCalgary.ca",
      ),
      XtreamStream(stream_id=414, name="CA FR: STINGRAY CLASSICA"),
      XtreamStream(stream_id=415, name="US: THE FIRST HD"),
    ]
  )

  wnne = LineupChannel(
    chno=31,
    name="WNNE",
    callsign="WNNE",
    group="Broadcast",
    language="en",
    regions=["burlington", "vt", "us"],
    aliases=["WNNE", "NBC"],
  )
  assert all(c.stream.stream_id != 401 for c in matcher.find_candidates(wnne))

  gaf = LineupChannel(
    chno=326,
    name="Great American Family",
    callsign="GFAM",
    group="General",
    language="en",
    regions=["vt", "us"],
    aliases=["Great American Family", "GFAM", "Great American Country"],
  )
  assert matcher.find_candidates(gaf)[0].stream.stream_id == 403

  mgm_marquee = LineupChannel(
    chno=560,
    name="MGM+ Marquee",
    callsign="MGMMR",
    group="Movies",
    language="en",
    regions=["vt", "us"],
    aliases=["MGM+ Marquee", "MGMMR", "Epix Hits"],
  )
  assert matcher.find_candidates(mgm_marquee)[0].stream.stream_id == 405

  reelz = LineupChannel(
    chno=238,
    name="ReelzChannel",
    callsign="REELZ",
    group="Entertainment",
    language="en",
    regions=["vt", "us"],
    aliases=["ReelzChannel", "REELZ"],
  )
  assert matcher.find_candidates(reelz)[0].stream.stream_id == 407

  disney_ca_en = LineupChannel(
    chno=1568,
    name="Disney Channel Canada",
    callsign="DISCA",
    group="Kids",
    language="en",
    regions=["ca"],
    aliases=["Disney Channel Canada", "Disney Channel", "DISCA"],
  )
  assert matcher.find_candidates(disney_ca_en)[0].stream.stream_id == 409

  flix = LineupChannel(
    chno=556,
    name="Flix",
    callsign="FLIX",
    group="Movies",
    language="en",
    regions=["us"],
    aliases=["Flix"],
  )
  assert all(c.stream.stream_id != 410 for c in matcher.find_candidates(flix))

  aptn_langs = LineupChannel(
    chno=1215,
    name="APTN Languages",
    callsign="APTNL",
    group="Broadcast",
    language="en",
    regions=["ca"],
    aliases=["APTN Languages", "APTNL"],
  )
  assert all(
    c.stream.stream_id != 412 for c in matcher.find_candidates(aptn_langs)
  )

  ciiiot = LineupChannel(
    chno=276,
    name="CIIIOT",
    callsign="CIIIOT",
    group="Broadcast",
    language="en",
    regions=["ottawa", "on", "ca"],
    aliases=["CIIIOT", "Global - Ottawa", "GLOBAL"],
  )
  assert all(c.stream.stream_id != 413 for c in matcher.find_candidates(ciiiot))

  stingray_masters = LineupChannel(
    chno=546,
    name="Stingray Classic Masters",
    callsign="SM026",
    group="Music",
    language="en",
    regions=["ca"],
    aliases=["Stingray Classic Masters"],
  )
  assert matcher.find_candidates(stingray_masters) == []

  first_nat = LineupChannel(
    chno=691,
    name="First National",
    callsign="FNTL",
    group="Entertainment",
    language="en",
    regions=["ca"],
    aliases=["First National"],
  )
  assert matcher.find_candidates(first_nat) == []


def test_matcher_kiro7_local_ota_and_legacy_rebrand_upgrade(
  tmp_path: Path,
) -> None:
  """Verify US OTA callsign+news guard and legacy-incumbent primary upgrades."""
  streams = [
    XtreamStream(
      stream_id=501,
      name="US: KIRO 7 NEWS",
      category_name="US| NEWS ᴴᴰ/ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
    ),
    XtreamStream(
      stream_id=502,
      name="US: CBS HD",
      category_name="US| CBS ᴴᴰ/ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
    ),
    XtreamStream(
      stream_id=503,
      name="US: CBS 7 (KIRO) SEATTLE HD",
      category_name="US| CBS ᴴᴰ/ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
    ),
  ]
  kiro = LineupChannel(
    chno=1299,
    name="KIRO 7",
    callsign="KIRO7",
    group="Local & Networks",
    language="en",
    regions=["seattle", "west", "us"],
    aliases=["KIRO 7", "CBS", "KIRO", "KIRO7"],
  )
  cands = ChannelMatcher(streams).find_candidates(kiro)
  assert [c.stream.stream_id for c in cands] == [503, 502]

  # Rebranded HBO Hits must rank primary `AT&T: HBO HITS RAW` ahead of a
  # validated `legacy_alias` incumbent (`US: HBO 2 HD`) and queue upgrade.
  hbo_hits = LineupChannel(
    chno=502,
    channel_id="59368",
    name="HBO Hits",
    callsign="HBOHIT",
    group="Movies",
    language="en",
    regions=["us"],
    aliases=["HBO Hits", "HBO2"],
  )
  lineup = CableLineup(
    lineup_id="LU-TEST",
    provider="Test",
    market="Burlington",
    postal_prefix="10001",
    channels=[hbo_hits],
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(),),
    xtream=XtreamConfig(server_url="http://panel.example:8080"),
    lineup=LineupConfig(lineup_id="LU-TEST"),
    state=StateConfig(
      state_dir=Path("state"),
      mapping_path=Path("state/channel_mapping.json"),
    ),
    validation=ValidationConfig(check_audio_language=True),
  )
  hbo2_stream = XtreamStream(
    stream_id=601,
    name="US: HBO 2 HD",
    category_name="US| MOVIES ᴴᴰ/ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
    epg_channel_id="HBO2.us",
  )
  cat_day1 = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories={"1": "US| MOVIES", "2": "US| AT&T"},
    streams=[hbo2_stream],
  )
  doc1 = reconcile_rough_mapping(None, lineup, cat_day1, cfg)
  slot1 = doc1.channels["59368"]
  assert slot1.preferred_stream_id == 601
  slot1.preferred_source = "validated"
  slot1.candidates[0].validation_status = "valid"
  probe_ok = ProbeResult(
    stream_id=601,
    url="http://panel.example:8080/live/u/p/601.ts",
    ok=True,
    video_codec="h264",
    audio_codec="aac",
    audio_languages=["en"],
  )
  slot1.candidates[0].probe = probe_ok

  hbo_hits_stream = XtreamStream(
    stream_id=602,
    name="AT&T: HBO HITS ᴿᴬᵂ",
    category_name="US| AT&T ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
  )
  cat_day2 = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories=cat_day1.categories,
    streams=[hbo2_stream, hbo_hits_stream],
  )
  second_lineup = CableLineup(
    lineup_id="LU-OTHER",
    provider="Other",
    market="Other",
    postal_prefix="H3B",
    channels=[],
  )
  doc2 = reconcile_rough_mapping(
    doc1,
    [lineup, second_lineup],
    cat_day2,
    cfg,
  )
  slot2 = doc2.channels["59368"]
  assert slot2.preferred_stream_id == 601
  assert slot2.change_status == "upgraded_pending_validation"
  assert slot2.candidates[0].stream_id == 602
  assert "legacy_alias" in slot2.candidates[1].reasons

  # Multipass Pass-1 runner-up exclusion: when two station groups make high-
  # confidence claims separated by >= 6.0 pts or distinct cities on one stream,
  # the runner-up station loses that stream.
  claim_matcher = ChannelMatcher(
    [
      XtreamStream(
        stream_id=701,
        name="CA EN: CTV FHD",
        category_name="CA| EN",
        epg_channel_id="CFTO.ca",
      ),
      XtreamStream(
        stream_id=702, name="CA EN: CTV OTTAWA HD", category_name="CA| EN"
      ),
    ]
  )
  ctv_toronto = LineupChannel(
    chno=40,
    channel_id="ctv-1",
    name="CTV (Toronto)",
    callsign="CFTO",
    group="General",
    language="en",
    regions=["ca", "toronto", "on"],
    aliases=["CTV Toronto", "CTV"],
  )
  ctv_ottawa = LineupChannel(
    chno=41,
    channel_id="ctv-2",
    name="CTV (Ottawa)",
    callsign="CJOH",
    group="General",
    language="en",
    regions=["ca", "ottawa", "on"],
    aliases=["CTV Ottawa", "CTV"],
  )
  mapped = {
    mc.channel.channel_id: [c.stream.stream_id for c in mc.candidates]
    for mc in claim_matcher.match_lineup([ctv_toronto, ctv_ottawa])
  }
  assert mapped["ctv-1"][0] == 701
  assert 701 not in mapped["ctv-2"]
  assert mapped["ctv-2"][0] == 702


def test_phase1_prefix_spinoff_conglomerate_and_initialism_guards() -> None:
  """Verify Spanish/conglomerate/TV-One/MeTV/initialism matcher guards."""
  streams = [
    XtreamStream(stream_id=801, name="AT&T: CINEMÁX", category_name="ES"),
    XtreamStream(
      stream_id=802, name="US: CINEMAX SPANISH HD", category_name="ES"
    ),
    XtreamStream(stream_id=810, name="AT&T: RECORD NEWS", category_name="PT"),
    XtreamStream(stream_id=820, name="UK: ONE HD", category_name="UK"),
    XtreamStream(stream_id=821, name="US: BBC ONE", category_name="US"),
    XtreamStream(stream_id=822, name="US: TV ONE HD", category_name="US"),
    XtreamStream(stream_id=830, name="US: ASIA TV", category_name="CA"),
    XtreamStream(stream_id=840, name="TV: METV", category_name="US"),
    XtreamStream(
      stream_id=850, name="US: NESN PLUS HD", category_name="SPORTS"
    ),
    XtreamStream(
      stream_id=851, name="CA FR: RDS INFO HD", category_name="CA| FR"
    ),
  ]
  matcher = ChannelMatcher(streams)

  cinemax_es = LineupChannel(
    chno=501,
    name="Cinemax Spanish",
    group="Movies",
    language="es",
    regions=["us"],
    aliases=["Cinemax Spanish", "Cinemax"],
  )
  c_cands = matcher.find_candidates(cinemax_es)
  assert [c.stream.stream_id for c in c_cands] == [802]

  # Without a Spanish stream, AT&T Cinemax must NOT falsely match Cinemax ES.
  assert ChannelMatcher([streams[0]]).find_candidates(cinemax_es) == []

  record_intl = LineupChannel(
    chno=502,
    name="Record Internacional",
    group="International",
    language="pt",
    regions=["us"],
    aliases=["Record Internacional", "Record International"],
  )
  assert matcher.find_candidates(record_intl) == []

  tv_one = LineupChannel(
    chno=503,
    name="TV One",
    group="Entertainment",
    language="en",
    regions=["us"],
    aliases=["TV One"],
  )
  assert [c.stream.stream_id for c in matcher.find_candidates(tv_one)] == [822]

  prime_asia = LineupChannel(
    chno=504,
    name="Prime Asia TV",
    group="International",
    language="en",
    regions=["ca", "us"],
    aliases=["Prime Asia TV", "Prime Asia"],
  )
  assert matcher.find_candidates(prime_asia) == []

  me_tv = LineupChannel(
    chno=505,
    name="Me TV Network",
    group="Local & Networks",
    language="en",
    regions=["us"],
    aliases=["Me TV Network", "MeTV"],
  )
  assert matcher.find_candidates(me_tv)[0].stream.stream_id == 840

  nesn_plus = LineupChannel(
    chno=506,
    name="New England Sports Network Plus",
    callsign="NESNP",
    group="Sports",
    language="en",
    regions=["us"],
    aliases=["New England Sports Network Plus", "NESN Plus"],
  )
  nesn_cands = matcher.find_candidates(nesn_plus)
  assert nesn_cands and nesn_cands[0].stream.stream_id == 850
  assert nesn_cands[0].is_rebrand is False
  assert "legacy_alias" not in nesn_cands[0].reasons

  rds_info = LineupChannel(
    chno=507,
    name="Réseau des Sports Info",
    callsign="RDSI",
    group="Sports",
    language="fr",
    regions=["qc", "ca"],
    aliases=["Réseau des Sports Info", "RDS Info"],
  )
  rds_cands = matcher.find_candidates(rds_info)
  assert rds_cands and rds_cands[0].stream.stream_id == 851
  assert rds_cands[0].is_rebrand is False
  assert "legacy_alias" not in rds_cands[0].reasons
