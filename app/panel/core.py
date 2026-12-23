"""Pieces shared by the panel's pages."""

from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiohttp import web
from jinja2 import Environment, FileSystemLoader
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.money import fmt_usd
from app.panel.auth import LoginGuard, Sessions
from app.services.jobs import local_now

SM: web.AppKey[async_sessionmaker[AsyncSession]] = web.AppKey("sessionmaker", async_sessionmaker)
BOT: web.AppKey[Bot] = web.AppKey("bot", Bot)
SESSIONS: web.AppKey[Sessions] = web.AppKey("sessions", Sessions)
GUARD: web.AppKey[LoginGuard] = web.AppKey("guard", LoginGuard)

OWNER_HASH: web.AppKey[str] = web.AppKey("owner_hash", str)


def _local(value: datetime) -> str:
    """Database time (UTC) in the owner's time zone."""
    if value.tzinfo is None:  # SQLite drops the timezone
        value = value.replace(tzinfo=timezone.utc)
    return f"{value.astimezone(local_now().tzinfo):%Y-%m-%d %H:%M}"


templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
templates.filters["usd"] = fmt_usd
templates.filters["local"] = _local


def render(request: web.Request, name: str, status: int = 200, **context) -> web.Response:
    me = request.get("me")
    flash = None
    if me:  # shown once
        flash, me.flash = me.flash, None
    html = templates.get_template(name).render(
        me=me, flash=flash, store=settings.store_name, path=request.path, saved="saved" in request.query, **context
    )
    return web.Response(text=html, content_type="text/html", status=status)


def usd_input(cents: int) -> str:
    """Cents as text for a form field: 1250 -> 12.50, 500 -> 5."""
    return f"{cents // 100}.{cents % 100:02d}" if cents % 100 else str(cents // 100)
