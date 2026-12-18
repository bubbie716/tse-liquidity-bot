import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tsebot.model import D, Order
from tsebot.store import Store, day
from tsebot.tenure import TenureMonitor
from tsebot.engine import Engine
from tsebot.terminal_mirror import pretty_terminal
from test_bot import CFG, I, B, FakeExchange, book
import logging

KEY=(I.symbol,"buy")

def today(value, date=None):
    return {"et_date":date or day(),"items":[{"symbol":I.symbol,"side":"bid","user_tenure_seconds":str(value)}],
            "program_enabled":True,"payouts_enabled":True}

class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.m=TenureMonitor()
        self.o=Order("old",I.ident,I.symbol,"buy",D("100"),1)
        self.b={I.symbol:book(100,100.01,2,1)}
        self.d="2026-12-18"
    def scan(self,t,value,o=None,b=None,date=None,data=None,sample=None):
        return self.m.update([o or self.o],b or self.b,date or self.d,
                             today(value,date or self.d) if data is None else data,
                             t if sample is None else sample,t,20,15)
    def test_stall_and_post_recovery(self):
        for t in (100,105,110,115,120): self.scan(t,123)
        self.assertTrue(self.m.stalled(KEY,self.o))
        self.m.begin_repost(KEY,self.o,120)
        new=Order("new",I.ident,I.symbol,"buy",D("100"),1)
        # First observed credit may still reflect delayed pre-repost accounting.
        self.assertEqual(self.scan(125,125,new),[])
        self.assertEqual(self.scan(130,130,new),[(KEY,"recovered",D("5"))])
        self.assertFalse(self.m.stalled(KEY,new))
    def test_failed_repost_only_after_fresh_samples(self):
        for t in (100,105,110,115,120): self.scan(t,10)
        self.m.begin_repost(KEY,self.o,120)
        new=Order("new",I.ident,I.symbol,"buy",D("100"),1)
        for t in (125,130,135,140): self.assertEqual(self.scan(t,10,new),[])
        self.assertEqual(self.scan(145,10,new),[(KEY,"failed",None)])
        self.assertEqual(self.m.failed[KEY],"new")
    def test_missing_stale_reset_and_unique_no_repost(self):
        for t in (100,105,110,115,120): self.scan(t,10)
        self.assertTrue(self.m.stalled(KEY,self.o))
        self.scan(121,10,data={"et_date":self.d,"items":[]})
        self.assertFalse(self.m.stalled(KEY,self.o))
        self.scan(140,10,sample=120)
        self.assertFalse(self.m.stalled(KEY,self.o))
        for t in (150,155,160,165,170):
            self.scan(t,10,b={I.symbol:book(100,100.01,1,1)})
        self.assertFalse(self.m.stalled(KEY,self.o))
        self.scan(171,0,date="2026-12-19")
        self.assertFalse(self.m.stalled(KEY,self.o))
    def test_repeated_same_sample_does_not_advance_stall(self):
        self.scan(100,10)
        for t in range(101,116): self.scan(t,10,sample=100)
        self.assertFalse(self.m.stalled(KEY,self.o))

class PersistentCounters(unittest.TestCase):
    def test_restart_and_day_rollover(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"d"
            s=Store(p)
            for i in range(21): self.assertTrue(s.claim_action("lock_shift","TXX.3","both",21,0,"2026-12-18",100+i))
            s.db.close()
            s=Store(p)
            self.assertFalse(s.claim_action("lock_shift","TXX.3","both",21,0,"2026-12-18",500))
            self.assertTrue(s.claim_action("lock_shift","TXX.3","both",21,0,"2026-12-19",600))
            s.db.close()

class LockExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.closed={}
        self.instruments_map={I.symbol:I}
        self.pos={I.symbol:0}
        self.bookmap={I.symbol:book(100,100.01,1,1)}
    async def book(self,i):
        b=self.bookmap[i.symbol]
        bids=list(b.bids); asks=list(b.asks)
        for r in self.raw.values():
            if r["time_in_force"]=="IOC": continue
            (bids if r["side"]=="buy" else asks).append((D(r["limit_price"]),r["original_qty"]))
        from tsebot.model import Book
        return Book(tuple(sorted(bids,reverse=True)),tuple(sorted(asks)))
    async def cancel(self,oid):
        self.closed[oid]={**self.raw[oid],"status":"cancelled"}
        return await super().cancel(oid)
    async def order(self,oid):
        return self.raw.get(oid,self.closed.get(oid,{"status":"cancelled"}))
    async def create(self,i,side,price,qty,token,time_in_force="GTC"):
        response=await super().create(i,side,price,qty,token,time_in_force)
        if time_in_force=="IOC":
            oid=response["order_id"]
            r=self.raw.pop(oid)
            self.closed[oid]={**r,"status":"filled","filled_qty":1,"avg_fill_price":str(price)}
            self.pos[i.symbol]+=1 if side=="buy" else -1
        return response

class LockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db=Store(":memory:")
        self.api=LockExchange()
        self.e=Engine(self.api,self.db,{**CFG,"lock_shift_enabled":True},live=True)
        self.e.maintenance_stage=lambda:None
        await self.e.start()
        await self.e.cycle()
        await self.e._snapshot()
        self.old=next(o for o in self.e.orders if o.side=="buy")
        self.e.projections=today(100)
        self.e.credit_sample_at=time.monotonic()
        from tsebot.tenure import Observation
        self.e.tenure.day=day()
        self.e.tenure.observations[KEY]=Observation(self.old.id,self.old.price,time.monotonic()-30,True,
            sample=time.monotonic(),value=D("100"),status="stalled")
        self.e.tenure.failed[KEY]=self.old.id
    async def asyncTearDown(self): self.db.db.close()
    async def test_lock_cancel_confirm_one_ioc_and_resume(self):
        self.assertTrue(await self.e._prepare_lock(I,self.old))
        self.assertEqual(len(self.api.raw),0)
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        self.assertEqual(self.db.action_count("lock_shift",I.symbol,"both")[0],1)
        self.assertEqual(self.api.pos[I.symbol],-1)
        pending=self.db.lock_ioc(I.symbol)
        self.assertIsNotNone(pending)
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        self.assertIsNone(self.db.lock_ioc(I.symbol))
    async def test_lock_fill_position_visible_before_order_terminal(self):
        # The IOC has filled, but the active-order feed still lists its
        # pre-fill state. The next snapshot must not count the fill twice.
        self.assertTrue(await self.e._prepare_lock(I,self.old))
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        oid,baseline,_=self.db.lock_ioc(I.symbol)
        terminal=self.api.closed[oid]
        self.api.raw[oid]={**terminal,"status":"open","filled_qty":0}
        await self.e._snapshot()
        self.assertEqual(self.e.positions[I.symbol],baseline-1)
        self.assertTrue(await self.e._advance_lock(I))
        self.api.raw.pop(oid)
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        self.assertIsNone(self.db.lock_ioc(I.symbol))
        self.assertIsNone(self.e._futures_expected)
        self.assertFalse(self.e._futures_fill_wait)
        self.assertFalse(self.e._futures_unconfirmed)

    async def test_lock_shift_preserves_one_contract_of_headroom(self):
        self.assertFalse(self.e._lock_params_ok(I,"buy",D("100"),4))
        self.assertFalse(self.e._lock_params_ok(I,"sell",D("100"),-4))
        self.assertTrue(self.e._lock_params_ok(I,"buy",D("100"),3))
        self.assertTrue(self.e._lock_params_ok(I,"sell",D("100"),4))
        self.assertTrue(self.e._lock_params_ok(I,"buy",D("100"),-4))

    async def test_lock_shift_blocked_when_previous_fill_unreconciled(self):
        self.e._futures_expected=1
        self.e._futures_fill_wait[KEY]=1
        self.assertFalse(await self.e._prepare_lock(I,self.old))
        self.assertEqual(len(self.api.raw),2)

    async def test_repost_cancel_and_create_new_at_same_price(self):
        self.e.cfg["lock_shift_enabled"]=False
        self.e.tenure.failed.pop(KEY,None)
        self.assertTrue(await self.e._maybe_repost(I,self.old))
        self.assertNotIn(self.old.id,self.api.raw)
        await self.e._snapshot()
        await self.e._quotes()
        replacement=next(o for o in self.e.orders if o.side=="buy")
        self.assertNotEqual(replacement.id,self.old.id)
        self.assertEqual(replacement.price,self.old.price)
        self.assertEqual(self.db.action_count("repost",I.symbol,"buy")[0],1)

    async def test_stale_report_prevents_repost_or_lock(self):
        self.e.credit_sample_at-=100
        self.assertFalse(await self.e._maybe_repost(I,self.old))
        self.assertFalse(await self.e._prepare_lock(I,self.old))
        self.assertEqual(len(self.api.raw),2)

    async def test_wall_prevents_lock(self):
        self.e.books[I.symbol]=book(100,100.01,3,2)
        self.assertFalse(await self.e._prepare_lock(I,self.old))
        self.assertEqual(self.db.action_count("lock_shift",I.symbol,"both")[0],0)
    async def test_book_changes_after_cancel_blocks_ioc(self):
        self.assertTrue(await self.e._prepare_lock(I,self.old))
        self.api.bookmap[I.symbol]=book(100,100.01,2,1)
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        self.assertIsNone(self.db.lock_ioc(I.symbol))
        self.assertEqual(self.db.action_count("lock_shift",I.symbol,"both")[0],0)
    async def test_daily_cap_persists(self):
        for i in range(21): self.assertTrue(self.db.claim_action("lock_shift",I.symbol,"both",21,0))
        self.assertFalse(await self.e._prepare_lock(I,self.old))
    async def test_uncertain_position_blocks_new_quotes(self):
        await self.e._prepare_lock(I,self.old)
        await self.e._snapshot()
        await self.e._advance_lock(I)
        self.api.pos[I.symbol]=0
        await self.e._snapshot()
        self.assertTrue(await self.e._advance_lock(I))
        self.assertIsNotNone(self.db.lock_ioc(I.symbol))

class Reports(unittest.TestCase):
    def test_book_and_payout(self):
        db=Store(":memory:")
        try:
            e=Engine(None,db,{**CFG,"bond_symbols":[B.symbol]},live=True)
            e.instruments={I.symbol:I,B.symbol:B}
            e.orders=[Order("x",I.ident,I.symbol,"buy",D("100"),1)]
            e.books={I.symbol:book(100,100.01,3,1)}
            self.assertIn("rival ~2",e.book_report())
            row={"symbol":I.symbol,"side":"bid","payout_amount":"12.34","tenure_seconds":"3601","et_date":"2026-12-18","payout_id":"1"}
            e.payout_rows={"payouts":[row,row,{**row,"symbol":"GOLD","payout_id":"2","payout_amount":"9999"}]}
            result=e.payout_report()
            self.assertIn("R$12.34",result)
            self.assertNotIn("GOLD",result)
            self.assertIn("1h 00m",result)
        finally: db.db.close()
    def test_new_log_output(self):
        for msg in ("Tenure repost TXX.3 buy @ 70.61","Tenure recovered TXX.3 ASK +2.5","Lock shift result TXX.3 sell filled 1 · position -1","LIVE lock IOC TXX.3 sell @ 70.61 x1"):
            r=logging.LogRecord("tsebot.engine",logging.INFO,"",0,msg,(),None)
            self.assertIsNotNone(pretty_terminal(r,msg))
