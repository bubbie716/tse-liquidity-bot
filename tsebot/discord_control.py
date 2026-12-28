"""Owner-only guild-scoped Discord controls."""
import asyncio
import logging
import os
import discord
from discord import app_commands
from .terminal_mirror import normalize_queued_line, OWNER_PING_PREFIX
LOG=logging.getLogger(__name__)

def make_client(engine):
    owner=int(os.environ["DISCORD_OWNER_ID"])
    guild_id=int(os.environ["DISCORD_GUILD_ID"])
    report_id=int(os.getenv("DISCORD_REPORT_CHANNEL_ID") or 0)
    guild=discord.Object(id=guild_id)
    intents=discord.Intents.none()
    intents.guilds=True
    client=discord.Client(intents=intents)
    tree=app_commands.CommandTree(client)
    report_task=None

    async def authorized(i):
        if i.user.id!=owner or i.guild_id!=guild_id:
            await i.response.send_message("Not authorized.",ephemeral=True)
            return False
        return True

    async def invoke(i,fn,*args):
        if not await authorized(i): return
        await i.response.defer(ephemeral=True)
        try:
            value=fn(*args)
            if asyncio.iscoroutine(value): value=await value
            text=str(value)
            remaining=text[:10000]
            while remaining:
                cut=min(1900,len(remaining))
                if cut<len(remaining):
                    end=remaining.rfind("\n",0,cut)
                    if end>0: cut=end
                await i.followup.send(remaining[:cut],ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
                remaining=remaining[cut:].lstrip("\n")
            if len(text)>10000: await i.followup.send("Output truncated; inspect logs or exchange dashboard.",ephemeral=True)
        except Exception as e:
            await i.followup.send(f"Failed: {str(e)[:1500]}",ephemeral=True)

    def register(name,description,fn):
        async def callback(i:discord.Interaction):
            await invoke(i,fn)
        tree.add_command(app_commands.Command(name=name,description=description,callback=callback),guild=guild)

    def register_market(name,description,fn):
        async def callback(i:discord.Interaction,instrument:str):
            await invoke(i,fn,instrument)
        tree.add_command(app_commands.Command(name=name,description=description,callback=callback),guild=guild)

    class PayoutPagesView(discord.ui.View):
        def __init__(self,pages,owner_id):
            super().__init__(timeout=300)
            self.pages=pages
            self.index=0
            self.owner_id=owner_id
            self._sync_buttons()

        def _sync_buttons(self):
            self.newer.disabled=self.index<=0
            self.older.disabled=self.index>=len(self.pages)-1

        async def interaction_check(self,i:discord.Interaction):
            if i.user.id!=self.owner_id or i.guild_id!=guild_id:
                await i.response.send_message("Not authorized.",ephemeral=True)
                return False
            return True

        @discord.ui.button(label="Newer",style=discord.ButtonStyle.secondary)
        async def newer(self,i:discord.Interaction,button:discord.ui.Button):
            self.index=max(0,self.index-1)
            self._sync_buttons()
            await i.response.edit_message(content=self.pages[self.index],view=self)

        @discord.ui.button(label="Older",style=discord.ButtonStyle.secondary)
        async def older(self,i:discord.Interaction,button:discord.ui.Button):
            self.index=min(len(self.pages)-1,self.index+1)
            self._sync_buttons()
            await i.response.edit_message(content=self.pages[self.index],view=self)

    async def payouts(i:discord.Interaction):
        if not await authorized(i):
            return
        try:
            pages=engine.payout_report_pages(days_per_page=3)
            view=PayoutPagesView(pages,owner) if len(pages)>1 else None
            await i.response.send_message(
                pages[0],view=view,ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            await i.response.send_message(f"Failed: {str(e)[:1500]}",ephemeral=True)

    tree.add_command(app_commands.Command(
        name="payouts",
        description="Browse official personal payouts, three days per page.",
        callback=payouts),guild=guild)

    register("start","Enable liquidity quoting in the configured mode.",engine.start)
    register("stop","Pause and cancel only bot-managed orders.",engine.stop)
    register("emergency","Pause immediately and verify managed order cancellations.",engine.stop)
    register("liquidate","Pause quoting and place passive inventory-reducing limits.",lambda:engine.start(liquidate=True))
    register("cancel_txx3_exit","Disable TXX.3 exit-only and pause that market.",engine.cancel_futures_exit)
    register("status","Show current mode and latest data health.",engine.status)
    register("risk","Show worst-side unleveraged notional exposure.",engine.risk_report)
    register("positions","Show current selected-instrument positions.",engine.position_report)
    register("orders","Show managed working orders.",engine.order_report)
    register("credit","Diagnose missing or stale exchange credit rows.",engine.credit_report)
    register("book","Compare our quotes, market depth and credited tenure.",engine.book_report)
    register("profit","Show NAV change since the first bot snapshot.",engine.profit_report)
    register("bounties","Show observed best-price time (not credited FIFO tenure).",engine.bounty_report)
    register("standings","Show credited bounty standings for the selected markets only.", engine.standings_report)

    register("opportunities","Rank sides by historical daily bounty payout.",engine.opportunity_report)
    register("config","Show startup configuration; edit config.json and restart to change.",
             engine.config_report)
    register_market("pause","Pause and cancel managed orders for one instrument.",engine.pause_symbol)
    register_market("resume","Resume one paused instrument; price guards still apply.",engine.resume_symbol)

    async def reconcile_txx3(i:discord.Interaction, position:int, reviewed_order_history:bool):
        async def reconcile():
            result=await engine.reconcile_txx3(position,reviewed_order_history)
            if not str(result).startswith("TXX.3 reconciled at"):
                engine._queue_txx_reconciliation_alert(str(result))
            return result
        await invoke(i,reconcile)
    tree.add_command(app_commands.Command(
        name="reconcile_txx3",
        description="Manually reconcile TXX.3 after review; exit recovery may keep one reducing limit.",
        callback=reconcile_txx3),guild=guild)

    flush_lock=asyncio.Lock()

    async def flush_logs():
        if not report_id or not client.is_ready(): return
        async with flush_lock:
            channel=client.get_channel(report_id) or await client.fetch_channel(report_id)
            if getattr(getattr(channel,"guild",None),"id",None)!=guild_id:
                LOG.error("Log channel is outside configured guild"); return
            # Batch terminal and event lines, independent of trading. Bounded each pass.
            for _ in range(10):
                batch=engine.store.pending_events(12)
                if not batch: return
                messages=[]
                ids=[]
                size=0
                ping_owner=False
                for event_id,line in batch:
                    tagged=line.startswith(OWNER_PING_PREFIX)
                    if tagged:
                        line=line.removeprefix(OWNER_PING_PREFIX)
                    line=normalize_queued_line(line)
                    if not line:
                        ids.append(event_id)
                        continue
                    line=line[:1800]
                    if tagged:
                        line=f"<@{owner}> {line}"
                    if size+len(line)+1>1900 and messages: break
                    messages.append(line)
                    ids.append(event_id)
                    size+=len(line)+1
                    ping_owner=ping_owner or tagged
                if messages:
                    mentions=(discord.AllowedMentions(everyone=False,users=[discord.Object(id=owner)],roles=False,replied_user=False)
                              if ping_owner else discord.AllowedMentions.none())
                    await channel.send("\n".join(messages),allowed_mentions=mentions)
                engine.store.mark_sent(ids)
    client.flush_logs=flush_logs

    async def reports():
        while not client.is_closed():
            try:
                await flush_logs()
            except Exception as e:
                LOG.warning("Discord log delivery failed: %s",type(e).__name__)
                await asyncio.sleep(5)
            await asyncio.sleep(0.5)

    announced=False
    @client.event
    async def on_ready():
        nonlocal report_task, announced
        LOG.info("Discord ready as %s",client.user)
        try:
            if not announced:
                engine.store.event(f"🤖 **Bot online** · {'LIVE' if engine.live else 'PAPER'}")
                announced=True
            await tree.sync(guild=guild)
            if not report_task or report_task.done(): report_task=asyncio.create_task(reports())
        except Exception as e:
            LOG.error("Discord command sync failed: %s",type(e).__name__)
    return client

