"""Taxonomy index loaded from pinned `iptv-org` reference datasets."""

from __future__ import annotations

import collections
from collections.abc import Mapping
from typing import Any

from bellhop.common.text_utils import ISO1_TO_ISO3
from bellhop.pipeline.iptv_org import IptvOrgManifest, IptvOrgStore
from bellhop.pipeline.matching.models import CityInfo, folded_norm


class IptvOrgTaxonomy:
  """Geographic and language taxonomy built from `iptv-org` JSON exports."""

  def __init__(
    self,
    *,
    countries: list[dict[str, Any]],
    regions: list[dict[str, Any]],
    subdivisions: list[dict[str, Any]],
    cities: list[dict[str, Any]],
    languages: list[dict[str, Any]],
  ) -> None:
    self.country_names: dict[str, str] = {}
    self._country_by_name: dict[str, str] = {}
    for c in countries:
      code = str(c["code"]).upper()
      name = str(c["name"])
      self.country_names[code] = name
      self._country_by_name[name.casefold()] = code
      self._country_by_name[folded_norm(name)] = code

    self.region_countries: dict[str, frozenset[str]] = {}
    self._region_by_name: dict[str, str] = {}
    for r in regions:
      code = str(r["code"]).upper()
      name = str(r["name"])
      self.region_countries[code] = frozenset(
        str(x).upper() for x in r["countries"]
      )
      self._region_by_name[name.casefold()] = code
      self._region_by_name[folded_norm(name)] = code

    self.subdivision_country: dict[str, str] = {}
    self._subdiv_by_name: dict[tuple[str, str], str] = {}
    self._subdiv_by_short: dict[tuple[str, str], str] = {}
    for s in subdivisions:
      code = str(s["code"]).upper()
      cc = str(s["country"]).upper()
      name = str(s["name"])
      self.subdivision_country[code] = cc
      self._subdiv_by_name[(cc, name.casefold())] = code
      self._subdiv_by_name[(cc, folded_norm(name))] = code
      if "-" in code:
        short = code.split("-", 1)[1].casefold()
        self._subdiv_by_short[(cc, short)] = code

    self.city_country: dict[str, str] = {}
    self.city_subdivision: dict[str, str] = {}
    self.cities_by_folded_name: dict[str, list[CityInfo]] = (
      collections.defaultdict(list)
    )
    for c in cities:
      code = str(c["code"])
      cc = str(c["country"]).upper()
      sub = str(c["subdivision"] or "").upper()
      name = str(c["name"])
      info = CityInfo(code=code, country=cc, subdivision=sub, name=name)
      self.city_country[code] = cc
      self.city_subdivision[code] = sub
      fn = folded_norm(name)
      if fn:
        self.cities_by_folded_name[fn].append(info)
        if fn.endswith(" city") and len(fn) > 5:
          self.cities_by_folded_name[fn[:-5].strip()].append(info)

    self.language_names: dict[str, str] = {}
    self._lang_by_name: dict[str, str] = {}
    for lg in languages:
      code = str(lg["code"]).lower()
      name = str(lg["name"])
      self.language_names[code] = name
      self._lang_by_name[name.casefold()] = code
      self._lang_by_name[folded_norm(name)] = code

  @classmethod
  def from_payloads(
    cls,
    *,
    countries: list[dict[str, Any]],
    regions: list[dict[str, Any]],
    subdivisions: list[dict[str, Any]],
    cities: list[dict[str, Any]],
    languages: list[dict[str, Any]],
  ) -> IptvOrgTaxonomy:
    """Construct `IptvOrgTaxonomy` directly from in-memory JSON lists."""
    return cls(
      countries=countries,
      regions=regions,
      subdivisions=subdivisions,
      cities=cities,
      languages=languages,
    )

  @classmethod
  def from_store(
    cls, store: IptvOrgStore, *, verify_manifest: bool = False
  ) -> IptvOrgTaxonomy:
    """Load taxonomy datasets from a static `IptvOrgStore`."""
    manifest: IptvOrgManifest | None = (
      store.load_manifest() if verify_manifest else None
    )
    return cls(
      countries=store.load_dataset("countries", manifest=manifest),
      regions=store.load_dataset("regions", manifest=manifest),
      subdivisions=store.load_dataset("subdivisions", manifest=manifest),
      cities=store.load_dataset("cities", manifest=manifest),
      languages=store.load_dataset("languages", manifest=manifest),
    )

  @staticmethod
  def _resolve_code_or_name(
    value: str,
    valid_codes: Mapping[str, Any],
    by_name: Mapping[str, str],
    *,
    kind: str,
  ) -> str:
    v = value.strip()
    up = v.upper()
    if up in valid_codes:
      return up
    hit = by_name.get(v.casefold()) or by_name.get(folded_norm(v))
    if hit:
      return hit
    raise ValueError(f"Unknown iptv-org {kind}: {value!r}")

  def resolve_country(self, value: str) -> str:
    """Resolve an ISO code or country name to canonical uppercase code."""
    return self._resolve_code_or_name(
      value, self.country_names, self._country_by_name, kind="country"
    )

  def resolve_region(self, value: str) -> str:
    """Resolve a region code or name to canonical uppercase code."""
    return self._resolve_code_or_name(
      value, self.region_countries, self._region_by_name, kind="region"
    )

  def resolve_subdivision(self, value: str, country: str | None = None) -> str:
    """Resolve a subdivision code or name (`US-CA`, `CA`, `California`)."""
    v = value.strip()
    if v.upper() in self.subdivision_country:
      return v.upper()
    if country:
      cc = self.resolve_country(country)
      key_exact = (cc, v.casefold())
      key_fold = (cc, folded_norm(v))
      hit = (
        self._subdiv_by_name.get(key_exact)
        or self._subdiv_by_name.get(key_fold)
        or self._subdiv_by_short.get(key_exact)
      )
      if hit:
        return hit
    raise ValueError(
      f"Unknown iptv-org subdivision {value!r} (country={country!r})"
    )

  def resolve_lang(self, value: str) -> str:
    """Resolve an ISO-639-3 code, 2-letter alias, or language name."""
    v = value.strip().lower()
    if v in self.language_names:
      return v
    if v in ISO1_TO_ISO3 and ISO1_TO_ISO3[v] in self.language_names:
      return ISO1_TO_ISO3[v]
    hit = self._lang_by_name.get(v) or self._lang_by_name.get(
      folded_norm(value)
    )
    if hit:
      return hit
    raise ValueError(f"Unknown iptv-org language: {value!r}")

  def find_cities(
    self,
    name: str,
    countries: set[str] | None = None,
    subdivision: str | None = None,
  ) -> list[CityInfo]:
    """Return `CityInfo` entries matching `name` and optional geo bounds."""
    fn = folded_norm(name)
    if not fn:
      return []
    candidates = list(self.cities_by_folded_name.get(fn, []))
    if not candidates and fn.endswith(" city") and len(fn) > 5:
      candidates = list(self.cities_by_folded_name.get(fn[:-5].strip(), []))
    if subdivision:
      return [c for c in candidates if c.subdivision == subdivision]
    if countries:
      return [c for c in candidates if c.country in countries]
    return candidates
