import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_bot import CFG, I, B, FakeExchange, book
from tsebot.engine import Engine
from tsebot.store import Store
from tsebot.terminal_mirror import TerminalMirror

class SeedExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.closed={}
    async def order(self,oid):
        return self.raw.get(oid,self.closed.get(oid,{"status":"cancelled"}))
    def finish(self,oid,filled):
        record=self.raw.pop(oid)
        self.closed[oid]={**record,"status":"filled" if filled else "cancelled",
                          "filled_qty":filled,"avg_fill_price":"101" if filled else None}
        if filled:
            self.pos[B.symbol]+=filled

class SeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Store(Path(self.tmp.name)/"db")
        self.api=SeedExchange()
        self.cfg={**CFG,"auto_seed_bonds":True,"bond_seed_cooldown_seconds":60,"bond_seed_guard_enabled":False,"bond_seed_target":1}
        self.e=Engine(self.api,self.db,self.cfg,live=True)
        self.e.maintenance_stage=lambda:None
        await self.e.cycle()
        await self.e.start()
    async def asyncTearDown(self):
        self.db.db.close();self.tmp.cleanup()
    async def test_seed_one_ioc_then_bid_and_ask(self):
        await self.e.cycle()
        oid=self.db.seed_state(B.symbol)[1]
        self.assertIsNotNone(oid)
        r=self.api.raw[oid]
        self.assertEqual(r["time_in_force"],"IOC")
        self.assertEqual(r["original_qty"],1)
        self.assertEqual(r["limit_price"],"101.01")
        # In-flight order must not be replaced or duplicated.
        await self.e.cycle()
        self.assertEqual(sum(x[:3]==("create",B.symbol,"buy") for x in self.api.calls),1)
        self.api.finish(oid,1)
        await self.e.cycle()
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        bond=[r for r in self.api.raw.values() if r.get("bond_id")==B.ident]
        self.assertEqual({r["side"] for r in bond},{"buy","sell"})
        self.assertTrue(all(r["time_in_force"]=="GTC" for r in bond))
    async def test_no_seller_passive_bid(self):
        self.api.bookmap[B.symbol]=book(99,None)
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        bond=[r for r in self.api.raw.values() if r.get("bond_id")==B.ident]
        self.assertEqual(len(bond),1)
        self.assertEqual(bond[0]["time_in_force"],"GTC")
    async def test_outside_collar_no_seed(self):
        self.api.bookmap[B.symbol]=book(99,105)
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertFalse(any(r["time_in_force"]=="IOC" for r in self.api.raw.values()))
    async def test_ioc_no_fill_resumes_passive_bid_in_cooldown(self):
        await self.e.cycle()
        oid=self.db.seed_state(B.symbol)[1]
        self.api.finish(oid,0)
        await self.e.cycle()
        await self.e.cycle()
        bond=[r for r in self.api.raw.values() if r.get("bond_id")==B.ident]
        self.assertEqual(len(bond),1)
        self.assertEqual(bond[0]["time_in_force"],"GTC")
    async def test_seed_not_when_already_owned(self):
        self.api.pos[B.symbol]=1
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertTrue(any(r["side"]=="sell" and r.get("bond_id")==B.ident for r in self.api.raw.values()))
    async def test_paper_seed_has_no_exchange_mutation(self):
        e=Engine(self.api,self.db,self.cfg,live=False)
        e.maintenance_stage=lambda:None
        before=len(self.api.calls)
        await e.start()
        await e.cycle()
        self.assertEqual(e.positions[B.symbol],1)
        self.assertEqual(len(self.api.calls),before)
        await e.cycle()
        self.assertTrue(any(o.symbol==B.symbol and o.side=="sell" for o in e.orders))
    async def test_seeding_waits_for_passive_bid_cancel(self):
        self.api.bookmap[B.symbol]=book(99,None)
        await self.e.cycle()
        self.api.bookmap[B.symbol]=book(99,101)
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        await self.e.cycle()
        self.assertIsNotNone(self.db.seed_state(B.symbol)[1])
    async def test_no_seed_during_liquidation(self):
        await self.e.start(liquidate=True)
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])

class MirrorTests(unittest.TestCase):
    def test_emit_only_enqueues_no_store_call(self):
        db=Store(":memory:")
        try:
            with patch.dict("os.environ",{"TSE_API_KEY":"SECRET-TEST-KEY"}):
                mirror=TerminalMirror(db)
            r=logging.LogRecord("tsebot.engine",logging.INFO,"test",1,"LIVE create BOND buy @ 99 x1",(),None)
            mirror.emit(r)
            self.assertEqual(db.pending_events(),[])
            mirror.emit(logging.LogRecord("tsebot.api",logging.WARNING,"test",1,"SECRET-TEST-KEY",(),None))
            mirror.emit(logging.LogRecord("tsebot.discord_control",logging.WARNING,"test",1,"Discord log delivery failed: X",(),None))
            mirror.drain()
            messages=[m for _,m in db.pending_events()]
            self.assertEqual(messages,["🟦 **BOND BID** · placed 1 @ R$99.00","⚠️ **Warning** · [REDACTED]"])
        finally: db.db.close()

if __name__=="__main__":unittest.main()

class StandingsTests(unittest.TestCase):
    def test_only_selected_markets_and_selected_payout(self):
        db=Store(":memory:")
        try:
            e=Engine(None,db,CFG,live=True)
            e.instruments={I.symbol:I,B.symbol:B}
            row={"symbol":"TXX.3","side":"bid","user_tenure_seconds":"114.6",
                 "leader_tenure_seconds":"69792.8","estimated_pool":"170.82",
                 "leader_estimated_payout":"170.82","user_is_leader":False}
            e.projections={"et_date":"2026-12-17","items":[row,
                {**row,"symbol":"GOLD","user_is_leader":True,"leader_estimated_payout":"999999"},
                {**row,"symbol":"BOND","side":"ask","user_is_leader":True,"leader_estimated_payout":"15.20"}],
                "user_total_estimated_payout":"1000014.20"}
            report=e.standings_report()
            self.assertIn("1/4",report)
            self.assertIn("R$15.20",report)
            self.assertIn("1m 54s / 19h 23m",report)
            self.assertNotIn("GOLD",report)
            self.assertNotIn("1000014",report)
        finally: db.db.close()
