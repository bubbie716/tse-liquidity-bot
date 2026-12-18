"""Read-only exchange verification before deploying or rolling back."""
import asyncio
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tsebot.api import TSE

TERMINAL={"filled","cancelled","canceled","rejected","expired"}

async def verify_idle(api, db):
    # Refuse to restart another version if any active order is still on the account.
    if await api.orders_raw():
        raise RuntimeError("TSE still has active orders. Inspect and cancel them manually.")
    if db.exists():
        with closing(sqlite3.connect(f"file:{db}?mode=ro",uri=True)) as conn:
            tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "operations" in tables and conn.execute("SELECT COUNT(*) FROM operations WHERE state='pending'").fetchone()[0]:
                raise RuntimeError("Unresolved order mutation journal. Reconcile manually.")
            unseen=list(conn.execute("SELECT id FROM unseen")) if "unseen" in tables else []
        for (oid,) in unseen:
            if str((await api.order(oid)).get("status","")).lower() not in TERMINAL:
                raise RuntimeError("An accepted order has not reached a terminal state.")
    # Repeat to catch asynchronous acceptance between reads.
    if await api.orders_raw():
        raise RuntimeError("TSE has an active order after verification.")
    return True

async def main(app):
    from dotenv import load_dotenv
    load_dotenv(app/".env",override=False)
    key=os.getenv("TSE_API_KEY","")
    if not key:
        raise RuntimeError("TSE_API_KEY missing; refusing an unchecked deploy")
    api=TSE(key)
    try:
        await verify_idle(api,app/"data"/"live.sqlite3")
    finally:
        await api.close()
    print("Exchange verification passed: no active orders or pending mutation journal.")

if __name__=="__main__":
    try:
        asyncio.run(main(Path(sys.argv[1])))
    except Exception as exc:
        print(f"Deployment blocked: {exc}",file=sys.stderr)
        sys.exit(1)
