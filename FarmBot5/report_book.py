"""FarmBot session review. Vector PDF and accessible text use identical measurements."""
import math
import subprocess
import textwrap
import zlib
from pathlib import Path

NAVY, PURPLE, TEAL, INK, GRAY, LIGHT = '16203D','6444CA','008479','202C4A','50617B','F1F4FB'
AMBER, CORAL, MINT = 'C97A10','C93B4B','0E8A6D'
DASH = '—'

_BUILTIN_CHANGELOG = [
    ('8.0.0-alpha9', 'Removed biometric lock; added native Android PDF download/viewer; 1-click ~30-page Master Engineering PDF Book (best vs last update, engine charts, every-minute breakdown, changelog, failed-run audit).'),
    ('8.0.0-alpha8', 'Fixed "Cannot reach PC" via 1ms UDP 8766 LAN auto-discovery on startup/Retry & faster Quick Tunnel auto-recovery (30s missing-URL respawn).'),
    ('8.0.0-alpha7', 'Added DSCP Expedited Forwarding (IP_TOS=0xB8) in C++ NVENC/Python/Android UDP, WAN cellular anti-bufferbloat guard (<=2400 kbps), and route_mode enforcement.'),
    ('8.0.0-alpha6', 'Added Network & Routing selector (Auto/LAN/WAN/Azure/Cloudflare), continuous 45s latency monitor, lowest-RTT WAN racing, exact transport tags, and Azure Hyderabad TURN relay.'),
    ('8.0.0-alpha5', 'Added vector PDF session book, VM RAM/launch safety checks, monitor scroll-lock fix, Settings Hub, and Android HUD upgrades.'),
    ('8.0.0-alpha4', 'Midnight Violet v8 desktop & mobile redesign (5-tab navigation, Game Library, Gaming/Desktop overlay split, confirmation dialogs).'),
    ('7.0.0-alpha3', 'Asynchronous NVENC pipeline, direct VM UDP P2P, gaming-aware VM CPU governor, receiver-driven ABR, adaptive FEC & seamless transport switching.'),
]


def recent_changelog(limit=12):
    rows = []
    try:
        repo = Path(__file__).resolve().parent.parent
        out = subprocess.check_output(
            ['git', 'log', f'-n{limit}', '--pretty=format:%h|%cs|%s'],
            cwd=str(repo), stderr=subprocess.DEVNULL, timeout=2.5, text=True, encoding='utf-8', errors='replace',
        )
        for line in out.splitlines():
            parts = line.split('|', 2)
            if len(parts) == 3:
                rows.append((parts[0] + ' · ' + parts[1], parts[2]))
    except Exception:
        pass
    if not rows:
        return list(_BUILTIN_CHANGELOG)
    # Prepend latest release milestones so human-readable version notes appear first alongside live git commits
    return list(_BUILTIN_CHANGELOG[:5]) + rows[:max(4, limit - 5)]


def number(v):
    return type(v) in (float, int) and math.isfinite(v) and v >= 0


def fmt(v):
    if number(v):
        return ('%.2f' % v).rstrip('0').rstrip('.')
    return str(v) if v is not None and v != '' and not isinstance(v, float) else DASH


def summary(r):
    a, h, i = (r.get(k) or {} for k in ('actual','host_metrics','intended'))
    src, target = r.get('source','unknown'), i.get('target','unknown')
    ts = str(r.get('timestamp') or '')[:19]
    dur = r.get('duration_sec')
    sid = r.get('run_id') or r.get('session_id') or ts
    verdicts = r.get('verdicts') or []
    summary_line = str(verdicts[0]) if verdicts else str(r.get('outcome') or 'Recorded')
    backend = a.get('backend') or h.get('backend') or h.get('encoder') or i.get('backend')
    codec = a.get('codec') or h.get('codec') or i.get('codec')
    return dict(raw=r, stamp=ts, time=r.get('saved_at') or 0, src=src, target=target,
                uid=str((sid,src,target,r.get('attempt_id'))),
                build=str(r.get('build') or 'unknown'),
                game=r.get('game_name') or i.get('game_name'), seconds=dur,
                fps=a.get('fps_avg',h.get('enc_fps_avg')), fresh=h.get('fresh_cap_fps_avg'),
                repeat=h.get('repeat_fps_avg'), rtt=a.get('input_ack_avg_ms') or None,
                peak=a.get('input_ack_max_ms') or None, jitter=a.get('jitter_avg_ms'),
                gaps=a.get('freezes'), send=h.get('ws_send_ms_max_session'),
                transport=a.get('transport') or r.get('transport') or 'unknown',
                link=a.get('link') or 'unknown',
                backend=backend or 'unknown', codec=codec or 'unknown',
                frames=a.get('frames') or 0,
                route_mode=a.get('route_mode') or i.get('route_mode') or '',
                route_candidates=a.get('route_candidates') or r.get('route_candidates') or [],
                anomalies=r.get('grouped_anomalies') or r.get('anomalies') or [],
                verdicts=verdicts, summary_line=summary_line,
                outcome=str(r.get('outcome') or ''))


def color(c):
    return ' '.join('%.3f' % (int(c[j:j+2],16)/255) for j in (0,2,4))


def pdf_bytes(pages):
    objs = ['<< /Type /Catalog /Pages 2 0 R >>',
            '<< /Type /Pages /Count %d /Kids [%s] >>' % (len(pages), ' '.join('%d 0 R' % (5+2*n) for n in range(len(pages))))]
    for font in ('Helvetica','Helvetica-Bold'):
        objs.append('<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>' % font)
    for page in pages:
        objs.append('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents %d 0 R >>' % (len(objs)+2))
        data = zlib.compress('\n'.join(page).encode('cp1252','replace'))
        objs.append(b'<< /Filter /FlateDecode /Length %d >>\nstream\n' % len(data)+data+b'\nendstream')
    buf = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
    offsets = []
    for n,obj in enumerate(objs,1):
        offsets.append(len(buf))
        buf.extend(b'%d 0 obj\n' % n + (obj.encode() if isinstance(obj,str) else obj) + b'\nendobj\n')
    start = len(buf)
    buf.extend(b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs)+1))
    for off in offsets:
        buf.extend(b'%010d 00000 n \n' % off)
    buf.extend(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objs)+1,start))
    return bytes(buf)


class Book:
    def __init__(self, record, history, clean=str):
        self.pages, self.lines, self.clean = [], [], clean
        s = summary(record)
        seen, prior = {s['uid']}, []
        for item in sorted(history,key=lambda x:x['stamp'],reverse=True):
            if not item['stamp'] or item['stamp'] >= s['stamp'] or item['uid'] in seen:
                continue
            if not all(number(item[k]) for k in ('seconds','fps')) or item['seconds'] < 20 or item['fps'] <= 0:
                continue
            seen.add(item['uid'])
            prior.append(item)
        self.review(s,prior)

    def pdf(self):
        return pdf_bytes(self.pages)

    def text(self):
        return '\n'.join(self.lines)

    def rect(self,x,y,w,h,c):
        self.p.append('%s rg %.2f %.2f %.2f %.2f re f' % (color(c),x,842-y-h,w,h))

    def label(self,x,y,value,size=11,c=INK,bold=False,width=510):
        v = ' '.join(fmt(value).split())
        def length(t):
            return sum(.31 if ch in 'ijl. :,|!\'()' else .92 if ch in 'WwMm@%' else .73 if ch.isupper() else .59 for ch in t)
        if length(v)*size > width:
            size = max(8,min(size,width/max(1,length(v))))
            if length(v)*size > width:
                v = v[:int(width/size/.72)-2]+'...'
        v = v.replace('\\','\\\\').replace('(','\\(').replace(')','\\)')
        self.p.append('BT /F%d %.2f Tf %s rg %.2f %.2f Td (%s) Tj ET' % (2 if bold else 1,size,color(c),x,842-y,v))

    def page(self,section,title,s):
        self.p = []
        self.pages.append(self.p)
        self.rect(0,0,595,101,NAVY)
        self.rect(0,0,8,101,PURPLE)
        self.label(36,32,'FARMBOT    /    '+section.upper(),10,'BCB1FF',True)
        self.label(36,74,title,26,'FFFFFF',True)
        info = '    /    '.join(self.clean(fmt(s[k])) for k in ('stamp','src','target','transport','link'))
        self.label(36,125,info,10,GRAY,True)
        self.label(36,813,'SESSION REVIEW     /     '+section.upper(),9,GRAY,True)
        self.label(512,813,'%02d' % len(self.pages),11,PURPLE,True)
        self.rect(36,790,523,1,'DDE2EF')
        self.lines.extend(['','%02d   %s / %s' % (len(self.pages),section,title),info,''])

    def note(self,y,title,body):
        body = self.clean(str(body))
        self.lines.extend([title,body,''])
        self.label(36,y,title,14,PURPLE,True)
        for i,line in enumerate(textwrap.wrap(body,85)[:5]):
            self.label(36,y+23+i*16,line,11,INK)

    def cards(self,values):
        for n,(key,val) in enumerate(values):
            x = 36+177*n
            self.rect(x,151,168,74,LIGHT)
            self.rect(x,151,168,3,TEAL if n==1 else PURPLE)
            self.label(x+12,176,key,10,GRAY,True,143)
            self.label(x+12,207,val,20,INK,True,143)
            self.lines.append(key+'    '+fmt(val))

    def table(self,y,heads,rows,widths,step=29):
        for j,row in enumerate([heads]+rows):
            self.lines.append('   |   '.join(map(fmt,row)))
            self.rect(36,y,523,step-1,NAVY if j==0 else LIGHT if j%2 else 'FAFBFE')
            x = 36
            for k,(v,w) in enumerate(zip(row,widths)):
                self.label(x+7,y+step*.64,v,10,'FFFFFF' if j==0 else INK,k==0 or j==0,w-13)
                x += w
            y += step

    def barchart(self,y,title,rows,unit,max_val=None,bar_color=PURPLE):
        """Render a crisp vector horizontal bar chart. rows = [(label, value, sublabel, optional_color)]."""
        self.label(36,y,title,13,PURPLE,True)
        self.lines.append(title)
        if not rows:
            self.label(36,y+22,'No measurements recorded for this chart yet.',10,GRAY)
            return y + 40
        peak = max_val or max((r[1] for r in rows if number(r[1])), default=1) or 1
        cy = y + 18
        for idx, item in enumerate(rows[:8]):
            lbl, val = item[0], item[1]
            sub = item[2] if len(item) > 2 else ''
            col = item[3] if len(item) > 3 and item[3] else (TEAL if idx == 0 else bar_color)
            self.rect(36, cy, 523, 25, LIGHT if idx % 2 == 0 else 'FAFBFE')
            self.label(42, cy + 16, self.clean(str(lbl)), 9.5, INK, True, 138)
            bar_w = max(4.0, 255.0 * (float(val) / peak)) if number(val) else 0.0
            self.rect(186, cy + 6, 255, 13, 'E2E7F4')
            if bar_w > 0:
                self.rect(186, cy + 6, min(255.0, bar_w), 13, col)
            txt = (fmt(val) + ' ' + unit + (' · ' + sub if sub else '')).strip()
            self.label(448, cy + 16, self.clean(txt), 9, INK, True, 108)
            self.lines.append(f'  {lbl}: {txt}')
            cy += 27
        return cy + 8

    def per_minute_pages(self,s,section='Per-minute breakdown'):
        r = s['raw']
        ctl = [w for w in (r.get('client_timeline') or []) if isinstance(w, dict) and number(w.get('t'))]
        htl = [w for w in (r.get('host_timeline') or []) if isinstance(w, dict) and number(w.get('t'))]
        if not ctl and not htl:
            return
        max_t = max([w['t'] for w in ctl] + [w['t'] for w in htl] + [0])
        total_mins = max(1, int(max_t // 60) + 1)
        rows = []
        for m in range(total_mins):
            lo, hi = m * 60.0, (m + 1) * 60.0
            cw = [w for w in ctl if lo <= w['t'] < hi]
            hw = [w for w in htl if lo <= w['t'] < hi]
            if not cw and not hw:
                continue
            fps_vals = [w['fps'] for w in cw if number(w.get('fps'))]
            if not fps_vals:
                fps_vals = [w['enc'] for w in hw if number(w.get('enc'))]
            fresh_vals = [w['fresh'] for w in hw if number(w.get('fresh'))]
            frz_sum = sum(int(w.get('frz') or 0) for w in cw)
            dec_pk = max([w['dec_max_ms'] for w in cw if number(w.get('dec_max_ms'))], default=None)
            pkt_pk = max([w['pkt_max_ms'] for w in cw if number(w.get('pkt_max_ms'))], default=None)
            kbps_vals = [w['kbps'] for w in hw if number(w.get('kbps'))]
            cpu_vals = [w['cpu'] for w in hw if number(w.get('cpu'))]
            ram_vals = [w['ram_mb'] for w in hw if number(w.get('ram_mb'))]
            rows.append([
                f'{m}-{m+1}m',
                (sum(fps_vals)/len(fps_vals)) if fps_vals else None,
                (sum(fresh_vals)/len(fresh_vals)) if fresh_vals else None,
                min(fps_vals) if fps_vals else None,
                frz_sum if cw else None,
                dec_pk,
                pkt_pk,
                (sum(kbps_vals)/len(kbps_vals)) if kbps_vals else None,
                (sum(cpu_vals)/len(cpu_vals)) if cpu_vals else None,
                min(ram_vals) if ram_vals else None,
            ])
        if not rows:
            return
        per_page = 16
        for start in range(0, len(rows), per_page):
            chunk = rows[start:start+per_page]
            pg_idx = start // per_page + 1
            pg_cnt = (len(rows) + per_page - 1) // per_page
            ttl = 'Every-minute telemetry' + (f' ({pg_idx}/{pg_cnt})' if pg_cnt > 1 else '')
            self.page(section, ttl, s)
            self.table(154,
                       ['Min', 'FPS', 'Fresh', 'MinFPS', 'Frz', 'DecPk', 'PktPk', 'kbps', 'CPU%', 'FreeMB'],
                       chunk, [44, 48, 48, 50, 36, 56, 56, 58, 52, 75], 28)
            self.note(632, 'Minute-by-minute bug spotting',
                      'Each row summarizes 60 seconds of gameplay. Look for minutes where MinFPS dips, Frz spikes, DecPk/PktPk exceed 50 ms, or FreeMB drops below 2500 MB — those pinpoint the exact minute a bug or throttle happened.')

    def anomalies_page(self,s,section='Bug finder'):
        r = s['raw']
        verdicts = [self.clean(str(v)) for v in (r.get('verdicts') or []) if str(v).strip()]
        grouped = r.get('grouped_anomalies') or []
        raw_anoms = r.get('anomalies') or []
        cands = s.get('route_candidates') or []
        if not verdicts and not grouped and not raw_anoms and not cands:
            return
        self.page(section, 'Verdicts, route probes & anomalies', s)
        v_rows = [[f'V{idx+1}', v] for idx, v in enumerate(verdicts[:5])] or [['V1', 'No automated warnings triggered.']]
        self.table(150, ['Code', 'Automated verdict / root-cause signal'], v_rows, [56, 467], 27)
        y = 150 + (len(v_rows) + 1) * 27 + 16
        if cands and y < 560:
            c_rows = []
            for c in cands[:5]:
                if isinstance(c, dict):
                    c_rows.append([c.get('label') or c.get('transport') or 'route', c.get('rtt_ms'), c.get('status') or ('selected' if c.get('selected') else 'tested')])
                else:
                    c_rows.append([str(c), None, 'recorded'])
            self.table(y, ['Route candidate', 'Probe RTT / ms', 'Status'], c_rows, [215, 130, 178], 26)
            y += (len(c_rows) + 1) * 26 + 16
        a_rows = []
        for g in grouped[:10]:
            if isinstance(g, dict):
                a_rows.append([f"x{g.get('count',1)}", self.clean(str(g.get('pattern') or g.get('sample') or g))])
            else:
                a_rows.append(['1', self.clean(str(g))])
        if not a_rows:
            for item in raw_anoms[:10]:
                a_rows.append(['event', self.clean(str(item))])
        if a_rows and y < 680:
            max_rows = max(2, int((735 - y) // 25) - 1)
            self.table(y, ['Count', 'Anomaly / hitch / bookmark log'], a_rows[:max_rows], [66, 457], 25)
        elif y < 680:
            self.note(y, 'Clean anomaly log', 'Zero anomalies, stalls, or crash bookmarks were recorded during this session.')

    def build_engine_pages(self,qualifying,s,section='Release & Engine Intelligence'):
        # 1. Best Update vs Last Update
        by_build = {}
        for x in qualifying:
            b = x.get('build') or 'unknown'
            by_build.setdefault(b, []).append(x)
        build_stats = []
        for b, arr in by_build.items():
            fps_v = [x['fps'] for x in arr if number(x.get('fps'))]
            rtt_v = [x['rtt'] for x in arr if number(x.get('rtt'))]
            frz_v = [x['gaps'] for x in arr if number(x.get('gaps'))]
            tr_cnt = {}
            for x in arr:
                t = str(x.get('transport') or 'unknown')
                tr_cnt[t] = tr_cnt.get(t, 0) + 1
            top_tr = max(tr_cnt.items(), key=lambda kv: kv[1])[0] if tr_cnt else DASH
            latest_ts = max((x['stamp'] for x in arr), default='')
            build_stats.append(dict(
                build=b, runs=len(arr), latest=latest_ts,
                fps=(sum(fps_v)/len(fps_v)) if fps_v else None,
                peak_fps=max(fps_v) if fps_v else None,
                rtt=(sum(rtt_v)/len(rtt_v)) if rtt_v else None,
                frz=(sum(frz_v)/len(frz_v)) if frz_v else None,
                transport=top_tr,
            ))
        best_build = max([b for b in build_stats if number(b['fps'])], key=lambda b: (b['fps'], -(b['rtt'] or 999)), default=None)
        last_build = max(build_stats, key=lambda b: b['latest'], default=None)

        self.page(section, 'Best update vs Last update', s)
        self.cards([
            ('Best update (FPS)', (best_build['build'] if best_build else DASH)),
            ('Latest update', (last_build['build'] if last_build else DASH)),
            ('Tracked builds', len(build_stats)),
        ])
        ranked_builds = sorted(build_stats, key=lambda b: (b['fps'] or 0), reverse=True)
        bar_rows = [(b['build'], b['fps'] or 0, f"{b['runs']} runs", TEAL if best_build and b['build']==best_build['build'] else PURPLE) for b in ranked_builds[:6]]
        y_after = self.barchart(244, 'Average FPS by FarmBot update', bar_rows, 'FPS', max_val=65.0)
        tbl_rows = [[b['build'], b['runs'], b['fps'], b['peak_fps'], b['rtt'], b['frz'], b['transport']] for b in ranked_builds[:8]]
        if tbl_rows:
            self.table(max(y_after + 6, 438), ['Build / Update', 'Runs', 'Avg FPS', 'Best FPS', 'Avg RTT', 'Avg Frz', 'Main Path'],
                       tbl_rows, [118, 42, 62, 64, 64, 58, 115], 27)
        self.note(706, 'Regression detection',
                  'Compare the Latest Update row directly against the Best Update row. If Avg FPS drops or Avg RTT rises on the same transport, inspect the changelog page next.')

        # 2. Engine & Transport Comparison
        by_tr = {}
        by_eng = {}
        for x in qualifying:
            t = str(x.get('transport') or 'unknown')
            by_tr.setdefault(t, []).append(x)
            e = f"{x.get('backend') or 'unknown'} / {x.get('codec') or 'unknown'}"
            by_eng.setdefault(e, []).append(x)

        tr_stats = []
        for t, arr in by_tr.items():
            fps_v = [x['fps'] for x in arr if number(x.get('fps'))]
            rtt_v = [x['rtt'] for x in arr if number(x.get('rtt'))]
            jit_v = [x['jitter'] for x in arr if number(x.get('jitter'))]
            tr_stats.append(dict(
                name=t, runs=len(arr),
                fps=(sum(fps_v)/len(fps_v)) if fps_v else None,
                rtt=(sum(rtt_v)/len(rtt_v)) if rtt_v else None,
                jitter=(sum(jit_v)/len(jit_v)) if jit_v else None,
            ))
        tr_stats.sort(key=lambda d: (d['fps'] or 0), reverse=True)

        eng_stats = []
        for e, arr in by_eng.items():
            fps_v = [x['fps'] for x in arr if number(x.get('fps'))]
            fresh_v = [x['fresh'] for x in arr if number(x.get('fresh'))]
            eng_stats.append(dict(
                name=e, runs=len(arr),
                fps=(sum(fps_v)/len(fps_v)) if fps_v else None,
                fresh=(sum(fresh_v)/len(fresh_v)) if fresh_v else None,
            ))
        eng_stats.sort(key=lambda d: (d['fps'] or 0), reverse=True)

        best_tr = tr_stats[0] if tr_stats else None
        best_eng = eng_stats[0] if eng_stats else None
        self.page(section, 'Engine & transport comparison', s)
        self.cards([
            ('Fastest transport', best_tr['name'] if best_tr else DASH),
            ('Top encoder / codec', best_eng['name'] if best_eng else DASH),
            ('Qualifying runs', len(qualifying)),
        ])
        tr_bars = [(d['name'], d['fps'] or 0, (f"{fmt(d['rtt'])}ms" if number(d['rtt']) else f"{d['runs']}x")) for d in tr_stats[:6]]
        y2 = self.barchart(244, 'Average FPS by network transport', tr_bars, 'FPS', max_val=65.0)
        tr_rows = [[d['name'], d['runs'], d['fps'], d['rtt'], d['jitter']] for d in tr_stats[:6]]
        if tr_rows:
            self.table(max(y2 + 4, 428), ['Transport Path', 'Runs', 'Avg FPS', 'Avg RTT / ms', 'Jitter / ms'], tr_rows, [178, 55, 92, 100, 98], 26)
        eng_rows = [[d['name'], d['runs'], d['fps'], d['fresh']] for d in eng_stats[:4]]
        if eng_rows:
            self.table(624, ['Encoder Backend / Codec', 'Runs', 'Avg FPS', 'Fresh FPS'], eng_rows, [238, 65, 110, 110], 25)

    def changelog_page(self,s,section='Release changelog'):
        entries = recent_changelog(14)
        self.page(section, 'What changed in each update', s)
        rows = [[self.clean(ver), self.clean(desc)] for ver, desc in entries[:14]]
        self.table(150, ['Version / Commit', 'What was added or fixed'], rows, [132, 391], 36)
        self.note(708, 'Correlating updates with performance',
                  'Match the build tag on any session against this changelog to confirm whether a change improved FPS, RTT, or stability.')

    def trace(self,s,kind,key,title,unit,meaning,advice,low=False):
        rows = s['raw'].get(kind+'_timeline') or []
        pts = [(w['t'],w[key]) for w in rows if isinstance(w,dict) and number(w.get('t')) and number(w.get(key))]
        if len(pts)<2:
            return
        self.page('PC pipeline' if kind=='host' else 'Receiver',title,s)
        vals = [v for t,v in pts]
        self.cards([('Minimum / '+unit,min(vals)),('Window mean / '+unit,sum(vals)/len(vals)),('Maximum / '+unit,max(vals))])
        self.label(36,257,'Elapsed seconds   /   '+str(len(pts))+' samples',11,GRAY,True)
        peak = max(vals) or 1
        for step in range(5):
            y = 436-37*step
            self.rect(87,y,465,1,'DFE5F2')
            self.label(36,y+3,peak*step/4,9,GRAY,width=47)
        end = max(t for t,v in pts) or 1
        for j in range(5):
            self.label(85+j*113,456,fmt(end*j/4)+'s',9,GRAY)
        self.p.append(color(PURPLE)+' RG 1.4 w 1 j')
        for j,(t,v) in enumerate(pts):
            self.p.append('%.2f %.2f %s' % (87+465*t/end,406+148*v/peak,'l' if j else 'm'))
        self.p.append('S')
        self.note(491,'How to read this',meaning)
        chosen = sorted(pts,key=lambda p:p[1],reverse=not low)[:4]
        self.table(559,['Lowest at' if low else 'Highest at']+[fmt(t)+'s' for t,v in chosen],
                   [[unit]+[v for t,v in chosen]],[130,98,98,98,99])
        self.note(660,'What to check',advice)
        self.lines.append('Seconds / '+unit+'\n'+'   '.join(fmt(t)+' / '+fmt(v) for t,v in pts))

    def compare(self,s,prior,section):
        pool = [x for x in prior if x['src']==s['src'] and x['target']==s['target'] and x['stamp']<s['stamp']
                and (not s['game'] or s['game']==x['game'])]
        self.page(section,'Previous, average and best',s)
        self.cards([('Earlier sessions',len(pool)),('Duration / s',s['seconds']),('Game',self.clean(str(s['game'] or 'Unrecorded')))])
        rows = []
        for name,k,high in [('Average FPS','fps',True),('Fresh FPS','fresh',True),('Input RTT / ms','rtt',False),
                            ('Peak RTT / ms','peak',False),('Frame jitter / ms','jitter',False),('Worst send / ms','send',False)]:
            values = [x[k] for x in pool if number(x[k])]
            rows.append([name,s[k],values[0] if values else None,sum(values)/len(values) if values else None,
                         (max if high else min)(values) if values else None,len(values)])
        self.table(256,['Metric','Selected','Previous','Mean','Best','Runs'],rows,[141,81,81,75,75,70],33)
        self.note(531,'Which runs count?',
                  'Earlier sessions from the same source and target, with video for a session lasting at least 20 seconds. Retried uploads count once. A recorded game title also has to match. Unknown titles can include different games or scenes.')
        self.note(659,'Reading the comparison',
                  'Each run has equal weight. Previous uses the latest available reading for each row. Higher FPS and lower delays win. A dash means no measurement. Resolution, connection and scene complexity can differ.')
        if pool:
            self.page(section,'Session history',s)
            self.table(159,['Saved','Path','Secs','FPS','Fresh','RTT','Jitter'],
                       [[x['stamp'],self.clean(fmt(x['transport'])),x['seconds'],x['fps'],x['fresh'],x['rtt'],x['jitter']] for x in pool[:14]],
                       [137,95,58,55,58,60,60])
            self.note(644,'Most recent qualifying runs first','RTT and jitter are in milliseconds. Fresh counts new images captured each second. The comparison includes all eligible saved runs, even when only the latest 14 appear here.')

    def details(self,section,title,s,fields,note,explanation):
        self.page(section,title,s)
        rows = [[k,self.clean(fmt(v))] for k,v in fields]
        self.table(154,['Measurement','Recorded value'],rows,[240,283],min(38,470//(len(rows)+1)))
        self.note(664,note,explanation)

    def phone(self,s,label):
        r = s['raw']
        a = r.get('actual') or {}
        self.details(label,'Input round trip',s,[
            ('Mean acknowledgement / ms',s['rtt']),('Longest acknowledgement / ms',s['peak']),
            ('Probes sent',a.get('input_pings_sent')),('Replies received',a.get('input_pongs_received')),
            ('Discarded acknowledgements',a.get('input_ack_discarded')),('Merged pointer moves',a.get('coalesced_moves')),
            ('Peak host input depth',(r.get('host_metrics') or {}).get('input_max_depth')),
            ('Touch mode',(r.get('intended') or {}).get('touch_mode'))],
            'How responsive were the controls?',
            'An acknowledgement measures the round trip between phone and host. The game still has to process the action and display a new frame. There is no direct touch-to-screen measurement in this file.')
        self.details(label,'Frame pacing and stalls',s,[
            ('Average FPS',s['fps']),('New images per second',s['fresh']),('Repeats per second',s['repeat']),
            ('Average frame jitter / ms',s['jitter']),('Decoded frames',a.get('frames')),
            ('Mean frame interval / ms',a.get('frame_interval_avg_ms')),('Longest frame gap / ms',a.get('frame_interval_max_ms')),
            ('Decode gaps of 50 ms or more',s['gaps']),('Longest render gap / ms',a.get('render_interval_max_ms')),
            ('Render stalls of at least 500 ms',a.get('render_stalls_ge_500ms')),('Late frames',a.get('late_frames')),
            ('Display refresh / Hz',a.get('display_refresh_hz')),('Timing source',a.get('timing_source'))],
            'Why a high average can still feel uneven',
            'At 60 FPS each frame gets about 16.7 ms. A 50 ms gap spans three such intervals. Decoding and display callbacks are different stages. A decode gap alone cannot prove that the screen stopped updating.')
        self.details(label,'Decoder and recovery',s,[
            ('Mean queue age / ms',a.get('queue_age_mean_ms')),('Queue age p95 / ms',a.get('queue_age_p95_ms')),
            ('Oldest queued frame / ms',a.get('queue_age_max_ms')),('Queue samples',a.get('queue_age_samples')),
            ('Queue overflows',a.get('queue_overflows')),('Decoder timeouts',a.get('decoder_timeouts')),
            ('Frames skipped',a.get('frames_skipped')),('Recoveries',a.get('recovery_count')),
            ('Longest recovery / ms',a.get('recovery_max_ms'))],
            'Where waiting can build up',
            'Queue age shows how long frames waited for processing. A short queue alongside long frame gaps points to checking delivery, decoding and display timing before increasing the buffer.')
        hist, stages = r.get('histograms') or {}, r.get('stage_percentiles') or {}
        if hist or stages:
            self.page(label,'Timing distributions',s)
            rows = [[title]+[(hist.get(k) or {}).get(f) for f in ('count','p50_ms','p95_ms','p99_ms','max_ms')]
                    for k,title in [('queue_age','Queue age'),('frame_interval','Frame interval'),('render_interval','Render interval')]]
            self.table(164,['Per sample / ms','Count','p50','p95','p99','Peak'],rows,[147,85,73,73,73,72],34)
            self.note(339,'Reading the tails','The median is p50. About 95% of observed values fall at or below p95. Histogram bins make the percentiles approximate. A single spike can sit above p99.')
            rows = [[title]+[(stages.get(k) or {}).get(f) for f in ('p50','p95','p99')]
                    for k,title in [('pkt_ms','Packet gap'),('dec_ms','Decode gap'),('ren_ms','Render gap'),('cap_ms','Capture time'),('ws_ms','Send time')]]
            self.table(436,['Window peaks / ms','p50','p95','p99'],rows,[211,104,104,104],30)
            self.note(667,'Two different sample sizes','The lower table uses the largest timing in each sampling window. Each window can contain many frames. These values describe the worst moments in each window.')
    
    def review(self,s,prior):
        r = s['raw']
        a,h,i = (r.get(k) or {} for k in ('actual','host_metrics','intended'))
        pc = s['src']=='pc-host'
        self.page('Session summary','How did the stream feel?',s)
        self.cards([('Encoded FPS' if pc else 'Average FPS',s['fps']),('Input RTT / ms',s['rtt']),('Frame jitter / ms',s['jitter'])])
        title = self.clean(str(s['game'] or 'Game title unrecorded'))
        self.note(268,title,'This session lasted %s seconds. The requested rate was %s FPS. ' % (fmt(s['seconds']),fmt(i.get('fps'))) +
                  ('The PC recorded encoder output. Phone delivery, display timing and input latency are unavailable here. Earlier Android results are labelled separately.' if pc else
                   'The receiver recorded %s FPS. The longest frame gap was %s ms. Averages can hide short pauses.' % (fmt(s['fps']),fmt(a.get('frame_interval_max_ms')))))
        self.table(358,['What happened','Result'],[
            ['New frames per second',s['fresh']],['Repeated frames per second',s['repeat']],
            ['Slowest host send / ms',s['send']],['Host queue overflows',h.get('host_overflows')],
            ['Phone decode gaps of 50 ms or more',s['gaps']]], [360,163],31)
        slow = number(s['send']) and s['send']>100
        self.note(592,'First thing to investigate',
                  'The longest send took %s ms. This can interrupt video even while the encoder keeps working. Compare with a direct LAN run at the same resolution and check whether overflows disappear.' % fmt(s['send']) if slow else
                  'Compare fresh frames during continuous movement with the requested frame rate. If delivery stays fast but fresh frames fall, inspect game rendering and capture before raising the stream bitrate.')
        self.note(706,'Evidence limits','A dash marks an unavailable reading. A still scene may repeat many frames. Confirm movement on screen before treating repeats as a capture fault.')
        self.details('Session summary','Game and connection',s,[
            ('Game title',s['game']),('Target',s['target']),('Source',s['src']),('Duration / seconds',s['seconds']),
            ('Transport',s['transport']),('Link',s['link']),('Requested quality',i.get('quality')),
            ('Video dimensions',fmt(a.get('width'))+' x '+fmt(a.get('height'))),('Codec',a.get('codec')),
            ('Encoder backend',a.get('backend')),('Capture method',h.get('cap_mode')),('Pipeline',h.get('pipeline')),
            ('Final FPS sample',a.get('fps_last'))],
            'Interpreting the route','A VM target identifies where the game was streamed. A monitor target may contain any application. Older files without game metadata cannot identify the title reliably.')
        self.compare(s,prior,'Selected session')
        if h:
            self.details('PC pipeline','Encoder and transport',s,[
                ('Encoder input / FPS',h.get('enc_in_fps_avg')),('Encoder output / FPS',h.get('enc_fps_avg')),
                ('Fresh capture / FPS',s['fresh']),('Repeated images / FPS',s['repeat']),
                ('Peak capture time / ms',h.get('cap_ms_max_session')),('DXGI failures',h.get('dxgi_fail_count')),
                ('Peak send time / ms',s['send']),('Overflows',h.get('host_overflows')),
                ('Host samples',h.get('samples')),('Bitrate at last sample / kbps',h.get('bitrate_kbps')),
                ('Final bitrate decision',h.get('abr_reason')),('Final network state',h.get('net_state'))],
                'Separate capture from delivery','The encoder can maintain its cadence by sending a previous image again. When fresh captures fall, check whether there was motion and whether the capture source was visible.')
        for spec in [
            ('fresh','Fresh images','FPS','New images acquired from the source per second. Quiet menus often produce fewer new frames.','Repeat a short moving scene. Compare this graph with game FPS in the guest and look for drops at the same time.',True),
            ('rep','Repeated images','FPS','The encoder can reuse a previous image to maintain a steady output rate. Repeats do not add motion detail.','If repeats dominate during movement, check guest refresh rate, capture visibility and duplicate frame handling.'),
            ('enc','Encoded output','FPS','Frames produced by the PC encoder per second, including repeated frames. Startup and shutdown can affect the lowest values.','If output drops while fresh capture stays steady, check encoder load and compare one lower resolution.',True),
            ('cap_max','Capture time','ms','The largest recorded capture time in each host window. At 60 FPS the frame budget is 16.7 ms.','Look for peaks with a matching fall in fresh images. Check the guest frame rate and capture method before changing encoder settings.'),
            ('enc_max','Encoding time','ms','Each point is the longest encode reading in the host window. An asynchronous pipeline can overlap work on several frames.','Compare this with output FPS. A long encode reading on its own cannot establish a visible freeze.'),
            ('ws_max','Send stalls','ms','The maximum host send time per window. Some transports bypass this counter. A zero reading on UDP cannot establish zero network latency.','For a WAN spike, compare the same scene on the LAN. Lower the WAN bitrate one step and watch the send peaks and queue.'),
            ('ovf','Queue overflows','events','The host overflow counter as recorded. Counters can persist across windows, so adding all the readings can count one event many times.','Watch for increases alongside send spikes. A larger queue can add delay while hiding congestion.'),
            ('kbps','Stream bitrate','kbps','The host bitrate setting per sample. It can change with the adaptive bitrate controller and differs from measured link throughput.','Look for reductions near stalls. Compare at the same resolution and change only the bitrate on the next run.'),
            ('cpu','Processor load','%','Overall processor usage on the reporting host. One busy thread can be hidden by the average across all cores.','Compare high values with capture time and encoder output. Check per-core use if output slows while total load looks moderate.'),
            ('ram','Memory use','%','Host memory usage during capture. A high percentage alone cannot establish that paging caused a stall.','Compare available memory with the next page and check paging during the same scene before changing the VM allocation.'),
            ('ram_mb','Available memory','MB','Memory available to the reporting system. Guest and PC numbers can refer to different machines.','Watch for sustained low headroom and coincident frame drops. Keep enough free memory for both the host and guest.',True)]:
            self.trace(s,'host',*spec)
        if not pc and (a.get('frames') or s.get('rtt') or a.get('frame_interval_avg_ms')):
            self.phone(s,'Selected receiver')
        self.per_minute_pages(s, 'Per-minute breakdown')
        self.anomalies_page(s, 'Bug finder')
        for spec in [
            ('fps','Receiver cadence','FPS','The receiver reports frames per sampling window. A zero at startup may represent waiting for the first image.','Compare the slowest windows with incoming packet gaps and decoder output.',True),
            ('pkt_max_ms','Packet spacing','ms','Largest interval between packets in each client window. Bursts can create long gaps even on a low-latency connection.','Compare with decode spacing. If both spike together, check wireless stability and stream pacing.'),
            ('dec_max_ms','Decode spacing','ms','Longest interval between decoded frames in each receiver window. This includes time waiting for input.','When packet delivery stays even, compare decoder queue age and timeouts during slow windows.'),
            ('ren_max_ms','Display spacing','ms','Largest recorded interval between render callbacks. This measures display pacing when the device supplies callbacks.','If decode spacing stays regular, inspect refresh rate, power saving and display scheduling.')]:
            self.trace(s,'client',*spec)
        if pc:
            for target,label in [(s['target'],'Earlier Android session'),('vm:gaming','Earlier Android VM session')]:
                x = next((v for v in prior if v['src']=='android' and v['target']==target),None)
                if x:
                    self.phone(x,label)
                    self.compare(x,prior,label)
                if s['target']=='vm:gaming':
                    break
        coverage = r.get('source_coverage') or {}
        self.details('Evidence','What was recorded',s,[
            ('Session source',s['src']),('Sampling mode',r.get('sampling_mode')),
            ('Host windows',len(r.get('host_timeline') or [])),('Receiver windows',len(r.get('client_timeline') or [])),
            ('Expected sources',coverage.get('expected_sources')),('Connected sources',coverage.get('connected_sources')),
            ('Missing sources',coverage.get('missing_sources')),('Dropped routine records',coverage.get('dropped_routine')),
            ('Dropped critical records',coverage.get('dropped_critical')),('Write failures',coverage.get('write_failures')),
            ('Anomalies recorded',r.get('anomalies_total')),('Anomalies omitted',r.get('anomalies_omitted'))],
            'What the measurements can prove','These values come from saved telemetry. A missing source can leave a blind spot. The JSON export contains the underlying redacted record for detailed follow-up.')
        self.page('Next session','What to change first',s)
        self.note(169,'1    Hold the scene constant','Use the same game, display and graphics preset. Record 60 seconds of continuous movement, then a short still scene. Check whether fresh FPS responds to the change.')
        self.note(281,'2    Isolate the network','Compare a direct LAN session with the WAN route. Keep the resolution fixed. Watch peak send time, overflows, packet gaps and input RTT. A spike confined to WAN makes delivery the first area to investigate.')
        self.note(403,'3    Separate video and controls','A fast input acknowledgement can coexist with uneven video. Compare frame jitter and render gaps with input RTT. If the network is stable, inspect decoder skips and display refresh.')


class MasterBook(Book):
    """Unified ~25-30 page engineering PDF covering ALL saved sessions, best vs last update,
    engine & transport leaderboards, release changelog, failed-attempt audit, and a full
    minute-by-minute deep-dive into the latest qualifying gameplay session."""

    def __init__(self, records, clean=str):
        self.pages, self.lines, self.clean = [], [], clean
        all_sums = sorted([summary(r) for r in (records or []) if isinstance(r, dict)],
                          key=lambda x: (x['stamp'], x['time']), reverse=True)
        # Deduplicate retried uploads while keeping distinct sessions
        seen, dedup = set(), []
        for item in all_sums:
            if item['uid'] in seen:
                continue
            seen.add(item['uid'])
            dedup.append(item)
        qualifying = [x for x in dedup if number(x.get('seconds')) and x['seconds'] >= 20 and number(x.get('fps')) and x['fps'] > 0]
        failed = [x for x in dedup if x not in qualifying]
        hero = qualifying[0] if qualifying else (dedup[0] if dedup else summary({}))
        self.master_review(hero, dedup, qualifying, failed)

    def master_review(self, hero, dedup, qualifying, failed):
        # Page 1: Executive Cover & All-Time Scorecard
        fps_vals = [x['fps'] for x in qualifying if number(x.get('fps'))]
        rtt_vals = [x['rtt'] for x in qualifying if number(x.get('rtt'))]
        best_fps_run = max(qualifying, key=lambda x: x['fps'] or 0, default=None)
        best_rtt_run = min([x for x in qualifying if number(x.get('rtt'))], key=lambda x: x['rtt'], default=None)
        self.page('Master Engineering Report', 'All-Sessions Performance Book', hero)
        self.cards([
            ('Best-ever FPS', best_fps_run['fps'] if best_fps_run else DASH),
            ('Best-ever RTT / ms', best_rtt_run['rtt'] if best_rtt_run else DASH),
            ('Qualifying / Total', f'{len(qualifying)} / {len(dedup)}'),
        ])
        avg_fps = (sum(fps_vals) / len(fps_vals)) if fps_vals else None
        avg_rtt = (sum(rtt_vals) / len(rtt_vals)) if rtt_vals else None
        tot_min = sum((x['seconds'] or 0) for x in qualifying) / 60.0
        self.table(252, ['Master Scorecard Metric', 'Recorded Value'], [
            ['Total saved sessions analyzed', len(dedup)],
            ['Qualifying gameplay runs (>=20s with video)', len(qualifying)],
            ['Failed / 0-frame / short reconnect attempts', len(failed)],
            ['Total qualifying gameplay time (minutes)', round(tot_min, 1)],
            ['All-time mean FPS across qualifying runs', avg_fps],
            ['All-time mean Input RTT (ms)', avg_rtt],
            ['Best FPS run', f"{best_fps_run['stamp']} · {best_fps_run['build']} · {best_fps_run['transport']}" if best_fps_run else DASH],
            ['Lowest RTT run', f"{best_rtt_run['stamp']} · {best_rtt_run['build']} · {best_rtt_run['transport']}" if best_rtt_run else DASH],
            ['Latest featured deep-dive run', f"{hero['stamp']} · {hero['target']} · {hero['transport']}" if hero.get('stamp') else DASH],
        ], [250, 273], 31)
        self.note(596, 'How this Master Book is organized',
                  'Pages 1-6 compare Best vs Last Update, Engine & Transport leaderboards, Release Changelog, Qualifying Run History, and a Failed/0-Frame Attempt Audit. All remaining pages provide a complete minute-by-minute and chart-by-chart engineering deep-dive of your latest real gameplay session.')

        # Pages 2-3: Best Update vs Last Update + Engine & Transport Comparison
        self.build_engine_pages(qualifying, hero, 'Updates & Engines')

        # Page 4: Release Changelog ("What changed in each update")
        self.changelog_page(hero, 'Release Changelog')

        # Page 5: Master Qualifying History (Latest 16 real runs)
        if qualifying:
            self.page('All-Time History', 'Qualifying gameplay runs', hero)
            q_rows = [[x['stamp'][:16], x['build'].replace('8.0.0-', '8-').replace('7.0.0-', '7-'),
                       x['target'], x['transport'], x['seconds'], x['fps'], x['rtt'], x['jitter']] for x in qualifying[:16]]
            self.table(152, ['Date', 'Build', 'Target', 'Transport', 'Secs', 'FPS', 'RTT', 'Jit'],
                       q_rows, [96, 56, 68, 86, 46, 54, 58, 59], 28)
            self.note(654, 'Every real session in one place',
                      'Shows your 16 most recent qualifying sessions (>=20s with decoded or encoded video). Higher FPS and lower RTT/Jit indicate healthier builds and network paths.')

        # Page 6: Failed / 0-Frame / Short Reconnect Audit
        if failed:
            self.page('Failure Audit', 'Failed & 0-frame attempts', hero)
            f_rows = [[x['stamp'][:16], x['src'], x['target'], x['transport'], x['seconds'],
                       self.clean(x['summary_line'][:44])] for x in failed[:15]]
            self.table(152, ['Date', 'Src', 'Target', 'Path', 'Secs', 'Symptom / Reason'],
                       f_rows, [95, 56, 66, 68, 42, 196], 29)
            self.note(648, 'Why 0-frame attempts appear',
                      'Short 0-frame records happen when a viewer connects and drops before the first keyframe arrives (e.g., tunnel reconnect, stale LAN IP, or VM still booting). Keeping them audited here keeps your main gameplay charts accurate.')

        # Remaining Pages (~15-24 pages): Complete deep-dive into the latest real gameplay session
        if hero.get('stamp'):
            prior = [x for x in qualifying if x['uid'] != hero['uid'] and x['stamp'] < hero['stamp']]
            self.review(hero, prior)
        self.note(521,'4    Protect memory headroom','Check available memory and paging on both machines while the same scene runs. Keep the current VM allocation unless a sustained shortage coincides with slow frames.')
        self.note(645,'5    Keep changes that repeat','Change one setting per run. Compare at least two similar runs. Prefer fewer long gaps and more fresh frames at the same input RTT. Treat a single personal best as a reference.')

