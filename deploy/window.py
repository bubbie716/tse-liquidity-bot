"""Exit 1 in maintenance / close buffer, 2 if configured schedule is invalid."""
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import sys

def in_blocked_window(cfg, now=None):
    tz=ZoneInfo(cfg["maintenance_timezone"])
    now=now.astimezone(tz) if now else datetime.now(tz)
    def seconds(value):
        h,m=map(int,value.split(":")); return h*3600+m*60
    start=seconds(cfg["maintenance_start"])
    end=seconds(cfg["maintenance_end"])
    now_s=now.hour*3600+now.minute*60+now.second
    lead=cfg["maintenance_cancel_lead_seconds"]+120
    duration=(end-start)%86400
    return (now_s-start)%86400<duration or 0<(start-now_s)%86400<=lead

if __name__=="__main__":
    try:
        cfg=json.loads(Path(sys.argv[1]).read_text())
        sys.exit(1 if in_blocked_window(cfg) else 0)
    except Exception as e:
        print(f"Invalid maintenance schedule: {e}",file=sys.stderr)
        sys.exit(2)
