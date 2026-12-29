"""Trust referrals: who made whom trusted, with ;handle refer, in each
server.
"""

import dataclasses
from typing import Any

from tle.util.db.user._base import Repository

# How far back the limit on ;handle refer counts a member's referrals.
REFERRAL_WINDOW = 24 * 60 * 60


@dataclasses.dataclass(frozen=True)
class ReferralClaim:
    """A referral that ``claim_referral`` recorded, as ``referral_id``; or,
    with ``referral_id`` None, one it refused because the limit is reached,
    and when the referrer may refer again, as ``free_at``.
    """

    referral_id: int | None
    free_at: float | None


@dataclasses.dataclass(frozen=True)
class Referral:
    """``referrer_id`` made ``target_id`` trusted at ``referred_at``."""

    referrer_id: int
    target_id: int
    referred_at: float


def _referral(row: Any) -> Referral:
    return Referral(row.referrer_id, row.target_id, float(row.referred_at))


class ReferralRepo(Repository):
    async def claim_referral(
        self,
        guild_id: int,
        referrer_id: int,
        target_id: int,
        *,
        now: float,
        cap: int | None,
    ) -> ReferralClaim:
        """Record that ``referrer_id`` makes ``target_id`` trusted in server
        ``guild_id`` at ``now``, unless they already made ``cap`` members
        trusted there in the 24 hours before; ``cap`` None is no limit.

        Counting and recording happen in one transaction, which every other
        task waits for, so that two referrals at once can't both take the
        last place.
        """
        since = now - REFERRAL_WINDOW
        count_query = """
            SELECT COUNT(*) AS n, MIN(referred_at) AS oldest FROM (
                SELECT referred_at FROM trust_referral
                WHERE guild_id = ? AND referrer_id = ? AND referred_at > ?
                ORDER BY referred_at DESC LIMIT ?
            )
        """
        insert_query = """
            INSERT INTO trust_referral (guild_id, referrer_id, target_id, referred_at)
            VALUES (?, ?, ?, ?)
        """
        async with self.transaction() as db:
            if cap is not None:
                row = await db.fetchone(
                    count_query, (guild_id, referrer_id, since, cap)
                )
                assert row is not None, 'COUNT always gives a row'
                if row.n >= cap:
                    # A place comes free when the oldest of the last ``cap``
                    # turns 24 hours old.
                    return ReferralClaim(None, float(row.oldest) + REFERRAL_WINDOW)
            result = await db.execute(
                insert_query, (guild_id, referrer_id, target_id, now)
            )
            assert result.lastrowid is not None
            return ReferralClaim(result.lastrowid, None)

    async def drop_referral(self, referral_id: int) -> None:
        """Forget a referral that didn't make its member trusted after all, so
        that it doesn't count toward the limit.
        """
        await self.database.execute(
            'DELETE FROM trust_referral WHERE id = ?', (referral_id,)
        )

    async def referrals_by(self, guild_id: int, member_id: int) -> list[Referral]:
        """The members ``member_id`` made trusted in server ``guild_id``,
        newest first.
        """
        query = """
            SELECT referrer_id, target_id, referred_at FROM trust_referral
            WHERE guild_id = ? AND referrer_id = ?
            ORDER BY referred_at DESC
        """
        rows = await self.database.fetchall(query, (guild_id, member_id))
        return [_referral(row) for row in rows]

    async def referrals_of(self, guild_id: int, member_id: int) -> list[Referral]:
        """Who made ``member_id`` trusted in server ``guild_id``, newest
        first: more than one if they lost the role and were referred again.
        """
        query = """
            SELECT referrer_id, target_id, referred_at FROM trust_referral
            WHERE guild_id = ? AND target_id = ?
            ORDER BY referred_at DESC
        """
        rows = await self.database.fetchall(query, (guild_id, member_id))
        return [_referral(row) for row in rows]
