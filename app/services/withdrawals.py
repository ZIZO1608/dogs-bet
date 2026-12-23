"""Withdrawal requests: money is held when the request is created, refunded exactly once if rejected."""

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import LedgerEntry, LedgerKind, Status, Withdrawal, utcnow
from app.services.errors import AlreadyDecided, InsufficientBalance
from app.services.wallet import get_balance, lock_user


async def create_withdrawal(
    session: AsyncSession, *, user_id: int, amount_cents: int, method_code: str, destination: str, fee_cents: int = 0
) -> Withdrawal:
    await lock_user(session, user_id)
    balance = await get_balance(session, user_id)
    if balance < amount_cents:
        await session.rollback()
        raise InsufficientBalance(balance, amount_cents)
    wd = Withdrawal(
        user_id=user_id,
        amount_cents=amount_cents,
        fee_cents=fee_cents,
        method_code=method_code,
        destination=destination,
    )
    session.add(wd)
    await session.flush()
    session.add(
        LedgerEntry(
            user_id=user_id,
            amount_cents=-amount_cents,
            kind=LedgerKind.WITHDRAW,
            ref_id=wd.id,
            note=f"Withdraw to {destination[:40]}",
        )
    )
    await session.commit()
    return wd


async def _decide(session: AsyncSession, wd_id: int, admin_id: int, status: Status) -> Withdrawal:
    """Move PENDING -> status, once. Does not commit."""
    result = await session.execute(
        update(Withdrawal)
        .where(Withdrawal.id == wd_id, Withdrawal.status == Status.PENDING)
        .values(status=status, decided_by=admin_id, decided_at=utcnow())
    )
    if result.rowcount != 1:
        await session.rollback()
        raise AlreadyDecided()
    return await session.get(Withdrawal, wd_id)


async def approve_withdrawal(session: AsyncSession, wd_id: int, admin_id: int) -> Withdrawal:
    wd = await _decide(session, wd_id, admin_id, Status.COMPLETED)
    await session.commit()
    return wd


async def reject_withdrawal(session: AsyncSession, wd_id: int, admin_id: int) -> Withdrawal:
    wd = await _decide(session, wd_id, admin_id, Status.REJECTED)
    session.add(
        LedgerEntry(
            user_id=wd.user_id,
            amount_cents=wd.amount_cents,
            kind=LedgerKind.WITHDRAW_REFUND,  # own kind: order refunds use REFUND with order ids
            ref_id=wd.id,
            note=f"Withdraw #{wd.id} rejected",
            created_by=admin_id,
        )
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AlreadyDecided() from exc
    return wd


async def list_pending(session: AsyncSession, limit: int = 20) -> list[Withdrawal]:
    rows = await session.scalars(
        select(Withdrawal)
        .options(selectinload(Withdrawal.user))
        .where(Withdrawal.status == Status.PENDING)
        .order_by(Withdrawal.created_at)
        .limit(limit)
    )
    return list(rows)
