"""Which role the bot gives for each purpose in a server: the rank roles, and
the roles members take for duel and virtual contest pings.

A server's choice is kept by ID in user.db, so a role renamed stays chosen.
Until one is kept, the role named after the purpose, such as Expert, is the
suggestion: if exactly one role has the name, it is taken and kept; if several
do, none is, until an admin chooses one with ``/access role``. A kept role that
was deleted gives way to the suggestion again.

Choosing says which role is meant; ``discord_common.give_role`` checks that the
bot may give it.
"""

import dataclasses
import logging
from typing import Literal

import discord

from tle.util import codeforces_api as cf, db, markdown

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class RoleSpec:
    """A purpose the bot gives a role for: its ``key`` as kept, ``which`` as
    ``/access role`` takes it, the ``name`` the role is looked for by, and the
    ``label`` replies call it.
    """

    key: str
    which: str
    name: str
    label: str


def _rank_spec(rank: cf.Rank) -> RoleSpec:
    which = rank.title.lower().replace(' ', '-')
    return RoleSpec(f'rank:{which}', which, rank.title, f'rank {rank.title}')


# By rank title, in order of rating.
RANK_SPECS: dict[str, RoleSpec] = {
    rank.title: _rank_spec(rank) for rank in cf.RATED_RANKS
}
DUEL = RoleSpec('ping:duel', 'duel', 'Duelist', 'duel pings')
VC = RoleSpec('ping:vc', 'vc', 'Virtual Contestant', 'virtual contest pings')
SPECS: tuple[RoleSpec, ...] = (*RANK_SPECS.values(), DUEL, VC)
BY_WHICH: dict[str, RoleSpec] = {spec.which: spec for spec in SPECS}


class RoleChoiceError(Exception):
    """No role is chosen for ``spec``: none has its name, ``count`` do, or the
    one that has it is chosen for ``other`` already.
    """

    def __init__(
        self,
        spec: RoleSpec,
        kind: Literal['missing', 'shared', 'taken'],
        count: int = 0,
        other: RoleSpec | None = None,
    ) -> None:
        self.spec = spec
        self.kind = kind
        self.count = count
        self.other = other
        name = markdown.code(spec.name)
        choose = f'`/access role {spec.which}`'
        if kind == 'missing':
            text = (
                f'This server has no role for {spec.label}: create one named '
                f'{name}, or ask an admin to choose one with {choose}.'
            )
        elif kind == 'shared':
            text = (
                f'{count} roles here are named {name}, so I give none for '
                f'{spec.label}. Ask an admin to choose one with {choose}.'
            )
        else:
            assert other is not None
            text = (
                f'The role named {name} is the role for {other.label} already, so '
                f'I give none for {spec.label}. Ask an admin to choose one with '
                f'{choose}.'
            )
        super().__init__(text)


def _named(guild: discord.Guild, name: str) -> list[discord.Role]:
    return [role for role in guild.roles if role.name == name and role.id != guild.id]


async def stored_roles(
    guild: discord.Guild, user_db: db.UserDbConn | None
) -> dict[str, int]:
    """The roles ``guild`` chose, by key; none without a database."""
    if user_db is None:
        return {}
    try:
        return await user_db.get_bot_roles(guild.id)
    except db.DatabaseDisabledError:
        return {}


async def choose_role(
    guild: discord.Guild,
    spec: RoleSpec,
    user_db: db.UserDbConn | None,
    *,
    adopt: bool = True,
    stored: dict[str, int] | None = None,
) -> discord.Role:
    """The role ``guild`` gives for ``spec``: the one it chose, or else the
    one role named after it, which is kept as the choice if ``adopt``.

    Raises ``RoleChoiceError`` if no role has the name, or several do.
    ``stored`` saves reading the choices again. With no ``user_db``, as when
    KCPC runs without TLE's database, nothing is chosen or kept.
    """
    if stored is None:
        stored = await stored_roles(guild, user_db)
    kept_id = stored.get(spec.key)
    if kept_id is not None:
        kept = guild.get_role(kept_id)
        if kept is not None:
            return kept
    named = _named(guild, spec.name)
    if not named:
        raise RoleChoiceError(spec, 'missing')
    if len(named) > 1:
        raise RoleChoiceError(spec, 'shared', len(named))
    [role] = named
    # One role for one purpose: a role chosen for another is not taken again.
    for other_key, other_id in stored.items():
        if other_key != spec.key and other_id == role.id:
            other = next(other for other in SPECS if other.key == other_key)
            raise RoleChoiceError(spec, 'taken', other=other)
    if not adopt or user_db is None:
        return role
    try:
        if kept_id is None:
            chosen_id = await user_db.adopt_bot_role(guild.id, spec.key, role.id)
            chosen = guild.get_role(chosen_id)
            # Another first use may have kept another role meanwhile.
            return role if chosen is None else chosen
        # The role kept was deleted.
        logger.info(
            f'The role for {spec.label} in server {guild.id} was deleted; '
            f'{role.id}, named {spec.name}, takes its place.'
        )
        await user_db.set_bot_role(guild.id, spec.key, role.id)
    except db.DatabaseDisabledError:
        pass
    return role


async def rank_roles(
    guild: discord.Guild, user_db: db.UserDbConn | None, *, adopt: bool
) -> dict[str, discord.Role | RoleChoiceError]:
    """The role ``guild`` gives for each rank, by title, or why it has none."""
    stored = await stored_roles(guild, user_db)
    roles: dict[str, discord.Role | RoleChoiceError] = {}
    for title, spec in RANK_SPECS.items():
        try:
            roles[title] = await choose_role(
                guild, spec, user_db, adopt=adopt, stored=stored
            )
        except RoleChoiceError as error:
            roles[title] = error
    return roles


async def purpose_problem(
    role: discord.Role, user_db: db.UserDbConn | None
) -> str | None:
    """Why members must not give themselves ``role``, or None: the rank
    update treats it as a Codeforces rank's role, such as 'the bot gives it
    for rank Expert'.

    Those are the roles ``handle_linking.update_member_rank_role`` gives or
    takes away: the one chosen for each rank, read as the rank update would
    find it (a stored choice, or else the one role named after the rank) but
    without keeping anything (``adopt=False``), and any role named after a
    rank, which it takes from linked members. The rank update only touches
    members with a linked handle, so such a role a member gave themselves
    would stay, and linked members would lose it at every update. The reason
    names a rank, never a staff role, so members may see it. With
    ``discord_common.pings_only_problem``, the check for every role members
    take themselves.
    """
    roles = await rank_roles(role.guild, user_db, adopt=False)
    for title, chosen in roles.items():
        if not isinstance(chosen, RoleChoiceError) and chosen.id == role.id:
            return f'the bot gives it for {RANK_SPECS[title].label}'
    spec = RANK_SPECS.get(role.name)
    if spec is not None:
        return f'it is named after {spec.label}, so the rank update takes it away'
    return None


def rank_mention(roles: dict[str, discord.Role | RoleChoiceError], title: str) -> str:
    """The rank ``title`` as posts show it: its role's mention, or its title."""
    role = roles.get(title)
    return role.mention if isinstance(role, discord.Role) else title
