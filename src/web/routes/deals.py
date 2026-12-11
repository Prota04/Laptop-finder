"""GET /deals and GET /deals/{source}/{listing_id} (PRD §14 deal views)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from src.web.deal_queries import fetch_deals, fetch_profile_names, parse_specs

router = APIRouter()

_SORT_KEYS = {"score", "price", "age", "cpu_score", "gpu_score"}


@router.get("/deals")
async def deals_page(
    request: Request,
    sort_by: str = Query("score"),
    order: str = Query("desc"),
    profile_name: str | None = Query(None),
    min_score: str = Query(""),
    limit: int = Query(100, ge=1, le=500),
):
    storage = request.app.state.storage
    if sort_by not in _SORT_KEYS:
        sort_by = "score"
    order = order.lower() if order.lower() in ("asc", "desc") else "desc"
    try:  # the filter form submits an empty field as ""
        minimum = float(min_score)
    except ValueError:
        minimum = None

    deals = fetch_deals(
        storage,
        sort_by=sort_by,
        order=order,
        profile_name=profile_name,
        min_score=minimum,
        limit=limit,
    )
    profiles = fetch_profile_names(storage)

    return request.app.state.templates.TemplateResponse(
        request,
        "deals.html",
        {
                        "deals": deals,
            "profiles": profiles,
            "sort_by": sort_by,
            "order": order,
            "profile_name": profile_name or "",
            "min_score": "" if minimum is None else min_score,
            "format_price": request.app.state.format_price,
        },
    )


@router.get("/deals/{source}/{listing_id}")
async def deal_detail_page(request: Request, source: str, listing_id: str):
    storage = request.app.state.storage
    listing = storage.get_listing(listing_id, source=source)
    if listing is None:
        return HTMLResponse(
            request.app.state.templates.get_template("404.html").render(
                request=request, detail=f"Listing {source}/{listing_id} not found."
            ),
            status_code=404,
        )

    specs = parse_specs(listing.get("parsed_specs_json"))
    cpu = specs.get("cpu") or {}
    gpu = specs.get("gpu") or {}

    # Latest score row per profile for this listing (read-only SQL on scores).
    scores: list[dict] = []
    try:
        conn = storage._require_conn()  # noqa: SLF001 — read-only reuse
        conn.row_factory = __import__("sqlite3").Row
        rows = conn.execute(
            """SELECT s.* FROM scores s
               JOIN (SELECT profile_name, MAX(id) AS max_id FROM scores
                     WHERE source = ? AND listing_id = ? AND is_current = 1
                     GROUP BY profile_name) m
                 ON m.max_id = s.id
               ORDER BY s.final_score DESC""",
            (source, listing_id),
        ).fetchall()
        scores = [dict(r) for r in rows]
    except Exception:
        scores = []

    price_history = []
    try:
        price_history = [
            {
                "price_bam": p.price_bam,
                "observed_at": p.observed_at.isoformat(timespec="seconds"),
            }
            for p in storage.get_price_history(listing_id, source=source)
        ]
    except Exception:
        price_history = []

    for s in scores:
        try:
            s["components"] = json.loads(s.get("components_json") or "[]")
        except ValueError:
            s["components"] = []

    from src.web.deal_queries import humanize_age

    return request.app.state.templates.TemplateResponse(
        request,
        "deal_detail.html",
        {
                        "listing": listing,
            "specs": specs,
            "cpu": cpu,
            "gpu": gpu,
            "scores": scores,
            "price_history": price_history,
            "age_display": humanize_age(
                listing.get("posted_at") or listing.get("first_seen_at")
            ),
            "format_price": request.app.state.format_price,
        },
    )
