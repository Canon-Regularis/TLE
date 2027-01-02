"""Shared fixtures for all tests."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture(autouse=True)
def fresh_refusal_throttle():
    """Clears the error handler's throttle of prefix refusals before each test.

    It lets a member at most one prefix refusal in a server every
    ``REFUSAL_THROTTLE_SECONDS``, on the real clock, so a refusal sent in one
    test would otherwise silence one in the next.
    """
    from tle.util import discord_common

    discord_common.refusal_throttle.clear()


# A body with this many '[' in a row stands for JSON nested too deeply.
DEEP_JSON_RUN = 10_000


@pytest.fixture
def deep_json_overflows(monkeypatch):
    """Makes ``json.loads`` raise RecursionError, as a small stack would,
    for JSON with DEEP_JSON_RUN '[' in a row, and parse all else as usual.

    Before Python 3.14, JSON deeper than the recursion limit always failed.
    From 3.14 Python measures the C stack, so such JSON parses where the
    stack is large, as on GitHub's runners, and fails where it is small.
    """
    import json

    loads = json.loads

    def overflowing(text, *args, **kwargs):
        run = b'[' if isinstance(text, (bytes, bytearray)) else '['
        if run * DEEP_JSON_RUN in text:
            raise RecursionError('maximum recursion depth exceeded')
        return loads(text, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', overflowing)


@pytest.fixture(autouse=True)
def plots_off_the_loop(monkeypatch):
    """Fails a plot saved on the event loop's thread, or drawn through
    pyplot, whose one figure would be every plot's (#70).
    """
    import asyncio

    from matplotlib import pyplot
    from matplotlib.figure import Figure

    savefig = Figure.savefig

    def saved(self, *args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # no loop runs in this thread
            return savefig(self, *args, **kwargs)
        raise AssertionError('A plot was saved on the event loop')

    def through_pyplot(*args, **kwargs):
        raise AssertionError('A plot was drawn through pyplot')

    monkeypatch.setattr(Figure, 'savefig', saved)
    for name in ('savefig', 'figure', 'gcf', 'gca', 'subplots', 'axes'):
        monkeypatch.setattr(pyplot, name, through_pyplot)


@pytest.fixture(autouse=True)
def no_chosen_staff_roles():
    """Forgets, after each test, the staff roles that an access service chose.

    Each ``AccessService`` puts its own lookup in ``discord_common``, so one
    made in a test would otherwise give its servers' roles in the next.
    """
    from tle.util import discord_common

    yield
    discord_common.use_chosen_staff_roles(None)


@pytest.fixture
async def user_db():
    from tle.util.db.user_db_conn import UserDbConn

    db = UserDbConn(':memory:')
    await db.connect()
    yield db
    await db.close()


@pytest.fixture
async def cache_db():
    from tle.util.db.cache_db_conn import CacheDbConn

    db = CacheDbConn(':memory:')
    await db.connect()
    yield db
    await db.close()


@pytest.fixture
def make_user():
    """Factory fixture returning a builder for User namedtuples."""
    from tle.util.codeforces_api import User

    def _make(
        handle='tourist',
        firstName=None,
        lastName=None,
        country=None,
        city=None,
        organization=None,
        contribution=0,
        rating=3000,
        maxRating=3800,
        lastOnlineTimeSeconds=0,
        registrationTimeSeconds=0,
        friendOfCount=0,
        titlePhoto='https://example.com/photo.jpg',
    ):
        return User(
            handle=handle,
            firstName=firstName,
            lastName=lastName,
            country=country,
            city=city,
            organization=organization,
            contribution=contribution,
            rating=rating,
            maxRating=maxRating,
            lastOnlineTimeSeconds=lastOnlineTimeSeconds,
            registrationTimeSeconds=registrationTimeSeconds,
            friendOfCount=friendOfCount,
            titlePhoto=titlePhoto,
        )

    return _make


@pytest.fixture
def make_problem():
    """Factory fixture returning a builder for Problem namedtuples."""
    from tle.util.codeforces_api import Problem

    def _make(
        contestId=1,
        problemsetName=None,
        index='A',
        name='Test Problem',
        type='PROGRAMMING',
        points=None,
        rating=1500,
        tags=None,
    ):
        return Problem(
            contestId=contestId,
            problemsetName=problemsetName,
            index=index,
            name=name,
            type=type,
            points=points,
            rating=rating,
            tags=tags if tags is not None else [],
        )

    return _make


@pytest.fixture
def make_contest():
    """Factory fixture returning a builder for Contest namedtuples."""
    from tle.util.codeforces_api import Contest

    def _make(
        id=1,
        name='Codeforces Round #1',
        startTimeSeconds=1_000_000,
        durationSeconds=7200,
        type='CF',
        phase='FINISHED',
        preparedBy=None,
    ):
        return Contest(
            id=id,
            name=name,
            startTimeSeconds=startTimeSeconds,
            durationSeconds=durationSeconds,
            type=type,
            phase=phase,
            preparedBy=preparedBy,
        )

    return _make


@pytest.fixture
def make_rating_change():
    """Factory fixture returning a builder for RatingChange namedtuples."""
    from tle.util.codeforces_api import RatingChange

    def _make(
        contestId=1,
        contestName='Codeforces Round #1',
        handle='tourist',
        rank=1,
        ratingUpdateTimeSeconds=1_000_000,
        oldRating=3000,
        newRating=3050,
    ):
        return RatingChange(
            contestId=contestId,
            contestName=contestName,
            handle=handle,
            rank=rank,
            ratingUpdateTimeSeconds=ratingUpdateTimeSeconds,
            oldRating=oldRating,
            newRating=newRating,
        )

    return _make


@pytest.fixture
def make_member():
    """Factory fixture returning a builder for Member namedtuples."""
    from tle.util.codeforces_api import Member

    def _make(handle='tourist'):
        return Member(handle=handle)

    return _make


@pytest.fixture
def make_party(make_member):
    """Factory fixture returning a builder for Party namedtuples."""
    from tle.util.codeforces_api import Party

    def _make(
        contestId=1,
        members=None,
        participantType='CONTESTANT',
        teamId=None,
        teamName=None,
        ghost=False,
        room=None,
        startTimeSeconds=None,
    ):
        if members is None:
            members = [make_member()]
        return Party(
            contestId=contestId,
            members=members,
            participantType=participantType,
            teamId=teamId,
            teamName=teamName,
            ghost=ghost,
            room=room,
            startTimeSeconds=startTimeSeconds,
        )

    return _make


@pytest.fixture
def make_submission(make_problem, make_party):
    """Factory fixture returning a builder for Submission namedtuples."""
    from tle.util.codeforces_api import Submission

    def _make(
        id=1,
        contestId=1,
        problem=None,
        author=None,
        programmingLanguage='C++',
        verdict='OK',
        creationTimeSeconds=1_000_000,
        relativeTimeSeconds=0,
    ):
        if problem is None:
            problem = make_problem()
        if author is None:
            author = make_party()
        return Submission(
            id=id,
            contestId=contestId,
            problem=problem,
            author=author,
            programmingLanguage=programmingLanguage,
            verdict=verdict,
            creationTimeSeconds=creationTimeSeconds,
            relativeTimeSeconds=relativeTimeSeconds,
        )

    return _make


@pytest.fixture
def event_system():
    """Returns a fresh EventSystem instance for testing."""
    from tle.util.events import EventSystem

    return EventSystem()


@pytest.fixture
def mock_ctx():
    """Returns a mocked Discord Context object."""
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.author = MagicMock()
    ctx.author.id = 12345
    ctx.message = MagicMock()
    ctx.message.author = ctx.author
    ctx.channel = MagicMock()
    return ctx


@contextmanager
def patch_cf_common(**attrs):
    """Context manager to temporarily patch cf_common module-level attributes.

    Usage:
        with patch_cf_common(event_sys=my_event_sys, user_db=mock_db):
            ...
    """
    import tle.util.codeforces_common as cf_common

    originals = {}
    for attr, value in attrs.items():
        originals[attr] = getattr(cf_common, attr)
        setattr(cf_common, attr, value)
    try:
        yield
    finally:
        for attr, value in originals.items():
            setattr(cf_common, attr, value)
