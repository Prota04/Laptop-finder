"""Listing Parser (PRD §21.3, Module 6).

Converts raw records produced by source adapters (:class:`RawListing` from
``src.sources.base``, or the pydantic domain :class:`RawListing`) into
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
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from src.config import (
    DEFAULT_CONFIG_PATH,
    AppConfig,
    ExchangeRatesConfig,
    SourceConfig,
    load_config,
)
from src.models.domain import (
    CpuSpecs,
    GpuSpecs,
    Listing,
    ParsedSpecs,
)
from src.models.domain import RawListing as RawListingDomain
from src.services import spec_normalizer as sn
from src.sources.base import RawListing as AdapterRawListing

__all__ = [
    "ParseError",
    "ParseResult",
    "ListingParser",
    "parse_raw_listings",
]

#: Marketplace ids that ship domestically within Bosnia & Herzegovina.
#: For these, shipping/customs are zero and ships_to_target_country is True.
_LOCAL_BA_SOURCES = {"olx_ba", "ekupi_ba", "laptopi_ba"}

#: Text patterns marking an ad as accessory/parts rather than a whole laptop.
_ACCESSORY_RE = re.compile(
    r"\b(tastatura|keyboard|baterij|adapter|punja|ekran za|display za|"
    r"laptop delovi|rezervni dijelovi?|dijelovi|parts|hinge|šarka)\b",
    re.IGNORECASE,
)

#: Non-laptop noise titles ("SSD 512GB" sold standalone etc.).
_STANDALONE_COMPONENT_RE = re.compile(
    r"^\s*(ssd|hdd|m\.?2|ram|memorij|napun|power\s*bank)\b",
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
# Normalized view over the two possible RawListing shapes
# --------------------------------------------------------------------------- #


def _as_dict(raw: Any) -> dict[str, Any]:
    """Project either raw-listing shape onto one normalized field dict."""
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
    if isinstance(raw, RawListingDomain):
        return {
            "listing_id": raw.listing_id,
            "source": raw.marketplace,
            "url": raw.url,
            "title": raw.title,
            "price_text": raw.price_text,
            "currency_hint": raw.currency_hint,
            "location": raw.location,
            "posted_text": raw.posted_text,
            "description": raw.description,
            "structured_params": dict(raw.structured_params),
            "is_sponsored": raw.is_sponsored,
            "seller_name": raw.seller_name,
            "seller_type": raw.seller_type,
            "images_count": len(raw.images) or None,
            "fetched_at": raw.fetched_at,
            "fetch_context": dict(raw.fetch_context),
            "raw_payload": {"source_kind": raw.source, **dict(raw.fetch_context)},
        }
    if isinstance(raw, dict):  # tolerant path for manual imports / tests
        f = raw.get("fields") or {}
        merged = {**f, **{k: v for k, v in raw.items() if k != "fields"}}
        return {
            "listing_id": merged.get("listing_id"),
            "source": merged.get("source") or merged.get("marketplace") or "olx_ba",
            "url": merged.get("url"),
            "title": merged.get("title"),
            "price_text": merged.get("price_text") or merged.get("price"),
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
        result = ParseResult()
        seen_keys: set[tuple[str, str]] = set()

        for raw in raw_listings:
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
        is_accessory = bool(_ACCESSORY_RE.search(title))

        # ---- price --------------------------------------------------------- #
        pnorm = sn.normalize_price(data.get("price_text"))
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
        specs_text = " | ".join(x for x in (title, description, *params.values()) if x)
        cpu = sn.normalize_cpu(specs_text)
        gpu = sn.normalize_gpu(specs_text)
        ram = sn.normalize_ram(specs_text)
        stor = sn.normalize_storage(specs_text)
        screen = sn.normalize_screen_inches(specs_text)
        battery = sn.normalize_battery(specs_text)
        os_name = sn.normalize_os(specs_text)
        condition, _cond_dirty = sn.normalize_condition(title, description)

        parsed_specs = ParsedSpecs(
            cpu=CpuSpecs(
                raw=cpu.canonical,
                normalized_name=cpu.canonical,
                brand=_cpu_brand(cpu.canonical),
                family=cpu.family,
                generation=cpu.generation,
                model=None,
            ),
            gpu=GpuSpecs(
                raw=gpu.canonical,
                normalized_name=gpu.canonical,
                is_dedicated=gpu.is_dedicated,
                family=gpu.family,
            ),
            ram_gb=ram,
            storage_gb=stor.capacity_gb,
            storage_type=_storage_type(stor.type),
            screen_size_inches=screen,
            battery_health=battery,
            operating_system=os_name,
        )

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
        seller_type = data.get("seller_type") or "unknown"
        if seller_type not in ("private", "business", "unknown"):
            seller_type = "unknown"

        missing_fields = [
            name for name, val in (
                ("posted_at", posted_at),
                ("location", data.get("location")),
                ("images_count", images_count),
                ("price", price),
            )
            if val is None
        ]
        warnings: list[str] = []
        if pnorm.negotiable:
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
            location=data.get("location"),
            posted_at=posted_at,
            first_seen_at=fetched_at,
            last_seen_at=fetched_at,
            status="active",
            price=price,
            currency=currency,
            negotiable=pnorm.negotiable,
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
            raw_attributes=params,
            is_sponsored=bool(data.get("is_sponsored")),
            is_accessory_or_parts=is_accessory,
            confidence=confidence,
            missing_fields=missing_fields,
            parse_warnings=warnings,
            raw_payload=data.get("raw_payload") or {},
        )
        return listing, None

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
    both :class:`src.sources.base.RawListing` and pydantic domain
    :class:`src.models.domain.RawListing` records (and plain dicts).
    """
    if app_config is None:
        app_config = load_config(DEFAULT_CONFIG_PATH)
    return ListingParser(app_config).parse(raw_listings, source_config)
