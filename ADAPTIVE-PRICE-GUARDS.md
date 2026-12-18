# Adaptive price guards

The DemocracyCraft simulator bot now uses a movable anchor in addition to its existing rolling price collar. The original ET-day anchor is retained in SQLite as a baseline; the active anchor stays within a bounded distance of it. Both existing collars must still allow an order price, including inventory acquisition and lock-shift orders.

## Default behavior

- Trigger: the current exchange reference is outside the active anchor band.
- Evidence: at least 120 seconds of uninterrupted, successful snapshots and three separate metadata reads. Both an external bid and ask are required. Entire price levels containing the bot's own working/pending orders are excluded from evidence because depth and orders are not read atomically. The external spread must be at most 2% of midpoint; midpoint must agree with the reference within 1%. During confirmation, the midpoint and reference may each vary at most 0.5% from the candidate's initial values.
- No adaptation during active bidding-war cooldowns, market/maintenance pauses, global stop/liquidation, unresolved write journal or accepted seed/lock IOC reconciliation. Errors, missing data and excessively long snapshot gaps restart confirmation. No extra API calls.
- A successful confirmation moves the active anchor toward the current reference by no more than 5% of the previous active anchor. A large move may take multiple rounds; each round starts fresh confirmation. The candidate reference and active anchor must be within 25% of the original daily anchor for futures or 10% for bonds. These are anchor drift caps, not guarantees of P&L or bounds on all market prices.
- Confirmed anchors persist across restarts, but incomplete confirmation evidence does not. Anchors reset for the new ET day using existing metadata behavior. A dated manual reference override pins the anchor for its specified day: automatic adjustment does not override that explicit instruction.
- Existing cash, exposure, projected futures position, chase, short selling and no-self-cross controls remain in place. This does not force inventory liquidation or guarantee continuous tenure. If the market is one-sided or the exchange reference is stale/disagrees with the book, the bot cannot reliably establish a new reference. Both feeds are market-derived, not independent fair-value estimates; stable artificial prices may still satisfy the conditions.
- /book displays opening anchor, active band, current reference, confirmation progress or blocking reason and effective eligible price band. /config shows adaptation settings, and a confirmed shift is logged once.

## Deployment and control

Existing server config is preserved by the GitHub deployment workflow. Missing adaptive keys are filled in automatically. No manual configuration or installation is required. Existing explicitly pinned overrides still apply.

To return to the previous fixed-band behavior, set `"adaptive_price_enabled": false` in the production config and restart through the normal deployment process. Other defaults:

```json
{
  "adaptive_price_enabled": true,
  "adaptive_confirm_seconds": 120,
  "adaptive_step_limit": "0.05",
  "adaptive_futures_max_drift": "0.25",
  "adaptive_bond_max_drift": "0.10",
  "adaptive_stability": "0.005",
  "adaptive_max_spread": "0.02",
  "adaptive_reference_agreement": "0.01"
}
```

Tests use mocked markets and never send actual exchange orders. Use /book, /status and /positions after deployment to confirm the live configuration and monitor quote eligibility.
