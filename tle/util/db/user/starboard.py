"""The starboards of each server: its emojis, the channel of each, and the
messages reposted there.
"""

from tle.util.db.user._base import Repository


class StarboardRepo(Repository):
    async def get_starboard_entry(
        self, guild_id: int, emoji: str
    ) -> tuple[int, int, int] | None:
        async with self.transaction():  # both reads see the same data
            return await self._get_starboard_entry(guild_id, emoji)

    async def _get_starboard_entry(
        self, guild_id: int, emoji: str
    ) -> tuple[int, int, int] | None:
        cfg = await self.database.fetchone(
            """
            SELECT channel_id
            FROM starboard_config_v1 WHERE guild_id=? AND emoji=?
            """,
            (guild_id, emoji),
        )
        if not cfg:
            return None
        emo = await self.database.fetchone(
            """
            SELECT threshold, color
            FROM starboard_emoji_v1 WHERE guild_id=? AND emoji=?
            """,
            (guild_id, emoji),
        )
        if not emo:
            # A channel was set for an emoji that was never added, or was
            # deleted: nothing to repost with.
            return None
        return (cfg[0], int(emo[0]), int(emo[1]))

    async def add_starboard_emoji(
        self, guild_id: int, emoji: str, threshold: int, color: int
    ) -> int:
        query = """
            INSERT INTO starboard_emoji_v1 (guild_id, emoji, threshold, color)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (guild_id, emoji) DO UPDATE SET
                threshold = excluded.threshold, color = excluded.color
        """
        result = await self.database.execute(query, (guild_id, emoji, threshold, color))
        return result.rowcount

    async def delete_starboard_emoji(self, guild_id: int, emoji: str) -> bool:
        """Delete the emoji and its channel, together; whether there was
        either.
        """
        async with self.transaction() as db:
            removed = await db.execute(
                'DELETE FROM starboard_emoji_v1 WHERE guild_id = ? AND emoji = ?',
                (guild_id, emoji),
            )
            cleared = await db.execute(
                'DELETE FROM starboard_config_v1 WHERE guild_id = ? AND emoji = ?',
                (guild_id, emoji),
            )
            return bool(removed.rowcount or cleared.rowcount)

    async def update_starboard_threshold(
        self, guild_id: int, emoji: str, threshold: int
    ) -> int:
        result = await self.database.execute(
            """
            UPDATE starboard_emoji_v1
            SET threshold=?
            WHERE guild_id=? AND emoji=?
            """,
            (threshold, guild_id, emoji),
        )
        return result.rowcount

    async def update_starboard_color(
        self, guild_id: int, emoji: str, color: int
    ) -> int:
        result = await self.database.execute(
            """
            UPDATE starboard_emoji_v1
            SET color=?
            WHERE guild_id=? AND emoji=?
            """,
            (color, guild_id, emoji),
        )
        return result.rowcount

    async def set_starboard_channel(
        self, guild_id: int, emoji: str, channel_id: int
    ) -> int:
        query = """
            INSERT INTO starboard_config_v1 (guild_id, emoji, channel_id)
            VALUES (?, ?, ?)
            ON CONFLICT (guild_id, emoji) DO UPDATE SET
                channel_id = excluded.channel_id
        """
        result = await self.database.execute(query, (guild_id, emoji, channel_id))
        return result.rowcount

    async def clear_starboard_channel(self, guild_id: int, emoji: str) -> int:
        result = await self.database.execute(
            """
            DELETE FROM starboard_config_v1
            WHERE guild_id = ? AND emoji = ?
            """,
            (guild_id, emoji),
        )
        return result.rowcount

    async def add_starboard_message(
        self,
        original_msg_id: int,
        starboard_msg_id: int,
        guild_id: int,
        emoji: str,
        starboard_channel_id: int | None = None,
    ) -> None:
        await self.database.execute(
            """
            INSERT INTO
                starboard_message_v1
                (original_msg_id, starboard_msg_id, guild_id, emoji,
                 starboard_channel_id)
            VALUES (?,?,?,?,?)
            """,
            (original_msg_id, starboard_msg_id, guild_id, emoji, starboard_channel_id),
        )

    async def get_starboard_reposts(
        self, original_msg_id: int
    ) -> list[tuple[str, int, int | None]]:
        """The reposts of a message: (emoji, repost id, its channel's id, or
        None if it wasn't recorded).
        """
        rows = await self.database.fetchall(
            """
            SELECT emoji, starboard_msg_id, starboard_channel_id
            FROM starboard_message_v1
            WHERE original_msg_id = ?
            """,
            (original_msg_id,),
        )
        return [(emoji, repost, channel) for emoji, repost, channel in rows]

    async def get_starboard_emojis(self, guild_id: int) -> list[str]:
        """The server's starboard emojis: those added, and those with a channel."""
        rows = await self.database.fetchall(
            """
            SELECT emoji FROM starboard_emoji_v1 WHERE guild_id = ?
            UNION
            SELECT emoji FROM starboard_config_v1 WHERE guild_id = ?
            ORDER BY emoji
            """,
            (guild_id, guild_id),
        )
        return [emoji for (emoji,) in rows]

    async def get_starboard_original(
        self, starboard_msg_id: int
    ) -> tuple[int, str] | None:
        """The original message and emoji of a repost; None if it isn't one."""
        row = await self.database.fetchone(
            """
            SELECT original_msg_id, emoji FROM starboard_message_v1
            WHERE starboard_msg_id = ?
            """,
            (starboard_msg_id,),
        )
        return None if row is None else (row[0], row[1])

    async def get_starboard_follow_deletes(self, guild_id: int) -> bool:
        """Whether deleting a message in the server deletes its reposts."""
        row = await self.database.fetchone(
            'SELECT follow_deletes FROM starboard_settings_v1 WHERE guild_id = ?',
            (guild_id,),
        )
        return True if row is None else bool(row[0])

    async def set_starboard_follow_deletes(self, guild_id: int, on: bool) -> None:
        await self.database.execute(
            """
            INSERT INTO starboard_settings_v1 (guild_id, follow_deletes)
            VALUES (?, ?)
            ON CONFLICT (guild_id)
            DO UPDATE SET follow_deletes = excluded.follow_deletes
            """,
            (guild_id, int(on)),
        )

    async def check_exists_starboard_message(
        self, original_msg_id: int, emoji: str
    ) -> bool:
        row = await self.database.fetchone(
            """
            SELECT 1 AS x
            FROM starboard_message_v1
            WHERE original_msg_id = ? AND emoji = ?
            """,
            (original_msg_id, emoji),
        )
        return bool(row)

    async def remove_starboard_message(
        self,
        *,
        original_msg_id: int | None = None,
        emoji: str | None = None,
        starboard_msg_id: int | None = None,
    ) -> int:
        if original_msg_id is not None and emoji is not None:
            result = await self.database.execute(
                """
                DELETE FROM starboard_message_v1
                WHERE original_msg_id = ? AND emoji = ?
                """,
                (original_msg_id, emoji),
            )
            rc = result.rowcount
        elif starboard_msg_id is not None:
            result = await self.database.execute(
                """
                DELETE FROM starboard_message_v1
                WHERE starboard_msg_id = ?
                """,
                (starboard_msg_id,),
            )
            rc = result.rowcount
        else:
            rc = 0
        return rc
