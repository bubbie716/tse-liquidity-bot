"""Bond buffer, acquisition floor, TSE snapshot seed resolution and rapid turnover."""
import time
import unittest
from dataclasses import replace
from tsebot.engine import Engine
from tsebot.model import D
from tsebot.store import Store, day
from test_bot import CFG, I, B, book
from test_seed_and_mirror import SeedExchange
from test_inventory_guard import InventoryExchange

class BondBufferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db=Store(":memory:")
        self.api=SeedExchange()
        self.e=Engine(self.api,self.db,{**CFG,"auto_seed_bonds":True},live=True)
        self.e.maintenance_stage=lambda:None
        await self.e.start()
    async def asyncTearDown(self):
        self.db.db.close()
    def bond_orders(self):
        return [r for r in self.api.raw.values() if r.get("bond_id")==B.ident]
    def clear_retry(self):
        self.db.db.execute("UPDATE bond_seed SET attempted=? WHERE symbol=?",(time.time()-61,B.symbol))
        self.db.db.commit()
    async def seed_at(self,qty):
        self.api.pos[B.symbol]=qty
        await self.e.cycle()
        oid=self.db.seed_state(B.symbol)[1]
        self.assertIsNotNone(oid)
        self.assertEqual(self.api.raw[oid]["time_in_force"],"IOC")
        self.assertEqual(self.api.raw[oid]["original_qty"],1)
        return oid

    async def test_two_owned_top_up_to_three_not_four(self):
        oid=await self.seed_at(2)
        self.api.finish(oid,1)
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.api.bookmap[B.symbol]=book("99","101.03")
        self.clear_retry()
        await self.e.cycle()
        self.assertEqual(self.api.pos[B.symbol],3)
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertEqual({r["side"] for r in self.bond_orders()},{"buy","sell"})
        self.assertTrue(all(r["time_in_force"]=="GTC" for r in self.bond_orders()))

    async def test_seed_loss_floor_allows_competitive_ask_but_blocks_large_loss(self):
        oid=await self.seed_at(2)
        self.api.finish(oid,1)
        await self.e.cycle()
        await self.e.cycle()
        self.assertEqual(self.e._bond_exit_floor(B),D("100.76"))
        self.assertTrue(any(r["side"]=="sell" for r in self.bond_orders()))
        self.assertFalse(await self.e._submit(B,"sell",D("100.74"),1))
        self.assertIn("seed ASK floor R$100.76",self.e.book_report())

    async def test_passive_sell_at_seed_cost_plus_tick_then_churn_cooldown(self):
        oid=await self.seed_at(2)
        self.api.finish(oid,1)
        await self.e.cycle()
        self.api.bookmap[B.symbol]=book("99","101.02")
        await self.e.cycle()
        ask=next(r for r in self.bond_orders() if r["side"]=="sell")
        self.assertEqual(D(ask["limit_price"]),D("101.01"))
        self.api.raw.pop(ask["order_id"])
        self.api.pos[B.symbol]=2
        self.clear_retry()
        await self.e.cycle()
        self.assertGreater(self.e._bond_seed_cooldown(B.symbol),0)
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertIn("acquisition cooldown",self.e.book_report())
        self.assertTrue(any(r["side"]=="buy" for r in self.bond_orders()))
        restarted=Engine(self.api,self.db,{**CFG,"auto_seed_bonds":True},live=True)
        self.assertGreater(restarted._bond_seed_cooldown(B.symbol),0)

    async def test_absent_seed_ioc_follows_tse_position_snapshot(self):
        oid=await self.seed_at(1)
        self.api.finish(oid,1)
        self.api.pos[B.symbol]=1 # position endpoint still reports the prior quantity
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertEqual(self._active_seed_orders(),[])
        self.assertEqual(self.e._bond_exit_floor(B),D(0))
        self.assertTrue(any(r["side"]=="buy" for r in self.bond_orders()))
        self.api.pos[B.symbol]=2
        await self.e.cycle()
        self.assertEqual(self.e.positions[B.symbol],2)
        self.assertIsNone(self.db.seed_state(B.symbol)[1])

    def _active_seed_orders(self):
        return [o for o in self.api.raw.values() if o.get("time_in_force")=="IOC"]

    async def test_confirmed_sell_detector_even_if_net_inventory_unchanged(self):
        oid=await self.seed_at(2)
        self.api.finish(oid,1)
        await self.e.cycle()
        self.e.observe_bond_sell_fill(B.symbol,time.time())
        self.assertGreater(self.e._bond_seed_cooldown(B.symbol),0)
        self.assertEqual(self.api.pos[B.symbol],3)

    async def test_no_seed_against_own_ask_and_no_market_order(self):
        self.api.pos[B.symbol]=1
        self.e.cfg["auto_seed_bonds"]=False
        await self.e.cycle()
        ask=next(r for r in self.bond_orders() if r["side"]=="sell")
        self.api.bookmap[B.symbol]=book("99",ask["limit_price"])
        self.e.cfg["auto_seed_bonds"]=True
        await self.e.cycle()
        self.assertIsNone(self.db.seed_state(B.symbol)[1])
        self.assertTrue(all(r["time_in_force"]=="GTC" for r in self.bond_orders()))

    async def test_liquidate_overrides_exit_floor_explicitly(self):
        oid=await self.seed_at(0)
        self.api.finish(oid,1)
        await self.e.cycle()
        self.assertEqual(self.e._bond_exit_floor(B),D("100.76"))
        await self.e.start(liquidate=True)
        self.assertEqual(self.e._bond_exit_floor(B),D(0))

class FuturesLatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_cap_trigger_and_durable_target(self):
        db=Store(":memory:")
        api=InventoryExchange()
        cfg={**CFG,"auto_seed_bonds":False}
        api.pos[I.symbol]=-5
        e=Engine(api,db,cfg,live=True)
        e.maintenance_stage=lambda:None
        try:
            await e.start()
            await e.cycle()
            self.assertEqual(e._recovery_latch,"buy")
            self.assertEqual({o.side for o in e.orders if o.symbol==I.symbol},{"buy"})
            await e._snapshot()
            api.fill(next(o.id for o in e.orders if o.symbol==I.symbol))
            await e.cycle()
            self.assertEqual(api.pos[I.symbol],-4)
            self.assertEqual(e._recovery_latch,"buy")
            restarted=Engine(api,db,cfg,live=True)
            self.assertEqual(restarted._recovery_latch,"buy")
            self.assertEqual(db.get("futures_recovery_latch"),"buy")
            # Manual reductions below target clear the latch, not just the cap.
            api.pos[I.symbol]=-2
            await e.cycle()
            self.assertIsNone(e._recovery_latch)
            self.assertEqual({o.side for o in e.orders if o.symbol==I.symbol},{"buy","sell"})
        finally: db.db.close()

if __name__=="__main__": unittest.main()
