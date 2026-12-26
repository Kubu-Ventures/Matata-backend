"""Reporters can view, remove and replace the photo on their own report."""

import io
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.v1.routes.auth import get_current_user
from app.api.v1.routes.reports import router
from app.core.dependencies import get_db, get_redis
from app.models.enums import PhotoStatus, ReportStatus
from app.services.storage_service import MockStorageService, StorageError
from app.services.submission_service import _hash_token
from tests.test_ai_tasks import _fetch_report, _insert_report, _make_session_factory


@pytest.fixture
def ctx():
    rid = uuid.uuid4()
    key = f"reports/{rid}/a.jpg"
    storage = MockStorageService()
    storage.store[key] = b"jpeg"
    report = SimpleNamespace(
        id=rid,
        reporter_token_hash=_hash_token("me"),
        photo_url=key,
        photo_phash="abc",
        photo_status=PhotoStatus.accepted,
        status=ReportStatus.pending,
        ai_severity_prediction="partial",
        ai_confidence=0.9,
        ai_quality_score=0.9,
        ai_divergence=False,
    )
    db = AsyncMock()
    db.add = MagicMock()

    def _execute(statement):
        # The "is this file still used?" query selects only the id.
        if len(statement.selected_columns) == 1:
            used = report.photo_url in statement.compile().params.values()
            return MagicMock(
                scalar_one_or_none=MagicMock(return_value=rid if used else None)
            )
        return MagicMock(scalar_one_or_none=MagicMock(return_value=report))

    db.execute.side_effect = _execute
    redis = AsyncMock()
    redis.incr.return_value = 1
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_current_user] = lambda: {"sub": "me"}
    with (
        patch(
            "app.services.submission_service.get_storage_service", return_value=storage
        ),
        patch("app.api.v1.routes.reports.RedisQueueService", return_value=AsyncMock()),
    ):
        yield SimpleNamespace(
            app=app,
            client=TestClient(app),
            url=f"/reports/{rid}/photo",
            report=report,
            storage=storage,
            redis=redis,
            db=db,
            key=key,
        )


def _jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(buf, format="JPEG")
    return {"photo": ("p.jpg", buf.getvalue(), "image/jpeg")}


def test_view_own_photo(ctx):
    resp = ctx.client.get(ctx.url)
    assert (resp.status_code, resp.content) == (200, b"jpeg")
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "status", [PhotoStatus.processing, PhotoStatus.ai_processing_failed]
)
def test_unchecked_photo_is_not_shown(ctx, status):
    ctx.report.photo_status = status
    assert ctx.client.get(ctx.url).status_code == 404


@pytest.mark.parametrize("method", ["get", "delete"])
def test_someone_elses_report_is_refused(ctx, method):
    ctx.app.dependency_overrides[get_current_user] = lambda: {"sub": "other"}
    assert getattr(ctx.client, method)(ctx.url).status_code == 403
    assert ctx.key in ctx.storage.store


@pytest.mark.parametrize("method", ["get", "delete"])
def test_photo_copied_by_a_merge_is_refused(ctx, method):
    other = f"reports/{uuid.uuid4()}/b.jpg"
    ctx.storage.store[other] = b"theirs"
    ctx.report.photo_url = other
    assert getattr(ctx.client, method)(ctx.url).status_code == 404
    assert other in ctx.storage.store


def test_remove_deletes_file_and_ai_results(ctx):
    assert ctx.client.delete(ctx.url).status_code == 204
    assert ctx.storage.store == {}
    report = ctx.report
    assert report.photo_url is None and report.photo_phash is None
    assert report.photo_status == PhotoStatus.pending
    assert report.ai_severity_prediction is None and report.ai_confidence is None
    ctx.db.commit.assert_awaited()
    assert ctx.client.get(ctx.url).status_code == 404


@pytest.mark.parametrize(
    "status", [ReportStatus.verified, ReportStatus.rejected, ReportStatus.duplicate]
)
def test_cannot_remove_after_review(ctx, status):
    ctx.report.status = status
    assert ctx.client.delete(ctx.url).status_code == 409
    assert ctx.key in ctx.storage.store


def test_storage_failure_leaves_the_report_unchanged(ctx):
    ctx.storage.delete_image = AsyncMock(side_effect=StorageError("down"))
    assert ctx.client.delete(ctx.url).status_code == 500
    assert ctx.report.photo_url == ctx.key
    ctx.db.commit.assert_not_awaited()


def test_replacing_deletes_the_old_file(ctx):
    assert ctx.client.patch(ctx.url, files=_jpeg()).status_code == 200
    assert list(ctx.storage.store) == [ctx.report.photo_url]
    assert ctx.report.photo_url != ctx.key


def test_replacing_after_review_keeps_the_old_file(ctx):
    ctx.report.status = ReportStatus.verified
    assert ctx.client.patch(ctx.url, files=_jpeg()).status_code == 200
    assert ctx.key in ctx.storage.store


def test_too_many_replacements(ctx):
    ctx.redis.incr.return_value = 6
    assert ctx.client.patch(ctx.url, files=_jpeg()).status_code == 429
    assert ctx.report.photo_url == ctx.key


class TestPhotoChangesWhileBeingChecked:
    """The AI worker must not bring back, or approve, a photo that changed."""

    def _run(self, new_url, during):
        from app.services.vision_service import MockVisionProvider
        from app.workers.ai_tasks import _process_report_image_impl

        factory, _ = _make_session_factory()
        rid = str(uuid.uuid4())
        _insert_report(factory, report_id=rid, photo_url="old")
        storage = MockStorageService()

        def _change():
            from sqlalchemy import text

            db = factory()
            db.execute(text("UPDATE report SET photo_url = :u"), {"u": new_url})
            db.commit()
            db.close()

        def _hide(report_id, key, data):
            if during == "hide":
                _change()
            storage.store[key] = data
            return data

        provider = MockVisionProvider(severity="partial", confidence=0.9)
        real = provider.analyse_damage_image

        async def _analyse(**kwargs):
            if during == "vision":
                _change()
            return await real(**kwargs)

        provider.analyse_damage_image = _analyse
        with (
            patch("app.workers.ai_tasks._SyncSessionLocal", factory),
            patch("app.workers.ai_tasks._download_image", return_value=b"img"),
            patch("app.workers.ai_tasks._hide_personal_details", side_effect=_hide),
            patch(
                "app.services.storage_service.get_storage_service",
                return_value=storage,
            ),
            patch(
                "app.workers.ai_tasks.mark_step_done_and_maybe_dispatch"
            ) as mark_done,
        ):
            result = _process_report_image_impl(rid, vision_provider=provider)
        return result, _fetch_report(factory, rid), storage, mark_done

    @pytest.mark.parametrize("during", ["hide", "vision"])
    @pytest.mark.parametrize("new_url,steps", [(None, 1), ("new", 0)])
    def test_old_photo_is_deleted_and_new_state_kept(self, during, new_url, steps):
        result, row, storage, mark_done = self._run(new_url, during)
        assert result["photo_status"] == "photo_changed"
        assert storage.store == {}
        assert row["photo_url"] == new_url
        assert row["photo_status"] == "processing"  # untouched by the old run
        assert row["ai_severity_prediction"] is None
        assert mark_done.call_count == steps
