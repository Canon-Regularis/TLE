"""What the tests of the Contests, Reminders and RatedVc cogs share: the server's ids,
and the stand-ins for Discord's roles, members, channels and contexts, and for
Codeforces' contests.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

from tle.util import codeforces_api as cf
from tle.util.codeforces_api import Contest, Problem, RatingChange

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
BOT_CHANNEL_ID = 1_200_000_000_000_000_001
STAFF_CHANNEL_ID = 1_200_000_000_000_000_010
GENERAL_ID = 1_200_000_000_000_000_020  # neither a bot channel nor the staff channel
THREAD_ID = 1_200_000_000_000_000_030
PINGS_ROLE_ID = 1_300_000_000_000_000_001
OTHER_ROLE_ID = 1_300_000_000_000_000_002
BOT_ROLE_ID = 1_300_000_000_000_000_009
MEMBER_ID = 1_400_000_000_000_000_001
OTHER_ID = 1_400_000_000_000_000_002
THIRD_ID = 1_400_000_000_000_000_003
CONTEST_ID = 1950
CONTEST_NAME = 'Codeforces Round 1950'
# The bot's highest role is at this position.
BOT_POSITION = 10
EVERYONE = discord.Permissions(
    view_channel=True, send_messages=True, read_message_history=True
)
MORE_THAN_EVERYONE = EVERYONE | discord.Permissions(manage_messages=True)
# Why discord_common.self_assignable_problem refuses a role.
TLE_ROLE = 'the bot uses it to decide what members may do'
EXTRA_PERMISSIONS = 'it grants permissions beyond what everyone has'
TOO_HIGH = 'it is not below my highest role'
WAIT_TEXT = 'Generating ranklist, please wait...'


def make_role(
    guild: MagicMock,
    role_id: int,
    name: str,
    *,
    position: int = 3,
    permissions: discord.Permissions = EVERYONE,
) -> discord.Role:
    """A role that anyone may mention, in ``guild``."""
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={
            'id': role_id,
            'name': name,
            'position': position,
            'permissions': str(permissions.value),
            'mentionable': True,
        },
    )


def make_member(*held: discord.Role) -> MagicMock:
    """A member of the server, holding ``held``."""
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    member.display_name = 'Alice'
    member.mention = f'<@{MEMBER_ID}>'
    member.roles = list(held)
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def make_channel(channel_id: int) -> MagicMock:
    """A text channel; posts in it are recorded."""
    channel = MagicMock(spec=discord.TextChannel, id=channel_id)
    channel.mention = f'<#{channel_id}>'
    channel.send = AsyncMock()
    return channel


def make_thread(parent_id: int) -> MagicMock:
    """A thread in the channel ``parent_id``."""
    thread = MagicMock(spec=discord.Thread, id=THREAD_ID, parent_id=parent_id)
    thread.mention = f'<#{THREAD_ID}>'
    return thread


def make_ctx(guild: MagicMock, channel: MagicMock, author: MagicMock) -> MagicMock:
    """The context of a command ``author`` uses in ``channel``; its replies are
    recorded, and each is a message that can be deleted. Its command records
    whether the use its cooldown counted is given back.
    """
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    ctx.channel = channel
    ctx.author = author
    ctx.command = MagicMock(spec=commands.Command)
    reply = MagicMock(spec=discord.Message)
    reply.delete = AsyncMock()
    ctx.send = AsyncMock(return_value=reply)
    return ctx


def sent_embed(ctx: MagicMock) -> discord.Embed:
    """The embed of the one reply to ``ctx``."""
    ctx.send.assert_awaited_once()
    embed = ctx.send.await_args.kwargs['embed']
    assert isinstance(embed, discord.Embed)
    return embed


def make_contest(phase: str) -> Contest:
    return Contest(
        id=CONTEST_ID,
        name=CONTEST_NAME,
        startTimeSeconds=1_000_000,
        durationSeconds=7200,
        type='CF',
        phase=phase,
        preparedBy=None,
    )


def watermelon(contest: Contest) -> Problem:
    """The problem A of ``contest``."""
    return Problem(
        contestId=contest.id,
        problemsetName=None,
        index='A',
        name='Watermelon',
        type='PROGRAMMING',
        points=500.0,
        rating=800,
        tags=[],
    )


def make_change(handle: str, rank: int, delta: int) -> RatingChange:
    return RatingChange(
        contestId=CONTEST_ID,
        contestName=CONTEST_NAME,
        handle=handle,
        rank=rank,
        ratingUpdateTimeSeconds=0,
        oldRating=1500,
        newRating=1500 + delta,
    )


def data_lines(page: str) -> list[list[str]]:
    """The cells of each row of standings on ``page``, without blanks."""
    return [
        line.split()
        for line in page.splitlines()
        if line.split() and line.split()[0].isdigit()
    ]


async def from_a_command(work: Callable[[], Awaitable[Any]]) -> Any:
    """``work``, done in a task counted as a command's, as the bot's
    before-invoke hook counts it.
    """

    async def command() -> Any:
        cf.calls_from_command()
        return await work()

    return await asyncio.create_task(command())


def contest_cache(bot: MagicMock, contests: list[Contest]) -> None:
    """TLE's contest cache, holding ``contests``, as it is once loaded."""
    cache = MagicMock()
    cache.contests = list(contests)
    cache.get_contests_in_phase.side_effect = lambda phase: [
        contest for contest in cache.contests if contest.phase == phase
    ]
    bot.cf_cache.contest_cache = cache


def coming_contest() -> Contest:
    return Contest(
        id=CONTEST_ID,
        name=CONTEST_NAME,
        startTimeSeconds=int(time.time()) + 24 * 60 * 60,
        durationSeconds=7200,
        type='CF',
        phase='BEFORE',
        preparedBy=None,
    )


async def until(condition: Callable[[], bool]) -> None:
    """Wait until ``condition`` holds, as a listener's task gets to run."""
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError('never happened')
