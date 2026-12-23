"""Races, unconfirmed site deposits, and the growth features (gift links, referrals, offers)."""

import asyncio
from datetime import timedelta

import pytest
from aiogram.methods import CopyMessage, SendDocument
from aiogram.types import Document

from app.handlers import admin
from app.i18n import TEXTS
from app.models import GiftCode, LedgerKind, PaymentMethod, User, utcnow
from app.services import deposits, orders, referrals, wallet, withdrawals
from app.services.errors import AlreadyDecided, InsufficientBalance
from app.services.gifts import GiftInvalid, redeem_gift
from app.services.platform import push_deposit_to_site
from tests.test_bot_flows import (  # noqa: F401  (env is a fixture)
    ADMIN_ID, USER_ID, M, _admin_enable_shamcash, _balance, _onboard, cb, env, find, msg,
)
from tests.test_critical_fixes import _approved_deposit, _link_site_account
from tests.test_money_flows import ADMIN, RATE, USER, _deposit, sm  # noqa: F401  (sm is a fixture)


async def _credit(maker, cents, uid=USER):
    async with maker() as s:
        await wallet.admin_adjust(s, uid, cents, ADMIN, "test")


@pytest.mark.parametrize("what", ["withdraw", "order"])
async def test_same_money_cannot_be_spent_twice_at_once(sm, what):
    await _credit(sm, 500)

    async def spend():
        async with sm() as s:
            if what == "withdraw":
                await withdrawals.create_withdrawal(s, user_id=USER, amount_cents=500, method_code="x", destination="12345")
            else:
                await orders.create_order(s, user_id=USER, package_id=2, player_ref="1", lang="en")

    results = await asyncio.gather(*[spend() for _ in range(5)], return_exceptions=True)
    assert [r for r in results if r is None] == [None]
    assert all(isinstance(r, InsufficientBalance) for r in results if r is not None)
    async with sm() as s:
        assert await wallet.get_balance(s, USER) >= 0


async def test_withdrawal_reject_refunds_once(sm):
    await _credit(sm, 500)
    async with sm() as s:
        wd = await withdrawals.create_withdrawal(s, user_id=USER, amount_cents=500, method_code="x", destination="12345")
    async with sm() as s:
        await withdrawals.reject_withdrawal(s, wd.id, ADMIN)
    for decide in (withdrawals.reject_withdrawal, withdrawals.approve_withdrawal):
        async with sm() as s:
            with pytest.raises(AlreadyDecided):
                await decide(s, wd.id, ADMIN)
    async with sm() as s:
        assert await wallet.get_balance(s, USER) == 500


async def test_site_timeout_keeps_money_held_and_warns_admin(sm):
    """The site may have credited the player before the timeout, so we must not also give it back in the bot."""
    await _link_site_account(sm)
    dep = await _approved_deposit(sm, amount=10)

    class TimeoutAPI:
        enabled = True

        async def deposit_to_player(self, **_):
            raise asyncio.TimeoutError

    async with sm() as s:
        assert "DID NOT CONFIRM" in await push_deposit_to_site(s, dep, TimeoutAPI())
        assert await wallet.get_balance(s, USER) == 0


async def test_referral_pays_first_topup_only_with_cap(sm):
    async with sm() as s:
        s.add(User(id=777, full_name="Inviter"))
        await s.flush()
        (await s.get(User, USER)).referrer_id = 777
        await s.commit()

    async def approve(amount, ref):
        dep = await _deposit(sm, amount=amount, ref=ref)
        async with sm() as s:
            return await deposits.approve_deposit(s, dep.id, ADMIN, RATE)

    first = await approve(100, "A")
    async with sm() as s:
        assert await referrals.pay_reward(s, first) is None  # off by default
        await referrals.set_terms(s, 10, 300)
        assert await referrals.pay_reward(s, first) == (777, 300)  # 10% = $10, capped at $3
    async with sm() as s:
        assert await referrals.pay_reward(s, first) is None  # never twice
    second = await approve(100, "B")
    async with sm() as s:
        assert await referrals.pay_reward(s, second) is None
        assert await referrals.earnings(s, 777) == 300


async def test_expired_gift_is_refused(sm):
    async with sm() as s:
        s.add(GiftCode(code="OLD", amount_cents=100, max_uses=5, expires_at=utcnow() - timedelta(days=1)))
        s.add(GiftCode(code="FRESH", amount_cents=100, max_uses=5, expires_at=utcnow() + timedelta(days=1)))
        await s.commit()
    async with sm() as s:
        with pytest.raises(GiftInvalid):
            await redeem_gift(s, USER, "OLD")
    async with sm() as s:
        assert await redeem_gift(s, USER, "FRESH") == 100


async def test_admin_makes_gift_and_new_user_claims_it_by_link(env):
    fake, feed, sm = env
    await feed(cb(ADMIN_ID, "adm:gift:new"))
    await feed(msg(ADMIN_ID, "bad"))
    assert "CODE AMOUNT" in fake.last_text(ADMIN_ID)
    await feed(msg(ADMIN_ID, "dogs5 5 100 7"))
    assert "start=gift_DOGS5" in fake.last_text(ADMIN_ID) and "$500.00" in fake.last_text(ADMIN_ID)

    await feed(msg(USER_ID, "/start gift_DOGS5"))
    await feed(cb(USER_ID, "lang:en"))
    assert await _balance(sm) == 0  # not before the terms are accepted
    await feed(cb(USER_ID, "gate:accept"))
    assert "Code activated" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "/start gift_DOGS5"))
    assert "already used" in fake.last_text(USER_ID)
    assert await _balance(sm) == 500

    await feed(cb(ADMIN_ID, "adm:gifts"))
    assert any("DOGS5 · $5.00 · 1/100" in text for text, _ in fake.buttons(ADMIN_ID))
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "DOGS5")))
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Turn off")))
    await _onboard(feed, fake, 222)
    await feed(msg(222, "/start gift_DOGS5"))
    assert "Invalid" in fake.last_text(222)


async def test_referral_reward_through_the_bot(env):
    fake, feed, sm = env
    await _onboard(feed, fake, 222)
    await feed(cb(ADMIN_ID, "adm:ref"))
    await feed(msg(ADMIN_ID, "10 5"))
    await feed(msg(USER_ID, "/start ref_222"))
    await feed(cb(USER_ID, "lang:en"))
    await feed(cb(USER_ID, "gate:accept"))
    async with sm() as s:
        method = await s.get(PaymentMethod, 1)
        method.is_active = True
        await s.commit()
        dep = await deposits.create_deposit(s, user_id=USER_ID, method_id=1, amount=20, txn_ref="R1", proof_file_id=None)
    await feed(cb(ADMIN_ID, f"adm:dep:ok:{dep.id}"))
    assert "first top-up" in fake.last_text(222)
    assert await _balance(sm, 222) == 200
    await feed(msg(222, M("m_referrals")))
    assert "$2.00" in fake.last_text(222) and "10%" in fake.last_text(222)


async def test_wallet_history_offers_and_admin_screens(env):
    fake, feed, sm = env
    await _onboard(feed, fake)
    await _credit(sm, 700, USER_ID)
    await feed(msg(USER_ID, M("m_balances")))
    await feed(cb(USER_ID, "acc:history"))
    assert "+$7.00 · Admin adjustment" in fake.last_text(USER_ID)

    await feed(msg(USER_ID, M("m_offers")))
    assert "No offers" in fake.last_text(USER_ID)
    await feed(cb(ADMIN_ID, "adm:offers"))
    await feed(msg(ADMIN_ID, "Friday <3 bonus"))
    await feed(msg(USER_ID, M("m_offers")))
    assert "Friday &lt;3 bonus" in fake.last_text(USER_ID)

    # A withdrawal whose notification was missed can still be found from the panel
    async with sm() as s:
        await withdrawals.create_withdrawal(s, user_id=USER_ID, amount_cents=500, method_code="x", destination="W-12345")
    await feed(cb(ADMIN_ID, "adm:wds"))
    assert "W-12345" in fake.last_text(ADMIN_ID)
    await feed(cb(ADMIN_ID, "adm:stats"))
    assert "1 withdrawals ($5.00)" in fake.last_text(ADMIN_ID)
    assert "bot wallets: <b>$2.00" in fake.last_text(ADMIN_ID)


async def test_receipt_sent_as_file_reaches_admin(env):
    fake, feed, sm = env
    await _onboard(feed, fake)
    await _admin_enable_shamcash(feed, fake)
    async with sm() as s:
        (await s.get(PaymentMethod, 1)).details_en = "send <5 & more"
        await s.commit()
    await feed(msg(USER_ID, M("m_topup")))
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    assert "send &lt;5 &amp; more" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "10"))
    await feed(msg(USER_ID, "TX-FILE"))
    update = msg(USER_ID)
    doc = Document(file_id="DOC1", file_unique_id="d", mime_type="image/png")
    await feed(update.model_copy(update={"message": update.message.model_copy(update={"document": doc})}))
    assert any(isinstance(c, SendDocument) for c in fake.sent_to(ADMIN_ID))


async def test_payment_method_qr_and_minimum(env):
    fake, feed, sm = env
    await feed(cb(ADMIN_ID, "adm:m:qr:1"))
    await feed(msg(ADMIN_ID, photo=True))
    await feed(cb(ADMIN_ID, "adm:m:min:1"))
    await feed(msg(ADMIN_ID, "25"))
    async with sm() as s:
        m = await s.get(PaymentMethod, 1)
        assert (m.qr_file_id, m.min_amount) == ("PHOTO1", 25)


async def test_broadcast_reaches_users(env):
    fake, feed, _ = env
    await _onboard(feed, fake)
    await feed(cb(ADMIN_ID, "adm:bc"))
    await feed(msg(ADMIN_ID, "hello"))
    await feed(cb(ADMIN_ID, "adm:bc:go"))
    await asyncio.gather(*admin._broadcasts)
    assert {c.chat_id for c in fake.calls if isinstance(c, CopyMessage)} == {USER_ID, ADMIN_ID}


def test_every_text_exists_in_both_languages():
    assert TEXTS["ar"].keys() == TEXTS["en"].keys()
    assert all(f"lk_{kind}" in TEXTS["en"] for kind in LedgerKind)
