"""Top-up history for the user (callback "acc:deps")."""

from aiogram import F, Router
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from app.cards import fmt_amount
from app.i18n import t
from app.models import User
from app.money import fmt_usd
from app.services import deposits

router = Router(name="account")


def _status(lang: str, status: str) -> str:
    key = f"st_{status}"
    label = t(lang, key)
    return status if label == key else label  # t() returns the key itself when there is no translation


@router.callback_query(F.data == "acc:deps")
async def show_deposits(cb: CallbackQuery, session: AsyncSession, user: User, lang: str):
    rows = await deposits.list_for_user(session, user.id)
    if not rows:
        await cb.answer("لا توجد عمليات شحن بعد." if lang == "ar" else "No top-ups yet.", show_alert=True)
        return
    title = "💳 آخر عمليات الشحن:" if lang == "ar" else "💳 Latest top-ups:"
    lines = [title]
    for d in rows:
        amount = fmt_usd(d.credited_cents) if d.credited_cents else fmt_amount(d.amount, d.currency)
        lines.append(f"#{d.id} {amount} — {_status(lang, d.status)}")
    await cb.message.answer("\n".join(lines))
    await cb.answer()
