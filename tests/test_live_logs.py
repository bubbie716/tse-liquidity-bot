import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta
from tsebot.store import Store
from tsebot.live_logs import fill_line, poll_fills, poll_payouts
from tsebot.engine import Engine
from test_bot import CFG, I, B, FakeExchange, book

class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Store(Path(self.tmp.name)/"events.sqlite3")
        self.api=FakeExchange()
        self.e=Engine(self.api,self.db,CFG,live=True)
        self.e.maintenance_stage=lambda:None
        await self.e.cycle()
    async def asyncTearDown(self):
        self.db.db.close()
        self.tmp.cleanup()
    def lines(self): return [m for _,m in self.db.pending_events(99)]
    async def test_confirmed_buy_and_sell_and_dedup(self):
        await self.e.start()
        await self.e.cycle()
        buy=next(k for k,v in self.api.raw.items() if v.get("futures_id")=="fut" and v["side"]=="buy")
        sell=next(k for k,v in self.api.raw.items() if v.get("futures_id")=="fut" and v["side"]=="sell")
        self.api.raw[buy].update(status="filled",filled_qty=1,avg_fill_price="99.15",updated_ts="2026-12-17T10:00:00Z")
        self.api.raw[sell].update(status="filled",filled_qty=1,avg_fill_price="101.01",updated_ts="2026-12-17T10:00:01Z")
        await poll_fills(self.e)
        await poll_fills(self.e)
        self.assertEqual(sum("bought 1 at ~99.15; position 0 → 1" in x for x in self.lines()),1)
        self.assertEqual(sum("sold 1 at ~101.01; position 1 → 0" in x for x in self.lines()),1)
    async def test_partial_accumulated_average(self):
        self.db.sync_log_positions({"TXX.3":0})
        token=self.db.begin("create","TXX.3",{})
        self.db.accepted(token,"x","TXX.3","buy")
        self.db.log_fill("x",1,"100",False,fill_line)
        self.db.log_fill("x",3,"306",True,fill_line)
        self.db.log_fill("x",3,"306",True,fill_line)
        self.assertTrue(any("bought 2 at ~103.00; position 1 → 3" in x for x in self.lines()))
        self.assertEqual(len(self.lines()),2)
    async def test_payout_event_dedup_and_no_old_history(self):
        self.db.set("live_log_epoch",datetime.now(timezone.utc).timestamp()-60)
        current={"payout_id":"p1","symbol":"TXX.3","side":"bid","et_date":"2026-12-17",
                 "payout_amount":"434.95","tenure_seconds":"43200","created_ts":datetime.now(timezone.utc).isoformat()}
        old={**current,"payout_id":"p0","created_ts":(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()}
        async def payouts():return {"payouts":[old,current],"total":2}
        self.api.payouts=payouts
        await poll_payouts(self.e)
        await poll_payouts(self.e)
        self.assertEqual(len(self.lines()),1)
        self.assertIn("R$434.95",self.lines()[0])
        self.assertIn("12.0h",self.lines()[0])
        ids=[i for i,_ in self.db.pending_events()]
        self.db.mark_sent(ids)
        await poll_payouts(self.e)
        self.assertEqual(self.lines(),[])
    async def test_paper_fills_labelled(self):
        e=Engine(self.api,self.db,CFG,live=False)
        e.maintenance_stage=lambda:None
        await e.start()
        await e.cycle()
        self.api.bookmap[B.symbol]=book(98,98.99)
        await e.cycle()
        self.assertTrue(any("[PAPER] **BOND** bought 1" in x for x in self.lines()))
    async def test_maintenance_logs_once(self):
        stage=[None]
        self.e.maintenance_stage=lambda:stage[0]
        await self.e.start()
        stage[0]="preclose"
        await self.e.maintenance_gate()
        await self.e.maintenance_gate()
        stage[0]=None
        await self.e.maintenance_gate()
        self.assertEqual(sum("Maintenance · paused" in x for x in self.lines()),1)
        self.assertEqual(sum("Resumed after maintenance" in x for x in self.lines()),1)
    async def test_unfilled_orders_do_not_generate_fill_logs(self):
        await self.e.start()
        await self.e.cycle()
        await poll_fills(self.e)
        self.assertEqual(sum("bought" in x or "sold" in x for x in self.lines()),0)

if __name__=="__main__":unittest.main()
