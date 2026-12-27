"""discord.py's command decorators, typed so mypy can check them.

mypy rejects every use of ``commands.hybrid_command``, ``hybrid_group`` and
a group's ``command``: their callback type is a union of two ``Concatenate``
forms over type variables it can't solve, so it settles on ``Never``. These
take any command callback and give the same objects, so no decorator line
needs a ``# type: ignore[arg-type]``, which would hide a real error in its
arguments too, and what they give keeps its type, a group's ``command``
included. mypy checks a command's body whatever its decorator.
``commands.group`` itself passes, but the group it gives has the same
``command``; ``prefix_group`` gives one whose ``command`` is typed too.
"""

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, cast

from discord.ext import commands

Callback = Callable[..., Coroutine[Any, Any, Any]]


class TypedHybridGroup(commands.HybridGroup[Any, ..., Any]):
    """A hybrid group as ``group`` gives it: its subcommands' decorators are
    typed too. Never made; the group is discord.py's own."""

    if TYPE_CHECKING:

        def command(  # type: ignore[override]  # typed for any callback
            self, *args: Any, **kwargs: Any
        ) -> Callable[[Callback], commands.HybridCommand[Any, ..., Any]]: ...

        def group(  # type: ignore[override]  # typed for any callback
            self, *args: Any, **kwargs: Any
        ) -> Callable[[Callback], 'TypedHybridGroup']: ...


class TypedGroup(commands.Group[Any, ..., Any]):
    """A prefix-only group as ``prefix_group`` gives it: its subcommands'
    decorator is typed too. Never made; the group is discord.py's own."""

    if TYPE_CHECKING:

        def command(  # type: ignore[override]  # typed for any callback
            self, *args: Any, **kwargs: Any
        ) -> Callable[[Callback], commands.Command[Any, ..., Any]]: ...


def command(
    *args: Any, **kwargs: Any
) -> Callable[[Callback], commands.HybridCommand[Any, ..., Any]]:
    """``commands.hybrid_command``."""
    decorator: Callable[[Callback], commands.HybridCommand[Any, ..., Any]] = cast(
        Any, commands.hybrid_command
    )(*args, **kwargs)
    return decorator


def group(*args: Any, **kwargs: Any) -> Callable[[Callback], TypedHybridGroup]:
    """``commands.hybrid_group``."""
    decorator: Callable[[Callback], TypedHybridGroup] = cast(
        Any, commands.hybrid_group
    )(*args, **kwargs)
    return decorator


def prefix_group(*args: Any, **kwargs: Any) -> Callable[[Callback], TypedGroup]:
    """``commands.group``: a group with no slash command."""
    decorator: Callable[[Callback], TypedGroup] = cast(Any, commands.group)(
        *args, **kwargs
    )
    return decorator
