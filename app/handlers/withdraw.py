from html import escape

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cards import withdrawal_card
from app.i18n import both, menu_texts, t
from app.keyboards import cancel_kb, confirm_kb, limits_text, methods_kb
from app.models import PaymentMethod, User
from app.money import fmt_usd, parse_positive_int
from app.notify import notify_admins
from app.services.errors import InsufficientBalance
from app.services.limits import get_limits
from app.services.wallet import get_balance
from app.services.withdrawals import create_withdrawal
from app.states import WithdrawFlow

router = Router(name="withdraw")


async def _show_methods(message: Message, session: AsyncSession, user: User, lang: str) -> None:
    balance = await get_balance(session, user.id)
    rows = await session.scalars(
        select(PaymentMethod)
        .where(PaymentMethod.is_active.is_(True), PaymentMethod.for_withdraw.is_(True))
        .order_by(PaymentMethod.sort)
    )
    methods = list(rows)
    if not methods:  # no fallback to deposit-only methods (e.g. Visa) — you can't pay out to those
        await message.answer(t(lang, "withdraw_empty"))
        return
    await message.answer(
        t(lang, "withdraw_title", balance=fmt_usd(balance), min=fmt_usd((await get_limits(session)).min_withdraw)),
        reply_markup=methods_kb(methods, lang, prefix="wd"),
    )


@router.message(F.text.in_(both("m_withdraw")))
async def open_withdraw(message: Message, session: AsyncSession, user: User, lang: str, state: FSMContext):
    await state.clear()
    await _show_methods(message, session, user, lang)


@router.callback_query(F.data == "wd:open")
async def open_withdraw_button(cb: CallbackQuery, session: AsyncSession, user: User, lang: str, state: FSMContext):
    await state.clear()
    await _show_methods(cb.message, session, user, lang)
    await cb.answer()


@router.callback_query(F.data.in_({"wd:home", "wd:cancel"}))
async def wd_cancel(cb: CallbackQuery, state: FSMContext, lang: str):
    await state.clear()
    await cb.message.edit_text(t(lang, "cancelled"))
    await cb.answer()


@router.callback_query(F.data.startswith("wd:m:"))
async def pick_wd_method(cb: CallbackQuery, session: AsyncSession, lang: str, state: FSMContext):
    raw_id = cb.data.rsplit(":", 1)[1]
    method = await session.get(PaymentMethod, int(raw_id)) if raw_id.isdigit() else None
    # Old buttons can still be tapped after the admin hides a method — re-check here.
    if method is None or not method.is_active or not method.for_withdraw:
        await cb.answer(t(lang, "err_not_available"), show_alert=True)
        return
    await state.set_state(WithdrawFlow.amount)
    await state.update_data(method_code=method.code, method_name=method.name(lang))
    await cb.message.edit_text(
        t(lang, "withdraw_ask_amount"),
        reply_markup=cancel_kb(lang, "wd:cancel"),
    )
    await cb.answer()


@router.message(WithdrawFlow.amount, F.text, ~F.text.in_(menu_texts()))
async def got_wd_amount(message: Message, session: AsyncSession, user: User, lang: str, state: FSMContext):
    amount = parse_positive_int(message.text)
    if amount is None:
        await message.answer(t(lang, "amount_invalid"))
        return
    cents = amount * 100
    limits = await get_limits(session)
    if not limits.withdraw_ok(cents):
        await message.answer(limits_text(lang, limits.min_withdraw, limits.max_withdraw))
        return
    balance = await get_balance(session, user.id)
    if balance < cents:
        await message.answer(t(lang, "withdraw_insufficient"))
        return
    await state.update_data(amount_cents=cents, fee_cents=limits.fee(cents))
    await state.set_state(WithdrawFlow.destination)
    await message.answer(t(lang, "withdraw_ask_dest"), reply_markup=cancel_kb(lang, "wd:cancel"))


@router.message(WithdrawFlow.destination, F.text, ~F.text.in_(menu_texts()))
async def got_wd_dest(message: Message, lang: str, state: FSMContext):
    dest = (message.text or "").strip()
    if len(dest) < 5 or len(dest) > 256:
        await message.answer(t(lang, "dest_invalid"))
        return
    data = await state.update_data(destination=dest)
    await state.set_state(WithdrawFlow.confirm)
    await message.answer(
        t(
            lang,
            "withdraw_confirm",
            amount=fmt_usd(data["amount_cents"]),
            fee=fmt_usd(data["fee_cents"]),
            net=fmt_usd(data["amount_cents"] - data["fee_cents"]),
            method=escape(data["method_name"]),
            dest=escape(dest),
        ),
        reply_markup=confirm_kb(lang, "wd:confirm", "wd:cancel"),
    )


@router.callback_query(WithdrawFlow.confirm, F.data == "wd:confirm")
async def confirm_withdraw(cb: CallbackQuery, session: AsyncSession, user: User, lang: str, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()  # a second tap finds no state, so it can't create a second request
    await cb.answer()
    try:
        wd = await create_withdrawal(
            session,
            user_id=user.id,
            amount_cents=data["amount_cents"],
            method_code=data["method_code"],
            destination=data["destination"],
            fee_cents=data["fee_cents"],  # the fee the user saw and confirmed
        )
    except InsufficientBalance:
        await cb.message.edit_text(t(lang, "withdraw_insufficient"))
        return
    await cb.message.edit_text(t(lang, "withdraw_created", id=wd.id, amount=fmt_usd(wd.amount_cents)))
    text, kb = withdrawal_card(wd, user)
    await notify_admins(bot, text, kb)
