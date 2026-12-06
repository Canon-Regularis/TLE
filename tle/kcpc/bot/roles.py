"""Giving a member a role, the one way TLE and KCPC do it: through TLE's
``discord_common.give_role``, which checks the role first.
"""

from tle.util.discord_common import RoleRefused, give_role

__all__ = ['RoleRefused', 'give_role']
