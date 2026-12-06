"""Tests for tle.util.bot_roles: which role the bot gives for each purpose.

The choice is kept in a real in-memory user database (the ``user_db``
fixture); the server and its roles are stand-ins, with real roles.
"""

import itertools
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tle.util import bot_roles, db
from tle.util.db.user_db_conn import UserDbConn

GUILD_ID = 1_100_000_000_000_000_001
ROLE_IDS = itertools.count(1_300_000_000_000_000_100)
EXPERT = bot_roles.RANK_SPECS['Expert']


def make_role(guild: MagicMock, name: str) -> discord.Role:
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={'id': next(ROLE_IDS), 'name': name, 'position': 1, 'permissions': '0'},
    )


@pytest.fixture
def guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.roles = []
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )
    return guild


def add_role(guild: MagicMock, name: str) -> discord.Role:
    role = make_role(guild, name)
    guild.roles = [*guild.roles, role]
    return role


def test_each_rank_and_ping_role_has_a_key_and_a_choice() -> None:
    assert [spec.which for spec in bot_roles.SPECS] == [
        'newbie',
        'pupil',
        'specialist',
        'expert',
        'candidate-master',
        'master',
        'international-master',
        'grandmaster',
        'international-grandmaster',
        'legendary-grandmaster',
        'duel',
        'vc',
    ]
    assert EXPERT == bot_roles.RoleSpec(
        'rank:expert', 'expert', 'Expert', 'rank Expert'
    )
    assert bot_roles.DUEL.name == 'Duelist'
    assert bot_roles.VC.name == 'Virtual Contestant'


async def test_the_one_role_with_the_name_is_chosen_and_kept(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    expert = add_role(guild, 'Expert')

    assert await bot_roles.choose_role(guild, EXPERT, user_db) is expert

    assert await user_db.get_bot_roles(GUILD_ID) == {'rank:expert': expert.id}
    # Renamed, it is still the one.
    expert.name = 'Experts'
    assert await bot_roles.choose_role(guild, EXPERT, user_db) is expert


async def test_a_name_several_roles_have_chooses_none_and_keeps_nothing(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    add_role(guild, 'Expert')
    add_role(guild, 'Expert')

    with pytest.raises(bot_roles.RoleChoiceError) as refused:
        await bot_roles.choose_role(guild, EXPERT, user_db)

    assert (refused.value.kind, refused.value.count) == ('shared', 2)
    assert str(refused.value) == (
        '2 roles here are named `Expert`, so I give none for rank Expert. Ask an '
        'admin to choose one with `/access role expert`.'
    )
    assert await user_db.get_bot_roles(GUILD_ID) == {}


async def test_no_role_with_the_name_chooses_none(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    with pytest.raises(bot_roles.RoleChoiceError) as refused:
        await bot_roles.choose_role(guild, bot_roles.DUEL, user_db)

    assert refused.value.kind == 'missing'
    assert str(refused.value) == (
        'This server has no role for duel pings: create one named `Duelist`, or '
        'ask an admin to choose one with `/access role duel`.'
    )


async def test_a_role_kept_beats_a_name_several_roles_have(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    first = add_role(guild, 'Expert')
    second = add_role(guild, 'Expert')
    await user_db.set_bot_role(GUILD_ID, EXPERT.key, second.id)

    # The same, however often, and whichever the server lists first.
    for _ in range(2):
        assert await bot_roles.choose_role(guild, EXPERT, user_db) is second
    guild.roles = [second, first]
    assert await bot_roles.choose_role(guild, EXPERT, user_db) is second


async def test_a_role_kept_and_deleted_gives_way_to_the_name(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.set_bot_role(GUILD_ID, EXPERT.key, 999)
    expert = add_role(guild, 'Expert')

    assert await bot_roles.choose_role(guild, EXPERT, user_db) is expert

    assert await user_db.get_bot_roles(GUILD_ID) == {'rank:expert': expert.id}


async def test_a_choice_without_adopting_keeps_nothing(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    expert = add_role(guild, 'Expert')

    assert await bot_roles.choose_role(guild, EXPERT, user_db, adopt=False) is expert

    assert await user_db.get_bot_roles(GUILD_ID) == {}


async def test_two_first_choices_at_once_agree(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    add_role(guild, 'Expert')

    first, second = [
        await bot_roles.choose_role(guild, EXPERT, user_db) for _ in range(2)
    ]

    assert first is second


async def test_without_a_database_the_name_is_enough(guild: MagicMock) -> None:
    expert = add_role(guild, 'Expert')

    chosen = await bot_roles.choose_role(guild, EXPERT, db.DummyUserDbConn())

    assert chosen is expert


async def test_rank_roles_reads_the_choices_once(
    guild: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    expert = add_role(guild, 'Expert')
    reads = AsyncMock(wraps=user_db.get_bot_roles)
    monkeypatch.setattr(user_db, 'get_bot_roles', reads)

    roles = await bot_roles.rank_roles(guild, user_db, adopt=False)

    reads.assert_awaited_once()
    assert roles['Expert'] is expert
    assert isinstance(roles['Newbie'], bot_roles.RoleChoiceError)
    assert bot_roles.rank_mention(roles, 'Expert') == expert.mention
    assert bot_roles.rank_mention(roles, 'Newbie') == 'Newbie'


async def test_a_role_chosen_for_another_purpose_is_not_taken_again(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    # Grandmaster's role, renamed after the next rank, stays Grandmaster's.
    role = add_role(guild, 'Grandmaster')
    grandmaster = bot_roles.RANK_SPECS['Grandmaster']
    await bot_roles.choose_role(guild, grandmaster, user_db)
    role.name = 'Legendary Grandmaster'
    legendary = bot_roles.RANK_SPECS['Legendary Grandmaster']

    with pytest.raises(bot_roles.RoleChoiceError) as refused:
        await bot_roles.choose_role(guild, legendary, user_db)

    assert refused.value.kind == 'taken'
    assert str(refused.value) == (
        'The role named `Legendary Grandmaster` is the role for rank Grandmaster '
        'already, so I give none for rank Legendary Grandmaster. Ask an admin to '
        'choose one with `/access role legendary-grandmaster`.'
    )
    assert await user_db.get_bot_roles(GUILD_ID) == {'rank:grandmaster': role.id}
