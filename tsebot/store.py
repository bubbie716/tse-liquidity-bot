"""SQLite durable state and write-ahead mutation journal."""
import json
import sqlite3
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")

def day():
    return datetime.now(ET).date().isoformat()

class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS managed (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS operations (token TEXT PRIMARY KEY, action TEXT, symbol TEXT, detail TEXT, state TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS unseen (id TEXT PRIMARY KEY, ts REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS bond_seed (symbol TEXT PRIMARY KEY, attempted REAL NOT NULL, oid TEXT);
        CREATE TABLE IF NOT EXISTS log_outbox (id TEXT PRIMARY KEY, message TEXT NOT NULL, sent INTEGER DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS log_watches (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL, filled INTEGER DEFAULT 0, total TEXT DEFAULT '0', done INTEGER DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS log_positions (symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS strategy_actions (
            day TEXT, action TEXT, symbol TEXT, side TEXT, attempts INTEGER, last_at REAL,
            PRIMARY KEY(day,action,symbol,side));
        CREATE TABLE IF NOT EXISTS lock_ioc (
            symbol TEXT PRIMARY KEY, oid TEXT NOT NULL, baseline INTEGER NOT NULL, attempted REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS tenure (day TEXT, symbol TEXT, side TEXT, seconds REAL, PRIMARY KEY(day,symbol,side));
        """)
    def get(self, key, default=None):
        r=self.db.execute("SELECT v FROM kv WHERE k=?",(key,)).fetchone()
        return json.loads(r[0]) if r else default
    def set(self,key,v):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",(key,json.dumps(v)))
    def managed(self):
        return {r[0]: (r[1],r[2]) for r in self.db.execute("SELECT * FROM managed")}
    def begin(self, action, symbol, detail):
        token=str(uuid.uuid4())
        with self.db:
            self.db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?)",(token,action,symbol,json.dumps(detail),"pending",time.time()))
        return token
    def accepted(self, token, oid=None, symbol=None, side=None, seed=False, lock_baseline=None, seed_intent=None, exit_ioc=None):
        with self.db:
            if oid:
                self.db.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)",(oid,symbol,side))
                self.db.execute("INSERT OR REPLACE INTO unseen VALUES(?,?)",(oid,time.time()))
                self.db.execute("INSERT OR IGNORE INTO log_watches(id,symbol,side,created) VALUES(?,?,?,?)",(oid,symbol,side,time.time()))
            if seed and oid:
                self.db.execute("INSERT OR REPLACE INTO bond_seed VALUES(?,?,?)",(symbol,time.time(),oid))
                if seed_intent is not None:
                    self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",(f"bond_seed_intent:{symbol}",json.dumps({**seed_intent,"oid":oid})))
            if lock_baseline is not None and oid:
                self.db.execute("INSERT OR REPLACE INTO lock_ioc VALUES(?,?,?,?)",(symbol,oid,lock_baseline,time.time()))
            if exit_ioc is not None and oid:
                self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",
                                ("futures_exit_ioc",json.dumps({**exit_ioc,"oid":oid})))
            self.db.execute("UPDATE operations SET state='accepted' WHERE token=?",(token,))
    def rejected(self, token):
        with self.db:
            self.db.execute("UPDATE operations SET state='rejected' WHERE token=?",(token,))
    def unseen(self):
        return dict(self.db.execute("SELECT id,ts FROM unseen"))
    def seen(self, oid):
        with self.db:
            self.db.execute("DELETE FROM unseen WHERE id=?",(oid,))
    def uncertain(self):
        return list(self.db.execute("SELECT token,action,symbol,detail FROM operations WHERE state='pending'"))
    def acknowledge(self, symbol=None):
        with self.db:
            if symbol is None:
                self.db.execute("UPDATE operations SET state='manually_reviewed' WHERE state='pending'")
            else:
                self.db.execute("UPDATE operations SET state='manually_reviewed' WHERE state='pending' AND symbol=?",(symbol,))
    def add_tenure(self, date, symbol, side, seconds):
        with self.db:
            self.db.execute("INSERT INTO tenure VALUES (?,?,?,?) ON CONFLICT(day,symbol,side) DO UPDATE SET seconds=seconds+excluded.seconds",
                            (date,symbol,side,seconds))
    def today(self):
        return list(self.db.execute("SELECT symbol,side,seconds FROM tenure WHERE day=? ORDER BY symbol,side",(day(),)))


    def event(self, message, event_id=None):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO log_outbox(id,message,created) VALUES(?,?,?)",
                            (event_id or str(uuid.uuid4()),message,time.time()))

    def pending_events(self, limit=12):
        return list(self.db.execute("SELECT id,message FROM log_outbox WHERE sent=0 ORDER BY created,rowid LIMIT ?",(limit,)))

    def mark_sent(self, ids):
        with self.db:
            self.db.executemany("UPDATE log_outbox SET sent=1 WHERE id=?",[(i,) for i in ids])

    def log_watches(self):
        return list(self.db.execute("SELECT id,symbol,side,filled,total FROM log_watches WHERE done=0 ORDER BY created"))

    def sync_log_positions(self, positions):
        # When no unreconciled bot order exists for a symbol, exchange inventory is a safe baseline.
        with self.db:
            for symbol,qty in positions.items():
                if not self.db.execute("SELECT 1 FROM log_watches WHERE symbol=? AND done=0 LIMIT 1",(symbol,)).fetchone():
                    self.db.execute("INSERT OR REPLACE INTO log_positions VALUES(?,?)",(symbol,qty))
                else:
                    self.db.execute("INSERT OR IGNORE INTO log_positions VALUES(?,?)",(symbol,qty))

    def log_fill(self, oid, filled, total, terminal, format_message):
        # Update cumulative fill, position and outbox in ONE transaction.
        with self.db:
            r=self.db.execute("SELECT symbol,side,filled,total,done FROM log_watches WHERE id=?",(oid,)).fetchone()
            if not r or r[4]: return
            symbol,side,old_filled,old_total,_=r
            if filled<old_filled: return
            if filled>old_filled:
                from decimal import Decimal
                qty=filled-old_filled
                price=(Decimal(total)-Decimal(old_total))/qty
                if price<=0: 
                    raise ValueError("invalid incremental fill price")
                pos=self.db.execute("SELECT quantity FROM log_positions WHERE symbol=?",(symbol,)).fetchone()
                before=pos[0] if pos else None
                after=before+(qty if side=="buy" else -qty) if before is not None else None
                if after is not None:
                    self.db.execute("INSERT OR REPLACE INTO log_positions VALUES(?,?)",(symbol,after))
                msg=format_message(symbol,side,qty,price,before,after)
                self.db.execute("INSERT OR IGNORE INTO log_outbox(id,message,created) VALUES(?,?,?)",
                                (f"fill:{oid}:{filled}",msg,time.time()))
            self.db.execute("UPDATE log_watches SET filled=?,total=?,done=? WHERE id=?",(filled,total,int(terminal),oid))


    def seed_state(self, symbol):
        r=self.db.execute("SELECT attempted,oid FROM bond_seed WHERE symbol=?",(symbol,)).fetchone()
        return r if r else (0,None)

    def seed_attempt(self, symbol):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO bond_seed VALUES(?,?,NULL)",(symbol,time.time()))

    def finish_seed(self, symbol, guard_state=None):
        with self.db:
            self.db.execute("UPDATE bond_seed SET oid=NULL WHERE symbol=?",(symbol,))
            self.db.execute("DELETE FROM kv WHERE k=?",(f"bond_seed_intent:{symbol}",))
            if guard_state is not None:
                self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",(f"bond_seed_guard:{symbol}",json.dumps(guard_state)))

    def is_seed_order(self, oid):
        return bool(self.db.execute("SELECT 1 FROM bond_seed WHERE oid=?",(oid,)).fetchone())

    def seed_orders(self):
        return dict(self.db.execute("SELECT oid,symbol FROM bond_seed WHERE oid IS NOT NULL"))

    def events_batch(self, messages):
        now=time.time()
        with self.db:
            self.db.executemany("INSERT INTO log_outbox(id,message,created) VALUES(?,?,?)",
                                [(str(uuid.uuid4()),message,now) for message in messages])

    def action_count(self, action, symbol, side, et_day=None):
        row=self.db.execute("SELECT attempts,last_at FROM strategy_actions WHERE day=? AND action=? AND symbol=? AND side=?",
                            (et_day or day(),action,symbol,side)).fetchone()
        return row or (0,0)

    def claim_action(self, action, symbol, side, limit, cooldown, et_day=None, now=None):
        # Reserve before submitting; ambiguous or failed attempts still count.
        et_day=et_day or day()
        now=time.time() if now is None else now
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO strategy_actions VALUES(?,?,?,?,0,0)",(et_day,action,symbol,side))
            r=self.db.execute("UPDATE strategy_actions SET attempts=attempts+1,last_at=? WHERE day=? AND action=? AND symbol=? AND side=? AND attempts<? AND last_at<=?",
                              (now,et_day,action,symbol,side,limit,now-cooldown))
            return r.rowcount==1

    def lock_ioc(self,symbol):
        return self.db.execute("SELECT oid,baseline,attempted FROM lock_ioc WHERE symbol=?",(symbol,)).fetchone()

    def finish_lock(self,symbol):
        with self.db:
            self.db.execute("DELETE FROM lock_ioc WHERE symbol=?",(symbol,))

    def is_lock_order(self,oid):
        return bool(self.db.execute("SELECT 1 FROM lock_ioc WHERE oid=?",(oid,)).fetchone())

