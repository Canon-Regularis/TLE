"""Linking a Codeforces account by signing in to Codeforces (OpenID Connect).

``;handle identify`` and ``/handle identify`` give a member a sign-in link,
whose ``state`` the ``OAuthStateStore`` keeps for 5 minutes. Codeforces sends
whoever signed in back to the ``OAuthServer``'s callback, which links nothing:
it shows a page naming the Codeforces account, the Discord member and the
server, and links the account through ``tle.util.handle_linking`` only when
that browser presses Link there (``POST /confirm``). A sign-in link forwarded
to someone else so gets nobody their account, unless they choose to give it.

The member hears how it went through the slash command's interaction,
privately, or else by direct message. Before the page is answered they hear
only that it failed, if it did, never which account signed in: whoever
forwarded a link never learns who used it. Nothing is ever posted in a
channel.
"""

import asyncio
import html
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import aiohttp
import discord
import jwt
from aiohttp import web

from tle.util import codeforces_api as cf, handle_linking
from tle.util.shutdown import Step, run_steps

logger = logging.getLogger(__name__)

_CF_AUTHORIZE_URL = 'https://codeforces.com/oauth/authorize'
_CF_TOKEN_URL = 'https://codeforces.com/oauth/token'
_CF_ISSUER = 'https://codeforces.com'

_STATE_TTL = 5 * 60  # 5 minutes
# How long a sign-in Codeforces sent back may take to check with Codeforces,
# from when it was sent back, before it is dropped. The callback drops its own
# when it finishes, so this only drops one whose callback never did; it is
# longer than the Codeforces client's tries and the token endpoint's timeout.
_EXCHANGE_TTL = 30 * 60
# How long whoever signed in has to answer the page that names the Discord
# member, from when it is first shown: once Codeforces has checked the sign-in.
_CONFIRM_TTL = 5 * 60

# The cookie that ties an answer to the page to the browser that signed in:
# the page's form holds the same token.
CONFIRM_COOKIE = 'tle_oauth_confirm'

# The times stopping the server and closing its HTTP session have, as the bot
# closes. Together less than the shutdown.STEP_TIME_LIMIT the bot gives
# ``OAuthServer.stop``, so that the session is closed in time.
SERVER_STOP_TIME_LIMIT = 3.0
SESSION_CLOSE_TIME_LIMIT = 1.0

# What the member is told, privately, when their account couldn't be linked.
LINK_FAILED_TEXT = (
    "I couldn't link your Codeforces account. Try `/handle identify` again, or "
    'ask a moderator if it keeps failing.'
)
# ... and when it can't be linked for a reason that trying again won't change,
# such as another member having linked the handle; ``reason`` is that of the
# ``handle_linking.HandleLinkError``.
LINK_REFUSED_TEXT = (
    "I couldn't link your Codeforces account: {reason} Ask a moderator to sort it out."
)
# ... and when it is linked, but the member didn't get their rank role.
LINKED_ROLE_PROBLEM_TEXT = (
    "Your Codeforces account is linked, but I couldn't give you your rank role: "
    '{problem}. Ask a moderator to fix the role.'
)
# ... and when they have a handle already: /handle identify refuses then, and so
# does the sign-in if they got one since.
ALREADY_LINKED_TEXT = (
    'You have already linked a Codeforces handle. To change it, ask a moderator.'
)
# ... and when whoever signed in pressed Don't link. It doesn't name the account,
# as the member may have forwarded the link to someone else.
SIGN_IN_DECLINED_TEXT = (
    'Whoever signed in to Codeforces with your link chose not to link it, so '
    'nothing was linked. Use `/handle identify` to try again.'
)


@dataclass
class OAuthPending:
    """A sign-in that a member started, until Codeforces sends them back.

    ``interaction`` is that of the slash command that started it, through
    which the member hears how it went; None for the prefix command, whose
    member hears by direct message.
    """

    user_id: int
    guild_id: int
    interaction: discord.Interaction | None
    created_at: float


@dataclass
class OAuthConfirmation:
    """A sign-in that Codeforces sent back, until whoever signed in answers
    the page that names the Discord member: the account they signed in as.
    """

    pending: OAuthPending
    user: cf.User
    created_at: float


class OAuthStateStore:
    """In memory: the states of sign-ins started, and the sign-ins waiting
    for an answer on the page that names the member.
    """

    def __init__(self) -> None:
        self._pending: dict[str, OAuthPending] = {}
        # By state: sign-ins that Codeforces sent back, while the callback
        # checks them, so that a revoke meanwhile still reaches them, with when
        # each was sent back.
        self._exchanging: dict[str, tuple[OAuthPending, float]] = {}
        self._confirmations: dict[str, OAuthConfirmation] = {}

    def create(
        self,
        user_id: int,
        guild_id: int,
        *,
        interaction: discord.Interaction | None = None,
    ) -> str:
        """A new state for a sign-in by ``user_id`` in ``guild_id``, started
        by the slash command of ``interaction``, or by the prefix command.
        """
        self._prune()
        state = secrets.token_urlsafe(32)
        self._pending[state] = OAuthPending(
            user_id=user_id,
            guild_id=guild_id,
            interaction=interaction,
            created_at=time.monotonic(),
        )
        return state

    def consume(self, state: str) -> OAuthPending | None:
        """The sign-in of ``state``, once, as Codeforces sends it back: None if
        there is none or its time ran out. It waits for ``hold`` meanwhile.
        """
        self._prune()
        pending = self._pending.pop(state, None)
        if pending is not None:
            self._exchanging[state] = (pending, time.monotonic())
        return pending

    def release(self, state: str) -> None:
        """Stop waiting for ``hold`` for the sign-in of ``state``: its callback
        has finished, whether or not it held it.
        """
        self._exchanging.pop(state, None)

    def has_pending(self, user_id: int) -> bool:
        self._prune()
        return any(p.user_id == user_id for p in self._pending.values())

    def hold(self, state: str, user: cf.User) -> str | None:
        """Keep the sign-in of ``state``, consumed, as ``user`` until whoever
        signed in answers the page, for 5 minutes from now; the token that
        answers it. None if it was revoked since it was consumed.
        """
        self._prune()
        exchanging = self._exchanging.pop(state, None)
        if exchanging is None:
            return None
        pending, _ = exchanging
        token = secrets.token_urlsafe(32)
        self._confirmations[token] = OAuthConfirmation(
            pending=pending, user=user, created_at=time.monotonic()
        )
        return token

    def take(self, token: str) -> OAuthConfirmation | None:
        """The sign-in that ``token`` answers, once: None if there is none, it
        was answered already, or its time ran out.
        """
        self._prune()
        return self._confirmations.pop(token, None)

    def peek(self, token: str) -> OAuthConfirmation | None:
        """The sign-in that ``token`` answers, left waiting; None if there is
        none.
        """
        self._prune()
        return self._confirmations.get(token)

    def revoke(self, user_id: int) -> None:
        """Forget every sign-in of a user, started or waiting for an answer,
        so that none of their old links can link anything.
        """
        for state in [s for s, p in self._pending.items() if p.user_id == user_id]:
            del self._pending[state]
        for state in [
            s for s, (p, _) in self._exchanging.items() if p.user_id == user_id
        ]:
            del self._exchanging[state]
        waiting = [
            token
            for token, held in self._confirmations.items()
            if held.pending.user_id == user_id
        ]
        for token in waiting:
            del self._confirmations[token]

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            s for s, p in self._pending.items() if now - p.created_at > _STATE_TTL
        ]
        for s in expired:
            del self._pending[s]
        stuck = [
            s
            for s, (_, sent_back_at) in self._exchanging.items()
            if now - sent_back_at > _EXCHANGE_TTL
        ]
        for s in stuck:
            del self._exchanging[s]
        answered_too_late = [
            token
            for token, held in self._confirmations.items()
            if now - held.created_at > _CONFIRM_TTL
        ]
        for token in answered_too_late:
            del self._confirmations[token]


def build_auth_url(client_id: str, redirect_uri: str, state: str) -> str:
    params = {
        'response_type': 'code',
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'scope': 'openid',
        'state': state,
    }
    return f'{_CF_AUTHORIZE_URL}?{urlencode(params)}'


async def exchange_code(
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    session: aiohttp.ClientSession,
) -> dict[str, Any]:
    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'client_id': client_id,
        'client_secret': client_secret,
        'redirect_uri': redirect_uri,
    }
    async with session.post(_CF_TOKEN_URL, data=data) as resp:
        body = await resp.json()
        if resp.status != 200:
            raise ValueError(f'Token exchange failed: {body}')
        return body  # type: ignore[no-any-return]  # Codeforces' token answer, a JSON object


def decode_id_token(
    id_token: str,
    client_secret: str,
    client_id: str,
) -> dict[str, Any]:
    """The claims of Codeforces' ID token, checked: its signature, audience
    and issuer, and its times, which it must have.
    """
    return jwt.decode(
        id_token,
        client_secret,
        algorithms=['HS256'],
        audience=client_id,
        issuer=_CF_ISSUER,
        options={'require': ['exp', 'iat']},
    )


def _describe(error: BaseException) -> str:
    """``error`` for the log: 'Type: message', or the type alone, as a timeout
    has no message. Not its repr, which for an aiohttp error holds the headers
    of the request and of the answer.
    """
    detail = str(error)
    return f'{type(error).__name__}: {detail}' if detail else type(error).__name__


_SUCCESS_HTML = """\
<!DOCTYPE html>
<html><head><title>Success</title></head>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h1>&#10004; Account linked!</h1>
<p>You can close this tab.</p>
</body></html>"""

_LINKED_WITH_A_NOTE_HTML = """\
<!DOCTYPE html>
<html><head><title>Linked</title></head>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h1>&#10004; Account linked</h1>
<p>{note}</p>
<p>You can close this tab.</p>
</body></html>"""

_ERROR_HTML = """\
<!DOCTYPE html>
<html><head><title>Error</title></head>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h1>Something went wrong</h1>
<p>{message}</p>
</body></html>"""

# Every value in it is escaped, and set apart with <bdi>, so that a name with
# right-to-left marks can't reorder the sentence around it. It names the member
# by their username first, which is theirs alone, and only then by the name
# the server shows, which they can set to anyone's. Link needs the box
# ticked first, so that one stray click can't link; Don't link doesn't. The
# form's action is relative, so that it goes wherever the callback is, behind
# a proxy too.
_CONFIRM_HTML = """\
<!DOCTYPE html>
<html><head><title>Link your Codeforces account?</title></head>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h1>Link your Codeforces account?</h1>
<p>Link the Codeforces account <b><bdi>{handle}</bdi></b> to the Discord account
<b>@<bdi>{username}</bdi></b>, shown as &quot;<bdi>{member}</bdi>&quot; in the server
<b><bdi>{guild}</bdi></b>?</p>
<p>Link it only if the Discord account @<bdi>{username}</bdi> is yours. If it
isn't, press Don't link: whoever sent you the sign-in link would get your
account.</p>
<form method="post" action="confirm">
<input type="hidden" name="token" value="{token}">
<p><label><input type="checkbox" name="mine" value="yes" required>
The Discord account @<bdi>{username}</bdi> is mine</label></p>
<button type="submit" name="action" value="link">Link</button>
<button type="submit" name="action" value="decline" formnovalidate>Don't link</button>
</form>
</body></html>"""

_DECLINED_HTML = """\
<!DOCTYPE html>
<html><head><title>Not linked</title></head>
<body style="font-family:sans-serif;text-align:center;padding-top:80px">
<h1>Nothing was linked</h1>
<p>You can close this tab.</p>
</body></html>"""

_EXPIRED_TEXT = 'Link expired or already used. Please run the command again.'
_NOT_TICKED_TEXT = (
    'Nothing was linked: first tick the box that says the Discord account is '
    'yours. Go back to answer the page again.'
)
_NOT_A_FORM_TEXT = 'That was not an answer to the page. Nothing was linked.'

# For every page: never kept, never framed, and the callback's address, which
# holds the code, never sent on.
_PAGE_HEADERS = {
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
}

_ACTIONS = ('link', 'decline')


def _page(text: str) -> web.Response:
    return web.Response(text=text, content_type='text/html', headers=_PAGE_HEADERS)


def _error_page(message: str) -> web.Response:
    """A page of ``message``, which must be HTML already: escape what isn't."""
    return _page(_ERROR_HTML.format(message=message))


def _secure_cookie() -> bool:
    """Whether the cookie is for HTTPS alone: when the callback is on HTTPS.
    On plain HTTP it can't be, as browsers drop such a cookie there but on
    localhost.
    """
    from tle import constants

    redirect = constants.OAUTH_REDIRECT_URI or ''
    return redirect.lower().startswith('https://')


@dataclass
class _Reply:
    """A page as it was sent, for the browser with the cookie ``token``."""

    token: str
    text: str
    at: float


def _cookie_is(request: web.Request, token: str) -> bool:
    """Whether ``request`` comes with the cookie of ``token``."""
    cookie = request.cookies.get(CONFIRM_COOKIE)
    if not cookie:
        return False
    return secrets.compare_digest(cookie.encode(), token.encode())


class OAuthServer:
    def __init__(self, bot: Any, state_store: OAuthStateStore, port: int) -> None:
        self.bot = bot
        self.state_store = state_store
        self.port = port
        self._session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        # What each page said, for the browser that holds its cookie to see
        # again: a reload of the page, by state, and a second press of one of
        # its buttons, by token. Kept for _CONFIRM_TTL.
        self._shown: dict[str, _Reply] = {}
        self._answered: dict[str, _Reply] = {}
        # By token: the answers being made, for a second press meanwhile to
        # wait for.
        self._answering: dict[str, asyncio.Future[str]] = {}

    def make_app(self) -> web.Application:
        """The web app: Codeforces' callback, and the page's answer."""
        app = web.Application()
        app.router.add_get('/callback', self._handle_callback)
        app.router.add_post('/confirm', self._handle_confirm)
        return app

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        self._runner = web.AppRunner(self.make_app())
        await self._runner.setup()
        site = web.TCPSite(self._runner, '0.0.0.0', self.port)
        await site.start()
        logger.info('OAuth callback server listening on port %d', self.port)

    async def stop(self) -> bool:
        """Stop the server, then close its HTTP session, each within a time
        limit; whether both finished.

        The session closes even if the server fails to stop, or is still
        stopping (a callback in progress can hold it up), when its time runs
        out.
        """
        return await run_steps(
            (
                Step('stop the server', self._stop_server, SERVER_STOP_TIME_LIMIT),
                Step(
                    'close its HTTP session',
                    self._close_session,
                    SESSION_CLOSE_TIME_LIMIT,
                ),
            ),
            logger=logger,
            what='OAuth server',
        )

    async def _stop_server(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def _close_session(self) -> None:
        if self._session:
            await self._session.close()

    async def _handle_callback(self, request: web.Request) -> web.Response:
        """Codeforces sending whoever signed in back: the page that asks them
        whether to link the account to the member who started the sign-in.
        Nothing is linked before they answer, and the member hears nothing
        about the account; only that it failed, if it did.
        """
        self._drop_old_pages()
        state = request.query.get('state')
        code = request.query.get('code')
        error = request.query.get('error')

        if error:
            # Anyone can open the callback with any error, so it is escaped.
            return _error_page(f'Authorization denied: {html.escape(error)}')

        if not state or not code:
            return _error_page('Missing state or code parameter.')

        pending = self.state_store.consume(state)
        if pending is None:
            # The page reloaded, by the browser it was shown in: the same page,
            # while it can still be answered.
            shown = self._shown.get(state)
            if (
                shown is not None
                and _cookie_is(request, shown.token)
                and self.state_store.peek(shown.token) is not None
            ):
                return _page(shown.text)
            return _error_page(_EXPIRED_TEXT)

        try:
            return await self._held_page(state, code, pending)
        finally:
            # Whatever happened, it is no longer being checked.
            self.state_store.release(state)

    async def _held_page(
        self, state: str, code: str, pending: OAuthPending
    ) -> web.Response:
        """Check the sign-in of ``state`` with Codeforces and hold it: the page
        that asks whoever signed in whether to link it, or what went wrong.
        """
        from tle import constants

        try:
            assert constants.OAUTH_CLIENT_ID is not None
            assert constants.OAUTH_CLIENT_SECRET is not None
            assert constants.OAUTH_REDIRECT_URI is not None
            assert self._session is not None
            tokens = await exchange_code(
                code,
                constants.OAUTH_CLIENT_ID,
                constants.OAUTH_CLIENT_SECRET,
                constants.OAUTH_REDIRECT_URI,
                self._session,
            )
            if 'id_token' not in tokens:
                logger.error(
                    'Token response missing id_token. '
                    'Received keys: %s. Ensure your Codeforces OAuth app '
                    'has OpenID Connect enabled.',
                    list(tokens.keys()),
                )
                raise ValueError(
                    'Token response missing id_token; '
                    'check OAuth app OpenID Connect configuration'
                )
            claims = decode_id_token(
                tokens['id_token'],
                constants.OAUTH_CLIENT_SECRET,
                constants.OAUTH_CLIENT_ID,
            )
            handle = claims['handle']

            (user,) = await cf.user.info(handles=[handle])

            guild, member = self._member_of(pending)
            linked = await self.bot.user_db.handles.get_handle(member.id, guild.id)
        except (
            cf.CodeforcesApiError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ) as error:
            # Codeforces failing, at its token endpoint or through the client,
            # is no bug, and trying again may work, so the member is told to.
            # The client warns when its own calls fail for long; the token
            # endpoint is outside it, so its failures are only logged here, as
            # is a dropped connection to Discord. A timeout at the token
            # endpoint is an asyncio.TimeoutError, which is no
            # aiohttp.ClientError.
            logger.info(
                'Could not link the Codeforces account of user %d: %s',
                pending.user_id,
                _describe(error),
            )
            return await self._link_failed(pending)
        except Exception:
            logger.exception('OAuth callback error')
            return await self._link_failed(pending)

        if linked:
            return await self._already_linked(pending)

        token = self.state_store.hold(state, user)
        if token is None:
            # Revoked while Codeforces was asked: a new /handle identify, or a
            # handle set meanwhile.
            return _error_page(_EXPIRED_TEXT)
        text = _CONFIRM_HTML.format(
            handle=html.escape(user.handle),
            member=html.escape(member.display_name),
            username=html.escape(member.name),
            guild=html.escape(guild.name),
            token=html.escape(token),
        )
        self._shown[state] = _Reply(token, text, time.monotonic())
        response = _page(text)
        response.set_cookie(
            CONFIRM_COOKIE,
            token,
            max_age=_CONFIRM_TTL,
            httponly=True,
            samesite='Strict',
            secure=_secure_cookie(),
        )
        return response

    async def _handle_confirm(self, request: web.Request) -> web.Response:
        """The answer to the page: link the account, or don't.

        Only the browser that signed in can answer, with the form's token and
        the cookie that holds it, within 5 minutes of signing in. The first
        answer counts; pressing a button again, or sending the answer again on
        a refresh, shows what it did, once it has. So an answer leaves the
        cookie to run out: its token is spent, and can only show that page.
        """
        self._drop_old_pages()
        try:
            form = await request.post()
        except Exception as error:
            # Anyone can send anything here, so it is no bug of the bot's.
            logger.info(
                'Refused an answer to the sign-in page that was no form: %s',
                _describe(error),
            )
            return _error_page(html.escape(_NOT_A_FORM_TEXT))
        token = form.get('token')
        action = form.get('action')
        if (
            not isinstance(token, str)
            or not token
            or action not in _ACTIONS
            or not _cookie_is(request, token)
        ):
            # Not the page's form, from the browser it was shown in: any cookie
            # it has is left alone.
            return _error_page(_EXPIRED_TEXT)
        if action == 'link' and form.get('mine') != 'yes':
            return _error_page(html.escape(_NOT_TICKED_TEXT))
        held = self.state_store.take(token)
        if held is None:
            answering = self._answering.get(token)
            if answering is not None:
                # Pressed again while the first answer is being made: what it
                # did, once it has.
                try:
                    text = await asyncio.shield(answering)
                except asyncio.CancelledError:
                    if not answering.cancelled():
                        raise
                    return self._forgotten(_error_page(_EXPIRED_TEXT))
                return _page(text)
            answered = self._answered.get(token)
            if answered is not None:
                return _page(answered.text)
            return self._forgotten(_error_page(_EXPIRED_TEXT))
        answering = asyncio.get_running_loop().create_future()
        self._answering[token] = answering
        try:
            response = await self._answer(held, action)
            assert response.text is not None
            self._answered[token] = _Reply(token, response.text, time.monotonic())
            answering.set_result(response.text)
        finally:
            del self._answering[token]
            if not answering.done():
                answering.cancel()
        return response

    async def _answer(self, held: OAuthConfirmation, action: str) -> web.Response:
        """Link the account of ``held``, or not, as ``action`` says; the page
        that says how it went.
        """
        pending = held.pending
        if action == 'decline':
            logger.info(
                'The Codeforces sign-in of user %d was not confirmed, so nothing '
                'was linked',
                pending.user_id,
            )
            declined = discord.Embed(
                description=SIGN_IN_DECLINED_TEXT, color=discord.Color.orange()
            )
            await self._tell(pending, declined)
            return _page(_DECLINED_HTML)

        user = held.user
        try:
            guild, member = self._member_of(pending)
            # A handle set since the sign-in started, by a moderator or with
            # /link, is never replaced from here: checked as it is written.
            result = await handle_linking.link_handle(
                self.bot.user_db, guild, member, user, replace=False
            )
        except handle_linking.AlreadyLinkedError:
            return await self._already_linked(pending)
        except handle_linking.HandleLinkError as error:
            # Not the bot's fault, and the same however often it is tried, so
            # the member hears why rather than to try again.
            logger.info(
                'Could not link the Codeforces account of user %d: %s',
                pending.user_id,
                error,
            )
            refused = LINK_REFUSED_TEXT.format(reason=error)
            await self._tell(
                pending, discord.Embed(description=refused, color=discord.Color.red())
            )
            # The page says it too, in case the message can't reach them; it
            # shows no Markdown, so without the code spans' backticks.
            page = html.escape(refused.replace('`', ''))
            return _error_page(page)
        except (
            cf.CodeforcesApiError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
        ) as error:
            logger.info(
                'Could not link the Codeforces account of user %d: %s',
                pending.user_id,
                _describe(error),
            )
            return await self._link_failed(pending)
        except Exception:
            logger.exception('OAuth confirmation error')
            return await self._link_failed(pending)

        # Outside the try above: the account is linked, whatever happens to
        # the message that says so.
        from tle.cogs.handles import _make_profile_embed

        await self._tell(pending, _make_profile_embed(member, user, mode='set'))
        if result.role_problem is None:
            return _page(_SUCCESS_HTML)
        note = LINKED_ROLE_PROBLEM_TEXT.format(problem=result.role_problem)
        await self._tell(
            pending, discord.Embed(description=note, color=discord.Color.orange())
        )
        page = html.escape(note.replace('`', ''))
        return _page(_LINKED_WITH_A_NOTE_HTML.format(note=page))

    def _drop_old_pages(self) -> None:
        """Forget the pages kept to show again for longer than _CONFIRM_TTL."""
        now = time.monotonic()
        for kept in (self._shown, self._answered):
            for old in [k for k, r in kept.items() if now - r.at > _CONFIRM_TTL]:
                del kept[old]

    def _member_of(self, pending: OAuthPending) -> tuple[discord.Guild, discord.Member]:
        """The server and member of ``pending``; ``ValueError`` if either is
        gone.
        """
        guild = self.bot.get_guild(pending.guild_id)
        if guild is None:
            raise ValueError('Guild not found')
        member = guild.get_member(pending.user_id)
        if member is None:
            raise ValueError('Member not found in guild')
        return guild, member

    @staticmethod
    def _forgotten(response: web.Response) -> web.Response:
        """``response``, which also clears the cookie: its token can answer
        nothing, and no page is kept for it.
        """
        response.del_cookie(CONFIRM_COOKIE)
        return response

    async def _already_linked(self, pending: OAuthPending) -> web.Response:
        """Tell the member that they have a handle already, so nothing was
        linked; the page that says so.
        """
        logger.info(
            'Did not link a Codeforces account to user %d, who has a handle already',
            pending.user_id,
        )
        refused = discord.Embed(
            description=ALREADY_LINKED_TEXT, color=discord.Color.red()
        )
        await self._tell(pending, refused)
        return _error_page(html.escape(ALREADY_LINKED_TEXT))

    async def _link_failed(self, pending: OAuthPending) -> web.Response:
        """Tell the member who signed in that linking failed, and to try
        again; the page that says so.
        """
        failed = discord.Embed(description=LINK_FAILED_TEXT, color=discord.Color.red())
        await self._tell(pending, failed)
        return _error_page(
            'An error occurred. Please try the command again in Discord.'
        )

    async def _tell(self, pending: OAuthPending, embed: discord.Embed) -> None:
        """Tell the member who signed in how it went, in ``embed``.

        The slash command's interaction answers them privately; without one,
        they get a direct message. Nothing is ever posted in a channel, so if
        neither works, it is only logged.
        """
        interaction = pending.interaction
        try:
            if interaction is not None:
                await interaction.followup.send(embed=embed, ephemeral=True)
                return
            user = self.bot.get_user(pending.user_id)
            if user is None:
                logger.info(
                    'Could not tell user %d how linking their Codeforces account '
                    'went: they are not in any server of the bot',
                    pending.user_id,
                )
                return
            await user.send(embed=embed)
        except discord.HTTPException as exc:
            # Direct messages closed, or the interaction expired.
            logger.info(
                'Could not tell user %d how linking their Codeforces account went: %s',
                pending.user_id,
                exc,
            )
        except Exception:
            # Whatever went wrong, the page the member sees says how it went.
            logger.exception(
                'Could not tell user %d how linking their Codeforces account went',
                pending.user_id,
            )
