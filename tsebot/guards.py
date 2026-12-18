"""Persistent fixed daily bands and bounded competitive repricing."""
from dataclasses import dataclass, field
import time
from .model import D, dec, ceil_tick, floor_tick
from .store import day

@dataclass
class Chase:
    last: D | None = None
    moves: list[float] = field(default_factory=list)
    until: float = 0

class PriceGuard:
    def __init__(self, store, cfg):
        self.store=store
        self.cfg=cfg
        self._anchors={}
        self._chases={}

    def anchor(self,ins,et_day=None):
        et_day=et_day or day()
        key=(et_day,ins.symbol)
        override=self.cfg.get("daily_reference_overrides",{}).get(ins.symbol)
        forced=dec(override["reference"]) if override and override["et_date"]==et_day else None
        if key not in self._anchors:
            stored=self.store.get(f"daily_ref:{et_day}:{ins.symbol}")
            chosen=forced if forced is not None else (dec(stored) if stored is not None else ins.ref)
            if stored is None or dec(stored)!=chosen:
                self.store.set(f"daily_ref:{et_day}:{ins.symbol}",str(chosen))
            self._anchors[key]=chosen
        return self._anchors[key]

    def daily_bounds(self,ins,et_day=None):
        collar=dec(self.cfg.get("daily_price_collars",{}).get(ins.symbol,self.cfg.get("daily_price_collar",self.cfg["price_collar"])))
        ref=self.anchor(ins,et_day)
        return ceil_tick(ref*(1-collar),ins.tick),floor_tick(ref*(1+collar),ins.tick)

    def bounds(self,ins,seed=False,et_day=None):
        lo,hi=self.daily_bounds(ins,et_day)
        collar=dec(self.cfg.get("bond_seed_collars",{}).get(ins.symbol,self.cfg["price_collar"]) if seed else self.cfg["price_collar"])
        return max(lo,ceil_tick(ins.ref*(1-collar),ins.tick)),min(hi,floor_tick(ins.ref*(1+collar),ins.tick))

    def _state(self,symbol,side):
        key=(symbol,side)
        if key not in self._chases:
            raw=self.store.get(f"chase:{symbol}:{side}",{})
            self._chases[key]=Chase(dec(raw["last"]) if raw.get("last") is not None else None,
                                   [float(t) for t in raw.get("moves",[])],float(raw.get("until",0)))
        return self._chases[key]

    def _save(self,symbol,side,state):
        self.store.set(f"chase:{symbol}:{side}",{"last":str(state.last) if state.last is not None else None,
                                               "moves":state.moves,"until":state.until})

    def remaining(self,symbol,side,now=None):
        now=time.time() if now is None else now
        return max(0,self._state(symbol,side).until-now)

    def active(self,symbol,side=None,now=None):
        return any(self.remaining(symbol,s,now)>0 for s in ((side,) if side else ("buy","sell")))

    def _moves(self,state,side,price,now,previous=None):
        previous=state.last if state.last is not None else previous
        recent=[t for t in state.moves if 0<=now-t<=self.cfg.get("chase_window_seconds",20)]
        # Same-price reposts are not price increases. A less aggressive change
        # breaks the streak. A new quote after a fill is counted when it moves.
        if previous is None or price==previous: return recent
        if (side=="buy" and price>previous) or (side=="sell" and price<previous):
            return recent+[now]
        return []

    def assess(self,symbol,side,price,previous=None,now=None):
        """Return True only if this proposed move starts a cooldown."""
        now=time.time() if now is None else now
        state=self._state(symbol,side)
        if state.until>now: return False
        moves=self._moves(state,side,price,now,previous)
        prev=state.last if state.last is not None else previous
        aggressive=prev is not None and ((side=="buy" and price>prev) or (side=="sell" and price<prev))
        if aggressive and len(moves)>=self.cfg.get("chase_move_limit",4):
            # Block the threshold move before submission and clear the streak.
            state.last=prev
            state.moves=[]
            state.until=now+self.cfg.get("chase_cooldown_seconds",60)
            self._save(symbol,side,state)
            return True
        return False

    def record(self,symbol,side,price,previous=None,now=None):
        now=time.time() if now is None else now
        state=self._state(symbol,side)
        state.moves=self._moves(state,side,price,now,previous)
        state.last=price
        self._save(symbol,side,state)
