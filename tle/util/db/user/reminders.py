"""Contest reminders: where each server's are sent, whom they mention and
how long before a contest."""

from typing import Any

from tle.util.db.user._base import Repository


class ReminderRepo(Repository):
    async def get_reminder_settings(self, guild_id: int) -> Any:
        query = """
            SELECT channel_id, role_id, before
            FROM reminder
            WHERE guild_id = ?
        """
        return await self.database.fetchone(query, (guild_id,))

    async def set_reminder_settings(
        self, guild_id: int, channel_id: int, role_id: int, before: str
    ) -> None:
        query = """
            INSERT INTO reminder (guild_id, channel_id, role_id, before)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET
                channel_id = excluded.channel_id,
                role_id = excluded.role_id,
                before = excluded.before
        """
        await self.database.execute(query, (guild_id, channel_id, role_id, before))

    async def clear_reminder_settings(self, guild_id: int) -> None:
        query = """
            DELETE FROM reminder WHERE guild_id = ?
        """
        await self.database.execute(query, (guild_id,))
