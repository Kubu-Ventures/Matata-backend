"""Analyst dashboard route handlers.

All routes in this module are registered under the ``/api/v1/analyst`` prefix
(and ``/api/v1/stats`` for the public statistics endpoints).

Route handlers are intentionally thin: they validate request shapes, resolve
the authenticated user, call ``analyst_service``, and map service exceptions
to appropriate HTTP responses.

No SQLAlchemy queries appear here — all query and mutation logic lives in
``app/services/analyst_service.py``.

Role enforcement
----------------
* ``GET  /analyst/reports``              — analyst | responder
* ``GET  /analyst/reports/{id}``         — analyst | responder
* ``GET  /analyst/reports/{id}/photo``   — analyst | responder (proxied photo bytes)
* ``PATCH /analyst/reports/{id}/status`` — analyst only (responders cannot modify)
* ``POST /analyst/reports/merge``        — analyst only
* ``POST /analyst/reports/{id}/notes``   — analyst | responder
* ``GET  /analyst/stream``               — analyst | responder (SSE)
* ``GET  /stats/summary``                — public
* ``GET  /stats/heatmap``                — public

Responder geographic scoping
-----------------------------
Regional responders carry an optional ``region_geojson`` claim in their JWT.
When present, the service layer filters results via PostGIS ``ST_Within``.

SSE streaming
-------------
``GET /analyst/stream`` subscribes to the ``crisismap:analyst_events`` Redis
Pub/Sub channel and streams events to connected clients using Server-Sent
Events (text/event-stream).  A heartbeat comment is emitted every 30 seconds
to keep the connection alive through proxies.  The handler uses ``asyncio``
and ``aioredis`` (redis-py async) so the event loop is never blocked.

Implementation note (fixed 2026-08-19)
---------------------------------------
The event loop for ``_sse_event_generator`` previously raced
``pubsub.get_message()`` against a heartbeat timer using two separate
``asyncio.create_task()`` calls inside ``asyncio.wait()``. When the client
disconnected, ``CancelledError`` propagated through ``asyncio.wait()`` (which
does NOT cancel the tasks it was waiting on), leaving an orphaned
``get_message()`` task running against a pubsub connection that the
``finally`` block then closed out from under it — producing recurring
"Task exception was never retrieved" / ``ConnectionError`` warnings in the
logs. The generator now polls ``pubsub.get_message(timeout=1.0)`` directly
in a single coroutine and tracks heartbeat timing with a monotonic clock, so
no detached background task can ever outlive the generator.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import AsyncGenerator, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.routes.auth import get_optional_user, require_role
from app.core.dependencies import get_db, get_redis
from app.models.enums import PhotoStatus
from app.schemas.analyst_schemas import (
    AIAccuracyResponse,
    AnalystNoteCreateRequest,
    AnalystNoteOut,
    ConfirmMergeResponse,
    FieldReporterSummaryItem,
    FieldReporterSummaryResponse,
    InfoRequestCreate,
    InfoRequestResponse,
    MergeRequest,
    MergeResponse,
    PaginatedReports,
    RejectMergeResponse,
    ReportDetailSchema,
    SeverityOverrideRequest,
    SeverityOverrideResponse,
    StatsSummaryResponse,
    StatusTransitionRequest,
)
from app.services import analyst_service, field_reporter_service
from app.services.auth_service import Role
from app.services.region_scope import point_in_region
from app.services.storage_service import StorageError, get_storage_service

logger = logging.getLogger(__name__)

analyst_router = APIRouter(prefix="/analyst", tags=["Analyst Dashboard"])
stats_router = APIRouter(prefix="/stats", tags=["Statistics"])

# ---------------------------------------------------------------------------
# Small response wrapper for status transitions
# ---------------------------------------------------------------------------


class StatusTransitionResponse(BaseModel):
    id: UUID
    status: str
    reporter_trust_tier: int


# ---------------------------------------------------------------------------
# Helper — extract region_geojson claim from JWT payload
# ---------------------------------------------------------------------------


def _region_geojson(current_user: dict) -> Optional[str]:
    """Extract the optional ``region_geojson`` claim from the JWT payload."""
    return current_user.get("region_geojson")


def _as_float(value: object) -> Optional[float]:
    """Coerce an event's lat/lng to float, or None if it is not a number."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _analyst_id_hash(current_user: dict) -> str:
    """Extract the anonymised analyst subject claim."""
    return current_user.get("sub", "")


# ---------------------------------------------------------------------------
# GET /analyst/reports — paginated, filterable report feed
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/reports",
    response_model=PaginatedReports,
    status_code=status.HTTP_200_OK,
    summary="List reports (paginated + filtered)",
    description=(
        "Returns a paginated, multi-dimensional-filterable list of reports. "
        "Requires ``analyst`` or ``responder`` role. "
        "Regional responders automatically receive results scoped to their "
        "assigned geographic area via PostGIS ``ST_Within``."
    ),
)
async def list_reports(
    page: int = Query(default=1, ge=1, description="Page number (1-based)."),
    limit: int = Query(
        default=50, ge=1, le=200, description="Items per page (max 200)."
    ),
    crisis_type: Optional[str] = Query(
        default=None,
        description="Comma-separated crisis types to include.",
    ),
    damage_severity: Optional[str] = Query(
        default=None,
        description="Comma-separated severity levels to include.",
    ),
    infrastructure_type: Optional[str] = Query(
        default=None,
        description="Comma-separated infrastructure types to include.",
    ),
    report_status: Optional[str] = Query(
        default=None,
        alias="status",
        description="Comma-separated report statuses to include.",
    ),
    time_from: Optional[datetime] = Query(
        default=None,
        description="ISO 8601 UTC lower bound for created_at.",
    ),
    time_to: Optional[datetime] = Query(
        default=None,
        description="ISO 8601 UTC upper bound for created_at.",
    ),
    min_ai_confidence: Optional[float] = Query(
        default=None,
        ge=0.0,
        le=1.0,
        description="Minimum AI confidence threshold.",
    ),
    review_priority: Optional[str] = Query(
        default=None,
        description=(
            "Comma-separated priority levels to include: "
            "critical, high, normal, low. "
            "Example: ?review_priority=critical,high"
        ),
    ),
    divergence_only: Optional[bool] = Query(
        default=None,
        description=(
            "When true, restrict to reports where the AI's severity prediction "
            "disagrees with the reporter's classification (ai_divergence=true). "
            "These are the cases most in need of analyst adjudication."
        ),
    ),
    sort_by: Optional[str] = Query(
        default=None,
        description=(
            "Sort order: 'severity' (priority+destroyed first), "
            "'created_at' (pure chronological), "
            "or omit for default priority-first ordering."
        ),
    ),
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    db: AsyncSession = Depends(get_db),
) -> PaginatedReports:
    """Return a paginated, filtered report list."""

    def _split(value: Optional[str]) -> Optional[List[str]]:
        if not value:
            return None
        return [v.strip() for v in value.split(",") if v.strip()]

    return await analyst_service.list_reports(
        db,
        page=page,
        limit=limit,
        crisis_type=_split(crisis_type),
        damage_severity=_split(damage_severity),
        infrastructure_type=_split(infrastructure_type),
        status=_split(report_status),
        time_from=time_from,
        time_to=time_to,
        min_ai_confidence=min_ai_confidence,
        review_priority=_split(review_priority),
        ai_divergence_only=divergence_only,
        sort_by=sort_by,
        region_geojson=_region_geojson(current_user),
    )


# ---------------------------------------------------------------------------
# POST /analyst/reports/merge — must be registered BEFORE /{id}
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/merge",
    response_model=MergeResponse,
    status_code=status.HTTP_200_OK,
    summary="Manually merge duplicate reports",
    description=(
        "Merges one or more duplicate reports into a primary record. "
        "Executes the same merge logic as the automatic duplicate detection "
        "worker. All IDs must exist and be within the analyst's accessible "
        "scope. Requires ``analyst`` role."
    ),
)
async def merge_reports(
    body: MergeRequest,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> MergeResponse:
    """Merge duplicate reports into a primary record."""
    try:
        result = await analyst_service.merge_reports(
            db,
            primary_id=body.primary_id,
            duplicate_ids=body.duplicate_ids,
            analyst_id_hash=_analyst_id_hash(current_user),
            region_geojson=_region_geojson(current_user),
        )
        await db.commit()
        return result
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# GET /analyst/reports/{id} — report detail
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/reports/{report_id}",
    response_model=ReportDetailSchema,
    status_code=status.HTTP_200_OK,
    summary="Get report detail",
    description=(
        "Returns full report detail including AI results, matched building "
        "footprint GeoJSON, analyst notes (body + timestamp only — no author "
        "identity), and the building damage timeline. "
        "Requires ``analyst`` or ``responder`` role."
    ),
)
async def get_report_detail(
    report_id: UUID,
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    db: AsyncSession = Depends(get_db),
) -> ReportDetailSchema:
    """Return full analyst report detail."""
    detail = await analyst_service.get_report_detail(
        db,
        report_id,
        region_geojson=_region_geojson(current_user),
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Report {report_id} not found.",
        )
    return detail


# ---------------------------------------------------------------------------
# GET /analyst/reports/{id}/photo — proxied photo bytes
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/reports/{report_id}/photo",
    status_code=status.HTTP_200_OK,
    summary="Get report photo",
    description=(
        "Streams the report's uploaded photo as JPEG bytes. ``photo_url`` on "
        "the report detail is an object storage *key*, not a browser-fetchable "
        "URL (no HTTP scheme, and no public bucket access for S3) — the "
        "frontend must fetch this endpoint (with its own auth header) rather "
        "than using ``photo_url`` directly as an <img> src. "
        "Requires ``analyst``, ``responder``, or ``admin`` role; responders "
        "are subject to the same regional scoping as report detail."
    ),
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "JPEG image bytes."},
        404: {"description": "Report not found, or no photo ready to view."},
        403: {"description": "Caller does not have analyst/responder/admin role."},
    },
)
async def get_report_photo(
    report_id: UUID,
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Return the raw JPEG bytes for a report's uploaded photo."""
    detail = await analyst_service.get_report_detail(
        db,
        report_id,
        region_geojson=_region_geojson(current_user),
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Report {report_id} not found.",
        )
    if not detail.photo_url:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This report has no photo.",
        )
    if detail.photo_status in (
        PhotoStatus.processing,
        PhotoStatus.ai_processing_failed,
    ):
        # Faces and ID documents may not have been hidden yet.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This photo has not been checked yet.",
        )

    storage = get_storage_service()
    try:
        image_bytes = await storage.download_image(detail.photo_url)
    except StorageError as exc:
        logger.error("Failed to load photo for report %s: %s", report_id, exc)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Photo could not be retrieved from storage.",
        ) from exc

    return Response(
        content=image_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


# ---------------------------------------------------------------------------
# PATCH /analyst/reports/{id}/status — status workflow transition
# ---------------------------------------------------------------------------


@analyst_router.patch(
    "/reports/{report_id}/status",
    response_model=StatusTransitionResponse,
    status_code=status.HTTP_200_OK,
    summary="Transition report status",
    description=(
        "Transitions a report to verified, rejected, or duplicate. "
        "``reason_code`` is required when status == 'rejected'. "
        "Verified reports increment the reporter trust tier (cap 2); "
        "rejected reports decrement it (floor 0). "
        "All transitions are written to the AuditLog. "
        "Requires ``analyst`` role — responders cannot modify status."
    ),
)
async def transition_status(
    report_id: UUID,
    body: StatusTransitionRequest,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> StatusTransitionResponse:
    """Apply a status transition with audit logging and trust-tier side-effects."""
    try:
        await analyst_service.ensure_report_in_region(
            db, report_id, _region_geojson(current_user)
        )
        report = await analyst_service.transition_report_status(
            db,
            report_id,
            new_status=body.status,
            reason_code=body.reason_code,
            notes=body.notes,
            analyst_id_hash=_analyst_id_hash(current_user),
        )
        await db.commit()
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    return StatusTransitionResponse(
        id=report.id,
        status=(
            report.status.value
            if hasattr(report.status, "value")
            else str(report.status)
        ),
        reporter_trust_tier=report.reporter_trust_tier,
    )


# ---------------------------------------------------------------------------
# POST /analyst/reports/{id}/notes — create analyst note
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/{report_id}/notes",
    response_model=AnalystNoteOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add analyst note",
    description=(
        "Attaches an internal analyst note to a report. "
        "Notes are visible to all analysts but are never exported "
        "(enforced at the export layer). "
        "Requires ``analyst`` or ``responder`` role."
    ),
)
async def create_note(
    report_id: UUID,
    body: AnalystNoteCreateRequest,
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    db: AsyncSession = Depends(get_db),
) -> AnalystNoteOut:
    """Create an analyst note on a report."""
    try:
        note = await analyst_service.create_analyst_note(
            db,
            report_id,
            body=body.body,
            analyst_id_hash=_analyst_id_hash(current_user),
            region_geojson=_region_geojson(current_user),
        )
        await db.commit()
        return note
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


# ---------------------------------------------------------------------------
# POST /analyst/reports/{id}/request-info — ask the reporter for more detail
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/{report_id}/request-info",
    response_model=InfoRequestResponse,
    status_code=status.HTTP_200_OK,
    summary="Ask the reporter for more information",
    description=(
        "Sends a short message to the reporter, shown in their My reports "
        "page, asking them to add detail or a photo. The original report is "
        "never edited. Only reports still awaiting review (pending or "
        "pending_merge_review) can be sent back. The request is also saved "
        "as an analyst note and in the audit log. Requires ``analyst`` role."
    ),
)
async def request_info(
    report_id: UUID,
    body: InfoRequestCreate,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> InfoRequestResponse:
    """Ask the reporter of *report_id* for more information."""
    try:
        await analyst_service.ensure_report_in_region(
            db, report_id, _region_geojson(current_user)
        )
        report = await analyst_service.request_more_info(
            db,
            report_id,
            message=body.message,
            analyst_id_hash=_analyst_id_hash(current_user),
        )
        await db.commit()
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    return InfoRequestResponse(
        id=report.id,
        info_request_message=report.info_request_message or "",
        info_requested_at=report.info_requested_at or datetime.now(),
    )


# ---------------------------------------------------------------------------
# GET /analyst/field-reporters/summary — report counts per reporter code
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/field-reporters/summary",
    status_code=status.HTTP_200_OK,
    summary="Report counts per field reporter code",
    description=(
        "For paying registered field reporters. Returns, for each reporter "
        "code, how many reports were sent in the period and how many were "
        "verified, are still pending, were rejected, or were duplicates. "
        "Contains codes only, never names or contact details. Pass "
        "``format=csv`` to download a spreadsheet. Requires ``analyst`` or "
        "``admin`` role."
    ),
    response_model=FieldReporterSummaryResponse,
)
async def field_reporter_summary(
    date_from: Optional[datetime] = Query(
        default=None, description="Count reports created at or after this time."
    ),
    date_to: Optional[datetime] = Query(
        default=None, description="Count reports created before this time."
    ),
    format: str = Query(default="json", pattern="^(json|csv)$"),
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
):
    """Return per-code report counts as JSON or CSV."""
    rows = await field_reporter_service.payment_summary(
        db,
        date_from=date_from,
        date_to=date_to,
        region_geojson=_region_geojson(current_user),
    )
    if format == "csv":
        return Response(
            content=field_reporter_service.summary_to_csv(rows),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    'attachment; filename="field-reporter-summary.csv"'
                )
            },
        )
    return FieldReporterSummaryResponse(
        date_from=date_from,
        date_to=date_to,
        items=[FieldReporterSummaryItem(**vars(r)) for r in rows],
    )


# ---------------------------------------------------------------------------
# POST /analyst/reports/{id}/severity-override — Feature 1
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/{report_id}/severity-override",
    response_model=SeverityOverrideResponse,
    status_code=status.HTTP_200_OK,
    summary="Override AI severity prediction",
    description=(
        "Records the analyst's explicit correction of the AI's damage severity "
        "prediction. Writes to ``analyst_severity_override`` only — never "
        "modifies the reporter's ``damage_severity`` or the AI's "
        "``ai_severity_prediction``. Also logs an ``AIFeedback`` entry for "
        "accuracy calibration. Requires ``analyst`` role."
    ),
)
async def set_severity_override(
    report_id: UUID,
    body: SeverityOverrideRequest,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> SeverityOverrideResponse:
    """Record an analyst's corrected severity assessment."""
    try:
        await analyst_service.ensure_report_in_region(
            db, report_id, _region_geojson(current_user)
        )
        result = await analyst_service.set_severity_override(
            db,
            report_id,
            override=body.analyst_severity_override,
            analyst_id_hash=_analyst_id_hash(current_user),
        )
        await db.commit()
        return result
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# POST /analyst/reports/{id}/confirm-merge — Feature 2
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/{report_id}/confirm-merge",
    response_model=ConfirmMergeResponse,
    status_code=status.HTTP_200_OK,
    summary="Confirm a pending duplicate merge",
    description=(
        "Confirms a system-suggested duplicate merge. The report must be in "
        "``pending_merge_review`` status (set by the duplicate detection worker "
        "when the similarity score ≥ 0.9). Executes the actual merge: sets "
        "``status=duplicate``, links ``duplicate_of_id``, and optionally "
        "promotes the photo to the primary record. Requires ``analyst`` role."
    ),
)
async def confirm_merge(
    report_id: UUID,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> ConfirmMergeResponse:
    """Confirm and execute a pending duplicate merge."""
    try:
        await analyst_service.ensure_report_in_region(
            db, report_id, _region_geojson(current_user)
        )
        result = await analyst_service.confirm_pending_merge(
            db,
            report_id,
            analyst_id_hash=_analyst_id_hash(current_user),
            region_geojson=_region_geojson(current_user),
        )
        await db.commit()
        return result
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# POST /analyst/reports/{id}/reject-merge — Feature 2
# ---------------------------------------------------------------------------


@analyst_router.post(
    "/reports/{report_id}/reject-merge",
    response_model=RejectMergeResponse,
    status_code=status.HTTP_200_OK,
    summary="Reject a pending duplicate merge",
    description=(
        "Rejects a system-suggested duplicate merge. The report is returned to "
        "``pending`` status for normal analyst review. ``possible_duplicate_of_id`` "
        "and ``duplicate_score`` are cleared. Requires ``analyst`` role."
    ),
)
async def reject_merge(
    report_id: UUID,
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
) -> RejectMergeResponse:
    """Reject a pending duplicate merge and restore the report to pending."""
    try:
        await analyst_service.ensure_report_in_region(
            db, report_id, _region_geojson(current_user)
        )
        result = await analyst_service.reject_pending_merge(
            db,
            report_id,
            analyst_id_hash=_analyst_id_hash(current_user),
        )
        await db.commit()
        return result
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc


# ---------------------------------------------------------------------------
# GET /analyst/ai-accuracy — Feature 3
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/ai-accuracy",
    response_model=AIAccuracyResponse,
    status_code=status.HTTP_200_OK,
    summary="AI accuracy metrics",
    description=(
        "Returns accuracy metrics derived from analyst feedback records. "
        "Shows how often the AI's severity prediction has agreed with analyst "
        "decisions (verify, reject, severity override). Includes a recommended "
        "divergence threshold adjustment to calibrate the auto-flagging system "
        "based on observed accuracy. Requires ``analyst`` role."
    ),
)
async def ai_accuracy(
    current_user: dict = Depends(require_role(Role.analyst, Role.admin)),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> AIAccuracyResponse:
    """Return AI accuracy metrics and apply the recommended divergence threshold."""
    # The metrics cover every area and the call re-tunes a threshold shared
    # by everyone, so it stays with analysts who are not limited to an area.
    if _region_geojson(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "AI accuracy covers all areas, so it is only available to "
                "analysts who are not limited to an area."
            ),
        )
    return await analyst_service.get_ai_accuracy(db, redis)


# ---------------------------------------------------------------------------
# GET /analyst/stream — Server-Sent Events
# ---------------------------------------------------------------------------

_SSE_HEARTBEAT_INTERVAL = 30  # seconds
_SSE_POLL_TIMEOUT = 1.0  # seconds — how long each get_message() call blocks


async def _heartbeat_ticker() -> None:
    """Sleep for one heartbeat interval (test compatibility helper)."""
    await asyncio.sleep(_SSE_HEARTBEAT_INTERVAL)


async def _sse_event_generator(
    redis: Redis,
    current_user: dict,
) -> AsyncGenerator[str, None]:
    """Subscribe to the analyst events Redis channel and yield SSE frames.

    Events emitted: ``report.created``, ``report.updated``, ``report.critical``.
    A heartbeat comment (```: heartbeat\\n\\n``) is emitted every 30 seconds
    to keep the connection alive through reverse proxies.

    Uses ``asyncio`` throughout; the event loop is never blocked. This
    implementation polls ``pubsub.get_message(timeout=...)`` directly in a
    single coroutine (no auxiliary ``asyncio.create_task``/``asyncio.wait``
    race) so that a client disconnect can never leave an orphaned task
    holding a reference to a pubsub connection that gets closed elsewhere.

    Args:
        redis:        Async Redis client (connection re-used from dependency).
        current_user: JWT payload; used to scope events for responders.
    """
    region_geojson = _region_geojson(current_user)

    # Create a new pubsub object from the existing client
    pubsub = redis.pubsub()
    await pubsub.subscribe(analyst_service.ANALYST_EVENTS_CHANNEL)

    logger.info("SSE client connected (sub: %s…)", current_user.get("sub", "")[:8])

    loop = asyncio.get_running_loop()
    last_heartbeat = loop.time()

    try:
        while True:
            # Blocks up to _SSE_POLL_TIMEOUT seconds waiting for a message,
            # then returns None if nothing arrived — no separate task needed.
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=_SSE_POLL_TIMEOUT
            )

            now = loop.time()
            if now - last_heartbeat >= _SSE_HEARTBEAT_INTERVAL:
                yield ": heartbeat\n\n"
                last_heartbeat = now

            if message and message.get("type") == "message":
                raw_data = message.get("data", "")
                try:
                    event_data = json.loads(raw_data)
                except (json.JSONDecodeError, TypeError):
                    event_data = {"raw": str(raw_data)}

                event_type = event_data.get("event", "report.updated")

                # Responder geographic scope filter. Fails closed: an event
                # with no usable location is not sent to a regional responder.
                if region_geojson and not point_in_region(
                    _as_float(event_data.get("lat")),
                    _as_float(event_data.get("lng")),
                    region_geojson,
                ):
                    continue

                yield (f"event: {event_type}\n" f"data: {json.dumps(event_data)}\n\n")

    except asyncio.CancelledError:
        logger.info(
            "SSE client disconnected (sub: %s…)",
            current_user.get("sub", "")[:8],
        )
        # Re-raise so the ASGI server sees the task as properly cancelled
        # rather than swallowed — required for clean StreamingResponse teardown.
        raise
    finally:
        # Best-effort cleanup: the underlying connection may already be dead
        # (e.g. Redis closed it, or the client vanished mid-unsubscribe), in
        # which case unsubscribe()/aclose() themselves can raise. Swallow
        # that here rather than letting it surface as another unretrieved
        # exception — the pubsub object is being discarded regardless.
        try:
            await pubsub.unsubscribe(analyst_service.ANALYST_EVENTS_CHANNEL)
        except Exception:
            logger.debug(
                "pubsub.unsubscribe() failed during SSE teardown",
                exc_info=True,
            )
        try:
            await pubsub.aclose()
        except Exception:
            logger.debug("pubsub.aclose() failed during SSE teardown", exc_info=True)


@analyst_router.get(
    "/stream",
    summary="SSE real-time event stream",
    description=(
        "Server-Sent Events stream of analyst dashboard events. "
        "Emits ``report.created``, ``report.updated``, and ``report.critical`` "
        "(complete destruction) events published to the "
        "``crisismap:analyst_events`` Redis Pub/Sub channel. "
        "A heartbeat comment is sent every 30 seconds. "
        "Requires ``analyst`` or ``responder`` role."
    ),
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "SSE stream of analyst events.",
        }
    },
)
async def analyst_stream(
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    redis: Redis = Depends(get_redis),
) -> StreamingResponse:
    """Stream real-time analyst events via Server-Sent Events."""
    return StreamingResponse(
        _sse_event_generator(redis, current_user),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


# ---------------------------------------------------------------------------
# GET /analyst/damaged-buildings — map layer of damaged building outlines
# ---------------------------------------------------------------------------


@analyst_router.get(
    "/damaged-buildings",
    status_code=status.HTTP_200_OK,
    summary="Damaged buildings map layer",
    description=(
        "GeoJSON FeatureCollection with one Polygon per building that has at "
        "least one non-rejected report, coloured by the worst reported "
        "severity. Properties: ``building_id``, ``external_id``, "
        "``severity``, ``report_count``, ``last_report_at``, "
        "``latest_report_id``, ``lat``/``lng`` (building centroid). "
        "Regional responders only see buildings with reports inside their "
        "region. Requires ``analyst``, ``responder`` or ``admin`` role."
    ),
)
async def damaged_buildings(
    current_user: dict = Depends(
        require_role(Role.analyst, Role.responder, Role.admin)
    ),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return damaged building outlines for the map."""
    return await analyst_service.get_damaged_buildings(
        db, region_geojson=_region_geojson(current_user)
    )


# ---------------------------------------------------------------------------
# GET /stats/summary — public, cached 60 s
# ---------------------------------------------------------------------------


@stats_router.get(
    "/summary",
    response_model=StatsSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Statistics summary",
    description=(
        "Returns aggregated dashboard counters: total active reports, "
        "breakdown by severity, breakdown by crisis type, and last_updated "
        "timestamp. Public endpoint, cached 60 seconds."
    ),
)
async def stats_summary(
    current_user: Optional[dict] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> StatsSummaryResponse:
    """Return statistics: all areas, or a regional responder's area only."""
    return await analyst_service.get_stats_summary(
        db, redis, region_geojson=_region_geojson(current_user or {})
    )


# ---------------------------------------------------------------------------
# GET /stats/heatmap — public, cached 60 s
# ---------------------------------------------------------------------------


@stats_router.get(
    "/heatmap",
    status_code=status.HTTP_200_OK,
    summary="Heatmap data",
    description=(
        "Returns a GeoJSON FeatureCollection of report points with a ``weight`` "
        "property for heatmap rendering. Public endpoint, cached 60 seconds."
    ),
)
async def stats_heatmap(
    current_user: Optional[dict] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    """Return heatmap points: all areas, or a regional responder's area only."""
    return await analyst_service.get_heatmap(
        db, redis, region_geojson=_region_geojson(current_user or {})
    )
