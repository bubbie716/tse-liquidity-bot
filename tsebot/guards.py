"""Persistent daily baselines, evidence-gated adaptive bands and bounded repricing."""
from dataclasses import dataclass, field
import time
from .model import D, dec, ceil_tick, floor_tick
from .store import day

BOND_BUFFER_DEFAULTS={
    "bond_seed_target": 3,
    "bond_seed_guard_enabled": True,
    "bond_seed_min_exit_ticks": 1,
    "bond_seed_churn_window_seconds": 180,
    "bond_seed_churn_cooldown_seconds": 300,
}

RECOVERY_DEFAULTS={
    "inventory_recovery_enabled": True,
    "inventory_recovery_cooldown_seconds": 30,
    "inventory_recovery_adverse_collar": "0.025",
    "inventory_recovery_favorable_collar": "0.05",
    "adaptive_release_legacy_tsegs_anchor": True,
}

ADAPTIVE_DEFAULTS={
    "adaptive_price_enabled": True,
    "adaptive_futures_one_sided_enabled": True,
    "adaptive_futures_reference_only_enabled": True,
    "adaptive_futures_reference_only_step_limit": "0.10",
    "adaptive_confirm_seconds": 120,
    "adaptive_step_limit": "0.05",
    "adaptive_futures_max_drift": "0.25",
    "adaptive_bond_max_drift": "0.10",
    "adaptive_stability": "0.005",
    "adaptive_max_spread": "0.02",
    "adaptive_reference_agreement": "0.01",
}

@dataclass
class Candidate:
    ref: D
    mid: D
    since: float
    last: float
    metadata_at: float
    reads: int = 1
    evidence: str = "two-sided"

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
        self._adaptive={}
        self._candidates={}
        self._reasons={}

    def option(self,key):
        return self.cfg.get(key,ADAPTIVE_DEFAULTS[key])

    def pinned(self,ins,et_day=None):
        override=self.cfg.get("daily_reference_overrides",{}).get(ins.symbol)
        return bool(override and override["et_date"]==(et_day or day()))

    def adaptive_enabled(self,ins,et_day=None):
        return self.option("adaptive_price_enabled") and not self.pinned(ins,et_day)

    def max_drift(self,ins):
        return dec(self.option("adaptive_futures_max_drift" if ins.kind=="futures" else "adaptive_bond_max_drift"))

    def daily_collar(self,ins):
        return dec(self.cfg.get("daily_price_collars",{}).get(ins.symbol,self.cfg.get("daily_price_collar",self.cfg["price_collar"])))

    def adaptive_anchor(self,ins,et_day=None):
        et_day=et_day or day()
        base=self.anchor(ins,et_day)
        if not self.adaptive_enabled(ins,et_day):
            return base
        key=(et_day,ins.symbol,ins.ident)
        if key not in self._adaptive:
            raw=self.store.get(f"adaptive_ref:{et_day}:{ins.symbol}:{ins.ident}",{})
            self._adaptive[key]=dec(raw["anchor"]) if raw.get("base")==str(base) else base
        chosen=self._adaptive[key]
        if abs(chosen/base-1)>self.max_drift(ins):
            return base
        return chosen

    def reset_adaptation(self,symbol=None,reason=None):
        for key in list(self._candidates):
            if symbol is None or key[1]==symbol:
                del self._candidates[key]
        if symbol is None:
            self._reasons.clear()
        elif reason is not None:
            self._reasons[symbol]=reason

    def adaptation_status(self,ins,et_day=None):
        if self.pinned(ins,et_day): return "manual anchor pinned"
        if not self.option("adaptive_price_enabled"): return "adaptive disabled"
        return self._reasons.get(ins.symbol,"awaiting fresh observation")

    @staticmethod
    def external_mid(book,orders):
        # Conservative with non-atomic snapshots: discard complete price levels
        # where we have any working/pending order, not just our estimated quantity.
        own_bids={o.price for o in orders if o.side=="buy"}
        own_asks={o.price for o in orders if o.side=="sell"}
        if book.bid is not None and book.ask is not None and book.bid>=book.ask:
            return None
        bid=next((p for p,q in book.bids if p not in own_bids),None)
        ask=next((p for p,q in book.asks if p not in own_asks),None)
        if bid is None or ask is None or bid>=ask: return None
        mid=(bid+ask)/2
        return mid,(ask-bid)/mid

    def observe(self,ins,book,orders,metadata_at,now,et_day=None):
        """Move only on sustained, corroborated observations. No extra API calls.

        Incomplete candidates are intentionally not persisted. Only the confirmed
        anchor survives a restart. A repeated cached reference is one read.
        """
        et_day=et_day or day()
        key=(et_day,ins.symbol,ins.ident)
        def block(reason):
            self.reset_adaptation(ins.symbol,reason)
            return None
        if not self.adaptive_enabled(ins,et_day):
            return block("manual anchor pinned" if self.pinned(ins,et_day) else "adaptive disabled")
        if self.active(ins.symbol):
            return block("waiting for chase cooldown")
        if not 0<=now-metadata_at<=self.cfg["metadata_seconds"]+max(2,self.cfg["poll_seconds"]*2):
            return block("waiting for fresh reference")
        base=self.anchor(ins,et_day)
        anchor=self.adaptive_anchor(ins,et_day)
        c=self.daily_collar(ins)
        drift=dec(self.option("adaptive_stability"))
        lower,upper=anchor*(1-c),anchor*(1+c)
        ref_outside=not lower<=ins.ref<=upper
        # Usually the reference must leave the active band. An edge case after
        # a partial step: the reference may be just inside but a corroborating
        # external midpoint still outside. Recenter toward the reference, never
        # toward the book alone, so a partially shifted anchor need not strand
        # a legitimate market at the boundary.
        if not ref_outside and abs(ins.ref/anchor-1)<=drift:
            return block("reference within band")
        if abs(ins.ref/base-1)>self.max_drift(ins):
            return block("reference exceeds daily adaptive drift cap")
        own=[o for o in orders if o.symbol==ins.symbol]
        ext=self.external_mid(book,own)
        evidence="two-sided"
        agreement=dec(self.option("adaptive_reference_agreement"))
        is_txx=(ins.kind=="futures" and ins.symbol=="TXX.3" and
                ins.symbol==self.cfg["futures_symbol"])
        if is_txx:
            agreement=max(agreement,D("0.015"))  # two-sided only; one-sided cap below remains 1%
        wait=self.option("adaptive_confirm_seconds")
        if ext is None:
            # Narrow escape from a one-sided futures deadlock: require an actually
            # empty side (not merely a side filtered out because we own it), a
            # confirmed outside-band reference and no own active/pending quotes.
            # This path never supplies evidence for bonds or a crossed book.
            one_sided=(book.bid is None)!=(book.ask is None)
            if not (self.option("adaptive_futures_one_sided_enabled") and ins.kind=="futures"
                    and ins.symbol==self.cfg["futures_symbol"] and ref_outside and one_sided and not own):
                return block("waiting for two-sided external book")
            evidence="one-sided BID" if book.bid is not None else "one-sided ASK"
            mid=book.bid if book.bid is not None else book.ask
            # A single quote cannot measure spread. Instead require the stricter
            # reference agreement/stability limits and full confirmation duration.
            if mid<=0:
                return block("invalid one-sided external quote")
            spread=0
            agreement=min(agreement,D("0.01"))
            drift=min(drift,D("0.005"))
            wait=max(wait,120)
        else:
            mid,spread=ext
            book_disagrees=abs(mid/ins.ref-1)>agreement
            spread_too_wide=spread>dec(self.option("adaptive_max_spread"))
            if (is_txx and self.option("adaptive_futures_reference_only_enabled") and
                    ref_outside and not own and (spread_too_wide or book_disagrees)):
                # A dysfunctional two-sided book must not strand TXX.3 on an
                # obsolete anchor. Use only fresh, sustained TSE reference
                # metadata as evidence; the book does not set the new anchor.
                # Keep the same 120s/3-read confirmation and tighter stability
                # bound used by the one-sided recovery path.
                evidence="reference-only"
                mid=ins.ref
                spread=0
                drift=min(drift,D("0.005"))
                wait=max(wait,120)
            elif spread_too_wide:
                return block("external spread too wide")
            elif book_disagrees:
                return block("reference and external book disagree")
        if not ref_outside and not ((mid>upper and ins.ref>anchor) or (mid<lower and ins.ref<anchor)):
            return block("reference within band")
        if spread>dec(self.option("adaptive_max_spread")):
            return block("external spread too wide")
        if abs(mid/ins.ref-1)>agreement:
            return block("reference and external book disagree" + (f" ({evidence})" if evidence!="two-sided" else ""))
        gap=max(5,self.cfg["poll_seconds"]*3+2)
        candidate=self._candidates.get(key)
        if (candidate is None or candidate.evidence!=evidence or not 0<=now-candidate.last<=gap or metadata_at<candidate.metadata_at
                or abs(ins.ref/candidate.ref-1)>drift or abs(mid/candidate.mid-1)>drift):
            self.reset_adaptation(ins.symbol)
            candidate=Candidate(ins.ref,mid,now,now,metadata_at,evidence=evidence)
            self._candidates[key]=candidate
        else:
            candidate.last=now
            if metadata_at>candidate.metadata_at:
                candidate.reads+=1
                candidate.metadata_at=metadata_at
        elapsed=now-candidate.since
        if elapsed<wait or candidate.reads<3:
            prefix=f"{evidence} " if evidence!="two-sided" else ""
            self._reasons[ins.symbol]=f"{prefix}confirming {min(int(elapsed),wait)}/{wait}s · {min(candidate.reads,3)}/3 reference reads"
            return None
        step=dec(self.option("adaptive_step_limit"))
        if evidence=="reference-only":
            step=dec(self.option("adaptive_futures_reference_only_step_limit"))
        # Use the confirmed reference, but bound each adjustment and total
        # displacement from the day's original anchor. Both collars still apply.
        chosen=max(anchor*(1-step),min(anchor*(1+step),ins.ref))
        chosen=max(base*(1-self.max_drift(ins)),min(base*(1+self.max_drift(ins)),chosen))
        if chosen==anchor:
            return block("daily adaptive drift cap reached")
        self.store.set(f"adaptive_ref:{et_day}:{ins.symbol}:{ins.ident}",{"base":str(base),"anchor":str(chosen)})
        self._adaptive[key]=chosen
        self.reset_adaptation(ins.symbol,f"anchor adjusted; reassessing ({evidence})")
        return anchor,chosen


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
        collar=self.daily_collar(ins)
        ref=self.adaptive_anchor(ins,et_day)
        return ceil_tick(ref*(1-collar),ins.tick),floor_tick(ref*(1+collar),ins.tick)

    def bounds(self,ins,seed=False,et_day=None):
        lo,hi=self.daily_bounds(ins,et_day)
        collar=dec(self.cfg.get("bond_seed_collars",{}).get(ins.symbol,self.cfg["price_collar"]) if seed else self.cfg["price_collar"])
        return max(lo,ceil_tick(ins.ref*(1-collar),ins.tick)),min(hi,floor_tick(ins.ref*(1+collar),ins.tick))

    def recovery_bounds(self,ins,side):
        # No opening-anchor exception for ordinary quotes. Only the separately
        # verified inventory-reducing path may use these directional limits.
        adverse=min(dec(self.cfg["price_collar"]),dec(self.cfg.get("inventory_recovery_adverse_collar","0.025")))
        favorable=dec(self.cfg.get("inventory_recovery_favorable_collar","0.05"))
        down,up=(adverse,favorable) if side=="sell" else (favorable,adverse)
        return ceil_tick(ins.ref*(1-down),ins.tick),floor_tick(ins.ref*(1+up),ins.tick)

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
