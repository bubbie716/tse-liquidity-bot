"""Concise durable fill, payout and lifecycle notifications. No trading writes here."""
import asyncio
import logging
import time
from datetime import datetime
from .model import dec, integer, rows

LOG=logging.getLogger(__name__)
TERMINAL={"filled","cancelled","canceled","rejected","expired"}

def fill_line(symbol,side,qty,price,before,after,paper=False):
    icon="🟢" if side=="buy" else "🔴"
    verb="bought" if side=="buy" else "sold"
    change=f"; position {before} → {after}" if before is not None and after is not None else ""
    prefix="[PAPER] " if paper else ""
    # Average-price increments may be exchange-rounded.
    return f"{icon} {prefix}**{symbol}** {verb} {qty} at ~{price:.2f}{change}"

def payout_line(row):
    return (f"🏆 **{row['symbol']} {row['side']}** bounty for {row['et_date']}: "
            f"**R${dec(row['payout_amount']):,.2f}** ({dec(row['tenure_seconds'])/3600:.1f}h at top of book)")

def payout_epoch(row):
    return datetime.fromisoformat(str(row["created_ts"]).replace("Z","+00:00")).timestamp()

async def poll_fills(engine):
    # Each new accepted order (including replacements) stays watched until terminal.
    # Fast quote loop does not wait for these reads. Limit concurrency to preserve its connection pool.
    watches=engine.store.log_watches()
    sem=asyncio.Semaphore(3)
    async def get(w):
        async with sem:
            if engine.maintenance_stage() or engine.maintenance_active:
                return None
            try:
                record=await engine.log_api.order(w[0])
                return w,record
            except Exception:
                # The next pass retries, including during exchange worker lag.
                return None
    results=await asyncio.gather(*(get(w) for w in watches[:100]))
    # Exchange update timestamps are the best available order-level ordering.
    valid=sorted((x for x in results if x),key=lambda x:str(x[1].get("updated_ts","")))
    for w,record in valid:
        try:
            oid,symbol,side,old_filled,old_total=w
            status=str(record["status"]).lower()
            terminal=status in TERMINAL
            filled=integer(record["filled_qty"])
            if filled<old_filled: continue
            total=old_total
            if filled>old_filled:
                # OrderResponse specifies avg_fill_price and filled_qty. Use the cumulative
                # average to derive this increment, never the limit price.
                avg=record.get("avg_fill_price")
                if avg is None:
                    raise ValueError("confirmed fill missing average execution price")
                total=str(dec(avg)*filled)
            engine.store.log_fill(oid,filled,total,terminal,fill_line)
            if side=="sell" and filled>old_filled and record.get("updated_ts"):
                try:
                    stamp=datetime.fromisoformat(str(record["updated_ts"]).replace("Z","+00:00"))
                    if stamp.tzinfo is not None:
                        engine.observe_bond_sell_fill(symbol,stamp.timestamp())
                except (ValueError,TypeError,AttributeError):
                    pass # net positions provide an independent detector
        except (ValueError,KeyError,TypeError,ArithmeticError) as exc:
            # Keep watch pending, rather than losing or fabricating the fill.
            LOG.warning("Fill log delayed for %s: %s",w[0],exc)

async def poll_payouts(engine):
    data=await engine.log_api.payouts()
    engine.payout_rows=data
    # Only official payouts created after the feature was activated; IDs deduplicate across restarts.
    epoch=engine.store.get("live_log_epoch")
    if epoch is None:
        engine.store.set("live_log_epoch",time.time())
        epoch=engine.store.get("live_log_epoch")
    for row in sorted(rows(data,"payouts","items"),key=lambda x:str(x.get("created_ts",""))):
        try:
            if row["symbol"] not in engine.instruments or row["side"] not in ("bid","ask"):
                continue
            if payout_epoch(row)<epoch: continue
            engine.store.event(payout_line(row),f"payout:{row['payout_id']}")
        except (ValueError,TypeError,KeyError,ArithmeticError):
            LOG.warning("Unrecognized payout record; no notification sent")

async def live_log_loop(engine):
    next_payout=0
    while not engine.shutdown:
        if not engine.maintenance_stage() and not engine.maintenance_active:
            try:
                await poll_fills(engine)
                if time.monotonic()>=next_payout and not engine.maintenance_stage():
                    next_payout=time.monotonic()+15
                    await poll_payouts(engine)
            except Exception as exc:
                # Reporting failures never stop or authorize trading.
                LOG.warning("Live notification refresh failed: %s",type(exc).__name__)
        await asyncio.sleep(1)
