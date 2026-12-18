"""Observe official cumulative daily bounty credits; never infer current rank from price."""
from dataclasses import dataclass
from .model import dec, D

def top_depth(book, side):
    levels=book.bids if side=="buy" else book.asks
    return (levels[0][0],sum(q for p,q in levels if p==levels[0][0])) if levels else (None,0)

def credits(data, et_day):
    # An absent row or disabled program is UNKNOWN, not zero tenure.
    if not isinstance(data,dict) or data.get("et_date")!=et_day or data.get("program_enabled") is False or data.get("payouts_enabled") is False:
        return {}
    result={}
    for row in data.get("items") or []:
        try:
            side={"bid":"buy","ask":"sell"}[row["side"]]
            value=dec(row["user_tenure_seconds"])
            if value>=0: result[(row["symbol"],side)]=value
        except (KeyError,TypeError,ValueError,ArithmeticError):
            continue
    return result

@dataclass
class Observation:
    oid:str
    price:D
    since:float
    tied:bool
    sample:float=0
    value:D|None=None
    unchanged_since:float|None=None
    status:str="waiting"
    delta:D|None=None

@dataclass
class Probe:
    day:str
    oid:str
    price:D
    baseline:D
    started:float
    new_oid:str|None=None

class TenureMonitor:
    def __init__(self):
        self.day=None
        self.observations={}
        self.probes={}
        self.failed={}
        self.states={}

    def reset(self):
        self.observations.clear()
        self.probes.clear()
        self.failed.clear()
        self.states.clear()

    def suspend_observations(self,symbol=None):
        # Preserve the actual repost test across normal exchange acceptance lag.
        # Require a new post-ack observation and two fresh samples afterwards.
        for mapping in (self.observations,self.failed,self.states):
            for key in list(mapping):
                if symbol is None or key[0]==symbol: mapping.pop(key,None)

    def reset_symbol(self,symbol):
        for mapping in (self.observations,self.probes,self.failed,self.states):
            for key in list(mapping):
                if key[0]==symbol: mapping.pop(key,None)

    def update(self,orders,books,et_day,data,sample_at,now,stall,max_age):
        if self.day!=et_day:
            self.reset()
            self.day=et_day
        current=credits(data,et_day) if 0<=now-sample_at<=max_age else {}
        existing={(o.symbol,o.side):o for o in orders if o.status in ("open","partial")}
        events=[]
        active={}
        self.states={}
        for key,o in existing.items():
            b=books.get(o.symbol)
            if not b: continue
            best,total=top_depth(b,o.side)
            tied=best==o.price and total>o.qty
            state="off best" if best!=o.price else ("tied" if tied else "unique best")
            self.states[key]=state
            probe=self.probes.get(key)
            if probe:
                if now-probe.started>max(120,stall*5) or (o.id!=probe.oid and o.price!=probe.price):
                    self.probes.pop(key,None)
                    self.failed.pop(key,None)
                    probe=None
                elif o.id!=probe.oid:
                    if probe.new_oid is None: probe.new_oid=o.id
                    elif probe.new_oid!=o.id:
                        self.probes.pop(key,None)
                        self.failed.pop(key,None)
                        probe=None
            if best!=o.price or total<o.qty:
                self.failed.pop(key,None)
                if best==o.price: self.states[key]="depth not synchronized"
                continue
            if not tied: self.failed.pop(key,None)
            obs=self.observations.get(key)
            if obs is None or obs.oid!=o.id or obs.price!=o.price or obs.tied!=tied:
                obs=Observation(o.id,o.price,now,tied)
            active[key]=obs
            if key not in current:
                # Broken/missing reports cannot authorize mutations.
                obs.value=None
                obs.unchanged_since=None
                obs.status="unknown"
                self.failed.pop(key,None)
                self.states[key]=state+" · credit unknown"
                continue
            # Sample must have begun after this particular order was visible.
            if sample_at>obs.sample and sample_at>=obs.since:
                value=current[key]
                if obs.value is None or value<obs.value or sample_at-obs.sample>max_age:
                    obs.unchanged_since=sample_at
                    obs.delta=None
                    obs.status="waiting"
                elif value>obs.value:
                    obs.unchanged_since=sample_at
                    obs.delta=value-obs.value
                    obs.status="earning"
                    self.failed.pop(key,None)
                else:
                    obs.delta=D("0")
                    if obs.unchanged_since is None: obs.unchanged_since=sample_at
                    obs.status="stalled" if sample_at-obs.unchanged_since>=stall else "waiting"
                obs.value=value
                obs.sample=sample_at
                if probe and o.id!=probe.oid and probe.new_oid==o.id:
                    # Require a positive delta between two samples taken AFTER
                    # the replacement was observed, not merely an old credit.
                    if obs.delta is not None and obs.delta>0:
                        events.append((key,"recovered",obs.delta))
                        self.probes.pop(key,None)
                        self.failed.pop(key,None)
                    elif obs.status=="stalled" and tied:
                        events.append((key,"failed",None))
                        self.probes.pop(key,None)
                        self.failed[key]=o.id
            if obs.value is not None:
                self.states[key]=state+" · "+obs.status
                if obs.delta is not None: self.states[key]+=f" (+{obs.delta:.1f}s last sample)"
        self.observations=active
        # Expire abandoned probes even during cancellation or missing orders.
        for k,p in list(self.probes.items()):
            if now-p.started>max(120,stall*5):
                self.probes.pop(k,None)
                self.failed.pop(k,None)
        for k,oid in list(self.failed.items()):
            if k not in active or active[k].oid!=oid: self.failed.pop(k,None)
        return events

    def stalled(self,key,order):
        obs=self.observations.get(key)
        return bool(obs and obs.oid==order.id and obs.tied and obs.status=="stalled" and obs.value is not None and key not in self.probes)

    def begin_repost(self,key,order,now):
        obs=self.observations[key]
        self.probes[key]=Probe(self.day,order.id,order.price,obs.value,now)
        self.failed.pop(key,None)
