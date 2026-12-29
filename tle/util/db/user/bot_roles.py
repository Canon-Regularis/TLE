"""The roles each server chose for the bot to give, by purpose."""

from tle.util.db.user._base import Repository


class BotRoleRepo(Repository):
    async def get_bot_roles(self, guild_id: int) -> dict[str, int]:
        """The roles the server ``guild_id`` chose, by ID, by purpose."""
        query = 'SELECT role_key, role_id FROM bot_role WHERE guild_id = ?'
        rows = await self.database.fetchall(query, (guild_id,))
        return {row.role_key: row.role_id for row in rows}

    async def set_bot_role(self, guild_id: int, key: str, role_id: int) -> None:
        query = """
            INSERT INTO bot_role (guild_id, role_key, role_id) VALUES (?, ?, ?)
            ON CONFLICT (guild_id, role_key) DO UPDATE SET role_id = excluded.role_id
        """
        await self.database.execute(query, (guild_id, key, role_id))

    async def adopt_bot_role(self, guild_id: int, key: str, role_id: int) -> int:
        """Choose ``role_id`` for ``key`` unless a role is chosen already; the
        role chosen, so that two first uses at once agree.
        """
        async with self.transaction() as db:
            await db.execute(
                'INSERT INTO bot_role (guild_id, role_key, role_id) VALUES (?, ?, ?)'
                ' ON CONFLICT (guild_id, role_key) DO NOTHING',
                (guild_id, key, role_id),
            )
            row = await db.fetchone(
                'SELECT role_id FROM bot_role WHERE guild_id = ? AND role_key = ?',
                (guild_id, key),
            )
        role: int = row.role_id
        return role

    async def clear_bot_role(self, guild_id: int, key: str) -> int:
        query = 'DELETE FROM bot_role WHERE guild_id = ? AND role_key = ?'
        result = await self.database.execute(query, (guild_id, key))
        return result.rowcount
