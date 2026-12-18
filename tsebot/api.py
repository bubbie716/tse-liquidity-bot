"""HTTP adapter. Public reads and authenticated calls are deliberately separate."""
import asyncio
import logging
import time
from collections import deque
from urllib.parse import quote
import httpx
from .model import D, dec, integer, rows, Instrument, Book, Order

LOG = logging.getLogger(__name__)
ACTIVE = ["pending", "open", "partial", "pending_trigger", "triggered"]
class APIError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status=status

class TSE:
    def __init__(self, key="", base_url="https://market.installe.us/api/v1", max_connections=8):
        self.key = key
        self.latencies=deque(maxlen=200)
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/")+"/", timeout=12,
                                      follow_redirects=False, limits=httpx.Limits(max_connections=max_connections))
    async def close(self):
        await self.http.aclose()
    async def req(self, method, path, *, auth=False, params=None, data=None):
        headers = {"X-API-Key": self.key} if auth else {}
        if auth and not self.key:
            raise APIError("TSE_API_KEY is missing")
        started=time.monotonic()
        try:
            r = await self.http.request(method, path.lstrip("/"), params=params, json=data, headers=headers)
        except httpx.HTTPError as e:
            raise APIError(f"{method} {path}: {type(e).__name__}") from None
        finally:
            self.latencies.append(time.monotonic()-started)
        if not r.is_success:
            raise APIError(f"{method} {path}: HTTP {r.status_code}",r.status_code)
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError:
            raise APIError(f"{method} {path}: invalid JSON") from None
    async def instruments(self, cfg):
        symbol = quote(cfg["futures_symbol"], safe="")
        future, candles, bonds = await asyncio.gather(
            self.req("GET", f"futures/{symbol}"),
            self.req("GET", f"futures/{symbol}/candles", params={"interval":"1h","limit":24}),
            self._all_bonds())
        instruments = {}
        if future["status"] == "active":
            c = rows(candles, "candles")
            if not c:
                raise ValueError("No futures reference candles")
            ref = dec(max(c, key=lambda x: x["time"])["close"])
            i = Instrument(future["symbol"], "futures", str(future["futures_id"]),
                           dec(future["tick_size"]), ref, dec(future["contract_size"]),
                           dec(future["initial_margin_rate"]))
            instruments[i.symbol] = i
        allowed = set(cfg["bond_symbols"])
        for b in bonds:
            if b["status"] != "active" or (allowed and b["symbol"] not in allowed):
                continue
            if b["current_price"] is None:
                continue # no reliable reference until traded
            i = Instrument(b["symbol"], "bond", str(b["bond_id"]),
                           dec(cfg["bond_tick"]), dec(b["current_price"]),
                           accrued=dec(b["accrued_interest"] or 0))
            instruments[i.symbol] = i
        return instruments
    async def _all_bonds(self):
        result = []
        for offset in range(0, 1000, 100):
            page = rows(await self.req("GET","bonds",params={"status":"active","limit":100,"offset":offset}),"items","bonds")
            result.extend(page)
            if len(page) < 100:
                return result
        raise ValueError("bond pagination limit exceeded")
    async def book(self, ins):
        s = quote(ins.symbol, safe="")
        path = f"futures/{s}/orderbook" if ins.kind == "futures" else f"market/bond/{s}/orderbook"
        return Book.parse(await self.req("GET", path))
    async def orders_raw(self):
        result = []
        for offset in range(0, 1000, 100):
            p = [("status",s) for s in ACTIVE] + [("limit",100),("offset",offset)]
            page = rows(await self.req("GET","orders",auth=True,params=p),"items","orders")
            result.extend(page)
            if len(page) < 100:
                return result
        raise ValueError("order pagination limit exceeded")
    async def portfolio(self):
        return await self.req("GET","account/portfolio",auth=True,params={"limit":1})
    async def positions(self, instruments):
        bonds, futures = await asyncio.gather(
            self.req("GET","bonds/account/holdings",auth=True),
            self.req("GET","futures/positions",auth=True))
        result = {s:0 for s in instruments}
        by_id = {i.ident:i for i in instruments.values()}
        for r in rows(bonds,"holdings","items","bonds"):
            ident = str(r["bond_id"])
            if ident in by_id:
                qty = integer(r["quantity"])
                if qty < 0: raise ValueError("negative bond holdings")
                result[by_id[ident].symbol] += qty
        for r in rows(futures,"positions","items"):
            ident = str(r["futures_id"])
            if r["status"].lower() == "closed" or ident not in by_id:
                continue
            result[by_id[ident].symbol] += signed_futures_qty(r)
        return result
    async def create(self, ins, side, price, qty, token, time_in_force="GTC"):
        return await self.req("POST","orders",auth=True,data={
            "instrument_type":ins.kind, ins.id_key:ins.ident, "side":side, "order_type":"limit",
            "limit_price":str(price), "quantity":qty, "time_in_force":time_in_force, "idempotency_key":token})
    async def replace(self, order, price, token):
        return await self.req("PATCH",f"orders/{order.id}",auth=True,data={
            "limit_price":str(price), "expected_remaining_qty":order.qty, "idempotency_key":token})
    async def cancel(self, oid):
        return await self.req("DELETE",f"orders/{oid}",auth=True)
    async def order(self, oid):
        return await self.req("GET", f"orders/{oid}", auth=True)
    async def winners(self):
        return rows(await self.req("GET","liquidity-bounty/winners",params={"limit":500}), "items")
    async def today(self):
        return await self.req("GET","liquidity-bounty/me/today",auth=True)
    async def payouts(self):
        return await self.req("GET","liquidity-bounty/me",auth=True,params={"limit":50})
    async def leaderboard(self, symbol, day):
        return await self.req("GET","liquidity-bounty/leaderboard",params={"symbol":symbol,"et_date":day})

def signed_futures_qty(row):
    """Futures positions schema is not in OpenAPI; accept known unambiguous variants only."""
    for key in ("net_quantity","net_qty","signed_quantity","signed_qty"):
        if key in row:
            return integer(row[key])
    raw = next((row[k] for k in ("quantity","qty","contracts","contract_quantity") if k in row), None)
    if raw is None:
        raise ValueError("Unrecognized futures position quantity; inspect check output")
    qty = integer(raw)
    side = str(row.get("side",row.get("direction",row.get("position_side","")))).lower()
    if side in ("long","buy"):
        if qty < 0: raise ValueError("inconsistent long position")
        return qty
    if side in ("short","sell"):
        return -abs(qty)
    if not side and qty <= 0:
        return qty
    raise ValueError("Unrecognized futures position direction; inspect check output")
