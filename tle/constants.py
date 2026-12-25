import logging
import os
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Before any setting below is read. Variables already in the environment (e.g.
# set by Docker) win over .env.
load_dotenv()

DATA_DIR = Path('data')
# On the data volume, so that the logs outlive the container.
LOGS_DIR = DATA_DIR / 'logs'

DB_DIR = DATA_DIR / 'db'
MISC_DIR = DATA_DIR / 'misc'
TEMP_DIR = DATA_DIR / 'temp'

USER_DB_FILE_PATH = DB_DIR / 'user.db'
CACHE_DB_FILE_PATH = DB_DIR / 'cache.db'
KCPC_DB_FILE_PATH = DB_DIR / 'kcpc.db'

_SYSTEM_FONT_DIR = Path('/usr/share/fonts/opentype/noto')
NOTO_SANS_CJK_REGULAR_FONT_PATH = _SYSTEM_FONT_DIR / 'NotoSansCJK-Regular.ttc'

CONTEST_WRITERS_JSON_FILE_PATH = MISC_DIR / 'contest_writers.json'

LOG_FILE_PATH = LOGS_DIR / 'tle.log'

# The folders the bot makes at start-up, private to its account.
DATA_DIRS = (DATA_DIR, DB_DIR, MISC_DIR, TEMP_DIR, LOGS_DIR)

ALLOW_DUEL_SELF_REGISTER = False


def _get_role_from_env(name: str, default: str) -> str | int:
    value = os.environ.get(name, default)
    # Try parsing as an int, which is a role id.
    try:
        return int(value)
    except ValueError:
        return value


def _get_role_id_from_env(name: str) -> int | None:
    """The role ID in ``name``, or None if it is unset or blank.

    A value that isn't an ID, such as a role's name, is logged and ignored.
    """
    value = os.environ.get(name, '').strip()
    if not value:
        return None
    # Digits only (int() would also take a sign, underscores or another script's
    # digits), and at most 20, as a Discord ID is a 64-bit number.
    if value.isascii() and value.isdigit() and len(value) <= 20:
        return int(value)
    logger.warning('%s must be a role ID, not %r, so it is ignored', name, value)
    return None


TLE_ADMIN = _get_role_from_env('TLE_ADMIN', 'Admin')
TLE_MODERATOR = _get_role_from_env('TLE_MODERATOR', 'Moderator')
TLE_TRUSTED = _get_role_from_env('TLE_TRUSTED', 'Trusted')
TLE_PURGATORY = _get_role_from_env('TLE_PURGATORY', 'Purgatory')
# By ID only, and with no default: unset, there is no developer role.
TLE_DEVELOPER = _get_role_id_from_env('TLE_DEVELOPER')

_DEFAULT_COLOR = 0xFFAA10
_DEFAULT_STAR = '\N{WHITE MEDIUM STAR}'

# OAuth / Codeforces OpenID Connect
OAUTH_CLIENT_ID = os.environ.get('OAUTH_CLIENT_ID')
OAUTH_CLIENT_SECRET = os.environ.get('OAUTH_CLIENT_SECRET')
OAUTH_REDIRECT_URI = os.environ.get('OAUTH_REDIRECT_URI')
OAUTH_SERVER_PORT = int(os.environ.get('OAUTH_SERVER_PORT', '8080'))
OAUTH_CONFIGURED = bool(OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET and OAUTH_REDIRECT_URI)
