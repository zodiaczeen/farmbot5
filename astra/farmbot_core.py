"""FarmBot 3.0 profile and desktop process helpers. Python 3.8+."""
import copy
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HEROES = ('Barbarian King', 'Archer Queen', 'Grand Warden', 'Royal Champion', 'Minion Prince', 'Dragon Duke')
DEFAULT_POINT = [0.1161, 0.4833]
MODES = ('run', 'observe', 'calibrate', 'inspect-wall', 'test-wall')

def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, indent=2)
    temp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=str(path.parent),
                                       prefix=path.name + '.', suffix='.tmp', delete=False)
    try:
        with temp:
            temp.write(encoded)
            temp.flush()
            try:
                os.fsync(temp.fileno())
            except OSError:
                pass
        for attempt in range(4):
            try:
                os.replace(temp.name, str(path))
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.02)
    finally:
        Path(temp.name).unlink(missing_ok=True)

def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        if default is not None:
            return copy.deepcopy(default)
        raise

def default_profile(config, limits, serial):
    minimums = limits.get(serial, {})
    point = list(config.get('deployment_point', DEFAULT_POINT))
    return dict(minimum_gold=minimums.get('gold'), minimum_elixir=minimums.get('elixir'),
                minimum_loot=config.get('minimum_combined_loot', 1000000), battle_seconds=60,
                storage_interval=config.get('storage_check_interval', 5), max_searches=config.get('max_searches',30),
                cycles=0, wall_count=3, mode='run', recovery=True, wall_enabled=True, standby_full=False,
                early_end_battle=False, minimum_dark_elixir=None, auto_collect=False,
                quiet_start='', quiet_end='', break_every_minutes=0, break_duration_minutes=15,
                humanize_input=True, background_on_break=True, daily_max_minutes=0,
                troop_points=[point], hero_point=point[:], siege_point=point[:],
                improved_heroes=True, hero_confidence=.89, hero_abilities=True,
                hero_order=list(HEROES), hero_deploy_delay=0.65,
                hero_refs=[], spells=[])

def checked_int(value, low, high, label, nullable=False):
    if nullable and (value is None or value == ''):
        return None
    if isinstance(value, bool) or not re.fullmatch(r'[0-9]+', str(value).strip()):
        raise ValueError(label + ': enter a whole number')
    n = int(value)
    if not low <= n <= high:
        raise ValueError('{}: must be {}–{}'.format(label,low,high))
    return n

def point(value):
    if not isinstance(value,(list,tuple)) or len(value)!=2 or any(type(v) not in (int,float) for v in value):
        raise ValueError('Invalid deployment point')
    if not (0.025 <= value[0] <= .975 and .05 <= value[1] <= .78):
        raise ValueError('Deployment point must be on the battlefield, not the toolbar')
    return [float(v) for v in value]

def asset_name(value):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.png',value):
        raise ValueError('Invalid reference PNG filename')
    return value

def validate_profile(p):
    p=copy.deepcopy(p)
    for key,lo,hi,nullable in [('minimum_gold',1,10**9,True),('minimum_elixir',1,10**9,True),
            ('minimum_loot',0,10**9,False),('battle_seconds',10,180,False),('storage_interval',1,10,False),
            ('max_searches',1,100,False),('cycles',0,1000000,False),('wall_count',0,100,False)]:
        p[key]=checked_int(p[key],lo,hi,key,nullable)
    if p['mode'] not in MODES: raise ValueError('Unknown mode')
    p.setdefault('standby_full', False)
    p.setdefault('early_end_battle', False)
    p.setdefault('auto_collect', False)
    p.setdefault('minimum_dark_elixir', None)
    p.setdefault('quiet_start', '')
    p.setdefault('quiet_end', '')
    p.setdefault('break_every_minutes', 0)
    p.setdefault('break_duration_minutes', 15)
    p.setdefault('humanize_input', True)
    p.setdefault('background_on_break', True)
    p.setdefault('daily_max_minutes', 0)
    for key in ('recovery','wall_enabled','improved_heroes','hero_abilities','standby_full','early_end_battle','auto_collect','humanize_input','background_on_break'):
        if type(p[key]) is not bool: raise ValueError('Invalid option: '+key)
    p['minimum_dark_elixir'] = checked_int(p['minimum_dark_elixir'], 1, 10**6, 'minimum_dark_elixir', nullable=True)
    p['break_every_minutes'] = checked_int(p['break_every_minutes'], 0, 720, 'break_every_minutes')
    p['break_duration_minutes'] = checked_int(p['break_duration_minutes'], 1, 180, 'break_duration_minutes')
    p['daily_max_minutes'] = checked_int(p['daily_max_minutes'], 0, 1440, 'daily_max_minutes')
    for qk in ('quiet_start', 'quiet_end'):
        qv = str(p.get(qk, '') or '').strip()
        if qv and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', qv):
            raise ValueError(qk + ': use 24-hour HH:MM format (e.g. 22:00) or leave blank')
        p[qk] = qv
    if not .85 <= float(p['hero_confidence']) <= .98: raise ValueError('Hero confidence must be 0.85–0.98')
    p['hero_confidence']=float(p['hero_confidence'])
    # User-configurable hero deployment order & inter-hero delay (0.05s fast burst -> 5.0s slow stagger)
    raw_order = p.get('hero_order')
    if not isinstance(raw_order, list) or not raw_order:
        clean_order = list(HEROES)
    else:
        clean_order = []
        for h in raw_order:
            hs = str(h).strip()
            if hs in HEROES and hs not in clean_order:
                clean_order.append(hs)
        for h in HEROES:
            if h not in clean_order:
                clean_order.append(h)
    p['hero_order'] = clean_order
    hdelay = float(p.get('hero_deploy_delay', 0.65))
    if not 0.05 <= hdelay <= 5.0:
        raise ValueError('Hero deploy delay must be 0.05–5.0 seconds')
    p['hero_deploy_delay'] = round(hdelay, 2)
    if not 1<=len(p['troop_points'])<=12: raise ValueError('Choose 1–12 troop points')
    p['troop_points']=[point(x) for x in p['troop_points']]
    for key in ('hero_point','siege_point'): p[key]=point(p[key])
    if len(p['hero_refs'])>40 or len(p['spells'])>16: raise ValueError('Too many references')
    for ref in p['hero_refs']:
        if ref['hero'] not in HEROES: raise ValueError('Unknown hero')
        asset_name(ref['file'])
    for spell in p['spells']:
        asset_name(spell['file']); spell['target']=point(spell['target'])
        spell['casts']=checked_int(spell['casts'],1,20,'Spell casts')
        spell['delay']=float(spell['delay'])
        if not 0<=spell['delay']<=20: raise ValueError('Spell delay must be 0–20 seconds')
        if not isinstance(spell['name'],str) or not spell['name'].strip(): raise ValueError('Spell name required')
    return p

def apply_profile(config, serial, profile):
    p=validate_profile(profile); config=copy.deepcopy(config)
    config.update(minimum_combined_loot=p['minimum_loot'], battle_seconds=p['battle_seconds'],
        max_searches=p['max_searches'], storage_check_interval=p['storage_interval'],
        wall_test_count=p['wall_count'], deployment_point=p['troop_points'][0], farmbot_profile=p)
    config.setdefault('wall_minimums',{})[serial]={'gold':p['minimum_gold'],'elixir':p['minimum_elixir']}
    return config

def worker_args(python, root, serial, profile_path, controls):
    if not re.fullmatch(r'emulator-\d+', serial): raise ValueError('Invalid emulator serial')
    return [str(python), '-u', str(Path(root)/'farmbot_worker.py'), '--serial', serial,
            '--profile', str(profile_path), '--controls', str(controls)]

def root_for_gui():
    return Path(sys.executable if getattr(sys,'frozen',False) else __file__).resolve().parent
