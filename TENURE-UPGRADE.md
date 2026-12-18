# Tenure-aware upgrade (December 18, 2026)

This is a source update for the existing private GitHub repository and its TRIGKEY deployment. It does not contain your production config, .env, account data, SQLite files, tokens or virtual environment. The installed service and deployment workflow are unchanged.

## Deploy

The production deployment intentionally **does not overwrite config.json**. On the TRIGKEY, as the user running the bot, set the new live configuration before pushing the updated source to main. This command backs up the existing config and preserves all unrelated values:

```bash
cd ~/tse-liquidity-bot
cp -p config.json "config.json.pre-tenure-$(date +%Y%m%d-%H%M%S)"
python3 - <<'PY'
import json
from pathlib import Path
p = Path("config.json")
c = json.loads(p.read_text())
c.update({
    "poll_seconds": 0.5,
    "bond_symbols": ["FRB27_06", "FRB27_07", "TSEGS_S1"],
    "tenure_repost_enabled": True,
    "tenure_poll_seconds": 5,
    "tenure_stall_seconds": 20,
    "tenure_max_age_seconds": 15,
    "repost_cooldown_seconds": 30,
    "repost_daily_limit": 240,
    "lock_shift_enabled": True,
    "lock_shift_daily_limit": 21,
    "lock_shift_cooldown_seconds": 60,
    "lock_shift_max_position": 5
})
tmp = p.with_name("config.json.new")
tmp.write_text(json.dumps(c, indent=2) + "\n")
tmp.chmod(p.stat().st_mode & 0o777)
tmp.replace(p)
PY
```

The existing bot reads config only at startup. This does not restart it. If you want a monitoring/repost-only deployment, set `lock_shift_enabled` to false. An existing config without that field defaults to false so upgrading the source alone never silently enables active taking.

On the Mac, unzip the new repository bundle into a temporary folder and copy its source over your existing Git clone (replace same-name files, preserve .git). Do not copy anything into live data/ or submit production secrets. In the existing clone:

```bash
git status
git add tsebot tests config.json README.md TENURE-UPGRADE.md
git diff --cached --stat
git commit -m "Add tenure-aware quoting and bounded lock shifts"
git push origin main
```

The existing GitHub workflow tests and deploys it. Once the workflow passes, Discord /status should report the 0.5s target and 0/21 (enabled) unless prior attempts already exist. /book displays the current snapshot and credited-tenure observations. /payouts is grouped by ET date. Watch the first few actions, check actual balance/positions/credits against the TSE website, and use /stop if anything disagrees.

## Behavior

- Independently fetch the authenticated cumulative daily tenure endpoint every 5 seconds; no Discord delivery or bounty HTTP call is awaited by the regular quote loop. No WebSocket assumptions.
- Observe the same open id/price in the book, with fresh official samples. A tie with no increasing credited time for at least 20 seconds is a candidate for a repost. Unique best orders are not canceled just because credit stalls. Missing rows, disabled program, stale samples, daily reset, unconfirmed orders and changing prices are not proof of a stall.
- Cancel the tied managed quote, wait for the next reconciled snapshot, then let normal passive quoting recreate it. Test recovery using at least two fresh samples after the new ID becomes visible. Log a recovery only on an actual positive credited-time delta; this indicates credit resumed, not proof of causality or priority. Cap at 240 repost attempts per side per ET day, minimum 30 seconds between attempts on that side, persisted in SQLite.
- Optional lock-shift exclusively on TXX.3 when a same-price repost subsequently stalls. A one-tick spread, exactly one remaining competing contract at the challenged top, valid reference collar, adequate cash, and risk/position checks must all hold. Cancel both owned futures quotes first (briefly gives up both queues) to prevent self-crossing. Abort if quotes did not cancel cleanly, price/competitor quantity/position/credit changes or data becomes stale. Re-fetch book and account state before sending a one-contract limit IOC. Never sweep larger competing depth. Either side may be targeted, but the combined daily attempt cap is **21**. There is a 60-second cooldown. The active-taking projected absolute position cap is 5 contracts (may reduce a larger position); normal passive quoting retains its existing risk limits. Takes can fill at the limit or better; there is no guarantee of a fill at all.
- Count attempted submissions before writing; rejected or uncertain requests conservatively consume an attempt. SQLite counters survive reboot and reset by ET date. Reconcile accepted IOC status and actual signed position before resuming passive quotes on TXX.3. Unknown write outcomes retain the existing write-ahead journal protection and require review. Normal asynchronous acknowledgement delay no longer counts as an outright cycle failure for its first 30 seconds.
- R$10,000 gross exposure budget, R$2,500 per-market cap, R$100 cash reserve and reference collar are unchanged. Auto-start and daily ET maintenance are unchanged. All ordinary logs remain asynchronously queued.
- Display actual rolling median snapshot/cycle latency, trading API median/p95, latest ET cycle time, and lock-shift usage in /status. Target cadence is not a promise: network and server latency can dominate.
- /book shows prices, aggregate depth, approximate competing quantity (top quantity less our matching visible quantity), and latest credit observation. It cannot show exact queue position because the public book is aggregated.
- /payouts lists the latest available selected-instrument payout records, deduplicated by payout ID, with daily and returned-record totals (not lifetime earnings).
- Paper mode never executes authenticated repost/lock-shift actions and cannot validate actual queue/credit behavior. The tests use simulated API responses, not a live account.

## Assumptions and limitations

The bot uses the existing known TSE endpoints and the user-supplied snapshots of the official daily cumulative tenure fields. The exchange refresh timing and real FIFO/tie-break implementation are not verified by these simulated tests. A slow or batched official feed could delay stall detection or cause an unnecessary repost; tune the stall interval accordingly. Exact lock shift behavior from a competing bot cannot be independently verified. Lock shifts are actual trades, may incur fees, accumulate genuine inventory, give up existing queue priority, or fail to improve bounty tenure. The cap is intentionally counted by attempted submissions, not only by successful fills. One more attempt than another trader is not a guarantee of winning. No live exchange writes were sent during development. 
