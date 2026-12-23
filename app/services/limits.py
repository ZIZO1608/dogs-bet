"""Top-up / withdrawal limits and the withdrawal fee. Edited from the web panel, enforced by the bot."""

from dataclasses import asdict, dataclass, fields

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Setting


@dataclass(frozen=True)
class Limits:
    """USD cents. A maximum of 0 means no maximum. Defaults = how the bot behaved before the panel."""

    min_deposit: int = 0  # on top of each payment method's own minimum
    max_deposit: int = 0
    min_withdraw: int = 500
    max_withdraw: int = 0
    withdraw_fee_percent: int = 0

    def deposit_ok(self, cents: int) -> bool:
        return cents >= self.min_deposit and (not self.max_deposit or cents <= self.max_deposit)

    def withdraw_ok(self, cents: int) -> bool:
        return cents >= self.min_withdraw and (not self.max_withdraw or cents <= self.max_withdraw)

    def fee(self, cents: int) -> int:
        return cents * self.withdraw_fee_percent // 100


def _key(name: str) -> str:
    return f"limit_{name}"


async def get_limits(session: AsyncSession) -> Limits:
    values = {}
    for f in fields(Limits):
        row = await session.get(Setting, _key(f.name))
        if row:
            values[f.name] = int(row.value)
    return Limits(**values)


async def save_limits(session: AsyncSession, limits: Limits) -> None:
    for name, value in asdict(limits).items():
        await session.merge(Setting(key=_key(name), value=str(value)))
    await session.commit()
