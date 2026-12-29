import logging
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tsebot.api import APIError
from tsebot.engine import Engine
from tsebot.guards import PriceGuard
from tsebot.model import D
from tsebot.store import Store, day
from tsebot.terminal_mirror import pretty_terminal
from tsebot.__main__ import load_config
from test_bot import CFG, I, B, FakeExchange, book

class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Store(Path(self.tmp.name)/"db")
    def tearDown(self):
        self.db.db.close()
        self.tmp.cleanup()

    def test_anchor_persists_and_rolls_over(self):
        g=PriceGuard(self.db,CFG)
        current=replace(B,ref=D("116.11"))
        later=replace(B,ref=D("122.45"))
        self.assertEqual(g.daily_bounds(current,"2026-12-18"),(D("113.21"),D("119.01")))
        restarted=PriceGuard(self.db,CFG)
        self.assertEqual(restarted.daily_bounds(later,"2026-12-18"),(D("113.21"),D("119.01")))
        self.assertEqual(restarted.anchor(later,"2026-12-19"),D("122.45"))

    def test_date_override_and_seed_cannot_bypass_daily_cap(self):
        cfg={**CFG,"daily_reference_overrides":{B.symbol:{"et_date":"2026-12-18","reference":"116.11"}},
             "bond_seed_collars":{B.symbol:"0.10"}}
        g=PriceGuard(self.db,cfg)
        later=replace(B,ref=D("122.45"))
        self.assertEqual(g.bounds(later,seed=True,et_day="2026-12-18")[1],D("119.01"))
        self.assertEqual(g.anchor(later,"2026-12-19"),D("122.45"))

    def test_fourth_increase_blocked_and_persisted(self):
        g=PriceGuard(self.db,CFG)
        g.record(B.symbol,"buy",D("100"),now=100)
        for i in range(1,4):
            p=D("100")+D(".02")*i
            self.assertFalse(g.assess(B.symbol,"buy",p,now=100+i))
            g.record(B.symbol,"buy",p,now=100+i)
        self.assertTrue(g.assess(B.symbol,"buy",D("100.08"),now=104))
        g=PriceGuard(self.db,CFG)
        self.assertTrue(g.active(B.symbol,"buy",now=105))
        self.assertFalse(g.active(B.symbol,"sell",now=105))
        self.assertFalse(g.active(I.symbol,now=105))
        self.assertFalse(g.active(B.symbol,now=164))

    def test_sells_and_nonaggressive_moves(self):
        g=PriceGuard(self.db,CFG)
        g.record(B.symbol,"sell",D("100"),now=100)
        for i in range(1,4):
            p=D("100")-D(".02")*i
            self.assertFalse(g.assess(B.symbol,"sell",p,now=100+i))
            g.record(B.symbol,"sell",p,now=100+i)
        g.record(B.symbol,"sell",D("101"),now=104)
        self.assertFalse(g.assess(B.symbol,"sell",D("100.98"),now=105))
        g.record(B.symbol,"sell",D("100.98"),now=105)
        self.assertFalse(g.assess(B.symbol,"sell",D("100.96"),now=130))

    def test_config_defaults_and_validation(self):
        cfg=load_config(Path("config.json"))
        self.assertEqual((cfg["tenure_poll_seconds"],cfg["tenure_stall_seconds"]),(3,12))
        self.assertEqual(cfg["chase_move_limit"],4)

    def test_guard_logs(self):
        template="Bidding war TSEGS_S1 buy: 60s cooldown; retain only safe quote"
        r=logging.LogRecord("tsebot.engine",logging.WARNING,"",0,template,(),None)
        self.assertIn("**TSEGS_S1 BID**",pretty_terminal(r,template))
        self.assertIn("60s",pretty_terminal(r,template))

class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Store(Path(self.tmp.name)/"db")
        self.api=FakeExchange()
        self.cfg={**CFG,"bond_symbols":[B.symbol]}
        self.e=Engine(self.api,self.db,self.cfg,live=True)
        self.e.maintenance_stage=lambda *args: None
    async def asyncTearDown(self):
        self.db.db.close()
        self.tmp.cleanup()

    async def test_bid_race_cooldown_keeps_other_market_working(self):
        await self.e.start()
        await self.e.cycle()
        for i in range(1,5):
            self.api.bookmap[B.symbol]=book(D("99")+D(".02")*i,101)
            await self.e.cycle()
        self.assertTrue(self.e.guard.active(B.symbol,"buy"))
        bond=next(o for o in self.e.orders if o.symbol==B.symbol)
        self.assertEqual(bond.price,D("99.07"))
        self.api.bookmap[I.symbol]=book(99.2,101)
        await self.e.cycle()
        self.assertEqual(next(o for o in self.e.orders if o.symbol==I.symbol and o.side=="buy").price,D("99.21"))
        self.assertEqual(next(o for o in self.e.orders if o.symbol==B.symbol).price,D("99.07"))
        self.assertIn("cooldown",self.e.book_report())

    async def test_pause_symbol_persists_without_cancel_other_market(self):
        await self.e.start()
        await self.e.cycle()
        ids={o.id for o in self.e.orders if o.symbol==I.symbol}
        result=await self.e.pause_symbol(B.symbol)
        self.assertIn("paused",result)
        self.assertEqual(set(self.api.raw),ids)
        await self.e.cycle()
        self.assertNotIn(B.symbol,{o.symbol for o in self.e.orders})
        new=Engine(self.api,self.db,self.cfg,live=True)
        self.assertIn(B.symbol,new.paused_symbols)
        result=await self.e.resume_symbol(B.symbol)
        self.assertIn("resumed",result)
        await self.e.cycle()
        self.assertIn(B.symbol,{o.symbol for o in self.e.orders})
        self.assertIn("**Price protection**",self.e.config_report())

    async def test_active_order_snapshot_replaces_absent_acknowledged_order(self):
        await self.e.start()
        await self.e.cycle()
        oid=next(iter(self.e._recent_ack))
        symbol,side=self.db.managed()[oid]
        self.api.raw.pop(oid)
        await self.e.cycle()
        self.assertNotIn(oid,self.e._recent_ack)
        self.assertFalse(self.db.uncertain())
        # The missing order is handled from the current active-order snapshot;
        # normal quoting may submit a replacement without a detail-endpoint gate.
        replacement=[o for o in self.e.orders if o.symbol==symbol and o.side==side]
        self.assertEqual(len(replacement),1)
        self.assertNotEqual(replacement[0].id,oid)

    async def test_inflated_seed_blocked_even_with_rolling_reference(self):
        self.cfg["auto_seed_bonds"]=True
        self.cfg["daily_reference_overrides"]={B.symbol:{"et_date":day(),"reference":"116.11"}}
        self.api.instruments_map[B.symbol]=replace(B,ref=D("122.45"))
        self.api.bookmap[B.symbol]=book(121.99,122.45)
        await self.e.start()
        await self.e.cycle()
        self.assertFalse(any(c[0]=="create" and c[1]==B.symbol for c in self.api.calls))
        self.assertEqual(self.e.guard.daily_bounds(self.api.instruments_map[B.symbol])[1],D("119.01"))

if __name__=="__main__": unittest.main()
