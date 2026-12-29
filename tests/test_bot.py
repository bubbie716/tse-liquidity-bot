import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from tsebot.model import D, Instrument, Book, Order, target, exposure
from tsebot.api import signed_futures_qty, APIError
from tsebot.store import Store
from tsebot.engine import Engine

CFG=json.loads((Path(__file__).resolve().parents[1]/"config.json").read_text())
CFG["auto_seed_bonds"]=False
# Most legacy engine tests exercise behavior at the former cap explicitly.
CFG["futures_position_limit"]=5
I=Instrument("TXX.3","futures","fut",D(".01"),D("100"),D("1"),D(".1"))
B=Instrument("BOND","bond","bond",D(".01"),D("100"),accrued=D("2"))
def book(bid,ask,bq=1,aq=1):
    return Book(((D(str(bid)),bq),) if bid is not None else (),((D(str(ask)),aq),) if ask is not None else ())
class Strategy(unittest.TestCase):
    def test_inside(self):
        self.assertEqual(target(I,book(99,101),"buy",None,D(".025")),D("99.01"))
        self.assertEqual(target(I,book(99,101),"sell",None,D(".025")),D("100.99"))
    def test_one_tick_never_crosses(self):
        self.assertEqual(target(I,book(100,100.01),"buy",None,D(".025")),D("100"))
        self.assertEqual(target(I,book(100,100.01),"sell",None,D(".025")),D("100.01"))
    def test_keep_unique_best_and_improve_tie(self):
        o=Order("id","fut","TXX.3","buy",D("100"),1)
        self.assertEqual(target(I,book(100,101),"buy",o,D(".025")),o.price)
        self.assertEqual(target(I,book(100,101,2),"buy",o,D(".025")),D("100.01"))
    def test_invalid_book_and_collar(self):
        self.assertIsNone(target(I,book(100,100),"buy",None,D(".025")))
        self.assertIsNone(target(I,book(104,105),"buy",None,D(".025")))
    def test_exposure_not_margin(self):
        o=Order("id","fut","TXX.3","sell",D("101"),3)
        self.assertEqual(exposure(I,-5,[o]),D("808"))
        self.assertEqual(exposure(B,2,[]),D("204"))
    def test_signed_futures(self):
        self.assertEqual(signed_futures_qty({"side":"short","quantity":3}),-3)
        self.assertEqual(signed_futures_qty({"net_quantity":4}),4)
        with self.assertRaises(ValueError): signed_futures_qty({"quantity":2})

class FakeExchange:
    def __init__(self):
        self.instruments_map={I.symbol:I,B.symbol:B}
        self.bookmap={I.symbol:book(99,101), B.symbol:book(99,101)}
        self.pos={I.symbol:0,B.symbol:0}
        self.raw={}
        self.calls=[]
        self.fail_create=False
        self.next=0
    async def instruments(self,cfg): return self.instruments_map
    async def book(self,i): return self.bookmap[i.symbol]
    async def orders_raw(self): return list(self.raw.values())
    async def portfolio(self): return {"available_balance":"10000","total_value":"10000","margin_credit":"0"}
    async def positions(self,instruments): return self.pos.copy()
    async def create(self,i,side,price,qty,token,time_in_force="GTC"):
        self.calls.append(("create",i.symbol,side,str(price),qty,token))
        if self.fail_create: raise APIError("simulated timeout")
        self.next+=1
        oid=str(self.next)
        self.raw[oid]={"order_id":oid,i.id_key:i.ident,"side":side,"limit_price":str(price),
            "original_qty":qty,"filled_qty":0,"status":"open","time_in_force":time_in_force}
        return {"order_id":oid}
    async def replace(self,o,price,token):
        self.calls.append(("replace",o.id,str(price),o.qty,token))
        r=self.raw.pop(o.id)
        self.next+=1
        new=str(self.next)
        self.raw[new]={**r,"order_id":new,"limit_price":str(price),"original_qty":o.qty,"filled_qty":0}
        return {"new_order_id":new}
    async def cancel(self,oid):
        self.calls.append(("cancel",oid))
        self.raw.pop(oid,None)
        return {}
    async def order(self,oid): return self.raw.get(oid,{"status":"cancelled"})

class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Store(Path(self.tmp.name)/"db")
        self.api=FakeExchange()
        self.e=Engine(self.api,self.db,CFG,live=True)
    async def asyncTearDown(self):
        self.db.db.close(); self.tmp.cleanup()
    async def test_start_quotes_both_futures_and_only_owned_bond_sells(self):
        await self.e.cycle()
        self.assertEqual(self.api.calls,[])
        await self.e.start()
        await self.e.cycle()
        self.assertEqual({(x[1],x[2]) for x in self.api.calls}, {(I.symbol,"buy"),(I.symbol,"sell"),(B.symbol,"buy")})
        self.assertEqual(len(self.db.unseen()),3)
        self.assertFalse(self.db.uncertain())
    async def test_reprices_and_persists_new_id(self):
        await self.e.start()
        await self.e.cycle()
        self.api.bookmap[I.symbol]=book(99.10,101)
        await self.e.cycle()
        self.assertTrue(any(x[0]=="replace" for x in self.api.calls))
        self.assertTrue(all(str(i) in self.db.managed() for i in self.api.raw))
        self.assertFalse(self.db.uncertain())
    async def test_stop_cancels_only_managed(self):
        await self.e.start()
        await self.e.cycle()
        self.api.raw["manual"]={"order_id":"manual","status":"open"}
        r=await self.e.stop()
        self.assertEqual(self.e.mode,"paused")
        self.assertEqual(set(self.api.raw),{"manual"})
        self.assertIn("No active managed",r)
    async def test_unknown_write_does_not_block_next_start(self):
        await self.e.start()
        self.api.fail_create=True
        with self.assertRaises(APIError): await self.e.cycle()
        self.assertTrue(self.db.uncertain())
        await self.e.stop()  # a successful TSE active-order snapshot resolves the journal
        self.assertFalse(self.db.uncertain())
        self.assertIn("LIVE quoting enabled",await self.e.start())
        self.api.fail_create=False
        await self.e.cycle()
        self.assertTrue(self.api.raw)
    async def test_exposure_limit(self):
        self.api.pos[I.symbol]=25
        await self.e.start()
        await self.e.cycle()
        self.assertFalse(any(x[:3]==("create",I.symbol,"buy") for x in self.api.calls))
    async def test_owned_bonds_only(self):
        self.api.pos[B.symbol]=2
        await self.e.start()
        await self.e.cycle()
        self.assertTrue(any(x[:3]==("create",B.symbol,"sell") for x in self.api.calls))
    async def test_paper_uses_no_auth_or_writes(self):
        e=Engine(self.api,self.db,CFG,live=False)
        await e.start()
        await e.cycle()
        self.assertEqual(self.api.calls,[])
        self.assertEqual(len(e.orders),3)
        self.api.bookmap[B.symbol]=book(98,98.99)
        await e.cycle()
        self.assertEqual(e.positions[B.symbol],1)
        self.assertEqual(self.api.calls,[])
    async def test_maintenance_exact_window(self):
        tz=ZoneInfo("America/New_York")
        def stamp(h,m,s=0):
            return datetime(2026,12,17,h,m,s,tzinfo=tz)
        self.assertIsNone(self.e.maintenance_stage(stamp(0,58,59)))
        self.assertEqual(self.e.maintenance_stage(stamp(0,59)),"preclose")
        self.assertEqual(self.e.maintenance_stage(stamp(1,0)),"closed")
        self.assertEqual(self.e.maintenance_stage(stamp(1,59,59)),"closed")
        self.assertIsNone(self.e.maintenance_stage(stamp(2,0)))
    async def test_maintenance_cancel_and_resume(self):
        stage=[None]
        self.e.maintenance_stage=lambda:stage[0]
        await self.e.start()
        await self.e.cycle()
        self.assertTrue(self.api.raw)
        stage[0]="preclose"
        self.assertTrue(await self.e.maintenance_gate())
        self.assertEqual(self.e.mode,"paused")
        self.assertFalse(self.api.raw)
        stage[0]="closed"
        prior=len(self.api.calls)
        self.assertTrue(await self.e.maintenance_gate())
        self.assertEqual(len(self.api.calls),prior)
        stage[0]=None
        await self.e.maintenance_gate()
        self.assertEqual(self.e.mode,"quoting")
        self.assertFalse(self.e.maintenance_active)
    async def test_manual_stop_during_maintenance_prevents_restart(self):
        stage=["closed"]
        self.e.maintenance_stage=lambda:stage[0]
        await self.e.maintenance_gate()
        await self.e.start()
        self.assertEqual(self.e.resume_mode,"quoting")
        await self.e.stop()
        stage[0]=None
        await self.e.maintenance_gate()
        self.assertEqual(self.e.mode,"paused")
    async def test_start_during_closed_arms_only(self):
        self.e.maintenance_stage=lambda:"closed"
        await self.e.maintenance_gate()
        await self.e.start()
        self.assertEqual(self.e.mode,"paused")
        self.assertEqual(self.e.resume_mode,"quoting")
        self.assertEqual(self.api.calls,[])
    async def test_restart_unseen_is_loaded(self):
        await self.e.start()
        await self.e.cycle()
        new=Engine(self.api,self.db,CFG,live=True)
        self.assertEqual(set(new._recent_ack),set(self.api.raw))
        await new.stop()
        self.assertFalse(self.api.raw)

if __name__=="__main__": unittest.main()
