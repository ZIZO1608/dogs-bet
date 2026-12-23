"""Automatic jobs: daily report + database backup, and reminders for requests that wait too long."""

import asyncio
import gzip
import logging
import shutil
import sqlite3
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import func, select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import settings
from app.models import Deposit, SiteTransfer, Status, User, Withdrawal, utcnow
from app.money import fmt_usd
from app.notify import notify_admins
from app.services.settings_store import get_setting, set_setting

log = logging.getLogger(__name__)

KEEP_BACKUPS = 7
REPORT_KEY = "last_daily_report"


def local_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=settings.utc_offset_hours)))


# ── backup ──────────────────────────────────────────────────────────────────


def make_backup(url: URL) -> Path | None:
    """Consistent copy of the live SQLite file, gzipped. Keeps the newest few. None for other databases."""
    if not url.drivername.startswith("sqlite") or not url.database:
        return None
    folder = Path(settings.backup_dir)
    folder.mkdir(parents=True, exist_ok=True)
    raw = folder / f"dogs_bet-{local_now():%Y%m%d-%H%M%S-%f}.db"
    source, target = sqlite3.connect(url.database), sqlite3.connect(raw)
    try:
        source.backup(target)  # safe while the bot is writing, unlike copying the file
    finally:
        target.close()
        source.close()
    packed = raw.with_suffix(".db.gz")
    with raw.open("rb") as src, gzip.open(packed, "wb") as dst:
        shutil.copyfileobj(src, dst)
    raw.unlink()
    for old in sorted(folder.glob("dogs_bet-*.db.gz"))[:-KEEP_BACKUPS]:
        old.unlink()
    return packed


# ── daily report ────────────────────────────────────────────────────────────


async def report_text(session: AsyncSession, day_start: datetime) -> str:
    """Numbers for the 24 hours from `day_start` (the owner's local midnight)."""
    start = day_start.astimezone(timezone.utc)
    end = start + timedelta(days=1)

    async def scalar(stmt) -> int:
        return int(await session.scalar(stmt) or 0)

    def decided(model, status):
        return (model.status == status, model.decided_at >= start, model.decided_at < end)

    users = await scalar(select(func.count(User.id)).where(User.created_at >= start, User.created_at < end))
    dep = decided(Deposit, Status.APPROVED)
    dep_n = await scalar(select(func.count(Deposit.id)).where(*dep))
    dep_sum = await scalar(select(func.sum(Deposit.credited_cents)).where(*dep))
    wd = decided(Withdrawal, Status.COMPLETED)
    wd_n = await scalar(select(func.count(Withdrawal.id)).where(*wd))
    wd_sum = await scalar(select(func.sum(Withdrawal.amount_cents)).where(*wd))
    waiting = await scalar(select(func.count(Deposit.id)).where(Deposit.status == Status.PENDING))
    waiting += await scalar(select(func.count(Withdrawal.id)).where(Withdrawal.status == Status.PENDING))
    return (
        f"🗓 <b>Daily report · {day_start:%Y-%m-%d}</b>\n\n"
        f"👥 New users: <b>{users}</b>\n"
        f"💰 Top-ups: <b>{fmt_usd(dep_sum)}</b> ({dep_n})\n"
        f"💸 Withdrawals: <b>{fmt_usd(wd_sum)}</b> ({wd_n})\n"
        f"📈 Difference: <b>{fmt_usd(dep_sum - wd_sum)}</b>\n\n"
        f"⏳ Waiting now: {waiting}"
    )


async def run_daily(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], engine: AsyncEngine, now: datetime) -> bool:
    """Send yesterday's report and make a backup, once per local day. Returns True if it ran."""
    today = now.date().isoformat()
    async with sessionmaker() as session:
        if now.hour < settings.report_hour or await get_setting(session, REPORT_KEY) == today:
            return False
        await set_setting(session, REPORT_KEY, today)  # saved in the database, so a redeploy won't repeat it
        yesterday = datetime.combine(now.date() - timedelta(days=1), time.min, tzinfo=now.tzinfo)
        text = await report_text(session, yesterday)
    try:
        path = await asyncio.to_thread(make_backup, engine.url)
        text += f"\n💾 Backup saved: {path.name}" if path else ""
    except Exception:
        log.exception("Backup failed")
        path = None
        text += "\n⚠️ <b>The backup FAILED.</b> Check the logs."
    await notify_admins(bot, text)
    if path and settings.backup_to_telegram:
        for admin_id in settings.admin_ids:
            try:
                await bot.send_document(admin_id, FSInputFile(path), caption="💾 Daily backup. Keep it private.")
            except Exception:
                log.warning("Could not send the backup to admin %s", admin_id, exc_info=True)
    return True


async def daily_loop(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], engine: AsyncEngine) -> None:
    while True:
        try:
            await run_daily(bot, sessionmaker, engine, local_now())
        except Exception:
            log.exception("Daily job failed")
        await asyncio.sleep(60)


# ── reminders ───────────────────────────────────────────────────────────────


async def run_reminder(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], reminded: set[tuple[str, int]]) -> None:
    """One message listing requests that just passed the limit. `reminded` keeps each from being repeated."""
    limit = utcnow() - timedelta(minutes=settings.reminder_minutes)
    waiting: set[tuple[str, int]] = set()
    async with sessionmaker() as session:
        for label, model in (("top-up", Deposit), ("withdrawal", Withdrawal), ("site transfer", SiteTransfer)):
            ids = await session.scalars(select(model.id).where(model.status == Status.PENDING, model.created_at <= limit))
            waiting |= {(label, i) for i in ids}
    new = sorted(waiting - reminded)
    reminded.intersection_update(waiting)  # forget the ones already handled
    if not new:
        return
    reminded.update(new)
    names = "\n".join(f"• {label} #{i}" for label, i in new[:30])
    more = f"\n…and {len(new) - 30} more" if len(new) > 30 else ""
    await notify_admins(bot, f"⏰ <b>Waiting more than {settings.reminder_minutes} minutes:</b>\n{names}{more}\n\nOpen /admin")


async def reminder_loop(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    reminded: set[tuple[str, int]] = set()
    while True:
        try:
            await run_reminder(bot, sessionmaker, reminded)
        except Exception:
            log.exception("Reminder job failed")
        await asyncio.sleep(60)
