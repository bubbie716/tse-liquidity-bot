"""Read-only exchange verification before deploying or rolling back."""
import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tsebot.api import TSE

TERMINAL={"filled","cancelled","canceled","rejected","expired"}


def _active_managed_orders(raw, managed_symbols, managed_ids, all_bonds):
    """Select active orders that can conflict with this bot's configured markets.

    The exchange account may be shared with other bots. Their orders are safe
    to leave alone when their symbol is outside this bot's configured universe.
    """
    relevant=[]
    for order in raw:
        oid=str(order.get("order_id",""))
        if oid in managed_ids:
            relevant.append(order)
            continue
        symbol=str(order.get("symbol") or "").strip().upper()
        if not symbol:
            # Without a symbol we cannot prove this order is unrelated.
            relevant.append(order)
            continue
        if symbol in managed_symbols:
            relevant.append(order)
            continue
        if all_bonds and (order.get("bond_id") is not None
                          or str(order.get("instrument_type","")).lower()=="bond"):
            relevant.append(order)
    return relevant


async def verify_idle(api, db, managed_symbols=None, all_bonds=False):
    # None retains the conservative all-account behavior for existing callers.
    normalized_symbols=None if managed_symbols is None else {
        str(symbol).strip().upper() for symbol in managed_symbols
    }
    managed_ids=set()
    unseen=[]
    if db.exists():
        with closing(sqlite3.connect(f"file:{db}?mode=ro",uri=True)) as conn:
            tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "managed" in tables:
                managed_ids={str(r[0]) for r in conn.execute("SELECT id FROM managed")}
            if "operations" in tables and conn.execute("SELECT COUNT(*) FROM operations WHERE state='pending'").fetchone()[0]:
                raise RuntimeError("Unresolved order mutation journal. Reconcile manually.")
            unseen=list(conn.execute("SELECT id FROM unseen")) if "unseen" in tables else []

    def check_active(raw, message):
        if normalized_symbols is None:
            relevant=raw
        else:
            relevant=_active_managed_orders(raw,normalized_symbols,managed_ids,all_bonds)
        if relevant:
            names=sorted({str(order.get("symbol") or "unknown") for order in relevant})
            raise RuntimeError(f"{message} Managed instrument order(s) still active: {', '.join(names)}.")

    check_active(await api.orders_raw(),"TSE")
    for (oid,) in unseen:
        if str((await api.order(oid)).get("status","")).lower() not in TERMINAL:
            raise RuntimeError("An accepted order has not reached a terminal state.")
    # Repeat to catch asynchronous acceptance between reads.
    check_active(await api.orders_raw(),"TSE")
    return True


async def main(app):
    from dotenv import load_dotenv
    load_dotenv(app/".env",override=False)
    key=os.getenv("TSE_API_KEY","")
    if not key:
        raise RuntimeError("TSE_API_KEY missing; refusing an unchecked deploy")
    config=json.loads((app/"config.json").read_text(encoding="utf-8"))
    futures_symbol=config["futures_symbol"]
    bond_symbols=config.get("bond_symbols",[])
    managed_symbols={futures_symbol,*bond_symbols}
    api=TSE(key)
    try:
        await verify_idle(api,app/"data"/"live.sqlite3",managed_symbols,all_bonds=not bool(bond_symbols))
    finally:
        await api.close()
    print("Exchange verification passed: no active orders on managed instruments or pending mutation journal.")


if __name__=="__main__":
    try:
        asyncio.run(main(Path(sys.argv[1])))
    except Exception as exc:
        print(f"Deployment blocked: {exc}",file=sys.stderr)
        sys.exit(1)
