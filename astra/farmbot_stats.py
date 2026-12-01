"""Verified-result accounting; independent of farming decisions and UI input."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import uuid
import json
import time
from farmbot_core import atomic_json, load_json

RESOURCES=('gold','elixir','dark_elixir')
FIELDS=tuple(f'{kind}_{r}' for kind in ('loot','bonus') for r in RESOURCES)+('wall_gold','wall_elixir','walls','results_read','results_missing','bonus_missing','runtime_seconds')+tuple('tracked_'+r for r in RESOURCES)+('combat_seconds','timed_results','timed_missing','recovery_events')+tuple('combat_'+r for r in RESOURCES)

def blank(): return {k:0 for k in FIELDS}
def db_path(path): return Path(path).with_suffix('.sqlite3')

def json_totals(path):
    data=load_json(path,blank())
    if not isinstance(data,dict): raise ValueError('Invalid statistics file')
    out={k:data.get(k,0) for k in FIELDS}
    if any(type(v) is not int or v<0 for v in out.values()):raise ValueError('Invalid statistics totals')
    return out

def read_totals(path):
    db=db_path(path)
    if not db.exists():return json_totals(path)
    with closing(sqlite3.connect(str(db),timeout=2)) as con:
        row=con.execute('SELECT data FROM totals WHERE id=1').fetchone()
        if not row:raise ValueError('Statistics database has no totals')
        data=json.loads(row[0]);return {k:data.get(k,0) for k in FIELDS}

def stats_path(root,serial): return Path(root)/'farmbot_profiles'/serial/'statistics.json'

def history(path,limit=1000):
    db=db_path(path)
    if not db.exists():return []
    with closing(sqlite3.connect(str(db),timeout=2)) as con:
        rows=con.execute('SELECT stamp, data FROM events ORDER BY stamp DESC LIMIT ?', (int(limit),)).fetchall()
    return [(stamp,json.loads(data)) for stamp,data in reversed(rows)]

class Ledger:
    def __init__(self,path):
        self.path=Path(path);self.session=uuid.uuid4().hex
    def clear_receipt(self):
        db=db_path(self.path)
        if not db.exists():return
        with closing(sqlite3.connect(str(db),timeout=5)) as con, con:
            con.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            con.execute("DELETE FROM meta WHERE key='last_result_receipt'")
    def apply(self,key,delta,receipt=None):
        if any(k not in FIELDS or type(v) is not int or v<0 for k,v in delta.items()):raise ValueError('Invalid statistics event')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(str(db_path(self.path)),timeout=5)) as con, con:
            con.execute('CREATE TABLE IF NOT EXISTS totals (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS events (key TEXT PRIMARY KEY, stamp REAL NOT NULL, data TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            con.execute('BEGIN IMMEDIATE')
            if receipt is not None:
                prev=con.execute("SELECT value FROM meta WHERE key='last_result_receipt'").fetchone()
                if prev and prev[0]==receipt:
                    return False
            if not con.execute('SELECT 1 FROM totals WHERE id=1').fetchone():
                con.execute('INSERT INTO totals VALUES (1,?)',(json.dumps(json_totals(self.path)),))
            event=self.session+':'+repr(key)
            if con.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',(event,time.time(),json.dumps(delta))).rowcount==0:return False
            data=json.loads(con.execute('SELECT data FROM totals WHERE id=1').fetchone()[0]);totals={k:data.get(k,0) for k in FIELDS}
            for k,v in delta.items():totals[k]+=v
            for r in RESOURCES:totals['tracked_'+r]+=delta.get('loot_'+r,0)+delta.get('bonus_'+r,0)
            con.execute('UPDATE totals SET data=? WHERE id=1',(json.dumps(totals),))
            if receipt is not None:
                con.execute("INSERT OR REPLACE INTO meta VALUES ('last_result_receipt',?)",(receipt,))
        return True

def result_delta(loot,bonus):
    if loot is None:return {'results_missing':1}
    out={f'loot_{r}':loot[i] for i,r in enumerate(RESOURCES)};out['results_read']=1
    if bonus is None:out['bonus_missing']=1
    else:out.update({f'bonus_{r}':bonus[i] for i,r in enumerate(RESOURCES)})
    return out

def combat_delta(loot,bonus,seconds):
    # Only include battles with a known start and end in this denominator.
    # Missing loot contributes time, not imaginary resources.
    if seconds is None:return {}
    out={'combat_seconds':max(1,int(seconds)), 'timed_results' if loot is not None else 'timed_missing':1}
    if loot is not None:
        for i,r in enumerate(RESOURCES):out['combat_'+r]=loot[i]+(bonus[i] if bonus is not None else 0)
    return out


def wall_delta(state,details):
    if state not in ('wall_upgraded','wall_batch_upgraded'):return {}
    resource=details['resource'];cost=details['cost'];count=1 if state=='wall_upgraded' else details['count']
    if resource not in ('gold','elixir') or type(cost) is not int or cost<=0 or type(count) is not int or count<=0:raise ValueError('Invalid wall event')
    return {'wall_'+resource:cost,'walls':count}

def read_result(image,button):
    """Read results relative to verified Return Home button. Fail closed for unknown layouts.
    Bonuses are independently optional; do not infer zero from unreadable text.
    """
    import cv2
    import pytesseract
    x=button.x-button.width/2;y=button.y-button.height/2;w=button.width;h=button.height
    def crop(a,b,c,d):
        x1,x2=int(x+a*w),int(x+b*w);y1,y2=int(y+c*h),int(y+d*h)
        if not (0<=x1<x2<=image.shape[1] and 0<=y1<y2<=image.shape[0]):raise ValueError('Unexpected results geometry')
        return image[y1:y2,x1:x2]
    def num(c,bonus=False,golden=False):
        from result_digits import read_number
        return read_number(c, bonus=bonus)
    def icon(c,kind):
        hsv=cv2.cvtColor(c,cv2.COLOR_BGR2HSV)
        limits={'gold':((15,100,130),(40,255,255)), 'elixir':((125,100,90),(175,255,255)), 'dark_elixir':((105,35,15),(179,255,135))}
        lo,hi=limits[kind];return (cv2.inRange(hsv,lo,hi)>0).mean()>.025
    # Icons establish the three resource rows independently of digit OCR.
    base=[]
    for kind,dy in zip(RESOURCES,(-3.74,-3.04,-2.34)):
        if not icon(crop(.68,.99,dy-.33,dy+.33),kind):raise ValueError('Result resource icon not verified: '+kind)
        value=num(crop(-.6,.67,dy-.28,dy+.28))
        if value>(10**7 if kind!='dark_elixir' else 10**6):raise ValueError('Implausible result amount')
        base.append(value)
    bonus=None
    try:
        title=pytesseract.image_to_string(crop(1.85,2.95,-4.02,-3.58),config='--psm 7',timeout=3).lower()
        if 'bonus' in title:
            values=[]
            for kind,dy in zip(RESOURCES,(-3.26,-2.72,-2.18)):
                if not icon(crop(2.68,2.96,dy-.28,dy+.28),kind):raise ValueError('Bonus icon not verified')
                values.append(num(crop(2.10,2.68,dy-.22,dy+.22),True))
            if all(v<=10**7 for v in values):bonus=tuple(values)
    except (ValueError,RuntimeError):pass
    return tuple(base),bonus
