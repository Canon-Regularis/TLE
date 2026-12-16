"""Paced, retrying HTTP client for the external sites KCPC reads.

Every KCPC request to another site goes through one ``HttpClient``. It keeps
to each host's ``HostPolicy`` (request spacing, a per-minute cap, extra
headers), retries 429s, 5xx responses, connection errors and timeouts with
backoff, and reports failure as ``ExternalServiceError``, whose message can be
shown to users as-is.

It also limits what it accepts:

- a body larger than the host's ``max_body_bytes``, once decompressed, is
  refused, and so is one whose Content-Length says it will be;
- a redirect is followed only to a host that has a policy of its own, over
  HTTPS and to a public address (unless that policy is ``local``), and at
  most five times;
- a hostname that resolves to an address that isn't public is not connected
  to, unless its policy is ``local``;
- a 429 pauses every request to its host for as long as it asks, up to the
  host's ``max_pause``. A request waits out a pause of up to the policy's
  ``backoff_cap``, and fails at once without being sent during a longer one.
"""

import asyncio
import codecs
import email.message
import ipaddress
import json
import logging
import math
import random
import re
import socket
from collections import deque
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from tle.kcpc.core.clock import UTC, Clock
from tle.kcpc.core.errors import ExternalServiceError

logger = logging.getLogger(__name__)

# HostPolicy.max_per_minute counts request starts in a sliding window this long.
_RATE_WINDOW_SECONDS = 60.0

# Backoff waits are stretched by a random 0-25%, so that tasks which failed
# together don't all retry at the same moment.
_BACKOFF_JITTER = 0.25

# A request that fails for good is logged at WARNING, which reaches the Discord
# log channel, at most this often per host. Repeats during the same outage are
# logged at INFO.
_FAILURE_WARNING_INTERVAL = 3600.0

# Retry-After as delay-seconds. RFC 9110 allows only digits; a fraction is
# tolerated, but not a sign, 'nan' or 'inf', which float() would accept.
_RETRY_AFTER_SECONDS = re.compile(r'\d+(?:\.\d+)?', re.ASCII)

# Failures that say nothing about the request itself, so a retry may succeed.
# OSError covers any socket error that reaches us unwrapped by aiohttp; before
# Python 3.11, asyncio.TimeoutError is not an OSError.
_TRANSIENT_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)

# Bodies are read this much at a time. aiohttp also decompresses at most this
# much per read, so a small compressed body can't grow huge in one step
# before its size is checked.
_READ_CHUNK_BYTES = 64 * 1024

# A JSON body larger than this is parsed in a thread, off the event loop.
_THREAD_PARSE_BYTES = 64 * 1024

# Redirects followed per attempt; one more is refused.
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_MIB = 1024 * 1024

# Addresses that wrap an IPv4 address (NAT64) and an IPv6 range that
# ipaddress counts as global although RFC 3879 retired it as site-local.
_NAT64 = ipaddress.IPv6Network('64:ff9b::/96')
_SITE_LOCAL = ipaddress.IPv6Network('fec0::/10')


@dataclass(frozen=True)
class HostPolicy:
    """How to treat one host: request pacing, retries, limits and extra headers."""

    min_interval: float = 0.0  # seconds between request starts to the host
    max_per_minute: int | None = None  # cap on request starts in any 60 s window
    max_attempts: int = 3
    backoff_base: float = 1.0  # retries wait 1, 2, 4 ... times this, plus jitter
    # Longest wait between attempts, Retry-After too, and the longest a request
    # waits for a pause after a 429 before failing instead.
    backoff_cap: float = 60.0
    # Merged over the client's defaults. Left out of the hash because mappings
    # aren't hashable, which would make every policy unhashable.
    headers: Mapping[str, str] = field(default_factory=dict, hash=False)
    max_body_bytes: int = 2 * _MIB  # the largest body read, once decompressed
    max_pause: float = 900.0  # the longest a 429 can pause the host, in seconds
    # A server on this machine or network, such as a test server: redirects to
    # it may use plain HTTP and private addresses, and its names may resolve to
    # private addresses. Never for a real site.
    local: bool = False

    def __post_init__(self) -> None:
        if self.min_interval < 0:
            raise ValueError('min_interval must not be negative')
        if self.max_per_minute is not None and self.max_per_minute < 1:
            raise ValueError('max_per_minute must be at least 1')
        if self.max_attempts < 1:
            raise ValueError('max_attempts must be at least 1')
        if self.backoff_base < 0 or self.backoff_cap < 0:
            raise ValueError('backoff_base and backoff_cap must not be negative')
        if self.max_body_bytes < 1:
            raise ValueError('max_body_bytes must be at least 1')
        if self.max_pause < 0:
            raise ValueError('max_pause must not be negative')
        # A read-only copy, so that changing the dict the caller passed in can't
        # change a frozen policy (or DEFAULT_POLICIES) behind our back.
        object.__setattr__(self, 'headers', MappingProxyType(dict(self.headers)))


DEFAULT_POLICY = HostPolicy(min_interval=0.5)

# Codeforces serves its HTML pages from behind Cloudflare, which challenges
# clients that don't look like a browser. Chrome's reduced User-Agent only
# reports the major version; bump it now and then.
_BROWSER_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36'
    ),
    'Accept': (
        'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,'
        'image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7'
    ),
    'Accept-Language': 'en-GB,en;q=0.9',
}

# Body limits are about ten times the largest answer each site sends:
# kenkoooo's problem list is 3.3 MB and Luma's calendar 150 KB; everything
# else is under 100 KB.
DEFAULT_POLICIES: Mapping[str, HostPolicy] = MappingProxyType(
    {
        'atcoder.jp': HostPolicy(min_interval=2.0),
        'kenkoooo.com': HostPolicy(min_interval=1.1, max_body_bytes=32 * _MIB),
        'clist.by': HostPolicy(max_per_minute=10),
        'api.lu.ma': HostPolicy(min_interval=1.0, max_body_bytes=8 * _MIB),
        'icpc.global': HostPolicy(min_interval=1.0),
        'codeforces.com': HostPolicy(min_interval=2.0, headers=_BROWSER_HEADERS),
    }
)


class _HostPaused(Exception):
    """A request not sent, because its host is paused for longer than it waits."""

    def __init__(self, remaining: float) -> None:
        super().__init__(f'paused for {remaining:.0f} s more')
        self.remaining = remaining
        self.url = ''  # the request's URL and normalized host, filled in by
        self.host = ''  # the client


class _BodyTooLarge(Exception):
    """A response body over the host's ``max_body_bytes``."""

    def __init__(self, url: str, status: int, limit: int) -> None:
        super().__init__(f'the answer is over {limit} bytes')
        self.url = url
        self.status = status


# Redirects refused for these reasons lead nowhere in particular: a loop, or a
# Location that can't be read. Every other reason is a place the client
# doesn't go.
_NOWHERE_REASONS = frozenset({'too many redirects', 'unreadable Location'})


class _RedirectRefused(Exception):
    """A redirect the client won't follow; the reason is for the logs."""

    def __init__(self, reason: str, url: str, target: str, status: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.url = url  # the URL that redirected
        self.target = target  # where to, without any user info
        self.status = status


class _BlockedAddress(Exception):
    """A hostname that resolved to an address that isn't public.

    Not an OSError, so that aiohttp passes it on as it is instead of turning
    it into a connection error, which would be retried.
    """

    def __init__(self, host: str, addresses: list[str]) -> None:
        super().__init__(f'{host} resolves to {", ".join(addresses)}')
        self.host = host
        self.addresses = addresses
        self.url = ''  # the request's URL, filled in by the client
        self.redirected = False  # whether a redirect led there


class RateLimiter:
    """Paces the starts of requests to one host according to its policy.

    Callers go through one at a time, in arrival order, so a burst of
    concurrent requests is spread out instead of released all at once. A
    ``pause`` holds back every request to the host until it ends.
    """

    def __init__(self, policy: HostPolicy, clock: Clock) -> None:
        self._policy = policy
        self._clock = clock
        self._lock = asyncio.Lock()
        # Monotonic start times of the latest requests: min_interval needs only
        # the newest, the sliding window needs the last max_per_minute.
        self._starts: deque[float] = deque(maxlen=policy.max_per_minute or 1)
        self._pause_until = -math.inf  # monotonic

    def pause(self, seconds: float) -> None:
        """Start no request for ``seconds`` from now. Never shortens a pause."""
        self._pause_until = max(self._pause_until, self._clock.monotonic() + seconds)

    async def acquire(self, max_wait: float | None = None) -> None:
        """Wait until the policy allows another request, and record its start.

        Raises ``_HostPaused``, without waiting, if the host is paused for
        more than ``max_wait`` seconds.
        """
        async with self._lock:
            while True:
                now = self._clock.monotonic()
                paused_for = self._pause_until - now
                if max_wait is not None and paused_for > max_wait:
                    raise _HostPaused(paused_for)
                delay = max(self._delay(now), paused_for)
                if delay <= 0:
                    break
                pause_until = self._pause_until
                await self._clock.sleep(delay)
                # Only the lock holder records starts, so nothing tightens the
                # pacing while we sleep; a 429 to a request already in flight
                # can lengthen the pause, though. Going round again only then,
                # instead of re-checking the time, matters: a clock that sleeps
                # a hair less than asked would otherwise never let us out.
                if self._pause_until <= pause_until:
                    break
            self._starts.append(self._clock.monotonic())

    def _delay(self, now: float) -> float:
        """Seconds from ``now`` until pacing allows a request (<= 0: straight away)."""
        if not self._starts:
            return 0.0
        delay = self._starts[-1] + self._policy.min_interval - now
        cap = self._policy.max_per_minute
        if cap is not None and len(self._starts) == cap:
            # The oldest of the last `cap` starts has to leave the window first.
            delay = max(delay, self._starts[0] + _RATE_WINDOW_SECONDS - now)
        return delay


@dataclass(frozen=True)
class HttpResponse:
    """A response whose body has been read in full."""

    url: str  # the final URL, after any redirects
    status: int
    headers: Mapping[str, str]  # case-insensitive: aiohttp's CIMultiDictProxy
    body: bytes = field(repr=False)

    def text(self, encoding: str | None = None) -> str:
        """Decode the body: ``encoding``, else the Content-Type charset, else UTF-8.

        Bytes that don't decode become U+FFFD instead of raising. A charset
        that can't decode the body that way is ignored, as an unknown one is.
        """
        if encoding is not None:
            return self.body.decode(encoding, 'replace')
        charset = self._charset()
        if charset is not None:
            try:
                text = self.body.decode(charset, 'replace')
                # One such as 'utf-7' can decode to a lone surrogate, which
                # isn't text either; UnicodeEncodeError if it does.
                text.encode('utf-8')
                return text
            # One such as 'base64' turns bytes into bytes, not text, and one
            # such as 'idna' refuses to replace what it can't decode.
            except (LookupError, UnicodeError):
                pass
        return self.body.decode('utf-8', 'replace')

    def json(self) -> Any:
        """Parse the body as JSON. Raises ``ValueError`` if it isn't JSON, or
        is nested too deeply for Python to parse.
        """
        try:
            return json.loads(self.body)
        except RecursionError as exc:
            raise ValueError('JSON nested too deeply to parse') from exc

    async def json_in_thread(self) -> Any:
        """``json``, in a thread if the body is large enough to hold up the
        event loop while it is parsed.
        """
        if len(self.body) > _THREAD_PARSE_BYTES:
            return await asyncio.to_thread(self.json)
        return self.json()

    def _charset(self) -> str | None:
        """The Content-Type charset, if there is one, it can be read, and
        Python has a codec for it.
        """
        content_type = self.headers.get('Content-Type')
        if not content_type:
            return None
        try:
            # email.message is the standard library's parser for MIME
            # parameters.
            message = email.message.Message()
            message['Content-Type'] = content_type
            charset = message.get_content_charset()
            return None if charset is None else codecs.lookup(charset).name
        # The header is untrusted input: one that can't be read has no charset.
        # RFC 2231's percent-encoding, for one, lets it put a NUL in the name
        # or in the charset of the name ("charset*=utf%00''x"), and either
        # raises ValueError.
        except Exception:
            return None


@dataclass(frozen=True)
class _Failure:
    """An attempt that failed in a way that a later attempt might not."""

    url: str  # the request that failed: the first, or a redirect
    problem: str  # for the logs: 'HTTP 503', 'ServerDisconnectedError: ...'
    status: int | None = None
    retry_after: float | None = None  # seconds, from a Retry-After header
    paused: bool = False  # a 429 that paused its host: the pause is the wait


@dataclass(frozen=True)
class _Redirect:
    """A redirect response, its body unread."""

    url: Any  # the yarl URL that redirected; core doesn't import yarl itself
    status: int
    location: str


@dataclass(frozen=True)
class _Hop:
    """One request of an attempt: the first, or one a redirect led to."""

    url: Any  # str for the first, else a yarl URL, sent as it is
    host: str  # normalized, as the policies are keyed
    policy: HostPolicy
    origin: tuple[str, int | None]  # lowercase host and port


class _GuardedResolver(AbstractResolver):
    """Resolves hostnames, refusing any that resolves to an address that
    isn't public unless ``is_local`` says its policy allows it.

    IP literals never get here: aiohttp only resolves names.
    """

    def __init__(self, inner: AbstractResolver, is_local: Callable[[str], bool]):
        self._inner = inner
        self._is_local = is_local

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if self._is_local(host):
            return results
        blocked = [r['host'] for r in results if not _is_public_address(r['host'])]
        if blocked:
            raise _BlockedAddress(host, blocked)
        return results

    async def close(self) -> None:
        await self._inner.close()


class HttpClient:
    """The HTTP client for every request KCPC makes to an external site.

    ``policies`` maps hosts to their ``HostPolicy`` and replaces
    ``DEFAULT_POLICIES`` when given; every other host gets ``default_policy``,
    and redirects lead only to a host in ``policies``. ``timeout`` bounds each
    request, from connecting to reading the whole body; an attempt that
    follows redirects makes at most six. ``resolver`` replaces aiohttp's
    default resolver, for tests.
    """

    def __init__(
        self,
        *,
        user_agent: str,
        clock: Clock,
        policies: Mapping[str, HostPolicy] | None = None,
        default_policy: HostPolicy = DEFAULT_POLICY,
        timeout: float = 30.0,
        resolver: AbstractResolver | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError('timeout must be positive')
        chosen = DEFAULT_POLICIES if policies is None else policies
        self._policies = {_normalize_host(h): p for h, p in chosen.items()}
        self._default_policy = default_policy
        self._user_agent = user_agent
        self._clock = clock
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._resolver = resolver  # owned: closed with the client
        self._guard: _GuardedResolver | None = None
        self._limiters: dict[str, RateLimiter] = {}
        self._last_warning: dict[str, float] = {}  # host -> clock.monotonic()
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def policy_for(self, url: str) -> HostPolicy:
        """The policy for ``url``: an exact host match, ignoring a leading 'www.'."""
        return self._policies.get(_host_of(url), self._default_policy)

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        service: str | None = None,
        allow_status: Collection[int] = (),
    ) -> HttpResponse:
        """GET ``url``, paced and retried according to its host's policy.

        Returns the response if its status is 2xx or in ``allow_status``. Any
        other status apart from 429 and 5xx raises ``ExternalServiceError`` at
        once. 429s, 5xx responses, connection errors and timeouts are retried
        up to the policy's ``max_attempts``, then raise ``ExternalServiceError``
        with the final attempt's status (None if it got no response). A body
        that is too large, a redirect the client won't follow, an address it
        won't connect to and a host paused for too long raise at once.
        ``service`` names the site in error messages; it defaults to the host.
        ``headers`` are sent only to the host and port of ``url``, ``params``
        only with the first request.
        """
        host = _host_of(url)
        policy = self._policies.get(host, self._default_policy)
        service = service or host
        first = _Hop(url, host, policy, _origin_of(url))
        for attempt in range(1, policy.max_attempts + 1):
            try:
                outcome = await self._attempt(
                    first, params, headers or {}, allow_status, service, attempt
                )
            except _HostPaused as exc:
                self._log_failure(
                    host,
                    'GET %s not sent: %s is paused for %d s more',
                    exc.url,
                    exc.host,
                    math.ceil(exc.remaining),
                )
                minutes = max(1, math.ceil(exc.remaining / 60))
                raise ExternalServiceError(
                    service,
                    f'{service} asked the bot to slow down. '
                    f'Please try again in {minutes} minute(s).',
                    status=429,
                ) from None
            except _BodyTooLarge as exc:
                self._log_failure(host, 'GET %s failed: %s', exc.url, exc)
                raise ExternalServiceError(
                    service,
                    f'{service} sent an answer too large to read.',
                    status=exc.status,
                ) from None
            except _RedirectRefused as exc:
                self._log_failure(
                    host,
                    'GET %s redirected to %s, which the bot does not follow: %s',
                    exc.url,
                    exc.target,
                    exc.reason,
                )
                message = (
                    f"{service} redirected the bot in a way it can't follow."
                    if exc.reason in _NOWHERE_REASONS
                    else f'{service} redirected the bot to a site it does not read.'
                )
                raise ExternalServiceError(
                    service, message, status=exc.status
                ) from None
            except _BlockedAddress as exc:
                self._log_failure(host, 'GET %s not sent: %s', exc.url, exc)
                message = (
                    f'{service} redirected the bot to a site it does not read.'
                    if exc.redirected
                    else f"{service} is at an address the bot doesn't connect to."
                )
                raise ExternalServiceError(service, message) from None
            if isinstance(outcome, HttpResponse):
                return outcome
            failure = outcome
            if attempt < policy.max_attempts and not failure.paused:
                await self._wait_to_retry(policy, attempt, failure)
        # max_attempts >= 1, so the loop ran, and every pass that got to the end
        # recorded a failure.
        self._log_failure(
            host,
            'GET %s failed after %d attempt(s): %s',
            failure.url,
            policy.max_attempts,
            failure.problem,
        )
        raise ExternalServiceError(
            service,
            f'{service} is not responding right now. Please try again later.',
            status=failure.status,
        )

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        """``get`` the URL and parse the body as JSON.

        A body that isn't JSON raises ``ExternalServiceError`` as well: to the
        user, a garbled answer is no better than none.
        """
        response = await self.get(url, **kwargs)
        try:
            return await response.json_in_thread()
        except ValueError as exc:
            host = _host_of(url)
            self._log_failure(host, 'GET %s returned a body that is not JSON', url)
            service = kwargs.get('service') or host
            raise ExternalServiceError(
                service,
                f'{service} returned an unexpected response.',
                status=response.status,
            ) from exc

    async def get_text(self, url: str, **kwargs: Any) -> str:
        """``get`` the URL and decode the body, as ``HttpResponse.text`` does."""
        return (await self.get(url, **kwargs)).text()

    async def close(self) -> None:
        """Close the connection pool. Idempotent; the client can't be used after."""
        self._closed = True
        session, self._session = self._session, None
        guard, self._guard = self._guard, None
        resolver, self._resolver = self._resolver, None
        if session is not None:
            await session.close()
        if guard is not None:
            await guard.close()  # and the resolver inside it
        elif resolver is not None:
            await resolver.close()

    async def _attempt(
        self,
        first: _Hop,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str],
        allow_status: Collection[int],
        service: str,
        attempt: int,
    ) -> HttpResponse | _Failure:
        """Make one attempt: the request, and any redirects it leads to.

        Returns the response, or the failure if another attempt might do
        better; raises if no attempt could.
        """
        hop = first
        for redirects in range(_MAX_REDIRECTS + 1):
            limiter = self._limiter_for(hop.host, hop.policy)
            try:
                await limiter.acquire(max_wait=hop.policy.backoff_cap)
            except _HostPaused as exc:
                exc.url, exc.host = str(hop.url), hop.host
                raise
            request_headers = _merge_headers(
                {'User-Agent': self._user_agent},
                hop.policy.headers,
                headers if hop.origin == first.origin else {},
            )
            try:
                reply = await self._send(
                    hop.url,
                    params if redirects == 0 else None,
                    request_headers,
                    hop.policy.max_body_bytes,
                )
            except _TRANSIENT_ERRORS as exc:
                return _Failure(str(hop.url), _describe_error(exc))
            except _BlockedAddress as exc:
                exc.url = str(hop.url)
                exc.redirected = redirects > 0
                raise
            if isinstance(reply, _Redirect):
                hop = self._redirect_hop(reply, redirects + 1)
                continue
            status = reply.status
            if 200 <= status < 300 or status in allow_status:
                return reply
            if not _is_retryable(status):
                self._log_failure(
                    first.host, 'GET %s failed: HTTP %d', reply.url, status
                )
                raise ExternalServiceError(
                    service,
                    f'{service} returned an error (HTTP {status}).',
                    status=status,
                )
            retry_after = _retry_after_seconds(
                reply.headers.get('Retry-After'), self._clock.now()
            )
            if status == 429:
                self._pause(hop, limiter, retry_after, first.policy, attempt)
                return _Failure(reply.url, 'HTTP 429', status=status, paused=True)
            return _Failure(
                reply.url, f'HTTP {status}', status=status, retry_after=retry_after
            )
        raise AssertionError('unreachable: the last pass returns or raises')

    def _redirect_hop(self, redirect: _Redirect, count: int) -> _Hop:
        """The request redirect number ``count`` leads to, if the client will
        make it.
        """
        source = str(redirect.url)
        try:
            # Joined by yarl, as aiohttp would, and sent as this very object,
            # so that what is checked here is what is requested.
            target = redirect.url.join(type(redirect.url)(redirect.location))
        # The Location is untrusted input, and yarl raises more than
        # ValueError for some ('https://]x[@' is an IndexError).
        except Exception:
            raise _RedirectRefused(
                'unreadable Location', source, '?', redirect.status
            ) from None

        def refuse(reason: str) -> _RedirectRefused:
            # Never log a password. Only a URL with a host can have one, and
            # yarl refuses to take user info out of any other.
            shown = str(target.with_user(None) if target.absolute else target)
            return _RedirectRefused(reason, source, shown, redirect.status)

        if count > _MAX_REDIRECTS:
            raise refuse('too many redirects')
        raw_host = target.raw_host
        if raw_host is None:
            raise refuse('no host')
        host = _normalize_host(raw_host)
        policy = self._policies.get(host)
        if policy is None:
            raise refuse('no policy')
        if target.scheme != 'https' and not (target.scheme == 'http' and policy.local):
            raise refuse('not https')
        # aiohttp would send user info as Basic auth, or fail beside a
        # caller's Authorization header.
        if target.raw_user is not None or target.raw_password is not None:
            raise refuse('user info')
        if not policy.local and _is_ip_literal(raw_host):
            if not _is_public_address(raw_host):
                raise refuse('private address')
        return _Hop(target, host, policy, (raw_host.lower(), target.port))

    def _pause(
        self,
        hop: _Hop,
        limiter: RateLimiter,
        retry_after: float | None,
        policy: HostPolicy,
        attempt: int,
    ) -> None:
        """Pause ``hop``'s host after a 429: as asked, else for the backoff."""
        asked = (
            retry_after
            if retry_after is not None
            else _backoff_seconds(policy, attempt)
        )
        seconds = min(asked, hop.policy.max_pause)
        if seconds < asked:
            logger.warning(
                '%s asked the bot to wait %.0f s; pausing it for %.0f s, '
                'the most it waits',
                hop.host,
                asked,
                seconds,
            )
        logger.debug(
            'GET %s failed (HTTP 429); pausing %s for %.1fs', hop.url, hop.host, seconds
        )
        limiter.pause(seconds)

    def _limiter_for(self, host: str, policy: HostPolicy) -> RateLimiter:
        limiter = self._limiters.get(host)
        if limiter is None:
            limiter = self._limiters[host] = RateLimiter(policy, self._clock)
        return limiter

    def _is_local(self, host: str) -> bool:
        """Whether ``host``'s policy lets its name resolve to a private address."""
        return self._policies.get(_normalize_host(host), self._default_policy).local

    def _open_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError('HttpClient is closed')
        if self._session is None:
            # Created on first use, so that they belong to the running loop.
            inner = self._resolver or aiohttp.DefaultResolver()
            self._guard = _GuardedResolver(inner, self._is_local)
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(resolver=self._guard),
                timeout=self._timeout,
                read_bufsize=_READ_CHUNK_BYTES,
            )
        return self._session

    async def _send(
        self,
        url: Any,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str],
        max_body_bytes: int,
    ) -> HttpResponse | _Redirect:
        """Make one request and read the whole body, or return the redirect."""
        session = self._open_session()
        async with session.get(
            url, params=params, headers=headers, allow_redirects=False
        ) as response:
            location = response.headers.get('Location')
            if response.status in _REDIRECT_STATUSES and location is not None:
                return _Redirect(response.url, response.status, location)
            final_url = str(response.url)
            length = response.content_length
            if length is not None and length > max_body_bytes:
                response.close()
                raise _BodyTooLarge(final_url, response.status, max_body_bytes)
            body = bytearray()
            async for chunk in response.content.iter_chunked(_READ_CHUNK_BYTES):
                body += chunk
                if len(body) > max_body_bytes:
                    response.close()
                    raise _BodyTooLarge(final_url, response.status, max_body_bytes)
        return HttpResponse(
            url=final_url,
            status=response.status,
            headers=response.headers,
            body=bytes(body),
        )

    async def _wait_to_retry(
        self, policy: HostPolicy, attempt: int, failure: _Failure
    ) -> None:
        """Sleep after failed attempt number ``attempt`` before the next one."""
        if failure.retry_after is not None:
            delay = min(policy.backoff_cap, failure.retry_after)
        else:
            delay = _backoff_seconds(policy, attempt)
        logger.debug(
            'GET %s failed (%s); retrying in %.1fs', failure.url, failure.problem, delay
        )
        await self._clock.sleep(delay)

    def _log_failure(self, host: str, message: str, *args: object) -> None:
        """Log a request that failed for good, rate-limiting WARNINGs per host."""
        now = self._clock.monotonic()
        last = self._last_warning.get(host)
        if last is None or now - last >= _FAILURE_WARNING_INTERVAL:
            self._last_warning[host] = now
            logger.warning(message, *args)
        else:
            logger.info(message, *args)


def _normalize_host(host: str) -> str:
    """Lowercase ``host`` and drop a leading 'www.', so both share a policy."""
    return host.lower().removeprefix('www.')


def _host_of(url: str) -> str:
    """The normalized host of an absolute http(s) URL."""
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError(f'Expected an absolute http(s) URL, got {url!r}')
    return _normalize_host(parts.hostname)


def _origin_of(url: str) -> tuple[str, int | None]:
    """The lowercase host and port of an absolute http(s) URL, as yarl gives them."""
    parts = urlsplit(url)
    default = 443 if parts.scheme == 'https' else 80
    assert parts.hostname is not None  # _host_of checked
    return parts.hostname.lower(), parts.port or default


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_public_address(address: str) -> bool:
    """Whether ``address`` is a public unicast address, as KCPC needs.

    An IPv6 address that only wraps an IPv4 one is judged by the IPv4 one.
    Anything that doesn't parse is not public.
    """
    try:
        ip = ipaddress.ip_address(address)  # a zone, as in 'fe80::1%eth0', too
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _SITE_LOCAL:
            return False
    # Reserved covers ::/8, where the older ways of wrapping an IPv4 address
    # in an IPv6 one ('::7f00:1', '::ffff:0:7f00:1') live, which ipaddress
    # counts as global.
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _merge_headers(*layers: Mapping[str, str]) -> dict[str, str]:
    """Merge header mappings; later layers win, matching names case-insensitively."""
    merged: dict[str, tuple[str, str]] = {}
    for layer in layers:
        for name, value in layer.items():
            merged[name.lower()] = (name, value)
    return dict(merged.values())


def _is_retryable(status: int) -> bool:
    """429 and 5xx may succeed later; other error statuses won't."""
    return status == 429 or 500 <= status <= 599


def _retry_after_seconds(value: str | None, now: datetime) -> float | None:
    """Seconds to wait according to a Retry-After value, or None if unusable.

    The value is either a number of seconds or an HTTP date.
    """
    if value is None:
        return None
    value = value.strip()
    if _RETRY_AFTER_SECONDS.fullmatch(value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (ValueError, OverflowError):  # a hostile date can overflow a C int
        return None
    if when.tzinfo is None:  # a '-0000' zone parses as naive; HTTP dates are UTC
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


def _backoff_seconds(policy: HostPolicy, failed_attempts: int) -> float:
    """Seconds to back off after ``failed_attempts`` failed attempts.

    That is base, 2 x base, 4 x base and so on, stretched by up to 25% jitter
    and never longer than the policy's cap.
    """
    # Bounding the exponent only keeps the arithmetic finite; the cap applies
    # long before it matters.
    delay = policy.backoff_base * 2.0 ** min(failed_attempts - 1, 32)
    return min(policy.backoff_cap, delay * (1 + random.uniform(0, _BACKOFF_JITTER)))


def _describe_error(exc: BaseException) -> str:
    """'TypeName: message' for the logs; timeouts often have no message."""
    detail = str(exc)
    return f'{type(exc).__name__}: {detail}' if detail else type(exc).__name__
