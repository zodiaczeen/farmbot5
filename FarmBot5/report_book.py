"""FarmBot session review. Vector PDF and accessible text use identical measurements."""
import math
import textwrap
import zlib

NAVY, PURPLE, TEAL, INK, GRAY, LIGHT = '16203D','6444CA','008479','202C4A','50617B','F1F4FB'
DASH = '—'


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
    return dict(raw=r, stamp=ts, time=r.get('saved_at') or 0, src=src, target=target,
                uid=str((sid,src,target,r.get('attempt_id'))),
                game=r.get('game_name') or i.get('game_name'), seconds=dur,
                fps=a.get('fps_avg',h.get('enc_fps_avg')), fresh=h.get('fresh_cap_fps_avg'),
                repeat=h.get('repeat_fps_avg'), rtt=a.get('input_ack_avg_ms') or None,
                peak=a.get('input_ack_max_ms') or None, jitter=a.get('jitter_avg_ms'),
                gaps=a.get('freezes'), send=h.get('ws_send_ms_max_session'),
                transport=a.get('transport'), link=a.get('link'))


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
        self.note(521,'4    Protect memory headroom','Check available memory and paging on both machines while the same scene runs. Keep the current VM allocation unless a sustained shortage coincides with slow frames.')
        self.note(645,'5    Keep changes that repeat','Change one setting per run. Compare at least two similar runs. Prefer fewer long gaps and more fresh frames at the same input RTT. Treat a single personal best as a reference.')

