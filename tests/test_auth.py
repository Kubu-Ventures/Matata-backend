"""Tests for auth_service, auth routes, and sms gateway.

All tests are pure unit tests — no real Redis, SMS gateway, or HTTP server
is needed.  External dependencies are mocked at the boundary.

Coverage targets
----------------
* auth_service: hash_identifier, OTP send/verify, JWT build/decode/verify,
  anonymous token, refresh rotation, logout, denylist, issue_analyst_token
* auth routes: all endpoints, error mapping, role enforcement, get_current_user
* sms: ConsoleSMSGateway, AfricasTalkingSMSGateway, get_sms_gateway factory
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from jose import jwt

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_PHONE = "+254700123456"
_EMAIL = "analyst@example.com"
_OTP = "123456"
_OTP_MAX_ATTEMPTS = 5


# ===========================================================================
# auth_service tests
# ===========================================================================


class TestHashIdentifier:
    def test_returns_64_char_hex(self):
        from app.services.auth_service import hash_identifier

        result = hash_identifier(_PHONE)
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_same_input_same_output(self):
        from app.services.auth_service import hash_identifier

        assert hash_identifier(_PHONE) == hash_identifier(_PHONE)

    def test_different_inputs_different_outputs(self):
        from app.services.auth_service import hash_identifier

        assert hash_identifier(_PHONE) != hash_identifier("+254700000000")


class TestBuildAccessToken:
    def test_returns_string(self):
        from app.services.auth_service import Role, _build_access_token

        token = _build_access_token(sub="abc", role=Role.reporter)
        assert isinstance(token, str)

    def test_payload_contains_expected_claims(self):
        from app.core.config import settings
        from app.services.auth_service import Role, _build_access_token

        token = _build_access_token(sub="abc123", role=Role.analyst, tier=0)
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        assert payload["sub"] == "abc123"
        assert payload["role"] == "analyst"
        assert "jti" in payload
        assert "exp" in payload

    def test_explicit_jti_used(self):
        from app.core.config import settings
        from app.services.auth_service import Role, _build_access_token

        token = _build_access_token(sub="x", role=Role.reporter, jti="my-jti")
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        assert payload["jti"] == "my-jti"


class TestDecodeAccessToken:
    def test_valid_token_decoded(self):
        from app.services.auth_service import (
            Role,
            _build_access_token,
            decode_access_token,
        )

        token = _build_access_token(sub="abc", role=Role.reporter)
        payload = decode_access_token(token)
        assert payload["sub"] == "abc"

    def test_invalid_token_raises(self):
        from app.services.auth_service import InvalidTokenError, decode_access_token

        with pytest.raises(InvalidTokenError):
            decode_access_token("not.a.token")

    def test_tampered_token_raises(self):
        from app.services.auth_service import (
            InvalidTokenError,
            Role,
            _build_access_token,
            decode_access_token,
        )

        token = _build_access_token(sub="abc", role=Role.reporter)
        tampered = token[:-4] + "xxxx"
        with pytest.raises(InvalidTokenError):
            decode_access_token(tampered)


class TestIssueAnonymousToken:
    @pytest.mark.asyncio
    async def test_returns_string(self):
        from app.services.auth_service import issue_anonymous_token

        token = await issue_anonymous_token()
        assert isinstance(token, str)

    @pytest.mark.asyncio
    async def test_role_is_anonymous_reporter(self):
        from app.services.auth_service import decode_access_token, issue_anonymous_token

        token = await issue_anonymous_token()
        payload = decode_access_token(token)
        assert payload["role"] == "anonymous_reporter"

    @pytest.mark.asyncio
    async def test_unique_tokens(self):
        from app.services.auth_service import issue_anonymous_token

        t1 = await issue_anonymous_token()
        t2 = await issue_anonymous_token()
        assert t1 != t2


class TestSendOtp:
    @pytest.mark.asyncio
    async def test_stores_otp_in_redis(self, mock_redis):
        from app.services.auth_service import send_otp

        with patch("app.services.auth_service.get_sms_gateway") as mock_gw:
            mock_gw.return_value.send_otp = MagicMock()
            await send_otp(_PHONE, mock_redis)

        mock_redis.set.assert_awaited_once()
        call_args = mock_redis.set.call_args
        assert call_args.kwargs.get("ex") == 300 or call_args.args[2] == 300

    @pytest.mark.asyncio
    async def test_calls_sms_gateway(self, mock_redis):
        from app.services.auth_service import send_otp

        with patch("app.services.auth_service.get_sms_gateway") as mock_gw:
            send_mock = MagicMock()
            mock_gw.return_value.send_otp = send_mock
            await send_otp(_PHONE, mock_redis)

        send_mock.assert_called_once()
        args = send_mock.call_args[0]
        assert args[0] == _PHONE

    @pytest.mark.asyncio
    async def test_deletes_otp_on_sms_failure(self, mock_redis):
        from app.services.auth_service import send_otp
        from app.services.sms import SMSDeliveryError

        with patch("app.services.auth_service.get_sms_gateway") as mock_gw:
            mock_gw.return_value.send_otp = MagicMock(
                side_effect=SMSDeliveryError("fail")
            )
            with pytest.raises(SMSDeliveryError):
                await send_otp(_PHONE, mock_redis)

        mock_redis.delete.assert_awaited_once()


class TestVerifyOtp:
    @pytest.mark.asyncio
    async def test_valid_otp_returns_tokens(self):
        from app.services.auth_service import verify_otp

        redis = AsyncMock()
        redis.get = AsyncMock(
            side_effect=lambda key: (b"0" if "attempts" in key else _OTP.encode())
        )
        redis.delete = AsyncMock()
        redis.set = AsyncMock()

        access, refresh, role = await verify_otp(_PHONE, _OTP, redis)
        assert isinstance(access, str)
        assert isinstance(refresh, str)

    @pytest.mark.asyncio
    async def test_wrong_otp_raises_invalid(self):
        from app.services.auth_service import InvalidOTPError, verify_otp

        redis = AsyncMock()
        redis.get = AsyncMock(
            side_effect=lambda key: (b"0" if "attempts" in key else b"999999")
        )
        redis.incr = AsyncMock(return_value=1)
        redis.expire = AsyncMock()

        with pytest.raises(InvalidOTPError):
            await verify_otp(_PHONE, "000000", redis)

    @pytest.mark.asyncio
    async def test_no_otp_raises_not_found(self):
        from app.services.auth_service import OTPNotFoundError, verify_otp

        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)

        with pytest.raises(OTPNotFoundError):
            await verify_otp(_PHONE, _OTP, redis)

    @pytest.mark.asyncio
    async def test_locked_out_raises(self):
        from app.services.auth_service import OTPLockedOutError, verify_otp

        redis = AsyncMock()
        redis.get = AsyncMock(
            side_effect=lambda key: (b"5" if "attempts" in key else _OTP.encode())
        )

        with pytest.raises(OTPLockedOutError):
            await verify_otp(_PHONE, _OTP, redis)

    @pytest.mark.asyncio
    async def test_success_cleans_up_redis_keys(self):
        from app.services.auth_service import verify_otp

        redis = AsyncMock()
        redis.get = AsyncMock(
            side_effect=lambda key: (b"0" if "attempts" in key else _OTP.encode())
        )
        redis.delete = AsyncMock()
        redis.set = AsyncMock()

        await verify_otp(_PHONE, _OTP, redis)
        assert redis.delete.await_count == 2


class TestRotateRefreshToken:
    @pytest.mark.asyncio
    async def test_valid_token_returns_new_pair(self):
        from app.services.auth_service import rotate_refresh_token

        payload = json.dumps({"sub": "abc", "role": "reporter", "tier": 1})
        redis = AsyncMock()
        redis.getdel = AsyncMock(return_value=payload)
        redis.set = AsyncMock()

        access, refresh = await rotate_refresh_token("old-token", redis)
        assert isinstance(access, str)
        assert isinstance(refresh, str)

    @pytest.mark.asyncio
    async def test_invalid_token_raises(self):
        from app.services.auth_service import InvalidTokenError, rotate_refresh_token

        redis = AsyncMock()
        redis.getdel = AsyncMock(return_value=None)

        with pytest.raises(InvalidTokenError):
            await rotate_refresh_token("bad-token", redis)

    @pytest.mark.asyncio
    async def test_old_token_consumed_atomically_with_getdel(self):
        """audit M-6: rotation must read+delete in one atomic GETDEL so two
        concurrent refreshes of the same token cannot both succeed."""
        from app.services.auth_service import rotate_refresh_token

        payload = json.dumps({"sub": "abc", "role": "reporter", "tier": 1})
        redis = AsyncMock()
        redis.getdel = AsyncMock(return_value=payload)
        redis.get = AsyncMock()
        redis.delete = AsyncMock()
        redis.set = AsyncMock()

        await rotate_refresh_token("old-token", redis)
        redis.getdel.assert_awaited_once()
        redis.get.assert_not_awaited()
        redis.delete.assert_not_awaited()

    @staticmethod
    def _fake_redis():
        """In-memory stand-in; ``ttl`` records each key's expiry."""
        store, ttl = {}, {}

        async def _set(key, value, ex=None):
            store[key], ttl[key] = value, ex

        async def _getdel(key):
            return store.pop(key, None)

        redis = AsyncMock()
        redis.set = AsyncMock(side_effect=_set)
        redis.getdel = AsyncMock(side_effect=_getdel)
        return redis, store, ttl

    @pytest.mark.asyncio
    async def test_old_token_works_once_more_in_grace_period(self):
        """The reply to a rotation can be lost on a weak connection."""
        from app.services.auth_service import (
            InvalidTokenError,
            _refresh_grace_key,
            _refresh_key,
            decode_access_token,
            rotate_refresh_token,
        )

        redis, store, ttl = self._fake_redis()
        store[_refresh_key("old")] = json.dumps(
            {"sub": "abc", "role": "reporter", "tier": 1}
        )

        _, first = await rotate_refresh_token("old", redis)
        assert ttl[_refresh_grace_key("old")] == 60

        access, second = await rotate_refresh_token("old", redis)
        assert decode_access_token(access)["sub"] == "abc"
        assert second != first

        with pytest.raises(InvalidTokenError):
            await rotate_refresh_token("old", redis)

    @pytest.mark.asyncio
    async def test_grace_period_can_be_turned_off(self, monkeypatch):
        from app.services import auth_service

        monkeypatch.setattr(auth_service.settings, "REFRESH_TOKEN_GRACE_SECONDS", 0)
        redis, store, _ = self._fake_redis()
        store[auth_service._refresh_key("old")] = json.dumps(
            {"sub": "abc", "role": "reporter", "tier": 1}
        )

        await auth_service.rotate_refresh_token("old", redis)
        with pytest.raises(auth_service.InvalidTokenError):
            await auth_service.rotate_refresh_token("old", redis)


class TestLogout:
    @pytest.mark.asyncio
    async def test_adds_jti_to_denylist(self):
        from app.services.auth_service import Role, _build_access_token, logout

        token = _build_access_token(sub="abc", role=Role.reporter)
        redis = AsyncMock()
        redis.set = AsyncMock()

        await logout(token, redis)
        redis.set.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_token_raises(self):
        from app.services.auth_service import InvalidTokenError, logout

        redis = AsyncMock()
        with pytest.raises(InvalidTokenError):
            await logout("bad.token.here", redis)


class TestVerifyAccessToken:
    @pytest.mark.asyncio
    async def test_valid_token_returns_payload(self):
        from app.services.auth_service import (
            Role,
            _build_access_token,
            verify_access_token,
        )

        token = _build_access_token(sub="abc", role=Role.analyst)
        redis = AsyncMock()
        redis.exists = AsyncMock(return_value=0)

        payload = await verify_access_token(token, redis)
        assert payload["sub"] == "abc"

    @pytest.mark.asyncio
    async def test_denylisted_token_raises(self):
        from app.services.auth_service import (
            InvalidTokenError,
            Role,
            _build_access_token,
            verify_access_token,
        )

        token = _build_access_token(sub="abc", role=Role.analyst)
        redis = AsyncMock()
        redis.exists = AsyncMock(return_value=1)

        with pytest.raises(InvalidTokenError):
            await verify_access_token(token, redis)


class TestIssueAnalystToken:
    @pytest.mark.asyncio
    async def test_returns_token_pair(self):
        from app.services.auth_service import Role, issue_analyst_token

        redis = AsyncMock()
        redis.set = AsyncMock()

        access, refresh = await issue_analyst_token(_EMAIL, Role.analyst, redis)
        assert isinstance(access, str)
        assert isinstance(refresh, str)

    @pytest.mark.asyncio
    async def test_role_embedded_in_access_token(self):
        from app.services.auth_service import (
            Role,
            decode_access_token,
            issue_analyst_token,
        )

        redis = AsyncMock()
        redis.set = AsyncMock()

        access, _ = await issue_analyst_token(_EMAIL, Role.admin, redis)
        payload = decode_access_token(access)
        assert payload["role"] == "admin"

    @pytest.mark.asyncio
    async def test_reporter_role_raises(self):
        from app.services.auth_service import Role, issue_analyst_token

        redis = AsyncMock()
        with pytest.raises(ValueError):
            await issue_analyst_token(_EMAIL, Role.reporter, redis)

    @pytest.mark.asyncio
    async def test_email_not_in_access_token(self):
        from app.services.auth_service import (
            Role,
            decode_access_token,
            issue_analyst_token,
        )

        redis = AsyncMock()
        redis.set = AsyncMock()

        access, _ = await issue_analyst_token(_EMAIL, Role.analyst, redis)
        payload = decode_access_token(access)
        assert _EMAIL not in str(payload)


# ===========================================================================
# SMS gateway tests
# ===========================================================================


class TestConsoleSMSGateway:
    def test_send_otp_does_not_raise(self, capsys):
        from app.services.sms import ConsoleSMSGateway

        gw = ConsoleSMSGateway()
        gw.send_otp(_PHONE, "123456")
        out = capsys.readouterr().out
        assert "123456" in out

    def test_phone_not_in_output(self, capsys):
        from app.services.sms import ConsoleSMSGateway

        gw = ConsoleSMSGateway()
        gw.send_otp(_PHONE, "123456")
        out = capsys.readouterr().out
        assert _PHONE not in out

    def test_satisfies_protocol(self):
        from app.services.sms import ConsoleSMSGateway, SMSGateway

        assert isinstance(ConsoleSMSGateway(), SMSGateway)


class TestAfricasTalkingSMSGateway:
    def test_raises_if_no_credentials(self):
        from app.services.sms import AfricasTalkingSMSGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = ""
            mock_settings.AFRICASTALKING_USERNAME = ""
            with pytest.raises(SMSDeliveryError):
                AfricasTalkingSMSGateway()

    def test_send_otp_raises_on_http_error(self):
        import httpx

        from app.services.sms import AfricasTalkingSMSGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = "key"
            mock_settings.AFRICASTALKING_USERNAME = "user"
            gw = AfricasTalkingSMSGateway()

        with patch("httpx.post") as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
                "error",
                request=MagicMock(),
                response=MagicMock(status_code=500, text="err"),
            )
            mock_post.return_value = mock_response
            with pytest.raises(SMSDeliveryError):
                gw.send_otp(_PHONE, "123456")

    def test_send_otp_raises_on_network_error(self):
        import httpx

        from app.services.sms import AfricasTalkingSMSGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = "key"
            mock_settings.AFRICASTALKING_USERNAME = "user"
            gw = AfricasTalkingSMSGateway()

        with patch("httpx.post", side_effect=httpx.RequestError("network fail")):
            with pytest.raises(SMSDeliveryError):
                gw.send_otp(_PHONE, "123456")

    def test_send_otp_raises_on_empty_recipients(self):
        from app.services.sms import AfricasTalkingSMSGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = "key"
            mock_settings.AFRICASTALKING_USERNAME = "user"
            gw = AfricasTalkingSMSGateway()

        with patch("httpx.post") as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {"SMSMessageData": {"Recipients": []}}
            mock_post.return_value = mock_response
            with pytest.raises(SMSDeliveryError):
                gw.send_otp(_PHONE, "123456")

    def test_send_otp_success(self):
        from app.services.sms import AfricasTalkingSMSGateway

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = "key"
            mock_settings.AFRICASTALKING_USERNAME = "user"
            gw = AfricasTalkingSMSGateway()

        with patch("httpx.post") as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {
                "SMSMessageData": {"Recipients": [{"status": "Success"}]}
            }
            mock_post.return_value = mock_response
            gw.send_otp(_PHONE, "123456")  # should not raise

    def test_send_otp_raises_on_non_success_status(self):
        from app.services.sms import AfricasTalkingSMSGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as mock_settings:
            mock_settings.AFRICASTALKING_API_KEY = "key"
            mock_settings.AFRICASTALKING_USERNAME = "user"
            gw = AfricasTalkingSMSGateway()

        with patch("httpx.post") as mock_post:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json.return_value = {
                "SMSMessageData": {"Recipients": [{"status": "UserInBlacklist"}]}
            }
            mock_post.return_value = mock_response
            with pytest.raises(SMSDeliveryError, match="UserInBlacklist"):
                gw.send_otp(_PHONE, "123456")


class TestGetSmsGateway:
    def test_console_gateway(self):
        from app.services.sms import ConsoleSMSGateway, get_sms_gateway

        with patch("app.services.sms.settings") as s:
            s.SMS_GATEWAY = "console"
            gw = get_sms_gateway()
        assert isinstance(gw, ConsoleSMSGateway)

    def test_africastalking_gateway(self):
        from app.services.sms import AfricasTalkingSMSGateway, get_sms_gateway

        with patch("app.services.sms.settings") as s:
            s.SMS_GATEWAY = "africastalking"
            s.AFRICASTALKING_API_KEY = "key"
            s.AFRICASTALKING_USERNAME = "user"
            s.AFRICASTALKING_VOICE_ENABLED = False
            gw = get_sms_gateway()
        assert isinstance(gw, AfricasTalkingSMSGateway)

    def test_africastalking_gateway_with_voice_fallback(self):
        from app.services.sms import FallbackSMSGateway, get_sms_gateway

        with patch("app.services.sms.settings") as s:
            s.SMS_GATEWAY = "africastalking"
            s.AFRICASTALKING_API_KEY = "key"
            s.AFRICASTALKING_USERNAME = "user"
            s.AFRICASTALKING_VOICE_ENABLED = True
            s.AFRICASTALKING_VOICE_NUMBER = "+254711000000"
            s.APP_PUBLIC_URL = "http://localhost:8000"
            s.REDIS_URL = "redis://localhost:6379"
            with patch("app.services.sms.sync_redis") as mock_redis:
                mock_redis.from_url.return_value = MagicMock()
                gw = get_sms_gateway()
        assert isinstance(gw, FallbackSMSGateway)

    def test_unknown_gateway_raises(self):
        from app.services.sms import get_sms_gateway

        with patch("app.services.sms.settings") as s:
            s.SMS_GATEWAY = "twilio"
            with pytest.raises(ValueError):
                get_sms_gateway()


# ===========================================================================
# AtVoiceGateway tests
# ===========================================================================


class TestAtVoiceGateway:
    def _make_gateway(self, mock_settings, mock_redis_module):
        mock_settings.AFRICASTALKING_API_KEY = "key"
        mock_settings.AFRICASTALKING_USERNAME = "user"
        mock_settings.AFRICASTALKING_VOICE_NUMBER = "+254711000000"
        mock_settings.APP_PUBLIC_URL = "http://localhost:8000"
        mock_settings.REDIS_URL = "redis://localhost:6379"
        mock_redis_module.from_url.return_value = MagicMock()
        from app.services.sms import AtVoiceGateway

        return AtVoiceGateway()

    def test_raises_if_voice_number_missing(self):
        from app.services.sms import AtVoiceGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as s:
            s.AFRICASTALKING_API_KEY = "key"
            s.AFRICASTALKING_USERNAME = "user"
            s.AFRICASTALKING_VOICE_NUMBER = ""
            s.APP_PUBLIC_URL = "http://localhost:8000"
            s.REDIS_URL = "redis://localhost:6379"
            with patch("app.services.sms.sync_redis"):
                with pytest.raises(
                    SMSDeliveryError, match="AFRICASTALKING_VOICE_NUMBER"
                ):
                    AtVoiceGateway()

    def test_raises_if_app_url_missing(self):
        from app.services.sms import AtVoiceGateway, SMSDeliveryError

        with patch("app.services.sms.settings") as s:
            s.AFRICASTALKING_API_KEY = "key"
            s.AFRICASTALKING_USERNAME = "user"
            s.AFRICASTALKING_VOICE_NUMBER = "+254711000000"
            s.APP_PUBLIC_URL = ""
            s.REDIS_URL = "redis://localhost:6379"
            with patch("app.services.sms.sync_redis"):
                with pytest.raises(SMSDeliveryError, match="APP_PUBLIC_URL"):
                    AtVoiceGateway()

    def test_send_otp_queues_call(self):
        import httpx  # noqa: F401

        with patch("app.services.sms.settings") as s:
            with patch("app.services.sms.sync_redis") as mock_redis_mod:
                gw = self._make_gateway(s, mock_redis_mod)
                # Capture the mock instance after _make_gateway sets it
                mock_redis_inst = mock_redis_mod.from_url.return_value

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"entries": [{"status": "Queued"}]}

        with patch("httpx.post", return_value=mock_resp):
            gw.send_otp("+254700000000", "123456")

        mock_redis_inst.setex.assert_called_once()
        key_arg = mock_redis_inst.setex.call_args[0][0]
        assert key_arg.startswith("voice_otp:")

    def test_send_otp_raises_on_http_error(self):
        import httpx

        from app.services.sms import SMSDeliveryError

        with patch("app.services.sms.settings") as s:
            with patch("app.services.sms.sync_redis") as mock_redis_mod:
                gw = self._make_gateway(s, mock_redis_mod)

        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error",
            request=MagicMock(),
            response=MagicMock(status_code=400, text="bad"),
        )
        with patch("httpx.post", return_value=mock_resp):
            with pytest.raises(SMSDeliveryError, match="HTTP 400"):
                gw.send_otp("+254700000000", "123456")

    def test_send_otp_raises_on_non_queued_status(self):
        from app.services.sms import SMSDeliveryError

        with patch("app.services.sms.settings") as s:
            with patch("app.services.sms.sync_redis") as mock_redis_mod:
                gw = self._make_gateway(s, mock_redis_mod)

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"entries": [{"status": "Failed"}]}

        with patch("httpx.post", return_value=mock_resp):
            with pytest.raises(SMSDeliveryError, match="Failed"):
                gw.send_otp("+254700000000", "123456")

    def test_send_otp_raises_on_empty_entries(self):
        from app.services.sms import SMSDeliveryError

        with patch("app.services.sms.settings") as s:
            with patch("app.services.sms.sync_redis") as mock_redis_mod:
                gw = self._make_gateway(s, mock_redis_mod)

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"entries": []}

        with patch("httpx.post", return_value=mock_resp):
            with pytest.raises(SMSDeliveryError, match="no call entries"):
                gw.send_otp("+254700000000", "123456")


# ===========================================================================
# FallbackSMSGateway tests
# ===========================================================================


class TestFallbackSMSGateway:
    def test_uses_primary_when_it_succeeds(self):
        from app.services.sms import FallbackSMSGateway

        primary = MagicMock()
        fallback = MagicMock()
        gw = FallbackSMSGateway(primary=primary, fallback=fallback)
        gw.send_otp("+254700000000", "123456")

        primary.send_otp.assert_called_once_with("+254700000000", "123456")
        fallback.send_otp.assert_not_called()

    def test_falls_back_when_primary_raises(self):
        from app.services.sms import FallbackSMSGateway, SMSDeliveryError

        primary = MagicMock()
        primary.send_otp.side_effect = SMSDeliveryError("carrier rejected")
        fallback = MagicMock()
        gw = FallbackSMSGateway(primary=primary, fallback=fallback)
        gw.send_otp("+254700000000", "123456")

        primary.send_otp.assert_called_once()
        fallback.send_otp.assert_called_once_with("+254700000000", "123456")

    def test_raises_if_both_fail(self):
        from app.services.sms import FallbackSMSGateway, SMSDeliveryError

        primary = MagicMock()
        primary.send_otp.side_effect = SMSDeliveryError("sms failed")
        fallback = MagicMock()
        fallback.send_otp.side_effect = SMSDeliveryError("voice failed")
        gw = FallbackSMSGateway(primary=primary, fallback=fallback)

        with pytest.raises(SMSDeliveryError, match="voice failed"):
            gw.send_otp("+254700000000", "123456")


# ===========================================================================
# Voice OTP callback route tests
# ===========================================================================


class TestVoiceOtpCallback:
    def _make_app(self):
        from fastapi import FastAPI

        from app.api.v1.routes.voice import router

        app = FastAPI()
        app.include_router(router)
        return app

    def test_returns_tts_actions_when_otp_found(self):
        from starlette.testclient import TestClient

        app = self._make_app()
        with TestClient(app) as client:
            with patch("app.api.v1.routes.voice.sync_redis") as mock_redis_mod:
                mock_r = MagicMock()
                mock_r.get.return_value = "483920"
                mock_redis_mod.from_url.return_value = mock_r
                with patch("app.api.v1.routes.voice.settings") as s:
                    s.REDIS_URL = "redis://localhost:6379"
                    resp = client.get("/voice/otp/test-session-id")

        assert resp.status_code == 200
        body = resp.json()
        assert "actions" in body
        assert body["actions"][0]["say"]["text"].startswith("Hello")
        assert "4" in body["actions"][0]["say"]["text"]

    def test_returns_404_when_session_expired(self):
        from starlette.testclient import TestClient

        app = self._make_app()
        with TestClient(app) as client:
            with patch("app.api.v1.routes.voice.sync_redis") as mock_redis_mod:
                mock_r = MagicMock()
                mock_r.get.return_value = None
                mock_redis_mod.from_url.return_value = mock_r
                with patch("app.api.v1.routes.voice.settings") as s:
                    s.REDIS_URL = "redis://localhost:6379"
                    resp = client.get("/voice/otp/expired-session-id")

        assert resp.status_code == 404


# ===========================================================================
# Auth route tests
# ===========================================================================


def _make_app():
    """Build a minimal FastAPI app with the auth router mounted."""
    from fastapi import FastAPI

    from app.api.v1.routes.auth import router
    from app.core.dependencies import get_db, get_redis

    app = FastAPI()

    async def override_redis():
        redis = AsyncMock()
        redis.get = AsyncMock(return_value=None)
        redis.set = AsyncMock(return_value=True)
        redis.delete = AsyncMock(return_value=1)
        redis.exists = AsyncMock(return_value=0)
        redis.incr = AsyncMock(return_value=1)
        redis.expire = AsyncMock(return_value=True)
        return redis

    async def override_db():
        yield AsyncMock()

    app.dependency_overrides[get_redis] = override_redis
    app.dependency_overrides[get_db] = override_db
    app.include_router(router, prefix="/api/v1")
    return app


class TestAnonymousEndpoint:
    def test_returns_session_token(self):
        client = TestClient(_make_app())
        resp = client.post("/api/v1/auth/anonymous")
        assert resp.status_code == 200
        assert "session_token" in resp.json()


class TestSendOtpEndpoint:
    def test_valid_phone_returns_200(self):
        app = _make_app()
        client = TestClient(app)

        with patch("app.api.v1.routes.auth.auth_service.send_otp", new=AsyncMock()):
            resp = client.post("/api/v1/auth/otp/send", json={"phone": _PHONE})

        assert resp.status_code == 200
        assert resp.json()["message"] == "OTP sent successfully."

    def test_invalid_phone_returns_422(self):
        client = TestClient(_make_app())
        resp = client.post("/api/v1/auth/otp/send", json={"phone": "not-a-phone"})
        assert resp.status_code == 422

    def test_sms_failure_returns_503(self):
        from app.services.sms import SMSDeliveryError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.send_otp",
            new=AsyncMock(side_effect=SMSDeliveryError("fail")),
        ):
            resp = client.post("/api/v1/auth/otp/send", json={"phone": _PHONE})

        assert resp.status_code == 503


class TestVerifyOtpEndpoint:
    def test_valid_otp_returns_tokens(self):
        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.verify_otp",
            new=AsyncMock(
                return_value=("access.token.here", "refresh-token", "reporter")
            ),
        ):
            resp = client.post(
                "/api/v1/auth/otp/verify",
                json={"phone": _PHONE, "otp": "123456"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "token" in data
        assert "refresh_token" in data

    def test_invalid_otp_returns_400(self):
        from app.services.auth_service import InvalidOTPError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.verify_otp",
            new=AsyncMock(side_effect=InvalidOTPError("bad otp")),
        ):
            resp = client.post(
                "/api/v1/auth/otp/verify",
                json={"phone": _PHONE, "otp": "000000"},
            )

        assert resp.status_code == 400

    def test_lockout_returns_429(self):
        from app.services.auth_service import OTPLockedOutError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.verify_otp",
            new=AsyncMock(side_effect=OTPLockedOutError("locked")),
        ):
            resp = client.post(
                "/api/v1/auth/otp/verify",
                json={"phone": _PHONE, "otp": "000000"},
            )

        assert resp.status_code == 429

    def test_otp_not_found_returns_400(self):
        from app.services.auth_service import OTPNotFoundError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.verify_otp",
            new=AsyncMock(side_effect=OTPNotFoundError("not found")),
        ):
            resp = client.post(
                "/api/v1/auth/otp/verify",
                json={"phone": _PHONE, "otp": "000000"},
            )

        assert resp.status_code == 400

    def test_short_otp_returns_422(self):
        client = TestClient(_make_app())
        resp = client.post(
            "/api/v1/auth/otp/verify",
            json={"phone": _PHONE, "otp": "123"},
        )
        assert resp.status_code == 422


class TestRefreshEndpoint:
    def test_valid_refresh_returns_new_tokens(self):
        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.rotate_refresh_token",
            new=AsyncMock(return_value=("new.access.token", "new-refresh")),
        ):
            resp = client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": "old-refresh-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert "token" in data
        assert "refresh_token" in data

    def test_invalid_refresh_returns_401(self):
        from app.services.auth_service import InvalidTokenError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.rotate_refresh_token",
            new=AsyncMock(side_effect=InvalidTokenError("bad")),
        ):
            resp = client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": "bad-token"},
            )

        assert resp.status_code == 401


class TestLogoutEndpoint:
    def _valid_bearer(self):
        from app.services.auth_service import Role, _build_access_token

        return _build_access_token(sub="abc", role=Role.reporter)

    def test_valid_token_returns_200(self):
        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.logout",
            new=AsyncMock(),
        ):
            resp = client.delete(
                "/api/v1/auth/logout",
                headers={"Authorization": "Bearer {}".format(self._valid_bearer())},
            )

        assert resp.status_code == 200

    def test_no_token_returns_401(self):
        client = TestClient(_make_app())
        resp = client.delete("/api/v1/auth/logout")
        assert resp.status_code == 401

    def test_invalid_token_returns_401(self):
        from app.services.auth_service import InvalidTokenError

        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.logout",
            new=AsyncMock(side_effect=InvalidTokenError("bad")),
        ):
            resp = client.delete(
                "/api/v1/auth/logout",
                headers={"Authorization": "Bearer bad.token.value"},
            )

        assert resp.status_code == 401

    def test_session_token_header_accepted(self):
        app = _make_app()
        client = TestClient(app)

        with patch(
            "app.api.v1.routes.auth.auth_service.logout",
            new=AsyncMock(),
        ):
            resp = client.delete(
                "/api/v1/auth/logout",
                headers={"X-Session-Token": self._valid_bearer()},
            )

        assert resp.status_code == 200


class TestGetCurrentUser:
    def _make_protected_app(self):
        from fastapi import Depends, FastAPI

        from app.api.v1.routes.auth import get_current_user
        from app.core.dependencies import get_redis

        app = FastAPI()

        async def override_redis():
            redis = AsyncMock()
            redis.exists = AsyncMock(return_value=0)
            return redis

        app.dependency_overrides[get_redis] = override_redis

        @app.get("/protected")
        async def protected(user=Depends(get_current_user)):
            return {"role": user["role"]}

        return app

    def test_valid_bearer_succeeds(self):
        from app.services.auth_service import Role, _build_access_token

        app = self._make_protected_app()
        client = TestClient(app)
        token = _build_access_token(sub="abc", role=Role.analyst)

        resp = client.get(
            "/protected", headers={"Authorization": "Bearer {}".format(token)}
        )
        assert resp.status_code == 200
        assert resp.json()["role"] == "analyst"

    def test_missing_token_returns_401(self):
        client = TestClient(self._make_protected_app())
        resp = client.get("/protected")
        assert resp.status_code == 401

    def test_invalid_token_returns_401(self):
        client = TestClient(self._make_protected_app())
        resp = client.get("/protected", headers={"Authorization": "Bearer bad.token"})
        assert resp.status_code == 401

    def test_session_token_header_works(self):
        from app.services.auth_service import Role, _build_access_token

        app = self._make_protected_app()
        client = TestClient(app)
        token = _build_access_token(sub="abc", role=Role.anonymous_reporter)

        resp = client.get("/protected", headers={"X-Session-Token": token})
        assert resp.status_code == 200


class TestRequireRole:
    def _make_role_app(self, *permitted_roles):
        from fastapi import Depends, FastAPI

        from app.api.v1.routes.auth import require_role
        from app.core.dependencies import get_redis

        app = FastAPI()

        async def override_redis():
            redis = AsyncMock()
            redis.exists = AsyncMock(return_value=0)
            return redis

        app.dependency_overrides[get_redis] = override_redis

        @app.get("/analyst-only")
        async def analyst_only(user=Depends(require_role(*permitted_roles))):
            return {"ok": True}

        return app

    def test_correct_role_allowed(self):
        from app.services.auth_service import Role, _build_access_token

        app = self._make_role_app(Role.analyst)
        client = TestClient(app)
        token = _build_access_token(sub="abc", role=Role.analyst)

        resp = client.get(
            "/analyst-only",
            headers={"Authorization": "Bearer {}".format(token)},
        )
        assert resp.status_code == 200

    def test_wrong_role_returns_403(self):
        from app.services.auth_service import Role, _build_access_token

        app = self._make_role_app(Role.admin)
        client = TestClient(app)
        token = _build_access_token(sub="abc", role=Role.reporter)

        resp = client.get(
            "/analyst-only",
            headers={"Authorization": "Bearer {}".format(token)},
        )
        assert resp.status_code == 403


class TestAuthErrorMapping:
    """Verify _auth_error_to_http maps every exception subclass correctly."""

    def test_lockout_maps_to_429(self):
        from app.api.v1.routes.auth import _auth_error_to_http
        from app.services.auth_service import OTPLockedOutError

        exc = _auth_error_to_http(OTPLockedOutError("locked"))
        assert exc.status_code == 429

    def test_otp_not_found_maps_to_400(self):
        from app.api.v1.routes.auth import _auth_error_to_http
        from app.services.auth_service import OTPNotFoundError

        exc = _auth_error_to_http(OTPNotFoundError("not found"))
        assert exc.status_code == 400

    def test_invalid_otp_maps_to_400(self):
        from app.api.v1.routes.auth import _auth_error_to_http
        from app.services.auth_service import InvalidOTPError

        exc = _auth_error_to_http(InvalidOTPError("bad"))
        assert exc.status_code == 400

    def test_invalid_token_maps_to_401(self):
        from app.api.v1.routes.auth import _auth_error_to_http
        from app.services.auth_service import InvalidTokenError

        exc = _auth_error_to_http(InvalidTokenError("bad token"))
        assert exc.status_code == 401

    def test_generic_auth_error_maps_to_401(self):
        from app.api.v1.routes.auth import _auth_error_to_http
        from app.services.auth_service import AuthError

        exc = _auth_error_to_http(AuthError("generic"))
        assert exc.status_code == 401
