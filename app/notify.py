import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

from app.config import settings

log = logging.getLogger(__name__)


async def send_card(
    bot: Bot, chat_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None, proof: str | None = None
) -> None:
    """Send an admin card with its receipt. Receipts sent "as a file" can't go through send_photo."""
    if proof:
        for send in (bot.send_photo, bot.send_document):
            try:
                await send(chat_id, proof, caption=text, reply_markup=keyboard)
                return
            except TelegramBadRequest:
                continue
        text += "\n\n⚠️ The receipt file could not be loaded."
    await bot.send_message(chat_id, text, reply_markup=keyboard)


async def notify_admins(
    bot: Bot, text: str, keyboard: InlineKeyboardMarkup | None = None, photo: str | None = None
) -> None:
    for admin_id in settings.admin_ids:
        try:
            await send_card(bot, admin_id, text, keyboard, photo)
        except Exception:  # admin blocked the bot / never started it
            log.warning("Could not notify admin %s", admin_id, exc_info=True)


async def notify_user(bot: Bot, user_id: int, text: str, keyboard: InlineKeyboardMarkup | None = None) -> bool:
    try:
        await bot.send_message(user_id, text, reply_markup=keyboard)
        return True
    except Exception:
        log.info("Could not message user %s (blocked the bot?)", user_id)
        return False
