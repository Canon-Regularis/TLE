"""KCPC and TLE agree on which roles members may give themselves.

Members take KCPC's ping roles with /notify and TLE's reminder role with
/remind on. Admins choose them with /kcpc role and ;remind here, which check
the role with ``admin/cog.py``'s ``_check_pings_only`` and the reminders cog's
``_self_assignable_problem``. Both rest on ``discord_common.pings_only_problem``
and ``bot_roles.purpose_problem``, so for the same role they refuse or accept
together. The roles here are below the bot's highest role and not managed,
which only TLE's check looks at (/notify checks those with its own messages).
"""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from tle import constants
from tle.cogs.reminders import Reminders
from tle.kcpc.core.errors import KcpcUserError
from tle.kcpc.features.admin.cog import _check_pings_only
from tle.util.db.user_db_conn import UserDbConn

GUILD_ID = 1_100_000_000_000_000_001
ROLE_ID = 1_300_000_000_000_000_001
OTHER_ROLE_ID = 1_300_000_000_000_000_002
BOT_ROLE_ID = 1_300_000_000_000_000_009
EVERYONE = discord.Permissions(view_channel=True, send_messages=True)


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_PURGATORY', 'Purgatory')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


def make_role(
    guild: MagicMock,
    role_id: int,
    name: str,
    *,
    position: int = 3,
    permissions: discord.Permissions = EVERYONE,
) -> discord.Role:
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={
            'id': role_id,
            'name': name,
            'position': position,
            'permissions': str(permissions.value),
        },
    )


@pytest.fixture
def guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.default_role = make_role(guild, GUILD_ID, '@everyone', position=0)
    guild.channels = []
    guild.me = MagicMock(spec=discord.Member)
    guild.me.top_role = make_role(guild, BOT_ROLE_ID, 'TLE', position=10)
    guild.roles = [guild.default_role, guild.me.top_role]
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )
    return guild


def add_role(
    guild: MagicMock, name: str, role_id: int = ROLE_ID, **kwargs: Any
) -> discord.Role:
    role = make_role(guild, role_id, name, **kwargs)
    guild.roles = [*guild.roles, role]
    return role


async def just_for_pings(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    return add_role(guild, 'Contest pings')


async def tle_admin(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    return add_role(guild, 'Admin')


async def trusted(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    return add_role(guild, 'Trusted')


async def with_permissions(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    more = EVERYONE | discord.Permissions(embed_links=True)
    return add_role(guild, 'Helpers', permissions=more)


async def with_an_overwrite(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    role = add_role(guild, 'Muted')
    channel = MagicMock(spec=discord.TextChannel, mention='<#5>')
    channel.overwrites_for.side_effect = lambda target: (
        discord.PermissionOverwrite(send_messages=False)
        if target is role
        else discord.PermissionOverwrite()
    )
    guild.channels = [channel]
    return role


async def stored_for_a_rank(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    role = add_role(guild, 'Blue')
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', role.id)
    return role


async def named_after_a_rank(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    return add_role(guild, 'Expert')


async def named_after_a_rank_twice(
    guild: MagicMock, user_db: UserDbConn
) -> discord.Role:
    # The bot gives neither for the rank, but the rank update takes both away.
    add_role(guild, 'Expert', OTHER_ROLE_ID)
    return add_role(guild, 'Expert')


async def named_after_a_rank_another_chosen(
    guild: MagicMock, user_db: UserDbConn
) -> discord.Role:
    chosen = add_role(guild, 'Blue', OTHER_ROLE_ID)
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', chosen.id)
    return add_role(guild, 'Expert')


@pytest.mark.parametrize(
    ('make', 'allowed'),
    [
        (just_for_pings, True),
        (tle_admin, False),
        (trusted, False),
        (with_permissions, False),
        (with_an_overwrite, False),
        (stored_for_a_rank, False),
        (named_after_a_rank, False),
        (named_after_a_rank_twice, False),
        (named_after_a_rank_another_chosen, False),
    ],
    ids=lambda value: getattr(value, '__name__', str(value)),
)
async def test_kcpc_and_tle_refuse_the_same_roles(
    guild: MagicMock,
    user_db: UserDbConn,
    make: Callable[[MagicMock, UserDbConn], Any],
    allowed: bool,
) -> None:
    role = await make(guild, user_db)
    bot = SimpleNamespace(user_db=user_db)

    try:
        await _check_pings_only(bot, role)  # type: ignore[arg-type]
        kcpc_allows = True
    except KcpcUserError:
        kcpc_allows = False
    reminders = SimpleNamespace(bot=bot)
    tle_problem = await Reminders._self_assignable_problem(reminders, role)  # type: ignore[arg-type]

    assert kcpc_allows == allowed
    assert (tle_problem is None) == allowed
