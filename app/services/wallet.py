from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import LedgerEntry, LedgerKind, User
from app.services.errors import InsufficientBalance


async def get_balance(session: AsyncSession, user_id: int) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0)).where(LedgerEntry.user_id == user_id)
    )
    return int(total or 0)


async def lock_user(session: AsyncSession, user_id: int) -> User | None:
    """Lock the user for the rest of the transaction. Call it BEFORE reading the balance.

    SQLite ignores FOR UPDATE, and a plain SELECT doesn't open a transaction there, so two requests
    could both read the same balance and both spend it. A no-op UPDATE takes the write lock instead.
    """
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(is_banned=User.is_banned)
            .execution_options(synchronize_session=False)
        )
    return await session.scalar(select(User).where(User.id == user_id).with_for_update())


async def admin_adjust(session: AsyncSession, user_id: int, amount_cents: int, admin_id: int, note: str) -> int:
    """Manual credit (+) or debit (-) by an admin. Returns the new balance. Commits."""
    if amount_cents == 0:
        raise ValueError("amount must be non-zero")
    await lock_user(session, user_id)
    balance = await get_balance(session, user_id)
    if balance + amount_cents < 0:
        await session.rollback()
        raise InsufficientBalance(balance, -amount_cents)
    session.add(
        LedgerEntry(
            user_id=user_id,
            amount_cents=amount_cents,
            kind=LedgerKind.ADJUST,
            ref_id=None,
            note=note,
            created_by=admin_id,
        )
    )
    await session.commit()
    return await get_balance(session, user_id)


async def list_entries(session: AsyncSession, user_id: int, limit: int = 10) -> list[LedgerEntry]:
    rows = await session.scalars(
        select(LedgerEntry).where(LedgerEntry.user_id == user_id).order_by(LedgerEntry.id.desc()).limit(limit)
    )
    return list(rows)
