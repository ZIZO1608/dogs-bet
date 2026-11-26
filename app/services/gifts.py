from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GiftCode, GiftRedemption, LedgerEntry, LedgerKind, utcnow
from app.services.errors import StoreError


class GiftInvalid(StoreError):
    code = "gift_invalid"


class GiftAlreadyUsed(StoreError):
    code = "gift_already"


async def redeem_gift(session: AsyncSession, user_id: int, code_text: str) -> int:
    """Redeem a gift code once per user. Returns the credited cents. Commits."""
    code = await session.scalar(
        select(GiftCode).where(GiftCode.code == code_text.strip().upper(), GiftCode.is_active.is_(True))
    )
    if code is None or (code.expires_at and code.expires_at < utcnow()):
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
