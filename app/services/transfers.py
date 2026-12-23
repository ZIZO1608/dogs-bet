"""User-made transfers between the bot wallet and a site account.

Order matters, because the site has no "undo" and no way to look a transaction up later:
- bot -> site: hold the money in the bot first, then call the site.
- site -> bot: call the site first, credit the bot only after it confirms.
If the site's answer is lost, the transfer stays PENDING and an admin settles it by hand.
"""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import LedgerEntry, LedgerKind, PlatformAccount, SiteTransfer, Status, utcnow
from app.services.agent_api import definitely_failed
from app.services.errors import AlreadyDecided, InsufficientBalance, NotAvailable
from app.services.wallet import get_balance, lock_user

log = logging.getLogger(__name__)

MIN_TRANSFER_CENTS = 100


async def linked_accounts(session: AsyncSession, user_id: int) -> list[PlatformAccount]:
    rows = await session.scalars(
        select(PlatformAccount)
        .where(
            PlatformAccount.user_id == user_id,
            PlatformAccount.is_active.is_(True),
            PlatformAccount.platform_player_id.is_not(None),
            PlatformAccount.platform_player_id != "",
        )
        .order_by(PlatformAccount.id)
    )
    return list(rows)


async def run_transfer(
    session: AsyncSession, api: Any, *, user_id: int, account_id: int, to_bot: bool, amount_cents: int
) -> SiteTransfer:
    """Returns the transfer: COMPLETED, REJECTED (nothing moved) or PENDING (an admin must check)."""
    account = await session.get(PlatformAccount, account_id)
    if account is None or account.user_id != user_id or not account.is_active or not account.platform_player_id:
        raise NotAvailable()
    player_id = account.platform_player_id

    await lock_user(session, user_id)
    if not to_bot:
        balance = await get_balance(session, user_id)
        if balance < amount_cents:
            await session.rollback()
            raise InsufficientBalance(balance, amount_cents)
    transfer = SiteTransfer(user_id=user_id, account_id=account_id, to_bot=to_bot, amount_cents=amount_cents)
    session.add(transfer)
    await session.flush()
    if not to_bot:
        session.add(
            LedgerEntry(user_id=user_id, amount_cents=-amount_cents, kind=LedgerKind.SITE_OUT, ref_id=transfer.id)
        )
    await session.commit()

    call = api.withdraw_from_player if to_bot else api.deposit_to_player
    try:
        await call(player_id=player_id, amount=amount_cents / 100, comment=f"bot transfer #{transfer.id}")
    except Exception as exc:
        log.warning("Site transfer #%s failed", transfer.id, exc_info=True)
        if not definitely_failed(exc):
            return transfer
        return await settle(session, transfer.id, moved=False)
    return await settle(session, transfer.id, moved=True)


async def settle(session: AsyncSession, transfer_id: int, *, moved: bool, admin_id: int | None = None) -> SiteTransfer:
    """Close a PENDING transfer exactly once. `moved`: did the site really move the money?"""
    result = await session.execute(
        update(SiteTransfer)
        .where(SiteTransfer.id == transfer_id, SiteTransfer.status == Status.PENDING)
        .values(status=Status.COMPLETED if moved else Status.REJECTED, decided_by=admin_id, decided_at=utcnow())
    )
    if result.rowcount != 1:
        await session.rollback()
        raise AlreadyDecided()
    transfer = await session.get(SiteTransfer, transfer_id)
    kind = None
    if transfer.to_bot and moved:
        kind = LedgerKind.SITE_IN
    elif not transfer.to_bot and not moved:
        kind = LedgerKind.SITE_OUT_BACK
    if kind:
        session.add(
            LedgerEntry(
                user_id=transfer.user_id,
                amount_cents=transfer.amount_cents,
                kind=kind,
                ref_id=transfer.id,
                created_by=admin_id,
            )
        )
    await session.commit()
    await session.refresh(transfer)
    return transfer


async def list_unconfirmed(session: AsyncSession, limit: int = 20) -> list[SiteTransfer]:
    """Skips the last few minutes: those may still be waiting for the site's answer."""
    rows = await session.scalars(
        select(SiteTransfer)
        .options(selectinload(SiteTransfer.user), selectinload(SiteTransfer.account))
        .where(SiteTransfer.status == Status.PENDING, SiteTransfer.created_at < utcnow() - timedelta(minutes=5))
        .order_by(SiteTransfer.created_at)
        .limit(limit)
    )
    return list(rows)
