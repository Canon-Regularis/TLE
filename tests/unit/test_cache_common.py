"""Tests for the rated users' effective ratings (tle.util.cache._common)."""

import threading
from collections.abc import AsyncIterator
from typing import Any

import pytest

# codeforces_common first, as the bot imports it: tle.util.cache imports it
# back, and imported first, fails half-loaded.
from tle.util import codeforces_api as cf, codeforces_common  # noqa: F401
from tle.util.cache import _common


def rated_user(handle: str, rating: int | None) -> cf.User:
    return cf.User(
        handle=handle,
        firstName=None,
        lastName=None,
        country=None,
        city=None,
        organization=None,
        contribution=0,
        rating=rating,
        maxRating=None,
        lastOnlineTimeSeconds=0,
        registrationTimeSeconds=0,
        friendOfCount=0,
        titlePhoto='',
    )


@pytest.fixture(autouse=True)
async def uncached() -> AsyncIterator[None]:
    """Forget the ratings cached for half an hour, before and after."""
    await _common.getUsersEffectiveRating.cache.clear()
    yield
    await _common.getUsersEffectiveRating.cache.clear()


async def test_the_effective_ratings_are_built_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = [rated_user('alice', 1900), rated_user('bob', None)]

    async def rated_list(**kwargs: Any) -> list[cf.User]:
        return users

    loop_thread = threading.get_ident()
    built_on_loop: list[bool] = []
    build = _common._effective_ratings

    def built(found: list[cf.User]) -> dict[str, int]:
        built_on_loop.append(threading.get_ident() == loop_thread)
        return build(found)

    monkeypatch.setattr(cf.user, 'ratedList', rated_list)
    monkeypatch.setattr(_common, '_effective_ratings', built)

    ratings = await _common.getUsersEffectiveRating(activeOnly=False)

    assert ratings == {'alice': 1900, 'bob': cf.DEFAULT_RATING}
    assert built_on_loop == [False]
