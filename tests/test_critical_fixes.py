"""Regression tests for the critical money fixes (double credit, gift codes, refund clash)."""

import pytest

from app.models import GiftCode, LedgerEntry, LedgerKind, PlatformAccount, User
from app.services import deposits, wallet
from app.services.agent_api import AgentAPIError
from app.services.errors import StoreError
from app.services.gifts import GiftAlreadyUsed, GiftInvalid, redeem_gift
from app.services.platform import push_deposit_to_site
from tests.test_money_flows import ADMIN, RATE, USER, _balance, _deposit, sm  # noqa: F401  (fixture)

OTHER = 222


class FakeAgentAPI:
    def __init__(self, fail: bool = False):
        self.enabled = True
        self.fail = fail
        self.calls: list[dict] = []

    async def deposit_to_player(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise AgentAPIError("site refused", 400)
        return {"ok": True}


async def _approved_deposit(maker, amount=10, ref="TX-P"):
    dep = await _deposit(maker, amount=amount, ref=ref)
    async with maker() as s:
        return await deposits.approve_deposit(s, dep.id, ADMIN, RATE)


async def _link_site_account(maker, player_id="P-1"):
    async with maker() as s:
        s.add(PlatformAccount(user_id=USER, username="dog123", password="x", platform_player_id=player_id))
        await s.commit()


# ── #1 a top-up lives in ONE place: bot wallet OR site, never both ──────────


async def test_push_to_site_moves_money_out_of_bot_wallet(sm):
    await _link_site_account(sm)
    dep = await _approved_deposit(sm, amount=10)
    api = FakeAgentAPI()
    async with sm() as s:
        note = await push_deposit_to_site(s, dep, api)
    assert api.calls and api.calls[0]["amount"] == 10.0
    assert "sent" in note
    assert await _balance(sm) == 0  # it's on the site now, not withdrawable from the bot


async def test_push_twice_only_moves_once(sm):
    await _link_site_account(sm)
    dep = await _approved_deposit(sm, amount=10)
    api = FakeAgentAPI()
    async with sm() as s:
        await push_deposit_to_site(s, dep, api)
    async with sm() as s:
        assert await push_deposit_to_site(s, dep, api) is None
    assert len(api.calls) == 1
    assert await _balance(sm) == 0


async def test_site_failure_keeps_money_in_bot_wallet(sm):
    await _link_site_account(sm)
    dep = await _approved_deposit(sm, amount=10)
    async with sm() as s:
        note = await push_deposit_to_site(s, dep, FakeAgentAPI(fail=True))
    assert "kept in bot wallet" in note
    assert await _balance(sm) == 1000


async def test_no_site_account_keeps_money_in_bot_wallet(sm):
    dep = await _approved_deposit(sm, amount=10)
    api = FakeAgentAPI()
    async with sm() as s:
        assert await push_deposit_to_site(s, dep, api) is None
    assert api.calls == []
    assert await _balance(sm) == 1000


async def test_push_skipped_if_user_already_spent_it(sm):
    await _link_site_account(sm)
    dep = await _approved_deposit(sm, amount=10)
    async with sm() as s:
        await wallet.admin_adjust(s, USER, -600, ADMIN, "withdrew")
    api = FakeAgentAPI()
    async with sm() as s:
        note = await push_deposit_to_site(s, dep, api)
    assert api.calls == []  # never credit the site with money the bot no longer holds
    assert "kept" in note
    assert await _balance(sm) == 400


# ── #6 gift codes: many users, one use each, max_uses respected ─────────────


async def _gift(maker, code="DOGS5", cents=500, max_uses=2):
    async with maker() as s:
        s.add(User(id=OTHER, full_name="Other"))
        s.add(User(id=333, full_name="Third"))
        s.add(GiftCode(code=code, amount_cents=cents, max_uses=max_uses))
        await s.commit()


async def test_multi_use_gift_works_for_second_user(sm):
    await _gift(sm, max_uses=2)
    async with sm() as s:
        assert await redeem_gift(s, USER, "dogs5") == 500
    async with sm() as s:
        assert await redeem_gift(s, OTHER, "DOGS5") == 500  # crashed before the fix
        assert await wallet.get_balance(s, OTHER) == 500
    assert await _balance(sm) == 500


async def test_gift_same_user_twice_blocked(sm):
    await _gift(sm, max_uses=5)
    async with sm() as s:
        await redeem_gift(s, USER, "DOGS5")
    async with sm() as s:
        with pytest.raises(GiftAlreadyUsed):
            await redeem_gift(s, USER, "DOGS5")
    assert await _balance(sm) == 500


async def test_gift_max_uses_respected(sm):
    await _gift(sm, max_uses=1)
    async with sm() as s:
        await redeem_gift(s, USER, "DOGS5")
    async with sm() as s:
        with pytest.raises(GiftInvalid):
            await redeem_gift(s, OTHER, "DOGS5")
        assert await wallet.get_balance(s, OTHER) == 0


async def test_unknown_gift_code(sm):
    async with sm() as s:
        with pytest.raises(StoreError):
            await redeem_gift(s, USER, "NOPE")


# ── refunds for withdrawals and orders with the same id don't collide ───────


async def test_withdraw_refund_and_order_refund_same_id(sm):
    async with sm() as s:
        s.add(LedgerEntry(user_id=USER, amount_cents=100, kind=LedgerKind.REFUND, ref_id=1))
        s.add(LedgerEntry(user_id=USER, amount_cents=200, kind=LedgerKind.WITHDRAW_REFUND, ref_id=1))
        await s.commit()  # raised IntegrityError before the fix (both were "refund")
    assert await _balance(sm) == 300
