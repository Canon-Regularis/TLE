"""The rules that keep TLE's code checked by mypy (#71).

mypy checks the cogs and util with every error code on: nothing turns a code
off for them (only ``tle.__main__`` keeps two off), the cogs see the bot's
services with their real types, and each ``# type: ignore`` in ``tle`` names
its code and says why.
"""

import ast
import fnmatch
import io
import re
import sys
import tokenize
import typing
from pathlib import Path

import pytest
from discord.ext import commands

from tle import __main__ as tle_main
from tle.util import hybrid
from tle.util.cache import CacheSystem
from tle.util.db import UserDbConn
from tle.util.events import EventSystem

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest brings tomli on 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'tle'
COGS = sorted((PACKAGE / 'cogs').glob('*.py'))


def _mypy_config() -> dict[str, typing.Any]:
    with open(ROOT / 'pyproject.toml', 'rb') as file:
        return tomllib.load(file)['tool']['mypy']


# The settings that turn error codes off, for all of a module's code or some.
_TURNS_OFF = ('disable_error_code', 'ignore_errors')
# The files that must stay checked, and their modules.
_CHECKED = [
    path
    for package in ('cogs', 'util')
    for path in sorted((PACKAGE / package).rglob('*.py'))
]
_CHECKED_MODULES = [
    '.'.join(path.relative_to(ROOT).with_suffix('').parts).removesuffix('.__init__')
    for path in _CHECKED
]


def _covers_cogs_or_util(pattern: str) -> bool:
    """Whether the override ``pattern`` may apply to a cog or util module.

    ``a.*`` is ``a`` and every module under it; a ``*`` elsewhere is taken to
    match any part, or parts, as mypy's unstructured patterns may: widely, so
    that the rule errs towards refusing.
    """
    if pattern.endswith('.*'):
        base = pattern.removesuffix('.*')
        if any(fnmatch.fnmatchcase(m, base) for m in ('tle', 'tle.cogs', 'tle.util')):
            return True
    return any(fnmatch.fnmatchcase(module, pattern) for module in _CHECKED_MODULES)


def _excluded(config: dict[str, typing.Any]) -> list[str]:
    """The cog and util files that ``config``'s exclude leaves out of mypy."""
    exclude = config.get('exclude', [])
    patterns = [exclude] if isinstance(exclude, str) else exclude
    paths = [path.relative_to(ROOT).as_posix() for path in _CHECKED]
    return [path for path in paths if any(re.search(p, path) for p in patterns)]


def _turned_off(config: dict[str, typing.Any]) -> list[str]:
    """Where ``config``, pyproject's [tool.mypy], turns codes off for the cogs or
    util: for every module, in an override whose pattern may cover them, or by
    leaving their files out.
    """
    found = [f'[tool.mypy] {key}' for key in _TURNS_OFF if config.get(key)]
    for override in config.get('overrides', []):
        modules = override['module']
        modules = [modules] if isinstance(modules, str) else modules
        if any(map(_covers_cogs_or_util, modules)):
            found += [f'{modules} {key}' for key in _TURNS_OFF if override.get(key)]
    found += [f'[tool.mypy] exclude leaves out {path}' for path in _excluded(config)]
    return found


def test_no_module_of_the_cogs_or_util_turns_an_error_code_off() -> None:
    assert _turned_off(_mypy_config()) == []


@pytest.mark.parametrize(
    'toml',
    [
        'disable_error_code = ["union-attr"]',
        'ignore_errors = true',
        '[[overrides]]\nmodule = "tle.*"\ndisable_error_code = ["arg-type"]',
        '[[overrides]]\nmodule = ["tle.access.*", "tle.cogs.handles"]\n'
        'disable_error_code = ["misc"]',
        '[[overrides]]\nmodule = "tle.util.db.*"\nignore_errors = true',
        '[[overrides]]\nmodule = "tle.*.handles"\nignore_errors = true',
        '[[overrides]]\nmodule = "tle.co*"\ndisable_error_code = ["misc"]',
        'exclude = ["tle/cogs/"]',
        'exclude = "starboard\\\\.py$"',
    ],
)
def test_turning_codes_off_for_the_cogs_or_util_is_caught(toml: str) -> None:
    assert _turned_off(tomllib.loads(toml)) != []


@pytest.mark.parametrize(
    'toml',
    [
        '[[overrides]]\nmodule = "tle.__main__"\ndisable_error_code = ["override"]',
        '[[overrides]]\nmodule = "tle.cogs.*"\nignore_errors = false',
        'warn_unused_ignores = true',
        '[[overrides]]\nmodule = "tle.kcpc.*"\ndisable_error_code = ["misc"]',
        # Without .*, an override is for that module alone, not those under it.
        '[[overrides]]\nmodule = "tle"\nignore_errors = true',
        'exclude = ["tle/kcpc/vendor/"]',
    ],
)
def test_settings_that_leave_the_cogs_and_util_checked_pass(toml: str) -> None:
    assert _turned_off(tomllib.loads(toml)) == []


# A comment that turns codes off, or every check, for its file, as an override
# in pyproject.toml does for a package.
# mypy takes its options with - or _.
_FILE_PRAGMA = re.compile(r'#\s*mypy:.*(disable[-_]error[-_]code|ignore[-_]errors)')


def test_no_module_of_tle_turns_an_error_code_off_itself() -> None:
    pragmas = [
        f'{path.relative_to(ROOT)}:{number}: {line.strip()}'
        for path in sorted(PACKAGE.rglob('*.py'))
        for number, line in enumerate(path.read_text('utf-8').splitlines(), 1)
        if _FILE_PRAGMA.match(line.strip())
    ]
    assert pragmas == []


@pytest.mark.parametrize(
    'line',
    [
        '# mypy: disable-error-code="no-any-return"',
        '# mypy: ignore-errors',
        '#mypy: strict, ignore-errors',
        '# mypy: disable_error_code="no-any-return"',
        '# mypy: ignore_errors=True',
    ],
)
def test_a_file_s_own_turning_off_is_caught(line: str) -> None:
    assert _FILE_PRAGMA.match(line)


def test_mypy_wants_every_ignore_to_name_its_code() -> None:
    assert 'ignore-without-code' in _mypy_config()['enable_error_code']


# An ignore, as mypy reads one: a comment that begins with it, not prose about
# one.
_PRAGMA = re.compile(r'#\s*type:\s*ignore')
# A code, then a comment that says why: '# type: ignore[code]  # why'.
_IGNORE = re.compile(r'# type: ignore\[[a-z-]+(, [a-z-]+)*\]  # \S')


def _ignores(path: Path) -> list[tuple[int, str]]:
    """(line, comment) of each ignore in ``path``: the comment alone, so that
    a string before it on the line can't stand in for its code or reason."""
    source = path.read_text(encoding='utf-8')
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return [
        (token.start[0], token.string)
        for token in tokens
        if token.type == tokenize.COMMENT and _PRAGMA.match(token.string)
    ]


def test_every_ignore_in_tle_names_its_code_and_says_why() -> None:
    bare = [
        f'{path.relative_to(ROOT)}:{number}: {line.strip()}'
        for path in sorted(PACKAGE.rglob('*.py'))
        for number, line in _ignores(path)
        if not _IGNORE.match(line)
    ]
    assert bare == []


@pytest.mark.parametrize(
    'line',
    [
        'x = f()  # type: ignore',
        'x = f()  # type: ignore[arg-type]',
        'x = f()  # type: ignore[arg-type] # too close',
        'x = f()  # type: ignore[arg-type]  #',
        # One in a string before it doesn't count for it.
        'x = f("# type: ignore[misc]  # why")  # type: ignore[misc]',
    ],
)
def test_an_ignore_without_a_code_or_a_reason_is_caught(
    line: str, tmp_path: Path
) -> None:
    path = tmp_path / 'module.py'
    path.write_text(line + '\n', encoding='utf-8')

    [(_number, found)] = _ignores(path)

    assert not _IGNORE.match(found)


def test_an_ignore_with_codes_and_a_reason_passes(tmp_path: Path) -> None:
    path = tmp_path / 'module.py'
    path.write_text('x = f()  # type: ignore[arg-type, misc]  # why\n', 'utf-8')

    [(_number, found)] = _ignores(path)

    assert _IGNORE.match(found)


# discord.py's bots, which don't declare TLE's services.
_DISCORD_BOTS = frozenset({'Bot', 'AutoShardedBot'})


def _names(annotation: ast.expr) -> set[str]:
    """Every name in ``annotation``, also inside a quoted one; a ``Literal``'s
    choices are values, not names."""
    if isinstance(annotation, ast.Constant):
        if not isinstance(annotation.value, str):
            return set()
        try:
            annotation = ast.parse(annotation.value, mode='eval').body
        except SyntaxError:
            return set()  # no type, such as a Literal's choice 'all time'
    if isinstance(annotation, ast.Subscript) and 'Literal' in _names(annotation.value):
        return {'Literal'}
    if isinstance(annotation, ast.Name):
        return {annotation.id}
    found = {annotation.attr} if isinstance(annotation, ast.Attribute) else set()
    for child in ast.iter_child_nodes(annotation):
        if isinstance(child, ast.expr):
            found |= _names(child)
    return found


def _discord_bots(source: str) -> list[str]:
    """The annotations in ``source`` that name a discord.py bot."""
    found = []
    for node in ast.walk(ast.parse(source)):
        annotations: list[ast.expr | None] = []
        if isinstance(node, ast.arg):
            annotations.append(node.annotation)
        elif isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            annotations.append(node.returns)
        found += [
            ast.unparse(annotation)
            for annotation in annotations
            if annotation is not None and _names(annotation) & _DISCORD_BOTS
        ]
    return found


@pytest.mark.parametrize('path', COGS, ids=lambda path: path.stem)
def test_no_tle_cog_types_its_bot_as_discord_s_bot(path: Path) -> None:
    assert _discord_bots(path.read_text(encoding='utf-8')) == []


@pytest.mark.parametrize(
    'source',
    [
        'def f(bot: commands.Bot): ...',
        "def f(bot: 'commands.Bot'): ...",
        "def f(bot: 'discord.ext.commands.Bot'): ...",
        'def f(bot: discord.ext.commands.AutoShardedBot): ...',
        'def f(bot: commands.Bot | None = None): ...',
        "def f(bot: Optional['commands.Bot']): ...",
        'bot: commands.Bot[Any]',
        'def f() -> commands.Bot: ...',
        'def f(*, bot: Bot): ...',
    ],
)
def test_a_discord_bot_in_any_form_is_caught(source: str) -> None:
    assert _discord_bots(source) != []


@pytest.mark.parametrize(
    'source',
    [
        "def f(bot: 'TLEBot', ctx: commands.Context['TLEBot']): ...",
        "def f(period: Literal['last month', 'all time']): ...",
        "def f(which: Literal['Bot', 'human']): ...",
        'def f(which: "typing.Literal[\'all time\']"): ...',
    ],
)
def test_tle_s_bot_and_literal_choices_are_not_taken_for_discord_s(
    source: str,
) -> None:
    assert _discord_bots(source) == []


def test_every_tle_cog_takes_tle_s_bot() -> None:
    for path in COGS:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        setups = [
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == 'setup'
        ]
        if path.stem == '__init__':
            continue
        [setup] = setups
        annotation = setup.args.args[0].annotation
        assert annotation is not None, path.name
        assert ast.unparse(annotation) in ('TLEBot', "'TLEBot'"), path.name


def test_the_bot_s_services_have_their_real_types() -> None:
    def returned(name: str) -> object:
        prop = getattr(tle_main.TLEBot, name)
        assert isinstance(prop, property)
        return typing.get_type_hints(prop.fget)['return']

    assert returned('user_db') is UserDbConn
    assert returned('cf_cache') is CacheSystem
    assert returned('event_sys') is EventSystem


def test_the_typed_decorators_make_discord_s_commands() -> None:
    class Cog(commands.Cog):
        @hybrid.group(fallback='show')
        async def top(self, ctx: commands.Context) -> None: ...

        @top.command(name='child')
        async def child(self, ctx: commands.Context) -> None: ...

        @hybrid.command()
        async def alone(self, ctx: commands.Context) -> None: ...

        @hybrid.prefix_group(invoke_without_command=True)
        async def prefixed(self, ctx: commands.Context) -> None: ...

        @prefixed.command(name='under')
        async def under(self, ctx: commands.Context) -> None: ...

    assert isinstance(Cog.top, commands.HybridGroup)
    assert isinstance(Cog.alone, commands.HybridCommand)
    assert isinstance(Cog.child, commands.HybridCommand)
    assert Cog.child.parent is Cog.top
    assert isinstance(Cog.prefixed, commands.Group)
    assert not isinstance(Cog.prefixed, commands.HybridGroup)
    assert Cog.under.parent is Cog.prefixed
    assert Cog.top.fallback == 'show'
