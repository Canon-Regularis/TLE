"""Checks on settings in the deployment and CI files that no test would miss.

Removing one of these settings breaks nothing that a test sees, only the
running bot or what CI checks, so these checks pin them.
"""

import re
import sys
from pathlib import Path
from typing import Any

from packaging.specifiers import SpecifierSet

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest brings tomli on 3.10
    import tomli as tomllib

REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_WORKFLOW = REPO_ROOT / '.github' / 'workflows' / 'test.yaml'


def setting_values(path: Path, key: str) -> list[str]:
    """The values of every ``key: value`` line in the YAML file at ``path``."""
    text = path.read_text(encoding='utf-8')
    pattern = rf'^\s*{re.escape(key)}:\s*["\']?([^"\'#\s]+)["\']?\s*(?:#.*)?$'
    return re.findall(pattern, text, re.MULTILINE)


def pyproject() -> dict[str, Any]:
    with (REPO_ROOT / 'pyproject.toml').open('rb') as file:
        return tomllib.load(file)


def test_docker_stops_the_bot_with_sigint() -> None:
    # Python runs as PID 1 in the container, where the SIGTERM Docker sends by
    # default is ignored until the SIGKILL. SIGINT makes discord.py close the
    # bot, which shuts KCPC down cleanly.
    compose = REPO_ROOT / 'docker-compose.yaml'

    assert setting_values(compose, 'stop_signal') == ['SIGINT']


def test_the_test_job_has_a_time_limit() -> None:
    # Broken async tests tend to hang rather than fail, and GitHub would let a
    # hung job run for 6 hours.
    (minutes,) = setting_values(TEST_WORKFLOW, 'timeout-minutes')
    assert 0 < int(minutes) <= 60


def test_docker_gives_the_bot_more_than_a_minute_to_close() -> None:
    # TLEBot.close takes at most 60 s, if each of its steps runs out of time;
    # Docker kills the bot at the end of the grace period.
    compose = REPO_ROOT / 'docker-compose.yaml'

    assert setting_values(compose, 'stop_grace_period') == ['70s']


def test_the_tests_run_on_every_python_the_project_allows() -> None:
    # requires-python tells pip which Pythons the bot runs on, so CI tests each
    # of them, and requires-python names no Python that CI doesn't test.
    allowed = SpecifierSet(pyproject()['project']['requires-python'])
    text = TEST_WORKFLOW.read_text(encoding='utf-8')
    (matrix,) = re.findall(r'^\s*python-version:\s*\[(.*)\]\s*$', text, re.MULTILINE)
    tested = [version.strip(' "\'') for version in matrix.split(',')]

    assert tested == [f'3.{minor}' for minor in range(30) if f'3.{minor}.0' in allowed]


def test_coverage_has_a_floor() -> None:
    # pytest --cov=tle fails below it, in CI and locally.
    assert pyproject()['tool']['coverage']['report']['fail_under'] > 0


def test_a_failed_coverage_upload_fails_the_job() -> None:
    # A pull request from a fork gets no secrets, and Codecov takes its upload
    # without a token.
    tokens = re.findall(
        r'^\s*token:\s*(.+?)\s*$',
        TEST_WORKFLOW.read_text(encoding='utf-8'),
        re.MULTILINE,
    )

    assert setting_values(TEST_WORKFLOW, 'fail_ci_if_error') == ['true']
    assert tokens == ['${{ secrets.CODECOV_TOKEN }}']
