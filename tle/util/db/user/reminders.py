"""Contest reminders: where each server's are sent, whom they mention and
how long before a contest."""

from typing import NamedTuple

from tle.util.db.user._base import Repository, row_as


class ReminderSettings(NamedTuple):
    """A server's reminder settings: the channel, the role mentioned, and how
    long before a contest, as JSON. Each can be None in a row kept from
    before migration 11.
    """

    channel_id: int | None
    role_id: int | None
    before: str | None


class ReminderRepo(Repository):
    async def get_reminder_settings(self, guild_id: int) -> ReminderSettings | None:
        query = """
            SELECT channel_id, role_id, before
            FROM reminder
            WHERE guild_id = ?
        """
        row = await self.database.fetchone(query, (guild_id,))
        return None if row is None else row_as(ReminderSettings, row)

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
