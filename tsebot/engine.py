from __future__ import annotations
import asyncio
import logging
import time
from collections import deque
from collections import defaultdict
from dataclasses import asdict
from datetime import date, timedelta, datetime
from zoneinfo import ZoneInfo
from statistics import median
from uuid import uuid4
from .model import D, ZERO, dec, integer, rows, Order, Book, target, cash_cost, exposure, ceil_tick, floor_tick
from .store import day
from .api import APIError
from .live_logs import fill_line, live_log_loop
from .terminal_mirror import clean, OWNER_PING_PREFIX
from .tenure import TenureMonitor, top_depth, credits
from .guards import PriceGuard

LOG = logging.getLogger(__name__)
AUTO_RESTART_DELAY_SECONDS=60

class ReconciliationPending(RuntimeError):
    def __init__(self,message,symbol=None):
        super().__init__(message)
        self.symbol=symbol

def rank_winners(winners, symbols, days=14):
    """Historical daily payout per side, missing days are zero (no payout)."""
    end = date.fromisoformat(day())
    dates = [(end-timedelta(days=i)).isoformat() for i in range(1, days+1)]
    totals = defaultdict(lambda:defaultdict(lambda:ZERO))
    for r in winners:
        side = {"bid":"buy","ask":"sell"}.get(r.get("side"))
        if r.get("symbol") in symbols and side and r.get("et_date") in dates:
            key = (r["symbol"],side)
            totals[key][r["et_date"]] += dec(r["payout_amount"])
    return { (s,side):sum((totals[(s,side)][d] for d in dates),ZERO)/days
              for s in symbols for side in ("buy","sell") }

class Engine:
    def __init__(self, api, store, cfg, live=False, log_api=None, tenure_api=None):
        self.api, self.store, self.cfg, self.live = api,store,cfg,live
        self.log_api=log_api or api
        self.tenure_api=tenure_api or self.log_api
        self.tenure=TenureMonitor()
        self.guard=PriceGuard(store,cfg)
        self.paused_symbols=set(self.store.get("paused_symbols",[]))
        self._lock_notices={}
        self._inventory_notices={}
        self._recovery_notices={}
        self._recovery_latch=self.store.get("futures_recovery_latch")
        self._credit_public={}
        self._credit_public_at=-1e9
        self._futures_fill_wait={}
        self._futures_expected=None
        self._futures_unconfirmed={}
        self._futures_reconcile_probe=None
        self._txx_reconcile_since=None
        self._txx_reconcile_alerted=False
        self._auto_restart_at=None
        self._auto_restart_mode=None
        # Disable the legacy manual exit-only mode on restart. It repeatedly
        # left TXX.3 orders that blocked the owner's reconciliation command.
        self._futures_exit_only=False
        if self.store.get("futures_exit_only",False):
            self.store.set("futures_exit_only",False)
        self._futures_exit_ioc=self.store.get("futures_exit_ioc")
        self._futures_exit_notice=""
        self._metadata_day=None
        self.credit_sample_at=-1e9
        self._lock_intent={}
        self.cycle_times=deque(maxlen=120)
        self.snapshot_times=deque(maxlen=120)
        self.snapshot_at=0
        self._seed_notices={}
        self.mode="paused"
        self.lock=asyncio.Lock()
        self.instruments={}
        self.orders=[]
        self.books={}
        self.positions={}
        self.cash=ZERO
        self.nav=None
        self.last_error=""
        self.last_cycle=None
        self.failures=0
        self.scores={}
        self.metadata_at=0
        self.bounty_at=0
        self.standings_at=0
        self.projections=None
        self.payout_rows=None
        self._observed={}
        self._cancel_pending={}
        self._recent_ack=self.store.unseen()
        self.shutdown=False
        self.maintenance_active=False
        self.resume_mode="paused"
        self.maintenance_notice=""
        self._reopen_attempt_at=0
        if self.store.get("live_log_epoch") is None:
            self.store.set("live_log_epoch",time.time())

    def maintenance_stage(self, now=None):
        tz=ZoneInfo(self.cfg["maintenance_timezone"])
        now=(now.astimezone(tz) if now is not None else datetime.now(tz))
        def sec(value):
            h,m=map(int,value.split(":"))
            return h*3600+m*60
        start=sec(self.cfg["maintenance_start"])
        end=sec(self.cfg["maintenance_end"])
        current=now.hour*3600+now.minute*60+now.second
        # The schedule may span midnight. The preclose lead is also circular.
        duration=(end-start)%86400
        if (current-start)%86400 < duration:
            return "closed"
        if 0 < (start-current)%86400 <= self.cfg["maintenance_cancel_lead_seconds"]:
            return "preclose"
        return None

    async def maintenance_gate(self):
        """Return True when exchange work must be suspended."""
        stage=self.maintenance_stage()
        if stage:
            if not self.maintenance_active:
                async with self.lock:
                    self.maintenance_active=True
                    if self.mode in ("quoting","liquidating"):
                        self.resume_mode=self.mode
                    self.mode="paused"
                    self._observed={}
                    self.tenure.reset()
                    self._lock_intent.clear()
                    self.guard.reset_adaptation()
                    if stage=="preclose" or not self.live:
                        self.maintenance_notice=await self.cancel_all()
                    else:
                        self.maintenance_notice="Market closed; cancellation verification deferred until reopening."
                    LOG.info("Maintenance pause: %s",self.maintenance_notice)
                    self._event(f"🌙 Maintenance · paused until {self.cfg['maintenance_end']} ET")
                    if self.maintenance_notice.startswith("Cancellation not fully"):
                        self._event("⚠️ Maintenance cancellation incomplete; check TSE.")
            return True
        if self.maintenance_active:
            if time.monotonic()-self._reopen_attempt_at < 5:
                return True
            self._reopen_attempt_at=time.monotonic()
            async with self.lock:
                result=await self.cancel_all()
                if self.live and result.startswith("Cancellation not fully"):
                    self.maintenance_notice=result
                    LOG.warning("Reopening blocked: %s",result)
                    return True
                try:
                    await self._snapshot()
                except Exception as e:
                    self.maintenance_notice=f"Reopening check failed: {e}"
                    LOG.warning("%s",self.maintenance_notice)
                    return True
                self.maintenance_active=False
                self.maintenance_notice=""
                self.mode=self.resume_mode
                self.resume_mode="paused"
                LOG.info("Market reopened; mode: %s",self.mode)
                self._event("▶️ Resumed after maintenance." if self.mode!="paused" else "☀️ Market reopened · paused.")
            return True # next loop obtains fresh data before quoting
        return False

    async def refresh_metadata(self):
        if not self.instruments or self._metadata_day!=day() or time.monotonic()-self.metadata_at >= self.cfg["metadata_seconds"]:
            self.instruments=await self.api.instruments(self.cfg)
            self.metadata_at=time.monotonic()
            self._metadata_day=day()
            for ins in self.instruments.values():
                self.guard.anchor(ins,self._metadata_day)
        if not self.instruments:
            raise ValueError("No eligible instruments with valid reference prices")

    async def refresh_bounties(self):
        if self.maintenance_stage() or self.maintenance_active:
            return
        now=time.monotonic()
        if now-self.bounty_at >= self.cfg["bounty_refresh_seconds"] and self.instruments:
            try:
                self.scores=rank_winners(await self.log_api.winners(),self.instruments)
                # Official personal payouts are refreshed independently by the live notification task.
            except Exception as e:
                LOG.warning("Bounty history unavailable: %s",str(e))
            self.bounty_at=now
        if now-self.standings_at >= self.cfg["standings_seconds"] and self.instruments:
            try:
                if not self.live:
                    self.projections=dict(zip(self.instruments,await asyncio.gather(
                        *(self.log_api.leaderboard(s,day()) for s in self.instruments))))
            except Exception as e:
                LOG.warning("Daily standings unavailable: %s",str(e))
            self.standings_at=now

    async def refresh_missing_credit(self):
        """Read-only public cross-check of missing personal rows, never trading evidence."""
        if not self.live or self.maintenance_stage() or self.maintenance_active:
            return
        now=time.monotonic()
        if now-self._credit_public_at<self.cfg["standings_seconds"]:
            return
        data=self.projections
        et_day=day()
        if (not 0<=now-self.credit_sample_at<=self.cfg.get("tenure_max_age_seconds",15)
                or not isinstance(data,dict) or data.get("et_date")!=et_day
                or data.get("program_enabled") is False or data.get("payouts_enabled") is False
                or not isinstance(data.get("items"),list)):
            return
        missing={s for s in self.instruments if any(self._credit_issue(s,side)=="no exchange credit row"
                                                     for side in ("buy","sell"))}
        self._credit_public_at=now
        if not missing:
            self._credit_public={}
            return
        async def check(symbol):
            try:
                raw=await self.log_api.leaderboard(symbol,et_day)
                if isinstance(raw,dict) and raw.get("et_date",et_day)!=et_day:
                    raise ValueError("date mismatch")
                counts={"buy":0,"sell":0}
                for row in rows(raw,"items"):
                    if row.get("symbol",symbol)!=symbol: raise ValueError("symbol mismatch")
                    side={"bid":"buy","ask":"sell"}[row["side"]]
                    if dec(row["tenure_seconds"])<0: raise ValueError("negative credit")
                    counts[side]+=1
                return symbol,(et_day,now,counts)
            except Exception:
                return symbol,(et_day,now,None)
        self._credit_public=dict(await asyncio.gather(*(check(s) for s in sorted(missing))))

    def _public_credit_report(self,symbol,side):
        result=self._credit_public.get(symbol)
        if not result or result[0]!=day() or not 0<=time.monotonic()-result[1]<=max(90,self.cfg["standings_seconds"]*3):
            return "public check pending/stale"
        counts=result[2]
        if counts is None: return "public leaderboard unavailable/invalid"
        n=counts[side]
        if n: return f"public leaderboard: {n} credited row(s); personal row absent"
        return "public leaderboard: no side rows; exchange eligibility unconfirmed"

    async def refresh_tenure(self):
        """Separate reporting connection. Failure disables aggressive recovery, not quoting."""
        if not self.live or self.maintenance_stage() or self.maintenance_active or not self.instruments:
            return
        started=time.monotonic()
        try:
            data=await self.tenure_api.today()
        except Exception as e:
            # Don't reuse an old sample as proof of stalled credit.
            self.credit_sample_at=-1e9
            LOG.warning("Daily standings unavailable: %s",type(e).__name__)
            return
        self.projections=data
        self.credit_sample_at=started
        self.standings_at=time.monotonic()

    def _credit_events(self):
        if not self.live or self.mode!="quoting":
            self.tenure.reset()
            return
        events=self.tenure.update([o for o in self.orders if o.symbol not in self.paused_symbols],self.books,day(),self.projections,
                                  self.credit_sample_at,time.monotonic(),
                                  self.cfg.get("tenure_stall_seconds",12),self.cfg.get("tenure_max_age_seconds",15))
        for (sym,side),outcome,delta in events:
            label="BID" if side=="buy" else "ASK"
            if outcome=="recovered":
                LOG.info("Tenure recovered %s %s +%.2f",sym,label,delta)
            else:
                LOG.info("Tenure stalled after repost %s %s",sym,label)

    def _paper_read(self):
        p=self.store.get("paper", None)
        if p is None:
            p={"cash":str(self.cfg["budget"]),"positions":{},"orders":[],"fills":[]}
            self.store.set("paper",p)
        return p

    def _paper_orders(self,p):
        return [Order(x["id"],x["ident"],x["symbol"],x["side"],dec(x["price"]),x["qty"]) for x in p["orders"]]

    def _paper_snapshot(self,raw_books):
        p=self._paper_read()
        orders=[]
        for o in self._paper_orders(p):
            ins=self.instruments.get(o.symbol)
            if not ins or ins.ident != o.ident:
                continue
            b=raw_books[o.symbol]
            # A crossing *snapshot* is only a simulated fill, not a claim of real execution.
            crossed=(o.side=="buy" and b.ask is not None and b.ask<o.price) or (o.side=="sell" and b.bid is not None and b.bid>o.price)
            if crossed:
                signed=o.qty if o.side=="buy" else -o.qty
                old_position=p["positions"].get(o.symbol,0)
                p["positions"][o.symbol]=old_position+signed
                self.store.event(fill_line(o.symbol,o.side,o.qty,o.price,old_position,old_position+signed,paper=True),f"paper-fill:{o.id}")
                p["cash"]=str(dec(p["cash"])-signed*(o.price+ins.accrued)*ins.multiplier)
                p["fills"].append({"symbol":o.symbol,"side":o.side,"price":str(o.price),"qty":o.qty,"time":time.time()})
                p["fills"]=p["fills"][-1000:]
            else:
                orders.append(o)
        p["orders"]=[{**asdict(o),"price":str(o.price)} for o in orders]
        self.store.set("paper",p)
        self.orders=orders
        self.positions={s:p["positions"].get(s,0) for s in self.instruments}
        self.cash=dec(p["cash"])-sum((cash_cost(self.instruments[o.symbol],o.side,o.price,o.qty) for o in orders),ZERO)
        self.nav=dec(p["cash"])+sum((q*(self.instruments[s].ref+self.instruments[s].accrued)*self.instruments[s].multiplier for s,q in self.positions.items()),ZERO)
        # Add our hypothetical orders to actual external depth solely for strategy simulation.
        self.books={}
        for s,b in raw_books.items():
            buys=list(b.bids)+[(o.price,o.qty) for o in orders if o.symbol==s and o.side=="buy"]
            sells=list(b.asks)+[(o.price,o.qty) for o in orders if o.symbol==s and o.side=="sell"]
            self.books[s]=Book(tuple(sorted(buys,reverse=True)),tuple(sorted(sells)))

    async def _snapshot(self):
        await self.refresh_metadata()
        symbols=list(self.instruments)
        if self.live:
            # Order state first. New fills between reads then tend to be double-counted rather than omitted.
            raw=await self.api.orders_raw()
            managed=self.store.managed()
            by_id={i.ident:i for i in self.instruments.values()}
            normalized=[]
            active_ids={str(r["order_id"]) for r in raw}
            self._cancel_pending={oid:ts for oid,ts in self._cancel_pending.items() if oid in active_ids}
            # Accepted POST/PATCH may be queued before appearing in order list.
            for oid, ts in list(self._recent_ack.items()):
                if oid in active_ids:
                    self._recent_ack.pop(oid)
                    self.store.seen(oid)
                else:
                    try:
                        record=await self.api.order(oid)
                    except APIError as exc:
                        if exc.status==404 and 0<=time.time()-ts<=30:
                            raise ReconciliationPending(f"Accepted order not yet visible: {oid}",managed.get(oid,(None,None))[0]) from None
                        raise
                    if record.get("status") in ("filled","cancelled","canceled","rejected","expired"):
                        self._recent_ack.pop(oid)
                        self.store.seen(oid)
                        if record["status"]=="rejected" and not self.store.is_seed_order(oid) and not self.store.is_lock_order(oid):
                            raise RuntimeError(f"Exchange rejected bot order {oid}")
                    else:
                        if time.time()-ts>30:
                            raise RuntimeError(f"Order {oid} not reconciled after 30 seconds")
                        raise ReconciliationPending(f"Awaiting order reconciliation: {oid}",managed.get(oid,(None,None))[0])
            for r in raw:
                oid=str(r["order_id"])
                ident=r.get("futures_id") or r.get("bond_id")
                raw_symbol=r.get("symbol")
                if oid not in managed:
                    unmanaged_ins=by_id.get(str(ident)) if ident is not None else None
                    if unmanaged_ins is None and raw_symbol is not None:
                        unmanaged_ins=self.instruments.get(str(raw_symbol))
                    if raw_symbol==self.cfg["futures_symbol"] or (unmanaged_ins and unmanaged_ins.symbol==self.cfg["futures_symbol"]):
                        raise RuntimeError(f"Unmanaged active TXX.3 order {oid}; manual order reconciliation required")
                    if unmanaged_ins:
                        raise RuntimeError(f"Unmanaged active order {oid} on managed instrument {unmanaged_ins.symbol}; manual order reconciliation required")
                    if ident is None and not raw_symbol:
                        raise RuntimeError(f"Unmanaged active order {oid} has no identifiable instrument")
                    LOG.debug("Ignoring active external order %s on unmanaged instrument %s",oid,raw_symbol or ident)
                    continue
                ins=by_id.get(str(ident))
                if not ins:
                    if time.monotonic()-self._cancel_pending.get(oid,-1e9)>5:
                        await self.api.cancel(oid)
                        self._cancel_pending[oid]=time.monotonic()
                    raise RuntimeError(f"Managed order {oid} belongs to inactive/unselected instrument; cancelling")
                normalized.append(Order.parse(r,ins))
            portfolio, positions, *books=await asyncio.gather(
                self.api.portfolio(),self.api.positions(self.instruments),
                *(self.api.book(self.instruments[s]) for s in symbols))
            # An order can vanish or shrink before its fill reaches the
            # positions endpoint. Keep the affected side inhibited until
            # its reported position catches up (or a terminal read confirms
            # cancellation without a newly observed fill).
            await self._reconcile_futures_fills(normalized,positions)
            self.orders=normalized
            self.positions=positions
            self.store.sync_log_positions(positions)
            # Never intentionally borrow from margin credit.
            self.cash=max(ZERO,dec(portfolio["available_balance"])-max(ZERO,dec(portfolio.get("margin_credit","0"))))
            self.nav=dec(portfolio["total_value"]) if portfolio.get("total_value") is not None else None
            self.books=dict(zip(symbols,books))
        else:
            books=await asyncio.gather(*(self.api.book(self.instruments[s]) for s in symbols))
            self._paper_snapshot(dict(zip(symbols,books)))
        if self.nav is not None and self.store.get("initial_nav") is None:
            self.store.set("initial_nav",str(self.nav))

    def _record_tenure(self):
        now=time.monotonic()
        today=day()
        seen={}
        for o in self.orders:
            if o.status not in ("open","partial"):
                continue
            b=self.books.get(o.symbol)
            if not b: continue
            best=b.bid if o.side=="buy" else b.ask
            if o.price != best: continue
            k=(o.symbol,o.side)
            prev=self._observed.get(k)
            if prev and prev[0]==o.id and prev[2]==today:
                gap=now-prev[1]
                if gap<=self.cfg["poll_seconds"]*2+2:
                    self.store.add_tenure(today,*k,gap)
            seen[k]=(o.id,now,today)
        self._observed=seen

    def _risk(self, orders):
        details={}
        for s,i in self.instruments.items():
            details[s]=exposure(i,self.positions.get(s,0),[o for o in orders if o.symbol==s])
        return details

    async def _reconcile_futures_fills(self,normalized,positions):
        """Keep a conservative position bound when a fill precedes portfolio updates.

        Orders and positions are non-atomic. Compare observed net fills, rather
        than assuming an absent order is cancelled or counting offsetting fills
        twice. Unresolved orders remain reserved on their own side.
        """
        symbol=self.cfg["futures_symbol"]
        if symbol not in positions:
            self._futures_reconcile_probe=None
            return
        exit_ioc=self.store.get("futures_exit_ioc")
        if exit_ioc is not None and not isinstance(exit_ioc,dict):
            raise RuntimeError("Invalid persisted TXX.3 exit IOC state")
        prior=self.positions.get(symbol)
        if prior is None:
            prior=(exit_ioc or {}).get("expected_position",(exit_ioc or {}).get("baseline",positions[symbol]))
        reported=positions[symbol]
        expected=self._futures_expected if self._futures_expected is not None else prior
        fresh={o.id:o for o in normalized if o.symbol==symbol}
        previous={o.id:o for o in self.orders if o.symbol==symbol}
        previous.update(self._futures_unconfirmed)
        # Lock IOC execution has its own durable baseline and terminal fill
        # confirmation in _advance_lock. The generic accumulator must not
        # count it again if the position changed before the order disappeared.
        lock=self.store.lock_ioc(symbol)
        if lock:
            previous.pop(lock[0],None)
        if exit_ioc:
            previous.pop(str(exit_ioc.get("oid","")),None)
        unresolved={}
        observed=False
        for old in previous.values():
            new=fresh.get(old.id)
            if new is not None:
                filled=max(0,old.qty-new.qty)
            else:
                try:
                    detail=await self.api.order(old.id)
                except APIError as exc:
                    if exc.status!=404: raise
                    detail={}
                status=str(detail.get("status","")).lower()
                if status=="filled":
                    filled=old.qty
                elif status in ("cancelled","canceled","expired","rejected"):
                    if "original_qty" in detail and "filled_qty" in detail:
                        remaining=integer(detail["original_qty"])-integer(detail["filled_qty"])
                        if remaining<0: raise RuntimeError("Invalid terminal futures fill quantity")
                        filled=max(0,old.qty-remaining)
                    elif old.qty==1 and old.status!="partial":
                        filled=0 # no fractional fills in a one-contract cancellation
                    else:
                        unresolved[old.id]=old
                        continue
                else:
                    unresolved[old.id]=old
                    continue
            if filled:
                observed=True
                expected+=filled if old.side=="buy" else -filled
        if exit_ioc:
            oid=str(exit_ioc.get("oid",""))
            requested=integer(exit_ioc.get("qty",0))
            side=str(exit_ioc.get("side","" )).lower()
            if not oid or requested<=0 or side not in ("buy","sell"):
                raise RuntimeError("Invalid persisted TXX.3 exit IOC details")
            current=fresh.get(oid)
            terminal=False
            detail={}
            if current is not None:
                cumulative=requested-current.qty
                status=current.status
                if status not in ("pending","open","partial","pending_trigger","triggered"):
                    raise RuntimeError("Unexpected TXX.3 exit IOC status")
                unresolved[oid]=current
            else:
                try:
                    detail=await self.api.order(oid)
                except APIError as exc:
                    if exc.status!=404: raise
                status=str(detail.get("status","")).lower()
                if status=="filled":
                    cumulative=integer(detail.get("filled_qty",requested))
                    terminal=True
                elif status in ("cancelled","canceled","expired","rejected"):
                    if "filled_qty" not in detail:
                        old=Order(oid,self.instruments[symbol].ident,symbol,side,
                                  dec(exit_ioc.get("price")),requested,"pending")
                        unresolved[oid]=old
                        cumulative=integer(exit_ioc.get("accounted_filled",0))
                    else:
                        cumulative=integer(detail["filled_qty"])
                        terminal=True
                elif status in ("pending","open","partial","pending_trigger","triggered"):
                    cumulative=integer(detail.get("filled_qty",exit_ioc.get("accounted_filled",0)))
                    remaining=requested-cumulative
                    if remaining<=0: raise RuntimeError("Invalid active TXX.3 exit IOC remaining quantity")
                    old=Order(oid,self.instruments[symbol].ident,symbol,side,
                              dec(exit_ioc.get("price")),remaining,status)
                    unresolved[oid]=old
                else:
                    filled_detail=integer(exit_ioc.get("accounted_filled",0))
                    remaining=max(1,requested-filled_detail)
                    old=Order(oid,self.instruments[symbol].ident,symbol,side,
                              dec(exit_ioc.get("price")),remaining,"pending")
                    unresolved[oid]=old
                    cumulative=filled_detail
            if not 0<=cumulative<=requested:
                raise RuntimeError("Invalid TXX.3 exit IOC filled quantity")
            accounted=integer(exit_ioc.get("accounted_filled",0))
            if cumulative<accounted:
                raise RuntimeError("TXX.3 exit IOC cumulative fill went backwards")
            delta=cumulative-accounted
            if delta:
                observed=True
                expected+=delta if side=="buy" else -delta
            exit_ioc["accounted_filled"]=cumulative
            exit_ioc["expected_position"]=expected
            exit_ioc["terminal"]=terminal
            exit_ioc["status"]=status
            self.store.set("futures_exit_ioc",exit_ioc)
            self._futures_exit_ioc=exit_ioc
        tracking=(observed or bool(unresolved) or self._futures_expected is not None
                  or (exit_ioc is not None and expected!=reported))
        self._futures_unconfirmed=unresolved
        self._futures_fill_wait={}
        if tracking and expected!=reported:
            side="buy" if expected>reported else "sell"
            self._futures_fill_wait[(symbol,side)]=expected
        # Exact net match clears the directional reservation, including two
        # opposing fills. Unknown terminal orders remain reserved until read.
        self._futures_expected=expected if tracking and (unresolved or expected!=reported) else None
        if exit_ioc is not None and not unresolved:
            exit_ioc["expected_position"]=expected
            self.store.set("futures_exit_ioc",exit_ioc)
            self._futures_exit_ioc=exit_ioc
        self._watch_futures_reconciliation(symbol,fresh,reported,observed,lock)

    def _watch_futures_reconciliation(self,symbol,fresh,reported,observed,lock):
        """Resolve only stale arithmetic, never unknown execution outcomes.

        After terminal confirmations, independent full snapshots can still
        disagree with our local fill sum (non-atomic reads). While reducing
        inventory, accept a stable exchange position only if both bounds
        support the same reducing direction and no order/mutation is pending.
        """
        expected=self._futures_expected
        cap=self.cfg.get("futures_position_limit",20)
        target=self._recovery_target()
        same_reducing_side=(expected is not None and
            ((reported>target and expected>target) or
             (reported<-target and expected<-target)))
        eligible=(self.mode=="quoting" and self.cfg.get("inventory_recovery_enabled",True)
            and symbol not in self.paused_symbols and not self.maintenance_stage()
            and same_reducing_side and abs(expected-reported)<=1
            and (abs(reported)>=cap or self._recovery_latch is not None)
            and not fresh and not self._futures_unconfirmed and not lock
            and not any(self.store.managed().get(oid,(None,None))[0]==symbol for oid in self._recent_ack)
            and not self.store.uncertain()
            and symbol not in self._lock_intent and not observed)
        if not eligible:
            self._futures_reconcile_probe=None
            return
        now=time.monotonic()
        probe=self._futures_reconcile_probe
        # Require continuous, fresh snapshots over thirty seconds, not a
        # timer that expires while the API is down or the bot is asleep.
        max_gap=max(3,self.cfg["poll_seconds"]*4)
        if probe is None or probe[:2]!=(expected,reported) or now-probe[3]>max_gap:
            self._futures_reconcile_probe=(expected,reported,now,now,1)
            LOG.warning("Futures reconciliation monitoring %s: expected %+d, exchange %+d; no active or unresolved orders",symbol,expected,reported)
            return
        _,_,start,last,count=probe
        if now<=last: return
        self._futures_reconcile_probe=(expected,reported,start,now,count+1)
        if now-start>=30 and count+1>=3:
            LOG.warning("Futures reconciliation recovered %s: stable exchange position %+d (local expected %+d); inventory reduction only",symbol,reported,expected)
            self._futures_expected=None
            self._futures_fill_wait={}
            self._futures_reconcile_probe=None

    def _inventory_capacity(self,ins,side,old=None):
        if ins.kind!="futures": return None
        cap=self.cfg.get("futures_position_limit",20)
        if ins.symbol not in self.positions:
            return 0
        pos=self.positions[ins.symbol]
        # A disappearing order with unknown terminal state cannot be recycled.
        if any(o.symbol==ins.symbol and o.side==side for o in self._futures_unconfirmed.values()):
            return 0
        # Use the more conservative position bound when verified fills have
        # not yet appeared in the positions response; never net resting sides.
        expected=self._futures_fill_wait.get((ins.symbol,side),pos)
        pos=max(pos,expected) if side=="buy" else min(pos,expected)
        reserved=sum(o.qty for o in self.orders if o.symbol==ins.symbol and o.side==side
                     and (old is None or o.id!=old.id))
        return max(0,(cap-pos if side=="buy" else cap+pos)-reserved)

    def _inventory_ok(self,ins,side,qty,old=None):
        capacity=self._inventory_capacity(ins,side,old)
        return capacity is None or 0<qty<=capacity

    def _inventory_notice(self,ins,side,capacity):
        key=(ins.symbol,side)
        if capacity==0:
            reason="waiting for fill/position confirmation" if key in self._futures_fill_wait or any(o.symbol==ins.symbol and o.side==side for o in self._futures_unconfirmed.values()) else "net position / outstanding order cap"
            if self._inventory_notices.get(key)!=reason:
                self._inventory_notices[key]=reason
                LOG.info("Inventory guard %s %s: %s (position %+d, limit ±%d)",ins.symbol,side,reason,
                         self.positions.get(ins.symbol,0),self.cfg.get("futures_position_limit",20))
        elif key in self._inventory_notices:
            self._inventory_notices.pop(key,None)
            LOG.info("Inventory guard %s %s: quoting eligible again",ins.symbol,side)

    def _affordable(self, ins, side, price, qty, old=None):
        if not self._inventory_ok(ins,side,qty,old): return False
        if ins.kind=="bond" and side=="sell" and price<self._bond_exit_floor(ins):
            return False
        remaining=[o for o in self.orders if not old or o.id!=old.id]
        candidate=Order("new",ins.ident,ins.symbol,side,price,qty)
        # Do not quote a price crossing another owned order, regardless of book lag.
        for o in remaining:
            if o.symbol==ins.symbol and o.side!=side:
                if side=="buy" and price>=o.price or side=="sell" and price<=o.price:
                    return False
        pos=self.positions.get(ins.symbol,0)
        if side=="sell" and (ins.kind=="bond" or not self.cfg["allow_futures_short"]):
            reserved=sum(o.qty for o in remaining if o.symbol==ins.symbol and o.side=="sell")
            if qty+reserved>pos:
                return False
        details=self._risk(remaining+[candidate])
        prior=self._risk(remaining)
        total=sum(details.values(),ZERO)
        old_total=sum(prior.values(),ZERO)
        # Reduction-only orders may reduce excessive existing exposure, not increase it.
        reserved=sum(o.qty for o in remaining if o.symbol==ins.symbol and o.side==side)
        reduces=(side=="sell" and pos>0 or side=="buy" and pos<0) and qty+reserved<=abs(pos)
        if not reduces and details[ins.symbol]>dec(self.cfg["per_symbol_cap"]) and details[ins.symbol]>prior[ins.symbol]:
            return False
        if not reduces and total>dec(self.cfg["budget"]) and total>old_total:
            return False
        newcost=cash_cost(ins,side,price,qty)
        oldcost=cash_cost(ins,side,old.price,old.qty) if old else ZERO
        extra=max(ZERO,newcost-oldcost)
        if extra and extra > max(ZERO,self.cash-dec(self.cfg["cash_reserve"])):
            return False
        return True

    def _recovery_target(self):
        return self.cfg.get("inventory_recovery_target",min(2,self.cfg.get("futures_position_limit",20)-1))

    def _update_recovery_latch(self,ins):
        if ins.kind!="futures" or ins.symbol!=self.cfg["futures_symbol"]:
            return
        if not self.cfg.get("inventory_recovery_enabled",True):
            new=None
        elif (self.mode!="quoting" or ins.symbol not in self.positions or
                self._futures_unconfirmed or self._futures_fill_wait or self._futures_expected is not None):
            return # retain the latch across pauses/restarts and ambiguous reads
        else:
            p=self.positions[ins.symbol]
            side="sell" if p>0 else "buy" if p<0 else None
            if abs(p)>=self.cfg.get("futures_position_limit",20):
                new=side
            elif self._recovery_latch==side and abs(p)>self._recovery_target():
                new=side
            else:
                new=None
        if new!=self._recovery_latch:
            self.store.set("futures_recovery_latch",new)
            self._recovery_latch=new
            if new:
                LOG.info("Inventory recovery %s: cap reached; reducing toward %s%d",ins.symbol,"+" if new=="sell" else "-",self._recovery_target())

    def _recovery_required(self,ins):
        if (not self.cfg.get("inventory_recovery_enabled",True) or ins.kind!="futures"
                or ins.symbol!=self.cfg["futures_symbol"] or self.mode!="quoting"):
            return False
        cap=self.cfg.get("futures_position_limit",20)
        p=self.positions.get(ins.symbol,0)
        return (self._recovery_latch is not None or abs(p)>=cap or
                (self._futures_expected is not None and abs(self._futures_expected)>=cap))

    def _recovery_side(self,ins):
        if not self._recovery_required(ins) or ins.symbol not in self.positions:
            return None
        if self._futures_unconfirmed or self._futures_fill_wait or self._futures_expected is not None:
            return None # require exact position/terminal reconciliation on BOTH sides
        p=self.positions[ins.symbol]
        if abs(p)<=self._recovery_target():
            return None
        side="sell" if p>0 else "buy"
        if self._recovery_latch!=side and abs(p)<self.cfg.get("futures_position_limit",20):
            return None
        return side

    def _recovery_price_ok(self,ins,side,price):
        now=time.monotonic()
        if (self._recovery_side(ins)!=side or self._metadata_day!=day()
                or not 0<=now-self.metadata_at<=self.cfg["metadata_seconds"]+max(2,self.cfg["poll_seconds"]*2)
                or not self.snapshot_at or not 0<=now-self.snapshot_at<=max(2,self.cfg["poll_seconds"]*3+2)):
            return False
        b=self.books.get(ins.symbol)
        if b is None or (b.bid is not None and b.ask is not None and b.bid>=b.ask):
            return False
        lo,hi=self.guard.recovery_bounds(ins,side)
        if not lo<=price<=hi or price<=ZERO or floor_tick(price,ins.tick)!=price:
            return False
        # Always require displayed opposing liquidity. GTC limits are
        # nonmarketable on this snapshot; the book can race before arrival.
        if side=="sell": return b.bid is not None and price>b.bid
        return b.ask is not None and price<b.ask

    def _recovery_notice(self,ins,reason):
        if self._recovery_notices.get(ins.symbol)!=reason:
            self._recovery_notices[ins.symbol]=reason
            LOG.info("Inventory recovery %s: %s",ins.symbol,reason)

    async def _recover_inventory(self,ins):
        s=ins.symbol
        side=self._recovery_side(ins)
        existing=[o for o in self.orders if o.symbol==s]
        # Do not submit while another order can fill, even on the reducing
        # side. In particular never hedge away an unconfirmed order.
        if side is None or len(existing)>1 or any(o.side!=side or o.qty!=1 for o in existing):
            self._recovery_notice(ins,"waiting for position/order reconciliation")
            for o in existing:
                if o.status in ("open","partial"): await self._cancel(o)
            return
        old=existing[0] if existing else None
        if old and old.id in self._cancel_pending:
            self._recovery_notice(ins,"waiting for cancellation")
            await self._cancel(old)
            return
        if old and old.status not in ("open","partial"):
            self._recovery_notice(ins,"waiting for order acceptance")
            return
        b=self.books[s]
        lo,hi=self.guard.recovery_bounds(ins,side)
        price=(max(lo,floor_tick(b.bid,ins.tick)+ins.tick) if b.bid is not None else None) if side=="sell" else (
                min(hi,ceil_tick(b.ask,ins.tick)-ins.tick) if b.ask is not None else None)
        valid_old=bool(old and self._recovery_price_ok(ins,side,old.price))
        if old and valid_old and (old.price==(b.ask if side=="sell" else b.bid) or self.guard.active(s)):
            self._recovery_notice(ins,f"working reducing {'ASK' if side=='sell' else 'BID'}")
            return # no queue-priority repost or lock shift during recovery
        if price is None or not self._recovery_price_ok(ins,side,price):
            self._recovery_notice(ins,"waiting for eligible opposing liquidity/reference")
            if old and not valid_old: await self._cancel(old)
            return
        if old and not valid_old:
            await self._cancel(old)
            return
        if self.guard.active(s):
            self._recovery_notice(ins,"bidding-war cooldown")
            return
        if old and old.price==price:
            self._recovery_notice(ins,f"working reducing {'ASK' if side=='sell' else 'BID'}")
            return
        last=self.store.get(f"inventory_recovery_last:{s}",0)
        if time.time()-last<self.cfg.get("inventory_recovery_cooldown_seconds",30):
            self._recovery_notice(ins,"mutation cooldown")
            return
        if not self._affordable(ins,side,price,1,old):
            self._recovery_notice(ins,"cash or exposure guard")
            return
        if self.guard.assess(s,side,price,old.price if old else None):
            self._recovery_notice(ins,"bidding-war cooldown")
            return
        if await self._submit(ins,side,price,1,old,recovery=True):
            self.guard.record(s,side,price,old.price if old else None)
            self._recovery_notice(ins,f"working reducing {'ASK' if side=='sell' else 'BID'}")

    async def _submit(self,ins,side,price,qty,old=None,seed=False,lock_baseline=None,recovery=False,
                      exit_maker=False,exit_ioc=False):
        # Final independent price and operator guard before any order mutation.
        if ins.symbol in self.paused_symbols or self.mode not in ("quoting","liquidating") or self.maintenance_stage():
            return False
        if exit_maker and exit_ioc:
            return False
        if lock_baseline is not None and (self._futures_unconfirmed or self._futures_expected is not None
                or self._futures_fill_wait or self.positions.get(ins.symbol)!=lock_baseline
                or not self._lock_params_ok(ins,side,price,lock_baseline)):
            return False
        if not self._inventory_ok(ins,side,qty,old):
            self._inventory_notice(ins,side,self._inventory_capacity(ins,side,old))
            return False
        if ins.kind=="bond" and side=="sell" and price<self._bond_exit_floor(ins):
            return False
        if seed:
            b=self.books.get(ins.symbol)
            now=time.monotonic()
            if (ins.kind!="bond" or side!="buy" or qty!=1 or old or self.mode!="quoting" or
                    not self.cfg.get("auto_seed_bonds",True) or ins.symbol not in self.positions or
                    self.positions[ins.symbol]>=self.cfg.get("bond_seed_target",3) or self.store.uncertain() or
                    self.store.seed_state(ins.symbol)[1] or self._bond_seed_cooldown(ins.symbol)>0 or
                    self._metadata_day!=day() or not 0<=now-self.metadata_at<=self.cfg["metadata_seconds"]+max(2,self.cfg["poll_seconds"]*2) or
                    not self.snapshot_at or not 0<=now-self.snapshot_at<=max(2,self.cfg["poll_seconds"]*3+2) or
                    b is None or b.ask is None or (b.bid is not None and b.bid>=b.ask) or b.ask>price or
                    (self.positions[ins.symbol]>0 and b.ask<self._bond_exit_floor(ins)) or
                    any(o.symbol==ins.symbol for o in self.orders) or not self._affordable(ins,side,price,qty)):
                return False
        if exit_maker or exit_ioc:
            pos=self.positions.get(ins.symbol)
            reducing_side="sell" if pos is not None and pos>0 else "buy" if pos is not None and pos<0 else None
            existing=[o for o in self.orders if o.symbol==ins.symbol]
            if (not self._futures_exit_only or not self.live or ins.kind!="futures" or
                    ins.symbol!=self.cfg["futures_symbol"] or reducing_side!=side or pos is None or
                    self._futures_unconfirmed or self._futures_expected is not None or self._futures_fill_wait or
                    self.store.lock_ioc(ins.symbol) or self.store.seed_state(ins.symbol)[1] or self.store.uncertain() or
                    not self._exit_snapshot_fresh(ins)):
                return False
            if exit_maker:
                if (qty!=1 or abs(pos)<1 or self._futures_exit_ioc or
                        (old is None and existing) or
                        (old is not None and (old not in existing or old.side!=side or old.qty!=1 or
                                              old.status not in ("open","partial") or old.id in self._cancel_pending)) or
                        any(o.id!=(old.id if old else None) for o in existing) or
                        abs(pos)-sum(o.qty for o in existing if o.side==side and (old is None or o.id!=old.id))<qty or
                        not self._exit_passive_price_ok(ins,side,price) or
                        not self._affordable(ins,side,price,qty,old)):
                    return False
            else:
                lo,hi=self.guard.recovery_bounds(ins,side)
                makers=[o for o in existing if o.side==side and o.qty==1 and o.status in ("open","partial")]
                expected_price=lo if side=="sell" else hi
                if (old is not None or qty<=0 or self._futures_exit_ioc or len(existing)!=1 or len(makers)!=1 or
                        makers[0].id in self._cancel_pending or qty>abs(pos)-1 or price!=expected_price or
                        not self._exit_passive_price_ok(ins,side,makers[0].price) or
                        not self._exit_ioc_marketable(ins,side,price) or
                        not self._affordable(ins,side,price,qty)):
                    return False
        elif recovery:
            # Independent exception gate: only one passive reducing contract,
            # with a synchronized excess position and no other active orders.
            if (seed or lock_baseline is not None or qty!=1 or self.guard.active(ins.symbol) or
                    self.store.lock_ioc(ins.symbol) or self.store.uncertain() or
                    any(o.symbol==ins.symbol and (old is None or o.id!=old.id) for o in self.orders) or
                    (old is not None and (old.qty!=1 or old.side!=side or old.status not in ("open","partial") or
                                         old.id in self._cancel_pending or old not in self.orders)) or
                    not self._recovery_price_ok(ins,side,price) or not self._affordable(ins,side,price,qty,old)):
                return False
            key=f"inventory_recovery_last:{ins.symbol}"
            now=time.time()
            if now-self.store.get(key,0)<self.cfg.get("inventory_recovery_cooldown_seconds",30):
                return False
            self.store.set(key,now) # persist before sending: unsuccessful attempts also count
        else:
            lo,hi=self.guard.bounds(ins,seed=seed)
            if not lo<=price<=hi or self.guard.active(ins.symbol) and (seed or lock_baseline is not None):
                LOG.warning("Price protection blocked submission %s %s @ %s",ins.symbol,side,price)
                return False
        if self.live:
            action=("futures_exit_ioc" if exit_ioc else "futures_exit_maker" if exit_maker else
                    "inventory_recovery" if recovery else ("lock_shift" if lock_baseline is not None else
                    ("seed" if seed else ("replace" if old else "create"))))
            token=self.store.begin(action,ins.symbol,{"old_id":old.id if old else None,"side":side,"price":str(price),"qty":qty})
            # Persist the idempotency token before sending. Unknown outcomes halt instead of replaying.
            try:
                if seed or lock_baseline is not None or exit_ioc:
                    response=await self.api.create(ins,side,price,qty,token,time_in_force="IOC")
                else:
                    response=await (self.api.replace(old,price,token) if old else self.api.create(ins,side,price,qty,token))
            except APIError as exc:
                # Documented stale-quantity PATCH conflict is safe; refresh rather than retry blindly.
                if exc.status in (400,401,403,404,422) or (old and exc.status==409):
                    self.store.rejected(token)
                    if lock_baseline is not None and exc.status in (400,422):
                        LOG.warning("Lock shift rejected %s (HTTP %s)",ins.symbol,exc.status)
                        return False
                    if seed and exc.status in (400,422):
                        LOG.warning("%s inventory seed rejected (HTTP %s); passive bid will continue.",ins.symbol,exc.status)
                        return False
                    if old and exc.status==400:
                        # A 400 is benign only with independent terminal confirmation.
                        detail=await self.api.order(old.id)
                        if str(detail.get("status","")).lower() in ("filled","cancelled","canceled","expired","rejected"):
                            LOG.info("Replace raced a fill/cancel; will refresh %s",old.id)
                            return False
                    if old and exc.status in (404,409):
                        LOG.info("Replace raced a fill/cancel; will refresh %s",old.id)
                        return
                raise
            oid=response.get("order_id") or response.get("new_order_id")
            if not oid or old and str(oid)==old.id:
                raise RuntimeError("Unexpected mutation acknowledgment; manual reconciliation required")
            oid=str(oid)
            self.store.accepted(token,oid,ins.symbol,side,seed=seed,lock_baseline=lock_baseline,
                                seed_intent={"base":self.positions.get(ins.symbol,0),"qty":qty,"limit":str(price)} if seed else None,
                                exit_ioc={"baseline":self.positions[ins.symbol],"expected_position":self.positions[ins.symbol],
                                          "qty":qty,"side":side,"price":str(price),"attempted":time.time(),
                                          "accounted_filled":0,"terminal":False} if exit_ioc else None)
            if exit_ioc:
                self._futures_exit_ioc=self.store.get("futures_exit_ioc")
            self._recent_ack[oid]=time.time()
            status="pending"
        else:
            oid=str(uuid4())
            status="open"
            p=self._paper_read()
            p["orders"]=[x for x in p["orders"] if not old or x["id"]!=old.id]
            p["orders"].append({"id":oid,"ident":ins.ident,"symbol":ins.symbol,"side":side,"price":str(price),"qty":qty})
            self.store.set("paper",p)
        extra=cash_cost(ins,side,price,qty)-(cash_cost(ins,side,old.price,old.qty) if old else ZERO)
        self.cash-=max(extra,ZERO) # don't assume released cash available until snapshot
        self.orders=[o for o in self.orders if not old or o.id!=old.id]
        self.orders.append(Order(oid,ins.ident,ins.symbol,side,price,qty,status))
        label=("TXX.3 exit IOC" if exit_ioc else "TXX.3 exit maker" if exit_maker else
               "lock IOC" if lock_baseline is not None else "seed IOC" if seed else "replace" if old else "create")
        LOG.info("%s %s %s %s @ %s x%d", "LIVE" if self.live else "PAPER",label,ins.symbol,side,price,qty)
        return True

    async def _cancel(self,o):
        if self.live:
            if time.monotonic()-self._cancel_pending.get(o.id,-1e9)>5:
                try:
                    await self.api.cancel(o.id)
                except APIError as exc:
                    if exc.status==400:
                        detail=await self.api.order(o.id)
                        if str(detail.get("status","")).lower() not in ("filled","cancelled","canceled","expired","rejected"):
                            raise exc
                    elif exc.status!=404: raise
                    self._cancel_pending[o.id]=time.monotonic()
                    LOG.info("Cancel raced order visibility %s %s",o.symbol,o.side)
                    return
                self._cancel_pending[o.id]=time.monotonic()
                LOG.info("LIVE cancel %s %s @ %s",o.symbol,o.side,o.price)
            # Retain until confirmed gone; don't place a competing order yet.
        else:
            p=self._paper_read()
            p["orders"]=[x for x in p["orders"] if x["id"]!=o.id]
            self.store.set("paper",p)
            self.orders=[x for x in self.orders if x.id!=o.id]
            LOG.info("PAPER cancel %s %s @ %s",o.symbol,o.side,o.price)

    def _seed_notice(self, symbol, reason):
        if self._seed_notices.get(symbol)!=reason:
            self._seed_notices[symbol]=reason
            LOG.info("%s seed: %s",symbol,reason)

    def _bond_guard_state(self,symbol):
        return self.store.get(f"bond_seed_guard:{symbol}",{})

    def _bond_exit_floor(self,ins):
        if (ins.kind!="bond" or not self.cfg.get("bond_seed_guard_enabled",True)
                or self.mode=="liquidating"):
            return ZERO
        state=self._bond_guard_state(ins.symbol)
        legacy_floor=dec(state.get("floor","0"))
        if legacy_floor<=ZERO: return ZERO
        # Stored floor is rounded seed cost plus the historical tick premium.
        cost=max(ZERO,legacy_floor-ins.tick*self.cfg.get("bond_seed_min_exit_ticks",1))
        return ceil_tick(cost*D("0.9975"),ins.tick)

    def _bond_seed_cooldown(self,symbol):
        if not self.cfg.get("bond_seed_guard_enabled",True): return 0
        return max(0,self._bond_guard_state(symbol).get("until",0)-time.time())

    def _seed_guard_after_fill(self,ins,price,position):
        state=self._bond_guard_state(ins.symbol)
        floor=ceil_tick(price,ins.tick)+ins.tick*self.cfg.get("bond_seed_min_exit_ticks",1)
        if position>0: floor=max(floor,dec(state.get("floor","0")))
        else: floor=ZERO
        return {**state,"floor":str(floor),"last_seed":time.time(),"last_pos":position}

    def _bond_churn(self,symbol,state,event_at):
        if (not self.cfg.get("bond_seed_guard_enabled",True) or not
                0<=event_at-state.get("last_seed",0)<=self.cfg.get("bond_seed_churn_window_seconds",180)):
            return False
        until=event_at+self.cfg.get("bond_seed_churn_cooldown_seconds",300)
        if until<=state.get("until",0) or until<=time.time(): return False
        was_active=state.get("until",0)>time.time()
        state["until"]=until
        if not was_active:
            LOG.warning("Bond churn guard %s: recent seeded inventory sold; automatic acquisition paused for %ss",
                        symbol,self.cfg.get("bond_seed_churn_cooldown_seconds",300))
        return True

    def observe_bond_sell_fill(self,symbol,event_at):
        # Official managed sell fill can detect churn even when offsetting buys
        # hide it in a net position snapshot. No counterparty attribution.
        ins=self.instruments.get(symbol)
        if not ins or ins.kind!="bond": return
        state=self._bond_guard_state(symbol)
        if state and self._bond_churn(symbol,state,event_at):
            self.store.set(f"bond_seed_guard:{symbol}",state)

    def _observe_bond_inventory(self):
        for sym,ins in self.instruments.items():
            if ins.kind!="bond" or sym not in self.positions or self.store.seed_state(sym)[1]:
                continue
            state=self._bond_guard_state(sym)
            if not state: continue
            pos=self.positions[sym]
            before=state.get("last_pos",pos)
            changed=pos!=before
            if pos<before:
                changed=self._bond_churn(sym,state,time.time()) or changed
            if pos==0 and dec(state.get("floor","0"))>0:
                state["floor"]="0"
                changed=True
            if changed:
                state["last_pos"]=pos
                self.store.set(f"bond_seed_guard:{sym}",state)

    async def _seed_bond(self, ins):
        """Buy one unit using a capped IOC; keep normal passive quotes if unable."""
        if ins.kind!="bond": return False
        s=ins.symbol
        attempted,oid=self.store.seed_state(s)
        if oid:
            active=next((o for o in self.orders if o.id==oid),None)
            if active:
                # IOC should terminate promptly. Never reprice it into a resting order.
                if time.time()-attempted>5:
                    await self._cancel(active)
                return True
            # Don't issue another order on this symbol until terminal and a new position read.
            try:
                detail=await self.api.order(oid)
            except APIError as exc:
                if exc.status==404 and 0<=time.time()-attempted<=30: return True
                raise
            if str(detail.get("status")).lower() in ("filled","cancelled","canceled","rejected","expired"):
                intent=self.store.get(f"bond_seed_intent:{s}",{})
                filled=integer(detail["filled_qty"])
                if not 0<=filled<=intent.get("qty",1):
                    raise RuntimeError("Unexpected bond seed fill quantity")
                pos=self.positions.get(s)
                if (pos is None or (intent and (intent.get("oid")!=oid or pos!=intent["base"]+filled))
                        or (not intent and pos<filled)):
                    self._seed_notice(s,"IOC terminal; waiting for matching inventory snapshot")
                    return True
                state=None
                if filled:
                    raw_price=detail.get("avg_fill_price") or intent.get("limit") or detail.get("limit_price")
                    if raw_price is None:
                        self._seed_notice(s,"filled IOC missing execution price; awaiting verification")
                        return True
                    price=dec(raw_price)
                    if price<=0: raise ValueError("Invalid seed fill price")
                    state=self._seed_guard_after_fill(ins,price,pos)
                self.store.finish_seed(s,state)
                LOG.info("%s seed result: %s, filled %s",s,detail.get("status"),filled)
            return True
        if self.mode!="quoting" or s in self.paused_symbols or not self.cfg.get("auto_seed_bonds",True):
            return False
        if self.guard.active(s):
            self._seed_notice(s,"bidding-war cooldown; inventory acquisition suspended")
            return False
        position=self.positions.get(s,0)
        if position>=self.cfg.get("bond_seed_target",3):
            self._seed_notices.pop(s,None)
            return False
        if self._bond_seed_cooldown(s)>0:
            self._seed_notice(s,"rapid seeded-inventory turnover; acquisition cooling down")
            return False
        if time.time()-attempted<self.cfg.get("bond_seed_cooldown_seconds",60):
            return False
        b=self.books[s]
        own_asks={o.price for o in self.orders if o.symbol==s and o.side=="sell"}
        external_ask=next((p for p,q in b.asks if p not in own_asks),None)
        if external_ask is None:
            self._seed_notice(s,"no verified external seller; working passive bid")
            return False
        if position>0 and external_ask<self._bond_exit_floor(ins):
            self._seed_notice(s,"external ask below seed exit floor; no further acquisition")
            return False
        if b.bid is not None and b.bid>=b.ask:
            self._seed_notice(s,"crossed book; waiting")
            return False
        lower,cap=self.guard.bounds(ins,seed=True)
        # Both the rolling acquisition collar and active anchor band apply.
        limit=min(ceil_tick(external_ask,ins.tick)+ins.tick,cap)
        if limit<external_ask or external_ask<lower or not lower<=limit<=cap:
            self._seed_notice(s,f"best ask outside acquisition/daily band ({lower:.2f}–{cap:.2f}); working passive bid")
            return False
        existing=[o for o in self.orders if o.symbol==s]
        # Account for the existing buy's reserved cash before deciding to cancel it.
        old_buy=next((o for o in existing if o.side=="buy"),None)
        if not self._affordable(ins,"buy",limit,1,old=old_buy):
            self._seed_notice(s,"cash or exposure cap; working passive bid")
            return False
        # Cancel any managed passive order on this bond first. The next snapshot reconciles a race fill.
        if existing:
            for o in existing:
                if o.status in ("open","partial"):
                    await self._cancel(o)
            return True
        if self.maintenance_stage() or self.mode!="quoting" or s in self.paused_symbols or self.guard.active(s):
            return True
        self.store.seed_attempt(s)
        if self.live:
            accepted=await self._submit(ins,"buy",limit,1,seed=True)
            return bool(accepted)
        # Paper must remain entirely local; simulate the available displayed ask.
        p=self._paper_read()
        before=p["positions"].get(s,0)
        p["positions"][s]=before+1
        # Simulate conservative taker cost using a one-percent cushion.
        p["cash"]=str(dec(p["cash"])-cash_cost(ins,"buy",b.ask,1))
        p["fills"].append({"symbol":s,"side":"buy","price":str(b.ask),"qty":1,"time":time.time()})
        p["fills"]=p["fills"][-1000:]
        self.store.set("paper",p)
        self.store.event(fill_line(s,"buy",1,b.ask,before,before+1,paper=True))
        self.cash-=cash_cost(ins,"buy",limit,1)
        self.positions[s]=before+1
        self.store.set(f"bond_seed_guard:{s}",self._seed_guard_after_fill(ins,b.ask,before+1))
        LOG.info("PAPER seed %s buy 1 @ %s",s,b.ask)
        return True

    def _lock_params_ok(self,ins,side,price,position):
        if ins.kind!="futures" or ins.symbol!=self.cfg["futures_symbol"]:
            return False
        lower,upper=self.guard.bounds(ins)
        if not lower<=price<=upper or price<=ZERO: return False
        next_pos=position+(1 if side=="buy" else -1)
        cap=min(self.cfg.get("lock_shift_max_position",5),self.cfg.get("futures_position_limit",20))
        # Leave one slot below the actual inventory cap for passive quoting.
        # Still respect a separately configured, tighter lock-shift cap.
        headroom=min(cap-1,self.cfg.get("futures_position_limit",20)-1)
        return abs(next_pos)<=headroom or abs(next_pos)<abs(position)

    def _credit_fresh(self,key):
        return (0<=time.monotonic()-self.credit_sample_at<=self.cfg.get("tenure_max_age_seconds",15)
                and key in credits(self.projections,day()))

    def _lock_skip(self,symbol,side,reason):
        # Quantities change rapidly; normalize the reason rather than logging
        # every change from competing depth 2 to 3 (or position 5 to 6).
        category=("depth" if reason.startswith("competing depth") else
                  "position" if reason.startswith("position ") else reason)
        key=(symbol,side,category)
        now=time.monotonic()
        last=self._lock_notices.get(key,-1e9)
        if now-last>=60:
            self._lock_notices[key]=now
            LOG.info("Lock shift blocked %s %s: %s",symbol,side,reason)

    async def _prepare_lock(self,ins,old):
        """A deliberate one-unit IOC, only after a verified failed repost.
        Cancel both of our futures quotes first so there is no self-cross and
        the subsequent signed-position check has an unambiguous baseline.
        """
        key=(ins.symbol,old.side)
        if self.tenure.failed.get(key)!=old.id or not self.tenure.stalled(key,old):
            return False
        def block(reason):
            self._lock_skip(ins.symbol,old.side,reason)
            return False
        if not self.live or not self.cfg.get("lock_shift_enabled",False):
            return block("disabled")
        if ins.kind!="futures" or ins.symbol!=self.cfg["futures_symbol"]:
            return False
        if self.mode!="quoting" or self.maintenance_stage() or ins.symbol in self.paused_symbols:
            return block("market paused")
        if self.guard.active(ins.symbol):
            return block("bidding-war cooldown")
        if not self._credit_fresh(key):
            return block("stale credit data")
        count,last=self.store.action_count("lock_shift",ins.symbol,"both")
        if count>=self.cfg.get("lock_shift_daily_limit",21):
            return block("daily attempt cap reached")
        if time.time()-last<self.cfg.get("lock_shift_cooldown_seconds",60):
            return block("lock-shift cooldown")
        b=self.books[ins.symbol]
        top,depth=top_depth(b,old.side)
        if b.bid is None or b.ask is None or b.ask-b.bid!=ins.tick or old.price!=top:
            return block("not a one-tick tied best quote")
        if old.qty!=1 or depth-old.qty!=1:
            return block(f"competing depth ~{max(0,depth-old.qty)}; exactly one required")
        take="sell" if old.side=="buy" else "buy"
        pos=self.positions.get(ins.symbol,0)
        if not self._lock_params_ok(ins,take,top,pos):
            lo,hi=self.guard.bounds(ins)
            if not lo<=top<=hi: return block("price outside anchor/rolling collar")
            return block(f"position {pos:+d}; taking would consume required inventory headroom")
        if self._futures_unconfirmed or self._futures_expected is not None or self._futures_fill_wait:
            return block("fill/position reconciliation pending")
        existing=[o for o in self.orders if o.symbol==ins.symbol]
        if any(o.status not in ("open","partial") or o.id in self._cancel_pending for o in existing):
            return block("order reconciliation pending")
        # Avoid cancelling both sides if the prospective order violates the
        # exposure/cash constraints; _affordable is checked again after cancel.
        remaining=[o for o in self.orders if o.symbol!=ins.symbol]
        saved=self.orders
        try:
            self.orders=remaining
            if not self._affordable(ins,take,top,1): return block("cash or exposure cap")
        finally:
            self.orders=saved
        for notice in list(self._lock_notices):
            if notice[:2]==key: self._lock_notices.pop(notice,None)
        self._lock_intent[ins.symbol]={"deadline":time.monotonic()+15,"day":day(),"side":take,
            "target_side":old.side,"price":top,"baseline":pos,
            "credit":credits(self.projections,day())[key],"ids":tuple(o.id for o in existing)}
        LOG.info("Lock shift preparing %s %s @ %s",ins.symbol,take,top)
        for o in existing:
            if self.mode!="quoting" or self.maintenance_stage() or ins.symbol in self.paused_symbols: break
            await self._cancel(o)
        return True

    async def _advance_lock(self,ins):
        s=ins.symbol
        pending=self.store.lock_ioc(s) if self.live else None
        if pending:
            oid,baseline,attempted=pending
            if any(o.id==oid for o in self.orders):
                if time.time()-attempted>5:
                    await self._cancel(next(o for o in self.orders if o.id==oid))
                if time.time()-attempted>30: raise RuntimeError("Lock-shift IOC still not terminal")
                return True
            try:
                detail=await self.api.order(oid)
            except APIError as exc:
                if exc.status==404 and 0<=time.time()-attempted<=30: return True
                raise
            if str(detail.get("status","")).lower() not in ("filled","cancelled","canceled","rejected","expired"):
                if time.time()-attempted>30: raise RuntimeError("Lock-shift IOC terminal status unknown")
                return True
            filled=integer(detail["filled_qty"])
            side=str(detail.get("side",self.store.managed().get(oid,("",None))[1])).lower()
            if side not in ("buy","sell") or not 0<=filled<=1:
                raise RuntimeError("Unexpected lock-shift execution detail")
            expected=baseline+(filled if side=="buy" else -filled)
            if self.positions.get(s)!=expected:
                if time.time()-attempted>30: raise RuntimeError("Lock-shift fill and exchange position disagree")
                return True
            self.store.finish_lock(s)
            LOG.info("Lock shift result %s %s filled %s · position %s",s,side,filled,expected)
            return True # resume normal quotes only from the next fresh snapshot
        intent=self._lock_intent.get(s)
        if not intent: return False
        def abort(reason):
            self._lock_intent.pop(s,None)
            LOG.info("Lock shift aborted %s: %s",s,reason)
            return True
        if self.mode!="quoting" or self.maintenance_stage() or s in self.paused_symbols or self.guard.active(s) or intent["day"]!=day() or time.monotonic()>intent["deadline"]:
            return abort("expired or paused")
        existing=[o for o in self.orders if o.symbol==s]
        if existing:
            for o in existing:
                if o.status in ("open","partial"): await self._cancel(o)
            return True
        if self._futures_unconfirmed or self._futures_expected is not None or self._futures_fill_wait:
            return abort("fill/position reconciliation pending")
        # Confirm all prior quotes actually terminated without a race fill.
        results=await asyncio.gather(*(self.api.order(oid) for oid in intent["ids"]))
        if any(str(r.get("status","")).lower() not in ("cancelled","canceled","expired") for r in results):
            return abort("quote cancellation not clean")
        key=(s,intent["target_side"])
        if not self._credit_fresh(key):
            return abort("credit data stale")
        if credits(self.projections,day())[key]>intent["credit"]:
            return abort("credit increased")
        # Public book and account were re-read after the cancel; recheck the
        # competitor level and price now, never sweep a larger wall.
        b,positions,portfolio,raw=await asyncio.gather(
            self.api.book(ins),self.api.positions(self.instruments),self.api.portfolio(),self.api.orders_raw())
        if any(str(r.get("order_id")) not in self.store.managed() or str(r.get("futures_id"))==ins.ident for r in raw):
            return abort("order state changed")
        self.positions=positions
        self.cash=max(ZERO,dec(portfolio["available_balance"])-max(ZERO,dec(portfolio.get("margin_credit","0"))))
        self.books[s]=b
        top,depth=top_depth(b,intent["target_side"])
        pos=self.positions.get(s,0)
        side=intent["side"]
        if (top!=intent["price"] or depth!=1 or pos!=intent["baseline"]
                or not self._lock_params_ok(ins,side,top,pos)
                or not self._affordable(ins,side,top,1)):
            return abort("book, position, price or risk changed")
        if self.mode!="quoting" or self.maintenance_stage() or s in self.paused_symbols or self.guard.active(s) or not self._credit_fresh(key) or time.monotonic()>intent["deadline"]:
            return abort("paused, expired or stale")
        if credits(self.projections,day())[key]>intent["credit"]:
            return abort("credit increased")
        if not self.store.claim_action("lock_shift",s,"both",self.cfg.get("lock_shift_daily_limit",21),
                                       self.cfg.get("lock_shift_cooldown_seconds",60)):
            return abort("daily cap or cooldown")
        self._lock_intent.pop(s,None)
        count,_=self.store.action_count("lock_shift",s,"both")
        LOG.info("Lock shift attempt %s %s @ %s (%s/%s today)",s,side,top,count,self.cfg.get("lock_shift_daily_limit",21))
        await self._submit(ins,side,top,1,lock_baseline=pos)
        return True

    async def _maybe_repost(self,ins,old):
        if not self.live or not self.cfg.get("tenure_repost_enabled",True) or self.mode!="quoting" or ins.symbol in self.paused_symbols:
            return False
        if self.guard.active(ins.symbol,old.side):
            return False
        key=(ins.symbol,old.side)
        if not self.tenure.stalled(key,old) or not self._credit_fresh(key):
            return False
        if await self._prepare_lock(ins,old):
            return True
        if not self.store.claim_action("repost",ins.symbol,old.side,
                        self.cfg.get("repost_daily_limit",240),self.cfg.get("repost_cooldown_seconds",30)):
            return False
        self.tenure.begin_repost(key,old,time.monotonic())
        LOG.info("Tenure repost %s %s @ %s",ins.symbol,old.side,old.price)
        await self._cancel(old)
        return True

    def _exit_snapshot_fresh(self,ins):
        now=time.monotonic()
        max_age=max(2,self.cfg["poll_seconds"]*3+2)
        return (self._metadata_day==day() and
                0<=now-self.metadata_at<=self.cfg["metadata_seconds"]+max(2,self.cfg["poll_seconds"]*2) and
                self.snapshot_at and 0<=now-self.snapshot_at<=max_age and
                self.books.get(ins.symbol) is not None)

    def _exit_passive_price_ok(self,ins,side,price):
        if not self._exit_snapshot_fresh(ins): return False
        book=self.books[ins.symbol]
        if book.bid is not None and book.ask is not None and book.bid>=book.ask: return False
        lo,hi=self.guard.recovery_bounds(ins,side)
        if price<=ZERO or not lo<=price<=hi or floor_tick(price,ins.tick)!=price: return False
        if side=="sell": return book.bid is not None and price>book.bid
        return book.ask is not None and price<book.ask

    def _exit_maker_price(self,ins,side):
        book=self.books.get(ins.symbol)
        if book is None or (book.bid is not None and book.ask is not None and book.bid>=book.ask):
            return None
        lo,hi=self.guard.recovery_bounds(ins,side)
        if side=="sell":
            if book.bid is None: return None
            passive_floor=floor_tick(book.bid,ins.tick)+ins.tick
            price=max(lo,passive_floor)
            if price>hi: return None
            return price if self._exit_passive_price_ok(ins,side,price) else None
        if book.ask is None: return None
        passive_ceiling=ceil_tick(book.ask,ins.tick)-ins.tick
        price=min(hi,passive_ceiling)
        if price<lo: return None
        return price if self._exit_passive_price_ok(ins,side,price) else None

    def _exit_ioc_marketable(self,ins,side,price):
        if not self._exit_snapshot_fresh(ins): return False
        book=self.books[ins.symbol]
        if book.bid is not None and book.ask is not None and book.bid>=book.ask: return False
        lo,hi=self.guard.recovery_bounds(ins,side)
        if side=="sell":
            return price==lo and book.bid is not None and book.bid>=lo
        return price==hi and book.ask is not None and book.ask<=hi

    def _exit_notice(self,reason):
        if self._futures_exit_notice!=reason:
            self._futures_exit_notice=reason
            LOG.info("TXX.3 exit-only: %s",reason)

    async def _advance_futures_exit_ioc(self,ins):
        record=self.store.get("futures_exit_ioc")
        self._futures_exit_ioc=record
        if not record: return False
        oid=str(record.get("oid",""))
        attempted=float(record.get("attempted",0))
        age=max(0,time.time()-attempted)
        active=next((o for o in self.orders if o.id==oid),None)
        if active is None:
            active=next((o for o in self._futures_unconfirmed.values() if o.id==oid),None)
        if active:
            if age>=5: await self._cancel(active)
            if age>30: raise RuntimeError("TXX.3 exit IOC still active after 30 seconds")
            self._exit_notice("bounded IOC pending; waiting for terminal fill confirmation")
            return True
        if not record.get("terminal") or any(o.id==oid for o in self._futures_unconfirmed.values()):
            if age>30: raise RuntimeError("TXX.3 exit IOC terminal status is unknown")
            self._exit_notice("waiting for exit IOC terminal confirmation")
            return True
        expected=integer(record.get("expected_position",record.get("baseline",0)))
        if (self._futures_expected is not None or self._futures_fill_wait or
                self.positions.get(ins.symbol)!=expected):
            self._exit_notice("waiting for position/IOC fill reconciliation")
            return True
        filled=integer(record.get("accounted_filled",0))
        side=str(record.get("side",""))
        self.store.set("futures_exit_ioc",None)
        self.store.set("futures_exit_last_ioc",time.time())
        self._futures_exit_ioc=None
        self._exit_notice("")
        LOG.info("TXX.3 exit IOC confirmed · %s %d filled · position %+d",
                 side,filled,self.positions[ins.symbol])
        return True

    async def _manage_futures_exit(self,ins):
        if not self._futures_exit_only: return
        if not self.live:
            self._exit_notice("LIVE-only mode; no paper order was sent")
            return
        if self._futures_exit_ioc:
            await self._advance_futures_exit_ioc(ins)
            return
        if (self.mode not in ("quoting","liquidating") or self.maintenance_stage() or
                ins.symbol in self.paused_symbols):
            self._exit_notice("armed; waiting for TXX.3 quoting to resume")
            return
        if not self._exit_snapshot_fresh(ins):
            self._exit_notice("waiting for fresh reference and order book")
            return
        if (self.store.uncertain() or self._futures_unconfirmed or self._futures_expected is not None or
                self._futures_fill_wait or self.store.lock_ioc(ins.symbol) or self.store.seed_state(ins.symbol)[1]):
            self._exit_notice("waiting for position/order reconciliation")
            return
        if ins.symbol not in self.positions:
            self._exit_notice("waiting for synchronized position")
            return
        position=self.positions[ins.symbol]
        existing=[o for o in self.orders if o.symbol==ins.symbol]
        if position==0:
            if existing:
                for order in existing: await self._cancel(order)
                self._exit_notice("flat; cancelling remaining TXX.3 orders before pausing")
                return
            if any(self.store.managed().get(oid,(None,None))[0]==ins.symbol for oid in self._recent_ack):
                self._exit_notice("flat; waiting for accepted-order reconciliation")
                return
            self.paused_symbols.add(ins.symbol)
            self.store.set("paused_symbols",sorted(self.paused_symbols))
            self.store.set("futures_exit_only",False)
            self._futures_exit_only=False
            self.tenure.reset_symbol(ins.symbol)
            self._exit_notice("position flat; TXX.3 paused to prevent re-entry")
            self._event("✅ TXX.3 exit complete · flat; market paused to prevent re-entry")
            return

        side="sell" if position>0 else "buy"
        if existing:
            keep=(len(existing)==1 and existing[0].side==side and existing[0].qty==1 and
                  existing[0].status in ("open","partial") and
                  self._exit_passive_price_ok(ins,side,existing[0].price))
            if not keep:
                for order in existing: await self._cancel(order)
                self._exit_notice("removing non-reducing or out-of-collar orders before exit")
                return
            maker=existing[0]
            if maker.id in self._cancel_pending:
                await self._cancel(maker)
                self._exit_notice("waiting for reducing quote confirmation")
                return
        else:
            price=self._exit_maker_price(ins,side)
            if price is None:
                self._exit_notice("no safe passive reducing quote inside the recovery collar")
                return
            if not self._affordable(ins,side,price,1):
                self._exit_notice("reducing quote blocked by cash or exposure guard")
                return
            if await self._submit(ins,side,price,1,exit_maker=True):
                self._exit_notice(f"placing one reducing {'ASK' if side=='sell' else 'BID'}; no excess IOC until confirmed")
            return

        if maker.status not in ("open","partial"):
            self._exit_notice("waiting for the reducing quote to become active")
            return
        excess=abs(position)-1
        if excess<=0:
            self._exit_notice(f"keeping one reducing {'ASK' if side=='sell' else 'BID'}; no excess to IOC")
            return
        if time.time()-float(self.store.get("futures_exit_last_ioc",0))<5:
            self._exit_notice("keeping one reducing quote; IOC retry cooldown")
            return
        lo,hi=self.guard.recovery_bounds(ins,side)
        limit=lo if side=="sell" else hi
        if not self._exit_ioc_marketable(ins,side,limit):
            self._exit_notice("keeping one reducing quote; no executable opposing liquidity inside the recovery collar")
            return
        if await self._submit(ins,side,limit,excess,exit_ioc=True):
            self._exit_notice(f"one reducing quote retained; bounded IOC sent for {excess} excess")
        else:
            self._exit_notice("bounded IOC blocked by a changed book, position, or risk check")

    async def _quotes(self):
        if self.live and self.store.uncertain():
            raise RuntimeError("Unresolved create/replace journal; run reconcile after checking exchange")
        blocked=set()
        for ins in self.instruments.values():
            if self.mode not in ("quoting","liquidating") or self.maintenance_stage(): break
            self._update_recovery_latch(ins)
            if ins.symbol in self.paused_symbols:
                blocked.add(ins.symbol)
                # Reconcile already accepted IOCs; do not create new ones.
                if self.store.lock_ioc(ins.symbol): await self._advance_lock(ins)
                if ins.symbol==self.cfg["futures_symbol"] and self.store.get("futures_exit_ioc"):
                    await self._advance_futures_exit_ioc(ins)
                if self.store.seed_state(ins.symbol)[1]: await self._seed_bond(ins)
                for o in [o for o in self.orders if o.symbol==ins.symbol]:
                    if o.status in ("open","partial"): await self._cancel(o)
                continue
            if ins.symbol==self.cfg["futures_symbol"] and self.store.get("futures_exit_ioc"):
                blocked.add(ins.symbol)
                self._lock_intent.pop(ins.symbol,None)
                await self._advance_futures_exit_ioc(ins)
                continue
            if self._futures_exit_only and ins.symbol==self.cfg["futures_symbol"]:
                blocked.add(ins.symbol)
                self._lock_intent.pop(ins.symbol,None)
                await self._manage_futures_exit(ins)
                continue
            if self._recovery_required(ins):
                blocked.add(ins.symbol)
                self._lock_intent.pop(ins.symbol,None)
                if ins.symbol not in self._recovery_notices:
                    self.tenure.reset_symbol(ins.symbol)
                if self.store.lock_ioc(ins.symbol):
                    await self._advance_lock(ins)
                else:
                    await self._recover_inventory(ins)
                continue
            if ins.symbol in self._recovery_notices:
                self._recovery_notices.pop(ins.symbol,None)
                self.tenure.reset_symbol(ins.symbol)
                LOG.info("Inventory recovery %s: excess cleared; ordinary price guards restored",ins.symbol)
            if await self._advance_lock(ins) or await self._seed_bond(ins):
                blocked.add(ins.symbol)
        pairs=[(s,side) for s in self.instruments for side in ("buy","sell") if s not in blocked]
        pairs.sort(key=lambda k:(self.scores.get(k,ZERO),k[0]=="TXX.3"),reverse=True)
        for s,side in pairs:
            if self.mode not in ("quoting","liquidating") or self.maintenance_stage(): break
            if s in blocked or s in self.paused_symbols or s in self._lock_intent or self.store.lock_ioc(s): continue
            ins=self.instruments[s]
            existing=[o for o in self.orders if o.symbol==s and o.side==side]
            if len(existing)>1:
                for o in existing: await self._cancel(o)
                continue
            old=existing[0] if existing else None
            if old and old.id in self._cancel_pending:
                await self._cancel(old) # retry if worker has not confirmed after five seconds
                continue
            if old and old.status not in ("open","partial"):
                continue
            pos=self.positions.get(s,0)
            qty=self.cfg["quote_quantity"]
            permitted=True
            if self.mode=="liquidating":
                permitted=(pos>0 and side=="sell") or (pos<0 and side=="buy")
                qty=min(qty,abs(pos))
            elif side=="sell" and (ins.kind=="bond" or not self.cfg["allow_futures_short"]):
                qty=min(qty,max(pos,0))
            capacity=self._inventory_capacity(ins,side,old)
            if capacity is not None:
                self._inventory_notice(ins,side,capacity)
                qty=min(qty,capacity)
            if old and old.qty>qty: # quantity changes handled via cancel then fresh order
                await self._cancel(old)
                continue
            if old: qty=old.qty # retain remaining queue quantity
            lo,hi=self.guard.bounds(ins)
            if ins.kind=="bond" and side=="sell":
                lo=max(lo,self._bond_exit_floor(ins))
            def hold_existing():
                if not old or not permitted or qty<=0 or not lo<=old.price<=hi: return None
                b=self.books[s]
                if b.bid is not None and b.ask is not None and b.bid>=b.ask: return None
                if side=="buy" and b.ask is not None and old.price>=b.ask: return None
                if side=="sell" and b.bid is not None and old.price<=b.bid: return None
                return old.price
            cooling=self.guard.active(s,side)
            price=(hold_existing() if cooling else target(ins,self.books[s],side,old,dec(self.cfg["price_collar"]),(lo,hi))) if permitted and qty>0 else None
            if price is not None and not cooling and self.guard.assess(s,side,price,old.price if old else None):
                cooling=True
                price=hold_existing()
                # Cancel in-flight lock intent on the instrument; no new aggressive actions.
                self._lock_intent.pop(s,None)
                self.tenure.reset_symbol(s)
                LOG.warning("Bidding war %s %s: %ss cooldown; %s",s,side,self.cfg.get("chase_cooldown_seconds",60),"retain only safe quote" if price is not None else "no safe resting quote")
            if price is None or not self._affordable(ins,side,price,qty,old):
                if old: await self._cancel(old)
                continue
            if old and price==old.price:
                if not cooling and await self._maybe_repost(ins,old) and s in self._lock_intent:
                    blocked.add(s)
                continue
            if s in self.paused_symbols or self.mode not in ("quoting","liquidating") or self.maintenance_stage(): continue
            if await self._submit(ins,side,price,qty,old):
                self.guard.record(s,side,price,old.price if old else None)
        if self.mode=="liquidating" and not any(self.positions.values()) and not self.orders:
            self.mode="paused"

    def _observe_adaptive_prices(self):
        if self.mode!="quoting" or self.maintenance_active or self.maintenance_stage() or self.store.uncertain():
            self.guard.reset_adaptation()
            return
        now=time.monotonic()
        et_day=day()
        if self._metadata_day!=et_day:
            self.guard.reset_adaptation()
            return
        for sym,ins in self.instruments.items():
            if sym in self.paused_symbols or sym not in self.books or self.store.lock_ioc(sym) or self.store.seed_state(sym)[1]:
                self.guard.reset_adaptation(sym,"market paused or IOC pending")
                continue
            moved=self.guard.observe(ins,self.books[sym],self.orders,self.metadata_at,now,et_day)
            if moved:
                self.tenure.reset_symbol(sym)
                self._lock_intent.pop(sym,None)
                LOG.info("Adaptive price %s: anchor %s → %s; confirmed reference %s · %s",sym,*moved,ins.ref,self.guard.adaptation_status(ins,et_day))

    async def cycle(self):
        async with self.lock:
            started=time.monotonic()
            await self._snapshot()
            self.snapshot_at=time.monotonic()
            self.snapshot_times.append(self.snapshot_at-started)
            self._observe_bond_inventory()
            self._record_tenure()
            self._credit_events()
            self._observe_adaptive_prices()
            if self.mode in ("quoting","liquidating"):
                await self._quotes()
            self.last_cycle=time.time()
            self.cycle_times.append(time.monotonic()-started)
            self.failures=0
            self.last_error=""

    async def reconcile_txx3(self, confirmed_position, reviewed_order_history):
        """Manually clear TXX-only ambiguity after owner review and stable exchange reads.

        During exit-only reconciliation, preserve one known reducing maker quote
        while requiring the exit IOC and every other TXX order to be gone.
        """
        symbol=self.cfg["futures_symbol"]
        if not self.live:
            return "TXX.3 manual reconciliation is available only in LIVE mode."
        if not reviewed_order_history:
            return "Not reconciled. Review TSE's TXX.3 position and order history, then confirm the prompt."
        try:
            confirmed_position=int(confirmed_position)
        except (TypeError,ValueError):
            return "Position must be the exact signed TXX.3 net position shown by TSE."
        async with self.lock:
            if symbol not in self.instruments:
                return "TXX.3 is not available in the current instrument snapshot."
            if self.store.lock_ioc(symbol):
                return "A lock-shift TXX.3 IOC is still being tracked; let its fill reconciliation finish first."

            exit_ioc=self.store.get("futures_exit_ioc")
            if exit_ioc is not None:
                if not isinstance(exit_ioc,dict) or not exit_ioc.get("oid"):
                    return "Not reconciled: the saved TXX.3 exit IOC record is invalid."
                exit_ioc_oid=str(exit_ioc["oid"])
            else:
                exit_ioc_oid=None

            ins=self.instruments[symbol]
            active_status={"pending","open","partial","pending_trigger","triggered"}
            snapshots=[]
            retained_orders=None
            managed=self.store.managed()
            for attempt in range(3):
                raw,positions=await asyncio.gather(self.api.orders_raw(),self.api.positions(self.instruments))
                txx_orders=[r for r in raw if str(r.get("futures_id",""))==ins.ident or
                            str(r.get("symbol",""))==symbol]
                if exit_ioc_oid and any(str(r.get("order_id",""))==exit_ioc_oid for r in txx_orders):
                    return "Not reconciled: TSE still lists the dedicated TXX.3 exit IOC as active. Wait for it to disappear, then retry."
                if symbol not in positions:
                    return "Not reconciled: TSE did not return a TXX.3 position."

                position=positions[symbol]
                retained=[]
                if txx_orders:
                    # The only permitted live order is the existing one-lot
                    # exit maker. All other TXX orders can change position
                    # after the manual snapshot and must be cleared first.
                    if not exit_ioc or len(txx_orders)!=1:
                        return (f"Not reconciled: TSE still reports {len(txx_orders)} active TXX.3 order(s). "
                                "Only the single reducing exit limit can remain during exit-IOC reconciliation.")
                    row=txx_orders[0]
                    oid=str(row.get("order_id",""))
                    if not oid or oid not in managed or managed[oid][0]!=symbol:
                        return "Not reconciled: the remaining TXX.3 order is not a known bot-managed quote. Review or cancel it first."
                    try:
                        order=Order.parse(row,ins)
                    except (KeyError,TypeError,ValueError) as exc:
                        return f"Not reconciled: TSE returned an invalid remaining TXX.3 order ({exc})."
                    reducing_side="buy" if position<0 else "sell" if position>0 else None
                    if (order.id==exit_ioc_oid or order.status not in ("open","partial") or
                            order.id in self._cancel_pending or order.qty!=1 or
                            reducing_side is None or order.side!=reducing_side or abs(position)<1):
                        return "Not reconciled: the remaining TXX.3 order is not one confirmed, reducing one-lot limit. Review or cancel it first."
                    retained=[order]
                if retained_orders is None:
                    retained_orders=retained
                elif retained!=retained_orders:
                    return "Not reconciled: the remaining TXX.3 order changed during checks. Retry after it settles."

                snapshots.append(position)
                if attempt<2:
                    await asyncio.sleep(1)
            if len(set(snapshots))!=1:
                return f"Not reconciled: TXX.3 position changed during checks ({', '.join(f'{p:+d}' for p in snapshots)}). Retry after it settles."
            actual=snapshots[-1]
            if actual!=confirmed_position:
                return f"Not reconciled: TSE reports {actual:+d}, but you entered {confirmed_position:+d}. Retry with the current TSE position."

            known_ids=set(self._futures_unconfirmed)
            known_ids.update(oid for oid in self._recent_ack if managed.get(oid,(None,None))[0]==symbol)
            known_ids.update(oid for oid in self.store.unseen() if managed.get(oid,(None,None))[0]==symbol)
            if exit_ioc_oid:
                known_ids.add(exit_ioc_oid)
            retained_id=retained_orders[0].id if retained_orders else None
            for oid in sorted(known_ids):
                try:
                    detail=await self.api.order(oid)
                except APIError as exc:
                    if exc.status==404:
                        if oid==retained_id:
                            return "Not reconciled: the remaining TXX.3 limit is listed as open but its order detail is unavailable. Retry after TSE updates it."
                        continue # owner confirmation plus three empty/stable reads covers an unindexed terminal order
                    raise
                status=str(detail.get("status","")).lower()
                if status in active_status:
                    if oid!=retained_id:
                        return f"Not reconciled: TSE still reports a tracked TXX.3 order as {status}. Wait for it to finish, then retry."
                elif oid==retained_id:
                    return "Not reconciled: the remaining TXX.3 limit appears active in the order list but terminal by ID. Retry after TSE updates it."

            pending=[row for row in self.store.uncertain() if row[2]==symbol]
            self.store.acknowledge(symbol)
            for oid in known_ids:
                self.store.seen(oid)
                self._recent_ack.pop(oid,None)
            self._futures_unconfirmed={}
            self._futures_fill_wait={}
            self._futures_expected=None
            self._futures_reconcile_probe=None
            self.positions[symbol]=actual
            self._futures_exit_ioc=None
            if exit_ioc:
                # Avoid firing another bounded IOC in the instant the owner
                # clears an old fill record.
                self.store.set("futures_exit_ioc",None)
                self.store.set("futures_exit_last_ioc",time.time())
            self._futures_unconfirmed={}
            self.orders=[o for o in self.orders if o.symbol!=symbol]+(retained_orders or [])
            self._cancel_pending={oid:ts for oid,ts in self._cancel_pending.items()
                                  if managed.get(oid,(None,None))[0]!=symbol}
            LOG.warning("Owner manually reconciled %s at %+d after three stable position reads; %d TXX journal item(s), %d order reference(s)",
                        symbol,actual,len(pending),len(known_ids))
            kept=" · kept one reducing exit limit" if retained_orders else " · no active TXX.3 orders"
            self._event(f"✅ {symbol} manually reconciled · position {actual:+d}{kept}")
            other_pending=self.store.uncertain()
            if self.mode in ("quoting","liquidating") and not other_pending:
                if symbol in self.paused_symbols:
                    return f"TXX.3 reconciled at {actual:+d}{kept}. TXX.3 remains individually paused; use /resume for TXX.3."
                if self.maintenance_stage():
                    return f"TXX.3 reconciled at {actual:+d}{kept}. Trading will resume after market maintenance."
                return f"TXX.3 reconciled at {actual:+d}{kept} after three stable reads. Normal price and inventory guards still apply on the next cycle."
            if other_pending:
                return (f"TXX.3 reconciled at {actual:+d}{kept}. "
                        f"The bot still has {len(other_pending)} unresolved write(s) elsewhere, so quoting remains globally blocked.")
            return f"TXX.3 reconciled at {actual:+d}{kept}. Bot is paused; run /start when you want quoting resumed."

    async def cancel_all(self,symbol=None):
        if not self.live:
            p=self._paper_read()
            matching=[x for x in p["orders"] if symbol is None or x["symbol"]==symbol]
            count=len(matching)
            p["orders"]=[x for x in p["orders"] if symbol is not None and x["symbol"]!=symbol]
            self.store.set("paper",p)
            self.orders=[o for o in self.orders if symbol is not None and o.symbol!=symbol]
            return f"Cancelled {count} simulated orders."
        errors=[]
        managed={oid:meta for oid,meta in self.store.managed().items() if symbol is None or meta[0]==symbol}
        try:
            raw=await self.api.orders_raw()
            for r in raw:
                oid=str(r["order_id"])
                if oid in managed:
                    try: await self.api.cancel(oid)
                    except Exception as e: errors.append(f"{oid}: {e}")
            # Wait for worker acknowledgments; check known accepted-but-not-listed too.
            for oid in self._recent_ack:
                if oid in managed and oid not in {str(x["order_id"]) for x in raw}:
                    try:
                        detail=await self.api.order(oid)
                        if detail.get("status") not in ("filled","cancelled","canceled","rejected","expired"):
                            await self.api.cancel(oid)
                    except Exception as e: errors.append(f"{oid}: {e}")
            await asyncio.sleep(1)
            still=[r for r in await self.api.orders_raw() if str(r["order_id"]) in managed]
            for oid in list(self._recent_ack):
                if oid not in managed: continue
                detail=await self.api.order(oid)
                if detail.get("status") not in ("filled","cancelled","canceled","rejected","expired") and not any(str(r["order_id"])==oid for r in still):
                    still.append(detail)
                if detail.get("status") in ("filled","cancelled","canceled","rejected","expired"):
                    self.store.seen(oid)
                    self._recent_ack.pop(oid,None)
            if still: errors.append(f"{len(still)} managed order(s) still active or pending")
        except Exception as e:
            errors.append(str(e))
        if any(symbol is None or r[2]==symbol for r in self.store.uncertain()):
            errors.append("Unknown create/replace outcome: inspect TSE manually")
        if not errors:
            self.orders=[o for o in self.orders if symbol is not None and o.symbol!=symbol]
        return "Cancellation not fully verified: "+"; ".join(errors) if errors else "No active managed orders found after cancellation."

    def _event(self, message):
        self.store.event(("[PAPER] " if not self.live else "")+message)

    def _queue_txx_reconciliation_alert(self,detail):
        if self._txx_reconcile_alerted:
            return
        message=(f"⚠️ **TXX.3 reconciliation needs attention** · {clean(detail)[:650]}. "
                 "Check TSE position and order history before retrying /reconcile_txx3.")
        self.store.event(OWNER_PING_PREFIX+message,f"txx-reconciliation:{uuid4()}")
        self._txx_reconcile_alerted=True

    def _refresh_txx_reconciliation_alert(self,error=None):
        """Ping the owner once when a TXX.3 reconciliation block lasts 30s."""
        symbol=self.cfg["futures_symbol"]
        issues=[]
        exit_ioc=self.store.get("futures_exit_ioc")
        if exit_ioc is not None:
            if isinstance(exit_ioc,dict):
                oid=str(exit_ioc.get("oid") or "unknown IOC")
                expected=exit_ioc.get("expected_position",exit_ioc.get("baseline"))
                reported=self.positions.get(symbol)
                if expected is not None and reported is not None:
                    try:
                        expected=integer(expected)
                    except (TypeError,ValueError):
                        issues.append(f"exit IOC {oid} has an invalid saved position")
                    else:
                        if expected!=reported:
                            issues.append(f"exit IOC {oid} position differs: expected {expected:+d}, TSE reports {reported:+d}")
                if not exit_ioc.get("terminal"):
                    issues.append(f"exit IOC {oid} has no terminal exchange confirmation")
                elif not any(x.startswith(f"exit IOC {oid} position differs") for x in issues):
                    issues.append(f"exit IOC {oid} is still awaiting final cleanup")
            else:
                issues.append("saved exit IOC state is invalid")

        lock=self.store.lock_ioc(symbol)
        if lock:
            issues.append(f"lock-shift IOC {lock[0]} is still awaiting fill/position confirmation")
        for oid,order in self._futures_unconfirmed.items():
            if not exit_ioc or oid!=str(exit_ioc.get("oid","")):
                issues.append(f"{order.side.upper()} limit order {oid} has no confirmed terminal fill state")
        expected=self._futures_expected
        reported=self.positions.get(symbol)
        if expected is not None and reported is not None and expected!=reported:
            issues.append(f"position is unresolved: expected {expected:+d}, TSE reports {reported:+d}")
        for (s,side),qty in self._futures_fill_wait.items():
            if s==symbol:
                issues.append(f"{side.upper()} fill is waiting for TSE position confirmation at {qty:+d}")

        managed=self.store.managed()
        active_ids={o.id for o in self.orders if o.symbol==symbol}
        for oid in self._recent_ack:
            if managed.get(oid,(None,None))[0]==symbol and oid not in active_ids:
                issues.append(f"accepted order {oid} has not appeared in the active TSE order list")
        for oid in self._cancel_pending:
            if managed.get(oid,(None,None))[0]==symbol:
                issues.append(f"cancellation of limit order {oid} is still unconfirmed")
        for token,action,pending_symbol,_detail in self.store.uncertain():
            if pending_symbol==symbol:
                issues.append(f"{action or 'order'} write {token} remains unresolved")

        if isinstance(error,ReconciliationPending) and error.symbol==symbol:
            issues.append(str(error))
        elif error is not None:
            message=str(error)
            lower=message.lower()
            if symbol in message and any(word in lower for word in ("reconcil","order","ioc","fill","position")):
                issues.append(message[:180])

        if not issues:
            self._txx_reconcile_since=None
            self._txx_reconcile_alerted=False
            return
        now=time.monotonic()
        if self._txx_reconcile_since is None:
            self._txx_reconcile_since=now
        if self._txx_reconcile_alerted or now-self._txx_reconcile_since<30:
            return
        summary="; ".join(dict.fromkeys(issues))[:650]
        self._queue_txx_reconciliation_alert(f"unresolved for 30s: {summary}")

    def _selected(self,symbol):
        return symbol in self.instruments or symbol==self.cfg["futures_symbol"] or symbol in self.cfg.get("bond_symbols",[])

    async def exit_futures_inventory(self):
        """Arm TXX.3 exit-only mode after an explicit owner command."""
        symbol=self.cfg["futures_symbol"]
        if not self.live:
            return "TXX.3 exit-only is available in LIVE mode only; no orders were changed."
        if symbol not in self.instruments:
            return "TXX.3 is not active in the current instrument snapshot."
        if self.mode!="quoting":
            return "Start normal quoting first, then run /exit_txx3."
        if self.maintenance_stage() or self.maintenance_active:
            return "TXX.3 exit-only cannot start during market maintenance."
        async with self.lock:
            if self._futures_exit_only:
                return "TXX.3 exit-only is already active. Use /cancel_txx3_exit to stop it."
            if self.store.uncertain():
                return "Blocked by an unresolved order write; inspect TSE before arming exit-only."
            if (self.store.lock_ioc(symbol) or self.store.seed_state(symbol)[1] or
                    self.store.get("futures_exit_ioc") or symbol in self._lock_intent):
                return "Blocked while another TXX.3 IOC or lock-shift is being reconciled."
            await self._snapshot()
            self.snapshot_at=time.monotonic()
            if (self.store.uncertain() or self._futures_unconfirmed or self._futures_expected is not None or
                    self._futures_fill_wait or symbol not in self.positions):
                return "Blocked until TXX.3 position and orders are synchronized."
            self.store.set("futures_exit_only",True)
            self._futures_exit_only=True
            self._lock_intent.pop(symbol,None)
            self._event("🔄 TXX.3 exit-only enabled · keep one reducing limit; bounded IOC for excess")
            await self._manage_futures_exit(self.instruments[symbol])
            position=self.positions.get(symbol,0)
            if not self._futures_exit_only:
                return "TXX.3 is already flat; it has been paused to prevent re-entry."
            side="ASK" if position>0 else "BID" if position<0 else "reducing quote"
            return (f"TXX.3 exit-only active · position {position:+d} · keep one reducing {side}; "
                    f"bounded IOC only for inventory beyond one · {self._futures_exit_notice or 'waiting for next cycle'}")

    async def cancel_futures_exit(self):
        """Disarm exit-only mode and leave TXX.3 paused until explicitly resumed."""
        symbol=self.cfg["futures_symbol"]
        if not self._futures_exit_only:
            return "TXX.3 exit-only is not active."
        if self.store.get("futures_exit_ioc"):
            return "A bounded TXX.3 IOC is still being reconciled; wait for it to finish before cancelling exit-only."
        self._futures_exit_only=False
        self.store.set("futures_exit_only",False)
        self.paused_symbols.add(symbol)
        self.store.set("paused_symbols",sorted(self.paused_symbols))
        async with self.lock:
            self._lock_intent.pop(symbol,None)
            self.tenure.reset_symbol(symbol)
            result=await self.cancel_all(symbol)
            self._exit_notice("exit-only disabled; TXX.3 paused")
            return (f"TXX.3 exit-only disabled and market paused · {result} "
                    "Use /resume TXX.3 to return to ordinary guarded quoting.")

    async def pause_symbol(self,symbol):
        s=symbol.strip().upper()
        if not self._selected(s): return "Unknown or unselected instrument."
        # Set the inhibit flag before waiting for an in-flight trading cycle.
        self.paused_symbols.add(s)
        self.guard.reset_adaptation(s,"market paused")
        self.store.set("paused_symbols",sorted(self.paused_symbols))
        async with self.lock:
            self._lock_intent.pop(s,None)
            self.tenure.reset_symbol(s)
            if self.maintenance_stage()=="closed" and self.live:
                return f"⏸️ **{s} paused** · cancellation deferred until market reopens."
            result=await self.cancel_all(s)
            LOG.info("Market paused %s: %s",s,result)
            return f"⏸️ **{s} paused** · {result}\nOther markets unchanged."

    async def resume_symbol(self,symbol):
        s=symbol.strip().upper()
        if not self._selected(s): return "Unknown or unselected instrument."
        async with self.lock:
            if s not in self.paused_symbols: return f"{s} is not individually paused."
            if self.maintenance_stage() or self.maintenance_active:
                return "Market maintenance; resume the instrument after reopening."
            if s==self.cfg["futures_symbol"] and self.store.get("futures_exit_ioc"):
                return "TXX.3 exit IOC is still being reconciled; resume after its terminal status and position are confirmed."
            if self.live and self.store.uncertain():
                return "Blocked by unresolved write journal; inspect exchange before resuming."
            result=await self.cancel_all(s)
            if result.startswith("Cancellation not fully"):
                return f"{s} remains paused. {result}"
            self.paused_symbols.remove(s)
            self.store.set("paused_symbols",sorted(self.paused_symbols))
            self.tenure.reset_symbol(s)
            LOG.info("Market resumed %s",s)
            return f"▶️ **{s} resumed** · {'quoting permitted' if self.mode=='quoting' else 'global mode: '+self.mode}. Price guards remain active."

    async def stop(self, *, automatic=False):
        if not automatic:
            self._auto_restart_at=None
            self._auto_restart_mode=None
        was_active=self.mode!="paused" or self.resume_mode!="paused"
        self.mode="paused" # immediately inhibit further submissions inside any running cycle
        self.guard.reset_adaptation()
        self.resume_mode="paused"
        async with self.lock:
            self._observed={}
            self.tenure.reset()
            self._lock_intent.clear()
            if self.live and self.maintenance_stage()=="closed":
                if was_active: self._event("⏸️ Stopped · market offline.")
                return "Paused; market offline. Managed cancellation will be verified at reopening."
            result=await self.cancel_all()
            if was_active: self._event("⏸️ Trading stopped.")
            if result.startswith("Cancellation not fully"):
                self._event("⚠️ Order cancellation incomplete; check TSE.")
            return result

    async def start(self, liquidate=False):
        self._auto_restart_at=None
        self._auto_restart_mode=None
        async with self.lock:
            if self.live and self.store.uncertain():
                return "Blocked: unresolved write journal. Inspect TSE and run reconcile."
            if self.maintenance_stage() or self.maintenance_active:
                self.resume_mode="liquidating" if liquidate else "quoting"
                self.mode="paused"
                self._event("▶️ Armed for market reopening.")
                return f"Maintenance pause: {self.resume_mode} requested for reopening."
            if liquidate:
                result=await self.cancel_all()
                if self.live and result.startswith("Cancellation not fully"):
                    self.mode="paused"
                    return result
            previous=self.mode
            self.mode="liquidating" if liquidate else "quoting"
            if self.mode!=previous:
                self.guard.reset_adaptation()
                self._event("▶️ Liquidation started." if liquidate else "▶️ Trading started.")
            self.failures=0
            return f"{'LIVE' if self.live else 'PAPER'} {self.mode} enabled."

    def _schedule_auto_restart(self,mode,reason):
        self._auto_restart_mode=mode
        self._auto_restart_at=time.monotonic()+AUTO_RESTART_DELAY_SECONDS
        self._event(f"🔁 Auto-retry scheduled in {AUTO_RESTART_DELAY_SECONDS}s · {clean(reason)[:140]}")

    async def _attempt_auto_restart(self):
        mode=self._auto_restart_mode
        self._auto_restart_at=None
        self._auto_restart_mode=None
        if not mode:
            return
        if self.live and self.store.uncertain():
            self._event("⚠️ Auto-restart held · unresolved write needs manual reconciliation.")
            LOG.warning("Automatic restart held by unresolved write journal")
            return
        try:
            result=await self.start(liquidate=(mode=="liquidating"))
        except Exception as e:
            self.last_error=str(e)
            if self.live and self.store.uncertain():
                self._event("⚠️ Auto-restart held · unresolved write needs manual reconciliation.")
                LOG.warning("Automatic restart held by unresolved write journal: %s",e)
            else:
                self._schedule_auto_restart(mode,str(e))
            return
        if self.mode==mode:
            self._event(f"🔄 **Trading auto-restarted** · {mode} after API recovery.")
            LOG.info("Automatic restart enabled %s after API failure cooldown",mode)
        elif result.startswith("Maintenance pause"):
            LOG.info("Automatic restart armed for market reopening")
        elif self.live and self.store.uncertain():
            self._event("⚠️ Auto-restart held · unresolved write needs manual reconciliation.")
            LOG.warning("Automatic restart held by unresolved write journal")
        else:
            self._schedule_auto_restart(mode,result)

    async def run(self):
        # Bounty fetch independent of the fast loop.
        async def reporting():
            while not self.shutdown:
                await self.refresh_bounties()
                await self.refresh_missing_credit()
                await asyncio.sleep(15)
        async def tenure_reporting():
            while not self.shutdown:
                started=time.monotonic()
                await self.refresh_tenure()
                await asyncio.sleep(max(0.25,self.cfg.get("tenure_poll_seconds",3)-(time.monotonic()-started)))
        report=asyncio.create_task(reporting())
        credit_task=asyncio.create_task(tenure_reporting()) if self.live else None
        notifications=asyncio.create_task(live_log_loop(self)) if self.live else None
        try:
            while not self.shutdown:
                start=time.monotonic()
                try:
                    if await self.maintenance_gate():
                        self._refresh_txx_reconciliation_alert()
                        await asyncio.sleep(1)
                        continue
                    await self.cycle()
                    self._refresh_txx_reconciliation_alert()
                except ReconciliationPending as e:
                    self._refresh_txx_reconciliation_alert(e)
                    if self.last_error!=str(e):
                        LOG.info("Awaiting exchange reconciliation: %s",e)
                    self.last_error=str(e)
                    self.tenure.suspend_observations(e.symbol)
                    self.guard.reset_adaptation()
                    self._observed={}
                    # No new write while an acceptance is unreconciled. This is
                    # normal worker lag until the 30s timeout in _snapshot.
                except Exception as e:
                    self._refresh_txx_reconciliation_alert(e)
                    self.failures+=1
                    self.last_error=str(e)
                    self._observed={}
                    self.guard.reset_adaptation()
                    self.tenure.reset()
                    self._lock_intent.clear()
                    LOG.warning("Cycle failed (%d): %s",self.failures,e)
                    if self.failures>=self.cfg["max_failures"] or (self.live and self.store.uncertain()):
                        if self.mode!="paused":
                            restart_mode=self.mode if not (self.live and self.store.uncertain()) else None
                            if restart_mode:
                                self._auto_restart_mode=restart_mode
                                self._auto_restart_at=time.monotonic()+AUTO_RESTART_DELAY_SECONDS
                                self._event(f"🔁 Automatic restart scheduled in {AUTO_RESTART_DELAY_SECONDS}s after repeated cycle failures.")
                            else:
                                self._auto_restart_mode=None
                                self._auto_restart_at=None
                                self._event("⚠️ Auto-restart held · unresolved write needs manual reconciliation.")
                            self._event(f"⚠️ **Trading paused** · {clean(self.last_error)[:220]}")
                            LOG.error("Paused: %s",await self.stop(automatic=True))
                if self._auto_restart_at is not None and time.monotonic()>=self._auto_restart_at:
                    await self._attempt_auto_restart()
                delay=max(0.1,self.cfg["poll_seconds"]-(time.monotonic()-start))
                if self.failures: delay=max(delay,min(30,2**min(self.failures,5)))
                await asyncio.sleep(delay)
        finally:
            tasks=[t for t in (report,credit_task,notifications) if t]
            for t in tasks: t.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)

    def status(self):
        retry=("inactive" if self._auto_restart_at is None else f"in {max(0,int(self._auto_restart_at-time.monotonic()+0.999))}s")
        return (f"{'LIVE' if self.live else 'PAPER'} | {self.mode}\n"
                f"Cash available (estimated): ${self.cash:,.2f}\n"
                f"Instrument count: {len(self.instruments)} | working orders: {len(self.orders)}\n"
                f"Configured poll target: {self.cfg['poll_seconds']}s\n"
                f"Median snapshot / cycle: {self._latency_summary()}\n"
                f"Trading API median / p95: {self._api_latency_summary()}\n"
                f"Lock shifts: {self.store.action_count('lock_shift',self.cfg['futures_symbol'],'both')[0]}/{self.cfg.get('lock_shift_daily_limit',21)} today ET ({'enabled' if self.cfg.get('lock_shift_enabled',False) else 'disabled'})\n"
                f"Futures inventory: {self._inventory_report()}\n"
                f"Inventory recovery: {self._recovery_notices.get(self.cfg['futures_symbol'],'inactive')}\n"
                f"TXX.3 exit-only: {'active' if self._futures_exit_only else 'inactive'}"
                f"{(' · '+self._futures_exit_notice) if self._futures_exit_notice else ''}\n"
                f"Paused markets: {', '.join(sorted(self.paused_symbols)) or 'none'}\n"
                f"Chase cooldowns: {self._cooldown_report()}\n"
                f"Maintenance: {('paused; resume '+self.resume_mode+'; '+self.maintenance_notice) if self.maintenance_active else 'inactive'}\n"
                f"Last successful cycle: {datetime.fromtimestamp(self.last_cycle,ZoneInfo('America/New_York')).strftime('%H:%M:%S ET') if self.last_cycle else 'none'}\n"
                f"Error: {self.last_error or 'none'}\n"
                f"Auto-restart: {retry}")
    def _inventory_report(self):
        s=self.cfg["futures_symbol"]
        limit=self.cfg.get("futures_position_limit",20)
        if s not in self.positions: return f"unknown / ±{limit}"
        p=self.positions[s]
        buys=sum(o.qty for o in self.orders if o.symbol==s and o.side=="buy")
        sells=sum(o.qty for o in self.orders if o.symbol==s and o.side=="sell")
        blocked=[]
        high=max(p,self._futures_fill_wait.get((s,"buy"),p))
        low=min(p,self._futures_fill_wait.get((s,"sell"),p))
        for side,label,at_limit in (("buy","BID",high>=limit),("sell","ASK",low<=-limit)):
            if at_limit or any(o.symbol==s and o.side==side for o in self._futures_unconfirmed.values()): blocked.append(label)
        waiting=" · fill/position confirmation pending" if self._futures_fill_wait or self._futures_unconfirmed else ""
        if self._futures_reconcile_probe:
            expected,reported,start,_,_=self._futures_reconcile_probe
            waiting+=f" · watchdog {min(30,int(time.monotonic()-start))}/30s (expected {expected:+d}, exchange {reported:+d})"
        return f"{p:+d} / ±{limit} · working +{buys}/-{sells}"+(" · blocked "+"/".join(blocked) if blocked else "")+waiting

    def _cooldown_report(self):
        active=[]
        for sym in self.instruments:
            for side in ("buy","sell"):
                n=self.guard.remaining(sym,side)
                if n>0: active.append(f"{sym} {'BID' if side=='buy' else 'ASK'} {int(n)+1}s")
        return ", ".join(active) or "none"

    def config_report(self):
        c=self.cfg
        def flag(key,default=False): return "On" if c.get(key,default) else "Off"
        def pct(value): return f"{dec(value)*100:g}%"
        def cash(key): return f"R${dec(c[key]):,.2f}"
        lines=["**⚙️ Bot configuration**",
               "**Trading**",
               f"Budget {cash('budget')} · per market {cash('per_symbol_cap')} · reserve {cash('cash_reserve')}",
               f"Quote ×{c['quote_quantity']} · futures shorts {flag('allow_futures_short')}",
               f"Futures inventory limit: ±{c.get('futures_position_limit',20)} contracts (including same-side working and pending orders)",
               f"Inventory recovery {flag('inventory_recovery_enabled',True)} · trigger ±{c.get('futures_position_limit',20)} → target ±{self._recovery_target()} · 1 passive contract · {c.get('inventory_recovery_cooldown_seconds',30)}s mutation cooldown",
               f"Recovery reference collar: adverse ≤{pct(min(dec(c['price_collar']),dec(c.get('inventory_recovery_adverse_collar','0.025'))))} · favorable ≤{pct(c.get('inventory_recovery_favorable_collar','0.05'))}",
               f"Markets: {c['futures_symbol']}, {', '.join(c['bond_symbols'])} · bond tick {c['bond_tick']}",
               "**Timing**",
               f"Book {c['poll_seconds']}s · credit {c.get('tenure_poll_seconds',3)}s · stall {c.get('tenure_stall_seconds',12)}s · max credit age {c.get('tenure_max_age_seconds',15)}s",
               f"Metadata {c['metadata_seconds']}s · standings {c['standings_seconds']}s · history {c['bounty_refresh_seconds']}s",
               "**Bounty recovery**",
               f"Repost {flag('tenure_repost_enabled',True)} · {c.get('repost_cooldown_seconds',30)}s cooldown · {c.get('repost_daily_limit',240)}/side/day",
               f"Lock shift {flag('lock_shift_enabled')} · {c.get('lock_shift_daily_limit',21)}/day · {c.get('lock_shift_cooldown_seconds',60)}s cooldown · position limit {c.get('lock_shift_max_position',5)}",
               "**Price protection**",
               f"Rolling collar ±{pct(c['price_collar'])} · ET anchor collar ±{pct(c.get('daily_price_collar',c['price_collar']))}",
               f"Adaptive {flag('adaptive_price_enabled',True)} · {self.guard.option('adaptive_confirm_seconds')}s confirmation + 3 reference reads · {pct(self.guard.option('adaptive_step_limit'))} normal step",
               f"Max anchor drift: futures {pct(self.guard.option('adaptive_futures_max_drift'))} · bonds {pct(self.guard.option('adaptive_bond_max_drift'))} · manual overrides pinned",
               f"Evidence: drift ≤{pct(self.guard.option('adaptive_stability'))} · spread ≤{pct(self.guard.option('adaptive_max_spread'))} · reference agreement ≤{pct(self.guard.option('adaptive_reference_agreement'))}",
               f"One-sided futures confirmation {flag('adaptive_futures_one_sided_enabled',True)} · no own orders · ≥120s / 3 reads · reference agreement ≤1%",
               f"TXX reference-only recovery {flag('adaptive_futures_reference_only_enabled',True)} · wide + disagreeing book only · no own orders · ≥120s / 3 reads · {pct(self.guard.option('adaptive_futures_reference_only_step_limit'))} max step",
               f"Chase guard: {c.get('chase_move_limit',4)} aggressive moves / {c.get('chase_window_seconds',20)}s · {c.get('chase_cooldown_seconds',60)}s cooldown",
               f"Bond seed {flag('auto_seed_bonds',True)} · target {c.get('bond_seed_target',3)} · one capped IOC / {c.get('bond_seed_cooldown_seconds',60)}s · acquisition collar ±{pct(c['price_collar'])}",
               f"Bond churn guard {flag('bond_seed_guard_enabled',True)} · seed cost less 0.25% ASK floor (before fees) · rapid sale {c.get('bond_seed_churn_window_seconds',180)}s → {c.get('bond_seed_churn_cooldown_seconds',300)}s seed cooldown"]
        for label,key in (("Daily collar overrides","daily_price_collars"),("Seed collar overrides","bond_seed_collars")):
            overrides=c.get(key,{})
            if overrides: lines.append(label+": "+", ".join(f"{k} ±{pct(v)}" for k,v in overrides.items()))
        for sym,v in c.get("daily_reference_overrides",{}).items():
            lines.append(f"Anchor override: {sym} R${dec(v['reference']):.2f} ({v['et_date']} ET)")
        if c.get("legacy_tsegs_anchor_released"):
            lines.append("TSEGS legacy pin released; daily opening baseline retained.")
        lines.extend(["**Operations**",
                      f"Maintenance {c['maintenance_start']}–{c['maintenance_end']} ({c['maintenance_timezone']}) · cancel lead {c['maintenance_cancel_lead_seconds']}s",
                      f"Failure limit {c['max_failures']} · paper autostart {flag('auto_start_paper')}",
                      f"Individually paused: {', '.join(sorted(self.paused_symbols)) or 'none'}",
                      "Edit config.json and restart to change startup settings."])
        return "\n".join(lines)

    def _latency_summary(self):
        def ms(xs):
            return f"{median(xs)*1000:.0f}ms" if xs else "—"
        return f"{ms(self.snapshot_times)} / {ms(self.cycle_times)}"

    def _api_latency_summary(self):
        xs=sorted(getattr(self.api,"latencies",[]))
        if not xs: return "—"
        return f"{median(xs)*1000:.0f}ms / {xs[max(0,(95*len(xs)+99)//100-1)]*1000:.0f}ms"

    def book_report(self):
        if not self.books:
            return "No order book snapshot."
        age=max(0,time.monotonic()-self.snapshot_at) if self.snapshot_at else None
        lines=["**Market book**"+(f" · snapshot {age:.1f}s ago" if age is not None else ""),
               "Market price × total qty / our price × qty · estimated competing qty"]
        for sym,book in self.books.items():
            ins=self.instruments[sym]
            lo,hi=self.guard.daily_bounds(ins)
            lines.append(f"**{sym}**"+(" · ⏸️ paused" if sym in self.paused_symbols else ""))
            lines.append(f"Anchor band R${lo:.2f}–{hi:.2f} (anchor {self.guard.adaptive_anchor(ins):.2f}; opening {self.guard.anchor(ins):.2f})")
            lines.append(f"Reference {ins.ref:.2f} · {self.guard.adaptation_status(ins)}")
            effective_lo,effective_hi=self.guard.bounds(ins)
            if effective_lo>effective_hi:
                lines.append("🛡️ Anchor and rolling bands do not overlap; no ordinary quote")
            else:
                lines.append(f"Eligible band R${effective_lo:.2f}–{effective_hi:.2f}")
            if ins.kind=="futures":
                lines.append("Inventory "+self._inventory_report())
                if self._futures_exit_only and sym==self.cfg["futures_symbol"]:
                    position=self.positions.get(sym,0)
                    exit_side="sell" if position>0 else "buy" if position<0 else None
                    side="ASK" if exit_side=="sell" else "BID" if exit_side=="buy" else "none"
                    band=self.guard.recovery_bounds(ins,exit_side) if exit_side else None
                    collar=f" · recovery collar R${band[0]:.2f}–{band[1]:.2f}" if band else ""
                    lines.append(f"Exit-only · keep one reducing {side}; bounded IOC for excess{collar} · "
                                 f"{self._futures_exit_notice or 'waiting for next cycle'}")
                elif self._recovery_required(ins):
                    side=self._recovery_side(ins)
                    band=self.guard.recovery_bounds(ins,side) if side else None
                    lines.append("Recovery "+(f"{'ASK' if side=='sell' else 'BID'} only to ±{self._recovery_target()} · R${band[0]:.2f}–{band[1]:.2f}" if band else "waiting for synchronized position")
                                 +" · "+self._recovery_notices.get(sym,"waiting"))

            if ins.kind=="bond":
                floor=self._bond_exit_floor(ins)
                cooldown=self._bond_seed_cooldown(sym)
                details=f"Inventory {self.positions.get(sym,0)} / seed target {self.cfg.get('bond_seed_target',3)}"
                if floor>0: details+=f" · seed ASK floor R${floor:.2f}"
                if cooldown>0: details+=f" · acquisition cooldown {int(cooldown)+1}s"
                if sym in self._seed_notices: details+=" · "+self._seed_notices[sym]
                lines.append(details)
            for side,label in (("buy","BID"),("sell","ASK")):
                best,total=top_depth(book,side)
                own=[o for o in self.orders if o.symbol==sym and o.side==side and o.status in ("open","partial")]
                ours=", ".join(f"R${o.price:.2f} ×{o.qty}" for o in own) or "—"
                own_top=sum(o.qty for o in own if o.price==best)
                rival=max(0,total-own_top)
                market=f"R${best:.2f} ×{total}" if best is not None else "—"
                credit=self.tenure.states.get((sym,side),"credit not observed")
                if not self.live: credit="paper; no credited tenure"
                elif not self._credit_fresh((sym,side)): credit=self._credit_issue(sym,side)
                icon="🟢" if own_top and total==own_top else "🟡" if own_top else "🔴"
                remain=self.guard.remaining(sym,side)
                if remain>0: credit=f"🛡️ cooldown {int(remain)+1}s"
                elif not own and sym not in self.paused_symbols:
                    if self._recovery_required(ins) and side==self._recovery_side(ins):
                        credit="🛡️ recovery · "+self._recovery_notices.get(sym,"waiting")
                    elif ins.kind=="futures" and self._inventory_capacity(ins,side)==0:
                        credit="🛡️ inventory capped / pending reconciliation"
                    elif ins.kind=="bond" and side=="sell" and self._bond_exit_floor(ins)>0 and target(ins,book,side,None,dec(self.cfg["price_collar"]),(max(effective_lo,self._bond_exit_floor(ins)),effective_hi)) is None:
                        credit="🛡️ acquisition-cost ASK floor"
                    elif effective_lo>effective_hi or target(ins,book,side,None,dec(self.cfg["price_collar"]),(effective_lo,effective_hi)) is None:
                        credit="🛡️ no eligible in-band quote"
                lines.append(f"{icon} {label} {market} / {ours} · rival ~{rival} · {credit}")
        lines.append("Depth is aggregate; exact queue position isn't reported.")
        return "\n".join(lines)

    def _credit_issue(self,symbol,side):
        if not self.live: return "paper; no official credit"
        if not 0<=time.monotonic()-self.credit_sample_at<=self.cfg.get("tenure_max_age_seconds",15):
            return "credit feed stale/unavailable"
        data=self.projections
        if not isinstance(data,dict) or not isinstance(data.get("items"),list): return "invalid credit feed"
        if data.get("et_date")!=day(): return "credit feed date mismatch"
        if data.get("program_enabled") is False: return "bounty program disabled"
        if data.get("payouts_enabled") is False: return "payouts disabled"
        label="bid" if side=="buy" else "ask"
        matches=[r for r in data["items"] if isinstance(r,dict) and r.get("symbol")==symbol and r.get("side")==label]
        if not matches: return "no exchange credit row"
        if (symbol,side) not in credits(data,day()): return "invalid tenure value"
        return "credit row present"

    def credit_report(self):
        data=self.projections
        age=time.monotonic()-self.credit_sample_at
        lines=["**Official credit diagnostics**",
               f"Feed: {'fresh' if 0<=age<=self.cfg.get('tenure_max_age_seconds',15) else 'stale/unavailable'}",
               f"ET date: {data.get('et_date','—') if isinstance(data,dict) else '—'}",
               "Missing rows are not zero and do not authorize reposts."]
        for symbol in self.instruments:
            lines.append(f"**{symbol}**")
            for side,label in (("buy","BID"),("sell","ASK")):
                issue=self._credit_issue(symbol,side)
                if issue=="no exchange credit row":
                    issue+=" · "+self._public_credit_report(symbol,side)
                lines.append(f"{label}: {issue}")
        return "\n".join(lines)

    def payout_report_pages(self, days_per_page=3):
        if self.payout_rows is None:
            return ["No authenticated payout data yet."]
        try:
            payouts=rows(self.payout_rows,"payouts","items")
        except ValueError:
            return ["Exchange payout response unavailable."]
        selected={self.cfg["futures_symbol"],*self.cfg.get("bond_symbols",[])}
        if not self.cfg.get("bond_symbols"):
            selected.update(self.instruments)
        grouped=defaultdict(list)
        seen=set()
        invalid=0
        for r in payouts:
            try:
                if r["symbol"] not in selected or r["side"] not in ("bid","ask"):
                    continue
                pid=r.get("payout_id")
                if pid and pid in seen:
                    continue
                if pid:
                    seen.add(pid)
                amount=dec(r["payout_amount"])
                seconds=int(dec(r["tenure_seconds"]))
                if seconds<0 or amount<0:
                    raise ValueError("invalid payout")
                grouped[r["et_date"]].append((r["symbol"],r["side"],amount,seconds))
            except (KeyError,TypeError,ValueError,ArithmeticError):
                invalid+=1
        if not grouped:
            return ["No payouts for selected instruments in the latest exchange records."]
        if days_per_page<1:
            raise ValueError("days_per_page must be positive")

        dates=sorted(grouped,reverse=True)
        total=sum((r[2] for records in grouped.values() for r in records),ZERO)
        record_count=sum(map(len,grouped.values()))
        page_count=(len(dates)+days_per_page-1)//days_per_page
        pages=[]
        for page_index,start in enumerate(range(0,len(dates),days_per_page)):
            page_dates=dates[start:start+days_per_page]
            lines=[
                f"**Official payouts · R${total:,.2f}** (latest {record_count} selected records)",
                f"**Page {page_index+1}/{page_count} · {page_dates[0]} to {page_dates[-1]} ET**",
            ]
            for d in page_dates:
                records=grouped[d]
                subtotal=sum((r[2] for r in records),ZERO)
                lines.append(f"**{d} ET · R${subtotal:,.2f}**")
                for sym,side,amount,seconds in records:
                    h,m=divmod(seconds//60,60)
                    lines.append(f"🏆 {sym} {side} · R${amount:,.2f} · {h}h {m:02d}m")
            if invalid and page_index==0:
                lines.append(f"⚠️ Skipped {invalid} invalid records.")
            pages.append("\n".join(lines))
        return pages

    def payout_report(self):
        return self.payout_report_pages()[0]

    def order_report(self):
        return "\n".join(f"{o.symbol} {o.side.upper()} {o.qty} @ {o.price} ({o.status})" for o in self.orders) or "No orders."
    def position_report(self):
        return "\n".join(f"{s}: {q:+d}" for s,q in self.positions.items()) or "No position snapshot."
    def risk_report(self):
        risks=self._risk(self.orders)
        return f"Worst-side notional: ${sum(risks.values(),ZERO):,.2f} / ${self.cfg['budget']:,.2f}\n"+"\n".join(f"{s}: ${v:,.2f}" for s,v in sorted(risks.items()))
    def profit_report(self):
        base=self.store.get("initial_nav")
        if base is None or self.nav is None:
            return "No NAV snapshot."
        change=self.nav-dec(base)
        return f"{'Exchange-reported' if self.live else 'Simulated'} NAV: ${self.nav:,.2f}\nChange since first snapshot: ${change:+,.2f}\nNAV change includes transfers and payouts; not isolated trading P&L."
    def standings_report(self):
        """Official credited tenure/payout projections, selected markets only."""
        if self.projections is None:
            return "Awaiting exchange standings."
        def duration(v):
            try:
                n=max(0,int(dec(v)))
                h,m=divmod(n//60,60)
                sec=n%60
                return f"{h}h {m:02d}m" if h else f"{m}m {sec:02d}s"
            except Exception:
                return "—"
        def money(v):
            try: return f"R${dec(v):,.2f}"
            except Exception: return "—"
        symbols=list(self.instruments)
        if self.live:
            data=self.projections
            if not isinstance(data,dict) or not isinstance(data.get("items"),list):
                return "Exchange standings response unavailable."
            selected={(r.get("symbol"),r.get("side")):r for r in data["items"]
                      if isinstance(r,dict) and r.get("symbol") in self.instruments
                      and r.get("side") in ("bid","ask")}
            lines=[]
            projected=ZERO
            leading=0
            for s in symbols:
                for side in ("bid","ask"):
                    r=selected.get((s,side))
                    if not r:
                        lines.append(f"⚪ **{s} {side}** · no credited data")
                        continue
                    won=r.get("user_is_leader") is True
                    leading+=int(won)
                    if won:
                        try: projected+=dec(r["leader_estimated_payout"])
                        except Exception: pass
                    icon="🟢" if won else "🔴"
                    lines.append(f"{icon} **{s} {side}** · {duration(r.get('user_tenure_seconds'))} / {duration(r.get('leader_tenure_seconds'))} · pool {money(r.get('estimated_pool'))}")
            header=f"**Bounty standings — {data.get('et_date','today')} ET**\nLeading {leading}/{len(symbols)*2} sides · estimated payout {money(projected)}\nYour credited time / leader's credited time · estimated side pool"
            if data.get("program_enabled") is False or data.get("payouts_enabled") is False:
                header+="\n⚠️ Exchange bounty program or payouts disabled."
            if len(selected)<len(symbols)*2:
                header+="\n⚪ Missing sides have no exchange-reported row."
            return header+"\n"+"\n".join(lines)
        # Paper quotes do not earn official tenure. Display public leader history only.
        lines=["**Public standings (PAPER — simulated orders do not earn bounties)**"]
        for s in symbols:
            raw=self.projections.get(s,{})
            items=raw.get("items",[]) if isinstance(raw,dict) else []
            for side in ("bid","ask"):
                peer=[r for r in items if isinstance(r,dict) and r.get("side")==side]
                try:
                    best=max(peer,key=lambda r:dec(r["tenure_seconds"]))
                    lines.append(f"**{s} {side}** · leader {duration(best['tenure_seconds'])}")
                except Exception:
                    lines.append(f"**{s} {side}** · no credited data")
        return "\n".join(lines)

    def opportunity_report(self):
        return "Historical bounty per calendar day (last 14 ET days; not forecast):\n"+"\n".join(f"{s} {side}: ${v:,.2f}" for (s,side),v in sorted(self.scores.items(),key=lambda kv:kv[1],reverse=True)) if self.scores else "Awaiting public payout history."
    def bounty_report(self):
        sample="\n".join(f"{s} {side}: {secs/60:.1f} min" for s,side,secs in self.store.today()) or "None yet"
        return "Observed best-price time today (not official FIFO tenure):\n"+sample

