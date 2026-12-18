# Price protection upgrade

The existing service and deployment workflow are retained. This release is for the
DemocracyCraft simulated exchange only. No real exchange orders were submitted in testing.

## What's new
- The fourth aggressive reprice of a symbol/side within 20 seconds is blocked.
  The side enters a 60-second cooldown. A valid, non-crossing and affordable
  existing quote may stay; otherwise it is cancelled. Reposts on that side and
  all new seed/lock-shift IOCs on that instrument are inhibited during cooldown.
  The other markets can keep quoting. Cooldown state is persisted in SQLite.
- A fixed daily reference and price band (default ±2.5%) limits price escalation
  even when the exchange's reference rises. The anchor is the first valid
  metadata observation of that ET day, unless a dated override is provided.
  It is retained across process restarts. All quotes and active orders are
  limited by the intersection of this band and their rolling collar. A new ET
  day captures a new anchor; no automatic intraday expansion.
- Optional per-symbol `daily_price_collars` and `bond_seed_collars` maps; the
  acquisition collar remains ±2.5% by default. Neither seed nor lock-shift
  bypasses the fixed band. If the market is outside the band, the bot can stop
  quoting one or both sides; there is no guarantee of continuous bounty credit.
- Official tenure target polling changes from 5 to 3 seconds, stall detection
  from 20 to 12 seconds, keeping the 30-second repost and 60-second lock-shift
  cooldowns. The daily lock-shift attempt limit remains 21. Credit is measured
  from changes in official cumulative totals, not a literal zero threshold.
- Known acknowledged orders that briefly return HTTP 404 remain pending, not
  assumed cancelled or failed, for up to 30 seconds. Beyond that, existing
  failure handling applies; unknown writes still block trading until reviewed.
- Owner-only `/pause instrument:TSEGS_S1` cancels only the bot-managed orders on
  that instrument, and stores the pause in the database. `/resume instrument:TSEGS_S1`
  verifies cancellation before clearing the individual pause. It does not override
  global stop, maintenance, or price protections. If cancellation is not fully
  verified, check the exchange; never assume execution stopped from quiet logs alone.
- `/config` is grouped and readable; `/book` shows daily anchor/band and cooldown;
  `/status` shows individually paused instruments and chase cooldowns.
  `/payouts` retains the grouped official payout display. Repost recovery deltas
  display two decimals. Lock-shift blocks report reasons without repeated
  identical messages every cycle.

## Deploy (existing GitHub Actions setup)

**1. First stop the old bot if it is still chasing.** Use Discord `/stop` and
verify that managed orders are gone. The service's next deploy will restart
and auto-start according to your existing live service flags. Do not restart
the old bot simply to apply config changes.

**2. On TRIGKEY**, update the existing private config in place. GitHub deployment
deliberately preserves the production config. The date-specific override below
uses the earlier R$116.11 reference displayed in the Dec 18, 2026 read-only check,
rather than the inflated R$122+ price following the bidding war. It gives a
TSEGS_S1 daily band of R$113.21–119.01, subject also to the rolling collar.
Only set this override for that ET date; the script skips it on other dates.

```bash
cd ~/tse-liquidity-bot
cp -p config.json "config.json.backup.$(date +%Y%m%d-%H%M%S)"
.venv/bin/python - <<'PY'
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
p = Path("config.json")
c = json.loads(p.read_text())
c.update(tenure_poll_seconds=3, tenure_stall_seconds=12,
         daily_price_collar="0.025", chase_move_limit=4,
         chase_window_seconds=20, chase_cooldown_seconds=60)
c.setdefault("daily_price_collars", {})
c.setdefault("bond_seed_collars", {})
c.setdefault("daily_reference_overrides", {})
if datetime.now(ZoneInfo("America/New_York")).date().isoformat() == "2026-12-18":
    c["daily_reference_overrides"]["TSEGS_S1"] = {
        "et_date": "2026-12-18", "reference": "116.11"
    }
tmp = p.with_name("config.json.tmp")
tmp.write_text(json.dumps(c, indent=2) + "\n")
tmp.chmod(p.stat().st_mode & 0o777)
tmp.replace(p)
print("Configuration updated. Do not restart old code; deploy the upgrade.")
PY
```

Your R$10k budget, 0.5-second book target, enabled lock shifts, 21 daily attempts,
and other existing settings are preserved by this command. If the date is no
longer Dec 18, inspect the reference before resuming the bond; a new anchor can
otherwise capture an already-inflated market.

**3. On the Mac**, extract the ZIP to a separate directory, copy the new
`tsebot/`, `tests/`, `config.json`, `README.md` and `GUARD-UPGRADE.md` into
your existing GitHub clone (`~/Downloads/tse-liquidity-bot-repo`), replacing
matching source files. Do not replace the clone's hidden `.git` directory,
local credentials, or production database. Then:

```bash
cd ~/Downloads/tse-liquidity-bot-repo
git add tsebot tests config.json README.md GUARD-UPGRADE.md
git diff --cached --stat
git commit -m "Add price chase protection and improve bot controls"
git push
```

Check the Actions job and the Discord online message. Then use `/status`,
`/book`, and `/config` to verify the running settings. The new code does
not change systemd's autostart configuration or recreate the runner.

## Limits
The exchange currently exposes only aggregate depth, so the bot cannot identify
Meridian's individual quotes or guarantee that reposting improves its priority.
A fixed band is an explicit trading constraint, not a guarantee against losses.
A bond purchased for inventory may still fill at an unfavorable subsequent ask;
the upgrade limits chasing and the prices of acquisition, but does not guarantee
profitable buy/sell pairs. Existing positions are not automatically closed.
The test suite uses simulated API responses; live exchange behavior and network
latencies still need to be observed after deployment.
