import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GiftCode, GiftRedemption, LedgerEntry, LedgerKind, utcnow
from app.services.errors import StoreError


class GiftInvalid(StoreError):
    code = "gift_invalid"


class GiftAlreadyUsed(StoreError):
    code = "gift_already"


class GiftCodeTaken(StoreError):
    code = "gift_invalid"


# Also the characters Telegram allows in a t.me/<bot>?start=... link.
CODE_PATTERN = re.compile(r"[A-Z0-9_-]{3,32}")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)  # SQLite drops the timezone


async def create_gift(
    session: AsyncSession, *, code: str | None, amount_cents: int, max_uses: int, days: int | None, admin_id: int
) -> GiftCode:
    """Create a code (random if `code` is None). Commits."""
    gift = GiftCode(
        code=code.upper() if code else f"DOGS-{secrets.token_hex(4).upper()}",
        amount_cents=amount_cents,
        max_uses=max_uses,
        expires_at=utcnow() + timedelta(days=days) if days else None,
        created_by=admin_id,
    )
    session.add(gift)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise GiftCodeTaken() from exc
    return gift


async def list_gifts(session: AsyncSession, limit: int = 20) -> list[GiftCode]:
    return list(await session.scalars(select(GiftCode).order_by(GiftCode.id.desc()).limit(limit)))


async def redeem_gift(session: AsyncSession, user_id: int, code_text: str) -> int:
    """Redeem a gift code once per user. Returns the credited cents. Commits."""
    code = await session.scalar(
        select(GiftCode).where(GiftCode.code == code_text.strip().upper(), GiftCode.is_active.is_(True))
    )
    if code is None or (code.expires_at and _aware(code.expires_at) < utcnow()):
        raise GiftInvalid()
    code_id, amount, label = code.id, code.amount_cents, code.code

    already = await session.scalar(
        select(GiftRedemption.id).where(GiftRedemption.code_id == code_id, GiftRedemption.user_id == user_id)
    )
    if already:
        raise GiftAlreadyUsed()

    # Atomic "take one use" — two people can't both grab the last use.
    taken = await session.execute(
        update(GiftCode)
        .where(GiftCode.id == code_id, GiftCode.used_count < GiftCode.max_uses)
        .values(used_count=GiftCode.used_count + 1)
    )
    if taken.rowcount != 1:
        await session.rollback()
        raise GiftInvalid()

    redemption = GiftRedemption(code_id=code_id, user_id=user_id, amount_cents=amount)
    session.add(redemption)
    try:
        await session.flush()
        session.add(
            LedgerEntry(
                user_id=user_id,
                amount_cents=amount,
                kind=LedgerKind.GIFT,
                ref_id=redemption.id,  # one ledger row per redemption, not per code
                note=f"Gift code {label}",
            )
        )
        await session.commit()
    except IntegrityError as exc:  # same user, two taps at once
        await session.rollback()
        raise GiftAlreadyUsed() from exc
    return amount
