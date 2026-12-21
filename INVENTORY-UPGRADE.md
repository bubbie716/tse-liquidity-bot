# Futures inventory protection

This release is for the DemocracyCraft liquidity-bounty bot. TXX.3 now defaults
to a maximum projected absolute net position of twenty contracts
(`futures_position_limit: 20`). The first deployment migrates only this setting
in the installed config; later deployments preserve the server's local config.
New installs receive this default automatically.

- Inside the limit, quote both sides when the other guards permit.
- At/above +20, cancel and stop new bids; passive asks may reduce inventory.
- At/below -20, cancel and stop new asks; passive bids may reduce inventory.
- Count all same-side working and pending quantities when calculating capacity.
  Clamp large quote quantities to available capacity. Check again before every
  submission, including lock-shift IOC orders; lock shifts also keep their
  separate, tighter configured position limit (5 by default).
- If a futures order disappears or is partially filled, compare terminal
  status/remaining quantity and the observed net fills to the reported account
  position. Unknown terminal orders inhibit new orders on that side; if
  confirmed fills are ahead of the position feed, reserve the more conservative
  bound until the net position reconciles. Opposing confirmed fills may net out.
  Cancellation and position reads are asynchronous; the guard cannot guarantee
  an exact hard exchange-side limit if data is delayed or someone trades
  manually. Existing excess inventory is not force-liquidated. More conservative
  capacity can remain reserved if the exchange position is inconsistent.
- Known order-race HTTP 400 responses for PATCH/DELETE are handled as benign
  only when authenticated order detail independently confirms terminal status.
  Other errors are still handled by the existing failure protections.
- Competing-depth lock-shift logs are deduplicated by reason and side for 60
  seconds. Bonds no longer log the intentional futures-only exclusion.
- Reconciliation delays for one instrument do not discard other instruments'
  official tenure observations. Existing recovery timing is unchanged (3s
  credit polls, 12s stall detection, 30s repost cooldown, 21 lock shifts/day).
- New `/credit` explains whether a fresh exchange response is missing a
  selected side, has an invalid value, or is stale/disabled. It cannot determine
  why an exchange omits FRB27_06, so missing data never authorizes a repost.
- `/status`, `/config` and `/book` show inventory protection. The book also
  displays the intersection of fixed and rolling price bands and marks absent
  quotes that are ineligible. Fixed/rolling price collars, existing daily
  anchors, all bond behavior, the budget and maintenance remain unchanged.

The existing GitHub Actions workflow deploys automatically after tests pass. The
server's .env, configuration, database and service settings are preserved. If
the TXX.3 market was individually paused, use `/resume instrument:TXX.3` only
after verifying the update is running; the price and position guards still
apply. A price outside both bands may prevent even an inventory-reducing quote.
This is intentional; no forced sale or automatic band widening was added.
