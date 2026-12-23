"""Feature admin commands under /kcpc, and the roles admins may choose to ping.

Every admin command lives under /kcpc, the group that the kcpc.admin extension
adds and that Discord shows only to members with Manage Server: Discord can
hide only top-level commands. A feature declares its admin commands as a
hybrid group on its own cog, such as /kcpc workshops, and attaches it in
``cog_load``::

    if not attach_admin_group(self.bot, self.admin_group):
        withhold_admin_group(self, self.admin_group)

detaching it again in ``cog_unload``. This relies on how discord.py adds a cog
(``Cog._inject``): it runs ``cog_load`` first, and then registers only the
cog's commands that have no parent. An attached group has one, so it appears
under /kcpc and nowhere else. A group that could not be attached is withheld,
so that it doesn't become a top-level command shown to every member.

Each attached command needs ``kcpc_admin_only()``, as the admin cog's own
commands have it: discord.py never runs the checks of the groups a command is
in, and the command belongs to the feature's cog, not the admin cog.

A feature's posts mention the ping role an admin chose for it, and /notify
lets every member give themselves that role or take it away. TLE's
``discord_common.pings_only_problem`` and, through the Codeforces bridge,
``codeforces_links.rank_role_problem`` say why a role must not be used that
way.
"""

import logging
from typing import Any

from discord.ext import commands

from tle.util import discord_common

logger = logging.getLogger(__name__)

ADMIN_GROUP_NAME = 'kcpc'


def attach_admin_group(
    bot: commands.Bot, group: commands.HybridGroup[Any, ..., Any]
) -> bool:
    """Add ``group`` under /kcpc, as a prefix and a slash subcommand group.

    Returns False, logging why, if the bot has no /kcpc because the kcpc.admin
    extension isn't loaded. If /kcpc already has a command with the group's
    name, raises discord.py's error and changes nothing.
    """
    parent = bot.get_command(ADMIN_GROUP_NAME)
    if not isinstance(parent, commands.HybridGroup):
        logger.info(
            'Not adding /%s %s: the kcpc.admin extension is not loaded',
            ADMIN_GROUP_NAME,
            group.name,
        )
        return False
    if group.name in parent.all_commands:
        # Checked here because discord.py nests the slash group before it
        # finds the name taken by a prefix command, and leaves it nested.
        raise commands.CommandRegistrationError(group.name)
    parent.add_command(group)
    return True


def detach_admin_group(
    bot: commands.Bot, group: commands.HybridGroup[Any, ..., Any]
) -> None:
    """Take ``group`` out of /kcpc again, on both paths. Idempotent.

    The group leaves the parent it was attached to even if that is no longer
    the bot's /kcpc: when the bot closes, discord.py removes the admin cog
    first.
    """
    parent = group.parent
    if (
        isinstance(parent, commands.HybridGroup)
        and parent.all_commands.get(group.name) is group
    ):
        parent.remove_command(group.name)  # the prefix and the slash command
    group.parent = None
    if group.app_command:
        group.app_command.parent = None


def withhold_admin_group(
    cog: commands.Cog, group: commands.HybridGroup[Any, ..., Any]
) -> None:
    """Keep discord.py from registering ``cog``'s ``group``, which isn't attached.

    For ``cog_load``, when ``attach_admin_group`` returns False. discord.py
    would otherwise register the group as a top-level command, outside /kcpc.
    It registers the commands listed in the cog's ``__cog_commands__`` once
    ``cog_load`` returns, so the group and its subcommands are taken out of
    that list. The cog's other commands are unaffected.
    """
    cog.__cog_commands__ = [
        command
        for command in cog.__cog_commands__
        if command is not group and command.root_parent is not group
    ]


# Shared with TLE, which names permissions the same way.
permission_names = discord_common.permission_names
# Shared with TLE: the one rule for roles members give themselves.
pings_only_problem = discord_common.pings_only_problem
