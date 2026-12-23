"""Laptop models named in an ad: exact codes and model lines.

Shops often name the laptop instead of, or as well as, its CPU. Two kinds of
names are read here:

* An **exact code** stands for one configuration: a Lenovo part number
  ("83RR00GGHV"), an HP part number ("B9YX6ET") or product number
  ("15-fd0127dx"), an ASUS model with its configuration ("X1504VA-BQ123"), an
  Acer part number ("NX.JSVEU.00P") or model with its configuration
  ("A315-59-76ZH").
* A **model line** is shared by several configurations of one platform:
  "HP ProBook 4 G1i", "Lenovo 15IRH10", "ASUS X1504VA", "Dell Pro PV15250",
  "Latitude 5520", "MacBook Neo".

Each brand's names are only looked for in ads that name the brand or one of
its series. Pure functions, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["LaptopModel", "brand_of", "laptop_models"]


@dataclass(frozen=True)
class LaptopModel:
    #: What two ads for the same laptop share, in lower case: "hp b9yx6et".
    key: str
    #: How the model is shown: "HP B9YX6ET", "HP ProBook 4 G1i".
    name: str
    #: An exact code (one configuration) rather than a model line.
    exact: bool


_BRANDS: dict[str, re.Pattern[str]] = {
    "hp": re.compile(r"\b(?:hp|elitebook|probook|zbook|omnibook|pavilion|victus|envy|spectre|omen)\b", re.I),
    "lenovo": re.compile(r"\b(?:lenovo|thinkpad|thinkbook|ideapad|yoga|legion|loq)\b", re.I),
    "asus": re.compile(r"\b(?:asus|vivobook|zenbook|expertbook|tuf|rog|proart)\b", re.I),
    "acer": re.compile(r"\b(?:acer|aspire|nitro|swift|predator|travelmate|extensa)\b", re.I),
    "dell": re.compile(r"\b(?:dell|latitude|inspiron|vostro|precision|xps|alienware)\b", re.I),
    "apple": re.compile(r"\b(?:apple|macbook)\b", re.I),
}

# -- HP ---------------------------------------------------------------------- #

#: Part numbers: five characters and a region pair, "B9YX6ET", "DJ7V4EA#ABB";
#: some shops add a "W" ("CW5W8EAW").
_HP_PART_RE = re.compile(r"\b((?=[0-9A-Z]{0,4}\d)[0-9A-Z]{5}(?:EA|ET|UA|ES|EC|EM|AA|AT|AB))W?(?:#[A-Z0-9]{3})?\b")
#: Product numbers of consumer models: "15-fd0127dx", "16-by0018nm".
_HP_PRODUCT_RE = re.compile(r"\b(1[3-7])[\s\-]?(?!gb|tb|hz)([a-z]{2})(\d)(\d{3})([a-z]{2})\b", re.I)
_HP_BUSINESS_RE = re.compile(
    r"\b(elitebook|probook|zbook)\s*(?:x360\s*)?(\d{1,4}|fury|power|firefly|studio|create)?"
    r"\s*(?:1[3-7]\s+)?g(\d{1,2})([ia])?r?\b",
    re.I,
)
_HP_2X0_RE = re.compile(r"\b(2[45][05])\s?(r)?\s*g(\d{1,2})\b", re.I)

# -- Lenovo ------------------------------------------------------------------ #

#: Part numbers: machine type, model and region, "83RR00GGHV", "21SK007YSC".
_LENOVO_PART_RE = re.compile(r"\b((?:8[0-3]|2[01])[A-Z0-9]{2})([0-9A-Z]{4}[A-Z]{2})W?\b")
#: Product names: size, platform and generation, "15IRH10", "14AKP10".
_LENOVO_NAME_RE = re.compile(r"\b(1[3-8])([AI][A-Z]{2})(\d{1,2})H?\b")
#: "T480" names one model; "T14" names one only with its generation ("T14 Gen 3", "T14 G3").
_THINKPAD_RE = re.compile(
    r"\bthinkpad\s+(?:([txelp]\d{3}[a-z]?)|([txelp]1[2-6][a-z]?)\s*(?:gen|g)\.?\s*(\d{1,2})"
    r"|x1\s+(carbon|yoga|nano)\s*(?:gen|g)\.?\s*(\d{1,2}))\b",
    re.I,
)
#: V-series names: "V15 G4 AMN".
_LENOVO_V_RE = re.compile(r"\bV(1[3-7])\s*G(\d)\s*([A-Z]{3})\b")
_THINKBOOK_RE = re.compile(r"\bthinkbook\s+(1[3-6])s?\s*g(\d{1,2})(?:\s*([a-z]{3}))?\b", re.I)

# -- ASUS -------------------------------------------------------------------- #

#: Model codes, with their configuration when given: "E1504FA-BQA2876".
_ASUS_RE = re.compile(r"\b(?!RX\d|MX\d)([A-Z]{1,2}\d{3,4}[A-Z]{1,4}\d?)(?:-([A-Z0-9]{3,8}))?\b")

# -- Acer -------------------------------------------------------------------- #

_ACER_PART_RE = re.compile(r"\bNX\.([A-Z0-9]{5})\.([A-Z0-9]{3,4})\b", re.I)
#: Model numbers, with their configuration when given: "A315-59-76ZH", "AG15-72P".
_ACER_MODEL_RE = re.compile(r"\b([A-Z]{1,3}\d{2,3}-\d{2,3}[A-Z]{0,2})(?:-([A-Z0-9]{4,5}))?\b")

# -- Dell -------------------------------------------------------------------- #

_DELL_LINE_RE = re.compile(r"\b(latitude|inspiron|vostro|precision)\s+(?:1[3-7]\s+)?(\d{4})\b", re.I)
#: The 2025 names: "Dell Pro 14 PC14250", "Pro 15 Essential PV15250", "Dell 15 DC15250".
_DELL_PRO_RE = re.compile(r"\b(P[VCBA]1[3-6]\d{3}|D[BC]1[3-6]\d{3})\b")
_XPS_RE = re.compile(r"\bxps\s+(1[3-7])\s+(\d{4})\b", re.I)

# -- Apple ------------------------------------------------------------------- #

_MACBOOK_RE = re.compile(r"\bmacbook\s*(air|pro|neo)?\b(?:\s*(1[3-6])(?:[.,]\d)?(?=\s|\"|''|inch|in\b|incha|$))?", re.I)
_YEAR_RE = re.compile(r"\b(20(?:1[2-9]|2\d))\b")


def _hp(title: str, text: str) -> list[LaptopModel]:
    out: list[LaptopModel] = []
    for m in _HP_PART_RE.finditer(text):
        out.append(LaptopModel(f"hp {m.group(1).lower()}", f"HP {m.group(1)}", True))
    for m in _HP_PRODUCT_RE.finditer(text):
        code = f"{m.group(1)}-{m.group(2)}{m.group(3)}{m.group(4)}{m.group(5)}".lower()
        out.append(LaptopModel(f"hp {code}", f"HP {code}", True))
    for m in _HP_PRODUCT_RE.finditer(title):
        series = f"{m.group(1)}-{m.group(2)}{m.group(3)}".lower()
        out.append(LaptopModel(f"hp {series}", f"HP {series} series", False))
    for m in _HP_BUSINESS_RE.finditer(title):
        line = {"elitebook": "EliteBook", "probook": "ProBook", "zbook": "ZBook"}[m.group(1).lower()]
        number = (m.group(2) or "").title()
        gen = f"G{m.group(3)}{(m.group(4) or '').lower()}"
        name = " ".join(x for x in ("HP", line, number, gen) if x)
        out.append(LaptopModel(name.lower(), name, False))
    for m in _HP_2X0_RE.finditer(title):
        name = f"HP {m.group(1)}{(m.group(2) or '').upper()} G{m.group(3)}"
        out.append(LaptopModel(name.lower(), name, False))
    return out


def _lenovo(title: str, text: str) -> list[LaptopModel]:
    out: list[LaptopModel] = []
    for m in _LENOVO_PART_RE.finditer(text):
        part = f"{m.group(1)}{m.group(2)}"
        out.append(LaptopModel(f"lenovo {part.lower()}", f"Lenovo {part}", True))
    for m in _LENOVO_PART_RE.finditer(text):
        out.append(LaptopModel(f"lenovo {m.group(1).lower()}", f"Lenovo {m.group(1)} series", False))
    for m in _LENOVO_NAME_RE.finditer(title):
        out.append(LaptopModel(
            f"lenovo {m.group(2).lower()}{m.group(3)}", f"Lenovo {m.group(1)}{m.group(2)}{m.group(3)}", False))
    for m in _THINKPAD_RE.finditer(title):
        if m.group(1):
            name = f"ThinkPad {m.group(1)[:4].upper()}{m.group(1)[4:].lower()}"
        elif m.group(2):
            name = f"ThinkPad {m.group(2)[:3].upper()}{m.group(2)[3:].lower()} Gen {m.group(3)}"
        else:
            name = f"ThinkPad X1 {m.group(4).title()} Gen {m.group(5)}"
        out.append(LaptopModel(f"lenovo {name.lower()}", f"Lenovo {name}", False))
    for m in _LENOVO_V_RE.finditer(title):
        name = f"V{m.group(1)} G{m.group(2)} {m.group(3)}"
        out.append(LaptopModel(f"lenovo {name.lower()}", f"Lenovo {name}", False))
    for m in _THINKBOOK_RE.finditer(title):
        name = f"ThinkBook {m.group(1)} G{m.group(2)}" + (f" {m.group(3).upper()}" if m.group(3) else "")
        out.append(LaptopModel(f"lenovo {name.lower()}", f"Lenovo {name}", False))
    return out


def _asus(title: str, text: str) -> list[LaptopModel]:
    out: list[LaptopModel] = []
    for m in _ASUS_RE.finditer(text):
        if m.group(2):
            code = f"{m.group(1)}-{m.group(2)}"
            out.append(LaptopModel(f"asus {code.lower()}", f"ASUS {code}", True))
    for m in _ASUS_RE.finditer(title):
        out.append(LaptopModel(f"asus {m.group(1).lower()}", f"ASUS {m.group(1)}", False))
    return out


def _acer(title: str, text: str) -> list[LaptopModel]:
    out: list[LaptopModel] = []
    for m in _ACER_PART_RE.finditer(text):
        code = f"NX.{m.group(1)}.{m.group(2)}".upper()
        out.append(LaptopModel(f"acer {code.lower()}", f"Acer {code}", True))
    for m in _ACER_MODEL_RE.finditer(text):
        if m.group(2):
            code = f"{m.group(1)}-{m.group(2)}".upper()
            out.append(LaptopModel(f"acer {code.lower()}", f"Acer {code}", True))
    for m in _ACER_MODEL_RE.finditer(title):
        out.append(LaptopModel(f"acer {m.group(1).lower()}", f"Acer {m.group(1).upper()}", False))
    return out


def _dell(title: str, text: str) -> list[LaptopModel]:
    out: list[LaptopModel] = []
    for m in _DELL_PRO_RE.finditer(title):
        name = f"Dell {'Pro ' if m.group(1).startswith('P') else ''}{m.group(1)}"
        out.append(LaptopModel(f"dell {m.group(1).lower()}", name, False))
    for m in _DELL_LINE_RE.finditer(title):
        name = f"Dell {m.group(1).title()} {m.group(2)}"
        out.append(LaptopModel(name.lower(), name, False))
    for m in _XPS_RE.finditer(title):
        name = f"Dell XPS {m.group(1)} {m.group(2)}"
        out.append(LaptopModel(name.lower(), name, False))
    return out


def _apple(title: str, text: str) -> list[LaptopModel]:
    m = _MACBOOK_RE.search(title)
    if m is None:
        return []
    kind = (m.group(1) or "").title()
    if kind == "Neo":
        return [LaptopModel("apple macbook neo", "MacBook Neo", False)]
    year = _YEAR_RE.search(title)
    if not kind or year is None:
        return []  # a MacBook of any year could have any chip
    name = " ".join(x for x in ("MacBook", kind, m.group(2), year.group(1)) if x)
    return [LaptopModel(f"apple {name.lower()}", name, False)]


_BY_BRAND = {"hp": _hp, "lenovo": _lenovo, "asus": _asus, "acer": _acer, "dell": _dell, "apple": _apple}


def brand_of(title: str) -> str | None:
    """The laptop's maker as the title names it, by name or by series."""
    return next((brand for brand, pattern in _BRANDS.items() if pattern.search(title)), None)


def laptop_models(title: str, description: str | None = None) -> list[LaptopModel]:
    """The laptop models an ad names: exact codes first, then model lines.

    Model lines are read from the title only; exact codes from the
    description too, where shops often put the part number.
    """
    title = title or ""
    text = f"{title} {description or ''}"
    found: list[LaptopModel] = []
    for brand, pattern in _BRANDS.items():
        if pattern.search(title):
            found.extend(_BY_BRAND[brand](title, text))
    unique = {m.key: m for m in sorted(found, key=lambda m: not m.exact)}
    return list(unique.values())
