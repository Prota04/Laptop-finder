"""GET /deals, /deals/compare and /deals/{source}/{listing_id} (PRD §14 deal views)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.config import LocationConfig
from src.models.domain import AD_CREATED_KEY
from src.services.alert_threshold import alert_scores
from src.services.profile_builder import BUDGET_RANGE
from src.services.scoring_engine import size_class
from src.utils.i18n import _
from src.web.catalog import AGES, CatalogQuery, build_catalog
from src.web.deal_queries import fetch_profile_names, humanize_age, parse_specs, shown_condition, storage_size
from src.web.presenters import (
    check_running,
    full_trust,
    minimum_score,
    hardware_score,
    location_text,
    price_chart,
    query_url,
    score_notes,
    without_value,
)
from src.web.routes.pipeline import app_scheduler
from src.web.routes.profile_picker import CHANGES
from src.web.routes.settings_editor import (
    _extract_form_data,
    location_form as location_picker_form,
    save_location,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_SORT_KEYS = {"score", "price", "age", "cpu_score", "gpu_score", "performance", "ram", "confidence"}
#: The direction a column sorts in when its header is first clicked.
_FIRST_ORDER = {"price": "asc", "age": "asc"}
#: How many listings the compare view puts side by side.
MAX_COMPARE = 4


def _sort_links(params: list[tuple[str, str]], sort_by: str, order: str) -> dict[str, dict]:
    """For each sortable column: its link, and whether/how it is sorted now."""
    links = {}
    for key in _SORT_KEYS:
        if key == sort_by:
            next_order = "asc" if order == "desc" else "desc"
        else:
            next_order = _FIRST_ORDER.get(key, "desc")
        links[key] = {
            "url": query_url("/deals", params, sort_by=key, order=next_order),
            "active": key == sort_by,
            "order": order if key == sort_by else None,
        }
    return links


def _chips(q: CatalogQuery, params: list[tuple[str, str]], facets: dict) -> list[dict[str, str]]:
    """One removable chip per active filter."""
    chips: list[dict[str, str]] = []

    def add(label: str, *keys: str) -> None:
        chips.append({"label": label, "url": query_url("/deals", params, **{k: None for k in keys})})

    if q.confident_only:
        add(_("Confident only"), "confident")
    if q.text:
        add(f"“{q.text}”", "q")
    if q.profile_name:
        add(q.profile_name, "profile_name")
    if q.min_score is not None:
        add(_("Score ≥ {score}", score=f"{q.min_score:g}"), "min_score")
    if q.price_min is not None or q.price_max is not None:
        lo = f"{q.price_min:g}" if q.price_min is not None else "0"
        hi = f"{q.price_max:g}" if q.price_max is not None else "∞"
        add(f"{lo}–{hi} BAM", "price_min", "price_max")
    if q.storage_min is not None or q.storage_max is not None:
        lo = storage_size(q.storage_min) if q.storage_min is not None else "0 GB"
        hi = storage_size(q.storage_max) if q.storage_max is not None else "∞"
        add(_("Storage {low}–{high}", low=lo, high=hi), "storage_min", "storage_max")
    for facet in ("ram", "graphics", "condition"):
        for opt in facets[facet]:
            if opt["checked"]:
                chips.append({"label": _(opt["label"]), "url": without_value("/deals", params, facet, opt["value"])})
    if q.max_age_days:
        add(_(dict(AGES)[str(q.max_age_days)]), "age")
    return chips


#: Query keys that are messages, not filters: links and forms leave them out.
_MESSAGES = ("flash", "error")


@router.get("/deals")
async def deals_page(
    request: Request,
    sort_by: str = Query("score"),
    order: str = Query("desc"),
    limit: int = Query(100, ge=1, le=500),
):
    query = [(k, v) for k, v in request.query_params.multi_items() if k not in _MESSAGES]
    return _deals_response(request, query, sort_by=sort_by, order=order, limit=limit)


def _deals_response(
    request: Request,
    query: list[tuple[str, str]],
    *,
    sort_by: str,
    order: str,
    limit: int,
    location_form: Any | None = None,
    location_errors: list[str] | None = None,
    status_code: int = 200,
):
    """The deals page for ``query``; ``location_form`` refills the location picker."""
    storage = request.app.state.storage
    config = request.app.state.config
    if sort_by not in _SORT_KEYS:
        sort_by = "score"
    order = order.lower() if order.lower() in ("asc", "desc") else "desc"
    params = [(k, v) for k, v in query if k != "limit"]

    q = CatalogQuery.from_params(params, sort_by=sort_by, order=order, limit=limit)
    trust = full_trust(config)
    catalog = build_catalog(storage, q, full_trust=trust)
    saved = getattr(config, "location", None) or LocationConfig()
    return request.app.state.templates.TemplateResponse(
        request,
        "deals.html",
        {
            **catalog,
            "q": q,
            "query": query,
            "profiles": fetch_profile_names(storage),
            "ages": AGES,
            "sort": _sort_links(params, sort_by, order),
            "sort_by": sort_by,
            "order": order,
            "chips": _chips(q, params, catalog["facets"]),
            "more_url": query_url("/deals", params, limit=min(limit + 100, 500)) if catalog["total"] > limit and limit < 500 else None,
            "full_trust": trust,
            "alert_scores": alert_scores(config, storage),
            "minimum_score": minimum_score(config),
            "format_price": request.app.state.format_price,
            "location": location_picker_form(location_form or {}, config),
            "location_errors": location_errors or [],
            "location_text": location_text(saved),
            "back": urlencode(query),
        },
        status_code=status_code,
    )


def _limit(value: str | None) -> int:
    try:
        return max(1, min(int(value or 100), 500))
    except ValueError:
        return 100


@router.post("/deals/location")
async def save_deals_location(request: Request):
    """Save the location from the deals sidebar, score the stored ads again
    for it, and go back to the same filters."""
    form = await _extract_form_data(request)
    query = [
        (k, v) for k, v in parse_qsl(str(form.get("back") or ""), keep_blank_values=True)
        if k not in _MESSAGES
    ]
    before = getattr(request.app.state.config, "location", None)
    errors = save_location(request, form)
    if errors:
        values = dict(query)
        return _deals_response(
            request, query,
            sort_by=values.get("sort_by", "score"), order=values.get("order", "desc"),
            limit=_limit(values.get("limit")),
            location_form=form,
            location_errors=errors, status_code=422,
        )

    after = request.app.state.config.location
    where = location_text(after) or _("All of Bosnia and Herzegovina")
    if after == before:
        message = ("flash", _("Location unchanged: {place}.", place=where))
    else:
        message = await _rescore(request, where)
    return RedirectResponse(f"/deals?{urlencode([*query, message])}", status_code=303)


async def _rescore(request: Request, where: str) -> tuple[str, str]:
    """Score the stored ads again for the new location: at once, or once the
    check in progress ends. The message to show, as (kind, text)."""
    scheduler = app_scheduler(request)
    rescore = getattr(scheduler, "rescore", None)
    if not callable(rescore):
        return ("flash", _("Location saved: {place}. The next check scores the deals for it.", place=where))
    if check_running(scheduler):
        # Kept on the app so the task is not garbage-collected while it waits.
        request.app.state.rescore_task = asyncio.create_task(rescore())
        return ("flash", _("Location saved: {place}. A check is running; "
                           "the deals are scored for the new location when it ends.", place=where))
    result = await rescore()
    if result.errors:
        logger.warning("re-scoring after a location change: %s", "; ".join(result.errors))
        return ("error", _("Location saved: {place}, but the deals could not be scored "
                           "again; the next check does it.", place=where))
    return ("flash", _("Location saved: {place}. The deals were scored again for it.", place=where))


def _current_scores(storage: Any, source: str, listing_id: str) -> list[dict]:
    """Latest score row per profile for a listing, best first."""
    try:
        conn = storage._require_conn()  # noqa: SLF001 — read-only reuse
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT s.* FROM scores s
               JOIN (SELECT profile_name, MAX(id) AS max_id FROM scores
                     WHERE source = ? AND listing_id = ? AND is_current = 1
                     GROUP BY profile_name) m
                 ON m.max_id = s.id
               ORDER BY s.final_score DESC""",
            (source, listing_id),
        ).fetchall()
    except Exception:
        return []
    scores = [dict(r) for r in rows]
    for s in scores:
        try:
            s["components"] = json.loads(s.get("components_json") or "[]")
        except ValueError:
            s["components"] = []
        s["notes"] = score_notes(s.get("explanation"), s.get("confidence"))
    return scores


def _attribute(listing: dict, name: str) -> Any:
    try:
        return (json.loads(listing.get("listing_json") or "{}").get("raw_attributes") or {}).get(name)
    except (ValueError, TypeError, AttributeError):
        return None


def _promoted(listing: dict) -> int:
    """OLX's paid placement of the ad: 0 none, 1 in the category, 2 also on the home page."""
    try:
        return int(_attribute(listing, "sponsored_level") or 0)
    except (ValueError, TypeError):
        return 0


def _copies(storage: Any, listing: dict) -> list[dict]:
    """The other active ads with the same title, price and place (the same ad
    posted again), newest first."""
    if not listing.get("fingerprint"):
        return []
    try:
        conn = storage._require_conn()  # noqa: SLF001 — read-only reuse
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT source, listing_id, posted_at, first_seen_at FROM listings
               WHERE fingerprint = ? AND is_active = 1 AND NOT (source = ? AND listing_id = ?)
               ORDER BY COALESCE(posted_at, first_seen_at) DESC""",
            (listing["fingerprint"], listing["source"], listing["listing_id"]),
        ).fetchall()
    except Exception:
        return []
    return [dict(r) for r in rows]


def _price_history(storage: Any, source: str, listing_id: str) -> list[dict]:
    try:
        return [
            {"price_bam": p.price_bam, "observed_at": p.observed_at.isoformat(timespec="seconds")}
            for p in storage.get_price_history(listing_id, source=source)
        ]
    except Exception:
        return []


def _not_found(request: Request, detail: str) -> HTMLResponse:
    return HTMLResponse(
        request.app.state.templates.get_template("404.html").render(request=request, detail=detail),
        status_code=404,
    )


def _compare_row(label: str, cells: list[str], values: list | None = None, *, lower_is_better: bool = False) -> dict:
    """One matrix row; ``best`` holds the columns with the best known value."""
    best: set[int] = set()
    known = [v for v in (values or []) if v is not None]
    if len(known) > 1 and max(known) != min(known):
        target = min(known) if lower_is_better else max(known)
        best = {i for i, v in enumerate(values or []) if v == target}
    return {"label": _(label), "cells": cells, "best": best, "same": len(set(cells)) == 1}


def _compare_rows(items: list[dict], format_price: Any, hardware_score: Any) -> list[dict]:
    def name_and_score(part: dict, score: float | None, source: str | None) -> str:
        assumed = "≈ " if part.get("inferred_from") and not part.get("inferred_exact") else ""
        return f"{assumed}{part.get('normalized_name') or part.get('raw') or '—'} · {hardware_score(score, source)}"

    def storage(specs: dict) -> str:
        if not specs.get("storage_gb"):
            return "—"
        kind = specs.get("storage_type")
        return f"{storage_size(specs['storage_gb'])} {kind if kind not in (None, 'unknown') else ''}".strip()

    L = [it["listing"] for it in items]
    S = [it["specs"] for it in items]
    sc = [it["score"] for it in items]
    src = [s.get("hardware_data_source") for s in sc]
    return [
        _compare_row("Price", [format_price(x.get("price_bam"), x.get("currency") or "BAM") for x in L],
                     [x.get("price_bam") for x in L], lower_is_better=True),
        _compare_row("Score", [f"{s['final_score']:.1f}" if s.get("final_score") is not None else "—" for s in sc],
                     [s.get("final_score") for s in sc]),
        _compare_row("CPU", [name_and_score(it["cpu"], s.get("cpu_score"), d) for it, s, d in zip(items, sc, src)],
                     [s.get("cpu_score") for s in sc]),
        _compare_row("Graphics", [name_and_score(it["gpu"], s.get("gpu_score"), d) for it, s, d in zip(items, sc, src)],
                     [s.get("gpu_score") for s in sc]),
        _compare_row("Memory", [f"{x['ram_gb']} GB {x.get('ram_type') or ''}".strip() if x.get("ram_gb") else "—" for x in S],
                     [x.get("ram_gb") for x in S]),
        _compare_row("Storage", [storage(x) for x in S], [x.get("storage_gb") for x in S]),
        _compare_row("Screen", [f"{x['screen_size_inches']:g}″" if x.get("screen_size_inches") else "—" for x in S]),
        _compare_row("Condition", [_(shown_condition(it["listing"].get("condition"), it["specs"]).capitalize()) for it in items]),
        _compare_row("Location", [x.get("location") or "—" for x in L]),
        _compare_row("Listed", [_("{age} ago", age=it["age"]) if it["age"] else "—" for it in items]),
        _compare_row("Confidence", [f"{(x.get('confidence') or 0) * 100:.0f}%" for x in L],
                     [x.get("confidence") for x in L]),
    ]


@router.get("/deals/compare")
async def compare_page(request: Request, ids: list[str] = Query(default=[], alias="id")):
    """Up to four listings side by side, the best value in each row marked."""
    storage = request.app.state.storage
    items: list[dict] = []
    for ref in dict.fromkeys(ids):  # keep order, drop repeats
        source, _, listing_id = ref.partition("/")
        listing = storage.get_listing(listing_id, source=source) if listing_id else None
        if listing is None:
            continue
        specs = parse_specs(listing.get("parsed_specs_json"))
        scores = _current_scores(storage, source, listing_id)
        items.append({
            "ref": ref, "listing": listing, "specs": specs,
            "cpu": specs.get("cpu") or {}, "gpu": specs.get("gpu") or {},
            "score": scores[0] if scores else {},
            "age": humanize_age(listing.get("posted_at") or listing.get("first_seen_at")),
        })
        if len(items) == MAX_COMPARE:
            break
    return request.app.state.templates.TemplateResponse(
        request,
        "deal_compare.html",
        {
            "items": items,
            "rows": _compare_rows(items, request.app.state.format_price, hardware_score),
            "max_compare": MAX_COMPARE,
            "asked": len(ids),
            "format_price": request.app.state.format_price,
        },
    )


def _like_this(listing: dict, specs: dict) -> list[tuple[str, str]]:
    """Links to "Help me choose" with answers that ask for laptops like this ad's."""
    price = listing.get("price_bam")
    if price is None or price < BUDGET_RANGE[0]:
        return []
    url = f"/profiles/choose/like/{quote(listing['source'])}/{quote(str(listing['listing_id']))}"
    changes = ["cheaper", "faster", "smaller", "screen"]
    if price <= BUDGET_RANGE[0]:
        changes.remove("cheaper")
    if not (specs.get("cpu") or {}).get("normalized_name"):
        changes.remove("faster")
    if size_class(specs.get("screen_size_inches")) not in ("medium", "large"):
        changes.remove("smaller")
    return [(_("as good or better"), url)] + [(_(CHANGES[key]), f"{url}?but={key}") for key in changes]


@router.get("/deals/{source}/{listing_id}")
async def deal_detail_page(request: Request, source: str, listing_id: str):
    storage = request.app.state.storage
    config = request.app.state.config
    listing = storage.get_listing(listing_id, source=source)
    if listing is None:
        return _not_found(request, _("Listing {ad} not found.", ad=f"{source}/{listing_id}"))

    specs = parse_specs(listing.get("parsed_specs_json"))
    price_history = _price_history(storage, source, listing_id)
    highest = max((p["price_bam"] for p in price_history if p["price_bam"] is not None), default=None)
    price = listing.get("price_bam")

    return request.app.state.templates.TemplateResponse(
        request,
        "deal_detail.html",
        {
            "listing": listing,
            "specs": specs,
            "cpu": specs.get("cpu") or {},
            "gpu": specs.get("gpu") or {},
            "maker": specs.get("catalog") or {},
            "scores": _current_scores(storage, source, listing_id),
            "copies": _copies(storage, listing),
            "promoted": _promoted(listing),
            "for_sale_since": _attribute(listing, AD_CREATED_KEY),
            "condition": shown_condition(listing.get("condition"), specs),
            "faults": list(dict.fromkeys(w for k, w in (specs.get("faults") or {}).items() if k != "lot")),
            "price_history": price_history,
            "chart": price_chart(price_history),
            "like_this": _like_this(listing, specs),
            "price_drop": (highest - price) if highest and price is not None and price < highest else None,
            "highest_price": highest,
            "age_display": humanize_age(listing.get("posted_at") or listing.get("first_seen_at")),
            "full_trust": full_trust(config),
            "alert_scores": alert_scores(config, storage),
            "minimum_score": minimum_score(config),
            "format_price": request.app.state.format_price,
        },
    )
