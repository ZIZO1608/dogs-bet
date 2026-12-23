# Dogs Bet 🐶 — Telegram Bot

Wolf-style deposit / account bot for the Dogs Bet platform.

## Features

- Language picker (AR / EN)
- Terms of use (no balance flipping, permanent ban)
- Optional force-join channels
- **Main menu** (same structure as Wolf Official):
  - Create Dogs account
  - Top up bot balance (ShamCash / Crypto / Visa)
  - Withdraw bot balance
  - Bot & site balances
  - Contact support
  - Terms | Our channels
  - Offers | Referrals
  - Gift code
  - Platform website
- Ledger-based wallet (safe, no double credits)
- Wallet history, and a confirm step before every withdrawal
- Gift codes with one-tap links (`t.me/<bot>?start=gift_CODE`)
- Site ⇄ bot transfers through the Agent API, with an admin check when the site does not confirm
- Daily report, daily database backup, and reminders for requests that wait too long
- Referral rewards: % of a friend's first top-up, with a cap (off until an admin sets it)
- Admin panel: approve/reject deposits & withdrawals, stats, gift codes, offers text, referral reward,
  broadcast, SYP rate, payment methods (details, QR, minimum)
- Ready for Agent API integration (registerPlayer, depositToPlayer, …)

## Money safety

Balance is never a stored number — it is the sum of ledger entries.
Unique constraints prevent reused transaction IDs and double approvals.

## Setup

1. Create bot with @BotFather → copy token
2. Get your Telegram ID from @userinfobot
3. Copy env:

```bash
cp .env.example .env
# fill BOT_TOKEN, ADMIN_IDS, etc.
```

4. Run:

```bash
# Local (SQLite)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app

# Docker
docker compose up -d --build
```

## Deploy on Coolify

1. **Back up the database first** if the bot is already live. In the Coolify terminal of the bot, find it with
   `find /bot -name "dogs_bet.db*"` and copy every file it lists (`.db`, `-wal`, `-shm`) somewhere safe.
2. Use the **Docker Compose** build pack with `/docker-compose.yml`. It already has the `bot_data` volume.
   With the Dockerfile build pack, add a persistent volume mounted at `/bot/data` yourself.
3. Set `BOT_TOKEN`, `ADMIN_IDS` and the rest under Environment Variables. Only the web panel needs a domain (see below).
4. Run only **one** copy of the bot. Two copies with the same token fight over updates (`TelegramConflictError`).
5. Deploy, then look for `Dogs Bet is running` in the logs and check a known balance in `/admin` → Find user.

## Environment

| Variable | Description |
|----------|-------------|
| `BOT_TOKEN` | From BotFather |
| `ADMIN_IDS` | Comma-separated Telegram IDs |
| `STORE_NAME` | Default: Dogs Bet |
| `SUPPORT_USERNAME` | Without @ |
| `REQUIRED_CHANNELS` | Leave empty for now |
| `PLATFORM_WEBSITE` | Optional link |
| `DATABASE_URL` | Auto-set in Docker |
| `AGENT_API_BASE_URL`, `AGENT_USERNAME`, `AGENT_PASSWORD` | Site connection. Test it with `/admin` → Site connection |
| `OWNER_PASSWORD` | Turns on the web panel (user `owner`, port 8000). At least 10 characters |
| `REPORT_HOUR` | Local hour (UTC+3) for the daily report and backup. Default 9 |
| `REMINDER_MINUTES` | Remind admins about requests older than this. Default 15, 0 = off |
| `BACKUP_TO_TELEGRAM` | `true` also sends the daily backup to every admin. Default false: backups hold site passwords |

## Web panel

The panel runs inside the bot and uses the same database, so changes apply right away.

1. Set `OWNER_PASSWORD` (10+ characters). Without it the panel stays off and the bot runs normally.
2. In Coolify, point the panel's domain at this app, port `8000`, with `https://`. The old app built from the `panel`
   branch must be stopped first, because a domain can only point at one app.
3. Log in as `owner`. Approve or reject top-ups and withdrawals under Requests. Create cashiers in the panel; they only see prices, limits and the withdrawal fee.

Limits are in USD. A withdrawal fee of 10% on $100 means the user's wallet pays $100 and you send $90.

## Site connection

- Give the bot **its own agent login**. The site allows one active login per agent, so another app using the same
  one keeps signing the bot out.
- The agent needs permission for `registerPlayer`, `getPlayersForCurrentAgent`, `depositToPlayer`,
  `withdrawFromPlayer`, `getPlayerBalanceById` and `getAgentAllWallets`.
- Only USD wallets are used.
- Accounts created before the API was connected have no player ID. Link them from `/admin` → Find user.

## Backups

The last 7 daily copies are in `/bot/data/backups`. They are on the same volume as the live database, so download one
regularly with `/admin` → Send me a backup. To restore: stop the bot, unzip the file over `/bot/data/dogs_bet.db`,
delete `dogs_bet.db-wal` and `dogs_bet.db-shm`, and start it again.

## Project layout

```
app/
  __main__.py      entry point
  config.py        settings
  models.py        users, ledger, deposits, withdrawals, gifts, platform accounts
  services/        pure money logic
  handlers/        start, menu, topup, withdraw, admin
  i18n.py          AR + EN texts
```

## Next steps

1. Fill payment method details from `/admin`
2. Create gift codes from `/admin` → Gift codes
3. Connect the Agent API and check it with `/admin` → Site connection
