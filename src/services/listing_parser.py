"""Listing Parser (PRD §21.3, Module 6).

Converts raw records produced by source adapters (:class:`RawListing` from
``src.sources.base``, or plain dicts) into
structured domain :class:`Listing` objects ready for storage and scoring.

Responsibilities:
  * clean raw metadata (title/price/location/date/images/sponsored flags),
  * run spec normalization via ``src.services.spec_normalizer`` (single
    source of truth — no RAM/CPU/GPU/storage parsing happens here),
  * normalize native prices to EUR through ``ExchangeRatesConfig``,
  * apply local-shipping assumptions (Bosnian sources) / shipping+customs
    components (international sources) via ``CustomsConfig``,
  * skip invalid listings with recorded errors, deduplicate within a batch
    on the composite ``(source, listing_id)`` key.

This module performs NO network I/O, NO scoring, NO persistence.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from src.config import (
    DEFAULT_CONFIG_PATH,
    AppConfig,
    ExchangeRatesConfig,
    SourceConfig,
    load_config,
)
from src.models.domain import (
    AD_CREATED_KEY,
    AdDetails,
    CpuSpecs,
    GpuSpecs,
    Listing,
    ParsedSpecs,
)
from src.services import faults, integrated_graphics, memory_power
from src.services import spec_normalizer as sn
from src.sources.base import RawListing as AdapterRawListing
from src.utils.pacing import Steps, finish

__all__ = [
    "ParseError",
    "ParseResult",
    "ListingParser",
    "ad_page_attributes",
    "cpu_brand",
    "gpu_brand",
    "hardware_attributes",
    "own_graphics",
    "parser_version",
    "parse_raw_listings",
    "parse_specs",
    "spec_confidence",
]

@functools.lru_cache(maxsize=1)
def parser_version() -> str:
    """A fingerprint of the code that reads specs from an ad's text.

    It changes whenever that code does, so stored ads need their specs read
    again only after an update, with no version number to remember to bump.
    """
    digest = hashlib.sha256()
    for module in (__file__, sn.__file__, integrated_graphics.__file__, faults.__file__, memory_power.__file__):
        with open(module, "rb") as f:
            digest.update(f.read())
    return digest.hexdigest()[:16]


#: Marketplace ids that ship domestically within Bosnia & Herzegovina.
#: For these, shipping/customs are zero and ships_to_target_country is True.
_LOCAL_BA_SOURCES = {"olx_ba", "ekupi_ba", "laptopi_ba"}

_ACCESSORY_NOUN = (
    r"(?:tastatur\w*|keyboard|baterij\w*|punja[čc]\w*|adapter\w*|ekran\w*|displ\w*|"
    r"mati[čc]n\w+\s+plo[čc]\w*|hinge\w*|[šs]ark\w*|ku[ćc]i[šs]t\w*|palmrest|torb\w*|ruksak\w*|"
    r"futrol\w*|stalak|postolj\w*|hladnja[kc]\w*|cooler|docking\w*|dock|mi[šs]|"
    r"memorij\w*|ram|ssd|hdd|dij?elovi?|djelovi?|delovi)"
)

#: An ad for a part rather than a laptop: it opens with the part's name, names a
#: part "for" something, or offers spare parts outright. A part merely mentioned
#: ("nova baterija", "15.6 ekran") does not count.
_ACCESSORY_RE = re.compile(
    r"^\W*(?:(?:laptop|nov[aio]?|original\w*|polovn\w*)\s+){0,2}" + _ACCESSORY_NOUN + r"(?:\s|$)"
    r"|\b" + _ACCESSORY_NOUN + r"\s+za\s+\w"
    r"|\brezervni\s+dij?elovi?\b|\blaptop\s+(?:dij?elovi?|delovi)\b|\bparts\b",
    re.IGNORECASE,
)

#: Non-laptop noise titles ("SSD 512GB" sold standalone etc.).
_STANDALONE_COMPONENT_RE = re.compile(
    r"^\s*(?:ssd|hdd|nvme|m\.?2|ram|ddr\d|memorij\w*|napun\w*|power\s*bank)\b",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ParseError:
    """One skipped/rejected raw listing with machine-readable reason."""

    listing_id: str | None
    reason: str                      # e.g. "missing_listing_id", "duplicate"
    detail: str | None = None
    url: str | None = None


@dataclass
class ParseResult:
    """Outcome of one parse batch (consumed by Scheduler/Storage)."""

    listings: list[Listing] = field(default_factory=list)
    errors: list[ParseError] = field(default_factory=list)
    skipped_count: int = 0
    parsed_count: int = 0
    duplicate_count: int = 0         # subset of skipped_count

    def __len__(self) -> int:
        return len(self.listings)


# --------------------------------------------------------------------------- #
# Normalized view over the raw-listing shapes
# --------------------------------------------------------------------------- #


def _as_dict(raw: Any) -> dict[str, Any]:
    """Project an adapter RawListing or a plain dict onto one normalized field dict."""
    if isinstance(raw, AdapterRawListing):
        f = raw.fields or {}
        params = f.get("raw_attributes") or f.get("structured_params") or {}
        images = f.get("images") or []
        images_count = f.get("images_count")
        if images_count is None and isinstance(images, list):
            images_count = len(images) or None
        return {
            "listing_id": raw.listing_id,
            "source": raw.source,
            "url": raw.url,
            "title": raw.title,
            "price_text": f.get("price_text"),
            "price_value": f.get("price_value"),
            "negotiable": bool(f.get("negotiable", False)),
            "condition": f.get("condition"),
            "source_attributes": f.get("source_attributes") or {},
            "currency_hint": raw.currency_hint or f.get("currency"),
            "location": f.get("location"),
            "posted_text": f.get("posted_text"),
            "description": f.get("description"),
            "structured_params": {str(k): str(v) for k, v in (params or {}).items()},
            "is_sponsored": bool(f.get("is_sponsored", False)),
            "seller_name": f.get("seller_name"),
            "seller_type": f.get("seller_type", "unknown"),
            "images_count": images_count,
            "fetched_at": raw.fetched_at,
            "fetch_context": f.get("fetch_context") or {},
            "raw_payload": {"fields": dict(f)},
        }
    if isinstance(raw, dict):  # tolerant path for manual imports / tests
        f = raw.get("fields") or {}
        merged = {**f, **{k: v for k, v in raw.items() if k != "fields"}}
        return {
            "listing_id": merged.get("listing_id"),
            "source": merged.get("source") or merged.get("marketplace") or "olx_ba",
            "url": merged.get("url"),
            "title": merged.get("title"),
            "price_text": _text_or_none(
                merged.get("price_text") if merged.get("price_text") is not None
                else merged.get("price")
            ),
            "price_value": merged.get("price_value"),
            "negotiable": bool(merged.get("negotiable", False)),
            "condition": merged.get("condition"),
            "currency_hint": merged.get("currency_hint") or merged.get("currency"),
            "location": merged.get("location"),
            "posted_text": merged.get("posted_text"),
            "description": merged.get("description"),
            "structured_params": {
                str(k): str(v)
                for k, v in (
                    merged.get("structured_params")
                    or merged.get("raw_attributes")
                    or {}
                ).items()
            },
            "is_sponsored": bool(merged.get("is_sponsored", False)),
            "seller_name": merged.get("seller_name"),
            "seller_type": merged.get("seller_type", "unknown"),
            "images_count": merged.get("images_count"),
            "fetched_at": merged.get("fetched_at") or datetime.now(timezone.utc),
            "fetch_context": merged.get("fetch_context") or {},
            "raw_payload": dict(merged),
        }
    raise TypeError(f"Unsupported raw listing type: {type(raw)!r}")


def _text_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #


class ListingParser:
    """Stateless converter: adapter raw records → domain Listings."""

    def __init__(self, app_config: AppConfig) -> None:
        self._app = app_config
        self._sources: dict[str, SourceConfig] = {
            s.name: s for s in app_config.sources
        }

    # -- public API -------------------------------------------------------- #

    def parse(
        self,
        raw_listings: list[Any],
        source_config: SourceConfig | str | None = None,
    ) -> ParseResult:
        return finish(self.parse_steps(raw_listings, source_config))

    def parse_steps(
        self,
        raw_listings: list[Any],
        source_config: SourceConfig | str | None = None,
    ) -> Steps[ParseResult]:
        result = ParseResult()
        seen_keys: set[tuple[str, str]] = set()

        for raw in raw_listings:
            yield
            try:
                data = _as_dict(raw)
            except TypeError as exc:  # pragma: no cover - defensive
                result.errors.append(ParseError(None, "unsupported_type", str(exc)))
                result.skipped_count += 1
                continue

            sconfig = self._resolve_source(data, source_config)
            # An explicit SourceConfig pins the whole batch (adapters stamp it
            # on every record); only when none was given do we trust the
            # per-record "source" field, so mixed-source batches dedupe on the
            # true composite key instead of collapsing same-id listings from
            # different sources into one.
            if not isinstance(source_config, SourceConfig):
                raw_source = str(data.get("source") or "").strip()
                if raw_source:
                    sconfig = self._sources.get(raw_source) or sconfig
            listing, error = self._parse_one(data, sconfig)

            if error is not None:
                if error.reason == "duplicate":
                    result.duplicate_count += 1
                result.errors.append(error)
                result.skipped_count += 1
                continue

            assert listing is not None
            key = (listing.source, listing.listing_id)
            if key in seen_keys:
                result.errors.append(
                    ParseError(listing.listing_id, "duplicate",
                               f"(source, listing_id) already in batch", listing.url)
                )
                result.skipped_count += 1
                result.duplicate_count += 1
                continue
            seen_keys.add(key)
            result.listings.append(listing)
            result.parsed_count += 1

        return result

    # -- internals ---------------------------------------------------------- #

    def _resolve_source(
        self, data: dict[str, Any], explicit: SourceConfig | str | None
    ) -> SourceConfig | None:
        if isinstance(explicit, SourceConfig):
            return explicit
        name = explicit or data.get("source") or ""
        return self._sources.get(str(name))

    def _parse_one(
        self, data: dict[str, Any], sconfig: SourceConfig | None
    ) -> tuple[Listing | None, ParseError | None]:
        listing_id = str(data.get("listing_id") or "").strip()
        title = sn.clean_text(data.get("title"))
        url = (data.get("url") or "").strip() or None

        # ---- hard validity checks ---------------------------------------- #
        if not listing_id:
            return None, ParseError(None, "missing_listing_id", None, url)
        if not title:
            return None, ParseError(listing_id, "missing_title", None, url)
        if not url:
            return None, ParseError(listing_id, "missing_url", None, None)

        source_name = sconfig.name if sconfig else str(data.get("source") or "olx_ba")

        # ---- clearly-not-a-laptop rejection ------------------------------- #
        description = sn.clean_text(data.get("description")) or None
        params = data.get("structured_params") or {}
        blob = f"{title} {description or ''}"
        if _STANDALONE_COMPONENT_RE.match(title) and not _looks_like_laptop(blob):
            return None, ParseError(listing_id, "not_a_laptop",
                                    "standalone component ad", url)

        # ---- price --------------------------------------------------------- #
        pnorm = sn.normalize_price(data.get("price_text"))
        price_value = data.get("price_value")
        if isinstance(price_value, (int, float)) and price_value > 0:
            # The marketplace's own number beats re-reading its display text.
            checked = sn.check_price(float(price_value))
            pnorm = sn.PriceNorm(checked.amount_bam, pnorm.negotiable, checked.invalid_reason)
        negotiable = pnorm.negotiable or bool(data.get("negotiable"))
        currency = str(
            data.get("currency_hint")
            or (sconfig.currency if sconfig else "BAM")
        ).upper()
        price = pnorm.amount_bam
        suspicious = price is None and pnorm.invalid_reason not in (None, "empty")
        if price == 0:  # "Gratis"/"0" — never a valid deal price
            price = None
            suspicious = True

        # ---- spec normalization (normalizer is single source of truth) ----- #
        parsed_specs = parse_specs(title, description, params)
        condition, _cond_dirty = sn.normalize_condition(title, description)
        stated = data.get("condition")
        if stated in ("new", "used", "refurbished", "damaged") and condition not in (
            "damaged", "refurbished"
        ):
            # What the seller ticked on the site beats guessing from the title,
            # except that text admitting damage or refurbishment always counts.
            condition = stated
        is_accessory = _is_accessory(title, parsed_specs)

        # ---- currency normalization to EUR --------------------------------- #
        fx = self._app.exchange_rates
        price_normalized = fx.to_eur(price, currency) if price is not None else None

        # ---- shipping / customs -------------------------------------------- #
        total, shipping_norm, customs_tax, ships_to = self._cost_components(
            data, sconfig, price_normalized, fx
        )

        # ---- confidence ----------------------------------------------------- #
        confidence = _confidence(parsed_specs, price, suspicious)

        posted_at = sn.parse_posted_datetime(data.get("posted_text"))
        fetched_at = data.get("fetched_at") or datetime.now(timezone.utc)
        images_count = data.get("images_count")
        location = data.get("location")
        if not isinstance(location, str) or not location.strip():
            location = None
        seller_type = data.get("seller_type") or "unknown"
        if seller_type not in ("private", "business", "unknown"):
            seller_type = "unknown"

        missing_fields = [
            name for name, val in (
                ("posted_at", posted_at),
                ("location", location),
                ("images_count", images_count),
                ("price", price),
            )
            if val is None
        ]
        warnings: list[str] = []
        if negotiable:
            warnings.append("price negotiable")
        if suspicious:
            warnings.append(f"suspicious price ({pnorm.invalid_reason or 'zero/free'})")
        if is_accessory:
            warnings.append("accessory/parts keywords in title")

        listing = Listing(
            listing_id=listing_id,
            source=source_name,
            title=title,
            url=url,
            category="laptops",
            location=location,
            posted_at=posted_at,
            first_seen_at=fetched_at,
            last_seen_at=fetched_at,
            status="active",
            price=price,
            currency=currency,
            negotiable=negotiable,
            price_raw_text=data.get("price_text"),
            price_normalized=price_normalized,
            shipping_cost=None,
            shipping_cost_normalized=shipping_norm,
            estimated_customs_tax=customs_tax,
            total_price_normalized=total,
            ships_to_target_country=ships_to,
            condition=condition,
            parsed_specs=parsed_specs,
            seller_name=data.get("seller_name"),
            seller_type=seller_type,
            images_count=images_count,
            description=description,
            raw_attributes={
                **params,
                **{str(k): str(v) for k, v in (data.get("source_attributes") or {}).items()},
            },
            is_sponsored=bool(data.get("is_sponsored")),
            is_accessory_or_parts=is_accessory,
            confidence=confidence,
            missing_fields=missing_fields,
            parse_warnings=warnings,
            raw_payload=data.get("raw_payload") or {},
        )
        return listing, None

    def with_details(self, listing: Listing, details: AdDetails | None) -> Listing:
        """``listing`` with what its own page adds: the description and the
        characteristics that describe the hardware, and its specs read again.

        Returns ``listing`` itself when there is nothing to add.
        """
        if details is None or not details.found:
            return listing
        attributes = ad_page_attributes(details.attributes)
        merged = {**listing.raw_attributes, **attributes}
        description = details.description or listing.description
        if merged == listing.raw_attributes and description == listing.description:
            return listing
        return self.refresh_specs(
            listing.model_copy(update={"raw_attributes": merged, "description": description})
        )

    def with_price(self, listing: Listing, price: float | None) -> Listing:
        """``listing`` at the price its own page asks now; ``listing`` itself
        when that is no news, or no plausible price."""
        amount = sn.check_price(price).amount_bam if price is not None else None
        if amount is None or listing.price is None or abs(amount - listing.price) < 0.01:
            return listing
        eur = self._app.exchange_rates.to_eur(amount, listing.currency)
        total, shipping, customs, ships_to = self._cost_components(
            {"source": listing.source}, self._sources.get(listing.source), eur,
            self._app.exchange_rates,
        )
        return listing.model_copy(update={
            "price": amount,
            "price_raw_text": None,
            "price_normalized": eur,
            "shipping_cost_normalized": shipping,
            "estimated_customs_tax": customs,
            "total_price_normalized": total,
            "ships_to_target_country": ships_to,
        })

    def refresh_specs(self, listing: Listing) -> Listing:
        """``listing`` with its specs read again from its stored text.

        Listings saved by earlier runs keep the specs they were parsed with;
        this lets every improvement to spec reading reach them too. Only the
        fields that come from the ad's text change.
        """
        specs = _read_specs(listing.title, listing.description, tuple(hardware_attributes(listing).items()))
        if specs == listing.parsed_specs:
            return listing
        suspicious = any(w.startswith("suspicious price") for w in listing.parse_warnings)
        return listing.model_copy(update={
            "parsed_specs": specs,
            "confidence": _confidence(specs, listing.price, suspicious),
            "is_accessory_or_parts": _is_accessory(listing.title, specs),
        })

    def _cost_components(
        self,
        data: dict[str, Any],
        sconfig: SourceConfig | None,
        price_normalized: float | None,
        fx: ExchangeRatesConfig,
    ) -> tuple[float | None, float | None, float | None, bool | None]:
        """Return (total_eur, shipping_eur, customs_eur, ships_to_target)."""
        if price_normalized is None:
            # No base price → totals are meaningless; still record locality.
            if sconfig is None or not sconfig.international:
                return None, 0.0, 0.0, True
            return None, None, None, None

        source_name = sconfig.name if sconfig else str(data.get("source") or "")
        is_local = (
            sconfig is not None and not sconfig.international
        ) or source_name in _LOCAL_BA_SOURCES or sconfig is None

        if is_local:
            # Bosnian marketplaces: pickup/local delivery, no cross-border costs.
            return round(price_normalized + 0.0 + 0.0, 2), 0.0, 0.0, True

        ctx = data.get("fetch_context") or {}
        shipping_native = ctx.get("shipping_cost")
        origin = ctx.get("seller_country") or ctx.get("origin_country")
        target = sconfig.target_shipping_country if sconfig else "BA"
        ships_to = ctx.get("ships_to_target_country")
        if ships_to is None and origin is not None:
            ships_to = origin.strip().upper() == target

        shipping_eur = fx.to_eur(float(shipping_native), str(
            ctx.get("shipping_currency") or data.get("currency_hint") or "EUR"
        )) if shipping_native is not None else 0.0

        customs_rate = self._app.customs.rate_for_origin(origin)
        customs_eur = round(price_normalized * customs_rate, 2) if customs_rate else 0.0

        total = round(price_normalized + (shipping_eur or 0.0) + customs_eur, 2)
        return total, shipping_eur, customs_eur, ships_to


# --------------------------------------------------------------------------- #
# Small pure helpers (no parsing heuristics — those live in spec_normalizer)
# --------------------------------------------------------------------------- #


#: ``raw_attributes`` the adapter adds about the ad itself (where, how promoted),
#: next to the ad's own spec tab; they say nothing about the hardware.
_SOURCE_ATTRIBUTE_KEYS = frozenset({"city_id", "sponsored_level", "original_price", "badges"})


def hardware_attributes(listing: Listing) -> dict[str, str]:
    """The ad's characteristics that describe the laptop."""
    return {k: v for k, v in listing.raw_attributes.items() if k not in _SOURCE_ATTRIBUTE_KEYS}


@functools.lru_cache(maxsize=4096)
def _read_specs(title: str, description: str | None, attributes: tuple[tuple[str, str], ...]) -> ParsedSpecs:
    """:func:`parse_specs`, remembered: every check reads again the ads whose
    hardware came from elsewhere (some 1,400), and their text seldom changes."""
    return parse_specs(title, description, dict(attributes))


#: Characteristics on an ad's own page that describe its hardware, and the
#: names :func:`parse_specs` knows them by. The rest (colour, ports …) would
#: only mislead the spec reading. The number of cores is left out: "1" as often
#: as the real one.
CPU_CLOCK_KEY = "Brzina procesora (GHz)"
_AD_PAGE_ATTRIBUTES = {
    "Model procesora": "Model procesora",
    "Procesor": "Procesor",
    "Grafička karta (model)": "Grafička karta",
    "Proizvođač graf. kartice": "Proizvođač grafičke",
    "Vrsta grafičke": "Vrsta grafičke",
    "Memorija grafičke": "Memorija grafičke",
    "RAM": "RAM",
    "SSD kapacitet (GB)": "SSD kapacitet",
    "HDD - Hard disk (GB)": "HDD kapacitet",
    "Display (incha)": "Display",
    "Operativni sistem": "Operativni sistem",
    "Rezolucija": "Rezolucija",
    CPU_CLOCK_KEY: CPU_CLOCK_KEY,
    "Godina proizvodnje": "Godina proizvodnje",
    "Baterija (trajanje)": "Baterija (trajanje)",
    "Garancija (mjeseci)": "Garancija (mjeseci)",
    "Masa (kg)": "Masa (kg)",
    AD_CREATED_KEY: AD_CREATED_KEY,
}
#: Those read on their own (:func:`_page_facts`), never as part of the ad's text.
_FACT_KEYS = frozenset({
    "Rezolucija", CPU_CLOCK_KEY, "Godina proizvodnje", "Baterija (trajanje)", "Garancija (mjeseci)", "Masa (kg)",
    AD_CREATED_KEY,
})
#: Resolutions shops tick whatever the screen (December 2026: 34 of the 37 ads
#: with one of these name another in their text).
_PLACEHOLDER_RESOLUTIONS = frozenset({"1024 x 768", "2560 x 1440"})
_CPU_MODEL_KEY, _CPU_BRAND_KEY = "Model procesora", "Procesor"
_GPU_MODEL_KEY, _GPU_VENDOR_KEY = "Grafička karta", "Proizvođač grafičke"
_VRAM_KEY = "Memorija grafičke"
_SSD_KEY, _HDD_KEY, _DISPLAY_KEY = "SSD kapacitet", "HDD kapacitet", "Display"
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")

_RAM_KEY = "RAM"

#: A memory size many shop ads carry whatever the laptop has. Some laptops do
#: have it, so it counts when the ad says nothing else.
_PLACEHOLDER_RAM_GB = 12
#: What an ad that gives two figures for its memory or storage loses in
#: confidence, for each.
_UNSETTLED_COST = 0.05
#: Two screen sizes this close are one screen, rounded ("15" and "15.6").
_SAME_SCREEN = 0.65
#: Smaller "drives" are RAM typed into the wrong field (8, 16 GB).
_MIN_DRIVE_GB = 32
#: The ends of OLX's screen-size list, "more than 19" and "less than 10.1":
#: shops pick them as placeholders, and no laptop is either.
_SCREEN_RANGE_RE = re.compile(r"^\s*(?:vi[šs]e|manje)\s+od\b", re.IGNORECASE)


def ad_page_attributes(attributes: dict[str, str]) -> dict[str, str]:
    """The hardware characteristics of an ad page, as :func:`parse_specs` reads them."""
    out: dict[str, str] = {}
    # One shop fills every number in as 100, and the year as 2008.
    a_template = "100" in (attributes.get("Masa (kg)"), attributes.get(CPU_CLOCK_KEY))
    for name, key in _AD_PAGE_ATTRIBUTES.items():
        value = str(attributes.get(name) or "").strip()
        if not value or value.lower() == "ostalo":  # "other": says nothing
            continue
        if key in _FACT_KEYS and a_template and key != AD_CREATED_KEY:
            continue
        if key in ("SSD kapacitet", "HDD kapacitet"):
            if not value.isdigit() or int(value) == 0:
                continue
            value = f"{value} gb"
        elif key == "Display":
            if not _NUMBER_RE.fullmatch(value):
                continue
            value = f'{value.replace(",", ".")}"'
        out[key] = value
    return out


def _without_placeholders(params: dict[str, str]) -> dict[str, str]:
    """``params`` without the characteristics that say nothing about the laptop.

    Drops a drive of a size no laptop has (100 GB, which many shop ads carry,
    2470 GB) or under 32 GB, an HDD no larger than the SSD (the same drive
    given twice), and a screen size given as a range.
    """
    out = dict(params)
    sizes: dict[str, float] = {}
    for key in (_SSD_KEY, _HDD_KEY):
        number = _NUMBER_RE.match(str(out.get(key) or "").strip())
        if number is None:
            continue
        gb = float(number.group().replace(",", "."))
        if gb < _MIN_DRIVE_GB or not sn.drive_sold(gb):
            del out[key]
        else:
            sizes[key] = gb
    if _HDD_KEY in sizes and _SSD_KEY in sizes and sizes[_HDD_KEY] <= sizes[_SSD_KEY]:
        del out[_HDD_KEY]
    if _SCREEN_RANGE_RE.match(str(out.get(_DISPLAY_KEY) or "")):
        del out[_DISPLAY_KEY]
    return out


def _page_facts(params: dict[str, str]) -> dict[str, Any]:
    """The characteristics that stand on their own, as :class:`ParsedSpecs`
    fields; a figure no laptop has is left out."""

    def number(key: str, low: float, high: float) -> float | None:
        m = _NUMBER_RE.search(str(params.get(key) or ""))
        value = float(m.group().replace(",", ".")) if m else None
        return value if value is not None and low <= value <= high else None

    lasts = re.search(r"(?:(\d{1,2})\s*h)?\s*(?:(\d{1,2})\s*min)?$", str(params.get("Baterija (trajanje)") or "").strip())
    hours = int(lasts.group(1) or 0) + int(lasts.group(2) or 0) / 60 if lasts else 0.0
    year, months = number("Godina proizvodnje", 2005, 2100), number("Garancija (mjeseci)", 1, 60)
    if "godin" in str(params.get("Garancija (mjeseci)") or ""):  # "5+ godina"
        months = months and months * 12
    return {
        "year": int(year) if year else None,
        "battery_hours": round(hours, 1) if 0 < hours <= 30 else None,
        "warranty_months": int(months) if months else None,
        "weight_kg": number("Masa (kg)", 0.7, 6),
    }


def _with_brand(model: str | None, brand: str | None) -> str | None:
    """'Core 7' + 'Intel' -> 'Intel Core 7'; a model that names its brand stays."""
    if not model:
        return None
    if brand and brand.lower() not in ("ostalo", "nema") and brand.lower() not in model.lower():
        return f"{brand} {model}"
    return model


def _pick_cpu(texts: list[str | None], fallback: str) -> sn.CpuNorm:
    """The first CPU with a model number, in the order the sources are trusted;
    else the first one named at all, with the number or the generation the ad
    gives elsewhere."""
    found = [sn.normalize_cpu(t) for t in texts if t]
    for cpu in found:
        if cpu.canonical and cpu.model:
            return cpu
    named = next((cpu for cpu in found if cpu.canonical), None)
    if named is not None and named.generation is None:
        named = next((cpu for cpu in found if cpu.generation and cpu.family == named.family), named)
    return sn.cpu_by_number(fallback, named) or named or sn.normalize_cpu(fallback)


def _pick_gpu(named_by: list[str | None], description: str | None, fallback: str) -> sn.GpuNorm:
    """A dedicated GPU named by the title or the characteristics, else any GPU
    they name, else one the description names.

    A card the description names counts even when the ad ticks only
    "Integrisana" (integrated): in December 2026, all 5 such ads had the card.
    """
    found = [sn.normalize_gpu(t) for t in named_by if t]
    named = [g for g in found if g.canonical and g.canonical not in sn.GENERIC_IGPU_NAMES]
    for gpu in named:
        if gpu.is_dedicated:
            return gpu
    if named:
        return named[0]
    if description:
        gpu = sn.normalize_gpu(description)
        if gpu.canonical and gpu.canonical not in sn.GENERIC_IGPU_NAMES:
            return gpu
    return sn.normalize_gpu(fallback)


def _settle(said: list[Any], same: Callable[[Any, Any], bool]) -> tuple[Any, Any]:
    """What an ad says of a part, from its readings in the order they are
    trusted (None where a source says nothing): the first that another one
    confirms, else the first. Then the reading it leaves open, if any."""
    said = [x for x in said if x is not None]
    for i, x in enumerate(said):
        if any(same(x, y) for j, y in enumerate(said) if j != i):
            return x, None
    return (said + [None, None])[0], (said + [None, None])[1]


def _settle_ram(title: str, stated: str | None, description: str | None) -> tuple[int | None, int | None]:
    """The memory: the title first, then the characteristic, then the description."""
    in_title = sn.normalize_ram(sn.without_card_memory(title))
    ticked = sn.normalize_ram(f"{_RAM_KEY}: {stated}") if stated else None
    described = sn.normalize_ram(description)
    if in_title is None and ticked is None and described is None:
        in_title = sn.normalize_ram(title)  # "RTX 4060 8GB" is all it says
    if ticked == _PLACEHOLDER_RAM_GB and not (in_title is None and described is None):
        gb, other = _settle([in_title, described, ticked], int.__eq__)
        return gb, None if other == ticked else other
    return _settle([in_title, ticked, described], int.__eq__)


def _settle_storage(title: str, params: dict[str, str], description: str | None) -> tuple[int | None, int | None]:
    """The drive, in the same order. Of two sources that agree, the larger
    figure counts, as "1000 GB" and "1 TB" are one drive."""
    characteristics = " | ".join(
        f"{key.split()[0]}: {params[key]}" for key in (_SSD_KEY, _HDD_KEY) if params.get(key)
    )
    ssd = sn.normalize_storage(characteristics).capacity_gb if params.get(_SSD_KEY) else None
    said: list[tuple[int, list[int]] | None] = []  # the drive that counts, and all of them
    for text in (title, characteristics, description):
        drives = [(gb, role) for gb, role in sn.drives(text) if sn.drive_sold(gb)]
        gb = sn.normalize_storage(text).capacity_gb
        if gb is None or not drives:
            said.append(None)
            continue
        # "16/256/1tb" with an SSD of 256: the terabyte is the hard drive.
        if ssd and not sn.same_drive(gb, ssd) and any(sn.same_drive(size, ssd) for size, _ in drives) and not any(
            role == "ssd" and size > ssd for size, role in drives
        ):
            gb = ssd
        said.append((gb, [size for size, _ in drives]))
    chosen, other = _settle(said, lambda a, b: any(sn.same_drive(a[0], x) for x in b[1])
                            or any(sn.same_drive(b[0], x) for x in a[1]))
    if chosen is None:
        return None, None
    gb = max(x[0] for x in said if x is not None and sn.same_drive(chosen[0], x[0]))
    return gb, other[0] if other else None


def _settle_screen(title: str, stated: str | None, description: str | None) -> float | None:
    """The screen size. The characteristic comes last: in December 2026 it was
    a placeholder (12, 10.1, 19) or rounded wherever it differed."""
    readings = [sn.normalize_screen_inches(x) for x in (title, description, stated)]
    size = _settle(readings, lambda a, b: abs(a - b) <= _SAME_SCREEN)[0]
    if size in (13, 15, 17):  # a name for 13.3, 13.6, 15.3, 15.6, 17.3 …
        return next((x for x in readings if x and x != size and abs(x - size) <= _SAME_SCREEN), size)
    return size


def _gaming_card(title: str, text: str, gpu: sn.GpuNorm, cpu: sn.CpuNorm) -> tuple[sn.GpuNorm, str | None]:
    """``gpu``, or the card of a gaming laptop whose ad names none, and where
    that was read from when the ad does not say it.

    A gaming line's card that nothing tells stays unknown, whatever the ad
    ticks: in December 2026, shops ticked "Integrisana" for 90 of them.
    """
    if gpu.canonical and gpu.is_dedicated:
        return gpu, None
    gaming = sn.is_gaming_line(title) and "Ryzen AI Max" not in (cpu.canonical or "")
    if gaming and (card := sn.card_by_number(title)) is not None:
        return dataclasses.replace(card, vram_gb=gpu.vram_gb), None
    if (coded := sn.card_by_model_code(text)) is not None:
        card, code = coded
        return dataclasses.replace(card, vram_gb=gpu.vram_gb), f"its model code {code}"
    if gaming:
        return sn.GpuNorm(None, True, True, None, gpu.vram_gb), None
    return gpu, None


def _is_its_own_radeon(gpu: sn.GpuNorm, cpu: sn.CpuNorm, text: str) -> bool:
    """Whether the "dedicated" card an ad ticks but does not name is the
    graphics built into its low-power AMD chip.

    In December 2026 that was so for all 9 such ads, EliteBooks and IdeaPads:
    with a real card, the ad names it or the laptop is of a gaming line.
    """
    return bool(
        gpu.is_dedicated and not gpu.canonical
        and (cpu.canonical or "").startswith("AMD") and cpu.model and not re.search(r"H[SX]?$", cpu.model)
        and not sn.is_gaming_line(text) and not re.search(r"nvidia|geforce|\b[rg]tx", text, re.IGNORECASE)
        and sn.integrated_gpu(cpu)
    )


def own_graphics(cpu: sn.CpuNorm, said: str | None) -> sn.GpuNorm | None:
    """The graphics built into ``cpu``, whatever the ad calls them (``said``).

    None when its model does not tell, and for a "Radeon" beside an Intel CPU:
    that may be a card, badly named.
    """
    built_in = sn.integrated_gpu(cpu)
    if built_in is None or (_gpu_brand(said), _gpu_brand(built_in.canonical)) == ("AMD", "Intel"):
        return None
    return built_in


def parse_specs(title: str, description: str | None, params: dict[str, str]) -> ParsedSpecs:
    """Hardware specs read from an ad's title, description and characteristics.

    The CPU and GPU come from the most specific source, trusted in this order:
    the title, the characteristic naming the part, the description, the other
    characteristics. The memory, storage and screen size are read from each on
    its own, and two that agree outvote the third. Everything else is read
    from all of them together. Placeholder characteristics are left out first.
    """
    params = _without_placeholders(params)
    param_text = " | ".join(
        f"{k}: {v}" for k, v in params.items() if k != _VRAM_KEY and k not in _FACT_KEYS
    )
    text = " | ".join(x for x in (title, param_text, description) if x)
    cpu_named = _with_brand(params.get(_CPU_MODEL_KEY), params.get(_CPU_BRAND_KEY))
    gpu_named = _with_brand(params.get(_GPU_MODEL_KEY), params.get(_GPU_VENDOR_KEY))
    cpu = _pick_cpu([title, cpu_named, description, param_text], text)
    gpu = _pick_gpu(
        [title, gpu_named],
        description,
        " | ".join(x for x in (title, param_text) if x),
    )
    if _is_its_own_radeon(gpu, cpu, text):
        gpu = sn.GpuNorm(None, False, None)
    gpu, gpu_source = _gaming_card(title, f"{title} {description or ''}", gpu, cpu)
    if gpu.is_dedicated and gpu.vram_gb is None:
        vram = _NUMBER_RE.match(str(params.get(_VRAM_KEY) or ""))
        if vram and 1 <= float(vram.group().replace(",", ".")) <= 48:
            gpu = dataclasses.replace(gpu, vram_gb=int(float(vram.group().replace(",", "."))))
    gpu_type = _GPU_TYPES[gpu.is_dedicated]
    gpu_said = None if gpu_source else gpu.canonical
    from_cpu = False
    built_in = own_graphics(cpu, gpu_said) if gpu.is_dedicated is not True else None
    if built_in is not None and built_in.canonical != gpu_said:
        gpu, gpu_type, from_cpu = built_in, "integrated", True
    ram_type = sn.normalize_ram_type(text)
    stor = sn.normalize_storage(text)
    ram_gb, other_ram = _settle_ram(title, params.get(_RAM_KEY), description)
    storage_gb, other_drive = _settle_storage(title, params, description)
    if storage_gb is None and stor.capacity_gb and sn.drive_sold(stor.capacity_gb):
        storage_gb = stor.capacity_gb
    screen = sn.normalize_screen(text)
    ticked = params.get("Rezolucija")
    if ticked and ticked not in _PLACEHOLDER_RESOLUTIONS and (theirs := sn.normalize_screen(ticked)):
        screen = screen.merged_over(theirs) if screen else theirs
    also_said = {part: f"{gb} GB" for part, gb in (("ram", other_ram), ("storage", other_drive)) if gb}
    return ParsedSpecs(
        cpu=CpuSpecs(
            raw=cpu.canonical,
            normalized_name=cpu.canonical,
            brand=_cpu_brand(cpu.canonical),
            family=cpu.family,
            generation=cpu.generation,
            model=cpu.model,
        ),
        gpu=GpuSpecs(
            raw=gpu_said,
            normalized_name=gpu.canonical,
            brand=_gpu_brand(gpu.canonical),
            gpu_type=gpu_type,
            vram_gb=gpu.vram_gb,
            is_dedicated=gpu.is_dedicated,
            from_cpu=from_cpu,
            inferred_from=gpu_source,
        ),
        ram_gb=ram_gb if ram_gb is not None else sn.normalize_ram(text),
        ram_type=ram_type.type,
        ram_speed_mts=ram_type.speed_mts,
        ram_channels=memory_power.memory_channels(f"{title} | {description or ''}", ram_type.type),
        card_watts=memory_power.card_watts(f"{title} | {description or ''}") if gpu.is_dedicated else None,
        storage_gb=storage_gb,
        storage_type=_storage_type(stor.type),
        screen_size_inches=_settle_screen(title, params.get(_DISPLAY_KEY), description),
        screen=screen,
        battery_wh=sn.normalize_battery_wh(text),
        battery_health=sn.normalize_battery(text),
        operating_system=sn.normalize_os(text),
        **_page_facts(params),
        faults=faults.find_faults(title, description),
        also_said=also_said,
    )


def _is_accessory(title: str, specs: ParsedSpecs) -> bool:
    return bool(_ACCESSORY_RE.search(title)) and not (
        specs.cpu.normalized_name and specs.ram_gb
    )


def _looks_like_laptop(text: str) -> bool:
    return bool(
        sn.normalize_cpu(text).canonical
        or sn.normalize_gpu(text).canonical
        or re.search(r"\b(laptop|notebook|ultrabook|macbook|thinkpad|"
                     r"elitebook|latitude|vostro|inspiron|aspire|zenbook)\b",
                     text, re.IGNORECASE)
    )


def _cpu_brand(canonical: str | None) -> str | None:
    if not canonical:
        return None
    c = canonical.lower()
    if "intel" in c or c.startswith("core ") or "xeon" in c or "pentium" in c:
        return "Intel"
    if "amd" in c or c.startswith("ryzen") or c.startswith("athlon"):
        return "AMD"
    if "apple" in c or c.startswith(("m1", "m2", "m3", "m4")):
        return "Apple"
    return None


#: ``is_dedicated`` → the domain model's ``gpu_type``.
_GPU_TYPES = {True: "dedicated", False: "integrated", None: "unknown"}


def _gpu_brand(canonical: str | None) -> str | None:
    vendor = (canonical or "").split(" ", 1)[0]
    return vendor if vendor in ("NVIDIA", "AMD", "Intel", "Apple", "Qualcomm") else None


def _storage_type(raw_type: str | None) -> str | None:
    if not raw_type:
        return None
    t = raw_type.upper()
    if t == "SSD":
        return "SSD"
    if t == "HDD":
        return "HDD"
    if t in ("HYBRID", "SSHD"):
        return "hybrid"
    return "unknown"


def cpu_brand(canonical: str | None) -> str | None:
    """'Intel', 'AMD' or 'Apple' for a normalized CPU name."""
    return _cpu_brand(canonical)


def gpu_brand(canonical: str | None) -> str | None:
    """'NVIDIA', 'AMD', 'Intel', 'Apple' or 'Qualcomm' for a normalized GPU name."""
    return _gpu_brand(canonical)


def spec_confidence(specs: ParsedSpecs, price: float | None, suspicious: bool = False) -> float:
    """How completely ``specs`` describe the laptop, 0..1 (see ``_confidence``)."""
    return _confidence(specs, price, suspicious)


def _confidence(specs: ParsedSpecs, price: float | None, suspicious: bool) -> float:
    """0..1 completeness score; high ≈ CPU/GPU + RAM/storage parsed."""
    has_proc = bool(specs.cpu.normalized_name or specs.gpu.normalized_name)
    has_mem = specs.ram_gb is not None and specs.storage_gb is not None
    if has_proc and has_mem:
        conf = 0.9
    elif has_proc or has_mem:
        conf = 0.6
    else:
        conf = 0.3
    if price is None:
        conf -= 0.15
    if suspicious:
        conf -= 0.15
    conf -= _UNSETTLED_COST * len(specs.also_said)
    return round(max(0.0, min(conf, 1.0)), 2)


# --------------------------------------------------------------------------- #
# Public convenience function (module-level API)
# --------------------------------------------------------------------------- #


def parse_raw_listings(
    raw_listings: list[Any],
    source_config: SourceConfig | str | None = None,
    app_config: AppConfig | None = None,
) -> ParseResult:
    """Convert adapter raw listings into domain Listings.

    ``app_config`` defaults to the repo config.json when omitted. Accepts
    :class:`src.sources.base.RawListing` records and plain dicts.
    """
    if app_config is None:
        app_config = load_config(DEFAULT_CONFIG_PATH)
    return ListingParser(app_config).parse(raw_listings, source_config)
