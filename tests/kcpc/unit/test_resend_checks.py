"""Tests for the resend checks of tle.kcpc.core.publishing: each feature's
answer to whether a post that may not have arrived is sent again.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from tle.kcpc.core.publishing import (
    RESEND,
    ResendChecks,
    ResendDecision,
    Verdict,
    always_resend,
    give_up,
    key_prefix,
    wait,
)
from tle.kcpc.core.settings import FeatureSettings


def record(feature: str, key: str) -> Any:
    """What ResendChecks.check_for reads of a record."""
    return SimpleNamespace(feature=feature, key=key)


@pytest.mark.parametrize(
    ('key', 'prefix'),
    [
        ('remind:1:event:graphs:60m:r0', 'remind'),
        ('results:1:atcoder:abc:400', 'results'),
        ('weekly', 'weekly'),
        ('', ''),
    ],
)
def test_a_keys_prefix_is_what_comes_before_its_first_colon(
    key: str, prefix: str
) -> None:
    assert key_prefix(key) == prefix


async def test_a_check_is_found_by_its_feature_and_its_keys_prefix() -> None:
    checks = ResendChecks()
    checks.register('contests', 'results', always_resend)

    assert checks.check_for(record('contests', 'results:1:atcoder:abc400')) is (
        always_resend
    )
    # Contest reminders share the feature, and results the subject, with
    # another kind of post.
    assert checks.check_for(record('contests', 'remind:1:contest:x:60m:r0')) is None
    assert checks.check_for(record('workshops', 'results:1:atcoder:abc400')) is None


def test_a_second_check_for_the_same_posts_is_refused() -> None:
    checks = ResendChecks()
    checks.register('algo', 'algo', always_resend)

    with pytest.raises(ValueError, match="'algo' posts 'algo'"):
        checks.register('algo', 'algo', always_resend)


def test_unregistering_takes_the_check_away_and_ignores_an_unknown_one() -> None:
    checks = ResendChecks()
    checks.register('algo', 'algo', always_resend)

    checks.unregister('algo', 'algo')
    checks.unregister('algo', 'algo')

    assert checks.check_for(record('algo', 'algo:1:2026-11:r0')) is None


async def test_always_resend_resends() -> None:
    assert await always_resend([], FeatureSettings()) == RESEND


def test_a_post_given_up_needs_a_reason() -> None:
    assert give_up('changed') == ResendDecision(Verdict.GIVE_UP, 'changed')
    assert wait('unknown').verdict is Verdict.WAIT
    with pytest.raises(ValueError):
        ResendDecision(Verdict.GIVE_UP)
