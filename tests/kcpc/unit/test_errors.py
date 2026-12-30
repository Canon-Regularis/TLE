"""Tests for tle.kcpc.core.errors.describe_error: the error text a status keeps,
for KCPC's jobs and TLE's tasks alike."""

import pytest

from tle.kcpc.core.errors import MAX_ERROR_LENGTH, describe_error


@pytest.mark.parametrize(
    ('error', 'text'),
    [
        (ValueError('bad slot'), 'ValueError: bad slot'),
        (KeyError(), 'KeyError'),
        (TimeoutError(), 'TimeoutError'),
        # Not only Exceptions: a stop can fail with any BaseException.
        (KeyboardInterrupt('now'), 'KeyboardInterrupt: now'),
    ],
)
def test_an_error_is_its_type_and_message(error: BaseException, text: str) -> None:
    assert describe_error(error) == text
    assert describe_error(error, limit=MAX_ERROR_LENGTH) == text


def test_with_no_limit_nothing_is_cut() -> None:
    assert describe_error(ValueError('x' * 1000)) == 'ValueError: ' + 'x' * 1000


def test_a_long_error_is_cut_to_the_limit_with_an_ellipsis() -> None:
    text = describe_error(ValueError('x' * 1000), limit=MAX_ERROR_LENGTH)

    assert MAX_ERROR_LENGTH == 500
    assert len(text) == 500
    assert text == 'ValueError: ' + 'x' * 487 + '\N{HORIZONTAL ELLIPSIS}'


def test_a_text_just_at_the_limit_is_kept_whole() -> None:
    message = 'x' * (MAX_ERROR_LENGTH - len('ValueError: '))
    assert describe_error(ValueError(message), limit=MAX_ERROR_LENGTH) == (
        f'ValueError: {message}'
    )
    cut = describe_error(ValueError(message + 'y'), limit=MAX_ERROR_LENGTH)
    assert cut == f'ValueError: {message[:-1]}\N{HORIZONTAL ELLIPSIS}'
