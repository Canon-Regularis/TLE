"""Tests for DuelChallengeView in tle.cogs.duel.

Each button checks who pressed it, then hands the challenge to the cog (its
flows are tested with the cog, in tests/component/test_duel_cog.py). The view's
timeout only disables the buttons: the cog expires the challenge itself.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from tle.cogs.duel import DuelChallengeView, DuelCogError
from tle.util import codeforces_api as cf
from tle.util.db.user_db_conn import Duel
from tle.util.discord_common import embed_alert

PROBLEM = cf.Problem(100, None, 'A', 'Test Problem', 'PROGRAMMING', None, 1500, [])
EXPIRES_AT = 1_000_300.0
# Each button, the command whose access rule it follows, the duelist it is
# for, and what anyone else who presses it is told.
BUTTONS = [
    ('accept_button', 'duel accept', 2002, 'Only the challenged user can accept.'),
    ('decline_button', 'duel decline', 2002, 'Only the challenged user can decline.'),
    ('withdraw_button', 'duel withdraw', 1001, 'Only the challenger can withdraw.'),
]


def _make_view(timeout=300):
    cog = MagicMock()
    cog.accept_challenge = AsyncMock()
    cog.end_challenge = AsyncMock()
    return DuelChallengeView(
        cog,
        42,
        1001,
        2002,
        PROBLEM,
        expires_at=EXPIRES_AT,
        timeout=timeout,
    )


def _make_interaction(user_id):
    interaction = MagicMock()
    interaction.user = MagicMock()
    interaction.user.id = user_id
    interaction.response = AsyncMock()
    interaction.guild = MagicMock()
    interaction.channel = AsyncMock()
    # A bot without an access service, which lets every press through.
    interaction.client = MagicMock(spec=commands.Bot)
    return interaction


def _with_access(interaction, *, allowed):
    """Give the bot of ``interaction`` an access service that allows the press,
    or refuses it, as if it had told the member why.
    """
    access = MagicMock()
    access.component_allowed = AsyncMock(return_value=allowed)
    interaction.client = SimpleNamespace(access=access)
    return access


class TestDuelChallengeViewInit:
    async def test_initialization_stores_state(self):
        view = _make_view()
        assert view.duelid == 42
        assert view.challenger_id == 1001
        assert view.challengee_id == 2002
        assert view.problem == PROBLEM
        assert view.expires_at == EXPIRES_AT
        assert view.message is None

    async def test_has_three_buttons(self):
        view = _make_view()
        assert len(view.children) == 3

    async def test_all_buttons_enabled_on_init(self):
        view = _make_view()
        for item in view.children:
            assert item.disabled is False

    async def test_button_labels(self):
        view = _make_view()
        labels = {item.label for item in view.children}
        assert labels == {'Accept', 'Decline', 'Withdraw'}

    async def test_button_styles(self):
        view = _make_view()
        styles = {item.label: item.style for item in view.children}
        assert styles['Accept'] == discord.ButtonStyle.success
        assert styles['Decline'] == discord.ButtonStyle.danger
        assert styles['Withdraw'] == discord.ButtonStyle.secondary


class TestWhoMayPress:
    @pytest.mark.parametrize(('button', 'command', 'user_id', 'other'), BUTTONS)
    @pytest.mark.parametrize('presser', [9999, 'the other duelist'])
    async def test_anyone_but_its_duelist_is_told_so(
        self, button, command, user_id, other, presser
    ):
        view = _make_view()
        if presser == 'the other duelist':
            presser = 1001 if user_id == 2002 else 2002
        interaction = _make_interaction(user_id=presser)

        await getattr(view, button).callback(interaction)

        interaction.response.send_message.assert_awaited_once_with(
            other, ephemeral=True
        )
        view.cog.accept_challenge.assert_not_awaited()
        view.cog.end_challenge.assert_not_awaited()
        assert not any(item.disabled for item in view.children)


class TestEachButtonDoesWhatItsCommandDoes:
    async def test_accept_starts_the_duel_through_the_cog(self):
        view = _make_view()
        interaction = _make_interaction(user_id=2002)

        await view.accept_button.callback(interaction)

        interaction.response.edit_message.assert_awaited_once_with(view=view)
        assert all(item.disabled for item in view.children)
        view.cog.accept_challenge.assert_awaited_once_with(
            interaction.guild,
            42,
            1001,
            2002,
            PROBLEM,
            EXPIRES_AT,
            interaction.channel.send,
        )

    @pytest.mark.parametrize(
        ('button', 'user_id', 'status'),
        [
            ('decline_button', 2002, Duel.DECLINED),
            ('withdraw_button', 1001, Duel.WITHDRAWN),
        ],
    )
    async def test_decline_and_withdraw_end_it_through_the_cog(
        self, button, user_id, status
    ):
        view = _make_view()
        interaction = _make_interaction(user_id=user_id)

        await getattr(view, button).callback(interaction)

        interaction.response.edit_message.assert_awaited_once_with(view=view)
        assert all(item.disabled for item in view.children)
        view.cog.end_challenge.assert_awaited_once_with(
            interaction.guild, 42, 1001, 2002, status, interaction.channel.send
        )

    @pytest.mark.parametrize(('button', 'command', 'user_id', 'other'), BUTTONS)
    async def test_a_refusal_is_posted_as_its_command_would(
        self, button, command, user_id, other
    ):
        view = _make_view()
        refused = DuelCogError('This duel has already been resolved.')
        view.cog.accept_challenge.side_effect = refused
        view.cog.end_challenge.side_effect = refused
        interaction = _make_interaction(user_id=user_id)

        await getattr(view, button).callback(interaction)

        interaction.channel.send.assert_awaited_once()
        embed = interaction.channel.send.await_args.kwargs['embed']
        assert embed.to_dict() == embed_alert(refused).to_dict()


class TestOnTimeout:
    async def test_only_disables_the_buttons(self):
        view = _make_view()
        message = AsyncMock()
        view.message = message

        await view.on_timeout()

        assert all(item.disabled for item in view.children)
        message.edit.assert_awaited_once_with(view=view)
        # The cog expires the challenge, and says so.
        message.channel.send.assert_not_awaited()
        view.cog.end_challenge.assert_not_awaited()

    async def test_without_a_message(self):
        view = _make_view()

        await view.on_timeout()

        assert all(item.disabled for item in view.children)

    @pytest.mark.parametrize(
        'error',
        [
            discord.NotFound(MagicMock(status=404), 'Not found'),
            discord.HTTPException(MagicMock(status=500), 'Server error'),
        ],
        ids=['deleted', 'Discord failed'],
    )
    async def test_a_message_that_cant_be_edited_is_left(self, error):
        view = _make_view()
        view.message = AsyncMock()
        view.message.edit.side_effect = error

        await view.on_timeout()  # raises nothing


class TestButtonsAskTheAccessRules:
    """Each button first asks the bot's access service whether the member may
    use its command, and does nothing more if not.
    """

    @pytest.mark.parametrize(('button', 'command', 'user_id', 'other'), BUTTONS)
    async def test_a_refused_press_changes_nothing(
        self, button, command, user_id, other
    ):
        view = _make_view()
        # The duelist the button is for, whom nothing else would stop.
        interaction = _make_interaction(user_id=user_id)
        access = _with_access(interaction, allowed=False)

        await getattr(view, button).callback(interaction)

        access.component_allowed.assert_awaited_once_with(interaction, command)
        # The service has answered the press; the button adds nothing.
        interaction.response.send_message.assert_not_awaited()
        interaction.response.edit_message.assert_not_awaited()
        interaction.channel.send.assert_not_awaited()
        view.cog.accept_challenge.assert_not_awaited()
        view.cog.end_challenge.assert_not_awaited()
        assert not any(item.disabled for item in view.children)

    @pytest.mark.parametrize(('button', 'command', 'user_id', 'other'), BUTTONS)
    async def test_an_allowed_press_goes_on_as_before(
        self, button, command, user_id, other
    ):
        view = _make_view()
        interaction = _make_interaction(user_id=9999)  # neither duelist
        access = _with_access(interaction, allowed=True)

        await getattr(view, button).callback(interaction)

        access.component_allowed.assert_awaited_once_with(interaction, command)
        interaction.response.send_message.assert_awaited_once_with(
            other, ephemeral=True
        )

    @pytest.mark.parametrize(('button', 'command', 'user_id', 'other'), BUTTONS)
    async def test_without_an_access_service_every_press_goes_on(
        self, button, command, user_id, other
    ):
        view = _make_view()
        interaction = _make_interaction(user_id=9999)

        await getattr(view, button).callback(interaction)

        interaction.response.send_message.assert_awaited_once_with(
            other, ephemeral=True
        )
