import argparse
import asyncio
import fcntl
import json
import logging
import os
from pathlib import Path
import signal
from datetime import date, time as clocktime
from zoneinfo import ZoneInfo
from .api import TSE
from .store import Store
from .engine import Engine
from .model import dec
from .guards import ADAPTIVE_DEFAULTS, RECOVERY_DEFAULTS, BOND_BUFFER_DEFAULTS
from .terminal_mirror import TerminalMirror

LOG=logging.getLogger("tsebot")

def envfile(path):
    if not path.exists(): return
    try:
        from dotenv import load_dotenv
        load_dotenv(path,override=False)
    except ImportError:
        # Simple KEY=VALUE support for a dry-run without optional dependencies.
        for line in path.read_text().splitlines():
            line=line.strip()
            if not line or line.startswith("#") or "=" not in line: continue
            k,v=line.split("=",1)
            os.environ.setdefault(k.strip(),v.strip().strip('"').strip("'"))

def load_config(path):
    cfg=json.loads(path.read_text())
    if not 0.5 <= float(cfg["poll_seconds"]) <= 60: raise ValueError("poll_seconds must be 0.5–60")
    if not 1 <= int(cfg["quote_quantity"]) <= 100 or int(cfg["quote_quantity"])!=cfg["quote_quantity"]: raise ValueError("invalid quote_quantity")
    if not 0 < dec(cfg["budget"]) <= 10000: raise ValueError("budget must be positive and <= $10,000")
    if not 0 < dec(cfg["per_symbol_cap"]) <= dec(cfg["budget"]): raise ValueError("invalid per_symbol_cap")
    if not 0 <= dec(cfg["cash_reserve"]) < dec(cfg["budget"]): raise ValueError("invalid cash_reserve")
    if not 0 < dec(cfg["price_collar"]) <= dec("0.1"): raise ValueError("price_collar must be > 0 and <= 0.1")
    if cfg["futures_symbol"]!="TXX.3": raise ValueError("V1 supports only TXX.3 and bonds")
    if not isinstance(cfg["bond_symbols"],list) or not all(isinstance(s,str) for s in cfg["bond_symbols"]): raise ValueError("invalid bond_symbols")
    if dec(cfg["bond_tick"])<=0: raise ValueError("invalid bond_tick")
    if min(cfg["metadata_seconds"],cfg["standings_seconds"],cfg["bounty_refresh_seconds"])<10: raise ValueError("report/metadata refresh must be >=10s")
    if not isinstance(cfg["max_failures"],int) or cfg["max_failures"]<1: raise ValueError("max_failures must be positive integer")
    ZoneInfo(cfg["maintenance_timezone"])
    start=clocktime.fromisoformat(cfg["maintenance_start"])
    end=clocktime.fromisoformat(cfg["maintenance_end"])
    if start==end or start.second or end.second:
        raise ValueError("invalid maintenance window")
    if not 0 <= cfg["maintenance_cancel_lead_seconds"] <= 600:
        raise ValueError("invalid preclose lead")
    cfg.setdefault("auto_seed_bonds",True)
    cfg.setdefault("bond_seed_cooldown_seconds",60)
    if not isinstance(cfg["auto_seed_bonds"],bool):
        raise ValueError("auto_seed_bonds must be boolean")
    if not isinstance(cfg["bond_seed_cooldown_seconds"],(int,float)) or cfg["bond_seed_cooldown_seconds"]<10:
        raise ValueError("bond_seed_cooldown_seconds must be >=10")
    # Existing deployment config is preserved except for the one-time TXX.3
    # position-cap migration performed by deploy.sh.
    defaults={"tenure_poll_seconds":3,"tenure_stall_seconds":12,"tenure_max_age_seconds":15,
              "tenure_repost_enabled":True,"repost_cooldown_seconds":30,"repost_daily_limit":240,
              "lock_shift_enabled":False,"lock_shift_daily_limit":21,"lock_shift_cooldown_seconds":60,
              "lock_shift_max_position":5,"futures_position_limit":20,
              "daily_price_collar":cfg["price_collar"],"daily_price_collars":{},
              "bond_seed_collars":{},"daily_reference_overrides":{},
              "chase_move_limit":4,"chase_window_seconds":20,"chase_cooldown_seconds":60}
    for k,v in {**defaults,**ADAPTIVE_DEFAULTS,**RECOVERY_DEFAULTS,**BOND_BUFFER_DEFAULTS}.items(): cfg.setdefault(k,v)
    cfg.setdefault("inventory_recovery_target",min(2,max(0,cfg["futures_position_limit"]-1)))
    if type(cfg["inventory_recovery_target"]) is not int or not 0<=cfg["inventory_recovery_target"]<cfg["futures_position_limit"]:
        raise ValueError("inventory_recovery_target must be a nonnegative integer below futures_position_limit")
    for k in ("tenure_repost_enabled","lock_shift_enabled","adaptive_price_enabled","adaptive_futures_one_sided_enabled","adaptive_futures_reference_only_enabled","inventory_recovery_enabled","adaptive_release_legacy_tsegs_anchor","bond_seed_guard_enabled"):
        if not isinstance(cfg[k],bool): raise ValueError(f"{k} must be boolean")
    for key,lo,hi in (("tenure_poll_seconds",2,30),("tenure_stall_seconds",10,300),
                      ("tenure_max_age_seconds",5,120),("repost_cooldown_seconds",10,3600),
                      ("repost_daily_limit",0,1000),("lock_shift_daily_limit",0,100),
                      ("lock_shift_cooldown_seconds",20,3600),("lock_shift_max_position",1,35),
                      ("futures_position_limit",1,100),("adaptive_confirm_seconds",60,1800),
                      ("inventory_recovery_cooldown_seconds",15,600),
                      ("bond_seed_target",1,20),("bond_seed_min_exit_ticks",1,100),
                      ("bond_seed_churn_window_seconds",30,1800),("bond_seed_churn_cooldown_seconds",60,3600),
                      ("chase_move_limit",2,20),("chase_window_seconds",5,120),
                      ("chase_cooldown_seconds",10,600)):
        if type(cfg[key]) is not int or not lo<=cfg[key]<=hi:
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
    if cfg["tenure_max_age_seconds"]<2*cfg["tenure_poll_seconds"] or cfg["tenure_stall_seconds"]<2*cfg["tenure_poll_seconds"]:
        raise ValueError("Tenure stall and freshness windows must cover at least two polls")
    # Empty list in the first version meant all active bonds. The user selected
    # exactly these three; upgrades of that default stay in that universe.
    if not cfg["bond_symbols"]:
        cfg["bond_symbols"]=["FRB27_06","FRB27_07","TSEGS_S1"]
    selected={cfg["futures_symbol"],*cfg["bond_symbols"]}
    if not 0<dec(cfg["daily_price_collar"])<=dec("0.1"):
        raise ValueError("daily_price_collar must be >0 and <=0.1")
    for key,allowed in (("daily_price_collars",selected),("bond_seed_collars",set(cfg["bond_symbols"]))):
        mapping=cfg[key]
        if not isinstance(mapping,dict) or any(k not in allowed or not 0<dec(v)<=dec("0.1") for k,v in mapping.items()):
            raise ValueError(f"Invalid {key}: use selected symbols and collars >0 and <=0.1")
    for key,max_value in (("inventory_recovery_adverse_collar","0.025"),("inventory_recovery_favorable_collar","0.10"),
                          ("adaptive_step_limit","0.10"),("adaptive_futures_reference_only_step_limit","0.10"),("adaptive_futures_max_drift","0.50"),
                          ("adaptive_bond_max_drift","0.25"),("adaptive_stability","0.025"),
                          ("adaptive_max_spread","0.05"),("adaptive_reference_agreement","0.05")):
        if not 0<dec(cfg[key])<=dec(max_value):
            raise ValueError(f"{key} must be >0 and <= {max_value}")
    overrides=cfg["daily_reference_overrides"]
    if not isinstance(overrides,dict):
        raise ValueError("daily_reference_overrides must be an object")
    for symbol,entry in overrides.items():
        if symbol not in selected or not isinstance(entry,dict) or set(entry)!={"et_date","reference"}:
            raise ValueError("Invalid daily_reference_overrides entry")
        if date.fromisoformat(entry["et_date"]).isoformat()!=entry["et_date"] or not dec(entry["reference"]).is_finite() or dec(entry["reference"])<=0:
            raise ValueError("Invalid daily reference date or price")
    # Release only the exact old pin requested by the owner. Preserve the
    # SQLite daily baseline and any other explicit, including future, overrides.
    legacy=overrides.get("TSEGS_S1")
    cfg["legacy_tsegs_anchor_released"]=bool(cfg["adaptive_release_legacy_tsegs_anchor"] and
        legacy and legacy["et_date"]=="2026-12-18" and dec(legacy["reference"])==dec("116.11"))
    if cfg["legacy_tsegs_anchor_released"]:
        cfg["daily_reference_overrides"]={k:v for k,v in overrides.items() if k!="TSEGS_S1"}
    return cfg

async def main(args, cfg, db):
    api=TSE(os.getenv("TSE_API_KEY",""))
    store=Store(db)
    reporting_api=TSE(api.key,max_connections=4) if args.command=="run" else None
    tenure_api=TSE(api.key,max_connections=2) if args.command=="run" and args.live else None
    engine=Engine(api,store,cfg,live=args.live,log_api=reporting_api,tenure_api=tenure_api)
    mirror=None
    mirror_task=None
    try:
        if args.command=="run" and os.getenv("DISCORD_TOKEN") and os.getenv("DISCORD_REPORT_CHANNEL_ID"):
            mirror=TerminalMirror(store)
            logging.getLogger().addHandler(mirror)
            mirror_task=asyncio.create_task(mirror.run())
        if args.live and not api.key:
            raise ValueError("Set TSE_API_KEY in .env before using --live")
        if args.command=="check":
            await engine.refresh_metadata()
            print("Public market metadata:")
            for s,i in engine.instruments.items():
                b=await api.book(i)
                print(f"  {s} {i.kind}: bid={b.bid}, ask={b.ask}, reference={i.ref}, tick={i.tick}, multiplier={i.multiplier}")
            if args.live:
                raw=await api.orders_raw()
                p=await api.portfolio()
                print(f"Exchange reports available balance: {p['available_balance']}, NAV: {p.get('total_value','unknown')}")
                print(f"Active account orders: {len(raw)} (managed: {sum(str(x['order_id']) in store.managed() for x in raw)})")
                # Read-only raw futures positions optional for diagnosing undocumented response fields.
                if args.show_positions_schema:
                    raw_positions=await api.req("GET","futures/positions",auth=True)
                    print("Raw futures position response (private):",json.dumps(raw_positions,default=str,indent=2))
                print("Normalized selected positions:",await api.positions(engine.instruments))
                print("Exchange trading permissions:",await api.req("GET","account/permissions",auth=True))
                print("Unresolved journal entries:",len(store.uncertain()))
            print("Read-only check complete. No orders sent.")
            return
        if args.command=="reconcile":
            if not args.live or not args.confirm:
                raise ValueError("Use reconcile --live --confirm only after manually reviewing TSE")
            raw=await api.orders_raw()
            if raw: raise ValueError("Account has active orders; manually cancel/review first")
            for oid in store.unseen():
                detail=await api.order(oid)
                if detail.get("status") not in ("filled","cancelled","rejected"):
                    raise ValueError(f"Known accepted order {oid} is not terminal")
                store.seen(oid)
            store.acknowledge()
            print("Unresolved writes marked manually reviewed. Check inventory again before starting.")
            return

        if args.command=="once":
            await engine.cycle() # paused, no order mutations
            print(engine.status())
            print(engine.position_report())
            print(engine.risk_report())
            return

        in_maintenance=bool(engine.maintenance_stage())
        if in_maintenance:
            await engine.maintenance_gate()
        if args.live and not in_maintenance:
            result=await engine.stop() # cancel orphaned bot-managed quotes before re-arming
            LOG.info("Startup cleanup: %s",result)
            if result.startswith("Cancellation not fully"):
                raise RuntimeError("Startup cleanup incomplete; inspect the exchange before restarting")
        if not in_maintenance:
            await engine.cycle() # check schema/auth before writing
        token=os.getenv("DISCORD_TOKEN","")
        if args.live and not token and not args.autostart:
            raise ValueError("Use --autostart for headless live mode, or configure Discord and /start")
        if args.autostart or (not args.live and cfg["auto_start_paper"]):
            LOG.info(await engine.start())
        stop_event=asyncio.Event()
        loop=asyncio.get_running_loop()
        for sig in (signal.SIGINT,signal.SIGTERM):
            loop.add_signal_handler(sig,stop_event.set)
        tasks=[asyncio.create_task(engine.run()),asyncio.create_task(stop_event.wait())]
        client=None
        if token:
            if not os.getenv("DISCORD_OWNER_ID") or not os.getenv("DISCORD_GUILD_ID"):
                raise ValueError("Discord token requires owner ID and guild ID")
            from .discord_control import make_client
            client=make_client(engine)
            tasks.append(asyncio.create_task(client.start(token)))
        LOG.info(engine.status())
        done,pending=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
        try:
            for t in done: t.result()
        finally:
            engine.shutdown=True
            # Stop after any currently executing cycle releases the engine lock.
            LOG.info("Shutdown: %s",await engine.stop())
            if mirror: mirror.drain()
            if client:
                try:
                    await asyncio.wait_for(client.flush_logs(),timeout=4)
                except Exception:
                    pass # pending outbox events persist for the next process
                await client.close()
            for t in pending: t.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
    finally:
        if mirror:
            mirror.detach()
        if mirror_task:
            mirror_task.cancel()
            await asyncio.gather(mirror_task,return_exceptions=True)
        if tenure_api: await tenure_api.close()
        if reporting_api: await reporting_api.close()
        await api.close()
        store.db.close()

def cli():
    parser=argparse.ArgumentParser(description="DemocracyCraft TSE liquidity-bounty bot")
    parser.add_argument("command",choices=["check","once","run","reconcile"])
    parser.add_argument("--live",action="store_true",help="Enable authenticated live mode (default is paper)")
    parser.add_argument("--autostart",action="store_true",help="Arm quoting immediately on run")
    parser.add_argument("--confirm",action="store_true",help="Confirm manual review for reconcile")
    parser.add_argument("--show-positions-schema",action="store_true",help="Show raw local futures position response during check")
    parser.add_argument("--config",default="config.json")
    parser.add_argument("--data-dir",default="data")
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Avoid httpx logging URLs/headers and Discord noisy logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    envfile(Path(".env"))
    try:
        cfg=load_config(Path(args.config))
        directory=Path(args.data_dir)
        directory.mkdir(parents=True,exist_ok=True)
        mode="live" if args.live else "paper"
        # One process per database. Linux/macOS (TRIGKEY runs Ubuntu).
        with (directory/f"{mode}.lock").open("a") as lockfile:
            fcntl.flock(lockfile,fcntl.LOCK_EX|fcntl.LOCK_NB)
            asyncio.run(main(args,cfg,directory/f"{mode}.sqlite3"))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        LOG.error("%s",e)
        raise SystemExit(1)

if __name__=="__main__":
    cli()
