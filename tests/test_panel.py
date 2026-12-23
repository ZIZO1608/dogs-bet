"""The web panel over real HTTP, and the bot obeying what the panel saves."""

import re

import pytest_asyncio
from aiogram import Bot
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select, text

from app.config import settings
from app.db import create_tables, make_engine
from app.models import User, Withdrawal
from app.panel.server import build_panel, start_panel
from app.services.limits import Limits, get_limits
from app.services.settings_store import get_syp_rate
from app.services.wallet import admin_adjust, get_balance
from tests.test_bot_flows import (  # noqa: F401
    ADMIN_ID, USER_ID, M, _admin_enable_shamcash, _balance, _onboard, cb, env, find, msg,
)

PASSWORD = "a-long-owner-password"
PRICES = {"syp_rate": "15000", "min_deposit": "20", "max_deposit": "100", "min_withdraw": "10", "max_withdraw": "50",
          "withdraw_fee_percent": "10"}


@pytest_asyncio.fixture
async def panel(env):
    fake, _, sm = env
    app = build_panel(Bot("42:TEST", session=fake), sm, PASSWORD)
    clients = []

    async def client(username=None, password=PASSWORD):
        c = TestClient(server)
        clients.append(c)
        await c.start_server()
        if username:
            r = await c.post("/login", data={"username": username, "password": password})
            assert r.status == 200 and "/login" not in str(r.url), r.status
            c.csrf = re.search(r'name="csrf" value="([^"]+)"', await r.text())[1]
        return c

    server = TestServer(app)
    await server.start_server()
    yield client
    for c in clients:
        await c.session.close()
    await server.close()


async def test_every_page_needs_a_login(panel):
    c = await panel()
    for path in ("/", "/prices", "/users", "/cashiers"):
        r = await c.get(path, allow_redirects=False)
        assert (r.status, r.headers["Location"]) == (303, "/login")
    for path in ("/prices", "/users/111/ban", "/cashiers", "/logout"):
        assert (await c.post(path, allow_redirects=False)).headers["Location"] == "/login"


async def test_old_default_passwords_fail_and_guessing_is_blocked(panel):
    c = await panel()
    for user, password in (("owner", "owner123"), ("cashier", "cashier123"), ("owner", ""), ("x", PASSWORD), ("owner", "y")):
        assert (await c.post("/login", data={"username": user, "password": password})).status == 401
    assert (await c.post("/login", data={"username": "owner", "password": PASSWORD})).status == 429
    # a visitor can't dodge the block by inventing the header's first address
    assert (await c.post("/login", data={"username": "owner", "password": PASSWORD},
                         headers={"X-Forwarded-For": "9.9.9.9"})).status == 200


async def test_panel_stays_off_without_a_strong_password(env, monkeypatch):
    for weak in ("", "owner123"):
        monkeypatch.setattr(settings, "owner_password", weak)
        assert await start_panel(None, None) is None


async def test_forms_need_the_csrf_token(panel, env):
    c = await panel("owner")
    assert (await c.post("/prices", data=PRICES)).status == 403
    assert (await c.post("/prices", data={**PRICES, "csrf": "wrong"})).status == 403
    async with env[2]() as s:
        assert await get_limits(s) == Limits()


async def test_prices_saved_in_panel_are_enforced_by_the_bot(panel, env):
    fake, feed, sm = env
    c = await panel("owner")
    r = await c.post("/prices", data={**PRICES, "csrf": c.csrf})
    assert "تم الحفظ" in await r.text()
    async with sm() as s:
        assert await get_syp_rate(s) == 15000
    note = fake.last_text(ADMIN_ID)
    assert "owner" in note and "15,000 SYP" in note and "0% → <b>10%" in note

    await _onboard(feed, fake)
    await _admin_enable_shamcash(feed, fake)
    await feed(msg(USER_ID, M("m_topup")))
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    for bad in ("19", "101"):
        await feed(msg(USER_ID, bad))
        assert "Minimum: $20.00 · Maximum: $100.00" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "20"))
    assert "transaction ID" in fake.last_text(USER_ID)

    async with sm() as s:
        await admin_adjust(s, USER_ID, 10000, 1, "x")
    await feed(msg(USER_ID, M("m_withdraw")))
    assert "$10.00" in fake.last_text(USER_ID)
    await feed(cb(USER_ID, find(fake.buttons(USER_ID), "ShamCash")))
    for bad in ("9", "51"):
        await feed(msg(USER_ID, bad))
        assert "outside the limits" in fake.last_text(USER_ID)
    await feed(msg(USER_ID, "50"))
    await feed(msg(USER_ID, "0999123456"))
    assert "Fee: $5.00" in fake.last_text(USER_ID) and "You receive: <b>$45.00" in fake.last_text(USER_ID)
    # the fee changes before the user confirms: they still pay what they saw
    await c.post("/prices", data={**PRICES, "withdraw_fee_percent": "50", "csrf": c.csrf})
    await feed(cb(USER_ID, "wd:confirm"))
    assert "Send: <b>$45.00" in fake.last_text(ADMIN_ID)
    assert await _balance(sm) == 5000
    await feed(cb(ADMIN_ID, find(fake.buttons(ADMIN_ID), "Paid")))
    assert "$45.00" in fake.last_text(USER_ID)
    page = await (await c.get("/")).text()
    assert "$45.00" in page and "$5.00" in page


async def test_rejected_withdrawal_returns_the_fee_too(env):
    fake, feed, sm = env
    await _onboard(feed, fake)
    async with sm() as s:
        await admin_adjust(s, USER_ID, 1000, 1, "x")
        s.add(Withdrawal(user_id=USER_ID, amount_cents=1000, fee_cents=100, method_code="x", destination="12345"))
        await admin_adjust(s, USER_ID, -1000, 1, "held")
    await feed(cb(ADMIN_ID, "admin:wd:no:1"))
    assert await _balance(sm) == 1000


async def test_bad_prices_are_refused(panel, env):
    c = await panel("owner")
    for change in ({"syp_rate": "nan"}, {"syp_rate": "-5"}, {"syp_rate": "inf"}, {"min_withdraw": "0"}, {"max_withdraw": "5"},
                   {"withdraw_fee_percent": "51"}, {"withdraw_fee_percent": "-1"}, {"min_deposit": "abc"}):
        assert (await c.post("/prices", data={**PRICES, **change, "csrf": c.csrf})).status == 400, change
    async with env[2]() as s:
        assert await get_limits(s) == Limits()


async def test_cashier_only_gets_prices(panel):
    owner = await panel("owner")
    new = {"username": "Ali_1", "password": "cashier-secret", "csrf": owner.csrf}
    assert (await owner.post("/cashiers", data={**new, "password": "short"})).status == 400
    assert (await owner.post("/cashiers", data={**new, "username": "owner"})).status == 400
    page = await (await owner.post("/cashiers", data=new)).text()
    assert "ali_1" in page and "cashier-secret" not in page
    assert (await owner.post("/cashiers", data=new)).status == 400  # already exists

    cashier = await panel("ali_1", "cashier-secret")
    assert (await cashier.get("/")).url.path == "/prices"
    for path in ("/users", "/cashiers"):
        assert (await cashier.get(path)).status == 403
    assert (await cashier.post("/users/111/ban", data={"csrf": cashier.csrf, "banned": "1"})).status == 403
    assert (await cashier.post("/prices", data={**PRICES, "csrf": cashier.csrf})).status == 200

    await owner.post("/cashiers/ali_1/delete", data={"csrf": owner.csrf})
    assert (await cashier.get("/prices")).url.path == "/login"


async def test_users_page_shows_real_users_and_bans(panel, env):
    fake, feed, sm = env
    await _onboard(feed, fake)
    async with sm() as s:
        await admin_adjust(s, USER_ID, 1234, 1, "x")
        s.add(User(id=5, full_name="<script>alert(1)</script>"))
        await s.commit()
    c = await panel("owner")
    page = await (await c.get("/users")).text()
    assert "$12.34" in page and "<script>" not in page
    page = await (await c.get("/users", params={"q": "@u111"})).text()
    assert "$12.34" in page and "alert" not in page
    for odd in ({"page": "0"}, {"page": "²"}, {"q": "9" * 40}, {"q": "%"}):
        assert (await c.get("/users", params=odd)).status == 200
    await c.post(f"/users/{USER_ID}/ban", data={"csrf": c.csrf, "banned": "1"})
    await feed(msg(USER_ID, "/start"))
    assert "banned" in fake.last_text(USER_ID)
    assert (await c.post(f"/users/{ADMIN_ID}/ban", data={"csrf": c.csrf, "banned": "1"})).status == 403


async def test_old_database_gets_the_fee_column(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    await create_tables(engine)
    async with engine.begin() as conn:
        await conn.execute(text("ALTER TABLE withdrawals DROP COLUMN fee_cents"))
        await conn.execute(text("INSERT INTO users (id, full_name, accepted_terms, is_banned, created_at) VALUES (1,'a',1,0,'2026-01-01')"))
        await conn.execute(text("INSERT INTO withdrawals (user_id, amount_cents, method_code, destination, status, created_at) VALUES (1,500,'x','12345','pending','2026-01-01')"))
    await create_tables(engine)
    await create_tables(engine)  # safe to repeat on every start
    async with engine.connect() as conn:
        assert (await conn.execute(select(Withdrawal.amount_cents, Withdrawal.fee_cents))).all() == [(500, 0)]
    await engine.dispose()
