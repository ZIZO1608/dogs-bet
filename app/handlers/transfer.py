"""Bot wallet <-> site account transfers (buttons under the balances screen)."""

from html import escape

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.cards import transfer_card
from app.i18n import menu_texts, t
from app.keyboards import cancel_kb, confirm_kb
from app.models import PlatformAccount, Status, User
from app.money import MAX_AMOUNT, fmt_usd, parse_usd_to_cents
from app.notify import notify_admins
from app.services.agent_api import agent_api
from app.services.errors import InsufficientBalance, StoreError
from app.services.transfers import MIN_TRANSFER_CENTS, linked_accounts, run_transfer
from app.services.wallet import get_balance
from app.states import TransferFlow

router = Router(name="transfer")


async def _site_cents(account: PlatformAccount) -> int | None:
    try:
        return await agent_api.get_player_usd_cents(account.platform_player_id)
    except Exception:
        return None


async def _ask_amount(
    cb: CallbackQuery, session: AsyncSession, lang: str, state: FSMContext, account: PlatformAccount, to_bot: bool
) -> None:
    await state.set_state(TransferFlow.amount)
    await state.update_data(account_id=account.id, account=account.username, to_bot=to_bot)
    cents = await _site_cents(account) if to_bot else await get_balance(session, account.user_id)
    await cb.message.answer(
        t(
            lang,
            "tr_ask_in" if to_bot else "tr_ask_out",
            account=escape(account.username),
            balance="—" if cents is None else fmt_usd(cents),
            min=fmt_usd(MIN_TRANSFER_CENTS),
        ),
        reply_markup=cancel_kb(lang, "tr:cancel"),
    )


@router.callback_query(F.data.in_({"tr:in", "tr:out"}))
async def start_transfer(cb: CallbackQuery, session: AsyncSession, user: User, lang: str, state: FSMContext):
    await state.clear()
    if not agent_api.enabled:
        await cb.answer(t(lang, "tr_off"), show_alert=True)
        return
    accounts = await linked_accounts(session, user.id)
    if not accounts:
        await cb.answer(t(lang, "tr_no_account"), show_alert=True)
        return
    await cb.answer()
    if len(accounts) == 1:
        await _ask_amount(cb, session, lang, state, accounts[0], cb.data == "tr:in")
        return
    rows = [[InlineKeyboardButton(text=f"🎮 {a.username}", callback_data=f"{cb.data}:{a.id}")] for a in accounts[:50]]
    await cb.message.answer(t(lang, "tr_pick"), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.regexp(r"^tr:(in|out):(\d+)$"))
async def pick_account(cb: CallbackQuery, session: AsyncSession, user: User, lang: str, state: FSMContext):
    _, direction, account_id = cb.data.split(":")
    account = next((a for a in await linked_accounts(session, user.id) if a.id == int(account_id)), None)
    if account is None or not agent_api.enabled:
        await cb.answer(t(lang, "err_not_available"), show_alert=True)
        return
    await cb.answer()
    await _ask_amount(cb, session, lang, state, account, direction == "in")


@router.callback_query(F.data == "tr:cancel")
async def cancel_transfer(cb: CallbackQuery, lang: str, state: FSMContext):
    await state.clear()
    await cb.message.edit_text(t(lang, "cancelled"))
    await cb.answer()


@router.message(TransferFlow.amount, F.text, ~F.text.in_(menu_texts()))
async def got_amount(message: Message, session: AsyncSession, user: User, lang: str, state: FSMContext):
    cents = parse_usd_to_cents(message.text)
    if cents is None or not MIN_TRANSFER_CENTS <= cents <= MAX_AMOUNT:
        await message.answer(t(lang, "tr_amount_invalid", min=fmt_usd(MIN_TRANSFER_CENTS)))
        return
    data = await state.get_data()
    if not data["to_bot"]:
        balance = await get_balance(session, user.id)
        if balance < cents:
            await message.answer(t(lang, "err_insufficient", balance=fmt_usd(balance), needed=fmt_usd(cents)))
            return
    await state.update_data(amount_cents=cents)
    await state.set_state(TransferFlow.confirm)
    await message.answer(
        t(
            lang,
            "tr_confirm_in" if data["to_bot"] else "tr_confirm_out",
            amount=fmt_usd(cents),
            account=escape(data["account"]),
        ),
        reply_markup=confirm_kb(lang, "tr:go", "tr:cancel"),
    )


@router.callback_query(TransferFlow.confirm, F.data == "tr:go")
async def confirm_transfer(cb: CallbackQuery, session: AsyncSession, user: User, lang: str, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()  # a second tap finds no state, so it can't transfer twice
    await cb.answer()
    await cb.message.edit_text(t(lang, "tr_working"))
    account = await session.get(PlatformAccount, data["account_id"])
    if data["to_bot"]:
        available = await _site_cents(account)
        if available is not None and available < data["amount_cents"]:
            await cb.message.edit_text(t(lang, "tr_site_low"))
            return
    try:
        transfer = await run_transfer(
            session,
            agent_api,
            user_id=user.id,
            account_id=account.id,
            to_bot=data["to_bot"],
            amount_cents=data["amount_cents"],
        )
    except InsufficientBalance as exc:
        await cb.message.edit_text(
            t(lang, exc.code, balance=fmt_usd(exc.balance_cents), needed=fmt_usd(exc.needed_cents))
        )
        return
    except StoreError as exc:
        await cb.message.edit_text(t(lang, exc.code))
        return

    if transfer.status == Status.COMPLETED:
        balance = await get_balance(session, user.id)
        await cb.message.edit_text(
            t(lang, "tr_done", amount=fmt_usd(transfer.amount_cents), balance=fmt_usd(balance))
        )
    elif transfer.status == Status.REJECTED:
        await cb.message.edit_text(t(lang, "tr_failed"))
    else:
        await cb.message.edit_text(t(lang, "tr_unknown", id=transfer.id))
        text, kb = transfer_card(transfer, user, account)
        await notify_admins(bot, text, kb)
