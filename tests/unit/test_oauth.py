"""Tests for tle.util.oauth module."""

import asyncio
import dataclasses
import time
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
import jwt
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from tle.util import codeforces_api as cf
from tle.util.oauth import (
    OAuthPending,
    OAuthServer,
    OAuthStateStore,
    _describe,
    build_auth_url,
    decode_id_token,
    exchange_code,
)


class TestOAuthStateStore:
    def test_create_returns_unique_states(self):
        store = OAuthStateStore()
        s1 = store.create(1, 100)
        s2 = store.create(2, 100)
        assert s1 != s2

    def test_consume_returns_pending_and_removes(self):
        store = OAuthStateStore()
        state = store.create(1, 100)
        pending = store.consume(state)
        assert pending is not None
        assert pending.user_id == 1
        assert pending.guild_id == 100
        # Started by the prefix command, whose member hears by direct message.
        assert pending.interaction is None
        # Second consume returns None (single-use)
        assert store.consume(state) is None

    def test_a_slash_commands_interaction_is_kept_to_answer_through(self):
        store = OAuthStateStore()
        interaction = MagicMock(spec=discord.Interaction)

        pending = store.consume(store.create(1, 100, interaction=interaction))

        assert pending is not None
        assert pending.interaction is interaction

    def test_a_pending_sign_in_keeps_no_channel(self):
        # The member hears how it went privately, never in a channel.
        fields = {field.name for field in dataclasses.fields(OAuthPending)}

        assert fields == {'user_id', 'guild_id', 'interaction', 'created_at'}

    def test_consume_invalid_state_returns_none(self):
        store = OAuthStateStore()
        assert store.consume('nonexistent') is None

    def test_expired_state_returns_none(self):
        store = OAuthStateStore()
        state = store.create(1, 100)
        # Manually expire the entry
        store._pending[state].created_at = time.monotonic() - 600
        assert store.consume(state) is None

    def test_has_pending(self):
        store = OAuthStateStore()
        assert not store.has_pending(1)
        store.create(1, 100)
        assert store.has_pending(1)
        assert not store.has_pending(2)

    def test_has_pending_false_after_consume(self):
        store = OAuthStateStore()
        state = store.create(1, 100)
        store.consume(state)
        assert not store.has_pending(1)

    def test_revoke_invalidates_old_state(self):
        store = OAuthStateStore()
        old_state = store.create(1, 100)
        store.revoke(1)
        assert store.consume(old_state) is None
        assert not store.has_pending(1)

    def test_revoke_does_not_affect_other_users(self):
        store = OAuthStateStore()
        store.create(1, 100)
        state2 = store.create(2, 100)
        store.revoke(1)
        assert not store.has_pending(1)
        assert store.consume(state2) is not None

    def test_prune_removes_expired(self):
        store = OAuthStateStore()
        state = store.create(1, 100)
        store._pending[state].created_at = time.monotonic() - 600
        # Creating another entry triggers prune
        store.create(2, 100)
        assert state not in store._pending


class TestBuildAuthUrl:
    def test_contains_required_params(self):
        url = build_auth_url('my_client', 'https://example.com/callback', 'abc123')
        parsed = urlparse(url)
        params = parse_qs(parsed.query)
        assert params['response_type'] == ['code']
        assert params['client_id'] == ['my_client']
        assert params['redirect_uri'] == ['https://example.com/callback']
        assert params['scope'] == ['openid']
        assert params['state'] == ['abc123']

    def test_base_url(self):
        url = build_auth_url('id', 'https://example.com/cb', 'state')
        assert url.startswith('https://codeforces.com/oauth/authorize?')


class TestDecodeIdToken:
    def _make_token(self, claims, secret='my_secret'):
        return jwt.encode(claims, secret, algorithm='HS256')

    def test_valid_token(self):
        token = self._make_token(
            {
                'sub': '12345',
                'iss': 'https://codeforces.com',
                'aud': 'my_client',
                'exp': time.time() + 300,
                'iat': time.time(),
                'handle': 'tourist',
            }
        )
        claims = decode_id_token(token, 'my_secret', 'my_client')
        assert claims['handle'] == 'tourist'
        assert claims['iss'] == 'https://codeforces.com'

    def test_expired_token_rejected(self):
        token = self._make_token(
            {
                'sub': '12345',
                'iss': 'https://codeforces.com',
                'aud': 'my_client',
                'exp': time.time() - 300,
                'iat': time.time() - 600,
                'handle': 'tourist',
            }
        )
        with pytest.raises(jwt.ExpiredSignatureError):
            decode_id_token(token, 'my_secret', 'my_client')

    def test_wrong_audience_rejected(self):
        token = self._make_token(
            {
                'sub': '12345',
                'iss': 'https://codeforces.com',
                'aud': 'wrong_client',
                'exp': time.time() + 300,
                'iat': time.time(),
                'handle': 'tourist',
            }
        )
        with pytest.raises(jwt.InvalidAudienceError):
            decode_id_token(token, 'my_secret', 'my_client')

    def test_wrong_issuer_rejected(self):
        token = self._make_token(
            {
                'sub': '12345',
                'iss': 'https://evil.com',
                'aud': 'my_client',
                'exp': time.time() + 300,
                'iat': time.time(),
                'handle': 'tourist',
            }
        )
        with pytest.raises(jwt.InvalidIssuerError):
            decode_id_token(token, 'my_secret', 'my_client')


class TestExchangeCode:
    @pytest.mark.asyncio
    async def test_successful_exchange(self):
        expected = {'id_token': 'abc', 'access_token': 'xyz'}
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value=expected)
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=mock_resp)

        result = await exchange_code('code123', 'cid', 'csecret', 'https://cb', session)
        assert result == expected
        session.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_response_raises(self):
        mock_resp = AsyncMock()
        mock_resp.status = 400
        mock_resp.json = AsyncMock(return_value={'error': 'invalid_grant'})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(ValueError, match='Token exchange failed'):
            await exchange_code('bad', 'cid', 'csecret', 'https://cb', session)


class TestDescribe:
    """How the callback logs Codeforces failing: the error's type and text."""

    def test_an_error_is_its_type_and_text(self):
        assert _describe(cf.ClientError()) == (
            'ClientError: Error connecting to Codeforces API'
        )

    def test_a_timeout_without_text_is_its_type(self):
        assert _describe(asyncio.TimeoutError()) == 'TimeoutError'

    def test_an_aiohttp_error_leaves_out_the_headers(self):
        # Its repr holds the headers of the request and of the answer, and
        # their cookies with them.
        url = URL('https://codeforces.com/oauth/token')
        cookie = CIMultiDictProxy(CIMultiDict(Cookie='JSESSIONID=1'))
        request = aiohttp.RequestInfo(url, 'POST', cookie, url)
        set_cookie = CIMultiDictProxy(CIMultiDict({'Set-Cookie': '__cf_bm=2'}))
        error = aiohttp.ContentTypeError(
            request,
            (),
            status=502,
            message='Attempt to decode JSON with unexpected mimetype: text/html',
            headers=set_cookie,
        )

        assert _describe(error) == (
            "ContentTypeError: 502, message='Attempt to decode JSON with unexpected"
            " mimetype: text/html', url='https://codeforces.com/oauth/token'"
        )


class TestOAuthServerStop:
    async def test_the_session_closes_even_if_the_server_fails_to(self):
        server = OAuthServer(MagicMock(), OAuthStateStore(), port=0)
        server._runner = MagicMock()
        server._runner.cleanup = AsyncMock(side_effect=OSError('port busy'))
        server._session = MagicMock()
        server._session.close = AsyncMock()

        with pytest.raises(OSError):
            await server.stop()

        server._session.close.assert_awaited_once_with()
