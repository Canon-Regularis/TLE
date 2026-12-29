"""Each server's access settings: its bot channels, staff channel, staff
roles and limits, as JSON (see ``tle.access``).
"""

from tle.util.db.user._base import Repository


class AccessSettingsRepo(Repository):
    async def get_all_access_settings(self) -> list[tuple[int, str]]:
        """Returns every server's (guild id, settings) row, sorted by guild id.

        A row that set_access_settings could not have written raises ValueError
        instead of being skipped, since skipping it could drop a server's limits.
        Its guild id is an integer (see migration 11); its settings may not be.
        """
        query = 'SELECT guild_id, settings FROM access_settings ORDER BY guild_id'
        rows: list[tuple[int, str]] = []
        for guild_id, settings in await self.database.fetchall(query):
            if not isinstance(settings, str):
                raise ValueError(
                    f'Unreadable access_settings row for guild {guild_id!r}'
                )
            rows.append((guild_id, settings))
        return rows

    async def set_access_settings(self, guild_id: int, settings: str) -> None:
        """Stores a server's access settings, replacing any it had."""
        # Other types could store a row that makes every later read fail.
        if type(guild_id) is not int:
            raise TypeError(f'guild_id must be an int, not {type(guild_id).__name__}')
        if not isinstance(settings, str):
            raise TypeError(f'settings must be a str, not {type(settings).__name__}')
        query = """
            INSERT INTO access_settings (guild_id, settings) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET settings = excluded.settings
        """
        await self.database.execute(query, (guild_id, settings))
