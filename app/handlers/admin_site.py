"""Admin tools for the betting site link, unconfirmed transfers and backups. Admin-only, like admin.py."""

import asyncio
import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cards import transfer_card
from app.config import settings
from app.handlers.admin import _admin_name, _back, _stamp
from app.i18n import t
from app.models import PlatformAccount, User
from app.money import fmt_usd
from app.notify import notify_user
from app.services import transfers
from app.services.agent_api import CURRENCY, agent_api
from app.services.errors import AlreadyDecided
from app.services.jobs import make_backup
from app.services.wallet import get_balance

log = logging.getLogger(__name__)

router = Router(name="admin_site")
router.message.filter(F.from_user.id.in_(settings.admin_ids))
router.callback_query.filter(F.from_user.id.in_(settings.admin_ids))


@router.callback_query(F.data == "adm:site")
async def site_status(cb: CallbackQuery):
    """Read-only check: signs in and reads the agent wallet. Moves no money."""
    await cb.answer()
    if not agent_api.enabled:
        text = "🔌 Not connected. Set AGENT_API_BASE_URL, AGENT_USERNAME and AGENT_PASSWORD, then redeploy."
    else:
        try:
            wallets = await agent_api.get_agent_wallets()
        except Exception as exc:
            text = f"❌ Site connection failed: {escape(str(exc) or type(exc).__name__)}"
        else:
            usd = next((w for w in wallets if w.get("currencyCode") == CURRENCY), None)
            text = f"✅ Connected as <b>{escape(agent_api.username)}</b>\n"
            if usd:
                text += (
                    f"💵 Available: <b>{escape(str(usd.get('availability')))} {CURRENCY}</b>\n"
                    f"🏦 Balance: {escape(str(usd.get('balance')))} · Credit line: {escape(str(usd.get('creditLine')))}"
                )
            else:
                codes = ", ".join(str(w.get("currencyCode")) for w in wallets) or "none"
                text += f"⚠️ No {CURRENCY} wallet, so transfers will be refused. Wallets: {escape(codes)}"
    await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back()]))


@router.callback_query(F.data.startswith("adm:link:"))
async def link_accounts(cb: CallbackQuery, session: AsyncSession):
    """Find the site playerId for accounts saved without one."""
    user_id = int(cb.data.rsplit(":", 1)[1])
    rows = await session.scalars(select(PlatformAccount).where(PlatformAccount.user_id == user_id))
    missing = [a for a in rows if not a.platform_player_id]
    if not missing or not agent_api.enabled:
        await cb.answer("Nothing to link." if agent_api.enabled else "The site isn't connected.", show_alert=True)
        return
    await cb.answer()
    lines = []
    for account in missing:
        name = escape(account.username)
        try:
            player_id = await agent_api.find_player_id(account.username)
        except Exception as exc:
            lines.append(f"❌ {name}: {escape(str(exc) or type(exc).__name__)}")
            continue
        if not player_id:
            lines.append(f"❔ {name}: not on the site")
        elif await session.scalar(select(PlatformAccount.id).where(PlatformAccount.platform_player_id == player_id)):
            lines.append(f"⛔️ {name}: player {player_id} already belongs to another account")
        else:
            account.platform_player_id = player_id
            await session.commit()
            lines.append(f"✅ {name}: linked to player {player_id}")
    await cb.message.answer("🔗 <b>Site accounts</b>\n" + "\n".join(lines))


@router.callback_query(F.data == "adm:trs")
async def unconfirmed_transfers(cb: CallbackQuery, session: AsyncSession):
    rows = await transfers.list_unconfirmed(session)
    if not rows:
        await cb.answer("No unconfirmed transfers 👌", show_alert=True)
        return
    await cb.answer()
    for tr in rows:
        text, kb = transfer_card(tr, tr.user, tr.account)
        await cb.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^adm:tr:(yes|no):(\d+)$"))
async def settle_transfer(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    _, _, answer, transfer_id = cb.data.split(":")
    moved = answer == "yes"
    try:
        tr = await transfers.settle(session, int(transfer_id), moved=moved, admin_id=cb.from_user.id)
    except AlreadyDecided:
        await cb.answer("Already processed", show_alert=True)
        return
    await cb.answer("Saved")
    await _stamp(cb.message, f"{'✅ Site moved it' if moved else '❌ Site did not move it'} · {_admin_name(cb)}")
    user = await session.get(User, tr.user_id)
    balance = await get_balance(session, tr.user_id)
    key = "tr_settled_yes" if moved else "tr_settled_no"
    await notify_user(
        bot, tr.user_id, t(user.lang, key, id=tr.id, amount=fmt_usd(tr.amount_cents), balance=fmt_usd(balance))
    )


@router.callback_query(F.data == "adm:backup")
async def send_backup(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    await cb.answer()
    path = await asyncio.to_thread(make_backup, session.get_bind().url)
    if path is None:
        await cb.message.answer("Backups here only cover SQLite. Use your Postgres provider's backups.")
        return
    await bot.send_document(
        cb.message.chat.id,
        FSInputFile(path),
        caption="💾 Full database. It holds site passwords and user data: keep it private.",
    )
