"""What happens after a top-up or withdrawal is decided. Shared by the Telegram admin panel and the web panel."""

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.i18n import t
from app.middlewares import support_link
from app.models import Deposit, LedgerEntry, LedgerKind, User, Withdrawal
from app.money import fmt_usd
from app.notify import notify_user
from app.services import referrals
from app.services.agent_api import agent_api
from app.services.platform import push_deposit_to_site
from app.services.wallet import get_balance


async def after_deposit_approved(bot: Bot, session: AsyncSession, deposit: Deposit) -> str | None:
    """Move the money to the site account, tell the user, pay the referral. Returns the site note for the admin."""
    note = await push_deposit_to_site(session, deposit, agent_api)
    user = await session.get(User, deposit.user_id)
    balance = await get_balance(session, deposit.user_id)
    moved_to_site = await session.scalar(
        select(LedgerEntry.id).where(LedgerEntry.kind == LedgerKind.TO_SITE, LedgerEntry.ref_id == deposit.id)
    )
    key = "deposit_approved_site" if moved_to_site else "deposit_approved"
    await notify_user(
        bot,
        deposit.user_id,
        t(user.lang, key, id=deposit.id, credited=fmt_usd(deposit.credited_cents), balance=fmt_usd(balance)),
    )
    reward = await referrals.pay_reward(session, deposit)
    if reward:
        inviter_id, cents = reward
        inviter = await session.get(User, inviter_id)
        await notify_user(bot, inviter_id, t(inviter.lang, "referral_reward", amount=fmt_usd(cents)))
    return note


async def after_deposit_rejected(bot: Bot, session: AsyncSession, deposit: Deposit) -> None:
    user = await session.get(User, deposit.user_id)
    await notify_user(bot, deposit.user_id, t(user.lang, "deposit_rejected", id=deposit.id, support=support_link()))


async def after_withdrawal_paid(bot: Bot, session: AsyncSession, wd: Withdrawal) -> None:
    user = await session.get(User, wd.user_id)
    amount = fmt_usd(wd.amount_cents - wd.fee_cents)
    await notify_user(bot, wd.user_id, t(user.lang, "withdraw_approved", id=wd.id, amount=amount))


async def after_withdrawal_rejected(bot: Bot, session: AsyncSession, wd: Withdrawal) -> None:
    user = await session.get(User, wd.user_id)
    await notify_user(bot, wd.user_id, t(user.lang, "withdraw_rejected", id=wd.id, note=""))
