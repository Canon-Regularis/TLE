"""Tests for tle.util.bot_roles: which role the bot gives for each purpose.

The choice is kept in a real in-memory user database (the ``user_db``
fixture); the server and its roles are stand-ins, with real roles.
"""

import itertools
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tle.util import bot_roles, codeforces_api as cf, db, handle_linking
from tle.util.db.user_db_conn import UserDbConn

GUILD_ID = 1_100_000_000_000_000_001
ROLE_IDS = itertools.count(1_300_000_000_000_000_100)
EXPERT = bot_roles.RANK_SPECS['Expert']
NAMED = 'it is named after rank Expert, so the rank update takes it away'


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


async def test_with_no_database_at_all_the_name_is_enough(guild: MagicMock) -> None:
    # As KCPC runs without TLE's database: nothing is read or kept.
    expert = add_role(guild, 'Expert')

    assert await bot_roles.choose_role(guild, EXPERT, None) is expert
    assert await bot_roles.stored_roles(guild, None) == {}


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


# purpose_problem: whether members must not give themselves a role, because
# the bot gives it for a rank.


async def test_a_role_kept_for_a_rank_is_a_ranks_role(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    blue = add_role(guild, 'Blue')
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', blue.id)

    problem = await bot_roles.purpose_problem(blue, user_db)

    assert problem == 'the bot gives it for rank Expert'


async def test_the_one_role_named_after_a_rank_is_its_role_and_stays_unkept(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    expert = add_role(guild, 'Expert')
    master = add_role(guild, 'Master')

    assert await bot_roles.purpose_problem(expert, user_db) == (
        'the bot gives it for rank Expert'
    )
    assert await bot_roles.purpose_problem(master, user_db) == (
        'the bot gives it for rank Master'
    )
    # Asking chose nothing, as the rank update would.
    assert await user_db.get_bot_roles(GUILD_ID) == {}


async def test_a_name_several_roles_have_makes_each_a_ranks_role(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    # The bot gives neither, but the rank update takes both from linked
    # members.
    expert = add_role(guild, 'Expert')
    twin = add_role(guild, 'Expert')

    assert await bot_roles.purpose_problem(expert, user_db) == NAMED
    assert await bot_roles.purpose_problem(twin, user_db) == NAMED
    assert await user_db.get_bot_roles(GUILD_ID) == {}


async def test_a_role_named_after_a_rank_that_chose_another_is_a_ranks_role(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    expert = add_role(guild, 'Expert')
    blue = add_role(guild, 'Blue')
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', blue.id)

    assert await bot_roles.purpose_problem(expert, user_db) == NAMED
    assert await bot_roles.purpose_problem(blue, user_db) == (
        'the bot gives it for rank Expert'
    )


async def test_a_role_named_after_a_rank_but_kept_for_pings_is_a_ranks_role(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    # Kept for duel pings, so the bot gives it for no rank ('taken'), but the
    # rank update still takes it from linked members by its name.
    expert = add_role(guild, 'Expert')
    await user_db.set_bot_role(GUILD_ID, 'ping:duel', expert.id)

    roles = await bot_roles.rank_roles(guild, user_db, adopt=False)
    taken = roles['Expert']
    assert isinstance(taken, bot_roles.RoleChoiceError)
    assert taken.kind == 'taken'
    assert await bot_roles.purpose_problem(expert, user_db) == NAMED


async def test_a_role_for_pings_is_no_ranks_role(
    guild: MagicMock, user_db: UserDbConn
) -> None:
    add_role(guild, 'Expert')
    pings = add_role(guild, 'Contest pings')
    duelist = add_role(guild, 'Duelist')

    assert await bot_roles.purpose_problem(pings, user_db) is None
    # The duel role is no rank's.
    assert await bot_roles.purpose_problem(duelist, user_db) is None


@pytest.mark.parametrize(
    'make_db', [lambda: None, db.DummyUserDbConn], ids=['none', 'disabled']
)
async def test_without_a_database_the_role_named_after_a_rank_is_its_role(
    guild: MagicMock, make_db: Any
) -> None:
    # The rank update still gives it, by name.
    expert = add_role(guild, 'Expert')

    problem = await bot_roles.purpose_problem(expert, make_db())

    assert problem == 'the bot gives it for rank Expert'


async def stored_for_expert(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    role = add_role(guild, 'Blue')
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', role.id)
    return role


async def the_one_named_expert(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    return add_role(guild, 'Expert')


async def one_of_two_named_expert(
    guild: MagicMock, user_db: UserDbConn
) -> discord.Role:
    add_role(guild, 'Expert')
    return add_role(guild, 'Expert')


async def named_expert_with_another_chosen(
    guild: MagicMock, user_db: UserDbConn
) -> discord.Role:
    await stored_for_expert(guild, user_db)
    return add_role(guild, 'Expert')


async def named_expert_kept_for_duels(
    guild: MagicMock, user_db: UserDbConn
) -> discord.Role:
    role = add_role(guild, 'Expert')
    await user_db.set_bot_role(GUILD_ID, 'ping:duel', role.id)
    return role


async def kept_for_duels(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    role = add_role(guild, 'Duelist')
    await user_db.set_bot_role(GUILD_ID, 'ping:duel', role.id)
    return role


async def just_for_pings(guild: MagicMock, user_db: UserDbConn) -> discord.Role:
    add_role(guild, 'Expert')
    return add_role(guild, 'Contest pings')


@pytest.mark.parametrize(
    'make',
    [
        stored_for_expert,
        the_one_named_expert,
        one_of_two_named_expert,
        named_expert_with_another_chosen,
        named_expert_kept_for_duels,
        kept_for_duels,
        just_for_pings,
    ],
    ids=lambda make: make.__name__,
)
async def test_purpose_problem_flags_exactly_the_roles_the_rank_update_manages(
    guild: MagicMock, user_db: UserDbConn, make: Any
) -> None:
    # A linked member's rank update, to unrated, takes away every rank role
    # it manages: purpose_problem must flag those and no other.
    role = await make(guild, user_db)
    problem = await bot_roles.purpose_problem(role, user_db)
    guild.me = MagicMock(spec=discord.Member)
    guild.me.top_role = discord.Role(
        guild=guild,
        state=MagicMock(),
        data={'id': next(ROLE_IDS), 'name': 'TLE', 'position': 10, 'permissions': '0'},
    )
    member = MagicMock(spec=discord.Member, guild=guild, roles=[role])
    member.remove_roles = AsyncMock()

    await handle_linking.update_member_rank_role(
        member, cf.UNRATED_RANK, reason='test', user_db=user_db
    )

    removed = member.remove_roles.await_args is not None and (
        role in member.remove_roles.await_args.args
    )
    assert removed == (problem is not None)
