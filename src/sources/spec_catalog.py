"""Laptop specs by exact model code, from the makers' catalogs.

An ad that names its laptop's exact code (see :mod:`src.services.laptop_models`)
can be looked up, and :mod:`src.services.catalog_check` compares the ad with
the answer:

* **Icecat's open catalog** for Lenovo and ASUS codes
  (``live.icecat.biz``, with a free Open Icecat account's username in
  ``catalog.icecat_username``; without one it is not asked). It names the CPU,
  the graphics, the memory, the storage, the screen, the battery and the
  build. In December 2026 it knew 54 of 169 such codes. It is not asked about
  Acer (1 of 18 known), nor MSI, Dell and Gigabyte (0 of 8).
* **HP PartSurfer**, HP's parts lookup, for HP product numbers ("B9YX4ET"; it
  does not know model names such as "15-fd0127dx"). The product name says the
  CPU in HP's short form, the memory and the storage ("HP P4G1i16 U5 225U 16
  8GB/512 PC"); the parts list the system board (the CPU again, and whether
  the graphics are dedicated: "DSC", or built in: "UMA"), the memory type, the
  drive, the panel and the battery. Some product numbers get the parts of a
  whole platform, with a choice for some parts: a part is read only when
  every choice agrees.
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

from src.services import spec_normalizer as sn

__all__ = ["PARTS", "CatalogAnswer", "catalog_for", "hp_cpu", "look_up", "parse_icecat", "parse_partsurfer"]

ICECAT_URL = "https://live.icecat.biz/api"
PARTSURFER_URL = "https://partsurfer.hpcloud.hp.com/bff/proxy/get"
#: Model-code brand (as :mod:`laptop_models` keys it) -> Icecat's brand name.
ICECAT_BRANDS = {"lenovo": "Lenovo", "asus": "ASUS"}
#: Seconds between two requests to a catalog.
DELAY_SECONDS = 1.5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; laptop-deal-tracker)"}


@dataclass(frozen=True)
class CatalogAnswer:
    """What a catalog says about one exact code."""

    source: str  # "icecat" | "partsurfer" | "apple" (src.services.macbooks)
    found: bool
    cpu: str | None = None
    #: A dedicated GPU, when the laptop has one.
    gpu: str | None = None
    #: Whether the laptop has a dedicated GPU; None when the catalog does not say.
    dedicated: bool | None = None
    ram_gb: int | None = None
    ram_type: str | None = None  # "DDR5", "LPDDR5X" ...
    ram_speed_mts: int | None = None
    ram_channels: int | None = None  # 1: one stick, 2: two or soldered
    storage_gb: int | None = None
    storage_type: str | None = None  # "SSD" | "HDD"
    screen_inches: float | None = None
    #: Battery, screen, build and weight, for people to read.
    facts: dict[str, str] = field(default_factory=dict)

    def parts(self) -> dict[str, Any]:
        """The parts besides the CPU and GPU, as they are kept."""
        return {name: getattr(self, name) for name in PARTS}


#: :class:`CatalogAnswer` fields kept as ``parts`` (see :meth:`CatalogAnswer.parts`).
PARTS = (
    "dedicated", "ram_gb", "ram_type", "ram_speed_mts", "ram_channels", "storage_gb", "storage_type", "screen_inches",
)


def catalog_for(code_key: str, *, icecat: bool) -> str | None:
    """Which catalog answers for model key ``code_key`` ("lenovo 21ut000qsc")."""
    brand, code = code_key.split(" ", 1)
    if brand == "hp":
        return None if "-" in code else "partsurfer"  # PartSurfer knows no model names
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
    if discrete.lower() == "not available":
        discrete = ""
    has_discrete = {"yes": True, "no": False}.get(features.get("Discrete graphics card", "").lower())
    memory_type = re.sub(r"-?SDRAM", "", features.get("Internal memory type", ""), flags=re.I)
    speed = re.match(r"\d+", features.get("Memory clock speed", ""))
    ram = sn.normalize_ram_type(f"{memory_type}-{speed.group()}" if speed else memory_type)
    storage = sn.normalize_storage(
        f'{features.get("Total storage capacity", "")} {features.get("Storage media", "")}'
    )
    diagonal = re.search(r'\(([\d.]+)"\)', features.get("Display diagonal", ""))
    screen = " ".join(
        features[k] for k in (
            "Display diagonal", "Display resolution", "Panel type", "Display brightness", "Colour gamut",
            "Maximum refresh rate",
        ) if features.get(k)
    )
    facts = {
        "battery": features.get("Battery capacity", ""),
        "screen": screen,
        "build": features.get("Housing material", ""),
        "weight": features.get("Weight", ""),
    }
    return CatalogAnswer(
        "icecat",
        found=True,
        cpu=f"{family} {model}".strip() if model else None,
        gpu=discrete or None,
        dedicated=True if discrete else has_discrete,
        ram_gb=_gigabytes(features.get("Internal memory", "")),
        ram_type=ram.type,
        ram_speed_mts=ram.speed_mts,
        ram_channels={"single-channel": 1, "dual-channel": 2}.get(features.get("Memory channels", "").lower()),
        storage_gb=storage.capacity_gb if storage.type in ("SSD", "HDD") else None,
        storage_type=storage.type if storage.type in ("SSD", "HDD") else None,
        screen_inches=float(diagonal.group(1)) if diagonal else None,
        facts={k: v for k, v in facts.items() if v},
    )


def _gigabytes(text: str) -> int | None:
    m = re.fullmatch(r"\s*(\d+)\s*GB\s*", text, re.I)
    return int(m.group(1)) if m else None


def parse_partsurfer(payload: dict[str, Any]) -> CatalogAnswer:
    parts = (payload.get("Body") or {}).get("ProductBOM") or []
    if not parts:
        return CatalogAnswer("partsurfer", found=False)
    name = str(parts[0].get("ProductName") or "")
    descriptions = [re.sub(r"^(?:SKO|SPS|ASSY)-", "", str(p.get("EnhancedDescription") or "").strip()) for p in parts]

    def every(pattern: str) -> list[str]:
        return [d for d in descriptions if re.search(pattern, d, re.I)]

    def only(values: list[Any]) -> Any:
        """The one value every choice agrees on; None when they differ."""
        distinct = {v for v in values if v is not None}
        return distinct.pop() if len(distinct) == 1 else None

    boards = every(r"^MB\b")
    memory = every(r"\b(?:SODIMM|MEMORY)\b")
    drives = [m for d in descriptions if (m := _HP_DRIVE_RE.search(d))]
    panels = [p for p in every(r"\bPANEL\b") if _hp_inches(p)]
    batteries = [d for d in every(r"\bBATT") if not re.search(r"\b(?:RTC|CABLE)\b", d, re.I)]
    sized = _HP_SIZED_RE.search(name)  # "16 8GB/512"

    graphics = only(["dedicated" if re.search(r"\bDSC\b", b) else "built in" for b in boards])
    gpu = only([_hp_gpu(b) for b in boards]) if graphics == "dedicated" else None
    ram = only([(r.type, r.speed_mts) for r in map(sn.normalize_ram_type, memory)]) or (None, None)
    # One stick is listed whatever their number: 8 GB in a laptop with 16 means two.
    stick = only([sn.normalize_ram(m) for m in memory])
    channels = {1: 1, 2: 2}.get(int(sized.group(2)) / stick) if sized and stick else None
    storage_gb = int(sized.group(3)) * (1024 if sized.group(4) else 1) if sized else None
    screen = only([_hp_inches(p) for p in panels]) or _hp_inches(name, product_name=True)
    builds = {w for b in every(r"\b(?:BASE ENCLOSURE|TOP COVER|BACK COVER)\b")
              for w in re.findall(r"PLASTIC|ALUMINUM|ALUMINIUM|MAGNESIUM", b, re.I)}
    facts = {
        "battery": only([_hp_battery(b) for b in batteries]) or "",
        "screen": panels[0] if len(set(panels)) == 1 else "",
        "build": " and ".join(sorted(w.lower().replace("aluminum", "aluminium") for w in builds)),
    }
    return CatalogAnswer(
        "partsurfer",
        found=True,
        cpu=hp_cpu(name) or only([hp_cpu(b) for b in boards]),
        gpu=gpu,
        dedicated={"dedicated": True, "built in": False}.get(graphics),
        ram_gb=int(sized.group(2)) if sized else None,
        ram_type=ram[0],
        ram_speed_mts=ram[1],
        ram_channels=channels,
        storage_gb=storage_gb or only([_drive_gb(m) for m in drives]),
        storage_type=only([m.group(1).upper() for m in drives]),
        screen_inches=screen,
        facts={k: v for k, v in facts.items() if v},
    )


#: Memory and storage in a product name, after the screen size: "16 8GB/512", "15 16GB/1T".
_HP_SIZED_RE = re.compile(r"\b(1[0-8](?:\.\d)?)\s+(\d{1,3})GB/(\d{1,4})(T)?B?\b", re.I)
#: A drive in the parts list: "SSD 512GB 2280 PCIe-4x4 NVMe VAL", "SSD 512G PCIe4x4", "HDD 1TB".
_HP_DRIVE_RE = re.compile(r"^(SSD|HDD)\b[^/]*?\b(\d{3,4}|[1-8])\s?(GB?|TB?)\b", re.I)
#: A dedicated GPU on a system board: "MB DSC RTX30506GBR77445HSnSDC", "MB DSC MX550 2GB".
_HP_GPU_RE = re.compile(r"\bDSC\s*(?:(RTX|GTX)\s?(\d{4})|(MX)\s?(\d{3})|(RX)\s?(\d{4}[A-Z]{0,2}))", re.I)


def _hp_gpu(board: str) -> str | None:
    m = _HP_GPU_RE.search(board)
    if m is None:
        return None
    if m.group(5):
        return f"AMD Radeon RX {m.group(6).upper()}"
    kind, number = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    return f"NVIDIA GeForce {kind.upper()} {number}"


def _hp_inches(text: str, *, product_name: bool = False) -> float | None:
    """The screen size a panel part ("RAW PANEL LCD 15.6 FHD", "PANEL 16WUXGA")
    or a product name ("HP 250 15.6 inch G9", "HP P4G1i16 U5 225U 16 8GB/512") says."""
    if product_name:
        m = re.search(r"\b(1[0-8](?:\.\d)?)\s*inch\b", text, re.I) or _HP_SIZED_RE.search(text)
    else:
        m = re.search(r"\bPANEL\D{0,12}?(1[0-8](?:\.\d)?)(?!\d)", text, re.I)
    return float(m.group(1)) if m else None


def _hp_battery(part: str) -> str | None:
    """ "BATT 3C56Wh 4.84Ah RX03056XL-PL" -> "56 Wh"."""
    m = re.search(r"(\d{2,3})\s?WH?\b", part, re.I)
    return f"{m.group(1)} Wh" if m else None


def _drive_gb(m: re.Match[str]) -> int:
    return int(m.group(2)) * (1024 if m.group(3).upper().startswith("T") else 1)


#: HP's short CPU names, in product names and system boards, and their full form.
_HP_CPUS = (
    (re.compile(r"\bU([579])[\s-]?(\d{3}[A-Z]{0,2})\b", re.I), "Intel Core Ultra {} {}"),
    (re.compile(r"\bi([3579])[\s-]?(\d{4,5}[A-Z]{0,2})\b", re.I), "Intel Core i{}-{}"),
    (re.compile(r"\bRAI([3579])[\s-]?(\d{3})(?!\d)", re.I), "AMD Ryzen AI {} {}"),
    (re.compile(r"(?:\b|(?<=GB))R([3579])(?:\s?PRO)?[\s-]?(\d{3,4}[A-Z]{0,2})(?!\d)", re.I), "AMD Ryzen {} {}"),
    (re.compile(r"\b(?:C|CORE)\s?([3579])[\s-]?(\d{3}[A-Z])\b", re.I), "Intel Core {} {}"),
    (re.compile(r"(?<![\w.-])([3579])-(\d{3}[UHP])\b", re.I), "Intel Core {} {}"),
)


def hp_cpu(text: str) -> str | None:
    """The CPU an HP product name or system board states in short:
    "U5 225U" -> "Intel Core Ultra 5 225U", "MB UMA R5230" -> "AMD Ryzen 5 230"."""
    for pattern, full in _HP_CPUS:
        match = pattern.search(text)
        if match:
            return full.format(match.group(1), match.group(2).upper())
    return None
