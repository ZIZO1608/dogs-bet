"""Admin-facing cards for deposits and orders (English, one format everywhere)."""

from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.models import Currency, Deposit, Order, PaymentMethod, PlatformAccount, SiteTransfer, Status, User, Withdrawal
from app.money import fmt_syp, fmt_usd, to_cents


def who(user: User) -> str:
    name = f"@{escape(user.username)}" if user.username else escape(user.full_name or "—")
    return f"{name} (<code>{user.id}</code>)"


def fmt_amount(amount: int, currency: str) -> str:
    return fmt_syp(amount) if currency == Currency.SYP else fmt_usd(amount * 100)


def deposit_card(deposit: Deposit, user: User, method: PaymentMethod, rate: float) -> tuple[str, InlineKeyboardMarkup | None]:
    estimate = fmt_usd(to_cents(deposit.amount, deposit.currency, rate))
    text = (
        f"💰 <b>Top-up request #{deposit.id}</b>\n"
        f"👤 {who(user)}\n"
        f"💳 {escape(method.name_en)}\n"
        f"💵 Amount: <b>{fmt_amount(deposit.amount, deposit.currency)}</b>"
        + (f" → {estimate} at {rate:,.0f}" if deposit.currency == Currency.SYP else "")
        + f"\n🔢 Txn: <code>{escape(deposit.txn_ref)}</code>\n"
        f"🕒 {deposit.created_at:%Y-%m-%d %H:%M} UTC"
    )
    if deposit.status != Status.PENDING:
        return text, None
    text += "\n\nCheck the transfer in your account before approving."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✅ Approve {estimate}", callback_data=f"adm:dep:ok:{deposit.id}", style="success")],
            [
                InlineKeyboardButton(text="✏️ Other amount", callback_data=f"adm:dep:custom:{deposit.id}"),
                InlineKeyboardButton(text="❌ Reject", callback_data=f"adm:dep:no:{deposit.id}", style="danger"),
            ],
        ]
    )
    return text, kb


def withdrawal_card(wd: Withdrawal, user: User) -> tuple[str, InlineKeyboardMarkup | None]:
    text = (
        f"💸 <b>Withdrawal #{wd.id}</b>\n"
        f"👤 {who(user)}\n"
        f"💵 Send: <b>{fmt_usd(wd.amount_cents - wd.fee_cents)}</b>\n"
        f"🧾 Held from their wallet: {fmt_usd(wd.amount_cents)} (fee {fmt_usd(wd.fee_cents)})\n"
        f"💳 Method: {escape(wd.method_code)}\n"
        f"📥 To: <code>{escape(wd.destination)}</code>\n"
        f"🕒 {wd.created_at:%Y-%m-%d %H:%M} UTC"
    )
    if wd.status != Status.PENDING:
        return text, None
    text += "\n\nSend the money first, then tap Paid."
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Paid", callback_data=f"admin:wd:ok:{wd.id}", style="success"),
                InlineKeyboardButton(text="❌ Reject + refund", callback_data=f"admin:wd:no:{wd.id}", style="danger"),
            ]
        ]
    )
    return text, kb


def transfer_card(tr: SiteTransfer, user: User, account: PlatformAccount) -> tuple[str, InlineKeyboardMarkup]:
    """A transfer the site never confirmed. The admin looks at the site and tells the bot what happened."""
    if tr.to_bot:
        way, look = "site → bot", "was it taken from the player?"
    else:
        way, look = "bot → site", "did the player receive it?"
    text = (
        f"⚠️ <b>Unconfirmed transfer #{tr.id}</b> ({way})\n"
        f"👤 {who(user)}\n"
        f"🎮 {escape(account.username)} · player <code>{escape(account.platform_player_id or '—')}</code>\n"
        f"💵 <b>{fmt_usd(tr.amount_cents)}</b>\n"
        f"🕒 {tr.created_at:%Y-%m-%d %H:%M} UTC\n\n"
        f"Check the site ({look}) for the comment <code>bot transfer #{tr.id}</code>, then answer:"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Yes, it moved", callback_data=f"adm:tr:yes:{tr.id}", style="success"),
                InlineKeyboardButton(text="❌ No, it didn't", callback_data=f"adm:tr:no:{tr.id}", style="danger"),
            ]
        ]
    )
    return text, kb


def order_card(order: Order, user: User) -> tuple[str, InlineKeyboardMarkup | None]:
    text = (
        f"🆕 <b>Order #{order.id}</b>\n"
        f"👤 {who(user)}\n"
        f"🎮 {escape(order.game_name)} — {escape(order.package_title)}\n"
        f"🆔 Player: <code>{escape(order.player_ref)}</code>\n"
        f"💵 {fmt_usd(order.price_cents)} (paid from wallet)\n"
        f"🕒 {order.created_at:%Y-%m-%d %H:%M} UTC"
    )
    if order.status != Status.PENDING:
        return text, None
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Delivered", callback_data=f"adm:ord:done:{order.id}"),
                InlineKeyboardButton(text="❌ Reject + refund", callback_data=f"adm:ord:no:{order.id}"),
            ]
        ]
    )
    return text, kb
