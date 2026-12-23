"""The real Agent API client against a local server that answers like the API document, plus transfers and jobs."""

import asyncio
import gzip
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from aiogram.methods import SendDocument
from aiohttp import web
from aiohttp.test_utils import TestServer
from sqlalchemy import select

from app.config import settings
from app.models import Deposit, PlatformAccount, SiteTransfer, Status, Withdrawal, utcnow
from app.services import jobs, transfers
from app.services.agent_api import AgentAPI, AgentAPIError, agent_api, definitely_failed
from app.services.errors import AlreadyDecided, NotAvailable
from app.services.wallet import admin_adjust, get_balance
from tests.test_bot_flows import ADMIN_ID, USER_ID, M, _balance, _onboard, cb, env, find, msg  # noqa: F401
from tests.test_money_flows import USER, sm  # noqa: F401

# header.{"affiliateId": "77"}.signature
JWT = "h.eyJhZmZpbGlhdGVJZCI6ICI3NyJ9.s"


class FakeSite:
    def __init__(self):
        self.players = {"dog123": "501"}
        self.cents = {"501": 5000}
        self.token = self.refresh = None
        self.logins = 0
        self.calls: list[tuple[str, dict]] = []
        self.mode = "ok"  # ok | slow | restricted | always_ex | html500

    def issue(self):
        self.logins += 1
        self.token, self.refresh = f"{JWT}{self.logins}", f"r{self.logins}"
        return self.reply({"accessToken": self.token, "refreshToken": self.refresh})

    @staticmethod
    def reply(result, status=200, error=None):
        notes = [{"code": 1, "content": error, "status": "error"}] if error else []
        return web.json_response({"status": True, "html": "", "result": result, "notification": notes}, status=status)

    async def handle(self, request):
        name, body = request.match_info["name"], await request.json()
        self.calls.append((name, body))
        if name == "signIn":
            return self.issue() if body["password"] == "pw" else self.reply(False, 401, "Invalid username or password.")
        if name == "refreshToken":
            return self.issue() if body["refreshToken"] == self.refresh else self.reply([], 401, "Invalid or expired refresh token")
        if self.mode == "always_ex" or request.headers["Authorization"] != f"Bearer {self.token}":
            return self.reply("ex")
        if name == "registerPlayer":
            p = body["player"]
            assert p["parentId"] == "77"
            self.players[p["login"]] = str(600 + len(self.players))
            return self.reply(1)
        if name == "getPlayersForCurrentAgent":
            like = body["filter"]["userName"]["value"].lower()
            hits = [{"username": u, "playerId": i} for u, i in self.players.items() if like in u.lower()]
            return self.reply({"records": hits[body["start"]: body["start"] + body["limit"]]})
        if name == "getPlayerBalanceById":
            c = self.cents.get(body["playerId"])
            return self.reply([] if c is None else [{"balance": c / 100, "currencyCode": "USD", "main": True}])
        if name == "getAgentAllWallets":
            return self.reply([{"currencyCode": "USD", "availability": "192.00", "balance": "-5", "creditLine": "200"}])
        if self.mode == "restricted":
            return self.reply(False, 422, "Withdrawal is restricted")
        if self.mode == "html500":
            return web.Response(status=500, text="<html>oops</html>")
        assert (body["amount"] < 0) == (name == "withdrawFromPlayer")
        self.cents[body["playerId"]] = self.cents.get(body["playerId"], 0) + round(body["amount"] * 100)
        if self.mode == "slow":  # money moved, but the answer never arrives
            request.transport.close()
        return self.reply({"balance": 1, "currencyCode": "USD"})


def _reset(api, url):
    api.base_url, api.username, api.password = url, "agent", "pw"
    api._access = api._refresh = None
    api._token_lock = asyncio.Lock()


@pytest_asyncio.fixture
async def site():
    fake = FakeSite()
    app = web.Application()
    app.router.add_post("/global/api/UserApi/{name}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    _reset(agent_api, str(server.make_url("")).rstrip("/"))
    yield fake
    agent_api.base_url = ""
    await server.close()


async def _account(maker, uid=USER, name="dog123", player="501"):
    async with maker() as s:
        acc = PlatformAccount(user_id=uid, username=name, password="x", platform_player_id=player)
        s.add(acc)
        await s.commit()
        return acc.id


# ── client ──────────────────────────────────────────────────────────────────


async def test_many_requests_share_one_login(site):
    await asyncio.gather(*[agent_api.get_player_balance("501") for _ in range(8)])
    assert site.logins == 1
    site.token = "someone else signed in"  # our token dies
    await asyncio.gather(*[agent_api.get_player_balance("501") for _ in range(8)])
    assert site.logins == 2


async def test_register_finds_exact_player(site):
    site.players = {f"xbob{i}": str(i) for i in range(25)}
    assert (await agent_api.register_player("bob", "pw12345678"))["playerId"] == "625"


async def test_expired_twice_is_a_failure_not_a_success(site):
    site.mode = "always_ex"
    with pytest.raises(AgentAPIError) as exc:
        await agent_api.deposit_to_player("501", 5)
    assert definitely_failed(exc.value)


async def test_server_error_is_uncertain(site):
    site.mode = "html500"
    with pytest.raises(AgentAPIError) as exc:
        await agent_api.deposit_to_player("501", 5)
    assert not definitely_failed(exc.value)


async def test_wrong_agent_password_is_definite(site):
    agent_api.password = "nope"
    with pytest.raises(AgentAPIError) as exc:
        await agent_api.withdraw_from_player("501", 5)
    assert definitely_failed(exc.value) and "Invalid username" in str(exc.value)
    assert not [c for c in site.calls if c[0] == "withdrawFromPlayer"]


# ── transfers: (direction, site behaviour) -> bot balance, before and after the admin settles ──


@pytest.mark.parametrize(
    "to_bot, mode, status, bot, site_cents",
    [
        (True, "ok", Status.COMPLETED, 2000, 4000),
        (False, "ok", Status.COMPLETED, 0, 6000),
        (True, "restricted", Status.REJECTED, 1000, 5000),
        (False, "restricted", Status.REJECTED, 1000, 5000),
        (True, "slow", Status.PENDING, 1000, 4000),
        (False, "slow", Status.PENDING, 0, 6000),
    ],
)
async def test_transfer(sm, site, to_bot, mode, status, bot, site_cents):
    account_id = await _account(sm)
    site.mode = mode
    async with sm() as s:
        await admin_adjust(s, USER, 1000, 1, "x")
        tr = await transfers.run_transfer(
            s, agent_api, user_id=USER, account_id=account_id, to_bot=to_bot, amount_cents=1000
        )
        assert tr.status == status
        assert await get_balance(s, USER) == bot
    assert site.cents["501"] == site_cents
    if status == Status.PENDING:  # the site did move it: the admin says yes, and only once
        async with sm() as s:
            await transfers.settle(s, tr.id, moved=True, admin_id=1)
            with pytest.raises(AlreadyDecided):
                await transfers.settle(s, tr.id, moved=False, admin_id=1)
            assert await get_balance(s, USER) == (2000 if to_bot else 0)


async def test_admin_says_not_moved_returns_held_money(sm, site):
    account_id = await _account(sm)
    site.mode = "html500"
    async with sm() as s:
        await admin_adjust(s, USER, 1000, 1, "x")
        tr = await transfers.run_transfer(s, agent_api, user_id=USER, account_id=account_id, to_bot=False, amount_cents=1000)
        assert await get_balance(s, USER) == 0
        await transfers.settle(s, tr.id, moved=False, admin_id=1)
        assert await get_balance(s, USER) == 1000


async def test_cannot_touch_someone_elses_account(sm, site):
    account_id = await _account(sm)
    async with sm() as s:
        with pytest.raises(NotAvailable):
            await transfers.run_transfer(s, agent_api, user_id=999, account_id=account_id, to_bot=True, amount_cents=100)
    assert site.calls == []


async def test_transfer_through_the_bot(env, site):
    fake, feed, sm = env
    await _onboard(feed, fake)
    await feed(cb(USER_ID, "tr:in"))
    assert "No linked site account" in fake.calls[-1].text
    await feed(msg(USER_ID, M("m_create_account")))
    await feed(msg(USER_ID, "newdog"))
    async with sm() as s:
        player = await s.scalar(select(PlatformAccount.platform_player_id))
    site.cents[player] = 3000

    async def move(direction, amount):
        await feed(cb(USER_ID, direction))
        await feed(msg(USER_ID, amount))
        await feed(cb(USER_ID, "tr:go"))
        await feed(cb(USER_ID, "tr:go"))  # double tap

    await move("tr:in", "99")
    assert "Not enough USD" in fake.last_text(USER_ID)
    await move("tr:in", "12.50")
    assert await _balance(sm) == 1250 and site.cents[player] == 1750
    await move("tr:out", "2.5")
    assert await _balance(sm) == 1000 and site.cents[player] == 2000

    site.mode = "slow"
    await move("tr:in", "5")
    assert "please don't try again" in fake.last_text(USER_ID)
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Yes, it moved")))
    assert await _balance(sm) == 1500
    await feed(cb(ADMIN_ID, "adm:site"))
    assert "192.00 USD" in fake.last_text(ADMIN_ID)


async def test_admin_links_old_accounts(env, site):
    fake, feed, sm = env
    await _onboard(feed, fake)
    await _account(sm, USER_ID, "dog123", None)
    await _account(sm, USER_ID, "ghost", None)
    await feed(cb(ADMIN_ID, f"adm:link:{USER_ID}"))
    assert "linked to player 501" in fake.last_text(ADMIN_ID) and "ghost: not on the site" in fake.last_text(ADMIN_ID)


# ── jobs ────────────────────────────────────────────────────────────────────


@pytest.fixture
def backups(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "backup_dir", str(tmp_path / "backups"))
    return tmp_path / "backups"


async def _bot_and_requests(env):
    fake, feed, sm = env
    await _onboard(feed, fake)
    old = utcnow() - timedelta(minutes=20)
    async with sm() as s:
        s.add(Deposit(user_id=USER_ID, method_id=1, amount=5, currency="USD", txn_ref="A", created_at=old))
        s.add(Withdrawal(user_id=USER_ID, amount_cents=500, method_code="x", destination="12345"))
        s.add(Deposit(user_id=USER_ID, method_id=1, amount=7, currency="USD", txn_ref="B", status=Status.APPROVED,
                      credited_cents=700, decided_at=datetime(2026, 5, 1, 22, 0, tzinfo=timezone.utc)))
        await s.commit()
    from aiogram import Bot

    return fake, Bot("42:TEST", session=fake), sm


async def test_daily_report_and_backup_run_once(env, backups):
    fake, bot, sm = await _bot_and_requests(env)
    engine = sm.kw["bind"]
    tz = timezone(timedelta(hours=3))
    assert not await jobs.run_daily(bot, sm, engine, datetime(2026, 5, 3, 8, 59, tzinfo=tz))
    assert await jobs.run_daily(bot, sm, engine, datetime(2026, 5, 3, 9, 0, tzinfo=tz))
    assert not await jobs.run_daily(bot, sm, engine, datetime(2026, 5, 3, 9, 1, tzinfo=tz))
    text = fake.last_text(ADMIN_ID)
    # 22:00 UTC on 1 May is already 2 May in Syria
    assert "2026-05-02" in text and "$7.00</b> (1)" in text and "Backup saved" in text
    assert not any(isinstance(c, SendDocument) for c in fake.calls)  # stays on the server by default

    (packed,) = backups.glob("*.gz")
    restored = backups / "restored.db"
    restored.write_bytes(gzip.decompress(packed.read_bytes()))
    assert sqlite3.connect(restored).execute("select count(*) from deposits").fetchone() == (2,)


async def test_old_backups_are_removed(env, backups):
    _, _, sm = env
    for _ in range(9):
        jobs.make_backup(sm.kw["bind"].url)
    assert len(list(backups.iterdir())) == jobs.KEEP_BACKUPS


async def test_reminder_once_per_request(env):
    fake, bot, sm = await _bot_and_requests(env)
    reminded: set = set()
    await jobs.run_reminder(bot, sm, reminded)
    assert "top-up #1" in fake.last_text(ADMIN_ID) and "withdrawal" not in fake.last_text(ADMIN_ID)
    count = len(fake.calls)
    await jobs.run_reminder(bot, sm, reminded)
    assert len(fake.calls) == count


async def test_admin_backup_button(env, backups):
    fake, feed, _ = env
    await feed(cb(ADMIN_ID, "adm:backup"))
    assert any(isinstance(c, SendDocument) for c in fake.sent_to(ADMIN_ID))


async def test_unconfirmed_list_hides_transfers_still_in_flight(sm):
    account_id = await _account(sm)
    async with sm() as s:
        for age in (1, 10):
            s.add(SiteTransfer(user_id=USER, account_id=account_id, to_bot=True, amount_cents=age,
                               created_at=utcnow() - timedelta(minutes=age)))
        await s.commit()
        assert [tr.amount_cents for tr in await transfers.list_unconfirmed(s)] == [10]


def test_client_is_off_without_settings():
    assert not AgentAPI().enabled
