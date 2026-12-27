"""The context type of TLE's commands, for the type checker.

Every command runs in a server: the access service's check refuses any other
with ``NoPrivateMessage`` before it runs. ``GuildContext`` says so, and that
the bot is a ``TLEBot``, so the cogs' uses of ``ctx.guild`` and ``ctx.bot``
are checked. The context a command gets is the bot's ``TLEContext``; nothing
is ever made a ``GuildContext``.

A member's ``author`` may still be a ``discord.User``, such as a member who
has since left, so code that needs a ``discord.Member`` checks for one.
"""

from typing import TYPE_CHECKING

import discord

from tle.access.context import TLEContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

# The answer to a command that needs its author to be a member of the server,
# when they no longer are.
NOT_A_MEMBER_TEXT = "You're no longer a member of this server."


class GuildContext(TLEContext):
    """A command's context in a server, as every command's is."""

    if TYPE_CHECKING:
        bot: TLEBot

        @property
        def guild(self) -> discord.Guild: ...
