from aiogram import Router

from app.handlers import account, admin, admin_growth, admin_site, fallback, menu, start, topup, transfer, withdraw


def build_router() -> Router:
    root = Router(name="root")
    # Order matters: admin first (its free-text steps are admin-only), fallback last.
    for module in (start, admin, admin_growth, admin_site, menu, topup, withdraw, transfer, account, fallback):
        root.include_router(module.router)
    return root
