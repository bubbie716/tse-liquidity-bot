# Bond inventory buffer and churn protection

Simulation-only TSE bot update.

## Futures recovery with hysteresis

The default hard position cap remains ±5 contracts. At a synchronized confirmed position of either +5 or -5 (or beyond), the bot now latches recovery in the reducing direction and continues until +2 or -2, respectively. The latch persists in SQLite across restarts and pauses; it is not released at +4 or -4. It clears on a confirmed position at/below the inner target (including manual position changes). Normal market-making price protections then apply. Existing recovery path: one passive GTC contract, directional reference band, 30-second mutation cooldown, fresh synchronized position, cancellation verification, no new lock shift during recovery. No forced market liquidation.

## Three-unit bond target

Each selected bond has a soft target of three units. When below target the bot may acquire one unit at a time via the existing price-capped IOC limit (not an unrestricted market order), subject to the existing 60-second retry interval, observed external ask, ordinary acquisition bands, chase protection, cash/exposure and position/order validation. It never intentionally buys its own ask. It reconciles confirmed IOC fill quantity against the previous inventory before releasing the symbol to normal quoting or another acquisition. This is a target, not a hard inventory cap: ordinary passive bids remain available when eligible and can fill beyond three. Ineligible prices or a churn cooldown can leave inventory below target.

## Anti-churn detectors

- After a confirmed automatic IOC acquisition, record the clean execution price (or conservatively the submitted limit when the execution price is missing) plus one tick. For ordinary ASK quotes, intersect this floor with existing price bands; do not sell at a lower quote price to chase tenure. The highest confirmed seed floor is retained while inventory remains nonzero, even across restarts. No historical purchase cost is inferred for already-owned bonds. No fee, tax, accrued-interest or realized accounting guarantee is assumed; the floor is a gross clean-price guard.
- If a lower-priced external ask remains below the existing seed floor while inventory is positive, suspend further IOC acquisition rather than building an uncompetitive buffer. Passive quotes still follow ordinary protections. Explicit operator liquidation does not use the seed floor.
- If a net inventory drop **or timestamped confirmed managed sell fill** is observed within 180 seconds of a seed acquisition, pause further IOC acquisition for 300 seconds. A later qualifying sell can extend the cooldown. Confirmed fills can detect churn even if offsetting buys mask a net holdings change, while net position changes can also catch manual sales. The exchange does not supply counterparty identity; this is a turnover detector, not proof that another specific bot filled an order. Delayed/missing data may obscure some round trips. The cooldown persists across restarts; passive bids and eligible asks can continue.
- /book reports inventory versus target, seed ASK floor and acquisition cooldown, and /config reports all settings.

## Configuration

The deployment preserves the actual server config and credentials; new defaults fill in missing settings. New keys:

```json
{
  "inventory_recovery_target": 2,
  "bond_seed_target": 3,
  "bond_seed_guard_enabled": true,
  "bond_seed_min_exit_ticks": 1,
  "bond_seed_churn_window_seconds": 180,
  "bond_seed_churn_cooldown_seconds": 300
}
```

Existing settings are unchanged. The recovery target must be strictly smaller than the absolute cap. To disable automatic bond acquisitions entirely set `auto_seed_bonds` false; this preserves ordinary quoting and the acquisition floor. To turn off the cost/turnover guard set `bond_seed_guard_enabled` false (not recommended if churn remains an issue).
