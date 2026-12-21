"""Compact Discord presentation; queue-only on the trading/terminal logging path."""
import asyncio
import logging
import queue
import os
import re
from decimal import Decimal, InvalidOperation

ORDER=re.compile(r"^(LIVE|PAPER) (create|replace|seed IOC) (\S+) (buy|sell) @ (\S+) x(\d+)$")
CANCEL=re.compile(r"^(LIVE|PAPER) cancel (\S+) (buy|sell) @ (\S+)$")
SEED_STATUS=re.compile(r"^(\S+) seed: (.+)$")
SEED_RESULT=re.compile(r"^(\S+) seed result: ([^,]+), filled (\S+)$")
UUID=re.compile(r"\b([0-9a-fA-F]{8})-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
OWNER_PING_PREFIX="[OWNER_PING] "

def clean(text):
    return UUID.sub(r"\1…"," ".join(str(text).split()))

def money(value):
    try:
        return f"R${Decimal(value):,.2f}"
    except (InvalidOperation,ValueError):
        return str(value)

def pretty_terminal(record, text):
    """Translate meaningful terminal messages to Discord-friendly single lines.

    Raw dependency diagnostics and duplicate lifecycle lines remain in journalctl.
    No network or disk access here.
    """
    # Voice support, gateway session IDs, login and Discord transport/debug noise are not trading events.
    if record.name=="discord" or record.name.startswith(("discord.","httpx","httpcore","asyncio")):
        return None
    if record.name=="tsebot.discord_control" and (
        text.startswith(("Discord log delivery failed","Log channel is outside configured guild","Discord ready as"))
    ):
        return None
    if text.startswith("Tenure repost "):
        _,_,symbol,side,_,price=text.split()
        return f"🔍 **{symbol} {'BID' if side=='buy' else 'ASK'}** · stalled credit, testing repost @ {money(price)}"
    if text.startswith("Tenure recovered "):
        _,_,symbol,side,delta=text.split()
        return f"✅ **{symbol} {side}** · credited time resumed ({delta}s since last sample)"
    if text.startswith("Tenure stalled after repost "):
        symbol,side=text.split()[-2:]
        return f"⚠️ **{symbol} {side}** · repost did not restore credited time"
    if text.startswith("Bidding war "):
        subject,detail=text.removeprefix("Bidding war ").split(": ",1)
        symbol,side=subject.split()
        return f"🛡️ **{symbol} {'BID' if side=='buy' else 'ASK'}** · bidding-war guard · {detail}"
    if text.startswith("Adaptive price "):
        symbol,detail=text.removeprefix("Adaptive price ").split(": ",1)
        return f"🛡️ **{symbol}** · adaptive price · {detail}"
    if text.startswith("Bond churn guard "):
        symbol,detail=text.removeprefix("Bond churn guard ").split(": ",1)
        return f"🛡️ **{symbol}** · bond churn · {detail}"
    if text.startswith("Inventory recovery "):
        symbol,detail=text.removeprefix("Inventory recovery ").split(": ",1)
        return f"🛡️ **{symbol}** · recovery · {detail}"
    if text.startswith("Inventory guard "):
        subject,detail=text.removeprefix("Inventory guard ").split(": ",1)
        symbol,side=subject.split()
        return f"🛡️ **{symbol} {'BID' if side=='buy' else 'ASK'}** · {detail}"
    if text.startswith("Lock shift blocked "):
        subject,detail=text.removeprefix("Lock shift blocked ").split(": ",1)
        symbol,side=subject.split()
        return f"⏭️ **{symbol} {'BID' if side=='buy' else 'ASK'}** · lock shift blocked · {detail}"
    if text.startswith("Market paused "):
        symbol,detail=text.removeprefix("Market paused ").split(": ",1)
        return f"⏸️ **{symbol} paused** · {clean(detail)}"
    if text.startswith("Market resumed "):
        return f"▶️ **{text.removeprefix('Market resumed ')} resumed**"
    if text.startswith("Cancel raced order visibility "):
        return "⏳ **Exchange** · cancellation awaiting verification"
    if text.startswith("Price protection blocked submission "):
        return "🛡️ **Price protection** · "+clean(text.removeprefix("Price protection blocked submission "))
    if text.startswith("Lock shift "):
        return "🔀 **Lock shift** · "+clean(text.removeprefix("Lock shift "))
    if text.startswith("Awaiting exchange reconciliation:"):
        return "⏳ **Exchange** · waiting for accepted order confirmation"
    if text.startswith("LIVE lock IOC "):
        _,_,_,symbol,side,_,price,qty=text.split()
        return f"🔀 **{symbol}** · lock-shift {side} {qty.removeprefix('x')} @ {money(price)}"
    match=ORDER.match(text)
    if match:
        mode,action,symbol,side,price,qty=match.groups()
        prefix="[PAPER] " if mode=="PAPER" else ""
        book="BID" if side=="buy" else "ASK"
        if action=="seed IOC":
            return f"🛒 {prefix}**{symbol}** · acquire {qty} · max {money(price)}"
        icon="🔁" if action=="replace" else ("🟦" if side=="buy" else "🟧")
        verb="repriced" if action=="replace" else "placed"
        return f"{icon} {prefix}**{symbol} {book}** · {verb} {qty} @ {money(price)}"
    match=CANCEL.match(text)
    if match:
        mode,symbol,side,price=match.groups()
        prefix="[PAPER] " if mode=="PAPER" else ""
        return f"✖️ {prefix}**{symbol} {'BID' if side=='buy' else 'ASK'}** · cancelled @ {money(price)}"
    match=SEED_STATUS.match(text)
    if match:
        symbol,description=match.groups()
        return f"⏳ **{symbol}** · {clean(description)}"
    match=SEED_RESULT.match(text)
    if match:
        symbol,status,qty=match.groups()
        icon="✅" if status.lower()=="filled" else "ℹ️"
        return f"{icon} **{symbol}** · inventory order {status} · {qty} filled"
    if text.startswith("Startup cleanup: "):
        value=text.split(": ",1)[1]
        return "🧹 **Startup** · managed orders cleared" if value.startswith("No active") else f"⚠️ **Startup** · {clean(value)}"
    if text in ("LIVE quoting enabled.","PAPER quoting enabled.","LIVE liquidating enabled.","PAPER liquidating enabled."):
        return None # dedicated lifecycle event already queued
    if text.startswith(("Market reopened; mode: ","Maintenance pause: ")):
        return None # dedicated schedule event already queued
    if text.startswith("Shutdown: "):
        value=text.split(": ",1)[1]
        return "🛑 **Bot offline** · managed orders cleared" if value.startswith("No active") or value.startswith("Cancelled") else f"⚠️ **Shutdown** · {clean(value)}"
    if text.startswith("LIVE | ") or text.startswith("PAPER | "):
        # Discord's /status retains full detail; terminal startup status is compact here.
        fields=text.splitlines()
        first=fields[0]
        cash=next((x.partition(": ")[2] for x in fields if x.startswith("Cash available")),"")
        cash=cash.replace("$","R$",1)
        counts=next((x.replace("Instrument count: ","").replace(" | working orders: "," markets · ")+" orders" for x in fields if x.startswith("Instrument count:")),"")
        return "📊 **"+clean(first)+"**"+(" · cash "+cash if cash else "")+(" · "+counts if counts else "")
    match=re.match(r"Cycle failed \((\d+)\): Awaiting order reconciliation:",text)
    if match:
        return f"⏳ **Exchange** · awaiting order confirmation (attempt {match.group(1)})"
    if text.startswith("Replace raced a fill/cancel;"):
        return "⏳ **Exchange** · fill/cancel raced reprice; refreshing"
    if text.startswith("Cycle failed ("):
        match=re.match(r"Cycle failed \((\d+)\): (.*)",text,re.DOTALL)
        if match:
            return f"⚠️ **Cycle {match.group(1)}** · {clean(match.group(2))}"
    if text.startswith("PAPER seed "):
        match=re.match(r"PAPER seed (\S+) buy (\d+) @ (\S+)",text)
        if match:
            return f"🛒 [PAPER] **{match.group(1)}** · acquire {match.group(2)} @ {money(match.group(3))}"
    if text.startswith("Paused: "):
        return f"⚠️ **Auto-pause** · {clean(text.partition(': ')[2])}"
    if text.startswith("Reopening blocked: "):
        return f"⚠️ **Maintenance** · reopen blocked: {clean(text.partition(': ')[2])}"
    if text.startswith("Reopening check failed: "):
        return f"⚠️ **Maintenance** · reopening check failed: {clean(text.partition(': ')[2])}"
    if text.startswith("Bounty history unavailable: "):
        return f"⚠️ **Bounties** · history unavailable: {clean(text.partition(': ')[2])}"
    if text.startswith("Daily standings unavailable: "):
        return f"⚠️ **Standings** · refresh unavailable: {clean(text.partition(': ')[2])}"
    if text.startswith("Fill log delayed for "):
        return f"⚠️ **Fill notification** · awaiting complete exchange record ({clean(text.partition(': ')[2])})"
    icon="❌ **Error**" if record.levelno>=logging.ERROR else "⚠️ **Warning**" if record.levelno>=logging.WARNING else "ℹ️ **Bot**"
    return f"{icon} · {clean(text)}"

def normalize_queued_line(text):
    """Clean pre-upgrade outbox rows too, without formatting new event lines twice."""
    # Raw dependency messages may have been persisted by the previous version.
    lowered=text.lower()
    if any(x in lowered for x in (
        "guilds intent seems to be disabled","pynacl is not installed","davey is not installed",
        "logging in using static token","has connected to gateway","discord ready as",
        "discord log delivery failed","log channel is outside configured guild"
    )):
        return None
    # Already formatted events/mirror rows: preserve them. Redact UUIDs even in life-cycle notices.
    head=text.removeprefix("[PAPER] ").lstrip()
    if head.startswith(("🟦","🟧","🔁","✖️","🛒","⏳","✅","ℹ️","⚠️","❌","📊","🧹","🛑","🟢","🔴","🏆","🤖","▶️","⏸️","🌙","☀️","🔍","🔀","🛡️","⏭️")):
        # Old raw warnings were prefixed but not formatted: translate if they look like a raw cycle.
        if head.startswith("⚠️ Cycle failed ("):
            raw=head.removeprefix("⚠️ ")
            return pretty_terminal(logging.LogRecord("tsebot.engine",logging.WARNING,"",0,raw,(),None),raw)
        return UUID.sub(r"\1…",text)
    record=logging.LogRecord("tsebot.engine",logging.INFO,"",0,text,(),None)
    return pretty_terminal(record,text)


class TerminalMirror(logging.Handler):
    def __init__(self, store):
        super().__init__(logging.INFO)
        self.store=store
        self.queue=queue.SimpleQueue()
        self.secrets=[os.getenv(key,"") for key in ("TSE_API_KEY","DISCORD_TOKEN") if os.getenv(key)]
        self.closed_for_writes=False
        self.pending=[]

    def emit(self, record):
        if self.closed_for_writes:
            return
        try:
            text=record.getMessage()
            for secret in self.secrets:
                text=text.replace(secret,"[REDACTED]")
            line=pretty_terminal(record,text)
            if not line: return
            # No SQLite, API, Discord, or await in the handler.
            for i in range(0,len(line),1750):
                self.queue.put(line[i:i+1750])
        except Exception:
            pass

    def drain(self):
        batch=self.pending
        self.pending=[]
        for _ in range(500):
            try: batch.append(self.queue.get_nowait())
            except queue.Empty: break
        if batch:
            try: self.store.events_batch(batch)
            except Exception:
                self.pending=batch

    async def run(self):
        try:
            while not self.closed_for_writes:
                self.drain()
                await asyncio.sleep(0.1)
        finally:
            self.drain()

    def detach(self):
        self.closed_for_writes=True
        logging.getLogger().removeHandler(self)
        self.drain()
