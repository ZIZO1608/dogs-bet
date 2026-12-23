"""Referral reward: a % of the invited friend's FIRST approved top-up, with a cap. Off until an admin sets it."""

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deposit, LedgerEntry, LedgerKind, Status, User
from app.services.settings_store import get_setting, set_setting

PERCENT_KEY = "referral_percent"
CAP_KEY = "referral_cap_cents"


async def get_terms(session: AsyncSession) -> tuple[int, int]:
    """(percent, cap in cents). Percent 0 = rewards are off."""
    return int(await get_setting(session, PERCENT_KEY) or 0), int(await get_setting(session, CAP_KEY) or 0)


async def set_terms(session: AsyncSession, percent: int, cap_cents: int) -> None:
    await set_setting(session, CAP_KEY, str(cap_cents))
    await set_setting(session, PERCENT_KEY, str(percent))


async def pay_reward(session: AsyncSession, deposit: Deposit) -> tuple[int, int] | None:
    """Credit the inviter for this approved deposit. Returns (inviter id, cents), or None if nothing is due."""
    percent, cap = await get_terms(session)
    friend = await session.get(User, deposit.user_id)
    if percent <= 0 or friend is None or friend.referrer_id is None:
        return None
    inviter = await session.get(User, friend.referrer_id)
    if inviter is None or inviter.is_banned:
        return None
    first_id = await session.scalar(
        select(Deposit.id)
        .where(Deposit.user_id == friend.id, Deposit.status == Status.APPROVED)
        .order_by(Deposit.decided_at, Deposit.id)
        .limit(1)
    )
    cents = min((deposit.credited_cents or 0) * percent // 100, cap)
    if first_id != deposit.id or cents <= 0:
        return None
    inviter_id = inviter.id
    session.add(
        LedgerEntry(
            user_id=inviter_id,
            amount_cents=cents,
            kind=LedgerKind.REFERRAL,
            ref_id=deposit.id,  # unique per deposit: can never be paid twice
            note=f"Referral: first top-up of {friend.id}",
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    return inviter_id, cents


async def earnings(session: AsyncSession, user_id: int) -> int:
    return int(
        await session.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0)).where(
                LedgerEntry.user_id == user_id, LedgerEntry.kind == LedgerKind.REFERRAL
            )
        )
        or 0
    )
