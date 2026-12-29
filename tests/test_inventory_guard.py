"""Regression coverage for excess positions, pending fills, and credit diagnostics."""
import logging
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from tsebot.api import APIError
from tsebot.engine import Engine
from tsebot.model import D, Order
from tsebot.store import Store, day
from tsebot.terminal_mirror import pretty_terminal
from tsebot.tenure import Observation, TenureMonitor
from tsebot.__main__ import load_config
from test_bot import CFG,I,B,FakeExchange,book

class InventoryExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.closed={}
        self.hide=set()
    async def order(self,oid):
        if oid in self.hide: raise APIError("order not visible",404)
        return self.raw.get(oid,self.closed.get(oid,{"status":"cancelled"}))
    def fill(self,oid,reflect=True):
        r=self.raw.pop(oid)
        self.closed[oid]={**r,"status":"filled","filled_qty":r["original_qty"]}
        if reflect:
            self.pos[I.symbol]+=r["original_qty"]*(1 if r["side"]=="buy" else -1)

class InventoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db=Store(":memory:")
        self.api=InventoryExchange()
        self.e=Engine(self.api,self.db,{**CFG,"futures_position_limit":5},live=True)
        self.e.maintenance_stage=lambda:None
    async def asyncTearDown(self):
        self.db.db.close()
    async def start(self,pos):
        self.api.pos[I.symbol]=pos
        self.api.pos[B.symbol]=1
        await self.e.start()
        await self.e.cycle()
    def futures(self):
        return [o for o in self.e.orders if o.symbol==I.symbol]

    async def test_large_long_quotes_only_sell_and_bonds_unchanged(self):
        await self.start(18)
        self.assertEqual([o.side for o in self.futures()],["sell"])
        self.assertEqual({o.side for o in self.e.orders if o.symbol==B.symbol},{"buy","sell"})
        self.assertIn("blocked BID",self.e.status())

    async def test_large_short_quotes_only_buy(self):
        await self.start(-18)
        self.assertEqual([o.side for o in self.futures()],["buy"])
        self.assertIn("blocked ASK",self.e.status())

    async def test_cap_cancels_existing_bid_and_resumes_at_inner_target(self):
        await self.start(4)
        bid=next(o for o in self.futures() if o.side=="buy")
        self.api.pos[I.symbol]=5
        await self.e.cycle()
        self.assertNotIn(bid.id,self.api.raw)
        await self.e.cycle()
        self.assertEqual({o.side for o in self.futures()},{"sell"})
        self.api.pos[I.symbol]=4
        await self.e.cycle()
        self.assertEqual({o.side for o in self.futures()},{"sell"})
        self.api.pos[I.symbol]=2
        await self.e.cycle()
        self.assertIsNone(self.e._recovery_latch)
        await self.e.cycle() # allow replacement ask confirmation before adding bid
        self.assertEqual({o.side for o in self.futures()},{"buy","sell"})

    async def test_remaining_and_pending_contracts_count(self):
        await self.start(4)
        old=next(o for o in self.futures() if o.side=="buy")
        self.assertEqual(self.e._inventory_capacity(I,"buy"),0)
        self.assertEqual(self.e._inventory_capacity(I,"buy",old),1)
        self.assertFalse(self.e._affordable(I,"buy",old.price,1))
        before=len(self.api.calls)
        self.assertFalse(await self.e._submit(I,"buy",old.price,1))
        self.assertEqual(len(self.api.calls),before)

    async def test_partial_quantity_clamped(self):
        self.e.cfg["quote_quantity"]=3
        await self.start(4)
        self.assertEqual(next(o for o in self.futures() if o.side=="buy").qty,1)
        self.assertEqual(next(o for o in self.futures() if o.side=="sell").qty,3)

    async def test_missing_active_order_is_replaced_from_tse_snapshot(self):
        await self.start(4)
        bid=next(o for o in self.futures() if o.side=="buy")
        self.api.fill(bid.id,reflect=False)  # TSE no longer reports it as active.
        await self.e.cycle()
        bids=[o for o in self.futures() if o.side=="buy"]
        self.assertEqual(len(bids),1)
        self.assertNotEqual(bids[0].id,bid.id)
        self.assertEqual(self.e.positions[I.symbol],4)
        self.assertFalse(self.db.uncertain())

    async def test_external_active_order_is_reserved_and_left_untouched(self):
        await self.start(4)
        manual={"order_id":"other-bot","futures_id":I.ident,"side":"buy",
                "limit_price":"99","original_qty":1,"filled_qty":0,"status":"open"}
        self.api.raw[manual["order_id"]]=manual
        await self.e.cycle()
        await self.e.cycle()
        self.assertIn("other-bot",self.api.raw)
        self.assertFalse(any(o.side=="buy" for o in self.futures()))
        self.assertTrue(any(o.id=="other-bot" for o in self.e.external_orders))

    async def test_position_snapshot_at_cap_stops_risk_increasing_side(self):
        await self.start(4)
        self.api.pos[I.symbol]=5
        await self.e.cycle()
        await self.e.cycle()
        self.assertEqual({o.side for o in self.futures()},{"sell"})
        self.assertIn("blocked BID",self.e.status())

    async def test_offsetting_disappearances_follow_current_position_snapshot(self):
        await self.start(0)
        await self.e._snapshot()
        for o in self.futures(): self.api.fill(o.id,reflect=True)
        await self.e.cycle()
        self.assertEqual(self.api.pos[I.symbol],0)
        self.assertEqual({o.side for o in self.futures()},{"buy","sell"})

    async def test_negative_position_uses_snapshot_to_size_asks(self):
        await self.start(-4)
        self.api.pos[I.symbol]=-5
        await self.e.cycle()
        await self.e.cycle()
        self.assertFalse(any(o.side=="sell" for o in self.futures()))
        self.assertTrue(any(o.side=="buy" for o in self.futures()))

    async def test_lock_shift_cannot_increase_excess_inventory(self):
        self.e.cfg["lock_shift_max_position"]=20
        await self.start(5)
        self.assertFalse(self.e._lock_params_ok(I,"buy",D("100"),5))
        self.assertTrue(self.e._lock_params_ok(I,"sell",D("100"),5))

    async def test_cancel_400_waits_for_next_tse_active_snapshot(self):
        await self.start(2)
        await self.e._snapshot()
        bid=next(o for o in self.futures() if o.side=="buy")
        async def reject(_): raise APIError("bad request",400)
        self.api.cancel=reject
        await self.e._cancel(bid)
        self.assertIn(bid.id,self.e._cancel_pending)
        self.api.fill(bid.id)
        await self.e._snapshot()
        self.assertNotIn(bid.id,self.e._cancel_pending)

    async def test_replace_400_terminal_race(self):
        await self.start(2)
        await self.e._snapshot()
        bid=next(o for o in self.futures() if o.side=="buy")
        async def reject(*args): raise APIError("bad request",400)
        self.api.replace=reject
        self.assertFalse(await self.e._submit(I,"buy",bid.price,1,old=bid))
        self.api.fill(bid.id)
        self.assertFalse(await self.e._submit(I,"buy",bid.price,1,old=bid))
        self.assertFalse(self.db.uncertain())

    async def test_missing_credit_is_explicit(self):
        await self.start(0)
        self.e.credit_sample_at=time.monotonic()
        self.e.projections={"et_date":day(),"items":[{"symbol":I.symbol,"side":"bid","user_tenure_seconds":"1"}]}
        self.assertEqual(self.e._credit_issue(B.symbol,"buy"),"no exchange credit row")
        self.assertIn("no exchange credit row",self.e.book_report())
        self.assertIn("no exchange credit row",self.e.credit_report())

    async def test_repeated_depth_block_log_is_deduplicated(self):
        with self.assertLogs("tsebot.engine",level="INFO") as records:
            self.e._lock_skip(I.symbol,"buy","competing depth ~2; exactly one required")
            self.e._lock_skip(I.symbol,"buy","competing depth ~3; exactly one required")
            self.e._lock_skip(I.symbol,"buy","competing depth ~2; exactly one required")
        self.assertEqual(len(records.output),1)

class OtherTests(unittest.TestCase):
    def test_unrelated_credit_recovery_survives_pending_ack(self):
        m=TenureMonitor()
        fut=(I.symbol,"buy"); bond=(B.symbol,"buy")
        for key in (fut,bond):
            m.observations[key]=Observation("id",D("100"),1,True)
            m.states[key]="waiting"
        m.suspend_observations(I.symbol)
        self.assertNotIn(fut,m.observations)
        self.assertIn(bond,m.observations)

    def test_default_cap(self):
        self.assertEqual(load_config(Path("config.json"))["futures_position_limit"],20)
    def test_inventory_log_format(self):
        message="Inventory guard TXX.3 buy: net position / outstanding order cap (position +5, limit ±5)"
        record=logging.LogRecord("tsebot.engine",logging.INFO,"",0,message,(),None)
        self.assertIn("🛡️ **TXX.3 BID**",pretty_terminal(record,message))

if __name__=="__main__": unittest.main()
