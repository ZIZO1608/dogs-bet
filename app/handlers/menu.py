"""Main menu handlers for Dogs Bet (Wolf-style features)."""

import logging
import re
import secrets
import string
from html import escape
from urllib.parse import quote

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.i18n import both, menu_texts, t
from app.keyboards import main_menu, wallet_kb
from app.models import PlatformAccount, User
from app.money import fmt_usd
from app.services.agent_api import AgentAPIError, agent_api
from app.services.gifts import redeem_gift
from app.services.errors import StoreError
from app.services.referrals import earnings, get_terms
from app.services.settings_store import OFFERS_KEY, get_setting, get_syp_rate
from app.services.wallet import get_balance
from app.states import CreateAccountFlow, GiftFlow

log = logging.getLogger(__name__)

router = Router(name="menu")


# ── Create account ──────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_create_account")))
async def create_account_start(message: Message, session: AsyncSession, user: User, lang: str, state: FSMContext):
    # Allow multiple accounts per Telegram user
    await state.set_state(CreateAccountFlow.username)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎲 توليد اسم تلقائي" if lang == "ar" else "🎲 Generate for me", callback_data="create:gen")]
    ])
    await message.answer(t(lang, "create_ask_username"), reply_markup=kb)



async def _create_account(
    message: Message, session: AsyncSession, user: User, lang: str, is_admin: bool, username: str
) -> None:
    """Register the player on the site (when the Agent API is configured), save the account, show the login."""
    alphabet = string.ascii_letters + string.digits
    password = "".join(secrets.choice(alphabet) for _ in range(10))
    platform_player_id = None
    if agent_api.enabled:
        try:
            result = await agent_api.register_player(
                login=username, password=password, email=f"{username}@dogsbet.local"
            )
            platform_player_id = str(result.get("playerId") or "") or None
        except AgentAPIError as exc:
            await message.answer(f"⚠️ {escape(exc.message)}\n\n" + t(lang, "create_failed"))
            return
        except Exception:
            log.exception("Site registration failed for %s", username)
            await message.answer(t(lang, "error_generic"))
            return

    session.add(
        PlatformAccount(user_id=user.id, username=username, password=password, platform_player_id=platform_player_id)
    )
    await session.commit()
    copy_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t(lang, "btn_copy_user"), copy_text=CopyTextButton(text=username)),
                InlineKeyboardButton(text=t(lang, "btn_copy_pass"), copy_text=CopyTextButton(text=password)),
            ]
        ]
    )
    await message.answer(
        t(lang, "create_success", username=escape(username), password=escape(password)), reply_markup=copy_kb
    )
    await message.answer(t(lang, "use_menu"), reply_markup=main_menu(lang, is_admin))


@router.callback_query(F.data == "create:gen")
async def create_generate(
    call: CallbackQuery, session: AsyncSession, user: User, lang: str, is_admin: bool, state: FSMContext
):
    await call.answer()
    await state.clear()
    # User has no first_name column — build the base from username / full name.
    base = (user.username or user.full_name or "dog").lower()
    base = re.sub(r"[^a-z0-9]", "", base)[:8] or "dog"
    username = f"{base}{secrets.token_hex(3)}"[:16]
    while await session.scalar(select(PlatformAccount.id).where(PlatformAccount.username == username)):
        username = f"{base}{secrets.token_hex(3)}"[:16]
    await _create_account(call.message, session, user, lang, is_admin, username)


@router.message(CreateAccountFlow.username, F.text, ~F.text.in_(menu_texts()))
async def create_account_username(
    message: Message, session: AsyncSession, user: User, lang: str, is_admin: bool, state: FSMContext
):
    # Clean and make it easier: allow letters, numbers, underscore, 3-20
    username = re.sub(r"[^A-Za-z0-9_]", "", message.text or "")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", username):
        await message.answer(t(lang, "create_username_invalid"))
        return
    if await session.scalar(select(PlatformAccount.id).where(PlatformAccount.username == username)):
        await message.answer(t(lang, "create_username_taken"))
        return
    await state.clear()
    await _create_account(message, session, user, lang, is_admin, username)


# ── My Accounts ─────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_my_accounts")))
async def my_accounts(message: Message, session: AsyncSession, user: User, lang: str):
    accounts = await session.scalars(
        select(PlatformAccount).where(
            PlatformAccount.user_id == user.id,
            PlatformAccount.is_active == True,  # noqa: E712
        ).order_by(PlatformAccount.created_at.desc())
    )
    acc_list = list(accounts)
    if not acc_list:
        await message.answer(t(lang, "accounts_empty"))
        return
    lines = []
    for a in acc_list:
        lines.append(t(lang, "accounts_item", username=escape(a.username), password=escape(a.password or "—")))
    await message.answer(t(lang, "accounts_list", list="\n".join(lines)))


# ── Balances ────────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_balances")))
async def show_balances(message: Message, session: AsyncSession, user: User, lang: str):
    bot_balance = await get_balance(session, user.id)
    site_balance_txt = "—"
    # The rate the admin set (or the rate API saved) — not the .env default.
    rate = f"1 USD = {await get_syp_rate(session):,.0f} SYP"

    # Try real site balance from Agent API
    acc = await session.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == user.id,
            PlatformAccount.is_active == True,  # noqa: E712
        )
    )
    if acc and acc.platform_player_id and agent_api.enabled:
        try:
            bals = await agent_api.get_player_balance(acc.platform_player_id)
            if bals:
                parts = []
                for b in bals:
                    code = b.get("currencyCode") or b.get("currency") or ""
                    bal = b.get("balance", 0)
                    parts.append(f"{bal} {code}".strip())
                site_balance_txt = " / ".join(parts) if parts else "0"
        except Exception:
            site_balance_txt = "—"

    await message.answer(
        t(
            lang,
            "balances_title",
            bot_balance=fmt_usd(bot_balance),
            site_balance=site_balance_txt,
            rate=rate,
        ),
        reply_markup=wallet_kb(lang),
    )


# ── Gift code ───────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_gift")))
async def gift_start(message: Message, lang: str, state: FSMContext):
    await state.set_state(GiftFlow.code)
    await message.answer(t(lang, "gift_ask"))


@router.message(GiftFlow.code, F.text, ~F.text.in_(menu_texts()))
async def gift_redeem(
    message: Message, session: AsyncSession, user: User, lang: str, is_admin: bool, state: FSMContext
):
    await state.clear()
    try:
        amount = await redeem_gift(session, user.id, message.text or "")
    except StoreError as exc:
        await message.answer(t(lang, exc.code))
        return
    balance = await get_balance(session, user.id)
    await message.answer(
        t(lang, "gift_success", amount=fmt_usd(amount), balance=fmt_usd(balance)),
        reply_markup=main_menu(lang, is_admin),
    )


# ── Referrals ───────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_referrals")))
async def referrals(message: Message, session: AsyncSession, user: User, lang: str, bot):
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{user.id}"
    count = await session.scalar(select(func.count(User.id)).where(User.referrer_id == user.id)) or 0
    percent, cap = await get_terms(session)
    text = t(lang, "referrals_title", link=link, count=count, earnings=fmt_usd(await earnings(session, user.id)))
    if percent:
        text += "\n\n" + t(lang, "referral_terms", percent=percent, cap=fmt_usd(cap))
    share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(t(lang, 'referral_share', store=settings.store_name))}"
    await message.answer(
        text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=t(lang, "btn_share"), url=share, style="primary")],
                [InlineKeyboardButton(text=t(lang, "btn_copy_link"), copy_text=CopyTextButton(text=link))],
            ]
        ),
    )


# ── Offers ──────────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_offers")))
async def offers(message: Message, session: AsyncSession, lang: str):
    text = await get_setting(session, OFFERS_KEY)
    await message.answer(t(lang, "offers_title", offers=text) if text else t(lang, "offers_empty"))


# ── Website ─────────────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_website")))
async def website(message: Message, lang: str):
    if settings.platform_website:
        await message.answer(t(lang, "website_msg", url=settings.platform_website))
    else:
        await message.answer(t(lang, "website_empty"))


# ── Terms & channels ────────────────────────────────────────────────────────

@router.message(F.text.in_(both("m_terms_channels")))
async def terms_channels(message: Message, lang: str):
    terms = t(lang, "terms", store=escape(settings.store_name))
    if settings.required_channels:
        ch_list = "\n".join(f"• @{c.lstrip('@')}" for c in settings.required_channels)
        channels = t(lang, "channels_list", list=ch_list)
    else:
        channels = t(lang, "no_channels")
    await message.answer(t(lang, "terms_channels_msg", terms=terms, channels=channels))
