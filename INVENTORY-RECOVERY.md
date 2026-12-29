# Inventory recovery and credit diagnostics

This update is for the DemocracyCraft TSE simulator bot. No live exchange orders were sent by tests.

## TXX.3 excess inventory

The default automatic recovery mode operates only in normal quoting mode when a confirmed net futures position reaches or exceeds the configured absolute limit (default twenty contracts). It blocks ordinary futures quoting and new lock shifts while at the cap; other instruments continue normally. Already accepted lock IOCs are checked against TSE's active-order snapshot first. The latest TSE position snapshot determines recovery direction and size. Risk-increasing, duplicate or oversized working orders are cancelled before a recovery quote can be submitted.

- One contract, on the position-reducing side only, as a passive GTC limit relative to the current book. Require displayed opposing liquidity, fresh metadata and snapshot, uncrossed book and synchronized position. Never knowingly cross the opposing price. No IOC or market-order liquidation; a book race can still make a limit marketable at its bounded price.
- The narrow recovery-only exception to the opening anchor uses a directional rolling reference band: at most 2.5% adverse to the exchange reference (also bounded by the ordinary rolling collar) and 5% favorable. For longs, sell at or above the lower bound and below the upper bound; for shorts, buy within the mirror bounds. Final submission separately rechecks the reduction direction, one-contract quantity, TSE-reported position, active TSE orders, price, cash/exposure, operator pause and cooldown. Reference is market-derived, not a guarantee of fair value.
- Retain a valid best quote rather than repeatedly reposting or chasing. At most one new/replace attempt every 30 seconds, persist the cooldown across restart. Existing chase cooldowns apply. Cancellations remain available. Recovery is not a forced sale, and there is no guarantee of a fill.
- Stop the recovery exception at the normal position limit; normal quoting/price protections then apply. TSE position snapshots determine when the recovery exception ends; reads are not atomic with orders or fills, so a delayed snapshot can still temporarily lag.
- Example from the supplied TXX snapshot: opening 69.40, current reference 52.09, position +21 and best bid 54.50. Ordinary band has no intersection; recovery ASK band is 50.79–54.69. A one-lot 54.51 ask is eligible if the book/position remain confirmed and cash is available. A subsequent fill leaves +20; the next cycle follows the next TSE position snapshot and configured cooldown.

## TSEGS_S1 adaptive anchor

Only the obsolete exact 2026-12-18 R$116.11 manual override is ignored at runtime by default. The user's actual config file is preserved, and the original stored daily opening anchor is retained. Other dated manual overrides are unchanged. Set `"adaptive_release_legacy_tsegs_anchor": false` to honor that original pin again.

The previous adaptive confirmation now also permits recentering toward the exchange reference when a partial adjustment leaves a corroborating external midpoint outside the anchor band in the same direction. The reference must still differ from the active anchor by more than the stability threshold. All timing, agreement, independent book, spread, step, day-drift, and chase checks remain. The anchor always moves toward the reference, never towards an uncorroborated market quote. This prevents the reported TSEGS book from becoming stranded after one partial adjustment if the reference/book remain stable.

## Missing credit

When the live private credit feed is fresh and selected symbols have missing rows, the background reporting task checks public leaderboard data by symbol at the configured standings cadence (default 30s). `/credit` distinguishes public credit rows, an empty public side, and a failed or invalid public response. Public rows are **not** substitutes for private credited seconds; missing rows never trigger reposts or lock shifts. Only exchange-side information can establish why a personal row is missing. This check does not add polling to the quote cycle.

## Deployment

Existing configuration, credentials and state are preserved by the GitHub deployment. Defaults are automatically loaded, including:

```json
{
  "inventory_recovery_enabled": true,
  "inventory_recovery_cooldown_seconds": 30,
  "inventory_recovery_adverse_collar": "0.025",
  "inventory_recovery_favorable_collar": "0.05",
  "adaptive_release_legacy_tsegs_anchor": true
}
```

To disable the new recovery exception set `"inventory_recovery_enabled": false` and restart through the normal service workflow. The ordinary inventory cap and price protections remain. Use `/status`, `/book`, `/positions`, `/orders` and `/credit` to confirm live behavior.
