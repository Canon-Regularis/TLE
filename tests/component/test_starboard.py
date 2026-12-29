"""Tests for the starboard (tle.cogs.starboard): its commands, and the
listener that reposts a message once it gets enough reactions.

The cog keeps its settings in a real user database in memory (the ``user_db``
fixture). Most tests call a command's callback, as discord.py does once it has
parsed the arguments, or the listener, as discord.py does when a member
reacts. The rest run commands as admins and members use them, on a bot set up
as TLEBot sets itself up: the access service's check and command tree, the
bot's error handler, real TLEContexts and TLE's own rule table. Discord itself
(the server, its channels and members, messages and interactions) is mocked.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from tle import constants
from tle.access.context import TLEContext
from tle.access.service import AccessService, AccessTree
from tle.access.settings import GuildAccess
from tle.cogs import starboard
from tle.cogs.starboard import (
    ADDED_WITHOUT_CHANNEL_TEXT,
    BAD_COLOUR_TEXT,
    FOLLOWING_DELETES_TEXT,
    KEEPING_REPOSTS_TEXT,
    SPOILER_FIELD,
    Starboard,
    StarboardCogError,
    parse_colour,
)
from tle.util import discord_common, markdown
from tle.util.db.user_db_conn import UserDbConn
from tle.util.discord_common import NOT_ALLOWED_MESSAGE, NOT_IN_A_THREAD_MESSAGE

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
OTHER_GUILD_ID = 1_100_000_000_000_000_002
STAFF_CHANNEL_ID = 1_200_000_000_000_000_010
GENERAL_ID = 1_200_000_000_000_000_020  # neither the staff channel nor a starboard
STARBOARD_ID = 1_200_000_000_000_000_030
OTHER_STARBOARD_ID = 1_200_000_000_000_000_031
THREAD_ID = 1_200_000_000_000_000_040
MODS_ID = 1_200_000_000_000_000_050  # a channel, not the staff channel
MODERATORS_ROLE_ID = 1_250_000_000_000_000_001
MESSAGE_ID = 1_300_000_000_000_000_001
REPOST_ID = 1_300_000_000_000_000_002
ADMIN_ID = 1_400_000_000_000_000_001
MEMBER_ID = 1_400_000_000_000_000_002
BOT_USER_ID = 1_400_000_000_000_000_050
# The bot, as a member of the server.
BOT = MagicMock(spec=discord.Member, id=BOT_USER_ID)
STAR = '\N{WHITE MEDIUM STAR}'
URL = 'https://e.com/cat.png'
GOLD = 0xFFD700
DEFAULT_COLOUR = constants._DEFAULT_COLOR  # 0xFFAA10
SUBCOMMANDS = [
    'add',
    'clear',
    'delete',
    'edit_color',
    'edit_threshold',
    'follow_deletes',
    'here',
    'remove',
]


@pytest.fixture(autouse=True)
def bot_not_timed_out() -> None:
    """The bot isn't timed out, until a test says it is."""
    BOT.is_timed_out.return_value = False


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by name, and no developer role."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


@pytest.fixture
def bot(user_db: UserDbConn) -> MagicMock:
    """TLE's bot, without an access service until a test gives it one."""
    bot = MagicMock(spec=commands.Bot)
    bot.user_db = user_db
    return bot


@pytest.fixture
def cog(bot: MagicMock) -> Starboard:
    return Starboard(bot)


@pytest.fixture
def ctx() -> MagicMock:
    """The context of a command an admin uses in the starboard channel; replies
    are recorded.
    """
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    ctx.channel = text_channel(STARBOARD_ID)
    ctx.send = AsyncMock()
    # A slash command's, unless a test says it was typed with ;.
    ctx.interaction = MagicMock(spec=discord.Interaction)
    return ctx


def text_channel(channel_id: int) -> MagicMock:
    """A channel that isn't age-restricted, without overwrites for members."""
    channel = MagicMock(
        spec=discord.TextChannel, id=channel_id, mention=f'<#{channel_id}>'
    )
    channel.is_nsfw.return_value = False
    channel.overwrites = {}
    return channel


async def run(cog: Starboard, name: str, ctx: MagicMock, *args: object) -> None:
    """Run the starboard command ``name``, as discord.py does once it has
    parsed ``args``.
    """
    await getattr(Starboard, name).callback(cog, ctx, *args)


def reply(ctx: MagicMock) -> str | None:
    """The text of the one reply to ``ctx``, which says the command worked."""
    ctx.send.assert_awaited_once_with(embed=ANY)
    embed = ctx.send.await_args.kwargs['embed']
    assert embed.colour == discord_common.embed_success('').colour
    return cast(str | None, embed.description)


async def refusal(cog: Starboard, name: str, ctx: MagicMock, *args: object) -> str:
    """The text of the error that command ``name`` raises for ``args``; the
    cog's error handler shows it to the admin.
    """
    with pytest.raises(StarboardCogError) as raised:
        await run(cog, name, ctx, *args)
    ctx.send.assert_not_awaited()
    return str(raised.value)


async def stored(user_db: UserDbConn) -> dict[str, tuple[int, int]]:
    """The server's starboard emojis, each with its threshold and colour."""
    return {
        row[0]: (row[1], row[2])
        for row in await user_db.database.fetchall(
            'SELECT emoji, threshold, color FROM starboard_emoji_v1 WHERE guild_id = ?',
            (GUILD_ID,),
        )
    }


def fields(embed: discord.Embed) -> dict[str, str | None]:
    return {field.name or '': field.value for field in embed.fields}


# Colours


@pytest.mark.parametrize('typed', ['#ffd700', 'ffd700', '0xFFD700', ' #FfD700 '])
def test_a_colour_is_six_hex_digits_after_an_optional_hash_or_0x(typed: str) -> None:
    assert parse_colour(typed) == GOLD


@pytest.mark.parametrize(
    'typed',
    [
        'gold',
        '#fd0',
        'fd0',  # not CSS's short form: int() read it as 0x000fd0
        'ffd7000',  # beyond the colours Discord takes
        '#ffd70g',
        '',
        '#',
        '0x',
        '##ffd700',
        '-ffd700',
        'ffd 700',
        '#ffd700ff',
    ],
)
def test_anything_else_gets_a_friendly_error(typed: str) -> None:
    with pytest.raises(StarboardCogError) as raised:
        parse_colour(typed)

    assert str(raised.value) == BAD_COLOUR_TEXT
    assert BAD_COLOUR_TEXT == 'Give the colour as six hex digits, such as `#ffd700`.'


# The commands


def test_the_access_rules_alone_decide_who_uses_the_starboard() -> None:
    # No role check of the starboard's own: /help offers its commands by the
    # access rules, which give them to admins, by role or by Manage Server.
    cog = Starboard(MagicMock(spec=commands.Bot))
    names = sorted(command.qualified_name for command in cog.walk_commands())

    assert names == ['starboard'] + [f'starboard {name}' for name in SUBCOMMANDS]
    for command in cog.walk_commands():
        assert command.checks == [], command.qualified_name


async def test_add_stores_the_emoji_with_its_threshold_and_colour(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)

    await run(cog, 'add', ctx, STAR, 5, '#ffd700')

    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) == (
        STARBOARD_ID,
        5,
        GOLD,
    )
    assert reply(ctx) == (
        f'Added {STAR}: a message that gets 5 {STAR} reactions is reposted in '
        f'<#{STARBOARD_ID}>, in colour `#ffd700`.'
    )


async def test_add_without_a_channel_says_how_to_choose_one(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await run(cog, 'add', ctx, STAR, 1, None)

    # Without a colour, the default one.
    assert await stored(user_db) == {STAR: (1, DEFAULT_COLOUR)}
    assert reply(ctx) == (
        f'Added {STAR}: once you use `/starboard here` in a channel, a message '
        f'that gets 1 {STAR} reaction is reposted there, in colour `#ffaa10`.'
    )


async def test_adding_an_emoji_again_replaces_its_threshold_and_colour(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await run(cog, 'add', ctx, STAR, 5, '#ffd700')
    await run(cog, 'add', ctx, STAR, 3, None)

    assert await stored(user_db) == {STAR: (3, DEFAULT_COLOUR)}


@pytest.mark.parametrize(
    ('name', 'args'),
    [('add', (STAR, 7, 'gold')), ('edit_color', (STAR, 'gold'))],
    ids=['add', 'edit_color'],
)
async def test_a_bad_colour_changes_nothing(
    cog: Starboard,
    ctx: MagicMock,
    user_db: UserDbConn,
    name: str,
    args: tuple[object, ...],
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)

    assert await refusal(cog, name, ctx, *args) == BAD_COLOUR_TEXT
    assert await stored(user_db) == {STAR: (5, GOLD)}


async def test_delete_removes_the_emoji_and_its_settings_but_not_its_reposts(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)

    await run(cog, 'delete', ctx, STAR)

    assert await stored(user_db) == {}
    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) is None
    assert await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)
    assert reply(ctx) == f'Deleted {STAR} and its settings. Its reposts stay.'


async def test_delete_of_an_emoji_that_isn_t_on_the_starboard_says_so(
    cog: Starboard, ctx: MagicMock
) -> None:
    # It used to say that it had removed the emoji.
    assert await refusal(cog, 'delete', ctx, STAR) == (
        f"{STAR} isn't a starboard emoji."
    )


async def test_edit_threshold_changes_how_many_reactions_a_message_needs(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)

    await run(cog, 'edit_threshold', ctx, STAR, 10)

    assert await stored(user_db) == {STAR: (10, GOLD)}
    assert reply(ctx) == f'A message now needs 10 {STAR} reactions to be reposted.'


async def test_edit_color_changes_the_colour_of_new_reposts(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, DEFAULT_COLOUR)

    await run(cog, 'edit_color', ctx, STAR, '0xFFD700')

    assert await stored(user_db) == {STAR: (5, GOLD)}
    assert reply(ctx) == f'New reposts for {STAR} are in colour `#ffd700`.'


@pytest.mark.parametrize(
    ('name', 'args'),
    [('edit_threshold', (10,)), ('edit_color', ('#ffd700',))],
    ids=['edit_threshold', 'edit_color'],
)
async def test_editing_an_emoji_that_wasn_t_added_says_to_add_it(
    cog: Starboard,
    ctx: MagicMock,
    user_db: UserDbConn,
    name: str,
    args: tuple[object, ...],
) -> None:
    # Choosing its channel doesn't add an emoji. These used to say that they
    # had changed it.
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)

    assert await refusal(cog, name, ctx, STAR, *args) == (
        f"{STAR} isn't a starboard emoji. Add it with `/starboard add`."
    )
    assert await stored(user_db) == {}


async def test_here_makes_this_channel_the_emoji_s_starboard_channel(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, OTHER_STARBOARD_ID)

    await run(cog, 'here', ctx, STAR)

    # It replaces the emoji's earlier channel, and keeps its threshold and colour.
    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) == (
        STARBOARD_ID,
        5,
        GOLD,
    )
    assert reply(ctx) == f'Reposts for {STAR} now go to <#{STARBOARD_ID}>.'


async def test_here_refuses_a_thread(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # The listener finds the starboard channel among the server's channels,
    # which leaves threads out, so nothing was ever reposted there.
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)
    ctx.channel = MagicMock(
        spec=discord.Thread,
        id=THREAD_ID,
        parent_id=STARBOARD_ID,
        mention=f'<#{THREAD_ID}>',
    )

    assert await refusal(cog, 'here', ctx, STAR) == NOT_IN_A_THREAD_MESSAGE
    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) is None


async def test_here_refuses_a_channel_the_bot_does_not_know(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # A slash command in a channel missing from discord.py's cache, such as a
    # thread it hasn't seen, comes with a PartialMessageable: no channel the
    # listener could find.
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)
    ctx.channel = MagicMock(
        spec=discord.PartialMessageable, id=THREAD_ID, mention=f'<#{THREAD_ID}>'
    )

    assert await refusal(cog, 'here', ctx, STAR) == NOT_IN_A_THREAD_MESSAGE
    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) is None


def test_here_takes_an_emoji_alone_as_its_help_says() -> None:
    # Its help used to offer a colour, which it never took.
    here = Starboard.here

    assert list(here.clean_params) == ['emoji']
    assert 'colo' not in f'{here.brief} {here.help}'.lower()


async def test_clear_stops_reposts_but_keeps_the_threshold_and_colour(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)

    await run(cog, 'clear', ctx, STAR)

    assert await user_db.starboard.get_starboard_entry(GUILD_ID, STAR) is None
    assert await stored(user_db) == {STAR: (5, GOLD)}
    assert reply(ctx) == (
        f'Stopped posting the starred messages of {STAR}. Its threshold and '
        'colour stay, ready for `/starboard here`.'
    )
    # As its help now says: it used to say that the colour goes too.
    assert 'keeps its threshold and colour' in (Starboard.clear.help or '')


async def test_clear_of_an_emoji_without_a_channel_says_so(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 5, GOLD)

    assert await refusal(cog, 'clear', ctx, STAR) == (
        f'{STAR} has no starboard channel.'
    )


async def test_remove_forgets_a_repost_so_that_the_message_can_be_reposted(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)

    await run(cog, 'remove', ctx, STAR, str(MESSAGE_ID))

    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)
    assert reply(ctx) == (
        f"Forgot that message's repost for {STAR}: it can be reposted again."
    )


async def test_remove_of_a_message_without_a_repost_says_so(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)
    other = str(MESSAGE_ID + 100)

    assert await refusal(cog, 'remove', ctx, STAR, other) == (
        f"That message hasn't been reposted with {STAR}."
    )
    # Nor with another emoji, by the repost's ID.
    assert await refusal(cog, 'remove', ctx, HEART, str(REPOST_ID)) == (
        f"That message hasn't been reposted with {HEART}."
    )
    assert await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


# The listener


@pytest.fixture
async def star(user_db: UserDbConn) -> None:
    """STAR is a starboard emoji: 3 reactions repost a message, in gold, in the
    starboard channel.
    """
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 3, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)


@pytest.fixture
def channels(bot: MagicMock) -> dict[int, MagicMock]:
    """The server's channels by id, as discord.py's cache finds them; the
    starboard channel records what is posted in it.
    """
    found: dict[int, MagicMock] = {}
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.get_channel.side_effect = found.get
    guild.members = []
    guild.me = BOT
    guild.name = 'KCPC'
    bot.get_guild.return_value = guild
    bot.get_channel.side_effect = found.get
    for channel_id in (STAFF_CHANNEL_ID, GENERAL_ID, STARBOARD_ID):
        found[channel_id] = text_channel(channel_id)
        found[channel_id].guild = guild
    found[STARBOARD_ID].send = AsyncMock(
        return_value=MagicMock(spec=discord.Message, id=REPOST_ID)
    )
    return found


@pytest.fixture
async def staff_channel(bot: MagicMock) -> AccessService:
    """The bot's access service, which knows the server's staff channel."""
    access = AccessService(bot)
    bot.access = access
    await access.change(GUILD_ID, lambda _: GuildAccess(staff_channel=STAFF_CHANNEL_ID))
    return access


def place(
    channels: dict[int, MagicMock],
    channel_id: int,
    *,
    thread: bool,
    private: bool = False,
) -> MagicMock:
    """The channel ``channel_id``, or a thread in it that the cache holds,
    public unless ``private``.
    """
    if not thread:
        return channels[channel_id]
    found = MagicMock(
        spec=discord.Thread,
        id=THREAD_ID,
        parent_id=channel_id,
        mention=f'<#{THREAD_ID}>',
    )
    # Not as MagicMock(parent=...), which sets the mock's own parent instead.
    found.parent = channels[channel_id]
    found.is_private.return_value = private
    channels[THREAD_ID] = found
    return found


@pytest.fixture
def roles(bot: MagicMock, channels: dict[int, MagicMock]) -> list[MagicMock]:
    """The server's roles, @everyone and Moderators, and MODS_ID, a channel
    that isn't the staff channel. Until a test says who can see a channel,
    every role can.
    """
    everyone = MagicMock(spec=discord.Role, id=GUILD_ID)
    moderators = MagicMock(spec=discord.Role, id=MODERATORS_ROLE_ID)
    bot.get_guild.return_value.roles = [everyone, moderators]
    channels[MODS_ID] = text_channel(MODS_ID)
    for channel in channels.values():
        seen_by(channel, everyone, moderators)
    return [everyone, moderators]


def seen_by(channel: MagicMock, *readers: MagicMock) -> None:
    """Let ``readers``, roles or members, and no one else see ``channel``. The
    bot sees it, and may do anything in it.
    """

    def permissions(reader: object) -> discord.Permissions:
        # As discord.py: it works out the permissions of roles and members.
        assert not isinstance(reader, discord.Object), 'not a role or member'
        if reader is BOT:
            return discord.Permissions.all()
        return discord.Permissions(view_channel=reader in readers)

    channel.permissions_for.side_effect = permissions


def starred(
    channel: MagicMock, reactions: int, content: str = 'A neat trick'
) -> MagicMock:
    """Message MESSAGE_ID in ``channel``, with ``reactions`` STAR reactions,
    which the channel fetches.
    """
    message = MagicMock(
        spec=discord.Message,
        id=MESSAGE_ID,
        channel=channel,
        content=content,
        type=discord.MessageType.default,
        attachments=[],
        embeds=[],
        jump_url=f'https://discord.com/channels/{GUILD_ID}/{channel.id}/{MESSAGE_ID}',
        created_at=datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc),
    )
    reaction = MagicMock(spec=discord.Reaction, count=reactions)
    reaction.__str__.return_value = STAR
    message.reactions = [reaction]
    message.author.__str__.return_value = 'fake_member'
    channel.fetch_message = AsyncMock(return_value=message)
    return message


async def react(cog: Starboard, channel_id: int) -> None:
    """A member reacts with STAR to message MESSAGE_ID, as discord.py tells
    the cog.
    """
    payload = MagicMock(
        spec=discord.RawReactionActionEvent,
        guild_id=GUILD_ID,
        channel_id=channel_id,
        message_id=MESSAGE_ID,
        emoji=discord.PartialEmoji(name=STAR),
    )
    await cog.on_raw_reaction_add(payload)


def repost(channels: dict[int, MagicMock]) -> discord.Embed:
    """The one repost in the starboard channel."""
    send = channels[STARBOARD_ID].send
    send.assert_awaited_once_with(embed=ANY)
    embed = send.await_args.kwargs['embed']
    assert isinstance(embed, discord.Embed)
    return embed


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize('thread', [False, True], ids=['channel', 'thread'])
async def test_a_message_that_gets_enough_reactions_is_reposted(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    thread: bool,
) -> None:
    channel = place(channels, GENERAL_ID, thread=thread)
    starred(channel, reactions=3)

    await react(cog, channel.id)

    embed = repost(channels)
    assert embed.colour == discord.Colour(GOLD)
    assert fields(embed)['Content'] == 'A neat trick'
    assert await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('staff_channel')
async def test_a_black_starboard_emoji_reposts_in_black(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    # #000000 is 0, which used to count as no colour: the reposts came in the
    # default one, though the reply to the admin had said black.
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 3, 0x000000)
    await user_db.starboard.set_starboard_channel(GUILD_ID, STAR, STARBOARD_ID)
    starred(channels[GENERAL_ID], reactions=3)

    await react(cog, GENERAL_ID)

    assert repost(channels).colour == discord.Colour(0x000000)


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize('thread', [False, True], ids=['channel', 'thread'])
async def test_a_message_in_the_staff_channel_is_never_reposted(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    thread: bool,
) -> None:
    channel = place(channels, STAFF_CHANNEL_ID, thread=thread)
    starred(channel, reactions=10)

    await react(cog, channel.id)

    channels[STARBOARD_ID].send.assert_not_awaited()
    # Nor even fetched: nothing of the staff channel's leaves it.
    channel.fetch_message.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize('thread', [False, True], ids=['channel', 'thread'])
async def test_a_message_that_some_readers_of_the_starboard_cannot_see_stays_put(
    cog: Starboard,
    channels: dict[int, MagicMock],
    roles: list[MagicMock],
    user_db: UserDbConn,
    thread: bool,
) -> None:
    # A channel for moderators alone, or a public thread in it: everyone can
    # read the starboard, so a repost would show it to them all.
    _, moderators = roles
    seen_by(channels[MODS_ID], moderators)
    channel = place(channels, MODS_ID, thread=thread)
    starred(channel, reactions=10)

    await react(cog, channel.id)

    channels[STARBOARD_ID].send.assert_not_awaited()
    channel.fetch_message.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_reaction_in_a_server_the_bot_has_left_reposts_nothing(
    cog: Starboard, bot: MagicMock, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    bot.get_guild.return_value = None  # gone from discord.py's cache
    starred(channels[GENERAL_ID], reactions=10)

    await react(cog, GENERAL_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_starboard_channel_that_takes_no_messages_gets_no_repost(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    # Its id now names a category, which holds no messages.
    send = channels[STARBOARD_ID].send
    channels[STARBOARD_ID] = MagicMock(spec=discord.CategoryChannel, id=STARBOARD_ID)
    starred(channels[GENERAL_ID], reactions=10)

    await react(cog, GENERAL_ID)

    send.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel', 'roles')
async def test_a_message_in_a_private_thread_stays_put(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    # Its channel is public, but only those added to the thread can read it.
    thread = place(channels, GENERAL_ID, thread=True, private=True)
    starred(thread, reactions=10)

    await react(cog, THREAD_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()
    thread.fetch_message.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize(
    ('source', 'thread', 'starboard_for_moderators'),
    [(GENERAL_ID, False, False), (GENERAL_ID, True, False), (MODS_ID, False, True)],
    ids=['a public channel', 'a public thread', 'both for moderators'],
)
async def test_a_message_every_reader_of_the_starboard_can_see_is_reposted(
    cog: Starboard,
    channels: dict[int, MagicMock],
    roles: list[MagicMock],
    source: int,
    thread: bool,
    starboard_for_moderators: bool,
) -> None:
    _, moderators = roles
    seen_by(channels[MODS_ID], moderators)
    if starboard_for_moderators:
        seen_by(channels[STARBOARD_ID], moderators)
    channel = place(channels, source, thread=thread)
    starred(channel, reactions=3)

    await react(cog, channel.id)

    assert fields(repost(channels))['Content'] == 'A neat trick'


@pytest.mark.usefixtures('star')
@pytest.mark.parametrize('service', [False, True], ids=['no service', 'no channel'])
async def test_with_no_staff_channel_known_any_channel_s_messages_are_reposted(
    cog: Starboard, bot: MagicMock, channels: dict[int, MagicMock], service: bool
) -> None:
    # Without an access service, as before the access rules, or without a
    # staff channel set, no channel is the staff channel.
    if service:
        bot.access = AccessService(bot)
    starred(channels[STAFF_CHANNEL_ID], reactions=3)

    await react(cog, STAFF_CHANNEL_ID)

    repost(channels)


@pytest.mark.usefixtures('star')
async def test_while_the_access_settings_need_repair_nothing_is_reposted(
    cog: Starboard,
    bot: MagicMock,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
) -> None:
    # The server's stored settings can't be read, so its staff channel is
    # unknown: any channel might be it.
    await user_db.set_access_settings(GUILD_ID, 'not json')
    access = AccessService(bot)
    access.use_user_db(user_db)
    await access.load()
    bot.access = access
    assert access.guild_access(GUILD_ID).broken
    channel = channels[GENERAL_ID]
    starred(channel, reactions=10)

    await react(cog, GENERAL_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()
    channel.fetch_message.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_message_whose_channel_the_bot_can_t_find_is_left_alone(
    cog: Starboard, channels: dict[int, MagicMock]
) -> None:
    # Such as a thread no longer in discord.py's cache: the reaction used to
    # raise AttributeError in the listener.
    await react(cog, THREAD_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()


@pytest.mark.parametrize(
    ('content', 'shown'),
    [
        ('||' + 'x' * 1100 + '||', '||' + 'x' * 1019 + '||…'),
        ('||a|| ' + 'x' * 1100, '||a|| ' + 'x' * 1017 + '…'),
        ('x' * 1021 + '||secret||', 'x' * 1021 + '…'),
        ('x' * 1022 + '||secret||', 'x' * 1022 + '…'),
        ('x' * 1018 + '||ab||cd||', 'x' * 1018 + '||a||…'),
    ],
    ids=['across', 'before', 'at the cut', 'half a mark', 'a second one'],
)
def test_a_spoiler_that_a_cut_would_open_stays_closed(content: str, shown: str) -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3, content=content)

    shown_text = fields(Starboard.prepare_embed(message, GOLD))['Content']

    assert shown_text == shown
    assert shown_text is not None and len(shown_text) <= 1024
    assert shown_text.count('||') % 2 == 0


@pytest.mark.parametrize(
    ('length', 'shown'),
    [(1024, 'x' * 1024), (1025, 'x' * 1023 + '…'), (2000, 'x' * 1023 + '…')],
    ids=['1024', '1025', '2000'],
)
def test_a_long_message_is_cut_short_in_its_repost(length: int, shown: str) -> None:
    # Discord refuses a field longer than 1024 characters, so such a message
    # was never reposted. The repost links to the whole of it.
    message = starred(text_channel(GENERAL_ID), reactions=3, content='x' * length)

    embed = Starboard.prepare_embed(message, GOLD)

    assert fields(embed)['Content'] == shown
    assert fields(embed)['Jump to'] == f'[Original]({message.jump_url})'


# Spoilers, age limits and members' own permissions


def attachment(filename: str, description: str | None = None) -> MagicMock:
    """A file attached to a message; Discord marks a spoiler by its name."""
    file = MagicMock(spec=discord.Attachment, filename=filename)
    file.description = description
    file.url = f'https://cdn.discordapp.com/attachments/1/2/{filename}'
    file.is_spoiler.return_value = filename.startswith('SPOILER_')
    return file


@pytest.mark.parametrize('filename', ['SPOILER_cat.png', 'SPOILER_notes.pdf'])
def test_a_spoiler_attachment_is_linked_as_a_spoiler_never_shown(
    filename: str,
) -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    file = attachment(filename)
    message.attachments = [file]

    embed = Starboard.prepare_embed(message, GOLD)

    assert embed.image.url is None
    shown = fields(embed)[SPOILER_FIELD]
    assert shown == f'||[{filename.replace("_", chr(92) + "_")}]({file.url})||'
    assert 'Attachment' not in fields(embed)


@pytest.mark.parametrize(
    ('filename', 'image'), [('cat.png', True), ('notes.pdf', False)]
)
def test_an_attachment_that_is_no_spoiler_shows_as_before(
    filename: str, image: bool
) -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    file = attachment(filename)
    message.attachments = [file]

    embed = Starboard.prepare_embed(message, GOLD)

    assert embed.image.url == (file.url if image else None)
    assert SPOILER_FIELD not in fields(embed)


@pytest.mark.parametrize(
    ('content', 'shown'),
    [
        ('Look: ||https://e.com/cat.png||', False),
        ('||Look:\nhttps://e.com/cat.png||', False),
        ('Look: https://e.com/cat.png', True),
        ('||a spoiler|| and https://e.com/cat.png', True),
    ],
)
def test_an_image_link_in_a_spoiler_is_not_shown_as_the_image(
    content: str, shown: bool
) -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3, content=content)
    message.embeds = [MagicMock(spec=discord.Embed, type='image', url=URL)]

    embed = Starboard.prepare_embed(message, GOLD)

    assert embed.image.url == (URL if shown else None)
    # The text keeps its spoiler.
    assert fields(embed)['Content'] == content


@pytest.mark.usefixtures('star', 'staff_channel', 'roles')
@pytest.mark.parametrize('thread', [False, True], ids=['channel', 'thread'])
async def test_an_age_restricted_message_stays_out_of_a_normal_starboard(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn, thread: bool
) -> None:
    channels[GENERAL_ID].is_nsfw.return_value = True
    channel = place(channels, GENERAL_ID, thread=thread)
    starred(channel, reactions=10)

    await react(cog, channel.id)

    channels[STARBOARD_ID].send.assert_not_awaited()
    channel.fetch_message.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel', 'roles')
@pytest.mark.parametrize(
    'restricted', [(True, True), (False, True)], ids=['both', 'the starboard']
)
async def test_an_age_restricted_starboard_takes_any_message(
    cog: Starboard, channels: dict[int, MagicMock], restricted: tuple[bool, bool]
) -> None:
    source, board = restricted
    channels[GENERAL_ID].is_nsfw.return_value = source
    channels[STARBOARD_ID].is_nsfw.return_value = board
    starred(channels[GENERAL_ID], reactions=3)

    await react(cog, GENERAL_ID)

    assert fields(repost(channels))['Content'] == 'A neat trick'


def member_overwrite(channel: MagicMock, target: object, *, view: bool) -> None:
    channel.overwrites = {target: discord.PermissionOverwrite(view_channel=view)}


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_message_hidden_from_one_member_who_reads_the_starboard_stays_put(
    cog: Starboard,
    channels: dict[int, MagicMock],
    roles: list[MagicMock],
    user_db: UserDbConn,
) -> None:
    # Every role sees both channels, but an overwrite hides the source from one
    # member.
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    bot_guild(channels).members = [member]
    seen_by(channels[STARBOARD_ID], *roles, member)
    seen_by(channels[GENERAL_ID], *roles)
    member_overwrite(channels[GENERAL_ID], member, view=False)
    starred(channels[GENERAL_ID], reactions=10)

    await react(cog, GENERAL_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_member_whose_roles_combine_counts_as_a_reader(
    cog: Starboard, channels: dict[int, MagicMock], roles: list[MagicMock]
) -> None:
    # No overwrite of their own and no single role says so, but together their
    # roles let them see the starboard and not the source, as discord.py works
    # it out for the member.
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    bot_guild(channels).members = [member]
    seen_by(channels[STARBOARD_ID], *roles, member)
    seen_by(channels[GENERAL_ID], *roles)
    starred(channels[GENERAL_ID], reactions=10)

    await react(cog, GENERAL_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_members_are_checked_only_once_a_message_has_enough_reactions(
    cog: Starboard, channels: dict[int, MagicMock], roles: list[MagicMock]
) -> None:
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    bot_guild(channels).members = [member]
    asked: list[object] = []
    starboard_view = channels[STARBOARD_ID].permissions_for.side_effect

    def recorded(reader: object) -> discord.Permissions:
        asked.append(reader)
        return starboard_view(reader)

    channels[STARBOARD_ID].permissions_for.side_effect = recorded
    starred(channels[GENERAL_ID], reactions=2)

    await react(cog, GENERAL_ID)

    assert member not in asked
    starred(channels[GENERAL_ID], reactions=3)
    await react(cog, GENERAL_ID)
    assert member in asked
    repost(channels)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_member_let_into_the_starboard_alone_keeps_others_messages_there(
    cog: Starboard, channels: dict[int, MagicMock], roles: list[MagicMock]
) -> None:
    # Both channels are for moderators, and an overwrite lets one member who
    # isn't one read the starboard.
    _, moderators = roles
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    bot_guild(channels).members = [member]
    seen_by(channels[MODS_ID], moderators)
    seen_by(channels[STARBOARD_ID], moderators, member)
    member_overwrite(channels[STARBOARD_ID], member, view=True)
    starred(channels[MODS_ID], reactions=10)

    await react(cog, MODS_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_the_overwrite_of_someone_who_left_counts_for_nothing(
    cog: Starboard, channels: dict[int, MagicMock], roles: list[MagicMock]
) -> None:
    # discord.py gives an Object for someone it doesn't hold, such as a member
    # who left: only the server's members are readers.
    member_overwrite(channels[GENERAL_ID], discord.Object(MEMBER_ID), view=False)
    starred(channels[GENERAL_ID], reactions=3)

    await react(cog, GENERAL_ID)

    repost(channels)


def bot_guild(channels: dict[int, MagicMock]) -> MagicMock:
    """The server, as the bot's cache holds it."""
    guild: MagicMock = channels[STARBOARD_ID].guild
    return guild


# Deleted messages and their reposts

OTHER_MESSAGE_ID = 1_300_000_000_000_000_003
OTHER_REPOST_ID = 1_300_000_000_000_000_004
HEART = '\N{HEAVY BLACK HEART}'


@pytest.fixture
def reposts(channels: dict[int, MagicMock]) -> dict[int, AsyncMock]:
    """How each message in the starboard channels is deleted, by its id."""
    channels[OTHER_STARBOARD_ID] = text_channel(OTHER_STARBOARD_ID)
    deletes: dict[int, AsyncMock] = {}

    def partial(message_id: int) -> MagicMock:
        message = MagicMock(spec=discord.PartialMessage, id=message_id)
        message.delete = deletes.setdefault(message_id, AsyncMock())
        return message

    for channel_id in (STARBOARD_ID, OTHER_STARBOARD_ID):
        channels[channel_id].get_partial_message.side_effect = partial
    return deletes


async def deleted(cog: Starboard, *message_ids: int) -> None:
    """Messages ``message_ids`` are deleted, as discord.py tells the cog: one
    by one, or several at once.
    """
    if len(message_ids) == 1:
        payload = MagicMock(
            spec=discord.RawMessageDeleteEvent,
            guild_id=GUILD_ID,
            message_id=message_ids[0],
        )
        await cog.on_raw_message_delete(payload)
    else:
        bulk = MagicMock(
            spec=discord.RawBulkMessageDeleteEvent,
            guild_id=GUILD_ID,
            message_ids=set(message_ids),
        )
        await cog.on_raw_bulk_message_delete(bulk)


async def reposts_of(user_db: UserDbConn, message_id: int) -> list[Any]:
    return await user_db.starboard.get_starboard_reposts(message_id)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_repost_records_its_channel(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    starred(channels[GENERAL_ID], reactions=3)

    await react(cog, GENERAL_ID)

    assert await reposts_of(user_db, MESSAGE_ID) == [(STAR, REPOST_ID, STARBOARD_ID)]


# ALLOWED_GUILD_IDS: one that leaves the server out, one that lists it, and
# none, which lets the bot work everywhere.
ALLOW_LISTS = {
    'unlisted': frozenset({OTHER_GUILD_ID}),
    'listed': frozenset({GUILD_ID, OTHER_GUILD_ID}),
    'no list': frozenset(),
}


@pytest.mark.usefixtures('star')
@pytest.mark.parametrize('allow_list', list(ALLOW_LISTS))
async def test_a_server_the_allow_list_leaves_out_gets_no_reposts(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    staff_channel: AccessService,
    allow_list: str,
) -> None:
    staff_channel.allowed_guilds = ALLOW_LISTS[allow_list]
    starred(channels[GENERAL_ID], reactions=3)

    await react(cog, GENERAL_ID)

    reposted = await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)
    if allow_list == 'unlisted':
        assert not reposted
        channels[STARBOARD_ID].send.assert_not_awaited()
        # Nor was the message even looked at.
        channels[GENERAL_ID].fetch_message.assert_not_awaited()
    else:
        assert reposted
        channels[STARBOARD_ID].send.assert_awaited_once()


@pytest.mark.usefixtures('star')
async def test_a_server_the_allow_list_leaves_out_still_loses_deleted_reposts(
    cog: Starboard,
    user_db: UserDbConn,
    reposts: dict[int, AsyncMock],
    staff_channel: AccessService,
) -> None:
    # Upkeep: a deleted message doesn't stay reposted.
    staff_channel.allowed_guilds = ALLOW_LISTS['unlisted']
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )

    await deleted(cog, MESSAGE_ID)

    reposts[REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []


@pytest.mark.usefixtures('star')
async def test_deleting_a_message_deletes_its_reposts_for_every_emoji(
    cog: Starboard, user_db: UserDbConn, reposts: dict[int, AsyncMock]
) -> None:
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, OTHER_REPOST_ID, GUILD_ID, HEART, OTHER_STARBOARD_ID
    )

    await deleted(cog, MESSAGE_ID)

    reposts[REPOST_ID].assert_awaited_once_with()
    reposts[OTHER_REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []


@pytest.mark.usefixtures('star')
async def test_a_bulk_deletion_deletes_the_reposts_of_each_message(
    cog: Starboard, user_db: UserDbConn, reposts: dict[int, AsyncMock]
) -> None:
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )
    await user_db.starboard.add_starboard_message(
        OTHER_MESSAGE_ID, OTHER_REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )

    # With a message that has no repost, and a repost deleted with them.
    await deleted(cog, MESSAGE_ID, OTHER_MESSAGE_ID, 1, OTHER_REPOST_ID)

    reposts[REPOST_ID].assert_awaited_once_with()
    reposts[OTHER_REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []
    assert await reposts_of(user_db, OTHER_MESSAGE_ID) == []


@pytest.mark.usefixtures('star')
async def test_an_old_repost_is_looked_for_in_its_emoji_s_starboard(
    cog: Starboard, user_db: UserDbConn, reposts: dict[int, AsyncMock]
) -> None:
    # Made before reposts recorded their channel.
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)

    await deleted(cog, MESSAGE_ID)

    reposts[REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []


@pytest.mark.usefixtures('star')
@pytest.mark.parametrize(
    'failure',
    [
        discord.NotFound(MagicMock(status=404, reason='Not Found'), 'gone'),
        discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'no'),
    ],
    ids=['gone already', 'refused'],
)
async def test_a_repost_that_can_t_be_deleted_is_forgotten_all_the_same(
    cog: Starboard,
    user_db: UserDbConn,
    reposts: dict[int, AsyncMock],
    failure: discord.HTTPException,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )
    reposts[REPOST_ID] = AsyncMock(side_effect=failure)

    with caplog.at_level(logging.INFO):
        await deleted(cog, MESSAGE_ID)

    reposts[REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []
    # A repost deleted already is no failure; a refusal is worth a warning.
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == (0 if isinstance(failure, discord.NotFound) else 1)


@pytest.mark.usefixtures('channels')
async def test_a_repost_in_a_channel_the_bot_can_t_find_is_forgotten(
    cog: Starboard, user_db: UserDbConn
) -> None:
    # Its channel was deleted, say; and an old one whose emoji has no channel.
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, 5
    )
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, OTHER_REPOST_ID, GUILD_ID, HEART
    )

    await deleted(cog, MESSAGE_ID)

    assert await reposts_of(user_db, MESSAGE_ID) == []


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_message_deleted_while_its_repost_is_made_loses_it(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    reposts: dict[int, AsyncMock],
) -> None:
    # The deletion comes while the repost is being sent: it waits for the
    # repost to be recorded, then deletes it.
    starred(channels[GENERAL_ID], reactions=3)
    deletion: list[asyncio.Task[None]] = []

    async def send(**kwargs: Any) -> MagicMock:
        deletion.append(asyncio.create_task(deleted(cog, MESSAGE_ID)))
        # Long enough for the deletion to finish, if nothing held it back.
        await asyncio.wait(deletion, timeout=0.5)
        return MagicMock(spec=discord.Message, id=REPOST_ID)

    channels[STARBOARD_ID].send = AsyncMock(side_effect=send)

    await react(cog, GENERAL_ID)
    await deletion[0]

    reposts[REPOST_ID].assert_awaited_once_with()
    assert await reposts_of(user_db, MESSAGE_ID) == []


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_message_deleted_while_it_is_fetched_is_not_reposted(
    cog: Starboard, channels: dict[int, MagicMock], user_db: UserDbConn
) -> None:
    channel = channels[GENERAL_ID]
    message = starred(channel, reactions=3)

    async def fetch(message_id: int) -> MagicMock:
        await deleted(cog, MESSAGE_ID)
        return message

    channel.fetch_message = AsyncMock(side_effect=fetch)

    await react(cog, GENERAL_ID)

    channels[STARBOARD_ID].send.assert_not_awaited()
    assert await reposts_of(user_db, MESSAGE_ID) == []


async def test_the_cog_remembers_only_the_latest_deletions(
    cog: Starboard, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(starboard, '_DELETED_KEPT', 2)

    await deleted(cog, 1, 2, 3)
    await deleted(cog, 4)

    assert list(cog.deleted) == [3, 4]


@pytest.mark.usefixtures('star')
async def test_a_server_that_keeps_reposts_keeps_them(
    cog: Starboard, user_db: UserDbConn, reposts: dict[int, AsyncMock]
) -> None:
    await user_db.starboard.set_starboard_follow_deletes(GUILD_ID, False)
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )

    await deleted(cog, MESSAGE_ID)
    await deleted(cog, MESSAGE_ID, OTHER_MESSAGE_ID)

    assert reposts == {}
    assert await reposts_of(user_db, MESSAGE_ID) == [(STAR, REPOST_ID, STARBOARD_ID)]


@pytest.mark.usefixtures('star')
@pytest.mark.parametrize('follow', [True, False], ids=['following', 'keeping'])
async def test_deleting_a_repost_only_forgets_it(
    cog: Starboard, user_db: UserDbConn, reposts: dict[int, AsyncMock], follow: bool
) -> None:
    await user_db.starboard.set_starboard_follow_deletes(GUILD_ID, follow)
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )

    await deleted(cog, REPOST_ID)

    assert reposts == {}
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


async def test_a_deletion_outside_a_server_is_ignored(
    cog: Starboard, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)
    for event in (discord.RawMessageDeleteEvent, discord.RawBulkMessageDeleteEvent):
        payload = MagicMock(
            spec=event, guild_id=None, message_id=REPOST_ID, message_ids={REPOST_ID}
        )
        listener = (
            cog.on_raw_message_delete
            if event is discord.RawMessageDeleteEvent
            else cog.on_raw_bulk_message_delete
        )
        await listener(payload)

    assert await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


async def test_follow_deletes_sets_and_shows_the_server_s_choice(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    answers = []
    for on in (None, False, None, True):
        ctx.send.reset_mock()
        await run(cog, 'follow_deletes', ctx, on)
        answers.append(reply(ctx))

    assert answers == [
        FOLLOWING_DELETES_TEXT,
        KEEPING_REPOSTS_TEXT,
        KEEPING_REPOSTS_TEXT,
        FOLLOWING_DELETES_TEXT,
    ]
    assert await user_db.starboard.get_starboard_follow_deletes(GUILD_ID)


# Clear commands: links, emojis, thresholds and suggestions

LINK = f'https://discord.com/channels/{GUILD_ID}/{GENERAL_ID}/{MESSAGE_ID}'


@pytest.mark.parametrize(
    'text',
    [
        str(MESSAGE_ID),
        f' {MESSAGE_ID} ',
        LINK,
        f'<{LINK}>',
        LINK.replace('discord.com', 'ptb.discord.com'),
        LINK.replace('discord.com', 'canary.discord.com'),
        LINK.replace('discord.com', 'discordapp.com'),
        f'{LINK}/',
        f'{LINK}?context=1',
        f'{LINK}#top',
        LINK.replace('discord.com', 'www.discord.com'),
        LINK.replace('https://', 'http://'),
    ],
)
def test_a_message_is_given_by_its_link_or_its_id(text: str) -> None:
    assert starboard.message_id_in(text, GUILD_ID) == MESSAGE_ID


def test_the_largest_id_discord_gives_is_taken() -> None:
    assert starboard.message_id_in(str(2**63 - 1), GUILD_ID) == 2**63 - 1


@pytest.mark.parametrize(
    ('text', 'refusal'),
    [
        ('', starboard.BAD_MESSAGE_TEXT),
        ('the one about dp', starboard.BAD_MESSAGE_TEXT),
        ('123', starboard.BAD_MESSAGE_TEXT),
        (f'{LINK} and more', starboard.BAD_MESSAGE_TEXT),
        (f'https://example.com/channels/{GUILD_ID}/1/2', starboard.BAD_MESSAGE_TEXT),
        (
            f'https://discord.com/channels/@me/1/{MESSAGE_ID}',
            starboard.BAD_MESSAGE_TEXT,
        ),
        (LINK.replace(str(GUILD_ID), str(GUILD_ID + 1)), starboard.OTHER_SERVER_TEXT),
        (str(2**63), starboard.BAD_MESSAGE_TEXT),
        ('9' * 20, starboard.BAD_MESSAGE_TEXT),
        (f'{LINK[: -len(str(MESSAGE_ID))]}{2**63}', starboard.BAD_MESSAGE_TEXT),
        (f'{LINK[: -len(str(MESSAGE_ID))]}{"9" * 40}', starboard.BAD_MESSAGE_TEXT),
        (
            f'https://discord.com/channels/{"1" * 4400}/1/{MESSAGE_ID}',
            starboard.BAD_MESSAGE_TEXT,
        ),
        (f'{LINK[: -len(str(MESSAGE_ID))]}{"1" * 4400}', starboard.BAD_MESSAGE_TEXT),
    ],
    ids=[
        'empty',
        'words',
        'short',
        'words after it',
        'another site',
        'a direct message',
        'another server',
        'an ID past what Discord gives',
        '20 nines',
        'a link past what Discord gives',
        'a link of 40 digits',
        'a server of more digits than int() reads',
        'a message of more digits than int() reads',
    ],
)
def test_anything_else_is_refused_with_how_to_give_it(text: str, refusal: str) -> None:
    with pytest.raises(StarboardCogError) as refused:
        starboard.message_id_in(text, GUILD_ID)

    assert str(refused.value) == refusal


@pytest.mark.parametrize(
    'given', [LINK, str(MESSAGE_ID), f'{LINK[: -len(str(MESSAGE_ID))]}{REPOST_ID}']
)
async def test_remove_takes_the_link_or_id_of_the_message_or_its_repost(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn, given: str
) -> None:
    await user_db.starboard.add_starboard_message(
        MESSAGE_ID, REPOST_ID, GUILD_ID, STAR, STARBOARD_ID
    )

    await run(cog, 'remove', ctx, STAR, given)

    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)
    assert reply(ctx) == starboard.FORGOTTEN_TEXT.format(emoji=STAR)


@pytest.mark.parametrize(
    'emoji',
    [
        STAR,
        '\N{HEAVY BLACK HEART}\N{VARIATION SELECTOR-16}',
        '1\N{VARIATION SELECTOR-16}\N{COMBINING ENCLOSING KEYCAP}',
        '#\N{COMBINING ENCLOSING KEYCAP}',
        '\N{THUMBS UP SIGN}\N{EMOJI MODIFIER FITZPATRICK TYPE-4}',
        '\N{WAVING WHITE FLAG}\N{VARIATION SELECTOR-16}\N{ZERO WIDTH JOINER}'
        '\N{RAINBOW}',
        '\N{REGIONAL INDICATOR SYMBOL LETTER P}\N{REGIONAL INDICATOR SYMBOL LETTER L}',
        '\N{WAVING BLACK FLAG}\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067'
        '\U000e007f',
        '<:kcpc:1500000000000000001>',
        '<a:party:1500000000000000002>',
        # Newer than the Unicode data of the bot's Python 3.11.
        '\U0001fa77',
        '\U0001fae8',
        # Letters and punctuation to Unicode.
        '\N{INFORMATION SOURCE}\N{VARIATION SELECTOR-16}',
        '\N{DOUBLE EXCLAMATION MARK}\N{VARIATION SELECTOR-16}',
        '\N{LEFT RIGHT ARROW}\N{VARIATION SELECTOR-16}',
    ],
    ids=[
        'star',
        'heart',
        'keycap',
        'hash keycap',
        'skin tone',
        'zwj',
        'flag',
        'tag flag',
        'custom',
        'animated',
        'pink heart',
        'shaking face',
        'information',
        'double exclamation',
        'arrow',
    ],
)
def test_an_emoji_is_one_emoji_of_any_kind(emoji: str) -> None:
    assert starboard.is_emoji(emoji)


@pytest.mark.parametrize(
    'text',
    [
        '',
        'hello',
        '5',
        '12',
        ':star:',
        STAR * 2,
        f'{STAR} x',
        '\N{REGIONAL INDICATOR SYMBOL LETTER P}' * 4,
        '<:kcpc:12>',
        '\N{VARIATION SELECTOR-16}',
        '\N{EMOJI MODIFIER FITZPATRICK TYPE-4}',
        '\N{EM DASH}',
        '\N{HORIZONTAL ELLIPSIS}',
        '\N{RIGHTWARDS ARROW}',
        '\N{REGIONAL INDICATOR SYMBOL LETTER P}',
        f'{STAR}^',
        f'{STAR}\N{LATIN SMALL LETTER E WITH ACUTE}',
    ],
)
def test_anything_else_is_no_emoji(text: str) -> None:
    assert not starboard.is_emoji(text)


async def test_add_refuses_what_is_no_emoji(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    assert await refusal(cog, 'add', ctx, 'hello', 5) == starboard.BAD_EMOJI_TEXT
    assert await stored(user_db) == {}


@pytest.mark.parametrize('name', ['add', 'edit_threshold'])
def test_discord_takes_thresholds_from_1_to_1000(name: str) -> None:
    command = getattr(Starboard, name).app_command
    (threshold,) = [p for p in command.parameters if p.name == 'threshold']

    assert (threshold.min_value, threshold.max_value) == (1, 1000)


def interaction_in(guild_id: int) -> MagicMock:
    return MagicMock(spec=discord.Interaction, guild_id=guild_id)


async def test_the_emoji_is_suggested_from_the_server_s_own(
    cog: Starboard, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 3, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, HEART, STARBOARD_ID)
    await user_db.starboard.add_starboard_emoji(
        GUILD_ID, '<:kcpc:1500000000000000001>', 3, GOLD
    )
    await user_db.starboard.add_starboard_emoji(GUILD_ID + 1, '\N{FIRE}', 3, GOLD)

    choices = await cog.emoji_autocomplete(interaction_in(GUILD_ID), '')
    typed = await cog.emoji_autocomplete(interaction_in(GUILD_ID), HEART)

    assert sorted((c.name, c.value) for c in choices) == sorted(
        [(STAR, STAR), (HEART, HEART), (':kcpc:', '<:kcpc:1500000000000000001>')]
    )
    assert typed[0].value == HEART and len(typed) == 3


async def test_no_emoji_is_suggested_outside_a_server(
    cog: Starboard, user_db: UserDbConn
) -> None:
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 3, GOLD)
    interaction = MagicMock(spec=discord.Interaction, guild_id=None)

    assert await cog.emoji_autocomplete(interaction, '') == []


async def test_at_most_25_emojis_are_suggested(
    cog: Starboard, user_db: UserDbConn
) -> None:
    for number in range(30):
        await user_db.starboard.add_starboard_emoji(
            GUILD_ID, f'<:e{number:02}:{1500000000000000000 + number}>', 3, GOLD
        )

    choices = await cog.emoji_autocomplete(interaction_in(GUILD_ID), '')

    assert len(choices) == 25


@pytest.mark.parametrize(
    'name', ['delete', 'edit_threshold', 'edit_color', 'here', 'clear', 'remove']
)
def test_every_command_that_names_a_starboard_emoji_suggests_it(name: str) -> None:
    command = getattr(Starboard, name).app_command
    (emoji,) = [p for p in command.parameters if p.name == 'emoji']

    assert emoji.autocomplete


def test_add_suggests_nothing_as_the_emoji_is_new() -> None:
    (emoji,) = [p for p in Starboard.add.app_command.parameters if p.name == 'emoji']

    assert not emoji.autocomplete


# Failures, reported once

BOT_NAME = 'TLE'


def warnings_in(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


def bot_may(channel: MagicMock, **permissions: bool) -> None:
    """Let the bot do only what ``permissions`` say in ``channel``."""
    channel.permissions_for.side_effect = lambda reader: (
        discord.Permissions(**permissions)
        if reader is BOT
        else discord.Permissions(view_channel=True)
    )


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_deleted_starboard_channel_is_reported_once(
    cog: Starboard,
    channels: dict[int, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    del channels[STARBOARD_ID]
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await react(cog, GENERAL_ID)

    (warning,) = warnings_in(caplog)
    text = warning.getMessage()
    assert f'Starboard of KCPC ({GUILD_ID})' in text
    assert f'the starboard channel of {STAR} no longer exists' in text
    assert warning.exc_info is None
    channels[GENERAL_ID].fetch_message.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize(
    ('place', 'allowed', 'missing', 'to'),
    [
        (
            STARBOARD_ID,
            {'view_channel': True, 'embed_links': True},
            'Send Messages',
            'repost them',
        ),
        (
            STARBOARD_ID,
            {'view_channel': True},
            'Send Messages and Embed Links',
            'repost them',
        ),
        (
            STARBOARD_ID,
            {},
            'View Channel, Send Messages and Embed Links',
            'repost them',
        ),
        (
            GENERAL_ID,
            {'view_channel': True},
            'Read Message History',
            'read starred messages',
        ),
    ],
    ids=['send', 'send and embed', 'all', 'history'],
)
async def test_a_missing_permission_is_reported_once_by_name(
    cog: Starboard,
    channels: dict[int, MagicMock],
    caplog: pytest.LogCaptureFixture,
    place: int,
    allowed: dict[str, bool],
    missing: str,
    to: str,
) -> None:
    channel = channels[place]
    channel.name = 'board' if place == STARBOARD_ID else 'general'
    bot_may(channel, **allowed)
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await react(cog, GENERAL_ID)

    (warning,) = warnings_in(caplog)
    assert warning.getMessage() == (
        f'Starboard of KCPC ({GUILD_ID}): I need {missing} in '
        f'#{channel.name} ({place}) to {to}'
    )
    assert warning.exc_info is None
    channels[STARBOARD_ID].send.assert_not_awaited()
    channels[GENERAL_ID].fetch_message.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_problem_is_reported_again_once_a_repost_has_worked(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    board = channels[STARBOARD_ID]
    bot_may(board, view_channel=True)
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.WARNING):
        await react(cog, GENERAL_ID)
        bot_may(board, view_channel=True, send_messages=True, embed_links=True)
        await react(cog, GENERAL_ID)
        repost(channels)
        await user_db.starboard.remove_starboard_message(
            original_msg_id=MESSAGE_ID, emoji=STAR
        )
        bot_may(board, view_channel=True)
        await react(cog, GENERAL_ID)
        await react(cog, GENERAL_ID)

    assert len(warnings_in(caplog)) == 2


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_problem_with_one_channel_stays_reported_while_others_work(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # HEART's starboard is broken, STAR's works: STAR's reposts prove nothing
    # about HEART's.
    channels[OTHER_STARBOARD_ID] = text_channel(OTHER_STARBOARD_ID)
    channels[OTHER_STARBOARD_ID].name = 'hearts'
    bot_may(channels[OTHER_STARBOARD_ID], view_channel=True)
    await user_db.starboard.add_starboard_emoji(GUILD_ID, HEART, 3, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, HEART, OTHER_STARBOARD_ID)
    message = starred(channels[GENERAL_ID], reactions=3)
    heart = MagicMock(spec=discord.Reaction, count=3)
    heart.__str__.return_value = HEART
    message.reactions.append(heart)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            await react_with(cog, GENERAL_ID, HEART)
            await react(cog, GENERAL_ID)
            await user_db.starboard.remove_starboard_message(
                original_msg_id=MESSAGE_ID, emoji=STAR
            )

    assert len(warnings_in(caplog)) == 1
    assert channels[STARBOARD_ID].send.await_count == 2


async def react_with(cog: Starboard, channel_id: int, emoji: str) -> None:
    payload = MagicMock(
        spec=discord.RawReactionActionEvent,
        guild_id=GUILD_ID,
        channel_id=channel_id,
        message_id=MESSAGE_ID,
        emoji=discord.PartialEmoji(name=emoji),
    )
    await cog.on_raw_reaction_add(payload)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_timed_out_bot_says_so_once_and_reposts_nothing(
    cog: Starboard,
    channels: dict[int, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    BOT.is_timed_out.return_value = True
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.WARNING):
        await react(cog, GENERAL_ID)
        await react(cog, GENERAL_ID)

    (warning,) = warnings_in(caplog)
    assert warning.getMessage().endswith('I am timed out, so I repost nothing')
    channels[GENERAL_ID].fetch_message.assert_not_awaited()


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize(
    'failure',
    [
        discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'no'),
        discord.HTTPException(MagicMock(status=400, reason='Bad'), 'too long'),
        discord.NotFound(MagicMock(status=404, reason='Not Found'), 'gone'),
    ],
    ids=['forbidden', 'bad request', 'channel gone'],
)
async def test_any_refusal_to_post_is_reported_once_without_a_traceback(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
    failure: discord.HTTPException,
) -> None:
    channels[STARBOARD_ID].send = AsyncMock(side_effect=failure)
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.WARNING):
        await react(cog, GENERAL_ID)
        await react(cog, GENERAL_ID)

    (warning,) = warnings_in(caplog)
    assert f'{failure.status} {failure.text}' in warning.getMessage()
    assert warning.exc_info is None
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
async def test_a_refusal_from_discord_is_reported_once_and_nothing_is_recorded(
    cog: Starboard,
    channels: dict[int, MagicMock],
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The permissions said yes, but Discord said no, such as for a channel's
    # own rule the cache didn't have yet.
    refused = discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'no')
    channels[STARBOARD_ID].send = AsyncMock(side_effect=refused)
    starred(channels[GENERAL_ID], reactions=3)

    with caplog.at_level(logging.WARNING):
        await react(cog, GENERAL_ID)
        await react(cog, GENERAL_ID)

    (warning,) = warnings_in(caplog)
    assert 'Discord refused to let me post in' in warning.getMessage()
    assert warning.exc_info is None
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.usefixtures('star', 'staff_channel')
@pytest.mark.parametrize(
    ('failure', 'reported'),
    [
        (discord.NotFound(MagicMock(status=404, reason='Not Found'), 'gone'), 0),
        (discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'no'), 1),
    ],
    ids=['deleted in between', 'refused'],
)
async def test_a_message_that_can_t_be_fetched_is_left_alone(
    cog: Starboard,
    channels: dict[int, MagicMock],
    caplog: pytest.LogCaptureFixture,
    failure: discord.HTTPException,
    reported: int,
) -> None:
    channels[GENERAL_ID].fetch_message = AsyncMock(side_effect=failure)

    with caplog.at_level(logging.WARNING):
        await react(cog, GENERAL_ID)
        await react(cog, GENERAL_ID)

    assert len(warnings_in(caplog)) == reported
    channels[STARBOARD_ID].send.assert_not_awaited()


async def test_here_refuses_what_is_no_emoji(
    cog: Starboard, ctx: MagicMock, user_db: UserDbConn
) -> None:
    assert await refusal(cog, 'here', ctx, 'star') == starboard.BAD_EMOJI_TEXT
    assert await user_db.starboard.get_starboard_emojis(GUILD_ID) == []


@pytest.mark.parametrize('embeds', [True, False], ids=['embed links', 'none'])
async def test_a_prefix_here_without_embed_links_warns_in_plain_text(
    cog: Starboard, ctx: MagicMock, embeds: bool
) -> None:
    ctx.guild.me = BOT
    ctx.interaction = None
    bot_may(ctx.channel, view_channel=True, send_messages=True, embed_links=embeds)

    await run(cog, 'here', ctx, STAR)

    ctx.send.assert_awaited_once()
    if embeds:
        assert 'embed' in ctx.send.await_args.kwargs
    else:
        (text,) = ctx.send.await_args.args
        assert text.endswith('give me Embed Links in this channel.')


async def test_a_prefix_here_that_can_t_be_answered_fails_quietly(
    cog: Starboard, ctx: MagicMock
) -> None:
    ctx.guild.me = BOT
    ctx.interaction = None
    bot_may(ctx.channel, view_channel=True)
    ctx.send.side_effect = discord.Forbidden(
        MagicMock(status=403, reason='Forbidden'), 'no'
    )

    await run(cog, 'here', ctx, STAR)  # raises nothing


@pytest.mark.parametrize(
    ('allowed', 'said'),
    [
        ({'view_channel': True, 'send_messages': True, 'embed_links': True}, None),
        ({'view_channel': True}, 'Send Messages and Embed Links'),
    ],
    ids=['all', 'some'],
)
async def test_here_says_what_the_bot_lacks_in_the_channel(
    cog: Starboard,
    ctx: MagicMock,
    allowed: dict[str, bool],
    said: str | None,
) -> None:
    ctx.guild.me = BOT
    bot_may(ctx.channel, **allowed)

    await run(cog, 'here', ctx, STAR)

    text = reply(ctx)
    assert text is not None
    assert text.startswith(f'Reposts for {STAR} now go to <#{STARBOARD_ID}>.')
    if said is None:
        assert "can't post" not in text
    else:
        assert text.endswith(f"I can't post here yet: give me {said} in this channel.")


# What reposts keep of attachments


def test_an_image_s_description_is_kept() -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    message.attachments = [attachment('cat.png', 'A *tabby* cat asleep')]

    embed = Starboard.prepare_embed(message, GOLD)

    assert embed.image.url is not None
    assert fields(embed)[starboard.DESCRIPTION_FIELD] == r'A \*tabby\* cat asleep'


def test_a_spoiler_s_description_stays_in_its_spoiler() -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    file = attachment('SPOILER_end.png', 'The ending')
    message.attachments = [file]

    shown = fields(Starboard.prepare_embed(message, GOLD))

    assert shown[SPOILER_FIELD] == (rf'||[SPOILER\_end.png]({file.url}): The ending||')
    assert starboard.DESCRIPTION_FIELD not in shown


def test_a_long_description_is_cut_short() -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    message.attachments = [attachment('cat.png', 'x' * 1500)]

    shown = fields(Starboard.prepare_embed(message, GOLD))

    assert shown[starboard.DESCRIPTION_FIELD] == 'x' * 1023 + '…'


@pytest.mark.parametrize('filename', ['cat.png', 'SPOILER_' + 'c' * 200 + '.png'])
@pytest.mark.parametrize('description', ['_' * 1024, '\\' * 600, 'x' * 1024])
def test_a_description_escaped_still_fits_its_field(
    filename: str, description: str
) -> None:
    # Discord refuses a field over 1024 characters, and escaping makes the
    # text longer; a cut leaves no half an escape behind.
    message = starred(text_channel(GENERAL_ID), reactions=3)
    message.attachments = [attachment(filename, description)]

    embed = Starboard.prepare_embed(message, GOLD)

    for field in embed.fields:
        assert field.value is not None and len(field.value) <= 1024
        body = field.value.removesuffix('||').removesuffix('…')
        assert (len(body) - len(body.rstrip(chr(92)))) % 2 == 0


def test_a_link_in_a_spoiler_s_description_can_t_end_the_spoiler() -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    file = attachment('SPOILER_end.png', 'see https://e.com/a||the twist')
    message.attachments = [file]

    shown = fields(Starboard.prepare_embed(message, GOLD))[SPOILER_FIELD]

    assert shown is not None
    assert shown.startswith('||') and shown.endswith('||')
    assert shown.count('||') == 2
    assert 'the twist' in shown


@pytest.mark.parametrize(
    ('others', 'said'),
    [
        (0, None),
        (1, '1 more attachment, in the original'),
        (3, '3 more attachments, in the original'),
    ],
)
def test_more_attachments_are_counted_but_not_shown(
    others: int, said: str | None
) -> None:
    message = starred(text_channel(GENERAL_ID), reactions=3)
    extra = [attachment(f'SPOILER_{n}.png') for n in range(others)]
    message.attachments = [attachment('cat.png'), *extra]

    embed = Starboard.prepare_embed(message, GOLD)

    assert fields(embed).get(starboard.MORE_ATTACHMENTS_FIELD) == said
    assert all(file.url not in str(embed.to_dict()) for file in extra)


# As admins and members use the commands


class TLELikeBot(commands.Bot):
    """A bot that carries an access service and a user database, and makes
    TLEContexts, as TLEBot does.
    """

    access: AccessService
    user_db: UserDbConn

    async def get_context(self, origin: Any, /, *, cls: Any = None) -> Any:
        return await super().get_context(origin, cls=cls or TLEContext)


@pytest.fixture
async def live_bot(
    user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[TLELikeBot]:
    """The bot with the starboard, set up as TLEBot sets itself up, in a server
    whose staff channel is STAFF_CHANNEL_ID.
    """
    bot = TLELikeBot(
        command_prefix=';',
        intents=discord.Intents.none(),
        help_command=None,
        tree_cls=AccessTree,
    )
    # The context manager sets the bot up for the running loop, as logging in
    # would, so that discord.py can schedule events such as command errors.
    async with bot:
        bot.access = AccessService(bot)
        bot.add_check(bot.access.check)
        bot.add_listener(discord_common.bot_error_handler, name='on_command_error')
        bot.user_db = user_db
        await starboard.setup(bot)
        settings = GuildAccess(staff_channel=STAFF_CHANNEL_ID)
        await bot.access.change(GUILD_ID, lambda _: settings)
        # Who the bot is, which discord.py learns as it logs in.
        me = MagicMock(spec=discord.ClientUser, id=BOT_USER_ID)
        monkeypatch.setattr(TLELikeBot, 'user', property(lambda _: me))
        yield bot


@pytest.fixture
def guild() -> MagicMock:
    """The server, whose channels every member can see."""
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    found = {}
    for channel_id in (STAFF_CHANNEL_ID, GENERAL_ID):
        found[channel_id] = text_channel(channel_id)
        found[channel_id].guild = guild
    guild.get_channel.side_effect = found.get
    return guild


def make_member(guild: MagicMock, member_id: int, *, manage_guild: bool) -> MagicMock:
    """A member without roles, who has Manage Server if ``manage_guild``."""
    member = MagicMock(spec=discord.Member, id=member_id, guild=guild, bot=False)
    member.guild_permissions = discord.Permissions(manage_guild=manage_guild)
    member.roles = []
    return member


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Records what would be posted in a channel, for everyone to see."""
    post = AsyncMock(return_value=MagicMock(spec=discord.Message))
    monkeypatch.setattr(discord.abc.Messageable, 'send', post)
    return post


async def handled() -> None:
    """Let the events that discord.py has scheduled, such as the bot's error
    handler, run to the end.
    """
    while True:
        pending = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith('discord.py: ') and not task.done()
        ]
        if not pending:
            return
        await asyncio.wait(pending)


class Response:
    """Stands in for an interaction's response, which is done once anything
    answers it.
    """

    def __init__(self) -> None:
        self.done = False
        self.send_message = AsyncMock(side_effect=self._answer)

    def is_done(self) -> bool:
        return self.done

    async def _answer(self, *args: Any, **kwargs: Any) -> Any:
        self.done = True
        return MagicMock(resource=MagicMock(spec=discord.InteractionMessage))


async def use(
    bot: TLELikeBot,
    member: MagicMock,
    channel_id: int,
    name: str,
    *,
    slash: bool,
    **options: str | int | bool,
) -> TLEContext:
    """Use the starboard command ``name`` with ``options``, as ``member`` in a
    channel: as a prefix command, from its message, as ``process_commands``
    runs it, or as a slash command, from its interaction's data, through the
    bot's command tree. The context discord.py made for it, once everything
    that the command set off has run.
    """
    channel = member.guild.get_channel(channel_id)
    if slash:
        ctx = await use_slash(bot, member, channel, name, options)
    else:
        typed = ' '.join(['starboard', name, *map(str, options.values())])
        message = MagicMock(
            spec=discord.Message,
            content=f';{typed}',
            author=member,
            channel=channel,
            guild=member.guild,
            jump_url='https://discord.com/channels/1/2/3',
        )
        message.mentions = []
        ctx = await bot.get_context(message)
        await bot.invoke(ctx)
    await handled()
    assert isinstance(ctx, TLEContext)
    return ctx


async def use_slash(
    bot: TLELikeBot,
    member: MagicMock,
    channel: MagicMock,
    name: str,
    options: dict[str, str | int | bool],
) -> Any:
    given = [
        {'type': _option_type(value), 'name': option, 'value': value}
        for option, value in options.items()
    ]
    subcommand = {'type': 1, 'name': name, 'options': given}
    data: dict[str, Any] = {'type': 1, 'name': 'starboard', 'options': [subcommand]}
    interaction = MagicMock(spec=discord.Interaction, client=bot)
    interaction.type = discord.InteractionType.application_command
    interaction.guild_id = GUILD_ID
    interaction.user = member
    interaction.channel = channel
    interaction.data = data
    interaction.command_failed = False
    # What a real interaction works out from its data: the command, and the
    # options given.
    command, found = bot.tree._get_app_command_options(data)
    interaction.command = command
    interaction.namespace = app_commands.Namespace(interaction, {}, found)
    # discord.py makes the context's message up from the interaction.
    interaction.message = MagicMock(
        spec=discord.Message, guild=member.guild, author=member, channel=channel
    )
    interaction.is_expired.return_value = False
    interaction.response = Response()
    interaction.followup.send = AsyncMock(
        return_value=MagicMock(spec=discord.WebhookMessage)
    )
    await bot.tree._call(interaction)
    return interaction._baton


def _option_type(value: str | int | bool) -> int:
    """The type of a slash command's option, as Discord gives it."""
    if isinstance(value, bool):
        return 5
    return 4 if isinstance(value, int) else 3


def answers(ctx: TLEContext, posted: AsyncMock) -> list[tuple[str | None, bool]]:
    """The text of each answer to ``ctx``'s command, and whether only the member
    who used it saw it.
    """
    if ctx.interaction is None:
        return [
            (call.kwargs['embed'].description, False) for call in posted.await_args_list
        ]
    send = cast(Response, ctx.interaction.response).send_message
    posted.assert_not_awaited()
    return [
        (call.kwargs['embed'].description, call.kwargs.get('ephemeral', False))
        for call in send.await_args_list
    ]


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_an_admin_by_the_manage_server_permission_alone_can_use_it(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    slash: bool,
) -> None:
    # Without TLE's admin role: the access rules count Manage Server as admin,
    # and the starboard has no role check of its own that would refuse it.
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    ctx = await use(
        live_bot, admin, STAFF_CHANNEL_ID, 'add', slash=slash, emoji=STAR, threshold=5
    )

    added = ADDED_WITHOUT_CHANNEL_TEXT.format(
        emoji=STAR, reactions=f'5 {STAR} reactions', colour='#ffaa10'
    )
    assert answers(ctx, posted) == [(added, False)]
    assert await stored(user_db) == {STAR: (5, DEFAULT_COLOUR)}


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_members_can_t_use_it(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    slash: bool,
) -> None:
    member = make_member(guild, MEMBER_ID, manage_guild=False)

    ctx = await use(
        live_bot, member, STAFF_CHANNEL_ID, 'add', slash=slash, emoji=STAR, threshold=5
    )

    # On prefix, silently, as if the command didn't exist.
    assert answers(ctx, posted) == ([(NOT_ALLOWED_MESSAGE, True)] if slash else [])
    assert await stored(user_db) == {}


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_a_bad_colour_gets_a_friendly_error(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    slash: bool,
) -> None:
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    with caplog.at_level(logging.INFO):
        ctx = await use(
            live_bot,
            admin,
            STAFF_CHANNEL_ID,
            'add',
            slash=slash,
            emoji=STAR,
            threshold=5,
            color='gold',
        )

    # Not "Something went wrong", with the error logged, as when the colour
    # went to int() as typed. On slash, only the admin sees it.
    assert answers(ctx, posted) == [(BAD_COLOUR_TEXT, slash)]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert await stored(user_db) == {}


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_an_admin_can_keep_reposts_of_deleted_messages(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    slash: bool,
) -> None:
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    ctx = await use(
        live_bot, admin, STAFF_CHANNEL_ID, 'follow_deletes', slash=slash, on=False
    )

    assert answers(ctx, posted) == [(KEEPING_REPOSTS_TEXT, False)]
    assert not await user_db.starboard.get_starboard_follow_deletes(GUILD_ID)


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_members_can_t_change_what_deletions_do(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    slash: bool,
) -> None:
    member = make_member(guild, MEMBER_ID, manage_guild=False)

    ctx = await use(
        live_bot, member, STAFF_CHANNEL_ID, 'follow_deletes', slash=slash, on=False
    )

    assert answers(ctx, posted) == ([(NOT_ALLOWED_MESSAGE, True)] if slash else [])
    assert await user_db.starboard.get_starboard_follow_deletes(GUILD_ID)


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_an_admin_forgets_a_repost_by_the_message_s_link(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    slash: bool,
) -> None:
    await user_db.starboard.add_starboard_message(MESSAGE_ID, REPOST_ID, GUILD_ID, STAR)
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    ctx = await use(
        live_bot,
        admin,
        STAFF_CHANNEL_ID,
        'remove',
        slash=slash,
        emoji=STAR,
        message=LINK,
    )

    assert answers(ctx, posted) == [
        (starboard.FORGOTTEN_TEXT.format(emoji=STAR), False)
    ]
    assert not await user_db.starboard.check_exists_starboard_message(MESSAGE_ID, STAR)


@pytest.mark.parametrize('threshold', [0, 1001])
async def test_a_typed_threshold_out_of_range_says_which_are_taken(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    threshold: int,
) -> None:
    # In the ; form; Discord itself refuses them in the slash form.
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    ctx = await use(
        live_bot,
        admin,
        STAFF_CHANNEL_ID,
        'add',
        slash=False,
        emoji=STAR,
        threshold=threshold,
    )

    assert answers(ctx, posted) == [('Give a number from 1 to 1000.', False)]
    assert await stored(user_db) == {}


@pytest.mark.parametrize('threshold', [1, 1000])
async def test_a_typed_threshold_at_either_end_is_taken(
    live_bot: TLELikeBot,
    guild: MagicMock,
    user_db: UserDbConn,
    posted: AsyncMock,
    threshold: int,
) -> None:
    admin = make_member(guild, ADMIN_ID, manage_guild=True)

    await use(
        live_bot,
        admin,
        STAFF_CHANNEL_ID,
        'add',
        slash=False,
        emoji=STAR,
        threshold=threshold,
    )

    assert await stored(user_db) == {STAR: (threshold, DEFAULT_COLOUR)}


def test_a_spoiler_s_description_is_left_out_when_its_link_leaves_no_room() -> None:
    url = 'https://cdn.discordapp.com/attachments/1/2/'
    for length in range(300, 700):
        name = 'SPOILER_' + 'c' * length + '.png'
        shown = markdown.link(name, url + name)
        room = 1024 - len(f'||{shown}: ||')
        if 0 < room < 20:
            break
    message = starred(text_channel(GENERAL_ID), reactions=3)
    file = attachment(name, 'x' * 50)
    message.attachments = [file]

    value = fields(Starboard.prepare_embed(message, GOLD))[SPOILER_FIELD]

    assert value == f'||{shown}||'


async def test_an_emoji_too_long_for_discord_s_suggestions_is_left_out(
    cog: Starboard, user_db: UserDbConn
) -> None:
    # Stored before emojis were checked: Discord refuses every suggestion if
    # one is over 100 characters.
    await user_db.starboard.add_starboard_emoji(GUILD_ID, STAR, 3, GOLD)
    await user_db.starboard.set_starboard_channel(GUILD_ID, 'x' * 101, STARBOARD_ID)

    choices = await cog.emoji_autocomplete(interaction_in(GUILD_ID), '')

    assert [choice.value for choice in choices] == [STAR]
