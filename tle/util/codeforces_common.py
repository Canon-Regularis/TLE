import datetime
import functools
import itertools
import json
import logging
import math
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from tle import constants
from tle.util import codeforces_api as cf, db, events, markdown
from tle.util.cache import CacheSystem, ContestNotFound

if TYPE_CHECKING:
    from tle.__main__ import TLEBot
    from tle.util.context import GuildContext

logger = logging.getLogger(__name__)

# The user database and the Codeforces caches, once initialize has set them
# up; get_user_db and get_cf_cache give them.
user_db: db.UserDbConn | None = None
cf_cache: CacheSystem | None = None

# Event system
event_sys = events.EventSystem()

_contest_id_to_writers_map: dict[int, list[str]] | None = None

active_groups: defaultdict[str, set[int]] = defaultdict(set)


async def initialize(bot: 'TLEBot', nodb: bool) -> None:
    global cf_cache
    global user_db
    global event_sys
    global _contest_id_to_writers_map

    await cf.initialize()

    if nodb:
        user_db = db.DummyUserDbConn()
    else:
        user_db = db.UserDbConn(str(constants.USER_DB_FILE_PATH))
        await user_db.connect()

    cache_db = db.CacheDbConn(str(constants.CACHE_DB_FILE_PATH))
    try:
        await cache_db.connect()
        cf_cache = CacheSystem(cache_db)
        # It reads the caches from disk, which can fail, or be cut short by a
        # stop, too.
        await cf_cache.run()
    except BaseException:
        # Not yet the bot's, so its close() wouldn't reach them, and the
        # connections' threads would keep the process alive.
        await cache_db.close()  # nothing to do if it never opened
        if not nodb:
            await user_db.close()
        raise

    # Attach services to bot for cog access via self.bot
    bot.user_db = user_db
    bot.cf_cache = cf_cache
    bot.event_sys = event_sys

    _contest_id_to_writers_map = _load_contest_writers()


def get_user_db() -> db.UserDbConn:
    """The user database. ``RuntimeError`` before ``initialize``."""
    if user_db is None:
        raise RuntimeError('The user database is used before it is set up')
    return user_db


def get_cf_cache() -> CacheSystem:
    """The Codeforces caches. ``RuntimeError`` before ``initialize``."""
    if cf_cache is None:
        raise RuntimeError('The Codeforces caches are used before they are set up')
    return cf_cache


def _load_contest_writers() -> dict[int, list[str]] | None:
    """The writers of each contest, by contest id, from the contest writers
    file; None without the file.
    """
    try:
        with open(constants.CONTEST_WRITERS_JSON_FILE_PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        # The file is optional, so its absence is no news for the log channel.
        logger.info('JSON file containing contest writers not found')
        return None
    writers = {
        contest['id']: [s.lower() for s in contest['writers']] for contest in data
    }
    logger.info('Contest writers loaded from JSON file')
    return writers


# algmyr's guard idea:
def user_guard(
    *, group: str, get_exception: Callable[[], Exception] | None = None
) -> Callable[..., Any]:
    active = active_groups[group]

    def guard(fun: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fun)
        async def f(
            self: Any, ctx: commands.Context, *args: Any, **kwargs: Any
        ) -> None:
            user = ctx.message.author.id
            if user in active:
                logger.info(f'{user} repeatedly calls {group} group')
                if get_exception is not None:
                    raise get_exception()
                return
            active.add(user)
            try:
                await fun(self, ctx, *args, **kwargs)
            finally:
                active.remove(user)

        return f

    return guard


def is_contest_writer(contest_id: int | None, handle: str) -> bool:
    """Whether ``handle`` wrote the contest ``contest_id``; never for no
    contest (None)."""
    if _contest_id_to_writers_map is None or contest_id is None:
        return False
    writers = _contest_id_to_writers_map.get(contest_id)
    return bool(writers and handle.lower() in writers)


_NONSTANDARD_CONTEST_INDICATORS = [
    'wild',
    'fools',
    'unrated',
    'surprise',
    'unknown',
    'friday',
    'q#',
    'testing',
    'marathon',
    'kotlin',
    'onsite',
    'experimental',
    'abbyy',
    'icpc',
]


def is_nonstandard_contest(contest: cf.Contest) -> bool:
    return any(
        string in contest.name.lower() for string in _NONSTANDARD_CONTEST_INDICATORS
    )


def is_nonstandard_problem(problem: cf.Problem) -> bool:
    return is_nonstandard_contest(
        get_cf_cache().contest_cache.get_contest(problem.contestId)
    ) or problem.matches_all_tags(['*special'])


async def linked_account(user_db: db.UserDbConn, handle: str) -> cf.User:
    """The Codeforces account of ``handle``, a handle a member linked: as
    stored with the link in ``user_db``, or, for a link made before accounts
    were stored with it, asked of Codeforces and stored.
    """
    user = await user_db.handles.fetch_cf_user(handle)
    if user is None:
        (user,) = await cf.user.info(handles=[handle])
        user = cf.fix_urls(user)
        await user_db.handles.cache_cf_user(user)
    return user


async def submissions_following_renames(
    handle: str,
) -> tuple[str, list[cf.Submission]]:
    """The account's handle now, and its submissions, for a ``handle`` kept
    since, as by a gitgud challenge or a duel.

    Codeforces answers submissions only under an account's current handle,
    but finds a renamed account under its old one, so a handle it no longer
    knows is looked up once, and the account asked under its new handle.
    """
    try:
        return handle, await cf.user.status(handle=handle)
    except cf.HandleNotFoundError:
        renamed = (await cf.resolve_redirects([handle], skip_filter=True)).get(handle)
        if renamed is None or renamed.handle == handle:
            raise
        return renamed.handle, await cf.user.status(handle=renamed.handle)


async def get_visited_contests(handles: list[str]) -> set[int]:
    """Returns a set of contest ids of contests that any of the given handles
    has at least one non-CE submission.

    The handles are asked about one after another, not all at once: each call
    then waits about a second for its turn, and a command's many calls aren't
    refused as a queue of their own making (see cf.CodeforcesBusyError).
    """
    user_submissions = [await cf.user.status(handle=handle) for handle in handles]
    problem_to_contests = get_cf_cache().problemset_cache.problem_to_contests

    contest_ids = []
    for sub in itertools.chain.from_iterable(user_submissions):
        if sub.verdict == 'COMPILATION_ERROR':
            continue
        try:
            contest = get_cf_cache().contest_cache.get_contest(sub.problem.contestId)
            problem_id = (sub.problem.name, contest.startTimeSeconds)
            contest_ids += problem_to_contests[problem_id]
        except ContestNotFound:
            pass
    return set(contest_ids)


# These are special rated-for-all contests which have a combined ranklist for
# onsite and online participants. The onsite participants have their
# submissions marked as out of competition. Just Codeforces things.
_RATED_FOR_ONSITE_CONTEST_IDS = [
    86,  # Yandex.Algorithm 2011 Round 2 https://codeforces.com/contest/86
    173,  # Croc Champ 2012 - Round 1 https://codeforces.com/contest/173
    335,  # MemSQL start[c]up Round 2 - online version https://codeforces.com/contest/335
]


def is_rated_for_onsite_contest(contest: cf.Contest) -> bool:
    return contest.id in _RATED_FOR_ONSITE_CONTEST_IDS


class ResolveHandleError(commands.CommandError):
    pass


class HandleCountOutOfBoundsError(ResolveHandleError):
    def __init__(self, mincnt: int, maxcnt: int) -> None:
        super().__init__(f'Number of handles must be between {mincnt} and {maxcnt}')


class FindMemberFailedError(ResolveHandleError):
    def __init__(self, member: str) -> None:
        super().__init__(
            f'Unable to convert {markdown.code(member)} to a server member'
        )


class AmbiguousMemberError(ResolveHandleError):
    def __init__(self, name: str) -> None:
        super().__init__(
            f'More than one member is called {markdown.escape(name)}.'
            ' Put ! before a mention of the one you mean, or before their ID.'
        )


class HandleNotRegisteredError(ResolveHandleError):
    def __init__(self, member: discord.abc.User) -> None:
        super().__init__(
            f'Codeforces handle for {member.mention} not found in database'
        )


class HandleIsVjudgeError(ResolveHandleError):
    HANDLES = """
        vjudge1 vjudge2 vjudge3 vjudge4 vjudge5
        luogu_bot1 luogu_bot2 luogu_bot3 luogu_bot4 luogu_bot5
    """.split()

    def __init__(self, handle: str) -> None:
        super().__init__(f"`{handle}`? I'm not doing that!\n\n(╯°□°）╯︵ ┻━┻")


class FilterError(commands.CommandError):
    """An argument a command can't use, refused as it is read, before
    Codeforces is asked anything: the use its cooldown counted is given back
    (see ``discord_common.send_error_if``).
    """

    costs_no_wait = True


class ParamParseError(FilterError):
    pass


def time_format(seconds: float) -> tuple[int, int, int, int]:
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return days, hours, minutes, seconds


def pretty_time_format(
    seconds: float,
    *,
    shorten: bool = False,
    only_most_significant: bool = False,
    always_seconds: bool = False,
) -> str:
    days, hours, minutes, seconds = time_format(seconds)
    timespec = [
        (days, 'day', 'days'),
        (hours, 'hour', 'hours'),
        (minutes, 'minute', 'minutes'),
    ]
    timeprint = [(cnt, singular, plural) for cnt, singular, plural in timespec if cnt]
    if not timeprint or always_seconds:
        timeprint.append((seconds, 'second', 'seconds'))
    if only_most_significant:
        timeprint = [timeprint[0]]

    def format_(triple: tuple[int, str, str]) -> str:
        cnt, singular, plural = triple
        return (
            f'{cnt}{singular[0]}'
            if shorten
            else f'{cnt} {singular if cnt == 1 else plural}'
        )

    return ' '.join(map(format_, timeprint))


def days_ago(t: float) -> str:
    days = (time.time() - t) / (60 * 60 * 24)
    if days < 1:
        return 'today'
    if days < 2:
        return 'yesterday'
    return f'{math.floor(days)} days ago'


async def _find_member(
    ctx: 'GuildContext', converter: Any, name: str
) -> discord.Member:
    """The member that ``name`` means: an ID, a mention, or a name that only one
    member has, as username, global name or nickname.
    """
    try:
        member: discord.Member = await converter.convert(ctx, name)
    except commands.CommandError:
        raise FindMemberFailedError(name)
    if name in (str(member.id), f'<@{member.id}>', f'<@!{member.id}>'):
        return member
    # The converter takes the first member with the name.
    if any(
        other.id != member.id and name in (other.name, other.global_name, other.nick)
        for other in ctx.guild.members
    ):
        raise AmbiguousMemberError(name)
    return member


async def resolve_handle_pairs(
    ctx: 'GuildContext',
    converter: Any,
    names: Iterable[str | discord.abc.User],
    *,
    mincnt: int = 1,
    maxcnt: int | None = 5,
    default_to_all_server: bool = False,
) -> list[tuple[str | discord.abc.User, str]]:
    """Pair each of ``names`` with the CF handle it means, in the order given and
    without duplicates.

    A member, or a user such as a command's author, means the handle they linked
    here, and so does a string that begins with ! and names a member. +server is
    paired with each handle linked in the server that no other name means, after
    the rest. Any other string is a raw CF handle, left unchanged.
    """
    unique = list(dict.fromkeys(names))
    if default_to_all_server and not unique:
        unique = ['+server']
    server_handles: list[str] = []
    if '+server' in unique:
        unique.remove('+server')
        linked = await get_user_db().handles.get_handles_for_guild(ctx.guild.id)
        server_handles = [handle for _, handle in linked if handle not in unique]
    # Counted before any lookup, so that a long list costs nothing.
    count = len(unique) + len(server_handles)
    if count < mincnt or (maxcnt is not None and maxcnt < count):
        raise HandleCountOutOfBoundsError(mincnt, maxcnt or 0)

    pairs: list[tuple[str | discord.abc.User, str]] = []
    for name in unique:
        if isinstance(name, str) and not name.startswith('!'):
            pairs.append((name, name))
            continue
        if name == '!':
            # It names nobody; looked up, the empty name is an error of
            # discord.py's own, not a member not found.
            raise FindMemberFailedError('!')
        member = (
            await _find_member(ctx, converter, name[1:])
            if isinstance(name, str)
            else name
        )
        handle = await get_user_db().handles.get_handle(member.id, ctx.guild.id)
        if handle is None:
            raise HandleNotRegisteredError(member)
        pairs.append((name, handle))
    named = {handle for _, handle in pairs}
    pairs += [('+server', handle) for handle in server_handles if handle not in named]

    for _, handle in pairs:
        if handle in HandleIsVjudgeError.HANDLES:
            raise HandleIsVjudgeError(handle)
    return pairs


async def resolve_handles(
    ctx: 'GuildContext',
    converter: Any,
    names: Iterable[str | discord.abc.User],
    *,
    mincnt: int = 1,
    maxcnt: int | None = 5,
    default_to_all_server: bool = False,
) -> list[str]:
    """The CF handles that ``names`` mean, as ``resolve_handle_pairs`` finds them,
    each once.
    """
    pairs = await resolve_handle_pairs(
        ctx,
        converter,
        names,
        mincnt=mincnt,
        maxcnt=maxcnt,
        default_to_all_server=default_to_all_server,
    )
    # Compared exactly: a ranklist finds a handle only as Codeforces spells it.
    return list(dict.fromkeys(handle for _, handle in pairs))


async def members_to_handles(
    members: Iterable[discord.Member],
    guild_id: int,
) -> list[str]:
    handles = []
    for member in members:
        handle = await get_user_db().handles.get_handle(member.id, guild_id)
        if handle is None:
            raise HandleNotRegisteredError(member)
        handles.append(handle)
    return handles


def filter_flags(
    args: Iterable[str], params: list[str]
) -> tuple[list[bool], list[str]]:
    """Which of ``params`` are among ``args``, and the other arguments.

    An empty argument says nothing, so it is in neither.
    """
    args = list(args)
    flags = [False] * len(params)
    rest = []
    for arg in args:
        if not arg:
            continue
        try:
            flags[params.index(arg)] = True
        except ValueError:
            rest.append(arg)
    return flags, rest


def negate_flags(*args: bool) -> list[bool]:
    return [not x for x in args]


# The lowest and highest ratings that Codeforces gives a problem, in hundreds.
MIN_PROBLEM_RATING = 800
MAX_PROBLEM_RATING = 3500
# Every problem rating, by its text.
PROBLEM_RATINGS = {
    str(rating): rating
    for rating in range(MIN_PROBLEM_RATING, MAX_PROBLEM_RATING + 1, 100)
}
# The first year a date argument may give: Codeforces began long after, and
# some platforms' mktime refuses earlier years.
_FIRST_DATE_YEAR = 1970
# The most digits a rating argument may have, so that a plot's axes and ranges
# stay within what floats hold.
_RATING_ARGUMENT_DIGITS = 4


def parse_date(arg: str) -> float:
    try:
        if len(arg) == 8:
            fmt = '%d%m%Y'
        elif len(arg) == 6:
            fmt = '%m%Y'
        elif len(arg) == 4:
            fmt = '%Y'
        else:
            raise ValueError
        date = datetime.datetime.strptime(arg, fmt)
        if date.year < _FIRST_DATE_YEAR:
            raise ValueError
        try:
            return time.mktime(date.timetuple())
        except OverflowError:
            # On Windows, mktime refuses years after about 3000, and a time
            # before the epoch, as 1 January 1970 is east of UTC.
            if date.year == _FIRST_DATE_YEAR:
                return 0.0
            raise
    except (ValueError, OverflowError):
        raise ParamParseError(f'{markdown.code(arg)} is an invalid date argument')


def parse_tags(args: Iterable[str], *, prefix: str) -> list[str]:
    """The tags among ``args`` that begin with ``prefix``, without it.

    An empty argument says nothing and is skipped; ``prefix`` alone is refused.
    A tag given twice counts once.
    """
    tags = []
    for arg in args:
        if not arg.startswith(prefix):
            continue
        if arg == prefix:
            raise ParamParseError('Problem tag cannot be empty.')
        tags.append(arg[len(prefix) :])
    return list(dict.fromkeys(tags))


def parse_rating(args: Iterable[str], default_value: int | None = None) -> int | None:
    """The problem rating among ``args``: the first made of decimal digits
    alone, which must be a rating Codeforces gives problems.
    """
    for arg in args:
        # isdigit would also take such as '²', which int() refuses.
        if not arg.isdecimal():
            continue
        if arg not in PROBLEM_RATINGS:
            raise ParamParseError(
                'Give a rating that is a multiple of 100 from'
                f' {MIN_PROBLEM_RATING} to {MAX_PROBLEM_RATING}.'
            )
        return PROBLEM_RATINGS[arg]
    return default_value


def _parse_rating_bound(arg: str) -> int:
    """The rating that ``arg``, an ``r>=`` or ``r<=`` argument, gives."""
    value = arg[3:]
    if not (value.isdecimal() and len(value) <= _RATING_ARGUMENT_DIGITS):
        raise ParamParseError(f'{markdown.code(arg)} is an invalid rating argument')
    return int(value)


# Canonical implementation lives in codeforces_api, next to the User type.
fix_urls = cf.fix_urls


class SubFilter:
    def __init__(self, rated: bool = True) -> None:
        self.team = False
        self.rated = rated
        self.dlo: float = 0
        self.dhi: float = 10**10
        self.rlo, self.rhi = 500, 3800
        self.types: list[str] = []
        self.tags: list[str] = []
        self.bantags: list[str] = []
        self.contests: list[str] = []
        self.indices: list[str] = []

    def parse(self, args: Iterable[str]) -> list[str]:
        args = list(dict.fromkeys(args))
        rest = []

        for arg in args:
            if not arg:
                continue  # an empty argument says nothing
            elif arg == '+team':
                self.team = True
            elif arg == '+contest':
                self.types.append('CONTESTANT')
            elif arg == '+outof':
                self.types.append('OUT_OF_COMPETITION')
            elif arg == '+virtual':
                self.types.append('VIRTUAL')
            elif arg == '+practice':
                self.types.append('PRACTICE')
            elif arg[0:2] == 'c+':
                self.contests.append(arg[2:])
            elif arg[0:2] == 'i+':
                self.indices.append(arg[2:])
            elif arg[0] == '+':
                if len(arg) == 1:
                    raise ParamParseError('Problem tag cannot be empty.')
                self.tags.append(arg[1:])
            elif arg[0] == '~':
                if len(arg) == 1:
                    raise ParamParseError('Problem tag cannot be empty.')
                self.bantags.append(arg[1:])
            elif arg[0:2] == 'd<':
                self.dhi = min(self.dhi, parse_date(arg[2:]))
            elif arg[0:3] == 'd>=':
                self.dlo = max(self.dlo, parse_date(arg[3:]))
            elif arg[0:3] in ['r<=', 'r>=']:
                rating = _parse_rating_bound(arg)
                if arg[1] == '>':
                    self.rlo = max(self.rlo, rating)
                else:
                    self.rhi = min(self.rhi, rating)
                self.rated = True
            else:
                rest.append(arg)

        self.types = self.types or [
            'CONTESTANT',
            'OUT_OF_COMPETITION',
            'VIRTUAL',
            'PRACTICE',
        ]
        return rest

    @staticmethod
    def filter_solved(submissions: list[cf.Submission]) -> list[cf.Submission]:
        """Filters and keeps only solved submissions.

        If a problem is solved multiple times the first accepted submission is
        kept. The unique id for a problem is
        (problem name, contest start time).
        """
        submissions.sort(key=lambda sub: sub.creationTimeSeconds)
        problems = set()
        solved_subs = []

        for submission in submissions:
            problem = submission.problem
            contest_id = problem.contestId
            contest = (
                None
                if contest_id is None
                else get_cf_cache().contest_cache.contest_by_id.get(contest_id)
            )
            if submission.verdict == 'OK':
                # Assume (name, contest start time) is a unique identifier for problems
                problem_key = (problem.name, contest.startTimeSeconds if contest else 0)
                if problem_key not in problems:
                    solved_subs.append(submission)
                    problems.add(problem_key)
        return solved_subs

    def filter_subs(self, submissions: list[cf.Submission]) -> list[cf.Submission]:
        submissions = SubFilter.filter_solved(submissions)
        filtered_subs = []
        for submission in submissions:
            problem = submission.problem
            contest_id = problem.contestId
            contest = (
                None
                if contest_id is None
                else get_cf_cache().contest_cache.contest_by_id.get(contest_id)
            )
            type_ok = submission.author.participantType in self.types
            date_ok = self.dlo <= submission.creationTimeSeconds < self.dhi
            tag_ok = problem.matches_all_tags(self.tags)
            bantag_ok = not problem.matches_any_tag(self.bantags)
            index_ok = not self.indices or any(
                index.lower() == problem.index.lower() for index in self.indices
            )
            contest_ok = not self.contests or (
                contest and contest.matches(self.contests)
            )
            team_ok = self.team or len(submission.author.members) == 1
            if self.rated:
                problem_ok = (
                    contest
                    and contest.id < cf.GYM_ID_THRESHOLD
                    and not is_nonstandard_problem(problem)
                )
                rating_ok = problem.rating and self.rlo <= problem.rating <= self.rhi
            else:
                # acmsguru and gym allowed
                problem_ok = (
                    not contest
                    or contest.id >= cf.GYM_ID_THRESHOLD
                    or not is_nonstandard_problem(problem)
                )
                rating_ok = True
            if (
                type_ok
                and date_ok
                and rating_ok
                and tag_ok
                and bantag_ok
                and team_ok
                and problem_ok
                and contest_ok
                and index_ok
            ):
                filtered_subs.append(submission)
        return filtered_subs

    def filter_rating_changes(
        self, rating_changes: list[cf.RatingChange]
    ) -> list[cf.RatingChange]:
        rating_changes = [
            change
            for change in rating_changes
            if self.dlo <= change.ratingUpdateTimeSeconds < self.dhi
        ]
        return rating_changes
