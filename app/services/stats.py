from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deposit, LedgerEntry, Status, User, Withdrawal


@dataclass(frozen=True)
class DayStats:
    new_users: int
    deposits: int
    deposit_cents: int
    withdrawals: int
    withdraw_cents: int  # really paid out, after the fee
    fee_cents: int


async def _scalar(session: AsyncSession, stmt) -> int:
    return int(await session.scalar(stmt) or 0)


async def day_stats(session: AsyncSession, day_start: datetime) -> DayStats:
    """The 24 hours from `day_start` (the owner's local midnight)."""
    start = day_start.astimezone(timezone.utc)
    end = start + timedelta(days=1)

    def decided(model, status):
        return (model.status == status, model.decided_at >= start, model.decided_at < end)

    dep, wd = decided(Deposit, Status.APPROVED), decided(Withdrawal, Status.COMPLETED)
    return DayStats(
        new_users=await _scalar(
            session, select(func.count(User.id)).where(User.created_at >= start, User.created_at < end)
        ),
        deposits=await _scalar(session, select(func.count(Deposit.id)).where(*dep)),
        deposit_cents=await _scalar(session, select(func.sum(Deposit.credited_cents)).where(*dep)),
        withdrawals=await _scalar(session, select(func.count(Withdrawal.id)).where(*wd)),
        withdraw_cents=await _scalar(
            session, select(func.sum(Withdrawal.amount_cents - Withdrawal.fee_cents)).where(*wd)
        ),
        fee_cents=await _scalar(session, select(func.sum(Withdrawal.fee_cents)).where(*wd)),
    )


async def pending_counts(session: AsyncSession) -> tuple[int, int]:
    """(top-ups, withdrawals) waiting for an admin."""
    return (
        await _scalar(session, select(func.count(Deposit.id)).where(Deposit.status == Status.PENDING)),
        await _scalar(session, select(func.count(Withdrawal.id)).where(Withdrawal.status == Status.PENDING)),
    )


async def totals(session: AsyncSession) -> tuple[int, int]:
    """(all users, USD cents held in all bot wallets)."""
    return (
        await _scalar(session, select(func.count(User.id))),
        await _scalar(session, select(func.sum(LedgerEntry.amount_cents))),
    )
