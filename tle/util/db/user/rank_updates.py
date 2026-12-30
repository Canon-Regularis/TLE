"""Rank updates: each server's rank-up channel, whether its roles follow
ratings, and the rank update claimed after each contest."""

import time

from tle.util.db.user._base import Repository


class RankUpdateRepo(Repository):
    async def get_rankup_channel(self, guild_id: int) -> int | None:
        query = 'SELECT channel_id FROM rankup WHERE guild_id = ?'
        channel_id = await self.database.fetchone(query, (guild_id,))
        return channel_id[0] if channel_id else None

    async def set_rankup_channel(self, guild_id: int, channel_id: int) -> None:
        query = """
            INSERT INTO rankup (guild_id, channel_id) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET channel_id = excluded.channel_id
        """
        await self.database.execute(query, (guild_id, channel_id))

    async def clear_rankup_channel(self, guild_id: int) -> int:
        query = 'DELETE FROM rankup WHERE guild_id = ?'
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def claim_rank_update(self, guild_id: int, contest_id: int) -> bool:
        """Claim the server's rank update after contest ``contest_id``: true
        if this claim is the first, and the caller is to handle it.
        """
        query = """
            INSERT INTO rank_update (guild_id, contest_id, claimed_at)
            VALUES (?, ?, ?)
            ON CONFLICT (contest_id, guild_id) DO NOTHING
        """
        result = await self.database.execute(query, (guild_id, contest_id, time.time()))
        return result.rowcount == 1

    async def rank_update_claims(self, contest_id: int) -> set[int]:
        """The servers whose rank update after contest ``contest_id`` is
        claimed.
        """
        query = 'SELECT guild_id FROM rank_update WHERE contest_id = ?'
        rows = await self.database.fetchall(query, (contest_id,))
        return {row.guild_id for row in rows}

    async def rank_update_start(self) -> float:
        """When rank updates were first recorded: a catch-up handles no
        contest rated before.
        """
        row = await self.database.fetchone(
            'SELECT started_at FROM rank_update_start WHERE id = 1'
        )
        assert row is not None, 'migration 7 records the start'
        return float(row.started_at)

    async def enable_auto_role_update(self, guild_id: int) -> int:
        # The update keeps the row as it is, and counts it, as REPLACE did.
        query = """
            INSERT INTO auto_role_update (guild_id) VALUES (?)
            ON CONFLICT (guild_id) DO UPDATE SET guild_id = excluded.guild_id
        """
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def disable_auto_role_update(self, guild_id: int) -> int:
        query = 'DELETE FROM auto_role_update WHERE guild_id = ?'
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def has_auto_role_update_enabled(self, guild_id: int) -> bool:
        query = 'SELECT 1 AS x FROM auto_role_update WHERE guild_id = ?'
        return await self.database.fetchone(query, (guild_id,)) is not None
