"""Laptop specs by exact model code, from the makers' catalogs.

An ad that names its laptop's exact code (see :mod:`src.services.laptop_models`)
but not its CPU can be looked up:

* **Icecat's open catalog** for Lenovo, ASUS and Acer codes
  (``live.icecat.biz``, with a free Open Icecat account's username in
  ``catalog.icecat_username``; without one it is not asked). It names the CPU,
  the graphics, the screen and the battery. In December 2026 it knew 49 of 134
  such codes from CPU-less ads.
* **HP PartSurfer**, HP's parts lookup, for HP product numbers. The product
  name says the CPU in HP's short form ("HP P4G1i16 U5 225U 16 8GB/512 PC"),
  the parts list says the battery and the panel.
  shortcut: this is the API PartSurfer's own page calls, not a documented
  one; if HP changes it, HP codes stay unknown until this is updated.

:func:`look_up` returns a :class:`CatalogAnswer`, with ``found=False`` when
the catalog does not know the code, or None when it could not be asked
(network, refused): the code is then tried again by a later check.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

__all__ = ["CatalogAnswer", "catalog_for", "hp_cpu", "look_up", "parse_icecat", "parse_partsurfer"]

ICECAT_URL = "https://live.icecat.biz/api"
PARTSURFER_URL = "https://partsurfer.hpcloud.hp.com/bff/proxy/get"
#: Model-code brand (as :mod:`laptop_models` keys it) -> Icecat's brand name.
ICECAT_BRANDS = {"lenovo": "Lenovo", "asus": "ASUS", "acer": "Acer"}
#: Seconds between two requests to a catalog.
DELAY_SECONDS = 1.5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; laptop-deal-tracker)"}


@dataclass(frozen=True)
class CatalogAnswer:
    """What a catalog says about one exact code."""

    source: str  # "icecat" | "partsurfer"
    found: bool
    cpu: str | None = None
    #: A dedicated GPU, when the laptop has one.
    gpu: str | None = None
    #: Battery and screen, worded as the catalog words them.
    facts: dict[str, str] = field(default_factory=dict)


def catalog_for(code_key: str, *, icecat: bool) -> str | None:
    """Which catalog answers for model key ``code_key`` ("lenovo 21ut000qsc")."""
    brand = code_key.split(" ", 1)[0]
    if brand == "hp":
        return "partsurfer"
    return "icecat" if icecat and brand in ICECAT_BRANDS else None


async def look_up(
    client: httpx.AsyncClient, code_key: str, *, icecat_username: str | None
) -> CatalogAnswer | None:
    """Ask the catalog that answers for ``code_key``; None if it could not be asked."""
    brand, code = code_key.split(" ", 1)
    code = code.upper()
    try:
        if brand == "hp":
            return await _partsurfer(client, code)
        if brand not in ICECAT_BRANDS or not icecat_username:
            return None
        answer = await _icecat(client, ICECAT_BRANDS[brand], code, icecat_username)
        if answer is not None and not answer.found and brand == "asus" and not code.endswith("W"):
            # ASUS codes end in W when they ship with Windows; ads often leave it out.
            await asyncio.sleep(DELAY_SECONDS)
            answer = await _icecat(client, "ASUS", code + "W", icecat_username)
        return answer
    except (httpx.HTTPError, ValueError):
        return None


async def _icecat(client: httpx.AsyncClient, brand: str, code: str, username: str) -> CatalogAnswer | None:
    resp = await client.get(
        ICECAT_URL,
        params={"UserName": username, "Language": "en", "Brand": brand, "ProductCode": code},
        headers=HEADERS,
    )
    if resp.status_code == 404:  # not in Icecat, or its datasheet is not open
        return CatalogAnswer("icecat", found=False)
    if resp.status_code != 200:
        return None
    return parse_icecat(resp.json())


async def _partsurfer(client: httpx.AsyncClient, code: str) -> CatalogAnswer | None:
    resp = await client.get(
        f"{PARTSURFER_URL}?input=/Search/GenericSearch/{quote(code)}/country/US/usertype/EXT",
        headers={**HEADERS, "Origin": "https://partsurfer.hp.com", "Referer": "https://partsurfer.hp.com/"},
    )
    if resp.status_code != 200:
        return None
    return parse_partsurfer(resp.json())


def parse_icecat(payload: dict[str, Any]) -> CatalogAnswer:
    features: dict[str, str] = {}
    for group in (payload.get("data") or {}).get("FeaturesGroups") or []:
        for feature in group.get("Features") or []:
            name = ((feature.get("Feature") or {}).get("Name") or {}).get("Value")
            if name:
                features[name] = str(feature.get("PresentationValue") or "")
    family, model = features.get("Processor family", ""), features.get("Processor model", "")
    discrete = features.get("Discrete graphics card model", "")
    screen = " ".join(
        features[k] for k in (
            "Display diagonal", "Display resolution", "Panel type", "Display brightness", "Colour gamut",
        ) if features.get(k)
    )
    facts = {"battery": features.get("Battery capacity", ""), "screen": screen}
    return CatalogAnswer(
        "icecat",
        found=True,
        cpu=f"{family} {model}".strip() if model else None,
        gpu=discrete if discrete and discrete.lower() != "not available" else None,
        facts={k: v for k, v in facts.items() if v},
    )


def parse_partsurfer(payload: dict[str, Any]) -> CatalogAnswer:
    parts = (payload.get("Body") or {}).get("ProductBOM") or []
    if not parts:
        return CatalogAnswer("partsurfer", found=False)
    descriptions = [str(p.get("EnhancedDescription") or "") for p in parts]

    def part(word: str) -> str:
        found = next((d for d in descriptions if word in d.upper()), "")
        return re.sub(r"^(?:SKO|SPS)-", "", found)

    facts = {"battery": part("BATT"), "screen": part("PANEL")}
    # shortcut: no dedicated GPU from HP's parts list yet (no example seen); ask for it once one is.
    return CatalogAnswer(
        "partsurfer",
        found=True,
        cpu=hp_cpu(str(parts[0].get("ProductName") or "")),
        facts={k: v for k, v in facts.items() if v},
    )


#: HP's short CPU names in product names, and their full form.
_HP_CPUS = (
    (re.compile(r"\bU([579])[\s-]?(\d{3}[A-Z])\b", re.I), "Intel Core Ultra {} {}"),
    (re.compile(r"\bi([3579])[\s-]?(\d{4,5}[A-Z]{0,2})\b", re.I), "Intel Core i{}-{}"),
    (re.compile(r"\bR([3579])(?:\s?PRO)?[\s-]?(\d{4}[A-Z]{0,2})\b", re.I), "AMD Ryzen {} {}"),
    (re.compile(r"\bC([3579])[\s-]?(\d{3}[A-Z])\b", re.I), "Intel Core {} {}"),
)


def hp_cpu(product_name: str) -> str | None:
    """The CPU an HP product name states in short: "U5 225U" -> "Intel Core Ultra 5 225U"."""
    for pattern, full in _HP_CPUS:
        match = pattern.search(product_name)
        if match:
            return full.format(match.group(1), match.group(2).upper())
    return None
