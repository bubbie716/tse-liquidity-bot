# Adaptive price guards

The DemocracyCraft simulator bot now uses a movable anchor in addition to its existing rolling price collar. The original ET-day anchor is retained in SQLite as a baseline; the active anchor stays within a bounded distance of it. Both existing collars must still allow an order price, including inventory acquisition and lock-shift orders.

## Default behavior

- Trigger: the current exchange reference is outside the active anchor band.
- Evidence: at least 120 seconds of uninterrupted, successful snapshots and three separate metadata reads. Normally both an external bid and ask are required. The narrowly scoped TXX.3 recovery exception below also applies. Entire price levels containing the bot's own working/pending orders are excluded from evidence because depth and orders are not read atomically. The external spread must be at most 2% of midpoint; midpoint must agree with the reference within 1%. During confirmation, the midpoint and reference may each vary at most 0.5% from the candidate's initial values.
- No adaptation during active bidding-war cooldowns, market/maintenance pauses, global stop/liquidation, unresolved write journal or accepted seed/lock IOC reconciliation. Errors, missing data and excessively long snapshot gaps restart confirmation. No extra API calls.
- A successful confirmation moves the active anchor toward the current reference by no more than 5% of the previous active anchor. A large move may take multiple rounds; each round starts fresh confirmation. The candidate reference and active anchor must be within 25% of the original daily anchor for futures or 10% for bonds. These are anchor drift caps, not guarantees of P&L or bounds on all market prices.
- Confirmed anchors persist across restarts, but incomplete confirmation evidence does not. Anchors reset for the new ET day using existing metadata behavior. A dated manual reference override pins the anchor for its specified day: automatic adjustment does not override that explicit instruction.
- Existing cash, exposure, projected futures position, chase, short selling and no-self-cross controls remain in place. This does not force inventory liquidation or guarantee continuous tenure. If the exchange reference is stale or disagrees with the book, the bot cannot establish a new anchor. A one-sided book provides weaker evidence than a two-sided book. Both feeds are market-derived, not independent fair-value estimates; stable artificial prices may still satisfy the conditions.
- /book displays opening anchor, active band, current reference, confirmation progress or blocking reason and effective eligible price band. /config shows adaptation settings, and a confirmed shift is logged once.

## TXX.3 one-sided confirmation

Enabled by default for the selected futures instrument only. When the reference is outside the active band, the raw book contains exactly one side, and the bot has no working/pending orders on the instrument, the remaining external best quote can corroborate the fresh reference. The quote and reference must agree within 1% (or the configured tighter threshold), remain within 0.5% of their initial values (or the configured tighter stability threshold), and persist for at least 120 seconds with three distinct fresh reference reads. Switching evidence type/side, snapshot gaps, price movement beyond the threshold or stale/disagreeing data restart confirmation. No extra API calls, no synthetic opposing quotes and no relaxation of either collar, maximum anchor step, daily drift cap, or inventory limits. The anchor moves toward the exchange reference, never the observed quote. Bonds still require a two-sided external book. An observed quote and a market-derived reference can still be influenced by the same market participants; this does not establish independent fair value or guarantee fills/tenure.

## Deployment and control

Existing server config is preserved by the GitHub deployment workflow. Missing adaptive keys are filled in automatically. No manual configuration or installation is required. Existing explicitly pinned overrides still apply.

To return to the previous fixed-band behavior, set `"adaptive_price_enabled": false` in the production config and restart through the normal deployment process. Other defaults:

```json
{
  "adaptive_price_enabled": true,
  "adaptive_futures_one_sided_enabled": true,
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
