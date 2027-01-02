"""Component tests for tle.kcpc.core.http, against a real local aiohttp server.

Time is virtual: ``InstantClock`` records every sleep and returns at once, so
backoff, Retry-After and pacing waits are asserted exactly, without waiting.
"""

import asyncio
import gzip
import logging
import socket
import sys
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import format_datetime
from typing import Any, Protocol, TypeAlias

import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict, CIMultiDictProxy

from tle.kcpc.core import http
from tle.kcpc.core.clock import UTC, FakeClock
from tle.kcpc.core.errors import ExternalServiceError
from tle.kcpc.core.http import (
    DEFAULT_POLICIES,
    DEFAULT_POLICY,
    HostPolicy,
    HttpClient,
    HttpResponse,
    RateLimiter,
)

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
USER_AGENT = 'KCPC-bot-tests (+https://example.com)'
LOCAL_HOST = '127.0.0.1'
HTTP_LOGGER = 'tle.kcpc.core.http'
MIB = 1024 * 1024

# No pacing, so the only sleeps a test sees are the waits between attempts.
UNPACED = HostPolicy()
# The same, for a test server that redirects to itself over plain HTTP.
LOCAL = HostPolicy(local=True)

REFUSED = 'Site redirected the bot to a site it does not read.'
CANT_FOLLOW = "Site redirected the bot in a way it can't follow."


def elapsed(clock: FakeClock) -> float:
    """Virtual seconds since T0."""
    return (clock.now() - T0).total_seconds()


def http_date(when: datetime) -> str:
    return format_datetime(when, usegmt=True)


class InstantClock(FakeClock):
    """A FakeClock whose ``sleep`` returns at once, moving virtual time on.

    Every requested sleep is recorded in ``sleeps``.
    """

    def __init__(self) -> None:
        super().__init__(T0, io_grace=0)
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await self.advance(max(0.0, seconds))


Handler: TypeAlias = Callable[[web.Request], Awaitable[web.StreamResponse]]
# A scripted reply: a bare status, a text body (sent as a 200), a ready-made
# response, or a handler for anything more unusual.
Reply: TypeAlias = int | str | web.StreamResponse | Handler


@dataclass(frozen=True)
class SeenRequest:
    """A request as the site received it."""

    path: str
    query: dict[str, str]
    headers: CIMultiDictProxy[str]
    at: float  # virtual seconds since T0


class FakeSite:
    """A local HTTP server that answers each GET with the next scripted reply.

    Once the script runs out it answers 200 with an empty body.
    """

    def __init__(self, clock: FakeClock) -> None:
        self.requests: list[SeenRequest] = []
        self._clock = clock
        self._replies: deque[Reply] = deque()
        app = web.Application()
        app.router.add_get('/{path:.*}', self._handle)
        self._server = TestServer(app, host=LOCAL_HOST)

    def script(self, *replies: Reply) -> None:
        self._replies.extend(replies)

    def url(self, path: str = '/') -> str:
        return str(self._server.make_url(path))

    @property
    def port(self) -> int:
        assert self._server.port is not None
        return self._server.port

    async def start(self) -> None:
        await self._server.start_server()

    async def close(self) -> None:
        await self._server.close()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(
            SeenRequest(
                path=request.path,
                query=dict(request.query),
                headers=request.headers,
                at=elapsed(self._clock),
            )
        )
        reply = self._replies.popleft() if self._replies else 200
        if isinstance(reply, int):
            return web.Response(status=reply)
        if isinstance(reply, str):
            return web.Response(text=reply)
        if isinstance(reply, web.StreamResponse):
            return reply
        return await reply(request)


async def stall(request: web.Request) -> web.StreamResponse:
    """Never answer. The client times out, and TestServer then cancels this."""
    await asyncio.Event().wait()
    raise AssertionError('unreachable')


async def disconnect(request: web.Request) -> web.StreamResponse:
    """Drop the connection without answering."""
    assert request.transport is not None
    request.transport.close()
    return web.Response()  # never sent: the connection is already gone


def redirect(location: str, status: int = 302) -> web.Response:
    return web.Response(status=status, headers={'Location': location})


class FakeResolver(AbstractResolver):
    """Resolves the names it is given to the addresses it is given."""

    def __init__(self, names: Mapping[str, list[str]]) -> None:
        self.names = names
        self.closed = False

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        if host not in self.names:
            raise OSError(f'no such host: {host}')
        return [
            {
                'hostname': host,
                'host': address,
                'port': port,
                'family': socket.AF_INET6 if ':' in address else socket.AF_INET,
                'proto': 0,
                'flags': 0,
            }
            for address in self.names[host]
        ]

    async def close(self) -> None:
        self.closed = True


class ClientFactory(Protocol):
    def __call__(
        self,
        policy: HostPolicy = ...,
        *,
        timeout: float = ...,
        others: Mapping[str, HostPolicy] | None = ...,
        resolver: AbstractResolver | None = ...,
    ) -> HttpClient: ...


@pytest.fixture
def instant_clock() -> InstantClock:
    return InstantClock()


@pytest.fixture
async def site(instant_clock: InstantClock) -> AsyncIterator[FakeSite]:
    site = FakeSite(instant_clock)
    await site.start()
    yield site
    await site.close()


@pytest.fixture
async def make_client(instant_clock: InstantClock) -> AsyncIterator[ClientFactory]:
    """Builds clients whose policy for the local site is ``policy``, and for
    the hosts in ``others`` theirs.
    """
    clients: list[HttpClient] = []

    def make(
        policy: HostPolicy = UNPACED,
        *,
        timeout: float = 30.0,
        others: Mapping[str, HostPolicy] | None = None,
        resolver: AbstractResolver | None = None,
    ) -> HttpClient:
        client = HttpClient(
            user_agent=USER_AGENT,
            clock=instant_clock,
            policies={LOCAL_HOST: policy, **(others or {})},
            timeout=timeout,
            resolver=resolver,
        )
        clients.append(client)
        return client

    yield make
    for client in clients:
        await client.close()


def http_log_levels(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [record.levelno for record in caplog.records if record.name == HTTP_LOGGER]


def time_out(monkeypatch: pytest.MonkeyPatch, client: HttpClient, *calls: int) -> None:
    """Make these attempts of ``client``'s, counted from 1, time out at once
    without reaching the site; the others go ahead.

    A real timeout would race: under load, an attempt meant to go ahead could
    time out too.
    """
    send = client._send
    made = 0

    async def send_or_time_out(*args: Any, **kwargs: Any) -> Any:
        nonlocal made
        made += 1
        if made in calls:
            raise asyncio.TimeoutError()
        return await send(*args, **kwargs)

    monkeypatch.setattr(client, '_send', send_or_time_out)


class TestGet:
    async def test_a_long_error_is_logged_whole(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The log keeps all of it: only a status cuts an error to 500.
        caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
        client = make_client(HostPolicy(max_attempts=1))
        problem = 'x' * 600

        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise OSError(problem)

        monkeypatch.setattr(client, '_send', refuse)
        with pytest.raises(ExternalServiceError):
            await client.get(site.url('/down'), service='Site')

        assert http_messages(caplog) == [
            f'GET {site.url("/down")} failed after 1 attempt(s): OSError: {problem}'
        ]

    async def test_sends_the_user_agent(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script('hello')
        response = await make_client().get(site.url('/page'))
        assert (response.status, response.body) == (200, b'hello')
        assert site.requests[0].headers['User-Agent'] == USER_AGENT

    async def test_get_json(self, site: FakeSite, make_client: ClientFactory) -> None:
        site.script(web.json_response({'contests': [1, 2]}))
        assert await make_client().get_json(site.url()) == {'contests': [1, 2]}

    async def test_get_text_decodes_with_the_declared_charset(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(
            web.Response(
                body='Café'.encode('latin-1'),
                content_type='text/plain',
                charset='latin-1',
            )
        )
        assert await make_client().get_text(site.url()) == 'Café'

    async def test_get_json_rejects_a_body_that_is_not_json(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script('<html>Just a moment...</html>')
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get_json(site.url(), service='Codeforces')
        assert str(caught.value) == 'Codeforces returned an unexpected response.'
        assert caught.value.status == 200

    async def test_get_json_rejects_json_nested_too_deeply(
        self, site: FakeSite, make_client: ClientFactory, deep_json_overflows: None
    ) -> None:
        site.script(web.Response(body=b'[' * 100_000 + b']' * 100_000))
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get_json(site.url(), service='Codeforces')
        assert str(caught.value) == 'Codeforces returned an unexpected response.'
        assert isinstance(caught.value.__cause__, ValueError)

    async def test_get_text_ignores_a_charset_that_cannot_decode_text(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(
            web.Response(
                body='Café'.encode(),
                headers={'Content-Type': 'text/html; charset=base64'},
            )
        )
        assert await make_client().get_text(site.url()) == 'Café'

    async def test_sends_query_params(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        params = {'q': 'dp on trees', 'page': '2'}
        await make_client().get(site.url('/search'), params=params)
        assert site.requests[0].query == params

    async def test_response_has_the_final_url_and_case_insensitive_headers(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(
            redirect('/final'),
            web.Response(text='done', headers={'X-Served-By': 'final'}),
        )
        response = await make_client(LOCAL).get(site.url('/start'))
        assert response.url == site.url('/final')
        assert response.headers['x-served-by'] == 'final'
        assert [request.path for request in site.requests] == ['/start', '/final']

    async def test_allow_status_returns_the_response(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(web.Response(status=404, text='no such user'))
        response = await make_client().get(site.url(), allow_status={404})
        assert (response.status, response.text()) == (404, 'no such user')
        assert instant_clock.sleeps == []

    async def test_allow_status_wins_over_retrying(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(503)
        response = await make_client().get(site.url(), allow_status=[503])
        assert response.status == 503
        assert len(site.requests) == 1

    @pytest.mark.parametrize(
        'url',
        [
            'ftp://example.com/file',
            'example.com/page',
            '/relative/path',
            'https:///no-host',
        ],
    )
    async def test_rejects_urls_that_are_not_absolute_http(
        self, make_client: ClientFactory, url: str
    ) -> None:
        with pytest.raises(ValueError, match='absolute http'):
            await make_client().get(url)


class TestRetries:
    async def test_server_errors_are_retried_with_backoff(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(503, 503, web.json_response({'ok': True}))
        assert await make_client().get_json(site.url()) == {'ok': True}
        assert len(site.requests) == 3
        first, second = instant_clock.sleeps
        assert 1.0 <= first <= 1.25  # backoff_base, plus up to 25% jitter
        assert 2.0 <= second <= 2.5

    async def test_backoff_doubles_up_to_the_cap(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(500, 500, 500, 500, 'ok')
        policy = HostPolicy(max_attempts=5, backoff_base=10.0, backoff_cap=35.0)
        await make_client(policy).get(site.url())
        first, second, third, fourth = instant_clock.sleeps
        assert 10.0 <= first <= 12.5
        assert 20.0 <= second <= 25.0
        assert third == fourth == 35.0  # 40 s and 80 s before the cap

    @pytest.mark.parametrize('status', [429, 500, 502, 503, 504])
    async def test_retryable_statuses(
        self, site: FakeSite, make_client: ClientFactory, status: int
    ) -> None:
        site.script(status, 'ok')
        assert await make_client().get_text(site.url()) == 'ok'
        assert len(site.requests) == 2

    @pytest.mark.parametrize(
        ('status', 'retry_after', 'expected'),
        [
            pytest.param(429, '7', 7.0, id='seconds'),
            pytest.param(503, '2.5', 2.5, id='fractional-seconds'),
            pytest.param(503, http_date(T0 + timedelta(seconds=30)), 30.0, id='date'),
            pytest.param(503, http_date(T0 - timedelta(seconds=30)), 0.0, id='past'),
            pytest.param(503, '3600', 60.0, id='capped'),
            pytest.param(429, '60', 60.0, id='longest-pause-waited-out'),
        ],
    )
    async def test_retry_after_is_honoured(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        status: int,
        retry_after: str,
        expected: float,
    ) -> None:
        site.script(
            web.Response(status=status, headers={'Retry-After': retry_after}), 'ok'
        )
        assert await make_client().get_text(site.url()) == 'ok'
        assert instant_clock.sleeps == [expected]
        assert site.requests[1].at == expected

    @pytest.mark.parametrize(
        'retry_after',
        ['soon', '-5', 'nan', 'inf', '1_000', 'Wed, 21 Oct 99999999999999 07:28 GMT'],
    )
    async def test_unusable_retry_after_falls_back_to_backoff(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        retry_after: str,
    ) -> None:
        site.script(
            web.Response(status=429, headers={'Retry-After': retry_after}), 'ok'
        )
        assert await make_client().get_text(site.url()) == 'ok'
        [wait] = instant_clock.sleeps
        assert 1.0 <= wait <= 1.25

    @pytest.mark.parametrize('status', [304, 400, 401, 403, 404, 410])
    async def test_other_statuses_fail_at_once(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        status: int,
    ) -> None:
        site.script(status)
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get(site.url('/users/ghost'), service='AtCoder')
        assert caught.value.service == 'AtCoder'
        assert caught.value.status == status
        assert str(caught.value) == f'AtCoder returned an error (HTTP {status}).'
        assert len(site.requests) == 1
        assert instant_clock.sleeps == []

    async def test_service_defaults_to_the_host(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(404)
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get(site.url())
        assert caught.value.service == LOCAL_HOST
        assert str(caught.value) == f'{LOCAL_HOST} returned an error (HTTP 404).'

    async def test_gives_up_after_max_attempts(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(500, 502, 503)
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get(site.url(), service='Luma')
        assert caught.value.service == 'Luma'
        assert caught.value.status == 503
        assert (
            str(caught.value)
            == 'Luma is not responding right now. Please try again later.'
        )
        assert len(site.requests) == 3
        assert len(instant_clock.sleeps) == 2  # no wait after the final attempt

    async def test_a_request_that_takes_too_long_times_out(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(stall)
        client = make_client(HostPolicy(max_attempts=1), timeout=0.1)
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(site.url())
        assert caught.value.status is None

    async def test_timeout_is_retried(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        site.script('ok')
        client = make_client()
        time_out(monkeypatch, client, 1)
        assert await client.get_text(site.url()) == 'ok'
        assert len(site.requests) == 1
        assert len(instant_clock.sleeps) == 1

    async def test_dropped_connection_is_retried(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(disconnect, 'ok')
        assert await make_client().get_text(site.url()) == 'ok'
        assert len(site.requests) == 2

    async def test_status_is_none_when_the_final_attempt_got_no_response(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        site.script(503)
        client = make_client(HostPolicy(max_attempts=2))
        time_out(monkeypatch, client, 2)
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(site.url())
        assert caught.value.status is None
        assert len(site.requests) == 1


async def chunked(request: web.Request) -> web.StreamResponse:
    """1200 bytes in two chunks, with no Content-Length to go by."""
    response = web.StreamResponse()
    response.enable_chunked_encoding()
    await response.prepare(request)
    await response.write(b'x' * 600)
    await response.write(b'x' * 600)
    await response.write_eof()
    return response


async def promise_too_much(request: web.Request) -> web.StreamResponse:
    """Say 2000 bytes are coming, send 10, and stall: only a client that goes
    by the Content-Length alone gets an answer before it times out.
    """
    response = web.StreamResponse(headers={'Content-Length': '2000'})
    await response.prepare(request)
    await response.write(b'x' * 10)
    await asyncio.Event().wait()
    raise AssertionError('unreachable')


def gzipped(body: bytes) -> web.Response:
    """``body``, compressed, with no Content-Length: only its size once
    decompressed can tell how large it is.
    """
    response = web.Response(
        body=gzip.compress(body), headers={'Content-Encoding': 'gzip'}
    )
    response.enable_chunked_encoding()
    return response


class TestBodies:
    @pytest.mark.parametrize(
        'reply',
        [
            pytest.param(web.Response(body=b'x' * 1001), id='content-length'),
            pytest.param(chunked, id='chunked'),
            pytest.param(promise_too_much, id='content-length-alone'),
            # About 1 KB on the wire, 1 MiB once decompressed.
            pytest.param(gzipped(b'\0' * MIB), id='gzip'),
            # Under the limit on the wire, over it once decompressed.
            pytest.param(gzipped(b'x' * 1001), id='gzip-just-over'),
        ],
    )
    async def test_a_body_over_the_limit_is_refused_and_not_retried(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
        reply: Reply,
    ) -> None:
        caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
        site.script(reply)
        client = make_client(HostPolicy(max_body_bytes=1000), timeout=5)
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(site.url('/big'), service='Site')
        assert str(caught.value) == 'Site sent an answer too large to read.'
        assert caught.value.status == 200
        assert len(site.requests) == 1
        assert instant_clock.sleeps == []
        [record] = [r for r in caplog.records if r.name == HTTP_LOGGER]
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f'GET {site.url("/big")} failed: the answer is over 1000 bytes'
        )

    @pytest.mark.parametrize(
        'reply',
        [
            pytest.param(web.Response(body=b'x' * 1000), id='plain'),
            pytest.param(gzipped(b'x' * 1000), id='gzip'),
        ],
    )
    async def test_a_body_at_the_limit_is_read(
        self, site: FakeSite, make_client: ClientFactory, reply: Reply
    ) -> None:
        site.script(reply)
        client = make_client(HostPolicy(max_body_bytes=1000))
        assert (await client.get(site.url())).body == b'x' * 1000

    async def test_the_limit_is_the_host_s_own(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        # The default policy's 2 MiB doesn't apply to a host with a policy.
        site.script(web.Response(body=b'x' * (3 * MIB)))
        client = make_client(HostPolicy(max_body_bytes=4 * MIB))
        assert len((await client.get(site.url())).body) == 3 * MIB


def other_host(site: FakeSite, path: str = '/', *, scheme: str = 'http') -> str:
    """``path`` on the site, by the name the fake resolver knows it by."""
    return f'{scheme}://other.test:{site.port}{path}'


def other_host_resolver() -> FakeResolver:
    return FakeResolver({'other.test': [LOCAL_HOST]})


def http_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == HTTP_LOGGER]


class TestRedirects:
    async def test_to_another_known_host_with_its_own_policy(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        other = HostPolicy(min_interval=3.0, headers={'X-Policy': 'other'}, local=True)
        client = make_client(
            others={'other.test': other}, resolver=other_host_resolver()
        )
        site.script(redirect(other_host(site, '/there')), 'done')
        site.script(redirect(other_host(site, '/there')), 'again')
        auth = {'Authorization': 'Bearer secret'}
        response = await client.get(site.url('/here'), headers=auth)
        assert (response.url, response.text()) == (other_host(site, '/there'), 'done')
        assert (await client.get(site.url('/here'), headers=auth)).text() == 'again'
        here, there, *_ = site.requests
        assert here.headers['Authorization'] == 'Bearer secret'
        assert 'X-Policy' not in here.headers
        # The caller's headers stay with the caller's host; the other host's
        # policy brings its own.
        assert 'Authorization' not in there.headers
        assert there.headers['X-Policy'] == 'other'
        assert there.headers['User-Agent'] == USER_AGENT
        assert there.headers['Host'] == f'other.test:{site.port}'
        # Paced as the other host: its second request waits out min_interval.
        assert [r.at for r in site.requests] == [0.0, 0.0, 0.0, 3.0]
        assert instant_clock.sleeps == [3.0]

    async def test_each_host_s_body_limit_holds_for_its_answers(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        client = make_client(
            HostPolicy(max_body_bytes=1000),
            others={'other.test': HostPolicy(max_body_bytes=2000, local=True)},
            resolver=other_host_resolver(),
        )
        site.script(redirect(other_host(site)), 'x' * 2000)
        assert len((await client.get(site.url())).body) == 2000
        site.script(redirect(other_host(site)), 'x' * 2001)
        with pytest.raises(ExternalServiceError, match='too large'):
            await client.get(site.url())

    async def test_on_another_port_the_caller_s_headers_stay_behind(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        other = FakeSite(instant_clock)
        await other.start()
        try:
            site.script(redirect(other.url('/there')))
            other.script('done')
            await make_client(LOCAL).get(
                site.url('/here'), headers={'Authorization': 'Bearer secret'}
            )
            assert site.requests[0].headers['Authorization'] == 'Bearer secret'
            [there] = other.requests
            assert 'Authorization' not in there.headers
        finally:
            await other.close()

    async def test_on_the_same_host_the_caller_s_headers_stay(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(redirect('/final'), 'done')
        await make_client(LOCAL).get(
            site.url('/start'), headers={'Authorization': 'Bearer secret'}
        )
        assert [r.headers.get('Authorization') for r in site.requests] == [
            'Bearer secret',
            'Bearer secret',
        ]

    async def test_params_go_only_with_the_first_request(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(redirect('/final'), 'done')
        response = await make_client(LOCAL).get(site.url('/start'), params={'q': '1'})
        assert [r.query for r in site.requests] == [{'q': '1'}, {}]
        assert response.url == site.url('/final')

    @pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
    async def test_redirect_statuses(
        self, site: FakeSite, make_client: ClientFactory, status: int
    ) -> None:
        site.script(redirect('/final', status), 'done')
        assert await make_client(LOCAL).get_text(site.url()) == 'done'

    async def test_a_redirect_is_followed_even_if_its_status_is_allowed(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(redirect('/final'), 'done')
        response = await make_client(LOCAL).get(site.url(), allow_status={302})
        assert (response.status, response.text()) == (200, 'done')

    async def test_a_redirect_without_a_location_is_an_answer(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(302)
        response = await make_client(LOCAL).get(site.url(), allow_status={302})
        assert response.status == 302
        assert len(site.requests) == 1

    async def test_five_redirects_are_followed(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(*(redirect(f'/{n}') for n in range(1, 6)), 'done')
        assert await make_client(LOCAL).get_text(site.url('/0')) == 'done'
        assert [r.path for r in site.requests] == [f'/{n}' for n in range(6)]

    async def test_a_sixth_is_refused(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        site.script(*(redirect(f'/{n}') for n in range(1, 7)))
        with pytest.raises(ExternalServiceError) as caught:
            await make_client(LOCAL).get(site.url('/0'), service='Site')
        assert str(caught.value) == CANT_FOLLOW
        assert caught.value.status == 302
        assert len(site.requests) == 6
        assert instant_clock.sleeps == []
        assert http_messages(caplog) == [
            f'GET {site.url("/5")} redirected to {site.url("/6")}, '
            'which the bot does not follow: too many redirects'
        ]

    async def test_a_server_error_after_a_redirect_retries_from_the_start(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(redirect('/b'), 503, redirect('/b'), 'ok')
        assert await make_client(LOCAL).get_text(site.url('/a')) == 'ok'
        assert [r.path for r in site.requests] == ['/a', '/b', '/a', '/b']
        [wait] = instant_clock.sleeps
        assert 1.0 <= wait <= 1.25

    async def test_a_429_after_a_redirect_pauses_the_host_that_sent_it(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = make_client(
            others={'other.test': LOCAL}, resolver=other_host_resolver()
        )
        site.script(
            redirect(other_host(site)),
            web.Response(status=429, headers={'Retry-After': '30'}),
            redirect(other_host(site)),
            'ok',
        )
        assert await client.get_text(site.url('/first')) == 'ok'
        # The first host isn't paused: its request goes at once, and the other
        # host's waits out the 30 s.
        assert [r.at for r in site.requests] == [0.0, 0.0, 0.0, 30.0]
        assert instant_clock.sleeps == [30.0]
        # A pause too long to wait out fails at the host it pauses.
        site.script(
            redirect(other_host(site, '/again')),
            web.Response(status=429, headers={'Retry-After': '600'}),
            redirect(other_host(site, '/again')),
        )
        with pytest.raises(ExternalServiceError, match='slow down'):
            await client.get(site.url('/first'))
        assert http_messages(caplog)[-1] == (
            f'GET {other_host(site, "/again")} not sent: '
            'other.test is paused for 600 s more'
        )
        assert len(site.requests) == 7

    async def test_a_redirected_host_s_own_wait_and_pause_limits_hold(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = make_client(
            others={'other.test': HostPolicy(local=True, backoff_cap=10, max_pause=20)},
            resolver=other_host_resolver(),
        )
        site.script(
            redirect(other_host(site)),
            web.Response(status=429, headers={'Retry-After': '30'}),
            redirect(other_host(site)),
        )
        with pytest.raises(ExternalServiceError, match='slow down'):
            await client.get(site.url('/first'))
        # Capped at other.test's max_pause, 20 s, and that is longer than its
        # backoff_cap, 10 s, so the retry fails unsent.
        assert http_messages(caplog)[-2:] == [
            'other.test asked the bot to wait 30 s; pausing it for 20 s, '
            'the most it waits',
            f'GET {other_host(site)} not sent: other.test is paused for 20 s more',
        ]
        assert len(site.requests) == 3
        assert instant_clock.sleeps == []

    @pytest.mark.parametrize(
        ('location', 'others', 'reason', 'shown'),
        [
            pytest.param(
                'https://elsewhere.test/', {}, 'no policy', None, id='no-policy'
            ),
            pytest.param(
                'http://known.test/',
                {'known.test': UNPACED},
                'not https',
                None,
                id='plain-http',
            ),
            pytest.param(
                'ftp://known.test/',
                {'known.test': UNPACED},
                'not https',
                None,
                id='ftp',
            ),
            pytest.param(
                'ftp://known.test/',
                {'known.test': LOCAL},
                'not https',
                None,
                id='ftp-to-a-local-host',
            ),
            pytest.param(
                'https://10.0.0.1/',
                {'10.0.0.1': UNPACED},
                'private address',
                None,
                id='private-ipv4',
            ),
            pytest.param(
                'https://[::1]/',
                {'::1': UNPACED},
                'private address',
                None,
                id='loopback-ipv6',
            ),
            pytest.param(
                'https://[::ffff:10.0.0.1]/',
                {'::ffff:10.0.0.1': UNPACED},
                'private address',
                None,
                id='ipv4-mapped',
            ),
            pytest.param(
                'https://[64:ff9b::a00:1]/',
                {'64:ff9b::a00:1': UNPACED},
                'private address',
                None,
                id='nat64',
            ),
            pytest.param(
                'https://[fec0::1]/',
                {'fec0::1': UNPACED},
                'private address',
                None,
                id='site-local',
            ),
            pytest.param(
                'https://user:hunter2@known.test/',
                {'known.test': UNPACED},
                'user info',
                'https://known.test/',
                id='user-info',
            ),
            pytest.param(
                'http://known.test:99999/',
                {'known.test': UNPACED},
                'unreadable Location',
                '?',
                id='bad-port',
            ),
            pytest.param(
                'http://[::1', {}, 'unreadable Location', '?', id='unclosed-bracket'
            ),
            pytest.param(
                'https://]x[@', {}, 'unreadable Location', '?', id='reversed-brackets'
            ),
            pytest.param('mailto:a@b.test', {}, 'no host', None, id='no-host'),
        ],
    )
    async def test_refused(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
        location: str,
        others: dict[str, HostPolicy],
        reason: str,
        shown: str | None,
    ) -> None:
        site.script(redirect(location, 301))
        client = make_client(LOCAL, others=others)
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(
                site.url('/start'),
                headers={'Authorization': 'Bearer secret'},
                service='Site',
            )
        nowhere = reason == 'unreadable Location'
        assert str(caught.value) == (CANT_FOLLOW if nowhere else REFUSED)
        assert caught.value.status == 301
        assert len(site.requests) == 1
        assert instant_clock.sleeps == []
        assert http_messages(caplog) == [
            f'GET {site.url("/start")} redirected to {shown or location}, '
            f'which the bot does not follow: {reason}'
        ]

    async def test_only_a_local_host_may_be_reached_over_http_privately(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(redirect(site.url('/final')), 'done')
        assert await make_client(LOCAL).get_text(site.url()) == 'done'
        site.script(redirect(site.url('/final')))
        with pytest.raises(ExternalServiceError, match='does not read'):
            await make_client(UNPACED).get(site.url())
        site.script(redirect(site.url('/final').replace('http:', 'https:')))
        with pytest.raises(ExternalServiceError, match='does not read'):
            await make_client(UNPACED).get(site.url())
        assert len(site.requests) == 4

    async def test_to_a_known_name_that_resolves_privately(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        site.script(redirect('https://private.test/'))
        client = make_client(
            others={'private.test': UNPACED},
            resolver=FakeResolver({'private.test': ['10.0.0.1']}),
        )
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(site.url(), service='Site')
        assert str(caught.value) == REFUSED
        assert caught.value.status is None
        assert len(site.requests) == 1
        assert http_messages(caplog) == [
            'GET https://private.test/ not sent: private.test resolves to 10.0.0.1'
        ]


class TestAddresses:
    async def test_a_name_that_resolves_privately_is_not_connected_to(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        client = make_client(
            others={'other.test': UNPACED}, resolver=other_host_resolver()
        )
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(other_host(site), service='Site')
        assert str(caught.value) == "Site is at an address the bot doesn't connect to."
        assert caught.value.status is None
        assert site.requests == []
        assert instant_clock.sleeps == []
        assert http_messages(caplog) == [
            f'GET {other_host(site)} not sent: other.test resolves to {LOCAL_HOST}'
        ]

    async def test_unless_its_policy_is_local(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script('ok')
        client = make_client(
            others={'other.test': LOCAL}, resolver=other_host_resolver()
        )
        assert await client.get_text(other_host(site)) == 'ok'

    async def test_an_ip_literal_asked_for_is_connected_to(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        # Only names are checked: the caller chose this address itself.
        site.script('ok')
        assert await make_client(UNPACED).get_text(site.url()) == 'ok'

    async def test_a_name_that_does_not_resolve_is_retried(
        self, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        client = make_client(
            others={'nowhere.test': UNPACED}, resolver=FakeResolver({})
        )
        with pytest.raises(ExternalServiceError) as caught:
            await client.get('http://nowhere.test/')
        assert caught.value.status is None
        assert len(instant_clock.sleeps) == 2

    @pytest.mark.parametrize(
        ('addresses', 'refused'),
        [
            (['93.184.216.34'], None),
            (['2606:2800:220:1::'], None),
            (['93.184.216.34', '10.0.0.1'], ['10.0.0.1']),
            (['127.0.0.1'], ['127.0.0.1']),
            (['169.254.169.254'], ['169.254.169.254']),
            (['100.64.0.1'], ['100.64.0.1']),
            (['0.0.0.0'], ['0.0.0.0']),
            (['224.0.0.1'], ['224.0.0.1']),
            (['::1'], ['::1']),
            (['fe80::1%eth0'], ['fe80::1%eth0']),
            (['fc00::1'], ['fc00::1']),
            (['fec0::1'], ['fec0::1']),
            (['ff02::1'], ['ff02::1']),
            (['::ffff:192.168.0.1'], ['::ffff:192.168.0.1']),
            (['64:ff9b::c0a8:1'], ['64:ff9b::c0a8:1']),
            (['::7f00:1'], ['::7f00:1']),
            (['::ffff:0:a00:1'], ['::ffff:0:a00:1']),
            (['::ffff:93.184.216.34', '64:ff9b::5db8:d822'], None),
            (['not an address'], ['not an address']),
        ],
    )
    async def test_the_guard(
        self, addresses: list[str], refused: list[str] | None
    ) -> None:
        inner = FakeResolver({'name.test': addresses})
        guard = http._GuardedResolver(inner, is_local=lambda host: False)
        if refused is None:
            results = await guard.resolve('name.test', 443)
            assert [r['host'] for r in results] == addresses
        else:
            with pytest.raises(http._BlockedAddress) as caught:
                await guard.resolve('name.test', 443)
            assert (caught.value.host, caught.value.addresses) == (
                'name.test',
                refused,
            )

    async def test_the_guard_lets_a_local_host_through(self) -> None:
        inner = FakeResolver({'name.test': ['10.0.0.1']})
        guard = http._GuardedResolver(inner, is_local=lambda host: True)
        assert [r['host'] for r in await guard.resolve('name.test')] == ['10.0.0.1']
        await guard.close()
        assert inner.closed


class TestPause:
    async def test_a_429_holds_back_every_request_to_its_host(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        site = FakeSite(clock)
        await site.start()
        client = HttpClient(
            user_agent=USER_AGENT, clock=clock, policies={LOCAL_HOST: UNPACED}
        )
        try:
            site.script(
                web.Response(status=429, headers={'Retry-After': '30'}), 'a', 'b'
            )
            first = asyncio.create_task(client.get_text(site.url('/first')))
            await wait_for(lambda: clock.pending_sleepers == 1)
            assert clock.next_deadline == T0 + timedelta(seconds=30)
            second = asyncio.create_task(client.get_text(site.url('/second')))
            await clock.advance(29.999)
            await asyncio.sleep(0.05)  # real time, for a request to arrive
            assert len(site.requests) == 1
            await clock.advance(0.001)
            assert await asyncio.wait_for(asyncio.gather(first, second), 5) == [
                'a',
                'b',
            ]
            assert [(r.path, r.at) for r in site.requests] == [
                ('/first', 0.0),
                ('/first', 30.0),
                ('/second', 30.0),
            ]
        finally:
            await client.close()
            await site.close()

    async def test_a_429_from_another_host_doesn_t_pause_this_one(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        client = make_client(
            others={'other.test': HostPolicy(max_attempts=1, local=True)},
            resolver=other_host_resolver(),
        )
        site.script(web.Response(status=429, headers={'Retry-After': '30'}), 'ok')
        with pytest.raises(ExternalServiceError):
            await client.get(other_host(site))
        assert await client.get_text(site.url()) == 'ok'
        assert instant_clock.sleeps == []

    async def test_during_a_long_pause_requests_fail_unsent_until_it_ends(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
        client = make_client(HostPolicy(max_attempts=1))
        site.script(web.Response(status=429, headers={'Retry-After': '61'}), 'ok')
        with pytest.raises(ExternalServiceError):
            await client.get(site.url(), service='Site')
        await instant_clock.advance(0.5)
        with pytest.raises(ExternalServiceError) as caught:
            await client.get(site.url(), service='Site')
        assert str(caught.value) == (
            'Site asked the bot to slow down. Please try again in 2 minute(s).'
        )
        assert caught.value.status == 429
        assert len(site.requests) == 1
        assert http_messages(caplog)[-1] == (
            f'GET {site.url()} not sent: {LOCAL_HOST} is paused for 61 s more'
        )
        await instant_clock.advance(60.5)
        assert await client.get_text(site.url()) == 'ok'
        assert instant_clock.sleeps == []

    async def test_a_pause_is_capped_with_a_warning(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
        site.script(web.Response(status=429, headers={'Retry-After': '3600'}))
        with pytest.raises(ExternalServiceError) as caught:
            await make_client().get(site.url(), service='Site')
        assert str(caught.value) == (
            'Site asked the bot to slow down. Please try again in 15 minute(s).'
        )
        assert len(site.requests) == 1
        assert instant_clock.sleeps == []
        assert http_messages(caplog) == [
            f'{LOCAL_HOST} asked the bot to wait 3600 s; pausing it for 900 s, '
            'the most it waits',
            f'GET {site.url()} not sent: {LOCAL_HOST} is paused for 900 s more',
        ]
        assert http_log_levels(caplog) == [logging.WARNING, logging.WARNING]

    async def test_a_capped_pause_short_enough_is_waited_out(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(web.Response(status=429, headers={'Retry-After': '3600'}), 'ok')
        assert await make_client(HostPolicy(max_pause=45)).get_text(site.url()) == 'ok'
        assert instant_clock.sleeps == [45.0]

    async def test_a_429_with_a_retry_after_in_the_past_pauses_nothing(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        past = http_date(T0 - timedelta(seconds=30))
        site.script(web.Response(status=429, headers={'Retry-After': past}), 'ok')
        assert await make_client().get_text(site.url()) == 'ok'
        assert instant_clock.sleeps == []

    async def test_a_429_without_retry_after_pauses_for_the_backoff(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        site.script(429, 'ok')
        assert await make_client().get_text(site.url()) == 'ok'
        [wait] = instant_clock.sleeps
        assert 1.0 <= wait <= 1.25
        assert site.requests[1].at == pytest.approx(wait)


async def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait, in real time, until ``condition()`` holds."""

    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout)


class TestPacing:
    async def test_min_interval_spaces_consecutive_requests(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        client = make_client(HostPolicy(min_interval=2.0))
        for _ in range(3):
            await client.get(site.url())
        assert [request.at for request in site.requests] == [0.0, 2.0, 4.0]
        assert instant_clock.sleeps == pytest.approx([2.0, 2.0])

    async def test_time_already_passed_counts_towards_min_interval(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        client = make_client(HostPolicy(min_interval=2.0))
        await client.get(site.url())
        await instant_clock.advance(1.5)
        await client.get(site.url())
        assert instant_clock.sleeps == pytest.approx([0.5])

    async def test_max_per_minute_paces_a_sliding_window(
        self, site: FakeSite, make_client: ClientFactory, instant_clock: InstantClock
    ) -> None:
        client = make_client(HostPolicy(max_per_minute=3))
        for _ in range(7):
            await client.get(site.url())
        arrivals = [request.at for request in site.requests]
        assert arrivals == [0.0, 0.0, 0.0, 60.0, 60.0, 60.0, 120.0]
        assert instant_clock.sleeps == pytest.approx([60.0, 60.0])

    async def test_retries_are_paced_too(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        site.script(503, 'ok')
        await make_client(HostPolicy(min_interval=5.0)).get(site.url())
        # About 1 s of backoff, then the limiter waits out the rest of the 5 s.
        assert site.requests[1].at == pytest.approx(5.0)


class TestRateLimiter:
    async def test_combines_min_interval_with_the_minute_window(self) -> None:
        clock = InstantClock()
        limiter = RateLimiter(HostPolicy(min_interval=10.0, max_per_minute=3), clock)
        starts = []
        for _ in range(7):
            await limiter.acquire()
            starts.append(elapsed(clock))
        assert starts == [0.0, 10.0, 20.0, 60.0, 70.0, 80.0, 120.0]

    async def test_concurrent_callers_take_turns(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        limiter = RateLimiter(HostPolicy(min_interval=2.0), clock)
        starts: list[float] = []

        async def request() -> None:
            await limiter.acquire()
            starts.append(elapsed(clock))

        tasks = [asyncio.create_task(request()) for _ in range(3)]
        await clock.settle()
        assert starts == [0.0]
        await clock.advance(2)
        assert starts == [0.0, 2.0]
        await clock.advance(2)
        assert starts == [0.0, 2.0, 4.0]
        await asyncio.gather(*tasks)

    async def test_a_cancelled_wait_is_not_counted(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        limiter = RateLimiter(HostPolicy(min_interval=2.0), clock)
        await limiter.acquire()
        waiter = asyncio.create_task(limiter.acquire())
        await clock.settle()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await clock.advance(2)
        # The lock was released and no start recorded, so there is no wait.
        # (The timeout only stops a regression from hanging the test run.)
        await asyncio.wait_for(limiter.acquire(), timeout=1)
        assert elapsed(clock) == 2.0

    async def test_a_pause_is_waited_out_once_and_never_shortened(self) -> None:
        clock = InstantClock()
        limiter = RateLimiter(HostPolicy(min_interval=2.0), clock)
        limiter.pause(10)
        limiter.pause(3)
        await limiter.acquire()
        # Then pacing again, from the start after the pause.
        await limiter.acquire()
        assert clock.sleeps == [10.0, 2.0]

    async def test_a_jittered_pause_takes_one_sleep(self) -> None:
        # The fake clocks round a sleep to microseconds, leaving a hair of
        # the pause; that must not send acquire round again for ever.
        clock = InstantClock()
        limiter = RateLimiter(HostPolicy(), clock)
        limiter.pause(1.0937261)
        await asyncio.wait_for(limiter.acquire(), timeout=1)
        assert clock.sleeps == [pytest.approx(1.0937261)]

    async def test_a_pause_longer_than_max_wait_fails_at_once(self) -> None:
        clock = InstantClock()
        limiter = RateLimiter(HostPolicy(), clock)
        limiter.pause(61)
        with pytest.raises(http._HostPaused) as caught:
            await limiter.acquire(max_wait=60)
        assert caught.value.remaining == 61.0
        assert clock.sleeps == []
        await limiter.acquire(max_wait=61)
        assert clock.sleeps == [61.0]

    async def test_a_pause_lengthened_during_the_wait_is_waited_out(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        limiter = RateLimiter(HostPolicy(), clock)
        limiter.pause(5)
        waiter = asyncio.create_task(limiter.acquire(max_wait=60))
        await clock.settle()
        limiter.pause(20)  # a 429 to a request already in flight
        await clock.advance(5)
        assert not waiter.done()
        await clock.advance(15)
        await asyncio.wait_for(waiter, timeout=1)
        assert elapsed(clock) == 20.0

    async def test_a_pause_lengthened_past_max_wait_fails_the_waiter(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        limiter = RateLimiter(HostPolicy(min_interval=200.0), clock)
        limiter.pause(5)
        waiter = asyncio.create_task(limiter.acquire(max_wait=60))
        await clock.settle()
        limiter.pause(100)
        await clock.advance(5)
        with pytest.raises(http._HostPaused):
            await asyncio.wait_for(waiter, timeout=1)
        # The lock was let go and no start recorded, or min_interval would
        # hold this one back until 205 s.
        await clock.advance(95)
        await asyncio.wait_for(limiter.acquire(), timeout=1)
        assert elapsed(clock) == 100.0

    async def test_callers_queued_behind_a_pause_all_wait_for_it(self) -> None:
        clock = FakeClock(T0, io_grace=0)
        limiter = RateLimiter(HostPolicy(), clock)
        starts: list[float] = []

        async def request() -> None:
            await limiter.acquire(max_wait=60)
            starts.append(elapsed(clock))

        limiter.pause(30)
        tasks = [asyncio.create_task(request()) for _ in range(3)]
        await clock.settle()
        await clock.advance(29)
        assert starts == []
        await clock.advance(1)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert starts == [30.0, 30.0, 30.0]


class TestHeaders:
    async def test_policy_then_call_headers_win_whatever_the_case(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        policy = HostPolicy(headers={'user-agent': 'Policy/1.0', 'Accept': 'text/html'})
        client = make_client(policy)
        await client.get(site.url())
        await client.get(site.url(), headers={'User-Agent': 'Call/1.0', 'X-Call': '1'})
        by_policy, by_call = (request.headers for request in site.requests)
        assert by_policy.getall('User-Agent') == ['Policy/1.0']
        assert by_call.getall('User-Agent') == ['Call/1.0']
        assert by_policy['Accept'] == by_call['Accept'] == 'text/html'
        assert by_call['X-Call'] == '1'


class TestPolicies:
    def test_lookup_matches_the_host_exactly_ignoring_www(self) -> None:
        client = HttpClient(user_agent=USER_AGENT, clock=FakeClock(T0))
        atcoder = DEFAULT_POLICIES['atcoder.jp']
        assert client.policy_for('https://atcoder.jp/contests/') is atcoder
        assert client.policy_for('https://WWW.AtCoder.jp/users/x?lang=en') is atcoder
        assert client.policy_for('https://img.atcoder.jp/logo.png') is DEFAULT_POLICY
        assert client.policy_for('https://example.com/') is DEFAULT_POLICY

    def test_given_policies_replace_the_defaults(self) -> None:
        mine, fallback = HostPolicy(min_interval=9.0), HostPolicy(min_interval=3.0)
        client = HttpClient(
            user_agent=USER_AGENT,
            clock=FakeClock(T0),
            policies={'www.Example.com': mine},
            default_policy=fallback,
        )
        assert client.policy_for('http://example.com/feed') is mine
        assert client.policy_for('https://atcoder.jp/') is fallback

    def test_default_policies(self) -> None:
        assert DEFAULT_POLICY == HostPolicy(min_interval=0.5)
        pacing = {
            host: (policy.min_interval, policy.max_per_minute)
            for host, policy in DEFAULT_POLICIES.items()
        }
        assert pacing == {
            'atcoder.jp': (2.0, None),
            'kenkoooo.com': (1.1, None),
            'clist.by': (0.0, 10),
            'api.lu.ma': (1.0, None),
            'icpc.global': (1.0, None),
            'codeforces.com': (2.0, None),
        }
        limits = {
            host: (policy.max_body_bytes, policy.max_pause, policy.local)
            for host, policy in DEFAULT_POLICIES.items()
        }
        assert limits == {
            'atcoder.jp': (2 * MIB, 900.0, False),
            'kenkoooo.com': (32 * MIB, 900.0, False),
            'clist.by': (2 * MIB, 900.0, False),
            'api.lu.ma': (8 * MIB, 900.0, False),
            'icpc.global': (2 * MIB, 900.0, False),
            'codeforces.com': (2 * MIB, 900.0, False),
        }
        assert (DEFAULT_POLICY.max_body_bytes, DEFAULT_POLICY.local) == (2 * MIB, False)
        browser = DEFAULT_POLICIES['codeforces.com'].headers
        assert browser['User-Agent'].startswith('Mozilla/5.0 (Windows NT 10.0;')
        assert ' Chrome/' in browser['User-Agent']
        assert browser['Accept'].startswith('text/html,')
        assert browser['Accept-Language'] == 'en-GB,en;q=0.9'

    @pytest.mark.parametrize(
        'invalid',
        [
            {'min_interval': -1.0},
            {'max_per_minute': 0},
            {'max_attempts': 0},
            {'backoff_base': -1.0},
            {'backoff_cap': -1.0},
            {'max_body_bytes': 0},
            {'max_pause': -1.0},
        ],
    )
    def test_invalid_settings_are_rejected(self, invalid: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            HostPolicy(**invalid)

    def test_headers_are_copied(self) -> None:
        headers = {'Accept': 'text/html'}
        policy = HostPolicy(headers=headers)
        headers['Accept'] = 'application/json'
        assert policy.headers == {'Accept': 'text/html'}


def response_with(body: bytes, content_type: str | None = None) -> HttpResponse:
    headers: CIMultiDict[str] = CIMultiDict()
    if content_type is not None:
        headers['Content-Type'] = content_type
    return HttpResponse(
        url='https://example.com/',
        status=200,
        headers=CIMultiDictProxy(headers),
        body=body,
    )


class TestHttpResponse:
    @pytest.mark.parametrize(
        ('content_type', 'body', 'expected'),
        [
            ('text/html; charset=ISO-8859-1', 'Café'.encode('latin-1'), 'Café'),
            ('text/html; charset="utf-8"', 'Café'.encode(), 'Café'),
            ('text/html', 'Café'.encode(), 'Café'),
            (None, 'Café'.encode(), 'Café'),
            ('text/plain; charset=klingon', 'Café'.encode(), 'Café'),
            (None, b'Caf\xe9', 'Caf\ufffd'),
            # Codecs that turn bytes into bytes, not text.
            ('text/html; charset=base64', 'Café'.encode(), 'Café'),
            ('text/html; charset=rot13', 'Café'.encode(), 'Café'),
            # Codecs that raise even when asked to replace what can't decode.
            ('text/html; charset=idna', 'Café'.encode(), 'Café'),
            ('text/html; charset=undefined', 'Café'.encode(), 'Café'),
            # RFC 2231 lets a charset carry a NUL, which codecs refuses.
            ("text/html; charset*=us-ascii''utf%00x", 'Café'.encode(), 'Café'),
            ("text/html; charset*=utf%00''utf-8", 'Café'.encode(), 'Café'),
            ("text/html; charset*0*=utf%00''utf-8", 'Café'.encode(), 'Café'),
            # UTF-7 can decode to a lone surrogate, which isn't text.
            ('text/html; charset=utf-7', b'+2AA-', '+2AA-'),
        ],
        ids=[
            'charset',
            'quoted',
            'no-charset',
            'no-type',
            'unknown',
            'bad-bytes',
            'base64',
            'rot13',
            'idna',
            'undefined',
            'nul',
            'nul-in-its-charset',
            'nul-in-a-continuation',
            'surrogate',
        ],
    )
    def test_text(self, content_type: str | None, body: bytes, expected: str) -> None:
        assert response_with(body, content_type).text() == expected

    def test_text_with_an_explicit_encoding(self) -> None:
        response = response_with('Café'.encode('cp1252'), 'text/plain; charset=utf-8')
        assert response.text('cp1252') == 'Café'

    def test_json(self) -> None:
        assert response_with(b'{"ok": true}').json() == {'ok': True}

    def test_json_nested_too_deeply_is_a_value_error(
        self, deep_json_overflows: None
    ) -> None:
        body = b'[' * 100_000 + b']' * 100_000
        with pytest.raises(ValueError, match='nested too deeply') as caught:
            response_with(body).json()
        assert isinstance(caught.value.__cause__, RecursionError)

    def test_repr_leaves_out_the_body(self) -> None:
        assert 'secret' not in repr(response_with(b'secret'))

    @pytest.mark.parametrize(
        ('size', 'threaded'), [(64 * 1024, False), (64 * 1024 + 1, True)]
    )
    async def test_json_in_thread_only_for_a_large_body(
        self, threads: list[Callable[..., object]], size: int, threaded: bool
    ) -> None:
        body = b'{"ok": true}'
        response = response_with(body + b' ' * (size - len(body)))
        assert await response.json_in_thread() == {'ok': True}
        assert len(threads) == threaded

    async def test_json_in_thread_nested_too_deeply_is_a_value_error(
        self, threads: list[Callable[..., object]], deep_json_overflows: None
    ) -> None:
        # 200,000 bytes, parsed in a thread.
        response = response_with(b'[' * 100_000 + b']' * 100_000)
        with pytest.raises(ValueError, match='nested too deeply'):
            await response.json_in_thread()
        assert len(threads) == 1

    async def test_json_as_deep_as_a_body_parsed_on_the_loop(
        self, threads: list[Callable[..., object]]
    ) -> None:
        # 60,000 bytes, parsed on the loop. Before 3.14 Python counted levels
        # and gave up on these. From 3.14 it measures the C stack, so whether
        # they parse depends on the thread's stack: they do on Linux's 8 MiB,
        # not on Windows' smaller one. Either way it is a value or a ValueError.
        levels = 30_000
        response = response_with(b'[' * levels + b']' * levels)
        if sys.version_info < (3, 14):
            with pytest.raises(ValueError, match='nested too deeply'):
                await response.json_in_thread()
        else:
            try:
                parsed = await response.json_in_thread()
            except ValueError as error:
                assert 'nested too deeply' in str(error)
            else:
                depth = 0
                while isinstance(parsed, list):
                    depth += 1
                    parsed = parsed[0] if parsed else None
                assert depth == levels
        assert threads == []

    async def test_json_in_thread_rejects_what_is_not_json(self) -> None:
        with pytest.raises(ValueError):
            await response_with(b'<html>' * 20_000).json_in_thread()


class TestLifecycle:
    def test_building_a_client_needs_no_event_loop(self) -> None:
        # The aiohttp session only appears on first use, inside the loop.
        HttpClient(user_agent=USER_AGENT, clock=FakeClock(T0))

    async def test_close_is_idempotent(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        client = make_client()
        await client.get(site.url())
        await client.close()
        await client.close()
        with pytest.raises(RuntimeError, match='closed'):
            await client.get(site.url())

    async def test_close_before_first_use(self) -> None:
        client = HttpClient(user_agent=USER_AGENT, clock=FakeClock(T0))
        await client.close()
        await client.close()

    def test_building_a_client_with_a_resolver_needs_no_event_loop(self) -> None:
        HttpClient(
            user_agent=USER_AGENT, clock=FakeClock(T0), resolver=FakeResolver({})
        )

    async def test_close_closes_the_resolver(
        self, site: FakeSite, make_client: ClientFactory
    ) -> None:
        resolver = other_host_resolver()
        client = make_client(others={'other.test': LOCAL}, resolver=resolver)
        await client.get(other_host(site))
        assert not resolver.closed
        await client.close()
        assert resolver.closed
        await client.close()

    async def test_close_closes_a_resolver_never_used(self) -> None:
        resolver = FakeResolver({})
        client = HttpClient(
            user_agent=USER_AGENT, clock=FakeClock(T0), resolver=resolver
        )
        await client.close()
        assert resolver.closed

    async def test_get_json_parses_a_large_body_in_a_thread(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        threads: list[Callable[..., object]],
    ) -> None:
        site.script(web.Response(body=b'[1]' + b' ' * (64 * 1024)))
        assert await make_client().get_json(site.url()) == [1]
        assert len(threads) == 1


class TestLogging:
    async def test_retries_log_at_debug_and_giving_up_at_warning(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=HTTP_LOGGER)
        site.script(503, 503, 503)
        with pytest.raises(ExternalServiceError):
            await make_client().get(site.url())
        assert http_log_levels(caplog) == [
            logging.DEBUG,
            logging.DEBUG,
            logging.WARNING,
        ]

    async def test_warns_at_most_hourly_per_host(
        self,
        site: FakeSite,
        make_client: ClientFactory,
        instant_clock: InstantClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=HTTP_LOGGER)
        site.script(404, 404, 404)
        client = make_client()
        for wait in (0, 3599, 1):
            await instant_clock.advance(wait)
            with pytest.raises(ExternalServiceError):
                await client.get(site.url())
        assert http_log_levels(caplog) == [
            logging.WARNING,
            logging.INFO,
            logging.WARNING,
        ]
