"""Approve or reject top-ups and withdrawals from the web panel (owner only)."""

import logging
from html import escape

from aiohttp import web

from app.decisions import (
    after_deposit_approved,
    after_deposit_rejected,
    after_withdrawal_paid,
    after_withdrawal_rejected,
)
from app.models import Deposit
from app.money import MAX_AMOUNT, fmt_usd, parse_usd_to_cents, to_cents
from app.notify import notify_admins
from app.panel.core import BOT, SM, render, usd_input
from app.services import deposits, withdrawals
from app.services.errors import AlreadyDecided, NotAvailable
from app.services.settings_store import get_syp_rate

log = logging.getLogger(__name__)
routes = web.RouteTableDef()

PANEL_ID = 0  # stored in decided_by / created_by: 0 = the owner, from the web panel
LIMIT = 50
ALREADY = "هذا الطلب تمت معالجته من قبل."


@routes.get("/requests")
async def requests_page(request: web.Request):
    async with request.app[SM]() as session:
        rate = await get_syp_rate(session)
        deps = await deposits.list_pending(session, LIMIT)
        wds = await withdrawals.list_pending(session, LIMIT)
    # What the owner sees in the box is exactly what gets credited, even if the rate changes meanwhile.
    credit = {d.id: usd_input(to_cents(d.amount, d.currency, rate)) for d in deps}
    return render(request, "requests.html", deps=deps, wds=wds, credit=credit, rate=rate)


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@routes.get(r"/requests/deposit/{id:\d{1,9}}/receipt")
async def receipt(request: web.Request):
    async with request.app[SM]() as session:
        deposit = await session.get(Deposit, int(request.match_info["id"]))
    if deposit is None or not deposit.proof_file_id:
        raise web.HTTPNotFound()
    try:
        data = (await request.app[BOT].download(deposit.proof_file_id)).read()
    except Exception:
        log.warning("Could not load the receipt of top-up #%s", deposit.id, exc_info=True)
        raise web.HTTPBadGateway(text="Telegram did not return the receipt") from None
    kind = _image_type(data)  # users upload this file: show it only if it really is a picture
    if kind is None:
        return web.Response(
            body=data,
            content_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="receipt-{deposit.id}"'},
        )
    return web.Response(body=data, content_type=kind)


async def _done(request: web.Request, flash: str, telegram: str) -> None:
    """Show the result in the panel and tell the Telegram admins, whose cards still have buttons."""
    request["me"].flash = flash
    log.info("Panel: %s: %s", request["me"].username, telegram)
    await notify_admins(request.app[BOT], f"🖥 <b>Web panel:</b> {telegram}")
    raise web.HTTPSeeOther("/requests")


def _stop(request: web.Request, message: str) -> None:
    request["me"].flash = f"⚠️ {message}"
    raise web.HTTPSeeOther("/requests")


@routes.post(r"/requests/deposit/{id:\d{1,9}}/{action:approve|reject}")
async def decide_deposit(request: web.Request):
    deposit_id, bot = int(request.match_info["id"]), request.app[BOT]
    async with request.app[SM]() as session:
        try:
            if request.match_info["action"] == "reject":
                deposit = await deposits.reject_deposit(session, deposit_id, PANEL_ID)
                await after_deposit_rejected(bot, session, deposit)
                flash = f"❌ تم رفض الشحن #{deposit_id}."
                telegram = f"❌ Top-up #{deposit_id} rejected"
            else:
                cents = parse_usd_to_cents(str((await request.post()).get("amount", "")))
                if cents is None or cents > MAX_AMOUNT:
                    _stop(request, "المبلغ لازم يكون بالدولار مثل 10 أو 8.50.")
                rate = await get_syp_rate(session)
                deposit = await deposits.approve_deposit(session, deposit_id, PANEL_ID, rate, credited_cents=cents)
                note = await after_deposit_approved(bot, session, deposit)
                flash = f"✅ تمت الموافقة على الشحن #{deposit_id} بمبلغ {fmt_usd(cents)}."
                telegram = f"✅ Top-up #{deposit_id} approved: {fmt_usd(cents)}"
                if note:
                    flash += f" الموقع: {note}"
                    telegram += f" · {escape(note)}"
        except (AlreadyDecided, NotAvailable):
            _stop(request, ALREADY)
    await _done(request, flash, telegram)


@routes.post(r"/requests/withdrawal/{id:\d{1,9}}/{action:paid|reject}")
async def decide_withdrawal(request: web.Request):
    wd_id, bot = int(request.match_info["id"]), request.app[BOT]
    async with request.app[SM]() as session:
        try:
            if request.match_info["action"] == "reject":
                wd = await withdrawals.reject_withdrawal(session, wd_id, PANEL_ID)
                await after_withdrawal_rejected(bot, session, wd)
                flash = f"❌ تم رفض السحب #{wd_id} ورجع {fmt_usd(wd.amount_cents)} لرصيد المستخدم."
                telegram = f"❌ Withdrawal #{wd_id} rejected, {fmt_usd(wd.amount_cents)} refunded"
            else:
                if (await request.post()).get("sent") != "1":
                    _stop(request, "أكّد أولاً إنك حوّلت المبلغ.")
                wd = await withdrawals.approve_withdrawal(session, wd_id, PANEL_ID)
                await after_withdrawal_paid(bot, session, wd)
                net = fmt_usd(wd.amount_cents - wd.fee_cents)
                flash = f"✅ تم تسجيل السحب #{wd_id} كمدفوع ({net})."
                telegram = f"✅ Withdrawal #{wd_id} marked as paid: {net}"
        except AlreadyDecided:
            _stop(request, ALREADY)
    await _done(request, flash, telegram)
