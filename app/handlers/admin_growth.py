"""Admin tools for growth: gift codes, offers text and referral rewards. Admin-only, like admin.py."""

from html import escape
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.handlers.admin import CANCEL_KB, TYPING, _back
from app.models import GiftCode
from app.money import fmt_usd, parse_positive_int, parse_usd_to_cents
from app.services import referrals
from app.services.gifts import CODE_PATTERN, GiftCodeTaken, create_gift, list_gifts
from app.services.settings_store import OFFERS_KEY, get_setting, set_setting
from app.states import AdminFlow

router = Router(name="admin_growth")
router.message.filter(F.from_user.id.in_(settings.admin_ids))
router.callback_query.filter(F.from_user.id.in_(settings.admin_ids))

MAX_OFFERS_CHARS = 3500  # Telegram messages stop at 4096


# ───────────────────────── gift codes ─────────────────────────


@router.callback_query(F.data == "adm:gifts")
async def gifts_list(cb: CallbackQuery, session: AsyncSession, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardBuilder()
    for g in await list_gifts(session):
        mark = "✅" if g.is_active else "⛔️"
        kb.button(text=f"{mark} {g.code} · {fmt_usd(g.amount_cents)} · {g.used_count}/{g.max_uses}", callback_data=f"adm:gift:{g.id}")
    kb.button(text="➕ New gift code", callback_data="adm:gift:new", style="success")
    kb.button(text="🔙 Back", callback_data="adm:home")
    kb.adjust(1)
    await cb.message.edit_text("🎟 <b>Gift codes</b> (latest 20)", reply_markup=kb.as_markup())
    await cb.answer()


async def _gift_view(gift: GiftCode, bot: Bot) -> tuple[str, InlineKeyboardMarkup]:
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=gift_{gift.code}"
    expires = f"{gift.expires_at:%Y-%m-%d %H:%M} UTC" if gift.expires_at else "never"
    text = (
        f"🎟 <b>{escape(gift.code)}</b>\n"
        f"💵 {fmt_usd(gift.amount_cents)} per person\n"
        f"👥 Used: {gift.used_count}/{gift.max_uses}\n"
        f"🏦 Most it can still cost you: {fmt_usd(gift.amount_cents * (gift.max_uses - gift.used_count))}\n"
        f"⏰ Expires: {expires}\n"
        f"Status: {'✅ active' if gift.is_active else '⛔️ off'}\n\n"
        f"One-tap link:\n<code>{link}</code>"
    )
    share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote('🎁 ' + settings.store_name)}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Share", url=share)],
            [
                InlineKeyboardButton(
                    text="⛔️ Turn off" if gift.is_active else "✅ Turn on",
                    callback_data=f"adm:gift:tog:{gift.id}",
                    style="danger" if gift.is_active else "success",
                )
            ],
            _back("adm:gifts"),
        ]
    )
    return text, kb


@router.callback_query(F.data.regexp(r"^adm:gift:(\d+)$"))
async def gift_view(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    gift = await session.get(GiftCode, int(cb.data.rsplit(":", 1)[1]))
    if gift is None:
        await cb.answer("Not found", show_alert=True)
        return
    text, kb = await _gift_view(gift, bot)
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("adm:gift:tog:"))
async def gift_toggle(cb: CallbackQuery, session: AsyncSession, bot: Bot):
    gift = await session.get(GiftCode, int(cb.data.rsplit(":", 1)[1]))
    if gift is None:
        await cb.answer("Not found", show_alert=True)
        return
    gift.is_active = not gift.is_active
    await session.commit()
    text, kb = await _gift_view(gift, bot)
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer("Saved")


GIFT_FORMAT = (
    "Send: <code>CODE AMOUNT USES DAYS</code>\n\n"
    "<code>DOGS5 5 100 7</code> → $5 each, 100 people, 7 days\n"
    "<code>- 2.50 1</code> → random code, $2.50, one person, never expires"
)


@router.callback_query(F.data == "adm:gift:new")
async def gift_new_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFlow.gift_create)
    await cb.message.answer("🎟 <b>New gift code</b>\n" + GIFT_FORMAT, reply_markup=CANCEL_KB)
    await cb.answer()


@router.message(AdminFlow.gift_create, F.text, TYPING)
async def gift_new_save(message: Message, session: AsyncSession, state: FSMContext, bot: Bot):
    parts = message.text.split()
    if len(parts) not in (3, 4):
        await message.answer("⚠️ " + GIFT_FORMAT)
        return
    code = None if parts[0] == "-" else parts[0].upper()
    cents = parse_usd_to_cents(parts[1])
    uses = parse_positive_int(parts[2])
    days = parse_positive_int(parts[3]) if len(parts) == 4 else None
    bad_days = len(parts) == 4 and (days is None or days > 3650)
    if (code and not CODE_PATTERN.fullmatch(code)) or cents is None or uses is None or bad_days:
        await message.answer("⚠️ " + GIFT_FORMAT)
        return
    try:
        gift = await create_gift(
            session, code=code, amount_cents=cents, max_uses=uses, days=days, admin_id=message.from_user.id
        )
    except GiftCodeTaken:
        await message.answer("⚠️ That code already exists. Send another one:", reply_markup=CANCEL_KB)
        return
    await state.clear()
    text, kb = await _gift_view(gift, bot)
    await message.answer("✅ Created.\n\n" + text, reply_markup=kb)


# ───────────────────────── offers ─────────────────────────


@router.callback_query(F.data == "adm:offers")
async def offers_start(cb: CallbackQuery, session: AsyncSession, state: FSMContext):
    current = await get_setting(session, OFFERS_KEY)
    await state.set_state(AdminFlow.offers)
    await cb.message.answer(
        f"🎁 <b>Offers screen now:</b>\n{current or '(empty)'}\n\n"
        "Send the new text (bold, links and emoji are kept), or <code>-</code> to empty it:",
        reply_markup=CANCEL_KB,
    )
    await cb.answer()


@router.message(AdminFlow.offers, F.text, TYPING)
async def offers_save(message: Message, session: AsyncSession, state: FSMContext):
    text = "" if message.text.strip() == "-" else message.html_text
    if len(text) > MAX_OFFERS_CHARS:
        await message.answer("⚠️ Too long. Keep it under about 3,000 characters.")
        return
    await set_setting(session, OFFERS_KEY, text)
    await state.clear()
    await message.answer("✅ Offers saved." if text else "✅ Offers emptied.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back()]))


# ───────────────────────── referral rewards ─────────────────────────


@router.callback_query(F.data == "adm:ref")
async def referral_start(cb: CallbackQuery, session: AsyncSession, state: FSMContext):
    percent, cap = await referrals.get_terms(session)
    now = f"{percent}% of a friend's first top-up, max {fmt_usd(cap)}" if percent else "OFF"
    await state.set_state(AdminFlow.referral_terms)
    await cb.message.answer(
        f"👥 <b>Referral reward:</b> {now}\n\n"
        "Send percent and max USD, e.g. <code>5 10</code> → 5%, never more than $10.\n"
        "Send <code>0</code> to turn it off.",
        reply_markup=CANCEL_KB,
    )
    await cb.answer()


@router.message(AdminFlow.referral_terms, F.text, TYPING)
async def referral_save(message: Message, session: AsyncSession, state: FSMContext):
    parts = message.text.replace("%", "").split()
    if parts == ["0"]:
        percent, cap = 0, 0
    else:
        percent = parse_positive_int(parts[0]) if len(parts) == 2 else None
        cap = parse_usd_to_cents(parts[1]) if len(parts) == 2 else None
        if percent is None or percent > 100 or cap is None:
            await message.answer("Format: <code>5 10</code> (5%, max $10) or <code>0</code>")
            return
    await referrals.set_terms(session, percent, cap)
    await state.clear()
    await message.answer(
        f"✅ Referral reward: {percent}% of the first top-up, max {fmt_usd(cap)}" if percent else "✅ Referral reward is OFF",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back()]),
    )
