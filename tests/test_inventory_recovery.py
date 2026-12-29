import json
from dataclasses import replace
from pathlib import Path
import tempfile
import time
import unittest

from tsebot.__main__ import load_config
from tsebot.engine import Engine
from tsebot.guards import PriceGuard
from tsebot.model import D, Book
from tsebot.store import Store, day
from test_bot import CFG, I, B, book
from test_inventory_guard import InventoryExchange

class RecoveryExchange(InventoryExchange):
    def __init__(self):
        super().__init__()
        self.tifs=[]
    async def create(self,i,side,price,qty,token,time_in_force="GTC"):
        self.tifs.append((i.symbol,time_in_force))
        return await super().create(i,side,price,qty,token,time_in_force)

class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db=Store(":memory:")
        self.api=RecoveryExchange()
        self.e=Engine(self.api,self.db,{**CFG},live=True)
        self.e.maintenance_stage=lambda:None
        self.db.set(f"daily_ref:{day()}:{I.symbol}","69.40")
        self.api.instruments_map[I.symbol]=replace(I,ref=D("52.09"))
        self.api.bookmap[I.symbol]=book("54.50",None,bq=100)
        self.api.pos[B.symbol]=1
    async def asyncTearDown(self):
        self.db.db.close()
    async def start(self,pos=18):
        self.api.pos[I.symbol]=pos
        await self.e.start()
        await self.e.cycle()
    def futures(self):
        return [o for o in self.e.orders if o.symbol==I.symbol]
    def release_cooldown(self):
        self.db.set(f"inventory_recovery_last:{I.symbol}",time.time()-31)
    async def test_exact_screenshot_passive_recovery_starts(self):
        await self.start()
        self.assertEqual([(o.side,o.qty,o.price) for o in self.futures()],[("sell",1,D("54.51"))])
        self.assertIn((I.symbol,"GTC"),self.api.tifs)
        self.assertEqual(self.e.guard.bounds(self.e.instruments[I.symbol]),(D("67.67"),D("53.39")))
        self.assertIn("Recovery ASK only to ±2 · R$50.79–54.69",self.e.book_report())
        self.assertIn("Inventory recovery On",self.e.config_report())
        self.assertEqual({o.side for o in self.e.orders if o.symbol==B.symbol},{"buy","sell"})
        await self.e._snapshot()
        future=self.futures()[0]
        await self.e.cycle()
        self.assertEqual(self.futures()[0].id,future.id)

    async def test_short_recovery_mirror(self):
        self.api.bookmap[I.symbol]=book(None,"50")
        await self.start(-18)
        self.assertEqual([(o.side,o.qty,o.price) for o in self.futures()],[("buy",1,D("49.99"))])

    async def test_target_and_cooldown(self):
        await self.start(7)
        await self.e._snapshot()
        self.api.fill(self.futures()[0].id)
        await self.e.cycle()
        self.assertEqual(self.api.pos[I.symbol],6)
        self.assertEqual(self.futures(),[])
        self.release_cooldown()
        await self.e.cycle()
        await self.e._snapshot()
        self.api.fill(self.futures()[0].id)
        self.release_cooldown()
        await self.e.cycle()
        self.assertEqual(self.api.pos[I.symbol],5)
        self.assertTrue(self.e._recovery_required(self.e.instruments[I.symbol]))
        for expected in (4,3,2):
            await self.e._snapshot()
            self.api.fill(self.futures()[0].id)
            self.release_cooldown()
            await self.e.cycle()
            self.assertEqual(self.api.pos[I.symbol],expected)
        self.assertEqual(self.futures(),[])
        self.assertFalse(self.e._recovery_required(self.e.instruments[I.symbol]))
        self.assertEqual([t for s,t in self.api.tifs if s==I.symbol],["GTC"]*5)

    async def test_missing_recovery_order_is_replaced_from_tse_active_snapshot(self):
        await self.start()
        await self.e._snapshot()
        old=self.futures()[0]
        self.api.fill(old.id,reflect=False)
        self.release_cooldown()
        await self.e.cycle()
        self.assertEqual(len(self.futures()),1)
        self.assertNotEqual(self.futures()[0].id,old.id)
        self.assertEqual(self.e.positions[I.symbol],18)
        self.api.pos[I.symbol]=17
        await self.e.cycle()
        self.assertEqual(len(self.futures()),1)

    async def test_disagreeing_or_missing_book_blocks_recovery(self):
        self.api.bookmap[I.symbol]=book("58",None)
        await self.start()
        self.assertEqual(self.futures(),[])
        for b in (book(None,"54"),book("54.51","54.50"),Book((),())):
            self.api.bookmap[I.symbol]=b
            await self.e.cycle()
            self.assertEqual(self.futures(),[])

    async def test_ordinary_and_recovery_submission_guards(self):
        self.api.bookmap[I.symbol]=book(None,None)
        await self.start()
        ins=self.e.instruments[I.symbol]
        self.e.books[I.symbol]=book("54.50",None)
        for side,price,qty,kwargs in (
            ("buy",D("54.49"),1,{"recovery":True}),
            ("sell",D("54.51"),2,{"recovery":True}),
            ("sell",D("54.50"),1,{"recovery":True}),
            ("sell",D("54.70"),1,{"recovery":True}),
            ("sell",D("54.51"),1,{}),
            ("sell",D("54.51"),1,{"recovery":True,"seed":True}),
            ("sell",D("54.51"),1,{"recovery":True,"lock_baseline":18}),
        ):
            self.assertFalse(await self.e._submit(ins,side,price,qty,**kwargs))
        self.e.metadata_at-=600
        self.assertFalse(await self.e._submit(ins,"sell",D("54.51"),1,recovery=True))
        self.assertFalse(self.futures())

    async def test_cancel_risk_increasing_orders_then_recover(self):
        self.api.instruments_map[I.symbol]=replace(I,ref=D("69.40"))
        self.api.bookmap[I.symbol]=book("69.38","69.42")
        await self.start(4)
        self.assertEqual({o.side for o in self.futures()},{"buy","sell"})
        self.api.pos[I.symbol]=18
        self.api.instruments_map[I.symbol]=replace(I,ref=D("52.09"))
        self.api.bookmap[I.symbol]=book("54.50",None,bq=100)
        self.e.metadata_at=-1e9
        await self.e.cycle()
        self.assertFalse(any(r.get("futures_id")==I.ident for r in self.api.raw.values()))
        await self.e.cycle()
        self.assertEqual([(o.side,o.qty,o.price) for o in self.futures()],[("sell",1,D("54.51"))])

    async def test_active_chase_and_pause_block_new_recovery(self):
        self.e.guard._state(I.symbol,"sell").until=time.time()+60
        await self.start()
        self.assertEqual(self.futures(),[])
        self.e.guard._state(I.symbol,"sell").until=0
        self.e.paused_symbols.add(I.symbol)
        await self.e.cycle()
        self.assertEqual(self.futures(),[])

    async def test_disable_recovery_keeps_normal_price_guard(self):
        self.e.cfg["inventory_recovery_enabled"]=False
        await self.start()
        self.assertFalse(self.futures())

    async def test_public_credit_check_is_read_only_and_not_tenure(self):
        await self.start()
        self.e.projections={"et_date":day(),"program_enabled":True,"payouts_enabled":True,
                            "items":[{"symbol":I.symbol,"side":"bid","user_tenure_seconds":"1"},
                                     {"symbol":I.symbol,"side":"ask","user_tenure_seconds":"1"}]}
        self.e.credit_sample_at=time.monotonic()
        requested=[]
        async def leaderboard(symbol,date):
            requested.append((symbol,date))
            return {"et_date":date,"items":[{"side":"bid","symbol":symbol,"tenure_seconds":"999"}]}
        self.api.leaderboard=leaderboard
        n=len(self.api.calls)
        await self.e.refresh_missing_credit()
        self.assertEqual(requested,[(B.symbol,day())])
        self.assertEqual(len(self.api.calls),n)
        report=self.e.credit_report()
        self.assertIn("public leaderboard: 1 credited row(s); personal row absent",report)
        self.assertIn("public leaderboard: no side rows",report)
        self.assertFalse(self.e._credit_fresh((B.symbol,"buy")))
        self.assertEqual(self.e._credit_issue(B.symbol,"buy"),"no exchange credit row")
        await self.e.refresh_missing_credit()
        self.assertEqual(len(requested),1)

    async def test_public_credit_error_isolated(self):
        await self.start()
        self.e.projections={"et_date":day(),"items":[]}
        self.e.credit_sample_at=time.monotonic()
        async def leaderboard(symbol,date):
            raise RuntimeError("simulated unavailable")
        self.api.leaderboard=leaderboard
        await self.e.refresh_missing_credit()
        self.assertIn("public leaderboard unavailable/invalid",self.e.credit_report())

class SettingsTests(unittest.TestCase):
    def test_tsegs_stable_midpoint_outside_partial_band_allows_second_confirmation(self):
        db=Store(":memory:")
        try:
            et_day="2026-12-18"
            ins=replace(B,symbol="TSEGS_S1",ref=D("124.72"))
            db.set(f"daily_ref:{et_day}:{ins.symbol}","116.11")
            g=PriceGuard(db,CFG)
            b=book("124.80","125.99")
            moved=[]
            for t in range(0,245,2):
                result=g.observe(ins,b,[],60*(t//60),t,et_day)
                if result: moved.append(result)
            self.assertEqual(moved,[(D("116.11"),D("121.9155")),(D("121.9155"),D("124.72"))])
            self.assertGreaterEqual(g.bounds(ins,seed=True,et_day=et_day)[1],D("125.99"))
        finally: db.db.close()

    def test_only_legacy_tsegs_pin_released_and_existing_anchor_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"config.json"
            cfg={**CFG,"daily_reference_overrides":{"TSEGS_S1":{"reference":"116.11","et_date":"2026-12-18"},
                  I.symbol:{"reference":"69.4","et_date":"2026-12-18"}}}
            p.write_text(json.dumps(cfg))
            original=p.read_text()
            c=load_config(p)
            self.assertTrue(c["legacy_tsegs_anchor_released"])
            self.assertNotIn("TSEGS_S1",c["daily_reference_overrides"])
            self.assertIn(I.symbol,c["daily_reference_overrides"])
            self.assertEqual(p.read_text(),original)
            db=Store(":memory:")
            try:
                db.set("daily_ref:2026-12-18:TSEGS_S1","116.11")
                ins=replace(B,symbol="TSEGS_S1",ref=D("124.72"))
                g=PriceGuard(db,c)
                self.assertEqual(g.anchor(ins,"2026-12-18"),D("116.11"))
                self.assertTrue(g.adaptive_enabled(ins,"2026-12-18"))
                self.assertEqual(g.daily_bounds(ins,"2026-12-18"),(D("113.21"),D("119.01")))
            finally: db.db.close()
            cfg["daily_reference_overrides"]["TSEGS_S1"]["reference"]="116.12"
            p.write_text(json.dumps(cfg))
            self.assertIn("TSEGS_S1",load_config(p)["daily_reference_overrides"])
            cfg["daily_reference_overrides"]["TSEGS_S1"]["reference"]="116.11"
            cfg["adaptive_release_legacy_tsegs_anchor"]=False
            p.write_text(json.dumps(cfg))
            self.assertIn("TSEGS_S1",load_config(p)["daily_reference_overrides"])

if __name__=="__main__": unittest.main()
