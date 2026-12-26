"""GIS route handlers.

All routes in this module are registered under the ``/api/v1/gis`` prefix.
Route handlers are thin: they validate query parameters, call ``GISService``
via a shared synchronous session, cache the result in Redis, and return the
response.

Spec §13.5 — ``GET /gis/building/match``
----------------------------------------
Synchronous endpoint used by the frontend location step.
* Accepts ``lat``, ``lng``, ``accuracy_m`` and ``limit`` query parameters.
* Returns ``{ building_id, footprint_geojson, confidence, distance_m,
  candidates }`` — ``candidates`` lists the nearest buildings (three by
  default, up to five) so the client can let the reporter confirm which one
  they meant.
* Rate-limited per client IP, or per partner when an ``X-API-Key`` is sent.
* ``format=geojson`` returns the candidates as a GeoJSON FeatureCollection
  (one feature per building, ranked) for services that draw them on a map.
* Response is cached per ``(lat, lng, accuracy_m, limit)``, TTL 30 s.
"""

from __future__ import annotations

import gzip
import hmac
import json
import logging
from dataclasses import asdict
from typing import Any, List, Literal, Optional, Tuple, Union
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1.routes.auth import get_current_user
from app.core.client_ip import get_client_ip
from app.core.config import settings
from app.core.dependencies import get_db, get_redis, get_sync_db
from app.core.rate_limits import (
    RATE_GIS_MATCH_PARTNER_LIMIT,
    RATE_GIS_MATCH_PUBLIC_LIMIT,
    RATE_GIS_MATCH_WINDOW_SECONDS,
)
from app.services.auth_service import RateLimitedError, check_rate_limit
from app.services.geocoding_service import get_geocoding_provider
from app.services.gis_service import (
    MAX_CANDIDATES,
    MAX_CANDIDATES_LIMIT,
    BuildingMatch,
    GISService,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/gis", tags=["GIS"])

# ---------------------------------------------------------------------------
# Response model
# ---------------------------------------------------------------------------


class BuildingCandidateResponse(BaseModel):
    building_id: UUID
    external_id: str
    distance_m: float
    footprint_geojson: str
    # Probability this is the reporter's building, given the GPS accuracy.
    probability: float = 0.0


class BuildingMatchResponse(BaseModel):
    building_id: Optional[UUID]
    footprint_geojson: Optional[str]
    confidence: float
    distance_m: Optional[float]
    candidates: List[BuildingCandidateResponse] = []


# ---------------------------------------------------------------------------
# Cache key helper
# ---------------------------------------------------------------------------

_CACHE_TTL_S = 30


def _cache_key(lat: float, lng: float, accuracy_m: Optional[float], limit: int) -> str:
    # Accuracy changes the probabilities and the search radius, so it is part
    # of the key (rounded to whole metres; "-" when the client sent none).
    acc = "-" if accuracy_m is None else str(round(accuracy_m))
    return f"gis:match:{round(lat, 5)}:{round(lng, 5)}:{acc}:{limit}"


def _osm_ref(external_id: str) -> Tuple[Optional[str], Optional[int]]:
    """Split ``osm:way/123`` into ``("way", 123)``; other ids give Nones."""
    if not external_id.startswith("osm:"):
        return None, None
    osm_type, _, osm_id = external_id[len("osm:") :].partition("/")
    if osm_type not in ("node", "way", "relation") or not osm_id.isdigit():
        return None, None
    return osm_type, int(osm_id)


def _to_feature_collection(
    response: BuildingMatchResponse,
    lat: float,
    lng: float,
    accuracy_m: Optional[float],
) -> dict[str, Any]:
    """Render the candidates as a GeoJSON FeatureCollection, most likely first."""
    features = []
    for rank, cand in enumerate(response.candidates, start=1):
        osm_type, osm_id = _osm_ref(cand.external_id)
        features.append(
            {
                "type": "Feature",
                "id": cand.external_id,
                "geometry": json.loads(cand.footprint_geojson),
                "properties": {
                    "rank": rank,
                    "osm_type": osm_type,
                    "osm_id": osm_id,
                    "probability": round(cand.probability, 4),
                    "distance_m": round(cand.distance_m, 2),
                },
            }
        )
    return {
        "type": "FeatureCollection",
        "query": {"lat": lat, "lng": lng, "accuracy_m": accuracy_m},
        "features": features,
        "attribution": "© OpenStreetMap contributors",
    }


def _partner_for_key(api_key: str) -> Optional[str]:
    """Return the partner name for a configured API key, else ``None``."""
    for key, name in settings.partner_api_keys.items():
        if hmac.compare_digest(api_key.encode(), key.encode()):
            return name
    return None


async def _enforce_match_rate_limit(
    request: Request, redis: Redis, api_key: Optional[str]
) -> None:
    """Apply the partner or public rate limit; raise 401/429 on failure."""
    if api_key:
        partner = _partner_for_key(api_key)
        if partner is None:
            raise HTTPException(status_code=401, detail="Invalid API key.")
        bucket = f"gis_match:partner:{partner}"
        limit = RATE_GIS_MATCH_PARTNER_LIMIT
    else:
        client_ip = get_client_ip(request)
        bucket = f"gis_match:ip:{client_ip}"
        limit = RATE_GIS_MATCH_PUBLIC_LIMIT
    try:
        await check_rate_limit(
            redis,
            bucket=bucket,
            limit=limit,
            window_seconds=RATE_GIS_MATCH_WINDOW_SECONDS,
        )
    except RateLimitedError as exc:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again shortly.",
            headers={"Retry-After": str(RATE_GIS_MATCH_WINDOW_SECONDS)},
        ) from exc


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.get(
    "/building/match",
    response_model=BuildingMatchResponse,
    summary="Match GPS coordinates to a building footprint",
    description=(
        "Returns the best-matching building footprint for the supplied GPS "
        "coordinates, using point-in-polygon → nearest-neighbour matching "
        "against the loaded building footprints (Microsoft or OSM), plus the "
        "nearest candidate buildings with their match probability (``limit``, "
        "three by default, at most five). Partner services send their key in "
        "``X-API-Key`` for their own rate limit; other callers are limited "
        "per IP. ``format=geojson`` returns the candidates as a GeoJSON "
        "FeatureCollection (rank, osm_type, osm_id, probability, distance_m "
        "per building) for drawing them on a map. Results are cached for 30 "
        "seconds."
    ),
)
async def match_building(
    request: Request,
    lat: float = Query(..., ge=-90.0, le=90.0, description="WGS84 latitude."),
    lng: float = Query(..., ge=-180.0, le=180.0, description="WGS84 longitude."),
    accuracy_m: Optional[float] = Query(
        default=None,
        ge=0.0,
        description="Device-reported horizontal GPS accuracy in metres.",
    ),
    limit: int = Query(
        default=MAX_CANDIDATES,
        ge=1,
        le=MAX_CANDIDATES_LIMIT,
        description="How many candidate buildings to return (1-5).",
    ),
    response_format: Literal["default", "geojson"] = Query(
        default="default",
        alias="format",
        description="``geojson`` for a FeatureCollection of the candidates.",
    ),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_sync_db),
    redis: Redis = Depends(get_redis),
) -> Union[BuildingMatchResponse, JSONResponse]:
    """Return the nearest building footprint for the supplied GPS coordinates."""
    await _enforce_match_rate_limit(request, redis, x_api_key)
    response = await _match_cached(db, redis, lat, lng, accuracy_m, limit)
    if response_format == "geojson":
        return JSONResponse(
            content=_to_feature_collection(response, lat, lng, accuracy_m),
            media_type="application/geo+json",
        )
    return response


async def _match_cached(
    db: Session,
    redis: Redis,
    lat: float,
    lng: float,
    accuracy_m: Optional[float],
    limit: int,
) -> BuildingMatchResponse:
    """Run the match, served from the 30-second Redis cache when possible."""
    cache_key = _cache_key(lat, lng, accuracy_m, limit)

    # ── Cache check ──────────────────────────────────────────────────────────
    cached = await redis.get(cache_key)
    if cached:
        try:
            return BuildingMatchResponse(**json.loads(cached))
        except Exception:
            pass  # Corrupt cache entry — fall through to live query.

    # ── Live GIS query ───────────────────────────────────────────────────────
    gis = GISService(db)
    match: BuildingMatch = gis.match_building(
        lat=lat,
        lng=lng,
        accuracy_m=accuracy_m,
        geocoding_provider=get_geocoding_provider(),
        with_candidates=True,
        max_candidates=limit,
    )

    candidates = [BuildingCandidateResponse(**asdict(c)) for c in match.candidates]
    response = BuildingMatchResponse(
        building_id=match.building_id,
        footprint_geojson=match.footprint_geojson,
        confidence=match.confidence,
        distance_m=match.distance_m,
        candidates=candidates,
    )

    # ── Cache result ─────────────────────────────────────────────────────────
    await redis.set(
        cache_key,
        json.dumps(
            {
                "building_id": str(match.building_id) if match.building_id else None,
                "footprint_geojson": match.footprint_geojson,
                "confidence": match.confidence,
                "distance_m": match.distance_m,
                "candidates": [c.model_dump(mode="json") for c in candidates],
            }
        ),
        ex=_CACHE_TTL_S,
    )

    return response


# ---------------------------------------------------------------------------
# GET /gis/health-facilities/nearby
# ---------------------------------------------------------------------------


class HealthFacilityResponse(BaseModel):
    name: Optional[str]
    facility_type: str
    lat: float
    lng: float
    distance_m: float
    phone: Optional[str] = None
    opening_hours: Optional[str] = None


class NearbyHealthFacilitiesResponse(BaseModel):
    items: List[HealthFacilityResponse]
    attribution: str = "© OpenStreetMap contributors"


@router.get(
    "/health-facilities/nearby",
    response_model=NearbyHealthFacilitiesResponse,
    summary="Nearest health facilities",
    description=(
        "Returns the hospitals, clinics and health centres nearest to a "
        "point (within 5 km, nearest first), from OpenStreetMap data loaded "
        "with ``python -m app.cli.import_health_facilities``. Used on the "
        "report form when someone needs medical help. Public data, so no "
        "login is needed. Opening times may be missing or out of date."
    ),
)
async def nearby_health_facilities(
    lat: float = Query(..., ge=-90.0, le=90.0, description="WGS84 latitude."),
    lng: float = Query(..., ge=-180.0, le=180.0, description="WGS84 longitude."),
    limit: int = Query(default=3, ge=1, le=10),
    db: AsyncSession = Depends(get_db),
) -> NearbyHealthFacilitiesResponse:
    """Return the health facilities closest to (lat, lng)."""
    from app.services.health_facility_service import nearest_facilities

    found = await nearest_facilities(db, lat=lat, lng=lng, limit=limit)
    return NearbyHealthFacilitiesResponse(
        items=[HealthFacilityResponse(**asdict(f)) for f in found]
    )


# ---------------------------------------------------------------------------
# Offline downloads — saved on the phone so the form works without a network
# ---------------------------------------------------------------------------

# Largest box the buildings download accepts, in degrees (about 1.1 km).
_MAX_BBOX_DEG = 0.011


def _json_response(request: Request, payload: dict, max_age: int) -> Response:
    """JSON, gzipped when the client accepts it, cacheable for *max_age* s."""
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = {"Cache-Control": f"public, max-age={max_age}", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", "") and len(body) > 1024:
        body = gzip.compress(body, compresslevel=6)
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers)


@router.get(
    "/health-facilities/all",
    summary="Every health facility, for offline use",
    description=(
        "The full health facility list as compact rows "
        "``[name, facility_type, lat, lng, phone]``. The app saves it on the "
        "phone so the nearest clinics can be shown without a connection. "
        "No login needed."
    ),
)
async def all_health_facilities(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.services.health_facility_service import all_facilities

    rows = await all_facilities(db)
    return _json_response(
        request,
        {
            "fields": ["name", "facility_type", "lat", "lng", "phone"],
            "items": rows,
            "attribution": "© OpenStreetMap contributors",
        },
        max_age=86400,
    )


@router.get(
    "/buildings",
    summary="Building footprints in a small area, for offline use",
    description=(
        "Footprints whose centroid lies in the box, as rows "
        "``[building_id, external_id, footprint_geojson]``. The app saves "
        "them so the building picker works without a connection. The box "
        "may be at most 0.011 degrees (about 1.1 km) on each side. "
        "``truncated`` is true when the 20,000-building cap was hit."
    ),
)
async def buildings_in_area(
    request: Request,
    min_lat: float = Query(..., ge=-90.0, le=90.0),
    min_lng: float = Query(..., ge=-180.0, le=180.0),
    max_lat: float = Query(..., ge=-90.0, le=90.0),
    max_lng: float = Query(..., ge=-180.0, le=180.0),
    db: Session = Depends(get_sync_db),
) -> Response:
    if max_lat <= min_lat or max_lng <= min_lng:
        raise HTTPException(status_code=422, detail="The box is empty.")
    if max_lat - min_lat > _MAX_BBOX_DEG or max_lng - min_lng > _MAX_BBOX_DEG:
        raise HTTPException(status_code=422, detail="The box is too large.")

    limit = 20000
    rows = GISService(db).buildings_in_bbox(
        min_lat, min_lng, max_lat, max_lng, limit=limit
    )
    return _json_response(
        request,
        {
            "fields": ["building_id", "external_id", "footprint_geojson"],
            "items": rows,
            "truncated": len(rows) >= limit,
        },
        max_age=3600,
    )


@router.get(
    "/offline-areas",
    summary="Areas to save on the phone in advance",
    description=(
        "Every active offline area as ``{id, name, kind, bbox}`` with bbox "
        "``[min_lat, min_lng, max_lat, max_lng]``, plus ``home_area_ids``: "
        "the areas the caller must always keep (a field reporter's home "
        "area, matched by code prefix). The app downloads home areas always "
        "and nearby risk areas on Wi-Fi, so the building picker works there "
        "offline even if the phone was never used there online."
    ),
)
async def offline_areas(
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from app.services.offline_area_service import areas_for_subject

    return await areas_for_subject(current_user.get("sub", ""), db)
