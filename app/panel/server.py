"""Owner / cashier web panel. Runs inside the bot process and uses the same database.

Owner: everything. Cashier: dollar rate, limits and withdrawal fee only.
"""

import asyncio
import logging
import re
from datetime import datetime, time
from html import escape
from pathlib import Path

from aiogram import Bot
from aiohttp import web
from jinja2 import Environment, FileSystemLoader
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.models import LedgerEntry, PanelCashier, User
from app.money import MAX_AMOUNT, fmt_usd, parse_usd_to_cents
from app.notify import notify_admins
from app.panel.auth import LoginGuard, Session, Sessions, check_password, hash_password
from app.services.jobs import local_now
from app.services.limits import Limits, get_limits, save_limits
from app.services.settings_store import get_syp_rate, set_syp_rate
from app.services.stats import day_stats, pending_counts, totals

log = logging.getLogger(__name__)

COOKIE = "panel_session"
MIN_PASSWORD = 10
MAX_FEE = 50
PAGE_SIZE = 50

SM: web.AppKey[async_sessionmaker[AsyncSession]] = web.AppKey("sessionmaker", async_sessionmaker)
BOT: web.AppKey[Bot] = web.AppKey("bot", Bot)
SESSIONS: web.AppKey[Sessions] = web.AppKey("sessions", Sessions)
GUARD: web.AppKey[LoginGuard] = web.AppKey("guard", LoginGuard)

templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
templates.filters["usd"] = fmt_usd
routes = web.RouteTableDef()


def render(request: web.Request, name: str, status: int = 200, **context) -> web.Response:
    html = templates.get_template(name).render(
        me=request.get("me"), store=settings.store_name, path=request.path, saved="saved" in request.query, **context
    )
    return web.Response(text=html, content_type="text/html", status=status)


def _ip(request: web.Request) -> str:
    # The last address is the one Coolify's proxy added itself; earlier ones can be faked by the visitor.
    return request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote or "?"


OWNER_ONLY = ("/users", "/cashiers")


@web.middleware
async def guard(request: web.Request, handler):
    me = request.app[SESSIONS].get(request.cookies.get(COOKIE))
    request["me"] = me
    if request.path not in ("/login", "/health"):
        if me is None:
            raise web.HTTPSeeOther("/login")
        if request.path.startswith(OWNER_ONLY) and not me.is_owner:
            raise web.HTTPForbidden(text="Owner only")
        if request.method == "POST" and (await request.post()).get("csrf") != me.csrf:
            raise web.HTTPForbidden(text="Expired form. Go back, reload the page and try again.")
    return await handler(request)


async def _headers(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.update(
        {
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }
    )


# ── login ───────────────────────────────────────────────────────────────────


@routes.get("/health")
async def health(request: web.Request):
    return web.Response(text="ok")


@routes.get("/login")
async def login_page(request: web.Request):
    if request["me"]:
        raise web.HTTPSeeOther("/")
    return render(request, "login.html")


@routes.post("/login")
async def login(request: web.Request):
    ip, attempts = _ip(request), request.app[GUARD]
    if attempts.blocked(ip):
        return render(request, "login.html", 429, error="محاولات كثيرة. جرّب بعد ربع ساعة.")
    form = await request.post()
    username, password = str(form.get("username", "")).strip().lower(), str(form.get("password", ""))
    attempts.fail(ip)  # counted before the slow check, so parallel guesses can't slip through; cleared on success
    is_owner = username == "owner"
    if is_owner:
        stored = request.app[OWNER_HASH]
    else:
        async with request.app[SM]() as session:
            stored = await session.scalar(select(PanelCashier.password_hash).where(PanelCashier.username == username))
    # Unknown names are checked against the owner's hash too, so timing doesn't reveal which names exist.
    matches = await asyncio.to_thread(check_password, password, stored or request.app[OWNER_HASH])
    if not (stored and matches):
        log.warning("Panel: wrong login from %s", ip)
        return render(request, "login.html", 401, error="اسم المستخدم أو كلمة المرور غير صحيحة.")
    attempts.ok(ip)
    response = web.HTTPSeeOther("/")
    response.set_cookie(
        COOKIE,
        request.app[SESSIONS].create(username, is_owner),
        httponly=True,
        samesite="Lax",
        secure=request.headers.get("X-Forwarded-Proto") == "https",
    )
    raise response


@routes.post("/logout")
async def logout(request: web.Request):
    request.app[SESSIONS].drop(request.cookies.get(COOKIE))
    response = web.HTTPSeeOther("/login")
    response.del_cookie(COOKIE)
    raise response


# ── dashboard ───────────────────────────────────────────────────────────────


@routes.get("/")
async def dashboard(request: web.Request):
    if not request["me"].is_owner:
        raise web.HTTPSeeOther("/prices")
    now = local_now()
    async with request.app[SM]() as session:
        users, wallets = await totals(session)
        pending_deps, pending_wds = await pending_counts(session)
        return render(
            request,
            "dashboard.html",
            today=await day_stats(session, datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)),
            users=users,
            wallets=wallets,
            pending_deps=pending_deps,
            pending_wds=pending_wds,
            rate=await get_syp_rate(session),
        )


# ── prices ──────────────────────────────────────────────────────────────────


def _money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}" if cents % 100 else str(cents // 100)


def _parse_prices(form) -> tuple[float, Limits] | str:
    """The cleaned values, or an error to show."""
    try:
        rate = float(str(form.get("syp_rate", "")).replace(",", ""))
    except ValueError:
        rate = 0
    if not 0 < rate < 1e9:  # also refuses nan and inf
        return "سعر الدولار لازم يكون رقماً أكبر من صفر."
    cents = {}
    for name in ("min_deposit", "max_deposit", "min_withdraw", "max_withdraw"):
        raw = str(form.get(name, "")).strip()
        value = 0 if raw in ("", "0") else parse_usd_to_cents(raw)
        if value is None or value > MAX_AMOUNT:
            return "الحدود لازم تكون مبالغ بالدولار مثل 5 أو 12.50."
        cents[name] = value
    if cents["min_withdraw"] < 100:
        return "أدنى سحب لازم يكون 1 دولار على الأقل."
    for kind in ("deposit", "withdraw"):
        if cents[f"max_{kind}"] and cents[f"max_{kind}"] < cents[f"min_{kind}"]:
            return "الحد الأعلى لازم يكون أكبر من الحد الأدنى."
    fee = str(form.get("withdraw_fee_percent", "")).strip()
    if not (fee.isascii() and fee.isdigit() and int(fee) <= MAX_FEE):
        return f"رسوم السحب لازم تكون رقماً صحيحاً بين 0 و {MAX_FEE}."
    return rate, Limits(**cents, withdraw_fee_percent=int(fee))


@routes.get("/prices")
async def prices_page(request: web.Request):
    async with request.app[SM]() as session:
        limits, rate = await get_limits(session), await get_syp_rate(session)
    values = {
        "syp_rate": f"{rate:g}" if rate < 1e5 else f"{rate:.0f}",
        "min_deposit": _money(limits.min_deposit),
        "max_deposit": _money(limits.max_deposit),
        "min_withdraw": _money(limits.min_withdraw),
        "max_withdraw": _money(limits.max_withdraw),
        "withdraw_fee_percent": str(limits.withdraw_fee_percent),
    }
    return render(request, "prices.html", v=values, auto_rate=bool(settings.syp_rate_api_url))


@routes.post("/prices")
async def save_prices(request: web.Request):
    form = await request.post()
    parsed = _parse_prices(form)
    if isinstance(parsed, str):
        return render(request, "prices.html", 400, v=form, error=parsed, auto_rate=bool(settings.syp_rate_api_url))
    rate, limits = parsed
    async with request.app[SM]() as session:
        before = _describe(await get_syp_rate(session), await get_limits(session))
        await set_syp_rate(session, rate)
        await save_limits(session, limits)
    after = _describe(rate, limits)
    changed = [f"• {name}: {before[name]} → <b>{after[name]}</b>" for name in after if after[name] != before[name]]
    if changed:
        who = escape(request["me"].username)
        log.info("Panel: %s changed prices: %s", request["me"].username, after)
        await notify_admins(request.app[BOT], f"⚙️ <b>{who}</b> changed prices in the panel:\n" + "\n".join(changed))
    raise web.HTTPSeeOther("/prices?saved")


def _describe(rate: float, limits: Limits) -> dict[str, str]:
    return {
        "Dollar rate": f"{rate:,.0f} SYP",
        "Min top-up": fmt_usd(limits.min_deposit),
        "Max top-up": fmt_usd(limits.max_deposit) if limits.max_deposit else "none",
        "Min withdrawal": fmt_usd(limits.min_withdraw),
        "Max withdrawal": fmt_usd(limits.max_withdraw) if limits.max_withdraw else "none",
        "Withdrawal fee": f"{limits.withdraw_fee_percent}%",
    }


# ── users ───────────────────────────────────────────────────────────────────


@routes.get("/users")
async def users_page(request: web.Request):
    query = request.query.get("q", "").strip().lstrip("@")[:64]
    raw_page = request.query.get("page", "1")
    page = min(int(raw_page), 100_000) if raw_page.isascii() and raw_page.isdigit() and int(raw_page) else 1
    balance = (
        select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0))
        .where(LedgerEntry.user_id == User.id)
        .scalar_subquery()
    )
    stmt = select(User, balance).order_by(User.created_at.desc(), User.id)
    if query:
        match = [User.username.icontains(query, autoescape=True), User.full_name.icontains(query, autoescape=True)]
        if query.isascii() and query.isdigit() and len(query) < 19:
            match.append(User.id == int(query))
        stmt = stmt.where(or_(*match))
    async with request.app[SM]() as session:
        rows = (await session.execute(stmt.limit(PAGE_SIZE + 1).offset((page - 1) * PAGE_SIZE))).all()
    return render(
        request, "users.html", rows=rows[:PAGE_SIZE], q=query, page=page, more=len(rows) > PAGE_SIZE,
        admin_ids=settings.admin_ids,
    )


@routes.post(r"/users/{user_id:\d{1,18}}/ban")
async def set_ban(request: web.Request):
    user_id = int(request.match_info["user_id"])
    banned = (await request.post()).get("banned") == "1"
    if user_id in settings.admin_ids:
        raise web.HTTPForbidden(text="Can't ban an admin")
    async with request.app[SM]() as session:
        user = await session.get(User, user_id)
        if user is None:
            raise web.HTTPNotFound()
        user.is_banned = banned
        await session.commit()
    log.info("Panel: %s set ban=%s for user %s", request["me"].username, banned, user_id)
    raise web.HTTPSeeOther(f"/users?q={user_id}&saved")


# ── cashiers ────────────────────────────────────────────────────────────────


async def _cashiers(request: web.Request, status: int = 200, **context) -> web.Response:
    async with request.app[SM]() as session:
        rows = list(await session.scalars(select(PanelCashier).order_by(PanelCashier.username)))
    return render(request, "cashiers.html", status, rows=rows, min_password=MIN_PASSWORD, **context)


@routes.get("/cashiers")
async def cashiers_page(request: web.Request):
    return await _cashiers(request)


@routes.post("/cashiers")
async def add_cashier(request: web.Request):
    form = await request.post()
    username, password = str(form.get("username", "")).strip().lower(), str(form.get("password", ""))
    if not re.fullmatch(r"[a-z0-9_]{3,32}", username) or username == "owner":
        return await _cashiers(request, 400, error="الاسم: 3 إلى 32 حرفاً إنجليزياً أو رقماً، وغير owner.")
    if len(password) < MIN_PASSWORD:
        return await _cashiers(request, 400, error=f"كلمة المرور لازم تكون {MIN_PASSWORD} خانات على الأقل.")
    async with request.app[SM]() as session:
        session.add(PanelCashier(username=username, password_hash=await asyncio.to_thread(hash_password, password)))
        try:
            await session.commit()
        except IntegrityError:
            return await _cashiers(request, 400, error="هذا الاسم موجود.")
    raise web.HTTPSeeOther("/cashiers?saved")


@routes.post("/cashiers/{username}/delete")
async def delete_cashier(request: web.Request):
    username = request.match_info["username"]
    async with request.app[SM]() as session:
        row = await session.scalar(select(PanelCashier).where(PanelCashier.username == username))
        if row:
            await session.delete(row)
            await session.commit()
    request.app[SESSIONS].drop_cashier(username)  # signs them out right away
    raise web.HTTPSeeOther("/cashiers?saved")


# ── start ───────────────────────────────────────────────────────────────────

OWNER_HASH: web.AppKey[str] = web.AppKey("owner_hash", str)


def build_panel(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], owner_password: str) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app[SM], app[BOT] = sessionmaker, bot
    app[SESSIONS], app[GUARD] = Sessions(), LoginGuard()
    app[OWNER_HASH] = hash_password(owner_password)
    app.on_response_prepare.append(_headers)
    app.add_routes(routes)
    return app


async def start_panel(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession]) -> web.AppRunner | None:
    """Start the panel, or skip it when there is no strong owner password. The bot runs either way."""
    if len(settings.owner_password) < MIN_PASSWORD:
        log.warning("Web panel is OFF: set OWNER_PASSWORD (at least %s characters) to turn it on.", MIN_PASSWORD)
        return None
    runner = web.AppRunner(build_panel(bot, sessionmaker, settings.owner_password), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", settings.panel_port).start()
    log.info("Web panel is on port %s", settings.panel_port)
    return runner


__all__ = ["Session", "build_panel", "start_panel"]
