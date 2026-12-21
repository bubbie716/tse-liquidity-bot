"""Strict normalization and Decimal-based quote/risk calculations."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from typing import Optional

D = Decimal
ZERO = D("0")

def dec(v):
    if v is None or isinstance(v, bool):
        raise ValueError("missing numeric value")
    x = D(str(v))
    if not x.is_finite():
        raise ValueError("non-finite numeric value")
    return x

def integer(v):
    x = dec(v)
    if x != x.to_integral_value():
        raise ValueError("quantity must be integral")
    return int(x)

def rows(raw, *keys):
    if isinstance(raw, list):
        result = raw
    elif isinstance(raw, dict):
        for key in keys:
            if isinstance(raw.get(key), list):
                result = raw[key]
                break
        else:
            raise ValueError(f"unrecognized response collection; expected {keys}")
    else:
        raise ValueError("unrecognized response collection")
    if not all(isinstance(x, dict) for x in result):
        raise ValueError("response collection contains non-object entries")
    return result

@dataclass(frozen=True)
class Instrument:
    symbol: str
    kind: str
    ident: str
    tick: D
    ref: D
    multiplier: D = D("1")
    margin: D = D("1")
    accrued: D = ZERO

    def __post_init__(self):
        if not self.ident or min(self.tick, self.ref, self.multiplier, self.margin) <= ZERO or self.accrued < ZERO:
            raise ValueError(f"invalid metadata for {self.symbol}")

    @property
    def id_key(self):
        return "futures_id" if self.kind == "futures" else "bond_id"

@dataclass(frozen=True)
class Book:
    bids: tuple
    asks: tuple

    @classmethod
    def parse(cls, raw):
        def levels(key, reverse):
            if not isinstance(raw.get(key), list):
                raise ValueError(f"invalid {key}")
            result = []
            for level in raw[key]:
                price = dec(level["price"])
                qty = integer(level["quantity"])
                if price <= ZERO or qty <= 0:
                    raise ValueError("invalid book level")
                result.append((price, qty))
            return tuple(sorted(result, reverse=reverse))
        return cls(levels("bids", True), levels("asks", False))

    @property
    def bid(self):
        return self.bids[0][0] if self.bids else None
    @property
    def ask(self):
        return self.asks[0][0] if self.asks else None

@dataclass(frozen=True)
class Order:
    id: str
    ident: str
    symbol: str
    side: str
    price: D
    qty: int
    status: str = "open"

    @classmethod
    def parse(cls, row, ins):
        qty = integer(row["original_qty"]) - integer(row["filled_qty"])
        side = row["side"].lower()
        status = row["status"].lower()
        if not row["order_id"] or side not in {"buy", "sell"} or qty <= 0 or status not in {"pending","open","partial","pending_trigger","triggered"}:
            raise ValueError("invalid active order")
        return cls(str(row["order_id"]), ins.ident, ins.symbol, side, dec(row["limit_price"]), qty, status)

def floor_tick(x, tick):
    return (x / tick).to_integral_value(rounding=ROUND_FLOOR) * tick

def ceil_tick(x, tick):
    return (x / tick).to_integral_value(rounding=ROUND_CEILING) * tick

def target(ins, book, side, existing, collar, bounds=None):
    """Keep queue priority at top; otherwise improve by one tick if nonmarketable."""
    tick = ins.tick
    lower, upper = bounds if bounds is not None else (
        ceil_tick(ins.ref * (1 - collar), tick), floor_tick(ins.ref * (1 + collar), tick))
    bid, ask = book.bid, book.ask
    if bid is None and ask is None or (bid is not None and ask is not None and bid >= ask):
        return None
    def valid(price):
        return (price > ZERO and lower <= price <= upper
                and (ask is None or side != "buy" or price < ask)
                and (bid is None or side != "sell" or price > bid))
    top = bid if side == "buy" else ask
    if existing and existing.price == top and valid(existing.price):
        levels = book.bids if side == "buy" else book.asks
        tied = sum(q for p,q in levels if p == top) > existing.qty
        step = existing.price + tick if side == "buy" else existing.price - tick
        # If another order shares the top, obtain a unique best price when possible.
        if tied and valid(step):
            return step
        return existing.price
    if side == "buy":
        if bid is None:
            price = floor_tick(ins.ref, tick)
        elif ins.kind == "futures" and ins.symbol == "TXX.3" and bid < lower:
            # A broken/remote TXX.3 bid must not leave the bounty BID empty.
            # Park at the eligible floor, still subject to the strict
            # non-crossing check in valid() below and the engine's risk guards.
            price = lower
        else:
            price = floor_tick(bid, tick) + tick
        if ask is not None:
            price = min(price, ceil_tick(ask, tick) - tick)
        price = min(price, upper)
        if bid is not None and price < bid:
            return None
    else:
        if ask is None:
            price = ceil_tick(ins.ref, tick)
        else:
            price = ceil_tick(ask, tick) - tick
        if bid is not None:
            price = max(price, floor_tick(bid, tick) + tick)
        price = max(price, lower)
        # When the displayed offer is above our eligible band, quote at the
        # band's upper edge if it remains strictly above the best bid. This
        # can earn ask-side tenure without chasing the remote offer or crossing.
        price = min(price, upper)
        if ask is not None and price > ask:
            return None
    return price if valid(price) else None

def exposure(ins, position, orders):
    """Worst one-sided fills, full futures notional (not leveraged margin)."""
    orders = list(orders)
    buy = sum(o.qty for o in orders if o.side == "buy")
    sell = sum(o.qty for o in orders if o.side == "sell")
    mark = max([ins.ref] + [o.price for o in orders]) + ins.accrued
    worst = max(abs(position), abs(position + buy), abs(position - sell))
    return D(worst) * mark * ins.multiplier

def cash_cost(ins, side, price, qty):
    # Reserve full futures notional on either side; use dirty bond cost plus cushion.
    if ins.kind == "bond" and side == "sell":
        return ZERO
    return (price + ins.accrued) * qty * ins.multiplier * D("1.01")
