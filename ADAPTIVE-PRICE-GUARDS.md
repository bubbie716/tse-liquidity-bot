# Adaptive price guards

The DemocracyCraft simulator bot now uses a movable anchor in addition to its existing rolling price collar. The original ET-day anchor is retained in SQLite as a baseline; the active anchor stays within a bounded distance of it. Both existing collars must still allow an order price, including inventory acquisition and lock-shift orders.

## Default behavior

- Trigger: the current exchange reference is outside the active anchor band.
- Evidence: at least 120 seconds of uninterrupted, successful snapshots and three separate metadata reads. Normally both an external bid and ask are required. The narrowly scoped TXX.3 one-sided and reference-only recovery exceptions below also apply. Entire price levels containing the bot's own working/pending orders are excluded from evidence because depth and orders are not read atomically. For normal two-sided evidence, the external spread must be at most 2% of midpoint and midpoint must agree with the reference within 1% (TXX.3: 1.5%). During confirmation, the reference and supporting price evidence may vary at most 0.5% from their initial values.
- No adaptation during active bidding-war cooldowns, market/maintenance pauses, global stop/liquidation, unresolved write journal or accepted seed/lock IOC reconciliation. Errors, missing data and excessively long snapshot gaps restart confirmation. No extra API calls.
- A normal successful confirmation moves the active anchor toward the current reference by no more than 5% of the previous active anchor. The TXX.3 reference-only exception can move by up to 10% per confirmation. A larger move may take multiple rounds; each round starts fresh confirmation. The candidate reference and active anchor must be within 25% of the original daily anchor for futures or 10% for bonds. These are anchor drift caps, not guarantees of P&L or bounds on all market prices.
- Confirmed anchors persist across restarts, but incomplete confirmation evidence does not. Anchors reset for the new ET day using existing metadata behavior. A dated manual reference override pins the anchor for its specified day: automatic adjustment does not override that explicit instruction.
- Existing cash, exposure, projected futures position, chase, short selling and no-self-cross controls remain in place. This does not force inventory liquidation or guarantee continuous tenure. If the exchange reference is stale, the bot cannot establish a new anchor. A one-sided or dysfunctional TXX.3 book provides weaker evidence and relies on sustained fresh reference metadata alone; the reference is market-derived, not an independent fair-value estimate, and stable artificial prices may still satisfy the conditions.
- /book displays opening anchor, active band, current reference, confirmation progress or blocking reason and effective eligible price band. /config shows adaptation settings, and a confirmed shift is logged once.

## TXX.3 one-sided confirmation

Enabled by default for the selected futures instrument only. When the reference is outside the active band, the raw book contains exactly one side, and the bot has no working/pending orders on the instrument, the remaining external best quote can corroborate the fresh reference. The quote and reference must agree within 1% (or the configured tighter threshold), remain within 0.5% of their initial values (or the configured tighter stability threshold), and persist for at least 120 seconds with three distinct fresh reference reads. Switching evidence type/side, snapshot gaps, price movement beyond the threshold or stale/disagreeing data restart confirmation. No extra API calls, no synthetic opposing quotes and no relaxation of either collar, maximum anchor step, daily drift cap, or inventory limits. The anchor moves toward the exchange reference, never the observed quote. Bonds still require a two-sided external book. An observed quote and a market-derived reference can still be influenced by the same market participants; this does not establish independent fair value or guarantee fills/tenure.

## TXX.3 reference-only recovery

Enabled by default for TXX.3 only. If the fresh reference is outside the active anchor band, there are no working/pending TXX.3 orders, and a valid two-sided external book both has a spread above the configured maximum and a midpoint that disagrees with the reference, the bot may confirm against the reference alone. The reference must remain within 0.5% of its initial value for at least 120 seconds and three distinct metadata reads. Each move is capped at 10% of the prior active anchor and the existing 25% total drift cap and both price collars still apply. This path lets the bot recover from a stale anchor when the external book is both too wide and inconsistent to corroborate a new price; it never uses that wide book to set the anchor or crosses the displayed bid. Confirmation restarts on stale metadata, a snapshot gap, reference movement, chase cooldown, or any working/pending TXX.3 order. Once bands overlap, an ASK may post at the eligible upper edge when it remains above the best bid, and the BID remains subject to the same collar and no-cross checks.

## Deployment and control

Existing server config is preserved by the GitHub deployment workflow. Missing adaptive keys are filled in automatically. No manual configuration or installation is required. Existing explicitly pinned overrides still apply.

To return to the previous fixed-band behavior, set `"adaptive_price_enabled": false` in the production config and restart through the normal deployment process. Other defaults:

```json
{
  "adaptive_price_enabled": true,
  "adaptive_futures_one_sided_enabled": true,
  "adaptive_futures_reference_only_enabled": true,
  "adaptive_futures_reference_only_step_limit": "0.10",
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
