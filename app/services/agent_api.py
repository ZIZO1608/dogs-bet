"""Agent API client for the betting platform.

Handles authentication (signIn + refreshToken rotation), player registration,
deposits, withdrawals, and balance checks.

Base URL example: https://example.com  (paths are /global/api/UserApi/...)
"""

from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from typing import Any

import aiohttp

from app.config import settings

log = logging.getLogger("dogs_bet.agent_api")


CURRENCY = "USD"  # the bot wallet is in USD, so only USD site wallets are used


class AgentAPIError(Exception):
    def __init__(self, message: str, code: int | None = None, raw: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.raw = raw


def definitely_failed(exc: Exception) -> bool:
    """True only when the site certainly did NOT move the money. Timeouts, dropped connections and 5xx prove nothing."""
    if isinstance(exc, AgentAPIError):
        return exc.code is None or (exc.code < 500 and exc.code != 408)
    return isinstance(exc, aiohttp.ClientConnectorError)  # the request never left


class AgentAPI:
    """Async client. One instance per process; tokens are kept in memory."""

    def __init__(self) -> None:
        self.base_url = (settings.agent_api_base_url or "").rstrip("/")
        self.username = settings.agent_username or ""
        self.password = settings.agent_password or ""
        self._access: str | None = None
        self._refresh: str | None = None
        self._access_expires_at: float = 0  # monotonic
        self._token_lock = asyncio.Lock()
        self.affiliate_id: str | None = None  # from JWT, used as parentId

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.username and self.password)

    def _url(self, path: str) -> str:
        # path like "global/api/UserApi/signIn"
        return f"{self.base_url}/{path.lstrip('/')}"

    async def _send(self, path: str, body: dict, token: str) -> tuple[int, Any]:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                self._url(path), json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                try:
                    return resp.status, await resp.json(content_type=None)
                except ValueError as exc:  # an HTML error page, for example
                    raise AgentAPIError(f"Unreadable answer (HTTP {resp.status})", max(resp.status, 400), None) from exc

    async def _post(self, path: str, body: dict) -> dict:
        token = await self._valid_token()
        status, data = await self._send(path, body, token)
        if self._token_refused(status, data):
            # The request was refused before doing anything, so sending it again is safe.
            try:
                token = await self._valid_token(refused=token)
            except Exception as exc:
                raise AgentAPIError(f"Agent sign-in failed: {exc}", 401) from exc
            status, data = await self._send(path, body, token)
            if self._token_refused(status, data):
                raise AgentAPIError("The site keeps refusing the agent login", 401, data)
        if status == 403:
            raise AgentAPIError("No permission for this action", 403, data)
        if status >= 400:
            raise AgentAPIError(self._err_msg(data), status, data)
        if not isinstance(data, dict):
            raise AgentAPIError("Unexpected answer from the site", 502, data)
        return data

    @staticmethod
    def _token_refused(status: int, data: Any) -> bool:
        return status == 401 or (isinstance(data, dict) and data.get("result") == "ex")

    async def _valid_token(self, refused: str | None = None) -> str:
        """The current access token. Only ONE pair is valid per agent, and every sign-in or refresh kills
        the previous one, so token changes go through a lock and are skipped if somebody already did it."""
        async with self._token_lock:
            stale = self._access is None or time.monotonic() > self._access_expires_at
            if stale or self._access == refused:
                await self.refresh()
            assert self._access is not None
            return self._access

    @staticmethod
    def _err_msg(data: Any) -> str:
        if not isinstance(data, dict):
            return str(data)
        notes = data.get("notification") or []
        if notes and isinstance(notes, list):
            first = notes[0]
            if isinstance(first, dict) and first.get("content"):
                return str(first["content"])
        if data.get("result") is False:
            return "Request failed"
        return str(data.get("result") or "Unknown error")

    async def sign_in(self) -> None:
        if not self.enabled:
            raise AgentAPIError("Agent API is not configured")
        async with aiohttp.ClientSession() as session:
            async with session.post(
                self._url("global/api/UserApi/signIn"),
                json={"username": self.username, "password": self.password},
                headers={"Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200 or not isinstance(data.get("result"), dict):
                    raise AgentAPIError(self._err_msg(data), resp.status, data)
                result = data["result"]
                self._access = result["accessToken"]
                self._refresh = result["refreshToken"]
                self._access_expires_at = time.monotonic() + 3500  # ~58 min
                # Extract affiliateId from JWT for parentId
                try:
                    import base64, json as _json
                    payload = self._access.split(".")[1]
                    payload += "=" * (4 - len(payload) % 4)
                    claims = _json.loads(base64.urlsafe_b64decode(payload))
                    self.affiliate_id = str(claims.get("affiliateId") or "")
                    log.info("Agent affiliateId: %s", self.affiliate_id)
                except Exception:
                    log.warning("Could not parse affiliateId from token")
                log.info("Agent API signed in as %s", self.username)

    async def refresh(self) -> None:
        if not self._refresh:
            await self.sign_in()
            return
        async with aiohttp.ClientSession() as session:
            async with session.post(
                self._url("global/api/UserApi/refreshToken"),
                json={"refreshToken": self._refresh},
                headers={"Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200 or not isinstance(data.get("result"), dict):
                    # refresh failed → full sign-in
                    log.warning("Refresh failed, signing in again")
                    await self.sign_in()
                    return
                result = data["result"]
                self._access = result["accessToken"]
                self._refresh = result["refreshToken"]
                self._access_expires_at = time.monotonic() + 3500
                log.info("Agent API token refreshed")

    # ── Player endpoints ───────────────────────────────────────────────────

    async def register_player(self, login: str, password: str, email: str | None = None, parent_id: str | None = None) -> dict:
        """Register a new player under this agent. Returns dict with playerId if found."""
        await self._valid_token()  # sign-in fills affiliate_id
        pid = parent_id or self.affiliate_id
        if not pid:
            raise AgentAPIError("Agent affiliateId missing — cannot register player")
        player: dict[str, Any] = {
            "login": login,
            "password": password,
            "email": email or f"{login}@dogsbet.local",
            "parentId": str(pid),
        }
        data = await self._post("global/api/UserApi/registerPlayer", {"player": player})
        if data.get("result") is False:
            raise AgentAPIError(self._err_msg(data), raw=data)
        # The answer is just 1, so look the new player up to learn the playerId.
        player_id = None
        for wait in (0, 1, 2):  # a new player may take a moment to appear
            await asyncio.sleep(wait)
            try:
                player_id = await self.find_player_id(login)
            except Exception:
                log.warning("Could not fetch playerId after register", exc_info=True)
            if player_id:
                break
        return {"playerId": player_id, "username": login}

    async def find_player_id(self, login: str) -> str | None:
        """playerId of the player with exactly this login. The site only offers a "like" search."""
        page = 20
        for start in range(0, page * 10, page):
            data = await self._post(
                "global/api/UserApi/getPlayersForCurrentAgent",
                {
                    "start": start,
                    "limit": page,
                    "filter": {
                        "withoutTotalCount": {"action": "=", "value": True},
                        "userName": {"action": "like", "value": login, "valueLabel": login},
                    },
                    "isNextPage": False,
                },
            )
            result = data.get("result")
            records = (result.get("records") if isinstance(result, dict) else None) or []
            for p in records:
                if str(p.get("username") or "").casefold() == login.casefold() and p.get("playerId"):
                    return str(p["playerId"])
            if len(records) < page:
                break
        return None

    async def get_player_balance(self, player_id: str) -> list[dict]:
        """Return list of balance objects for the player."""
        data = await self._post("global/api/UserApi/getPlayerBalanceById", {"playerId": str(player_id)})
        result = data.get("result")
        if result is False or result is None:
            return []
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            return [result]
        return []

    async def get_player_usd_cents(self, player_id: str) -> int | None:
        """The player's USD balance in cents, or None if they have no USD wallet."""
        for row in await self.get_player_balance(player_id):
            if row.get("currencyCode") == CURRENCY:
                return int(Decimal(str(row.get("balance") or 0)) * 100)
        return None

    async def _move_money(self, path: str, player_id: str, amount: float, comment: str) -> dict:
        try:
            await self._valid_token()
        except Exception as exc:  # no money request was sent yet, so this is a definite failure
            raise AgentAPIError(f"Agent sign-in failed: {exc}") from exc
        body = {
            "amount": amount,
            "comment": comment,
            "playerId": str(player_id),
            "currencyCode": CURRENCY,
            "currency": CURRENCY,
            "moneyStatus": 5,
        }
        data = await self._post(path, body)
        result = data.get("result")
        if result is False:
            raise AgentAPIError(self._err_msg(data), raw=data)
        if not isinstance(result, dict):  # not the documented success answer: we can't tell what happened
            raise AgentAPIError("Unexpected answer from the site", 502, data)
        return result

    async def deposit_to_player(self, player_id: str, amount: float, comment: str = "bot deposit") -> dict:
        return await self._move_money("global/api/UserApi/depositToPlayer", player_id, abs(amount), comment)

    async def withdraw_from_player(self, player_id: str, amount: float, comment: str = "bot withdraw") -> dict:
        # The API wants a NEGATIVE amount here.
        return await self._move_money("global/api/UserApi/withdrawFromPlayer", player_id, -abs(amount), comment)

    async def get_agent_wallets(self) -> list[dict]:
        data = await self._post("global/api/UserApi/getAgentAllWallets", {})
        result = data.get("result")
        return result if isinstance(result, list) else []


# Singleton used by handlers
agent_api = AgentAPI()
