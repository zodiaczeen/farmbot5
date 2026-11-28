"""Non-destructive reporting periods over the existing lifetime ledger."""
from contextlib import ExitStack, closing
from pathlib import Path
import json
import sqlite3
import time
from farmbot_core import atomic_json, load_json
from farmbot_stats import FIELDS, blank, db_path, json_totals, stats_path

CURRENT = 'Current reset period'
LIFETIME = 'Since installation'
GUI_RUN = 'Current / last GUI run'


def difference(total, baseline):
    result = {k: total.get(k, 0) - baseline.get(k, 0) for k in FIELDS}
    if any(v < 0 for v in result.values()):
        raise ValueError('Lifetime database is older than the reset baseline; restore the matching statistics backup.')
    return result


class Sessions:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / 'farmbot_profiles' / 'reset_history.json'
        self.data = load_json(self.path, {'version': 1, 'start': None, 'baseline': {}, 'archives': []})
        if self.data.get('version') != 1 or not isinstance(self.data.get('archives'), list):
            raise ValueError('Invalid reset history; restore the original file rather than overwriting it.')

    def current(self, serial, totals):
        return difference(totals, self.data['baseline'].get(serial, {}))

    def labels(self):
        return [CURRENT, LIFETIME, GUI_RUN] + ['Reset '+str(a['number']) for a in reversed(self.data['archives'])]

    def archive(self, scope):
        return next((a for a in self.data['archives'] if scope == 'Reset '+str(a['number'])), None)

    def reset(self, serials, names):
        # Each worker only writes its own database. Acquire all write reservations
        # in stable order, so neither worker can commit while the cut is saved.
        with ExitStack() as stack:
            totals = {}
            connections = {}
            for s in sorted(set(serials)):
                path = stats_path(self.root, s)
                path.parent.mkdir(parents=True, exist_ok=True)
                con = stack.enter_context(closing(sqlite3.connect(str(db_path(path)), timeout=2)))
                connections[s] = con
                con.execute('CREATE TABLE IF NOT EXISTS totals (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
                con.execute('CREATE TABLE IF NOT EXISTS events (key TEXT PRIMARY KEY, stamp REAL NOT NULL, data TEXT NOT NULL)')
                con.execute('BEGIN IMMEDIATE')
                row = con.execute('SELECT data FROM totals WHERE id=1').fetchone()
                # Commit the legacy import separately, so a failed archive write
                # cannot leave an empty totals table or erase prior statistics.
                if not row:
                    con.execute('INSERT INTO totals VALUES (1,?)', (json.dumps(json_totals(path)),))
                con.commit()
            for s,con in connections.items():
                stack.enter_context(con)
                con.execute('BEGIN IMMEDIATE')
                raw = json.loads(con.execute('SELECT data FROM totals WHERE id=1').fetchone()[0])
                totals[s] = {k:raw.get(k,0) for k in FIELDS}
            cut = time.time()
            previous = self.data['archives']
            archived = {'number': previous[-1]['number']+1 if previous else 1,
                        'start':self.data['start'], 'end':cut,
                        'accounts':{s:self.current(s,t) for s,t in totals.items()},
                        'names':{s:names.get(s) or s for s in totals}}
            updated = {'version':1, 'start':cut, 'baseline':totals, 'archives':previous+[archived]}
            atomic_json(self.path, updated)
            self.data = updated
        return archived
