import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tsebot.__main__ import load_config
from tsebot.engine import Engine
from tsebot.guards import PriceGuard
from tsebot.model import D, Order
from tsebot.store import Store, day
from test_bot import CFG, I, B, FakeExchange, book

class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.db=Store(":memory:")
        self.cfg={**CFG}
        self.g=PriceGuard(self.db,self.cfg)
        self.date="2026-12-18"
        self.g.anchor(I,self.date)
        self.g.anchor(B,self.date)
    def tearDown(self):
        self.db.db.close()
    def observe(self,ins,market,t,stamp=None,orders=()):
        return self.g.observe(ins,market,orders,t if stamp is None else stamp,t,self.date)
    def confirm(self,ins,market,start=0,orders=()):
        result=None
        for t in range(start,start+121,2):
            result=self.observe(ins,market,t,start+((t-start)//60)*60,orders)
        return result

    def test_large_drop_recovers_in_bounded_steps(self):
        ins=replace(I,ref=D("79"))
        market=book("78.95","79.05")
        self.assertEqual(self.confirm(ins,market),(D("100"),D("95")))
        self.assertGreater(self.g.bounds(ins,et_day=self.date)[0],self.g.bounds(ins,et_day=self.date)[1])
        for start in (122,244,366):
            self.assertIsNotNone(self.confirm(ins,market,start))
        # After four steps, the active band is still above the best bid.
        anchor=self.g.adaptive_anchor(ins,self.date)
        self.assertEqual(anchor,D("100")*D(".95")**4)
        self.assertGreater(self.g.bounds(ins,et_day=self.date)[0],D("79.00"))
        self.assertEqual(self.confirm(ins,market,488),(anchor,D("79")))
        lo,hi=self.g.bounds(ins,et_day=self.date)
        self.assertLessEqual(lo,D("79.00"))
        self.assertGreaterEqual(hi,D("79.00"))
        self.assertEqual(self.g.anchor(ins,self.date),D("100"))

    def test_single_bid_cannot_move_anchor(self):
        ins=replace(I,ref=D("79"))
        self.assertIsNone(self.confirm(ins,book("78.95",None)))
        self.assertIn("two-sided",self.g.adaptation_status(ins,self.date))
        self.assertEqual(self.g.adaptive_anchor(ins,self.date),D("100"))

    def test_our_quotes_are_not_evidence(self):
        ins=replace(I,ref=D("90"))
        own=Order("1",I.ident,I.symbol,"buy",D("89.99"),1)
        self.assertIsNone(self.confirm(ins,book("89.99","90.01",bq=2),orders=[own]))
        self.assertIn("external book",self.g.adaptation_status(ins,self.date))

    def test_wide_or_disagreeing_book_cannot_move_anchor(self):
        ins=replace(I,ref=D("90"))
        self.assertIsNone(self.confirm(ins,book("87","93")))
        self.assertIn("spread",self.g.adaptation_status(ins,self.date))
        self.assertIsNone(self.confirm(ins,book("94.95","95.05"),122))
        self.assertIn("disagree",self.g.adaptation_status(ins,self.date))

    def test_moving_reference_restarts_confirmation(self):
        for t in range(0,181,2):
            ref=D("90")+D(t)/100
            ins=replace(I,ref=ref)
            self.assertIsNone(self.observe(ins,book(ref-D(".01"),ref+D(".01")),t,60*(t//60)))
        self.assertEqual(self.g.adaptive_anchor(I,self.date),D("100"))

    def test_cached_reference_and_snapshot_gap_do_not_complete(self):
        ins=replace(I,ref=D("90"))
        for t in range(0,121,2):
            self.assertIsNone(self.observe(ins,book("89.99","90.01"),t,0))
        self.assertIn("fresh reference",self.g.adaptation_status(ins,self.date))
        self.observe(ins,book("89.99","90.01"),200,200)
        self.assertIsNone(self.observe(ins,book("89.99","90.01"),260,260))
        self.assertIn("0/120s",self.g.adaptation_status(ins,self.date))

    def test_active_chase_prevents_confirmation(self):
        ins=replace(I,ref=D("90"))
        self.g._state(I.symbol,"sell").until=10**12
        self.assertIsNone(self.confirm(ins,book("89.99","90.01")))
        self.assertIn("cooldown",self.g.adaptation_status(ins,self.date))

    def test_daily_drift_limit_and_pin(self):
        ins=replace(B,ref=D("111"))
        self.assertIsNone(self.confirm(ins,book("110.99","111.01")))
        self.assertIn("drift cap",self.g.adaptation_status(ins,self.date))
        cfg={**self.cfg,"daily_reference_overrides":{B.symbol:{"et_date":self.date,"reference":"100"}}}
        self.g=PriceGuard(self.db,cfg)
        ins=replace(B,ref=D("106"))
        self.assertIsNone(self.confirm(ins,book("105.99","106.01")))
        self.assertEqual(self.g.adaptive_anchor(ins,self.date),D("100"))
        self.assertIn("pinned",self.g.adaptation_status(ins,self.date))

    def test_confirmed_anchor_persists_but_candidate_does_not(self):
        ins=replace(B,ref=D("107"))
        market=book("106.99","107.01")
        self.assertEqual(self.confirm(ins,market),(D("100"),D("105")))
        self.g=PriceGuard(self.db,self.cfg)
        self.assertEqual(self.g.adaptive_anchor(ins,self.date),D("105"))
        self.assertEqual(self.g.adaptive_anchor(ins,"2026-12-19"),D("107"))
        ins=replace(B,ref=D("110"))
        self.observe(ins,book("109.99","110.01"),122)
        self.g=PriceGuard(self.db,self.cfg)
        self.assertIsNone(self.observe(ins,book("109.99","110.01"),242))
        self.assertIn("0/120s",self.g.adaptation_status(ins,self.date))

    def test_roll_and_seed_collars_remain_enforced(self):
        ins=replace(B,ref=D("107"))
        self.confirm(ins,book("106.99","107.01"))
        lo,hi=self.g.bounds(ins,seed=True,et_day=self.date)
        self.assertEqual(lo,D("104.33"))
        self.assertEqual(hi,D("107.62"))
        self.assertEqual(self.g.bounds(ins,et_day=self.date),(lo,hi))

    def test_disable_and_defaults_for_old_production_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"config.json"
            base={k:v for k,v in CFG.items() if not k.startswith("adaptive_")}
            p.write_text(json.dumps(base))
            c=load_config(p)
            self.assertTrue(c["adaptive_price_enabled"])
            self.assertEqual(c["adaptive_confirm_seconds"],120)
            c["adaptive_step_limit"]="0.5"
            p.write_text(json.dumps(c))
            with self.assertRaisesRegex(ValueError,"adaptive_step_limit"): load_config(p)
        self.g=PriceGuard(self.db,{**self.cfg,"adaptive_price_enabled":False})
        ins=replace(I,ref=D("90"))
        self.assertIsNone(self.confirm(ins,book("89.99","90.01")))
        self.assertEqual(self.g.adaptive_anchor(ins,self.date),D("100"))

class AdaptiveEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_allows_quotes_without_relaxing_inventory(self):
        db=Store(":memory:")
        api=FakeExchange()
        cfg={**CFG,"auto_seed_bonds":False}
        e=Engine(api,db,cfg,live=True)
        e.maintenance_stage=lambda:None
        try:
            await e.start()
            await e.cycle()
            api.instruments_map[I.symbol]=replace(I,ref=D("95"))
            api.bookmap[I.symbol]=book("94.99","95.01")
            api.pos[I.symbol]=5
            e.metadata_at=-1e9
            await e.cycle() # old orders outside new reference band are cancelled
            self.assertFalse(any(o.symbol==I.symbol for o in e.orders if o.status=="open" and o.price<D("97.5")))
            # Drive the same observation path with deterministic clocks; no real wait.
            e.instruments=api.instruments_map.copy()
            e.books=api.bookmap.copy()
            e.orders=[]
            e.guard.reset_adaptation()
            for t in range(0,121,2):
                e.metadata_at=(t//60)*60
                with patch("tsebot.engine.time.monotonic",return_value=t):
                    e._observe_adaptive_prices()
            self.assertEqual(e.guard.adaptive_anchor(api.instruments_map[I.symbol]),D("95"))
            e.metadata_at=-1e9
            await e.cycle()
            self.assertTrue(any(o.symbol==I.symbol and o.side=="sell" for o in e.orders))
            self.assertFalse(any(o.symbol==I.symbol and o.side=="buy" for o in e.orders))
            self.assertIn("opening 100.00",e.book_report())
            self.assertIn("Adaptive On",e.config_report())
        finally:
            db.db.close()

if __name__=="__main__": unittest.main()
