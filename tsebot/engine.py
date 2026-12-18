from __future__ import annotations
import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import date, timedelta, datetime
from zoneinfo import ZoneInfo
from statistics import median
from uuid import uuid4
from .model import D, ZERO, dec, Order, Book, target, cash_cost, exposure, ceil_tick, floor_tick
from .store import day
from .api import APIError
from .live_logs import fill_line, live_log_loop
from .terminal_mirror import clean

LOG = logging.getLogger(__name__)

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
    def __init__(self, api, store, cfg, live=False, log_api=None):
        self.api, self.store, self.cfg, self.live = api,store,cfg,live
        self.log_api=log_api or api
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
        if not self.instruments or time.monotonic()-self.metadata_at >= self.cfg["metadata_seconds"]:
            self.instruments=await self.api.instruments(self.cfg)
            self.metadata_at=time.monotonic()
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
                if self.live:
                    self.projections=await self.log_api.today()
                else:
                    self.projections=dict(zip(self.instruments,await asyncio.gather(
                        *(self.log_api.leaderboard(s,day()) for s in self.instruments))))
            except Exception as e:
                LOG.warning("Daily standings unavailable: %s",str(e))
            self.standings_at=now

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
                    record=await self.api.order(oid)
                    if record.get("status") in ("filled","cancelled","canceled","rejected","expired"):
                        self._recent_ack.pop(oid)
                        self.store.seen(oid)
                        if record["status"]=="rejected" and not self.store.is_seed_order(oid):
                            raise RuntimeError(f"Exchange rejected bot order {oid}")
                    else:
                        if time.time()-ts>30:
                            raise RuntimeError(f"Order {oid} not reconciled after 30 seconds")
                        raise RuntimeError(f"Awaiting order reconciliation: {oid}")
            for r in raw:
                oid=str(r["order_id"])
                if oid not in managed:
                    raise RuntimeError(f"Unmanaged active order {oid}; use a dedicated account or manually clear it")
                ident=r.get("futures_id") or r.get("bond_id")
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

    def _affordable(self, ins, side, price, qty, old=None):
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

    async def _submit(self,ins,side,price,qty,old=None,seed=False):
        if self.live:
            action="seed" if seed else ("replace" if old else "create")
            token=self.store.begin(action,ins.symbol,{"old_id":old.id if old else None,"side":side,"price":str(price),"qty":qty})
            # Persist the idempotency token before sending. Unknown outcomes halt instead of replaying.
            try:
                if seed:
                    response=await self.api.create(ins,side,price,qty,token,time_in_force="IOC")
                else:
                    response=await (self.api.replace(old,price,token) if old else self.api.create(ins,side,price,qty,token))
            except APIError as exc:
                # Documented stale-quantity PATCH conflict is safe; refresh rather than retry blindly.
                if exc.status in (400,401,403,404,422) or (old and exc.status==409):
                    self.store.rejected(token)
                    if seed and exc.status in (400,422):
                        LOG.warning("%s inventory seed rejected (HTTP %s); passive bid will continue.",ins.symbol,exc.status)
                        return False
                    if old and exc.status in (404,409):
                        LOG.info("Replace raced a fill/cancel; will refresh %s",old.id)
                        return
                raise
            oid=response.get("order_id") or response.get("new_order_id")
            if not oid or old and str(oid)==old.id:
                raise RuntimeError("Unexpected mutation acknowledgment; manual reconciliation required")
            oid=str(oid)
            self.store.accepted(token,oid,ins.symbol,side,seed=seed)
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
        LOG.info("%s %s %s %s @ %s x%d", "LIVE" if self.live else "PAPER", "seed IOC" if seed else ("replace" if old else "create"), ins.symbol,side,price,qty)
        return True

    async def _cancel(self,o):
        if self.live:
            if time.monotonic()-self._cancel_pending.get(o.id,-1e9)>5:
                await self.api.cancel(o.id)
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
            detail=await self.api.order(oid)
            if str(detail.get("status")).lower() in ("filled","cancelled","canceled","rejected","expired"):
                self.store.finish_seed(s)
                LOG.info("%s seed result: %s, filled %s",s,detail.get("status"),detail.get("filled_qty","unknown"))
            return True
        if self.mode!="quoting" or not self.cfg.get("auto_seed_bonds",True):
            return False
        if self.positions.get(s,0)>0:
            self._seed_notices.pop(s,None)
            return False
        if time.time()-attempted<self.cfg.get("bond_seed_cooldown_seconds",60):
            return False
        b=self.books[s]
        if b.ask is None:
            self._seed_notice(s,"no seller; working passive bid")
            return False
        if b.bid is not None and b.bid>=b.ask:
            self._seed_notice(s,"crossed book; waiting")
            return False
        cap=floor_tick(ins.ref*(1+dec(self.cfg["price_collar"])),ins.tick)
        # Some bond books round displayed asks; at most one extra tick, under existing collar.
        limit=min(ceil_tick(b.ask,ins.tick)+ins.tick,cap)
        if limit<b.ask:
            self._seed_notice(s,"best ask outside price collar; working passive bid")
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
        if self.maintenance_stage() or self.mode!="quoting":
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
        LOG.info("PAPER seed %s buy 1 @ %s",s,b.ask)
        return True

    async def _quotes(self):
        if self.live and self.store.uncertain():
            raise RuntimeError("Unresolved create/replace journal; run reconcile after checking exchange")
        blocked=set()
        for ins in self.instruments.values():
            if self.mode not in ("quoting","liquidating") or self.maintenance_stage(): break
            if await self._seed_bond(ins):
                blocked.add(ins.symbol)
        pairs=[(s,side) for s in self.instruments for side in ("buy","sell") if s not in blocked]
        pairs.sort(key=lambda k:(self.scores.get(k,ZERO),k[0]=="TXX.3"),reverse=True)
        for s,side in pairs:
            if self.mode not in ("quoting","liquidating") or self.maintenance_stage(): break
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
            if old and old.qty>qty: # quantity changes handled via cancel then fresh order
                await self._cancel(old)
                continue
            if old: qty=old.qty # retain remaining queue quantity
            price=target(ins,self.books[s],side,old,dec(self.cfg["price_collar"])) if permitted and qty>0 else None
            if price is None or not self._affordable(ins,side,price,qty,old):
                if old: await self._cancel(old)
                continue
            if old and price==old.price:
                continue
            await self._submit(ins,side,price,qty,old)
        if self.mode=="liquidating" and not any(self.positions.values()) and not self.orders:
            self.mode="paused"

    async def cycle(self):
        async with self.lock:
            await self._snapshot()
            self._record_tenure()
            if self.mode in ("quoting","liquidating"):
                await self._quotes()
            self.last_cycle=time.time()
            self.failures=0
            self.last_error=""

    async def cancel_all(self):
        if not self.live:
            p=self._paper_read()
            count=len(p["orders"])
            p["orders"]=[]
            self.store.set("paper",p)
            self.orders=[]
            return f"Cancelled {count} simulated orders."
        errors=[]
        managed=self.store.managed()
        try:
            raw=await self.api.orders_raw()
            for r in raw:
                oid=str(r["order_id"])
                if oid in managed:
                    try: await self.api.cancel(oid)
                    except Exception as e: errors.append(f"{oid}: {e}")
            # Wait for worker acknowledgments; check known accepted-but-not-listed too.
            for oid in self._recent_ack:
                if oid not in {str(x["order_id"]) for x in raw}:
                    try:
                        detail=await self.api.order(oid)
                        if detail.get("status") not in ("filled","cancelled","canceled","rejected","expired"):
                            await self.api.cancel(oid)
                    except Exception as e: errors.append(f"{oid}: {e}")
            await asyncio.sleep(1)
            still=[r for r in await self.api.orders_raw() if str(r["order_id"]) in managed]
            for oid in list(self._recent_ack):
                detail=await self.api.order(oid)
                if detail.get("status") not in ("filled","cancelled","canceled","rejected","expired") and not any(str(r["order_id"])==oid for r in still):
                    still.append(detail)
                if detail.get("status") in ("filled","cancelled","canceled","rejected","expired"):
                    self.store.seen(oid)
                    self._recent_ack.pop(oid,None)
            if still: errors.append(f"{len(still)} managed order(s) still active or pending")
        except Exception as e:
            errors.append(str(e))
        if self.store.uncertain(): errors.append("Unknown create/replace outcome: inspect TSE manually")
        return "Cancellation not fully verified: "+"; ".join(errors) if errors else "No active managed orders found after cancellation."

    def _event(self, message):
        self.store.event(("[PAPER] " if not self.live else "")+message)

    async def stop(self):
        was_active=self.mode!="paused" or self.resume_mode!="paused"
        self.mode="paused" # immediately inhibit further submissions inside any running cycle
        self.resume_mode="paused"
        async with self.lock:
            self._observed={}
            if self.live and self.maintenance_stage()=="closed":
                if was_active: self._event("⏸️ Stopped · market offline.")
                return "Paused; market offline. Managed cancellation will be verified at reopening."
            result=await self.cancel_all()
            if was_active: self._event("⏸️ Trading stopped.")
            if result.startswith("Cancellation not fully"):
                self._event("⚠️ Order cancellation incomplete; check TSE.")
            return result

    async def start(self, liquidate=False):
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
            if self.mode!=previous: self._event("▶️ Liquidation started." if liquidate else "▶️ Trading started.")
            self.failures=0
            return f"{'LIVE' if self.live else 'PAPER'} {self.mode} enabled."

    async def run(self):
        # Bounty fetch independent of the fast loop.
        async def reporting():
            while not self.shutdown:
                await self.refresh_bounties()
                await asyncio.sleep(15)
        report=asyncio.create_task(reporting())
        notifications=asyncio.create_task(live_log_loop(self)) if self.live else None
        try:
            while not self.shutdown:
                start=time.monotonic()
                try:
                    if await self.maintenance_gate():
                        await asyncio.sleep(1)
                        continue
                    await self.cycle()
                except Exception as e:
                    self.failures+=1
                    self.last_error=str(e)
                    self._observed={}
                    LOG.warning("Cycle failed (%d): %s",self.failures,e)
                    if self.failures>=self.cfg["max_failures"] or (self.live and self.store.uncertain()):
                        if self.mode!="paused":
                            self._event(f"⚠️ **Trading paused** · {clean(self.last_error)[:220]}")
                            LOG.error("Paused: %s",await self.stop())
                delay=max(0.1,self.cfg["poll_seconds"]-(time.monotonic()-start))
                if self.failures: delay=max(delay,min(30,2**min(self.failures,5)))
                await asyncio.sleep(delay)
        finally:
            report.cancel()
            if notifications: notifications.cancel()
            await asyncio.gather(report,*([notifications] if notifications else []),return_exceptions=True)

    def status(self):
        return (f"{'LIVE' if self.live else 'PAPER'} | {self.mode}\n"
                f"Cash available (estimated): ${self.cash:,.2f}\n"
                f"Instrument count: {len(self.instruments)} | working orders: {len(self.orders)}\n"
                f"Configured poll target: {self.cfg['poll_seconds']}s\n"
                f"Maintenance: {('paused; resume '+self.resume_mode+'; '+self.maintenance_notice) if self.maintenance_active else 'inactive'}\n"
                f"Last successful cycle: {time.strftime('%H:%M:%S',time.localtime(self.last_cycle)) if self.last_cycle else 'none'}\n"
                f"Error: {self.last_error or 'none'}")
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
