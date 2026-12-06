"""Every role the bot gives goes through discord_common.give_role, which checks
the role first: no other code in tle/, KCPC's included, calls add_roles or
sets a member's roles.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# The one place that may give a role: the module, and the function.
ALLOWED = {('tle/util/discord_common.py', 'give_role')}


def role_grants(source: str) -> set[str]:
    """The functions in ``source`` that give a member a role: that call, or
    name, ``add_roles``, or edit a member's ``roles=``; '<module>' outside any.
    """
    found: set[str] = set()

    def visit(node: ast.AST, where: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside = child.name
            if isinstance(child, ast.Attribute) and child.attr == 'add_roles':
                found.add(inside)
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == 'edit'
                and any(keyword.arg == 'roles' for keyword in child.keywords)
            ):
                found.add(inside)
            visit(child, inside)

    visit(ast.parse(source), '<module>')
    return found


@pytest.mark.parametrize(
    ('source', 'grants'),
    [
        ('async def f(m, r):\n    await m.add_roles(r)\n', {'f'}),
        ('def f(m):\n    give = m.add_roles\n', {'f'}),
        (
            'class C:\n    async def g(self, m, r):\n'
            '        async def h():\n            await m.add_roles(r)\n',
            {'h'},
        ),
        ('async def f(m, r):\n    await m.edit(roles=[r])\n', {'f'}),
        ('m.add_roles(r)\n', {'<module>'}),
        ('async def f(m, r):\n    await m.remove_roles(r)\n', set()),
        ('async def f(m):\n    await m.edit(nick="x")\n', set()),
    ],
    ids=['call', 'alias', 'nested', 'edit roles', 'module', 'remove', 'edit'],
)
def test_the_scan_finds_each_way_to_give_a_role(source: str, grants: set[str]) -> None:
    assert role_grants(source) == grants


def test_only_give_role_gives_a_role() -> None:
    files = sorted((ROOT / 'tle').rglob('*.py'))
    assert files, 'no source found'

    found = {
        (path.relative_to(ROOT).as_posix(), function)
        for path in files
        for function in role_grants(path.read_text(encoding='utf-8'))
    }

    assert found == ALLOWED
