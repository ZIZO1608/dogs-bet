"""End-to-end run of the real handlers (current menus) against a fake Telegram API (no network)."""

import itertools
from datetime import datetime, timezone

import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    CopyMessage,
    EditMessageCaption,
    EditMessageReplyMarkup,
    EditMessageText,
    GetChatMember,
    GetMe,
    SendDocument,
    SendMessage,
    SendPhoto,
    SetMyCommands,
    TelegramMethod,
)
from aiogram.types import CallbackQuery, Chat, ChatMemberLeft, ChatMemberMember, Message, MessageId, PhotoSize, Update, User
from sqlalchemy import select

from app.__main__ import build_dispatcher
from app.db import create_tables, make_engine, make_sessionmaker
from app.handlers import account, admin, admin_growth, admin_site, fallback, menu, start, topup, transfer, withdraw
from app.i18n import t
from app.models import GiftCode, PaymentMethod, PlatformAccount
from app.models import User as DbUser
from app.seed import seed_if_empty
from app.services.wallet import get_balance

USER_ID, ADMIN_ID = 111, 999
_ids = itertools.count(1)


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.member = True

    async def close(self):
        pass

    async def stream_content(self, *a, **k):  # pragma: no cover
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        now = datetime.now(timezone.utc)
        if isinstance(method, SendPhoto) and str(method.photo).startswith("DOC"):
            raise TelegramBadRequest(method=method, message="can't use file of type Document as Photo")
        if isinstance(method, (SendMessage, SendPhoto, SendDocument)):
            return Message(
                message_id=next(_ids),
                date=now,
                chat=Chat(id=method.chat_id, type="private"),
                text=getattr(method, "text", None),
                caption=getattr(method, "caption", None),
            )
        if isinstance(method, GetChatMember):
            user = User(id=method.user_id, is_bot=False, first_name="x")
            return ChatMemberMember(user=user) if self.member else ChatMemberLeft(user=user)
        if isinstance(method, GetMe):
            return User(id=42, is_bot=True, first_name="Dogs", username="dogs_test_bot")
        if isinstance(method, CopyMessage):
            return MessageId(message_id=next(_ids))
        if isinstance(method, (EditMessageText, EditMessageCaption, EditMessageReplyMarkup, AnswerCallbackQuery, SetMyCommands)):
            return True
        raise AssertionError(f"unexpected call {type(method).__name__}")

    # helpers
    def sent_to(self, chat_id: int) -> list[TelegramMethod]:
        return [c for c in self.calls if getattr(c, "chat_id", None) == chat_id]

    def last_text(self, chat_id: int) -> str:
        for c in reversed(self.calls):
            if getattr(c, "chat_id", None) == chat_id and isinstance(c, (SendMessage, EditMessageText, SendPhoto)):
                return getattr(c, "text", None) or getattr(c, "caption", "")
        return ""

    def all_text(self, chat_id: int) -> str:
        return "\n".join(getattr(c, "text", None) or getattr(c, "caption", None) or "" for c in self.sent_to(chat_id))

    def buttons(self, chat_id: int) -> list[tuple[str, str]]:
        """(text, callback_data) of the last inline keyboard sent to chat_id."""
        for c in reversed(self.calls):
            if getattr(c, "chat_id", None) != chat_id:
                continue
            markup = getattr(c, "reply_markup", None)
            if markup is not None and hasattr(markup, "inline_keyboard"):
                return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row if b.callback_data]
        return []


def tg_user(uid: int) -> User:
    return User(id=uid, is_bot=False, first_name="Admin" if uid == ADMIN_ID else "Sami", username=f"u{uid}")


def msg(uid: int, text: str | None = None, photo: bool = False) -> Update:
    m = Message(
        message_id=next(_ids),
        date=datetime.now(timezone.utc),
        chat=Chat(id=uid, type="private"),
        from_user=tg_user(uid),
        text=text,
        photo=[PhotoSize(file_id="PHOTO1", file_unique_id="u1", width=10, height=10)] if photo else None,
    )
    return Update(update_id=next(_ids), message=m)


def cb(uid: int, data: str) -> Update:
    m = Message(message_id=next(_ids), date=datetime.now(timezone.utc), chat=Chat(id=uid, type="private"), text="x")
    return Update(
        update_id=next(_ids),
        callback_query=CallbackQuery(id=str(next(_ids)), from_user=tg_user(uid), chat_instance="c", data=data, message=m),
    )


@pytest_asyncio.fixture
async def env(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/bot.db")
    await create_tables(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await seed_if_empty(s)
    fake = FakeTelegram()
    bot = Bot("42:TEST", session=fake)
    # Routers are module singletons; detach them so each test can build a fresh dispatcher.
    for module in (account, admin, admin_growth, admin_site, fallback, menu, start, topup, transfer, withdraw):
        module.router._parent_router = None
    dp = build_dispatcher(sm)

    async def feed(update: Update):
        await dp.feed_update(bot, update)

    yield fake, feed, sm
    await engine.dispose()


def find(buttons, needle: str) -> str:
    for text, data in buttons:
        if needle in text or needle == data:
            return data
    raise AssertionError(f"button {needle!r} not in {buttons}")


def M(key: str) -> str:
    """English main-menu button text."""
    return t("en", key)


async def _onboard(feed, fake, uid=USER_ID):
    await feed(msg(uid, "/start"))
    await feed(cb(uid, "lang:en"))
    await feed(cb(uid, "gate:accept"))
    assert "Bot balance" in fake.last_text(uid)


async def _admin_enable_shamcash(feed, fake):
    await feed(msg(ADMIN_ID, "/admin"))
    await feed(cb(ADMIN_ID, "adm:methods"))
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "ShamCash (USD)")))
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Details EN")))
    await feed(msg(ADMIN_ID, "Send to ShamCash account 0999 000 000 (Dogs Bet)"))
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Show")))


async def _balance(sm, uid=USER_ID):
    async with sm() as s:
        return await get_balance(s, uid)


async def test_onboarding_topup_and_withdraw_flow(env):
    fake, feed, sm = env

    # Onboarding: language → terms → force-join
    await feed(msg(USER_ID, "/start"))
    assert "اختر لغتك" in fake.last_text(USER_ID)
    await feed(cb(USER_ID, "lang:en"))
    assert "Terms of Use" in fake.last_text(USER_ID)
    fake.member = False
    await feed(cb(USER_ID, "gate:accept"))
    assert any(isinstance(c, AnswerCallbackQuery) and c.show_alert for c in fake.calls[-1:])
    await feed(msg(USER_ID, M("m_topup")))  # blocked until the gate is passed
    assert "Terms of Use" in fake.last_text(USER_ID)
    fake.member = True
    await feed(cb(USER_ID, "gate:accept"))
    assert "Bot balance: <b>$0.00</b>" in fake.last_text(USER_ID)

    # Payment methods start hidden
    await feed(msg(USER_ID, M("m_topup")))
    assert "No payment methods" in fake.last_text(USER_ID)
    await _admin_enable_shamcash(feed, fake)

    # Top-up: method → amount → txn → photo
    await feed(msg(USER_ID, M("m_topup")))
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    assert "0999 000 000" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "abc"))
    assert "whole number" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "10"))
    await feed(msg(USER_ID, "TX-7788"))
    await feed(msg(USER_ID, "not a photo"))
    assert "photo" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, photo=True))
    assert "received" in fake.last_text(USER_ID)

    # Admin approves twice → credited once
    approve = find(fake.buttons(ADMIN_ID), "Approve $10.00")
    await feed(cb(ADMIN_ID, approve))
    await feed(cb(ADMIN_ID, approve))
    assert await _balance(sm) == 1000
    assert "approved" in fake.last_text(USER_ID)

    # Same transaction ID again is refused
    await feed(msg(USER_ID, M("m_topup")))
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    await feed(msg(USER_ID, "10"))
    await feed(msg(USER_ID, "tx-7788"))
    await feed(msg(USER_ID, photo=True))
    assert "already used" in fake.last_text(USER_ID)

    # Balances screen uses the admin's rate, not the .env default
    await feed(cb(ADMIN_ID, "adm:rate"))
    await feed(msg(ADMIN_ID, "14500"))
    await feed(msg(USER_ID, M("m_balances")))
    assert "14,500 SYP" in fake.last_text(USER_ID)

    # Withdraw $5 → money held → admin rejects → refunded
    await feed(msg(USER_ID, M("m_withdraw")))
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    await feed(msg(USER_ID, "5"))
    await feed(msg(USER_ID, "0999123456"))
    assert "Is this correct" in fake.last_text(USER_ID)
    assert await _balance(sm) == 1000  # nothing is held before the confirm
    await feed(cb(USER_ID, "wd:confirm"))
    await feed(cb(USER_ID, "wd:confirm"))  # double tap: only one request
    assert "Withdrawal request" in fake.last_text(USER_ID)
    assert await _balance(sm) == 500
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Reject")))
    assert await _balance(sm) == 1000

    # A deposit-only method (Visa) can't be used for a withdrawal, even with a forged button
    async with sm() as s:
        visa = await s.scalar(select(PaymentMethod).where(PaymentMethod.code == "visa"))
    await feed(cb(USER_ID, f"wd:m:{visa.id}"))
    last = fake.calls[-1]
    assert isinstance(last, AnswerCallbackQuery) and last.show_alert

    # Ban
    await feed(cb(ADMIN_ID, "adm:user"))
    await feed(msg(ADMIN_ID, f"{USER_ID}"))
    assert "Balance: <b>$10.00</b>" in fake.last_text(ADMIN_ID)
    await feed(cb(ADMIN_ID, f"adm:u:ban:{USER_ID}"))
    await feed(msg(USER_ID, "/start"))
    assert "banned" in fake.last_text(USER_ID)

    # A normal user can't reach admin callbacks
    before = len(fake.calls)
    await feed(cb(222, "adm:stats"))
    texts = " ".join(str(getattr(c, "text", "")) for c in fake.calls[before:])
    assert "Stats" not in texts


async def test_menu_press_cancels_half_finished_step(env):
    fake, feed, sm = env
    await _onboard(feed, fake)

    # Start "create account", then press another menu button instead of typing a username
    await feed(msg(USER_ID, M("m_create_account")))
    assert "Send a username" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, M("m_balances")))
    assert "Your balances" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "Topup"))  # must NOT become an account called "Topup"
    async with sm() as s:
        assert await s.scalar(select(PlatformAccount.id)) is None

    # A real username works (Agent API not configured → local account)
    await feed(msg(USER_ID, M("m_create_account")))
    await feed(msg(USER_ID, "dog123"))
    assert "Account created" in fake.all_text(USER_ID)
    fake.calls.clear()

    # "Generate for me" no longer crashes
    await feed(msg(USER_ID, M("m_create_account")))
    await feed(cb(USER_ID, "create:gen"))
    assert "Account created" in fake.all_text(USER_ID)
    async with sm() as s:
        assert len(list(await s.scalars(select(PlatformAccount)))) == 2


async def test_gift_code_for_two_users(env):
    fake, feed, sm = env
    await _onboard(feed, fake, USER_ID)
    await _onboard(feed, fake, 222)
    async with sm() as s:
        s.add(GiftCode(code="DOGS5", amount_cents=500, max_uses=10))
        await s.commit()
    for uid in (USER_ID, 222):
        await feed(msg(uid, M("m_gift")))
        await feed(msg(uid, "dogs5"))
        assert "Code activated" in fake.last_text(uid)
        assert await _balance(sm, uid) == 500
    await feed(msg(USER_ID, M("m_gift")))
    await feed(msg(USER_ID, "DOGS5"))
    assert "already used" in fake.last_text(USER_ID)
    assert await _balance(sm) == 500


async def test_referral_links(env):
    fake, feed, sm = env
    await _onboard(feed, fake, USER_ID)
    await feed(msg(333, "/start ref_987654321"))  # unknown referrer: used to crash
    assert "اختر لغتك" in fake.last_text(333)
    await feed(msg(444, f"/start ref_{USER_ID}"))
    await feed(msg(555, "/start ref_abc"))
    async with sm() as s:
        assert (await s.get(DbUser, 333)).referrer_id is None
        assert (await s.get(DbUser, 444)).referrer_id == USER_ID
        assert (await s.get(DbUser, 555)).referrer_id is None


async def test_forged_callback_is_handled(env):
    fake, feed, _ = env
    await _onboard(feed, fake)
    await feed(cb(USER_ID, "wd:m:notanumber"))
    last = fake.calls[-1]
    assert isinstance(last, AnswerCallbackQuery) and last.show_alert
