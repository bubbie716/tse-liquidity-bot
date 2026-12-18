import asyncio
import logging
import tempfile
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import unittest
from deploy.verify_idle import verify_idle
from deploy.window import in_blocked_window
from tsebot.terminal_mirror import pretty_terminal, normalize_queued_line
from tsebot.store import Store
from test_bot import CFG

class FakeReadOnlyExchange:
    def __init__(self): self.active=[]; self.status={}
    async def orders_raw(self): return self.active
    async def order(self,oid): return self.status[oid]

class VerifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_verification_and_pending_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/"live.sqlite3"; db=Store(p); api=FakeReadOnlyExchange()
            try:
                self.assertTrue(await verify_idle(api,p))
                api.active=[{"order_id":"x"}]
                with self.assertRaisesRegex(RuntimeError,"active orders"):
                    await verify_idle(api,p)
                api.active=[]
                token=db.begin("create","TXX.3",{})
                with self.assertRaisesRegex(RuntimeError,"Unresolved"):
                    await verify_idle(api,p)
                db.accepted(token,"oid","TXX.3","buy")
                api.status["oid"]={"status":"pending"}
                with self.assertRaisesRegex(RuntimeError,"terminal"):
                    await verify_idle(api,p)
                api.status["oid"]={"status":"filled"}
                self.assertTrue(await verify_idle(api,p))
            finally: db.db.close()

class WindowTests(unittest.TestCase):
    def test_window_buffer(self):
        tz=ZoneInfo("America/New_York")
        def at(h,m): return datetime(2026,12,17,h,m,tzinfo=tz)
        self.assertFalse(in_blocked_window(CFG,at(0,56)))
        self.assertTrue(in_blocked_window(CFG,at(0,57)))
        self.assertTrue(in_blocked_window(CFG,at(1,59)))
        self.assertFalse(in_blocked_window(CFG,at(2,0)))

class PrettyTests(unittest.TestCase):
    def msg(self,text,name="tsebot.engine",level=logging.INFO):
        return pretty_terminal(logging.LogRecord(name,level,"",0,text,(),None),text)
    def test_order_and_reprice(self):
        self.assertEqual(self.msg("LIVE create TXX.3 buy @ 72.31000000 x1"),"🟦 **TXX.3 BID** · placed 1 @ R$72.31")
        self.assertEqual(self.msg("LIVE replace FRB27_06 sell @ 93.84 x1"),"🔁 **FRB27_06 ASK** · repriced 1 @ R$93.84")
        self.assertEqual(self.msg("LIVE cancel TXX.3 buy @ 72.31"),"✖️ **TXX.3 BID** · cancelled @ R$72.31")
        self.assertEqual(self.msg("LIVE seed IOC FRB27_06 buy @ 93.87 x1"),"🛒 **FRB27_06** · acquire 1 · max R$93.87")
    def test_noise_and_plain_error(self):
        self.assertIsNone(self.msg("Shard ID None has connected to Gateway",name="discord.gateway"))
        self.assertIsNone(self.msg("PyNaCl is not installed",name="discord.client"))
        self.assertEqual(self.msg("Cycle failed (1): Awaiting order reconciliation: abc"),"⏳ **Exchange** · awaiting order confirmation (attempt 1)")
        self.assertEqual(self.msg("Unexpected error",level=logging.ERROR),"❌ **Error** · Unexpected error")
    def test_existing_outbox_cleaned(self):
        self.assertEqual(normalize_queued_line("LIVE create TXX.3 buy @ 72.31000000 x1"),"🟦 **TXX.3 BID** · placed 1 @ R$72.31")
        self.assertIsNone(normalize_queued_line("⚠️ PyNaCl is not installed, voice will NOT be supported"))
        self.assertEqual(normalize_queued_line("🟢 **TXX.3** bought 1 at ~72.31; position 0 → 1"),"🟢 **TXX.3** bought 1 at ~72.31; position 0 → 1")

if __name__=="__main__": unittest.main()
