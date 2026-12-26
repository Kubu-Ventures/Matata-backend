"""Per-IP limits, unreadable photos, hidden endpoints and safe email subjects."""

import io
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api.v1.routes.auth import get_current_user
from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.reports import router as reports_router
from app.api.v1.routes.voice import router as voice_router
from app.core.client_ip import public_ip_group
from app.core.config import settings
from app.core.dependencies import get_db, get_redis

METADATA = json.dumps(
    {
        "crisis_type": "flood",
        "infrastructure_type": "residential",
        "damage_severity": "partial",
        "lat": -0.72,
        "lng": 37.15,
    }
)


class CountingRedis(AsyncMock):
    """Enough of Redis to count per key."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.counts = {}
        self.incr = AsyncMock(side_effect=self._incr)

    def _incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def _get_child_mock(self, **kwargs):
        return AsyncMock(**kwargs)


def _client(role="anonymous_reporter", report=None):
    app = FastAPI()
    for router in (auth_router, reports_router):
        app.include_router(router, prefix="/api/v1")
    app.include_router(voice_router)
    redis = CountingRedis()
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=report)
    )
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_db] = lambda: db
    # A new session on every request, as someone flooding the API would do.
    app.dependency_overrides[get_current_user] = lambda: {
        "sub": str(uuid.uuid4()),
        "role": role,
    }
    client = TestClient(app, raise_server_exceptions=False)
    client.fake_redis = redis
    return client


def _session(client, forwarded):
    headers = {"X-Forwarded-For": forwarded} if forwarded else {}
    return client.post("/api/v1/auth/anonymous", headers=headers).status_code


class TestAnonymousSessionLimit:
    @pytest.fixture(autouse=True)
    def _limit(self, monkeypatch):
        monkeypatch.setattr(settings, "ANONYMOUS_SESSIONS_PER_IP_PER_HOUR", 2)

    def test_blocks_one_address_but_not_another(self):
        client = _client()
        assert [_session(client, "8.8.8.8") for _ in range(3)] == [200, 200, 429]
        assert _session(client, "1.1.1.1") == 200

    def test_made_up_forwarded_address_does_not_help(self):
        client = _client()
        codes = [_session(client, f"9.9.9.{i}, 8.8.8.8") for i in range(3)]
        assert codes == [200, 200, 429]

    def test_not_limited_without_a_public_address(self):
        client = _client()
        assert [_session(client, "172.18.0.1") for _ in range(4)] == [200] * 4
        assert [_session(client, None) for _ in range(4)] == [200] * 4

    def test_zero_turns_it_off(self, monkeypatch):
        monkeypatch.setattr(settings, "ANONYMOUS_SESSIONS_PER_IP_PER_HOUR", 0)
        client = _client()
        assert [_session(client, "8.8.8.8") for _ in range(4)] == [200] * 4

    def test_address_is_not_stored_in_clear(self):
        client = _client()
        _session(client, "8.8.8.8")
        assert client.fake_redis.counts
        assert not any("8.8.8.8" in key for key in client.fake_redis.counts)


def test_ipv6_is_grouped_by_subscriber():
    assert public_ip_group("2606:4700::1") == public_ip_group("2606:4700::2")
    assert public_ip_group("2606:4700::1") != public_ip_group("2606:4700:0:1::1")


class TestAnonymousReportLimit:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setattr(settings, "ANONYMOUS_REPORTS_PER_IP_PER_HOUR", 2)
        report = MagicMock(
            id=uuid.uuid4(), status="pending", building_id=None, photo_url=None
        )
        with (
            patch(
                "app.api.v1.routes.reports.create_report",
                new=AsyncMock(return_value=report),
            ),
            patch(
                "app.api.v1.routes.reports.RedisQueueService", return_value=AsyncMock()
            ),
        ):
            yield

    def _send(self, client):
        return client.post(
            "/api/v1/reports",
            data={"metadata": METADATA},
            headers={"X-Forwarded-For": "8.8.8.8"},
        )

    def test_new_sessions_do_not_reset_the_limit(self):
        client = _client()
        responses = [self._send(client) for _ in range(3)]
        assert [r.status_code == 429 for r in responses] == [False, False, True]
        assert responses[2].headers["Retry-After"] == "3600"

    def test_signed_in_reporters_are_not_counted(self):
        client = _client(role="reporter")
        assert 429 not in [self._send(client).status_code for _ in range(4)]


def _truncated_jpeg():
    buf = io.BytesIO()
    Image.effect_noise((400, 400), 90).save(buf, format="JPEG")
    return buf.getvalue()[: len(buf.getvalue()) // 2]


@pytest.mark.parametrize("data", [b"not an image", _truncated_jpeg()])
class TestUnreadablePhoto:
    def test_new_report(self, data):
        resp = _client().post(
            "/api/v1/reports",
            data={"metadata": METADATA},
            files={"photo": ("x.jpg", data, "image/jpeg")},
        )
        assert resp.status_code == 422

    def test_added_photo(self, data):
        from app.services.submission_service import _hash_token

        client = _client(report=MagicMock(reporter_token_hash=_hash_token("me")))
        client.app.dependency_overrides[get_current_user] = lambda: {"sub": "me"}
        resp = client.patch(
            f"/api/v1/reports/{uuid.uuid4()}/photo",
            files={"photo": ("x.jpg", data, "image/jpeg")},
        )
        assert resp.status_code == 422


def test_phone_login_is_off_unless_enabled(monkeypatch):
    monkeypatch.setattr(settings, "PHONE_LOGIN_ENABLED", False)
    client = _client()
    phone = {"phone": "+254700123456"}
    assert client.post("/api/v1/auth/otp/send", json=phone).status_code == 404
    assert (
        client.post(
            "/api/v1/auth/otp/verify", json={**phone, "otp": "123456"}
        ).status_code
        == 404
    )
    assert client.get("/voice/otp/some-id").status_code == 404


def test_phone_login_default_is_off():
    assert type(settings).model_fields["PHONE_LOGIN_ENABLED"].default is False


@pytest.mark.parametrize("environment,code", [("production", 404), ("test", 200)])
def test_api_docs_hidden_only_in_production(environment, code):
    from app.main import docs_urls

    client = TestClient(FastAPI(**docs_urls(environment)))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == code


def test_line_break_in_subject_still_sends_one_clean_header():
    from email import message_from_string

    from app.services.email_service import SMTPEmailProvider

    with patch("app.services.email_service.smtplib.SMTP") as smtp:
        SMTPEmailProvider()._send_sync(
            "a@example.org", "Damage at x\r\nBcc: evil@example.org", "body"
        )
    raw = smtp.return_value.__enter__.return_value.sendmail.call_args.args[2]
    message = message_from_string(raw)
    assert message["Bcc"] is None
    assert message["Subject"] == "Damage at x Bcc: evil@example.org"
