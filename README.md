# TSE Liquidity Bounty Bot

A Python 3.11+ bot for the **in-game DemocracyCraft TSE**, using TXX.3 and active bonds only. No RMA or paid hosting dependency. The public market API was checked on December 17, 2026; private routes and order mutations require your own TSE key and still need an authenticated smoke test.

## Strategy

- Discover TXX.3 using its futures UUID, tick and contract size; discover the three selected active bonds (FRB27_06, FRB27_07, TSEGS_S1) with valid traded reference prices. An empty bond list from the earlier version now defaults to those three.
- Quote one unit per side. Improve the best external price by one tick when possible without crossing. If the external ask is beyond the eligible band, a safe in-band ask may post at the upper edge, but only when it remains above the best bid. If the external TXX.3 bid is below its eligible band, a safe bid may post at the lower edge when it remains strictly below the best ask; all inventory and risk limits still apply. TXX.3 can recover a stranded anchor from stable fresh reference data when the external spread is both unusably wide and materially inconsistent with the reference; this takes at least 120 seconds and three metadata reads. The optional, bounded TXX.3 lock-shift module can deliberately execute one IOC after a failed credit-recovery test; see TENURE-UPGRADE.md. Preserve a unique best quote; improve a tied quote only when there is a free tick. Actual FIFO priority is determined by TSE.
- No naked bond sell orders: by default seed one unit from the current ask with a capped IOC limit order and a 60-second cooldown; if no suitable ask exists, buy passively. Offer owned units for sale. Futures can quote both directions by default; cap **full contract notional**, not the 10% initial margin. No intentional borrowing.
- At most one managed order per side per instrument. Atomic price modification uses `expected_remaining_qty` and a fresh idempotency key, retaining the remaining quantity. Normal passive price controls do not intentionally cross the displayed book or another bot quote. Bond acquisition and enabled lock-shifts are bounded IOC exceptions.
- The manual `/exit_txx3` command has been removed. On startup, the bot clears any saved exit-only flag so that mode cannot re-arm and interfere with `/reconcile_txx3`. Normal guarded quoting and passive inventory recovery remain available. `/cancel_txx3_exit` remains as a legacy cleanup command.
- Prioritize sides by historical 14-calendar-day bounty payout averages, with missing days treated as zero. This is historical, not a forecast. All affordable eligible sides are attempted. The payout history does not necessarily cover every day if the public API's 500-record limit truncates it.
- The new template targets **0.5 seconds**; existing production settings are preserved by deployment, with a one-time migration of the TXX.3 position cap to ±20. Later deployments preserve that local config. Books are fetched concurrently; order and inventory reconciliation, server latency, writes and backoff may make actual updates slower. Live credited standings refresh independently every 5 seconds by default; historical payouts refresh every 5 minutes.
- **Daily maintenance:** cancel managed quotes beginning 12:59 AM Eastern, pause new exchange polling and order submissions from 1:00 to 2:00 AM Eastern, then verify cancellation, balances and positions before restoring the previous running mode. A manual /stop prevents scheduled auto-resume. Startup during maintenance defers authenticated checks until reopening. Uses America/New_York (EST/EDT); the time zone and schedule are configurable. In-flight requests may still time out if maintenance begins during a slow request.
- The 10,000-dollar bankroll is a hard configured exposure ceiling, with a 2,500-dollar per-instrument default and 100-dollar available-cash reserve. Bounty proceeds are not used to raise the ceiling automatically. Positions and order prices count toward this estimate; mark movements or asynchronous fills can temporarily exceed the cap before the next cycle. Use an otherwise empty dedicated TSE account.
- References refresh every minute: latest hourly futures candle close, bond last price. A +/-2.5% collar prevents chasing prices excessively far from those references. The bond tick defaults to 0.01 based on displayed book precision; confirm exchange validation before live use. Bond accrued interest is included in cash/exposure estimates.

These are estimates, not exchange guarantees. A TSE GTC limit order can fill immediately if the market changes before the request arrives; the documented create API does not provide a post-only field. Holding a best price is not proof of winning official tenure. Bounties are variable and can be zero.

## 1. Install on your TRIGKEY

Transfer this ZIP to your Ubuntu machine using Tailscale/SCP or another file transfer, then from your home directory:

```bash
sudo apt update
sudo apt install -y python3 python3-venv unzip
cd ~
unzip TSE-Liquidity-Bounty-Bot.zip
cd tse-liquidity-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

If you already extracted the ZIP, skip unzip. Never publish or send the contents of the filled .env.

## 2. Public market check and paper mode

No secret required:

```bash
python -m tsebot check
python -m unittest discover -s tests -v
python -m tsebot run
```

Paper mode starts automatically by default, reads real public books and adds **simulated** orders locally, never writes to TSE. It starts at 10,000; its synthetic fill rule only fills a resting quote when the displayed opposite price later strictly crosses it. Cash accounting uses full futures notional; simulated fills are **not** exchange fills, actual queue behavior, or margin accounting. Ctrl+C cancels all local paper orders and saves positions in data/paper.sqlite3. Real and paper databases are separate. Do not run two instances for the same account using different data directories.

## 3. Optional Discord controls

1. Open the Discord Developer Portal and create an application with a bot user.
2. Copy its bot token into .env on the TRIGKEY.
3. Enable Discord developer mode and copy your own Discord user ID and server ID.
4. Fill in DISCORD_OWNER_ID and DISCORD_GUILD_ID. Optionally add DISCORD_REPORT_CHANNEL_ID for a **private** reports channel.
5. Install the bot in your server with bot and applications.commands scopes. It needs only View Channel and Send Messages in the optional report channel; it does not need administrator access.
6. Start the process. Commands are guild-scoped and check the exact configured owner and server IDs; command replies are ephemeral. The private channel receives concise event-driven logs; no periodic dashboards or raw Discord diagnostics. Full terminal logs remain in journalctl.

If a TXX.3 order, IOC, or position remains unreconciled for 30 seconds, the private report channel sends one alert and pings the configured Discord owner. It rearms after the issue clears.

After the configured consecutive-cycle failure limit (3 by default), an automatic pause schedules a restart attempt after 60 seconds. Failed attempts retry after another minute. Manual `/stop` and `/emergency` clear the retry; unresolved write outcomes remain paused for manual reconciliation.

Commands:

| Command | Action |
|---|---|
| /start | Start quoting in the process's configured mode |
| /stop | Pause; cancel bot-managed orders, then check they are gone |
| /emergency | Same immediate pause/cancel verification as /stop |
| /reconcile_txx3 | Manually clear TXX.3-only ambiguity after checking TSE order history; enter the exact signed position and confirm review. Requires three stable position reads. During exit-IOC recovery, it can preserve one known one-lot reducing limit; the IOC and all other TXX.3 orders must be gone. Other markets are untouched. |
| /status | Mode, cash, last update, errors |
| /orders | Working orders |
| /book | Cached market/own quotes, aggregate rival depth, official-credit observations |
| /positions | Selected instrument inventory |
| /risk | Worst one-sided full notional exposure |
| /profit | NAV change since first snapshot (includes transfers, not isolated realized P&L) |
| /bounties | Local observed best-price minutes, not official FIFO tenure |
| /standings | Selected-market credited tenure and estimated bounty standings |
| /payouts | Recent official personal payouts, grouped by ET date and totaled (live only) |
| /opportunities | Rank historical side payouts |
| /config | Read active startup settings; edit config.json then restart |
| /liquidate | Cancel quotes and work passive inventory-reducing limits; not guaranteed to fill |
| /cancel_txx3_exit | Clear legacy exit-only mode if present |

## 4. Authenticate without trading

Use a dedicated TSE account containing no other working orders, and fund it with the agreed 10,000 in-game dollars. In .env, add TSE_API_KEY with read and appropriate trade permissions; explicitly enable futures permissions on TSE if not already enabled.

```bash
python -m tsebot check --live --show-positions-schema
```

This only makes GET calls. Confirm the available balance, selected holdings, futures position schema and permissions. Do not paste account data or credentials publicly. TSE's futures routes were supplied by the user, but its private futures-position response is absent from its published OpenAPI. The bot accepts explicit signed quantities or quantity + long/short direction. It **fails closed** when that shape is ambiguous. If the check reports an unrecognized shape, inspect the locally displayed JSON and update signed_futures_qty in tsebot/api.py; do not activate live quoting until normalized positions are correct.

Confirm at least one quantity is eligible for this bounty and that the default bond tick and limit prices are valid. The OpenAPI specifies POST /orders, PATCH /orders/{order_id}, DELETE /orders/{order_id} and X-API-Key. The live order response IDs and asynchronous acceptance have been tested with a mock but not your key.

## 5. Live mode

With Discord:

```bash
python -m tsebot run --live
```

Live starts **paused** after cancelling any previously managed working orders; send /start from your owner account. Without Discord, explicitly opt in:

```bash
python -m tsebot run --live --autostart
```

Watch the first quotes on TSE and verify both prices and quantities, maker status, actual tenure, and the first futures fill's normalized signed position. Before unattended use, test a cancel/replace on each instrument type, confirm the returned new order ID, then stop and confirm that no bot orders remain. The bot never auto-grants permissions.

A separate SQLite journal records bot-owned IDs and every create/replace request before submission, with idempotency keys. The bot stops rather than guessing if a mutating request has an uncertain outcome. It does not cancel pre-existing manual orders. If any unmanaged order is detected, it refuses to quote. Public book/snapshot failures back off and eventually pause quoting.

If a mutation times out or gives an unknown acknowledgment:
- Stop the bot and verify every open order in the actual TSE account. Cancel or otherwise resolve unknown orders directly on TSE.
- Check positions and balances for any fill.
- Run `python -m tsebot reconcile --live --confirm` only after manually confirming no open orders or unknown pending requests remain.
- Restart and explicitly arm. Reconciliation does not erase position risk or history.

**Important:** Except during the scheduled offline window, Ctrl+C and /stop attempt to cancel managed orders and verify the result. GTC orders reside on TSE and may survive a power failure, crash, or network outage. If cancellation is reported as incomplete, cancel them manually on the exchange. A network outage cannot be made risk-free by local code.

## 6. Run it on boot

The supplied deployment service is a **user** systemd service and assumes the extracted project is at ~/tse-liquidity-bot. It defaults to paper mode. After testing, change ExecStart in your copied service file to append `--live` (paused, Discord-controlled) or `--live --autostart` (deliberately unattended).

```bash
mkdir -p ~/.config/systemd/user
cp deploy/tse-liquidity.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tse-liquidity.service
sudo loginctl enable-linger "$USER"
journalctl --user -u tse-liquidity.service -f
```

Stop: `systemctl --user stop tse-liquidity.service`. Confirm actual open orders after stopping.

## GitHub automatic deployments

See [GITHUB-DEPLOY.md](GITHUB-DEPLOY.md) for the private-repository workflow, TRIGKEY runner setup, deployment checks and rollback behavior. The existing systemd service stays installed and its .env, config and SQLite data remain local.

## API references

- Public OpenAPI: https://market.installe.us/openapi.json
- Base URL: https://market.installe.us/api/v1
- Public futures metadata, candles, books and authenticated futures positions are as supplied in the user brief.
- Public bonds, bond books, public winners/leaderboard and private /liquidity-bounty/me and /liquidity-bounty/me/today are in the published schema.

## Project structure

- tsebot/model.py — strict normalization, Decimal quote calculation and notional risk.
- tsebot/api.py — public/auth HTTP client, TSE endpoint adapters.
- tsebot/engine.py — quote loop, paper simulation, risk, order reconciliation and payouts.
- tsebot/store.py — persistent SQLite state and mutation journal.
- tsebot/discord_control.py — owner-only slash commands and formatted live notifications.
- tsebot/__main__.py — CLI, configuration, process locking, shutdown.
- tests/test_bot.py — offline mocked-exchange and pricing tests.

## Price protection update

See [GUARD-UPGRADE.md](GUARD-UPGRADE.md) for the original price protection and bidding-war cooldown, per-instrument pause/resume, and upgrade history. The anchor is now adaptive by default: see [ADAPTIVE-PRICE-GUARDS.md](ADAPTIVE-PRICE-GUARDS.md) for confirmation criteria, limits and rollback.

## Futures inventory update

See [INVENTORY-UPGRADE.md](INVENTORY-UPGRADE.md) for the default twenty-contract projected futures position limit, credit diagnostics and reconciliation behavior.

## Inventory recovery and missing-credit cross-check

See [INVENTORY-RECOVERY.md](INVENTORY-RECOVERY.md) for the automatic one-contract passive recovery path for excess TXX inventory, the legacy TSEGS pin release, and the read-only public leaderboard diagnostics.

## Bond buffer & hysteresis update

See [BOND-BUFFER.md](BOND-BUFFER.md) for cap-triggered futures recovery to ±2, three-unit bond acquisition targets and the acquisition-price/rapid-turnover detectors. This supersedes the earlier one-unit seed target and recovery-at-excess-only behavior.

