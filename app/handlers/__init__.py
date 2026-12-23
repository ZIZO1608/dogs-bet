from aiogram import Router

from app.handlers import account, admin, admin_growth, fallback, menu, start, topup, withdraw


def build_router() -> Router:
    root = Router(name="root")
    # Order matters: admin first (its free-text steps are admin-only), fallback last.
    for module in (start, admin, admin_growth, menu, topup, withdraw, account, fallback):
        root.include_router(module.router)
    return root
