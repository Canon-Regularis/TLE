"""Tests for tle.util.oauth module."""

import asyncio
import dataclasses
import logging
import time
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
import jwt
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from tle.util import codeforces_api as cf, oauth, shutdown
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


def held_user() -> cf.User:
    return MagicMock(spec=cf.User, handle='Fake_Coder')


class TestConfirmations:
    """Sign-ins that Codeforces sent back, waiting for an answer on the page."""

    def sent_back(self, store: OAuthStateStore, user_id: int = 1) -> str:
        """A sign-in by ``user_id`` that Codeforces sent back; its state."""
        state = store.create(user_id, 100)
        assert store.consume(state) is not None
        return state

    def test_a_held_sign_in_is_taken_once(self):
        store = OAuthStateStore()
        state = self.sent_back(store)
        user = held_user()

        token = store.hold(state, user)
        assert token is not None
        held = store.take(token)

        assert held is not None
        assert (held.pending.user_id, held.pending.guild_id, held.user) == (
            1,
            100,
            user,
        )
        assert store.take(token) is None

    def test_a_sign_in_is_held_once(self):
        store = OAuthStateStore()
        state = self.sent_back(store)

        assert store.hold(state, held_user()) is not None
        assert store.hold(state, held_user()) is None

    def test_only_a_sign_in_sent_back_is_held(self):
        store = OAuthStateStore()
        started = store.create(1, 100)

        assert store.hold(started, held_user()) is None
        assert store.hold('nonexistent', held_user()) is None

    def test_peek_leaves_it_waiting(self):
        store = OAuthStateStore()
        token = store.hold(self.sent_back(store), held_user())
        assert token is not None

        assert store.peek(token) is not None
        assert store.take(token) is not None
        assert store.peek(token) is None

    def test_an_unknown_token_takes_nothing(self):
        assert OAuthStateStore().take('nonexistent') is None

    def test_a_sign_in_waits_5_minutes_from_when_it_is_held(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(oauth, 'time', MagicMock(monotonic=lambda: clock[0]))
        store = OAuthStateStore()
        # Held nearly 5 minutes after Codeforces sent it back, as when
        # Codeforces is slow to check it.
        first, second = self.sent_back(store), self.sent_back(store)
        clock[0] += 299
        kept = store.hold(first, held_user())
        lost = store.hold(second, held_user())
        assert kept is not None and lost is not None

        clock[0] += 299
        assert store.take(kept) is not None
        clock[0] += 2
        assert store.take(lost) is None

    def test_revoke_reaches_a_sign_in_while_codeforces_is_asked(self):
        # A new /handle identify while the callback waits on Codeforces: the
        # old sign-in must not show its page after all.
        store = OAuthStateStore()
        state = self.sent_back(store)

        store.revoke(1)

        assert store.hold(state, held_user()) is None

    def test_revoke_forgets_the_users_held_sign_ins_alone(self):
        store = OAuthStateStore()
        mine = store.hold(self.sent_back(store, 1), held_user())
        theirs = store.hold(self.sent_back(store, 2), held_user())
        assert mine is not None and theirs is not None

        store.revoke(1)

        assert store.take(mine) is None
        assert store.take(theirs) is not None

    def test_expired_held_sign_ins_are_pruned(self):
        store = OAuthStateStore()
        token = store.hold(self.sent_back(store), held_user())
        assert token is not None
        store._confirmations[token].created_at = time.monotonic() - 600

        store.create(2, 100)

        assert token not in store._confirmations

    def test_a_sign_in_stuck_with_codeforces_is_pruned_from_being_sent_back(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        # Signed in late, then Codeforces slow: still held. Only a callback
        # that never finished is dropped.
        clock = [1000.0]
        monkeypatch.setattr(oauth, 'time', MagicMock(monotonic=lambda: clock[0]))
        store = OAuthStateStore()
        state = store.create(1, 100)
        clock[0] += 299
        assert store.consume(state) is not None

        clock[0] += oauth._EXCHANGE_TTL
        store.create(2, 100)
        kept = state in store._exchanging
        clock[0] += 1
        store.create(2, 100)

        assert kept
        assert state not in store._exchanging

    def test_released_sign_ins_are_held_no_more(self):
        store = OAuthStateStore()
        state = self.sent_back(store)

        store.release(state)
        store.release(state)  # twice is harmless

        assert store._exchanging == {}
        assert store.hold(state, held_user()) is None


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


class TestDecodeIdTokenTimes:
    """A token without its times could be replayed for ever."""

    @pytest.mark.parametrize('missing', ['exp', 'iat'])
    def test_a_token_without_its_times_is_refused(self, missing):
        claims = {
            'sub': '12345',
            'iss': 'https://codeforces.com',
            'aud': 'my_client',
            'exp': time.time() + 300,
            'iat': time.time(),
            'handle': 'tourist',
        }
        del claims[missing]
        secret = 'a-test-secret-of-32-bytes-or-more'
        token = jwt.encode(claims, secret, algorithm='HS256')

        with pytest.raises(jwt.MissingRequiredClaimError) as refused:
            decode_id_token(token, secret, 'my_client')

        assert refused.value.claim == missing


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
    @staticmethod
    def server(cleanup=None, close=None):
        server = OAuthServer(MagicMock(), OAuthStateStore(), port=0)
        server._runner = MagicMock()
        server._runner.cleanup = cleanup or AsyncMock()
        server._session = MagicMock()
        server._session.close = close or AsyncMock()
        return server

    @staticmethod
    def errors(caplog):
        return [
            (r.getMessage(), r.exc_info is not None)
            for r in caplog.records
            if r.name == 'tle.util.oauth' and r.levelno >= logging.ERROR
        ]

    async def test_it_stops_the_server_then_closes_the_session(self, caplog):
        order = []
        server = self.server(
            cleanup=AsyncMock(side_effect=lambda: order.append('server')),
            close=AsyncMock(side_effect=lambda: order.append('session')),
        )

        assert await server.stop() is True

        assert order == ['server', 'session']
        assert self.errors(caplog) == []

    async def test_a_server_never_started_stops_at_once(self):
        server = OAuthServer(MagicMock(), OAuthStateStore(), port=0)

        assert await server.stop() is True

    async def test_the_session_closes_even_if_the_server_fails_to(self, caplog):
        server = self.server(cleanup=AsyncMock(side_effect=OSError('port busy')))

        assert await server.stop() is False

        server._session.close.assert_awaited_once_with()
        assert self.errors(caplog) == [
            ('OAuth server: could not stop the server', True)
        ]

    async def test_the_session_closes_even_while_the_server_is_stopping(
        self, monkeypatch, caplog
    ):
        # A callback in progress can hold the server up.
        monkeypatch.setattr(oauth, 'SERVER_STOP_TIME_LIMIT', 0.05)
        stuck = asyncio.Event()
        server = self.server(cleanup=AsyncMock(side_effect=stuck.wait))

        assert await asyncio.wait_for(server.stop(), 5) is False

        server._session.close.assert_awaited_once_with()
        assert self.errors(caplog) == [
            ('OAuth server: could not stop the server within 0.05 seconds', False)
        ]
        stuck.set()

    async def test_a_session_that_fails_to_close_is_logged(self, caplog):
        server = self.server(close=AsyncMock(side_effect=RuntimeError('boom')))

        assert await server.stop() is False

        server._runner.cleanup.assert_awaited_once_with()
        assert self.errors(caplog) == [
            ('OAuth server: could not close its HTTP session', True)
        ]

    def test_both_steps_fit_in_the_time_the_bot_gives_it(self):
        # The bot gives stop() shutdown.STEP_TIME_LIMIT (see tle.__main__).
        assert (
            oauth.SERVER_STOP_TIME_LIMIT + oauth.SESSION_CLOSE_TIME_LIMIT
            < shutdown.STEP_TIME_LIMIT
        )
