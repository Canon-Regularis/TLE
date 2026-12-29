import asyncio
import collections
import contextlib
import logging
import re
import unicodedata
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from tle import constants
from tle.util import discord_common, hybrid, markdown
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

# A colour as admins type it: six hex digits, after an optional # or 0x.
_COLOUR = re.compile(r'(?:#|0[xX])?([0-9a-fA-F]{6})')
# Discord's limit on the value of an embed's field.
_FIELD_LIMIT = 1024
# A spoiler in a message's text: ||hidden||.
_SPOILER = re.compile(r'\|\|(.+?)\|\|', re.DOTALL)
_SPOILER_MARK = re.compile(r'\|\|')
# How many deleted messages the cog remembers, so as not to repost one whose
# deletion it handled while it was fetching it.
_DELETED_KEPT = 1000
# The name of the field that links a spoiler attachment, still hidden.
SPOILER_FIELD = 'Attachment (spoiler)'
# The least room worth a description in a field.
_MIN_DESCRIPTION = 20
_BACKSLASH = chr(92)
# How many reactions a message may need.
Threshold = commands.Range[int, 1, 1000]
# The permissions the bot needs to read a starred message, and to repost it.
_READ_PERMISSIONS = ('view_channel', 'read_message_history')
_POST_PERMISSIONS = ('view_channel', 'send_messages', 'embed_links')
# A message's link, as Discord's Copy Message Link gives it.
_MESSAGE_LINK = re.compile(
    r'<?https?://(?:(?:www|ptb|canary)\.)?discord(?:app)?\.com/channels/'
    r'(\d{1,20})/(\d{1,20})/(\d{1,20})/?(?:[?#]\S*)?>?'
)
_MESSAGE_ID = re.compile(r'\d{15,20}')
# The largest ID Discord gives, and SQLite holds.
_MAX_MESSAGE_ID = 2**63 - 1
_CUSTOM_EMOJI = re.compile(r'<a?:\w{2,32}:\d{15,20}>')
# What joins and changes the symbols of a Unicode emoji: a joiner, variation
# selectors and the keycap.
_EMOJI_GLUE = frozenset('\u200d\ufe0e\ufe0f\u20e3')
# The blocks of emoji, whose newer ones the Unicode data of an older Python
# doesn't know yet.
_EMOJI_BLOCKS = ((0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF))
# Emoji whose characters Unicode counts as letters or punctuation.
_OTHER_EMOJI = frozenset('\u2139\u24c2\u203c\u2049\u3030\u303d')
_MAX_CHOICES = 25  # the most autocomplete suggestions Discord shows
_CHOICE_LIMIT = 100

# The replies to admins. Embeds never ping, so they show emojis and channels
# as they are.
BAD_COLOUR_TEXT = 'Give the colour as six hex digits, such as `#ffd700`.'
NOT_ON_STARBOARD_TEXT = "{emoji} isn't a starboard emoji."
ADD_IT_TEXT = "{emoji} isn't a starboard emoji. Add it with `/starboard add`."
NO_CHANNEL_TEXT = '{emoji} has no starboard channel.'
NO_REPOST_TEXT = "That message hasn't been reposted with {emoji}."
ADDED_TEXT = (
    'Added {emoji}: a message that gets {reactions} is reposted in {channel}, '
    'in colour `{colour}`.'
)
ADDED_WITHOUT_CHANNEL_TEXT = (
    'Added {emoji}: once you use `/starboard here` in a channel, a message that '
    'gets {reactions} is reposted there, in colour `{colour}`.'
)
DELETED_TEXT = 'Deleted {emoji} and its settings. Its reposts stay.'
THRESHOLD_TEXT = 'A message now needs {reactions} to be reposted.'
COLOUR_TEXT = 'New reposts for {emoji} are in colour `{colour}`.'
HERE_TEXT = 'Reposts for {emoji} now go to {channel}.'
CLEARED_TEXT = (
    'Stopped posting the starred messages of {emoji}. Its threshold and colour '
    'stay, ready for `/starboard here`.'
)
FORGOTTEN_TEXT = "Forgot that message's repost for {emoji}: it can be reposted again."
FOLLOWING_DELETES_TEXT = 'Deleting a message deletes its reposts too.'
BAD_EMOJI_TEXT = "Give one emoji, such as ⭐, or one of this server's own emojis."
BAD_MESSAGE_TEXT = (
    "Give the message's link, from Copy Message Link in its menu, or its ID."
)
OTHER_SERVER_TEXT = 'That message is in another server.'
CANT_POST_HERE_TEXT = "I can't post here yet: give me {permissions} in this channel."
MORE_ATTACHMENTS_FIELD = 'More attachments'
DESCRIPTION_FIELD = 'Image description'
KEEPING_REPOSTS_TEXT = (
    'Deleting a message keeps its reposts. Delete a repost to remove it.'
)


class StarboardCogError(commands.CommandError):
    """A starboard command or repost that can't be done; its text says why."""


def parse_colour(text: str) -> int:
    """The colour that ``text`` gives as six hex digits, such as #ffd700,
    ffd700 or 0xffd700.

    ``StarboardCogError``, whose text says how to give one, if it gives none.
    """
    match = _COLOUR.fullmatch(text.strip())
    if match is None:
        raise StarboardCogError(BAD_COLOUR_TEXT)
    return int(match.group(1), 16)


def _colour_text(colour: int) -> str:
    return f'#{colour:06x}'


def _reactions(count: int, emoji: str) -> str:
    """Such as '5 ⭐ reactions'."""
    return f'{count} {emoji} reaction{"" if count == 1 else "s"}'


def is_emoji(text: str) -> bool:
    """Whether ``text`` is one emoji: a custom one, as ``<:name:id>``, or a
    Unicode one, with any modifiers, joined parts or keycap.
    """
    if _CUSTOM_EMOJI.fullmatch(text):
        return True
    if text[:1] in '0123456789#*' and len(text) > 1:  # a keycap, such as 1️⃣
        return text[-1] == '\u20e3' and set(text[1:]) <= _EMOJI_GLUE
    symbols = 0
    regional = 0
    previous = ''
    for index, char in enumerate(text):
        code = ord(char)
        if 0x1F1E6 <= code <= 0x1F1FF:  # half a flag
            regional += 1
            symbols += regional % 2
        elif (
            char in _EMOJI_GLUE
            or 0x1F3FB <= code <= 0x1F3FF  # a skin tone
            or 0xE0020 <= code <= 0xE007F  # the tags of a flag such as England's
            or (code > 0x7F and unicodedata.category(char) in ('Mn', 'Me'))
        ):
            pass
        elif _emoji_symbol(char, text[index + 1 : index + 2]):
            symbols += previous != '\u200d'
        else:
            return False
        previous = char
    return symbols == 1 and regional % 2 == 0


def _emoji_symbol(char: str, after: str) -> bool:
    """Whether ``char``, followed by ``after``, is an emoji's own symbol."""
    code = ord(char)
    if code <= 0x7F:
        return False
    if char in _OTHER_EMOJI or any(low <= code <= high for low, high in _EMOJI_BLOCKS):
        return True
    kind = unicodedata.category(char)
    # Arrows and the like are emoji only as Discord sends them: with U+FE0F.
    return kind == 'So' or (kind in ('Sm', 'Po', 'Pd') and after == '\ufe0f')


def message_id_in(text: str, guild_id: int) -> int:
    """The ID of the message that ``text`` gives as a link or as an ID.

    ``StarboardCogError`` if it gives none, or a message of another server.
    """
    text = text.strip()
    if _MESSAGE_ID.fullmatch(text):
        message_id = int(text)
    else:
        link = _MESSAGE_LINK.fullmatch(text)
        if link is None:
            raise StarboardCogError(BAD_MESSAGE_TEXT)
        if int(link[1]) != guild_id:
            raise StarboardCogError(OTHER_SERVER_TEXT)
        message_id = int(link[3])
    if message_id > _MAX_MESSAGE_ID:
        raise StarboardCogError(BAD_MESSAGE_TEXT)
    return message_id


def _missing(channel: Any, member: Any, names: tuple[str, ...]) -> list[str]:
    """The permissions of ``names`` that ``member`` lacks in ``channel``, as
    Discord names them, such as 'Send Messages'.
    """
    permissions = channel.permissions_for(member)
    return [
        name.replace('_', ' ').title()
        for name in names
        if not getattr(permissions, name)
    ]


def _joined(names: list[str]) -> str:
    """'a', 'a and b', or 'a, b and c'."""
    return names[0] if len(names) == 1 else f'{", ".join(names[:-1])} and {names[-1]}'


def _hidden_from_some_readers(readers: Any, source: Any, starboard: Any) -> bool:
    """Whether one of ``readers``, roles or members, can see the channel
    ``starboard`` but not the channel ``source``.
    """
    return any(
        starboard.permissions_for(reader).view_channel
        and not source.permissions_for(reader).view_channel
        for reader in readers
    )


def _emoji_name(emoji: str) -> str:
    """How a suggestion shows ``emoji``: a custom one by its name, ':kcpc:'."""
    if _CUSTOM_EMOJI.fullmatch(emoji):
        return f':{discord.PartialEmoji.from_str(emoji).name}:'
    return emoji


def _description(file: discord.Attachment, room: int) -> str | None:
    """What describes the attachment ``file``, escaped and cut to ``room``
    characters; None if nothing does or there is no room.
    """
    if not file.description or room < _MIN_DESCRIPTION:
        return None
    text = markdown.escape(file.description)
    if len(text) <= room:
        return text
    cut = text[: room - 1]
    # Not half an escape: a backslash whose character was cut off.
    if (len(cut) - len(cut.rstrip(_BACKSLASH))) % 2:
        cut = cut[:-1]
    return f'{cut}…'


def _shortened(content: str) -> str:
    """``content``, cut to fit a field if it must, with any spoiler it cuts
    into closed again, so that the rest of it stays hidden.
    """
    if len(content) <= _FIELD_LIMIT:
        return content
    # Without a lone | at the end, which would be half a spoiler's mark.
    cut = content[: _FIELD_LIMIT - 1].rstrip('|')
    if len(_SPOILER_MARK.findall(cut)) % 2:
        cut = cut[: _FIELD_LIMIT - 3].rstrip('|')
        if len(_SPOILER_MARK.findall(cut)) % 2:
            cut += '||'
    # The repost links to the whole message.
    return f'{cut}…'


def _in_spoiler(content: str, url: str | None) -> bool:
    """Whether ``url`` is inside a spoiler in ``content``."""
    return url is not None and any(url in part for part in _SPOILER.findall(content))


class Starboard(commands.Cog):
    """Reposts messages that get enough reactions with a starboard emoji.

    Each server's admins choose its starboard emojis, and for each one the
    channel its reposts go to, how many reactions a message needs and the
    colour of the reposts. Messages in the server's staff channel, or in a
    thread in it, are never reposted, since they are for staff alone. Nor are
    those that some readers of the starboard channel couldn't read where they
    were posted: in a private thread, or in a channel hidden from them. Those
    in an age-restricted channel are reposted only in an age-restricted
    starboard, and spoilers stay hidden in reposts.

    Deleting a message deletes its reposts too, unless the server's admins
    switch it off with /starboard follow_deletes.
    """

    def __init__(self, bot: 'TLEBot') -> None:
        self.bot = bot
        self.locks: dict[int, asyncio.Lock] = {}
        # The messages most recently deleted, newest last.
        self.deleted: collections.OrderedDict[int, None] = collections.OrderedDict()
        self.logger = logging.getLogger(self.__class__.__name__)
        # The problems reported in each server, by what they are about, until
        # a repost shows them fixed.
        self.reported: dict[int, set[tuple[str, object]]] = {}

    def _report_once(
        self, guild: discord.Guild, about: tuple[str, object], problem: str
    ) -> None:
        """Warn of ``problem`` in ``guild``, unless a problem ``about`` the same
        thing was reported and isn't fixed yet.
        """
        reported = self.reported.setdefault(guild.id, set())
        if about not in reported:
            reported.add(about)
            self.logger.warning(f'Starboard of {guild.name} ({guild.id}): {problem}')

    def _fixed(self, guild: discord.Guild, *about: tuple[str, object]) -> None:
        """Forget the problems ``about`` these, which a repost shows fixed."""
        self.reported.get(guild.id, set()).difference_update(about)

    async def emoji_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The server's starboard emojis, those with ``current`` in them first."""
        if interaction.guild_id is None:
            return []  # in a DM: no server, no emojis
        emojis = await self.bot.user_db.starboard.get_starboard_emojis(
            interaction.guild_id
        )
        # Discord takes no suggestion longer than 100 characters.
        emojis = [emoji for emoji in emojis if len(emoji) <= _CHOICE_LIMIT]
        typed = current.strip()
        emojis.sort(key=lambda emoji: typed not in emoji)
        return [
            app_commands.Choice(name=_emoji_name(emoji), value=emoji)
            for emoji in emojis[:_MAX_CHOICES]
        ]

    @commands.Cog.listener()
    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        guild_id = payload.guild_id
        if guild_id is None:
            return
        if not discord_common.bot_works_in(self.bot, guild_id):
            return  # ALLOWED_GUILD_IDS leaves the server out: nothing is reposted
        emoji = str(payload.emoji)
        entry = await self.bot.user_db.starboard.get_starboard_entry(guild_id, emoji)
        if entry is None:
            return
        channel_id, threshold, color = entry
        try:
            await self.check_and_add_to_starboard(
                channel_id, threshold, color, emoji, payload
            )
        except StarboardCogError as e:
            self.logger.info(f'Failed to starboard: {e!r}')

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        if payload.guild_id is not None:
            await self._after_deletion(payload.guild_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        if payload.guild_id is not None:
            await self._after_deletion(payload.guild_id, sorted(payload.message_ids))

    async def _after_deletion(self, guild_id: int, message_ids: list[int]) -> None:
        """Forget the deleted messages that were reposts, and delete the reposts
        of the others, unless the server keeps them.
        """
        user_db = self.bot.user_db
        follow = await user_db.starboard.get_starboard_follow_deletes(guild_id)
        to_delete: list[tuple[str, int, int | None]] = []
        # A repost being made holds the lock until it is recorded, so it is
        # found here; one made later sees the message was deleted.
        async with self.locks.setdefault(guild_id, asyncio.Lock()):
            for message_id in message_ids:
                self.deleted[message_id] = None
                if await user_db.starboard.remove_starboard_message(
                    starboard_msg_id=message_id
                ):
                    self.logger.info(f'Forgot repost {message_id}, which was deleted')
                if not follow:
                    continue
                for repost in await user_db.starboard.get_starboard_reposts(message_id):
                    to_delete.append(repost)
                    await user_db.starboard.remove_starboard_message(
                        original_msg_id=message_id, emoji=repost[0]
                    )
            while len(self.deleted) > _DELETED_KEPT:
                self.deleted.popitem(last=False)
        for emoji, repost_id, channel_id in to_delete:
            await self._delete_repost(guild_id, emoji, repost_id, channel_id)

    async def _delete_repost(
        self, guild_id: int, emoji: str, repost_id: int, channel_id: int | None
    ) -> None:
        """Delete repost ``repost_id``, in channel ``channel_id`` or, for a repost
        made before channels were recorded, in ``emoji``'s starboard channel.
        """
        if channel_id is None:
            entry = await self.bot.user_db.starboard.get_starboard_entry(
                guild_id, emoji
            )
            channel_id = None if entry is None else entry[0]
        channel = discord_common.message_channel(
            None if channel_id is None else self.bot.get_channel(channel_id)
        )
        if channel is None:
            self.logger.info(f'Kept repost {repost_id}: its channel is unknown')
            return
        try:
            await channel.get_partial_message(repost_id).delete()
        except discord.NotFound:
            pass  # deleted already
        except discord.HTTPException as e:
            self.logger.warning(f'Could not delete repost {repost_id}: {e}')
        else:
            self.logger.info(f'Deleted repost {repost_id}, as its original was')

    @staticmethod
    def prepare_embed(message: discord.Message, color: int) -> discord.Embed:
        embed = discord.Embed(color=color, timestamp=message.created_at)
        channel = message.channel
        # Always a server's channel; a direct message's would have no mention.
        mention = (
            f'<#{channel.id}>'
            if isinstance(channel, (discord.DMChannel, discord.GroupChannel))
            else channel.mention
        )
        embed.add_field(name='Channel', value=mention)
        embed.add_field(name='Jump to', value=f'[Original]({message.jump_url})')

        if message.content:
            embed.add_field(
                name='Content', value=_shortened(message.content), inline=False
            )

        if message.embeds:
            data = message.embeds[0]
            if data.type == 'image' and not _in_spoiler(message.content, data.url):
                embed.set_image(url=data.url)

        if message.attachments:
            file, *others = message.attachments
            if file.is_spoiler():
                # An image of an embed always shows: a link stays hidden, and so
                # does what describes it.
                shown = markdown.link(file.filename, file.url)
                room = _FIELD_LIMIT - len(f'||{shown}: ||')
                description = _description(file, room)
                if description:
                    # A URL in it keeps its || whole, which would end the spoiler.
                    shown += ': ' + description.replace('||', '|\u200b|')
                embed.add_field(name=SPOILER_FIELD, value=f'||{shown}||', inline=False)
            elif file.filename.lower().endswith(('png', 'jpeg', 'jpg', 'gif', 'webp')):
                embed.set_image(url=file.url)
                description = _description(file, _FIELD_LIMIT)
                if description:
                    # An embed's image has no description of its own.
                    embed.add_field(
                        name=DESCRIPTION_FIELD, value=description, inline=False
                    )
            else:
                embed.add_field(
                    name='Attachment',
                    value=markdown.link(file.filename, file.url),
                    inline=False,
                )
            if others:
                # Counted, not shown: one may be a spoiler.
                more = 'attachment' if len(others) == 1 else 'attachments'
                embed.add_field(
                    name=MORE_ATTACHMENTS_FIELD,
                    value=f'{len(others)} more {more}, in the original',
                    inline=False,
                )

        embed.set_footer(
            text=str(message.author),
            icon_url=message.author.display_avatar.url,
        )
        return embed

    async def check_and_add_to_starboard(
        self,
        channel_id: int,
        threshold: int,
        color: int | None,
        emoji: str,
        payload: discord.RawReactionActionEvent,
    ) -> None:
        guild = (
            None if payload.guild_id is None else self.bot.get_guild(payload.guild_id)
        )
        if guild is None:
            return  # not a server's message, or one the bot has left
        starboard_channel = discord_common.message_channel(
            guild.get_channel(channel_id)
        )
        if starboard_channel is None:
            self._report_once(
                guild,
                ('channel', emoji),
                f'the starboard channel of {emoji} no longer exists: use '
                '/starboard here in another',
            )
            return

        channel = discord_common.message_channel(
            self.bot.get_channel(payload.channel_id)
        )
        if channel is None:
            raise StarboardCogError('Channel of the message not found')
        kept = self._kept_from_starboard(guild, channel, starboard_channel)
        if kept is not None:
            self.logger.debug(f'Not reposting message {payload.message_id}: {kept}')
            return
        if guild.me.is_timed_out():
            # Discord then lets the bot read alone, whatever its permissions say.
            self._report_once(
                guild, ('timeout', None), 'I am timed out, so I repost nothing'
            )
            return
        for place, names, to in (
            (channel, _READ_PERMISSIONS, 'read starred messages'),
            (starboard_channel, _POST_PERMISSIONS, 'repost them'),
        ):
            missing = _missing(place, guild.me, names)
            if missing:
                self._report_once(
                    guild,
                    (to, place.id),
                    f'I need {_joined(missing)} in #{place.name} ({place.id}) to {to}',
                )
                return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.NotFound:
            return  # deleted since the reaction
        except discord.HTTPException as e:
            self._report_once(
                guild,
                ('read starred messages', channel.id),
                f'Discord refused to let me read #{channel.name} ({channel.id}): '
                f'{e.status} {e.text}',
            )
            return
        if message.type != discord.MessageType.default or (
            not message.content and not message.attachments
        ):
            raise StarboardCogError('Cannot starboard this message')

        count = sum(r.count for r in message.reactions if str(r) == emoji)
        if count < threshold:
            return
        # Every member, whose roles combine and who may have overwrites of their
        # own: too slow to check at each reaction, so only now.
        source = channel.parent if isinstance(channel, discord.Thread) else channel
        if _hidden_from_some_readers(guild.members, source, starboard_channel):
            self.logger.debug(
                f'Not reposting message {message.id}: a member who reads the '
                "starboard can't see its channel"
            )
            return

        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            if message.id in self.deleted:
                return
            if await self.bot.user_db.starboard.check_exists_starboard_message(
                message.id, emoji
            ):
                return
            # Not `color or ...`: 0, which is #000000, is a colour too.
            if color is None:
                color = constants._DEFAULT_COLOR
            embed = self.prepare_embed(message, color)
            try:
                star_msg = await starboard_channel.send(embed=embed)
            except discord.HTTPException as e:
                self._report_once(
                    guild,
                    ('repost them', starboard_channel.id),
                    'Discord refused to let me post in '
                    f'#{starboard_channel.name} ({starboard_channel.id}): '
                    f'{e.status} {e.text}',
                )
                return
            self._fixed(
                guild,
                ('timeout', None),
                ('channel', emoji),
                ('read starred messages', channel.id),
                ('repost them', starboard_channel.id),
            )
            await self.bot.user_db.starboard.add_starboard_message(
                message.id, star_msg.id, guild.id, emoji, starboard_channel.id
            )
            self.logger.info(f'Added message {message.id} to starboard under {emoji}')

    def _kept_from_starboard(
        self, guild: discord.Guild, channel: Any, starboard: Any
    ) -> str | None:
        """Why messages in ``channel`` must not be reposted in ``starboard``,
        or None if they may be.

        Messages in the server's staff channel, or in a thread in it, are for
        staff alone. And as a repost shows a message to everyone who can read
        the starboard, messages that some of them couldn't read where they
        were posted stay there too: those in a private thread, or in a channel
        that a role able to see the starboard can't see (for a thread, the
        channel it is in). Those in an age-restricted channel are for adults
        alone, so they go only to an age-restricted starboard. Members are
        checked one by one only once a message has enough reactions.

        The bot's access service knows the staff channel; without one, no
        channel is the staff channel. While the server's access settings need
        repair, the staff channel is unknown, so nothing may be reposted.
        """
        access = getattr(self.bot, 'access', None)
        if access is not None:
            settings = access.guild_access(guild.id)
            if settings.broken:
                return "the server's access settings need repair"
            place: int | None
            if isinstance(channel, discord.Thread):
                place = channel.parent_id
            else:
                place = getattr(channel, 'id', None)
            if settings.staff_channel is not None and place == settings.staff_channel:
                return 'it is in the staff channel'
        if isinstance(channel, discord.Thread):
            if channel.is_private():
                return 'it is in a private thread'
            channel = channel.parent
            if channel is None:
                return "its thread's channel is unknown"
        if channel.is_nsfw() and not starboard.is_nsfw():
            return 'it is in an age-restricted channel, and the starboard is not'
        if _hidden_from_some_readers(guild.roles, channel, starboard):
            return 'not every reader of the starboard can see its channel'
        return None

    @hybrid.group(brief='Show the starboard commands', fallback='show')
    async def starboard(self, ctx: GuildContext) -> None:
        """Show the starboard commands.

        Once a message gets enough reactions with a starboard emoji, the bot
        reposts it in that emoji's channel. Messages in the staff channel and
        its threads, in private threads, and in channels that some readers of
        the starboard channel can't see are never reposted. Nor are those in an
        age-restricted channel, unless the starboard channel is one too.
        Spoilers stay hidden, and deleting a message deletes its reposts unless
        you switch that off with /starboard follow_deletes.

        Examples:
            /starboard show
            ;starboard
        """
        await ctx.send_help(ctx.command)

    @starboard.command(
        brief='Add a starboard emoji and set how many of its reactions a message needs'
    )
    @app_commands.describe(
        emoji='The emoji members react with, such as ⭐',
        threshold='How many reactions with the emoji a message needs, from 1 to 1000',
        color=(
            "The colour of the emoji's reposts, as six hex digits such as #ffd700; "
            f'{_colour_text(constants._DEFAULT_COLOR)} if left out'
        ),
    )
    async def add(
        self,
        ctx: GuildContext,
        emoji: str,
        threshold: Threshold,
        color: str | None = None,
    ) -> None:
        """Add a starboard emoji, and set how many reactions with it a message
        needs to be reposted. Adding an emoji again replaces its threshold and
        colour.

        Its reposts go to the channel where you use /starboard here.

        Examples:
            /starboard add ⭐ 5
            ;starboard add ⭐ 5 #ffd700
        """
        emoji = emoji.strip()
        if not is_emoji(emoji):
            raise StarboardCogError(BAD_EMOJI_TEXT)
        colour = constants._DEFAULT_COLOR if color is None else parse_colour(color)
        await self.bot.user_db.starboard.add_starboard_emoji(
            ctx.guild.id, emoji, threshold, colour
        )
        reactions = _reactions(threshold, emoji)
        entry = await self.bot.user_db.starboard.get_starboard_entry(
            ctx.guild.id, emoji
        )
        if entry is None:
            text = ADDED_WITHOUT_CHANNEL_TEXT.format(
                emoji=emoji, reactions=reactions, colour=_colour_text(colour)
            )
        else:
            text = ADDED_TEXT.format(
                emoji=emoji,
                reactions=reactions,
                channel=f'<#{entry[0]}>',
                colour=_colour_text(colour),
            )
        await ctx.send(embed=discord_common.embed_success(text))

    @starboard.command(brief='Delete a starboard emoji and its settings')
    @app_commands.describe(emoji='The starboard emoji to delete')
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def delete(self, ctx: GuildContext, emoji: str) -> None:
        """Delete a starboard emoji, with its channel, threshold and colour. Its
        reposts stay.

        Examples:
            /starboard delete ⭐
        """
        if not await self.bot.user_db.starboard.delete_starboard_emoji(
            ctx.guild.id, emoji
        ):
            raise StarboardCogError(NOT_ON_STARBOARD_TEXT.format(emoji=emoji))
        await ctx.send(
            embed=discord_common.embed_success(DELETED_TEXT.format(emoji=emoji))
        )

    @starboard.command(
        brief="Change how many of a starboard emoji's reactions a message needs"
    )
    @app_commands.describe(
        emoji='The starboard emoji to change',
        threshold='How many reactions with the emoji a message needs, from 1 to 1000',
    )
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def edit_threshold(
        self, ctx: GuildContext, emoji: str, threshold: Threshold
    ) -> None:
        """Change how many reactions with a starboard emoji a message needs to
        be reposted.

        Examples:
            /starboard edit_threshold ⭐ 10
        """
        changed = await self.bot.user_db.starboard.update_starboard_threshold(
            ctx.guild.id, emoji, threshold
        )
        if not changed:
            raise StarboardCogError(ADD_IT_TEXT.format(emoji=emoji))
        text = THRESHOLD_TEXT.format(reactions=_reactions(threshold, emoji))
        await ctx.send(embed=discord_common.embed_success(text))

    @starboard.command(brief="Change the colour of a starboard emoji's reposts")
    @app_commands.describe(
        emoji='The starboard emoji to change',
        color='The new colour of its reposts, as six hex digits such as #ffd700',
    )
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def edit_color(self, ctx: GuildContext, emoji: str, color: str) -> None:
        """Change the colour of a starboard emoji's reposts. Reposts made
        already keep their colour.

        Examples:
            /starboard edit_color ⭐ #ffd700
            ;starboard edit_color ⭐ ffd700
        """
        colour = parse_colour(color)
        changed = await self.bot.user_db.starboard.update_starboard_color(
            ctx.guild.id, emoji, colour
        )
        if not changed:
            raise StarboardCogError(ADD_IT_TEXT.format(emoji=emoji))
        text = COLOUR_TEXT.format(emoji=emoji, colour=_colour_text(colour))
        await ctx.send(embed=discord_common.embed_success(text))

    @starboard.command(brief="Post an emoji's starred messages in this channel")
    @app_commands.describe(
        emoji='The emoji whose starred messages are posted in this channel'
    )
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def here(self, ctx: GuildContext, emoji: str) -> None:
        """Post an emoji's starred messages in this channel: a message that gets
        enough reactions with the emoji is reposted here. This replaces the
        emoji's earlier channel, if it had one.

        Nothing is reposted until the emoji is added with /starboard add too.

        Examples:
            /starboard here ⭐
            ;starboard here ⭐
        """
        channel = discord_common.message_channel(ctx.channel)
        if channel is None or isinstance(channel, discord.Thread):
            raise StarboardCogError(discord_common.NOT_IN_A_THREAD_MESSAGE)
        emoji = emoji.strip()
        if not is_emoji(emoji):
            raise StarboardCogError(BAD_EMOJI_TEXT)
        await self.bot.user_db.starboard.set_starboard_channel(
            ctx.guild.id, emoji, channel.id
        )
        text = HERE_TEXT.format(emoji=emoji, channel=channel.mention)
        missing = _missing(channel, ctx.guild.me, _POST_PERMISSIONS)
        if not missing:
            await ctx.send(embed=discord_common.embed_success(text))
            return
        text += ' ' + CANT_POST_HERE_TEXT.format(permissions=_joined(missing))
        if ctx.interaction is not None:
            # The answer to a slash command needs no permission in the channel.
            await ctx.send(embed=discord_common.embed_success(text))
            return
        # Plain text needs no Embed Links; without Send Messages nothing goes.
        with contextlib.suppress(discord.Forbidden):
            await ctx.send(text)

    @starboard.command(brief="Stop posting an emoji's starred messages")
    @app_commands.describe(emoji='The emoji whose starred messages to stop posting')
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def clear(self, ctx: GuildContext, emoji: str) -> None:
        """Stop posting an emoji's starred messages, by clearing its channel. The
        emoji keeps its threshold and colour, so /starboard here starts posting
        them again.

        Examples:
            /starboard clear ⭐
        """
        cleared = await self.bot.user_db.starboard.clear_starboard_channel(
            ctx.guild.id, emoji
        )
        if not cleared:
            raise StarboardCogError(NO_CHANNEL_TEXT.format(emoji=emoji))
        await ctx.send(
            embed=discord_common.embed_success(CLEARED_TEXT.format(emoji=emoji))
        )

    @starboard.command(
        brief="Forget a message's repost, so that it can be reposted again"
    )
    @app_commands.describe(
        emoji='The starboard emoji the message was reposted with',
        message=(
            "The message's link, from Copy Message Link in its menu, or its ID; "
            "the repost's works too"
        ),
    )
    @app_commands.autocomplete(emoji=emoji_autocomplete)
    async def remove(self, ctx: GuildContext, emoji: str, message: str) -> None:
        """Forget that a message was reposted with a starboard emoji, so that it
        can be reposted again. The repost stays, but deleting it has the same
        effect. Give the link of the message or of its repost, from Copy Message
        Link in its menu, or its ID.

        Examples:
            /starboard remove ⭐ https://discord.com/channels/1/2/3
            ;starboard remove ⭐ 1234567890123456789
        """
        message_id = message_id_in(message, ctx.guild.id)
        user_db = self.bot.user_db
        removed = await user_db.starboard.remove_starboard_message(
            original_msg_id=message_id, emoji=emoji
        )
        if not removed:
            # The link of the repost, then.
            found = await user_db.starboard.get_starboard_original(message_id)
            if found is not None:
                removed = await user_db.starboard.remove_starboard_message(
                    original_msg_id=found[0], emoji=emoji
                )
        if not removed:
            raise StarboardCogError(NO_REPOST_TEXT.format(emoji=emoji))
        await ctx.send(
            embed=discord_common.embed_success(FORGOTTEN_TEXT.format(emoji=emoji))
        )

    @starboard.command(brief='Choose whether deleting a message deletes its reposts')
    @app_commands.describe(
        on='True to delete the reposts of a deleted message, False to keep them; '
        'shows which it is if left out'
    )
    async def follow_deletes(self, ctx: GuildContext, on: bool | None = None) -> None:
        """Choose whether deleting a message also deletes its reposts. It does,
        unless you switch it off. Leave the choice out to see which it is.

        Examples:
            /starboard follow_deletes on:False
            ;starboard follow_deletes yes
        """
        if on is None:
            on = await self.bot.user_db.starboard.get_starboard_follow_deletes(
                ctx.guild.id
            )
        else:
            await self.bot.user_db.starboard.set_starboard_follow_deletes(
                ctx.guild.id, on
            )
        text = FOLLOWING_DELETES_TEXT if on else KEEPING_REPOSTS_TEXT
        await ctx.send(embed=discord_common.embed_success(text))

    @discord_common.send_error_if(StarboardCogError)
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Starboard(bot))
