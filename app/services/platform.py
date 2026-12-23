"""Moving approved top-ups from the bot wallet to the player's account on the betting site.

The rule: one dollar lives in ONE place. If we credit the site, we debit the bot wallet
by the same amount (ledger kind TO_SITE, ref_id = deposit id). The debit is written
BEFORE calling the site, so the user can't withdraw that money from the bot while the
call is in flight. If the site clearly refuses, the debit is removed and the money stays in
the bot wallet. If we can't tell (timeout, dropped connection, 5xx), the site may already have
credited the player, so the debit stays and an admin is told to check.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deposit, LedgerEntry, LedgerKind, PlatformAccount
from app.services.agent_api import AgentAPIError
from app.services.wallet import get_balance, lock_user

log = logging.getLogger(__name__)


def _surely_not_credited(exc: Exception) -> bool:
    """True only when the site definitely did not take the deposit."""
    if isinstance(exc, AgentAPIError):
        return exc.code is None or exc.code < 500  # explicit refusal; a 5xx proves nothing
    return isinstance(exc, aiohttp.ClientConnectorError)  # the request never left


async def push_deposit_to_site(session: AsyncSession, deposit: Deposit, api: Any) -> str | None:
    """Returns a short note for the admin card, or None if nothing was pushed."""
    cents = deposit.credited_cents or 0
    if not api.enabled or cents <= 0:
        return None
    acc = await session.scalar(
        select(PlatformAccount)
        .where(PlatformAccount.user_id == deposit.user_id, PlatformAccount.is_active.is_(True))
        .order_by(PlatformAccount.created_at, PlatformAccount.id)
    )
    if not acc or not acc.platform_player_id:
        return None
    player_id = acc.platform_player_id

    # 1) Reserve: debit the bot wallet first.
    await lock_user(session, deposit.user_id)
    already = await session.scalar(
        select(LedgerEntry.id).where(LedgerEntry.kind == LedgerKind.TO_SITE, LedgerEntry.ref_id == deposit.id)
    )
    if already:
        await session.rollback()
        return None
    if await get_balance(session, deposit.user_id) < cents:
        await session.rollback()
        return "kept in bot wallet (balance already used)"
    hold = LedgerEntry(
        user_id=deposit.user_id,
        amount_cents=-cents,
        kind=LedgerKind.TO_SITE,
        ref_id=deposit.id,
        note=f"Top-up #{deposit.id} sent to site account {acc.username}",
    )
    session.add(hold)
    try:
        await session.commit()
    except IntegrityError:  # already pushed (double tap)
        await session.rollback()
        return None

    # 2) Credit the site.
    amount = cents / 100
    try:
        await api.deposit_to_player(
            player_id=player_id,
            amount=amount,
            currency_code="USD",
            currency="USD",
            comment=f"bot top-up #{deposit.id}",
        )
    except Exception as exc:
        log.warning("Site deposit failed for top-up #%s", deposit.id, exc_info=True)
        if not _surely_not_credited(exc):
            return (
                f"⚠️ SITE DID NOT CONFIRM {amount:.2f} USD for {acc.username} (player {player_id}). "
                "Check the site: if it was NOT credited, give it back with ± Adjust balance"
            )
        # Undo the hold — money stays in the bot wallet.
        await session.execute(
            delete(LedgerEntry).where(LedgerEntry.kind == LedgerKind.TO_SITE, LedgerEntry.ref_id == deposit.id)
        )
        await session.commit()
        message = getattr(exc, "message", None) or str(exc)
        return f"site error, kept in bot wallet: {message}"
    return f"sent {amount:.2f} USD to site account {acc.username}"
