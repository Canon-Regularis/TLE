"""Discord, faked for KCPC's publisher: a bot in one guild, whose channels keep
what is sent to them and return it as their history.

``FakeDiscord.post`` creates messages that the channel's history then returns,
so a test can make a send fail before or after Discord created the message and
check what the reconciler makes of it.
"""

import functools
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.ext import commands

from tle.kcpc.core.clock import FakeClock

E = TypeVar('E', bound=discord.HTTPException)

# Real snowflakes are 64-bit, beyond SQLite's REAL precision, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
OTHER_GUILD_ID = 1_100_000_000_000_000_002
CHANNEL_ID = 1_200_000_000_000_000_001
OTHER_CHANNEL_ID = 1_200_000_000_000_000_002
ROLE_ID = 1_300_000_000_000_000_001
NEW_ROLE_ID = 1_300_000_000_000_000_002
BOT_USER_ID = 1_400_000_000_000_000_001
MEMBER_ID = 1_400_000_000_000_000_002  # someone chatting in the channel

POST_PERMISSIONS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, read_message_history=True
)
THREAD_POST_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages_in_threads=True,
    embed_links=True,
    read_message_history=True,
)


def http_error(cls: type[E], status: int, message: str | dict[str, Any] = '') -> E:
    return cls(MagicMock(status=status, reason='Reason'), message)


class FakeDiscord:
    """A bot in one guild, starting with a text channel and a mentionable role.

    Sends create messages in their channel. A channel's history returns that
    channel's messages after the given snowflake, as discord.py does: oldest
    first unless ``oldest_first`` is False, and at most ``limit`` of them. It
    raises instead while ``history_errors`` holds an error for the next call,
    or every time while ``history_always_fails`` is set. Without Read Message
    History in the channel it returns nothing, as Discord does.
    """

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.posts: list[MagicMock] = []
        self.history_errors: list[BaseException] = []
        self.history_always_fails: BaseException | None = None
        self._authors: dict[int, MagicMock] = {}
        self.guild = MagicMock(spec=discord.Guild, id=GUILD_ID, unavailable=False)
        self.guild.me = MagicMock(spec=discord.Member)
        self.roles: dict[int, MagicMock] = {}
        self.guild.get_role.side_effect = self.roles.get
        self.role = self.add_role(ROLE_ID)
        self.bot = MagicMock(spec=commands.Bot)
        self.bot.user = MagicMock(spec=discord.ClientUser, id=BOT_USER_ID)
        self.guilds: dict[int, MagicMock] = {GUILD_ID: self.guild}
        self.bot.get_guild.side_effect = self.guilds.get
        self.channels: dict[int, MagicMock] = {}
        self.bot.get_channel.side_effect = self.channels.get
        self.channel = self.add_channel(discord.TextChannel, CHANNEL_ID)

    def add_role(self, role_id: int, *, mentionable: bool = True) -> MagicMock:
        role = MagicMock(
            spec=discord.Role,
            id=role_id,
            mention=f'<@&{role_id}>',
            mentionable=mentionable,
        )
        self.roles[role_id] = role
        return role

    def add_channel(
        self,
        kind: type[discord.abc.Messageable],
        channel_id: int,
        *,
        permissions: discord.Permissions = POST_PERMISSIONS,
    ) -> MagicMock:
        channel = MagicMock(spec=kind, id=channel_id, guild=self.guild)
        channel.permissions_for.return_value = permissions
        channel.send = AsyncMock(
            side_effect=functools.partial(self.post, channel_id=channel_id)
        )
        channel.history = MagicMock(
            side_effect=functools.partial(self.history, channel_id)
        )
        self.channels[channel_id] = channel
        return channel

    async def post(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
        nonce: str | int | None = None,
        channel_id: int = CHANNEL_ID,
        author_id: int = BOT_USER_ID,
    ) -> MagicMock:
        """Create a message, as Discord does for a send."""
        message = MagicMock(spec=discord.Message, content=content, nonce=nonce)
        # Snowflakes grow with time, which history(after=...) relies on.
        message.id = discord.utils.time_snowflake(self._clock.now()) + len(self.posts)
        message.channel_id = channel_id
        message.author = self._author(author_id)
        message.embeds = [] if embed is None else [embed]
        self.posts.append(message)
        return message

    async def chatter(self, count: int) -> None:
        """Have a member post ``count`` messages in the channel."""
        for _ in range(count):
            await self.post(content='chat', author_id=MEMBER_ID)

    def history(
        self,
        channel_id: int,
        *,
        limit: int | None,
        after: discord.abc.Snowflake,
        oldest_first: bool | None = None,
    ) -> AsyncIterator[MagicMock]:
        # discord.py's default order, since `after` is always given here.
        oldest_first = True if oldest_first is None else oldest_first
        return self._history(channel_id, limit, after.id, oldest_first)

    async def _history(
        self, channel_id: int, limit: int | None, after_id: int, oldest_first: bool
    ) -> AsyncIterator[MagicMock]:
        if self.history_errors:
            raise self.history_errors.pop(0)
        if self.history_always_fails is not None:
            raise self.history_always_fails
        permissions = self.channels[channel_id].permissions_for.return_value
        if not permissions.read_message_history:
            return  # Discord's answer: no messages, and no error
        found = [
            post
            for post in self.posts
            if post.channel_id == channel_id and post.id > after_id
        ]
        found.sort(key=lambda post: int(post.id), reverse=not oldest_first)
        for message in found[:limit]:
            yield message

    def _author(self, author_id: int) -> MagicMock:
        if author_id not in self._authors:
            self._authors[author_id] = MagicMock(spec=discord.Member, id=author_id)
        return self._authors[author_id]


def failing_send(
    fake: FakeDiscord, error: BaseException, *, created: bool
) -> Callable[..., Awaitable[None]]:
    """A send to the channel that raises ``error``, after Discord created the
    message if ``created``."""

    async def send(**kwargs: Any) -> None:
        if created:
            await fake.post(**kwargs)
        raise error

    return send
