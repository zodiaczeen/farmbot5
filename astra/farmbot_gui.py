"""FarmBot 3.0 desktop control panel. Runs on Windows; no engine import in GUI."""
import copy
import csv
import datetime
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
from pathlib import Path
from PIL import Image, ImageTk
from farmbot_core import (HEROES, MODES, atomic_json, default_profile, load_json,
                          validate_profile, worker_args, root_for_gui)

from install_gui21 import migrate
from farmbot_stats import blank, read_totals, stats_path, RESOURCES, FIELDS, history, Ledger
from farmbot_sessions import Sessions, CURRENT, LIFETIME, GUI_RUN, difference

ROOT=root_for_gui()
BG='#15121c'; PANEL='#241e30'; FG='#f2edf8'; MUTED='#aca1b9'; ACC='#b68bfa'
CREATE_NO_WINDOW=getattr(subprocess,'CREATE_NO_WINDOW',0)

class FarmBot(tk.Tk):
    def __init__(self,root_dir=ROOT):
        super().__init__(); self.root_dir=Path(root_dir); self.title('FarmBot | GUI 2.4.18'); self.geometry('1250x850'); self.minsize(1000,700)
        self.configure(bg=BG); self.protocol('WM_DELETE_WINDOW',self.close)
        migrate(self.root_dir)
        self.config_data=load_json(self.root_dir/'config.json'); self.limits=load_json(self.root_dir/'wall_limits.json',{})
        self.instances=self.config_data['instances']; self.serials=[i['serial'] for i in self.instances]
        self.profiles={s:load_json(self.profile_path(s),default_profile(self.config_data,self.limits,s)) for s in self.serials}
        self.account_names=load_json(self.root_dir/'farmbot_account_names.json',{}); self.name_vars={};
        self.active=self.serials[0]; self.processes={}; self.events=queue.Queue(); self.log_buffers={s:[] for s in self.serials}; self.status_widgets={}; self.closing=False
        self.python=tk.StringVar(value=load_json(self.root_dir/'farmbot_desktop.json',{}).get('python',shutil.which('python') or 'python'))
        self.vars={}; self.preview_image=None; self.preview_photo=None; self.preview_serial=None; self.drag_start=None; self.drag_id=None; self.crop_kind=None; self.target_mode=tk.StringVar(value='Troop point'); self.spell_pending=None
        self.dashboard_stats={}; self.preview_views={}; self.preview_cache={}; self.last_history_refresh=0; self.stats_vars={}; self.stats_baselines={}; self.last_stats_refresh=0; self.stats_scope=tk.StringVar(value=CURRENT); self.sessions=Sessions(self.root_dir); self.recovery_ledgers={s:Ledger(stats_path(self.root_dir,s)) for s in self.serials}
        self.gui_started_at=time.time()
        for s in self.serials:
            try:self.stats_baselines[s]=read_totals(stats_path(self.root_dir,s))
            except Exception:self.stats_baselines[s]=None
        self.style(); self.build(); self.load_form(); self.after(200,self.poll)

    def profile_path(self,s): return self.root_dir/'farmbot_profiles'/s/'profile.json'
    def control_dir(self,s): return self.root_dir/'farmbot_profiles'/s/'controls'
    def refs_dir(self,s): return self.root_dir/'farmbot_profiles'/s/'refs'
    def style(self):
        st=ttk.Style(self); st.theme_use('clam')
        st.configure('.',background=BG,foreground=FG,font=('Segoe UI',10)); st.configure('TFrame',background=BG)
        st.configure('Card.TFrame',background=PANEL); st.configure('Card.TLabel',background=PANEL,foreground=FG)
        st.configure('Muted.TLabel',foreground=MUTED); st.configure('Title.TLabel',font=('Segoe UI',21,'bold'),foreground=FG)
        st.configure('Heading.TLabel',font=('Segoe UI',13,'bold'),foreground=ACC)
        st.configure('TButton',background='#3b2856',foreground=FG,padding=7); st.map('TButton',background=[('active','#62448a')])
        st.configure('TEntry',fieldbackground='#30253e',foreground=FG,insertcolor=FG); st.configure('TCombobox',fieldbackground='#30253e',foreground=FG)
        st.map('TCombobox',fieldbackground=[('readonly','#30253e')],foreground=[('readonly',FG)])
        st.configure('TNotebook',background=BG,borderwidth=0); st.configure('TNotebook.Tab',padding=(18,9),background=PANEL); st.map('TNotebook.Tab',background=[('selected','#573681')])
        st.configure('Gold.Horizontal.TProgressbar',background='#eab308',troughcolor='#392e46',bordercolor=PANEL,lightcolor='#eab308',darkcolor='#eab308'); st.configure('Elixir.Horizontal.TProgressbar',background='#d946ef',troughcolor='#392e46',bordercolor=PANEL,lightcolor='#d946ef',darkcolor='#d946ef')
        st.configure('TCheckbutton',background=BG,foreground=FG); st.map('TCheckbutton',background=[('active',BG)])

    def build(self):
        top=ttk.Frame(self,padding=14); top.pack(fill='x')
        ttk.Label(top,text='FARMBOT  /  GUI 2.4.18',style='Title.TLabel').pack(side='left')
        ttk.Label(top,text='  Desktop beta • independent workers',style='Muted.TLabel').pack(side='left',padx=5)
        ttk.Button(top,text='Stop all',command=self.stop_all).pack(side='right',padx=4)
        ttk.Button(top,text='Start both',command=self.start_all).pack(side='right',padx=4)
        self.nb=ttk.Notebook(self); self.nb.pack(fill='both',expand=True,padx=14,pady=(0,12))
        dash=ttk.Frame(self.nb,padding=14); settings=ttk.Frame(self.nb,padding=14); editor=ttk.Frame(self.nb,padding=12); logs=ttk.Frame(self.nb,padding=12)
        stats=ttk.Frame(self.nb,padding=14); preview=ttk.Frame(self.nb,padding=14); diagnostics=ttk.Frame(self.nb,padding=14)
        for f,name in ((dash,'Dashboard'),(settings,'Account settings'),(editor,'Deployment & heroes'),(logs,'Live logs'),(stats,'Analytics'),(preview,'Live preview'),(diagnostics,'Diagnostics')): self.nb.add(f,text=name)
        self.build_dashboard(self.scroll_area(dash)); self.build_settings(self.scroll_area(settings)); self.build_editor(editor); self.build_logs(logs); self.build_stats(self.scroll_area(stats)); self.build_preview_tab(preview); self.build_diagnostics(diagnostics)
        self.footer=tk.StringVar(value='Ready • settings saved per account • no input until Start')
        ttk.Label(self,textvariable=self.footer,style='Muted.TLabel',padding=(14,4)).pack(fill='x',side='bottom')

    def scroll_area(self,parent):
        canvas=tk.Canvas(parent,bg=BG,highlightthickness=0);scroll=ttk.Scrollbar(parent,orient='vertical',command=canvas.yview);scroll.pack(side='right',fill='y');canvas.pack(side='left',fill='both',expand=True);canvas.configure(yscrollcommand=scroll.set)
        content=ttk.Frame(canvas);item=canvas.create_window(0,0,anchor='nw',window=content)
        content.bind('<Configure>',lambda _:canvas.configure(scrollregion=canvas.bbox('all')));canvas.bind('<Configure>',lambda e:canvas.itemconfigure(item,width=e.width))
        return content
    def build_dashboard(self,parent):
        head=ttk.Frame(parent);head.pack(fill='x',pady=(0,8))
        ttk.Label(head,text='ACCOUNT OVERVIEW',style='Heading.TLabel').pack(side='left')
        ttk.Button(head,text='Reset session',command=self.reset_session).pack(side='right')
        self.summary=tk.StringVar(value='Waiting for verified statistics…'); ttk.Label(parent,textvariable=self.summary,font=('Segoe UI',13,'bold'),wraplength=1120).pack(anchor='w',pady=(0,8))
        cards=ttk.Frame(parent); cards.pack(fill='x')
        for idx,s in enumerate(self.serials):
            f=ttk.Frame(cards,style='Card.TFrame',padding=16); f.grid(row=idx//2,column=idx%2,padx=5,pady=5,sticky='nsew'); cards.columnconfigure(idx%2,weight=1)
            heading=ttk.Frame(f,style='Card.TFrame'); heading.pack(fill='x')
            ttk.Label(heading,text=s,style='Card.TLabel',font=('Segoe UI',15,'bold')).pack(side='left')
            name=tk.StringVar(value=self.account_names.get(s,'')); self.name_vars[s]=name
            entry=ttk.Entry(heading,textvariable=name,width=18); entry.pack(side='left',fill='x',expand=True,padx=(10,4))
            ttk.Button(heading,text='Save',command=lambda s=s:self.save_name(s)).pack(side='right')
            entry.bind('<Return>',lambda event,s=s:self.save_name(s))
            entry.bind('<FocusOut>',lambda event,s=s:self.save_name(s,quiet=True))
            ttk.Label(f,text='Account name (optional)',style='Card.TLabel').pack(anchor='e',pady=(2,5))
            labels={}
            for key,title in [('state','State'),('gold','Gold balance'),('elixir','Elixir balance'),('builders','Regular builders free'),('cycles','Completed attacks (period)'),('walls','Walls upgraded (period)'),('recovery','Recovery events (period)')]:
                row=ttk.Frame(f,style='Card.TFrame'); row.pack(fill='x',pady=2)
                ttk.Label(row,text=title,style='Card.TLabel').pack(side='left'); v=tk.StringVar(value='Idle' if key=='state' else '—'); ttk.Label(row,textvariable=v,style='Card.TLabel',font=('Segoe UI',10,'bold')).pack(side='right'); labels[key]=v
                if key in ('gold','elixir'):
                    meter=ttk.Progressbar(f,maximum=100,style=('Gold' if key=='gold' else 'Elixir')+'.Horizontal.TProgressbar');meter.pack(fill='x',pady=(0,4));labels[key+'_meter']=meter
            totals=ttk.Frame(f,style='Card.TFrame');totals.pack(fill='x',pady=(8,0))
            self.dashboard_stats[s]={}
            for i,(key,label,col) in enumerate([('gold','Gold looted','#facc15'),('elixir','Elixir looted','#e879f9'),('dark_elixir','Dark elixir','#ddd6fe'),('spent_gold','Gold spent','#facc15'),('spent_elixir','Elixir spent','#e879f9'),('total_walls','Total walls',FG),('runtime','Worker runtime',FG),('combat_time','Combat time',FG),('rate','Loot / combat h','#86efac'),('worker_rate','Loot / worker h',FG)]):
                tile=ttk.Frame(totals,style='Card.TFrame',padding=4);tile.grid(row=i//3,column=i%3,sticky='nsew');totals.columnconfigure(i%3,weight=1)
                ttk.Label(tile,text=label,style='Card.TLabel').pack(anchor='w'); v=tk.StringVar(value='—');ttk.Label(tile,textvariable=v,background=PANEL,foreground=col,font=('Segoe UI',13,'bold')).pack(anchor='w');self.dashboard_stats[s][key]=v
            bar=ttk.Frame(f,style='Card.TFrame'); bar.pack(fill='x',pady=(9,0))
            for title,fn in [('Start',lambda s=s:self.start(s)),('Pause',lambda s=s:self.pause(s)),('Resume',lambda s=s:self.resume(s)),('Stop',lambda s=s:self.stop(s))]: ttk.Button(bar,text=title,command=fn,width=8).pack(side='left',fill='x',expand=True,padx=2)
            lower=ttk.Frame(f,style='Card.TFrame'); lower.pack(fill='x',pady=(8,0))
            ttk.Button(lower,text='Settings',command=lambda s=s:self.select_account(s,1)).pack(side='left')
            ttk.Button(lower,text='Force stop (emergency)',command=lambda s=s:self.force(s)).pack(side='right')
            self.status_widgets[s]=labels
        ttk.Label(parent,text='Balances are the last verified reads, not continuous game telemetry. Pause waits for a safe battle boundary. Stop may leave an active battle open.',style='Muted.TLabel',wraplength=900).pack(anchor='w',pady=15)
    @staticmethod
    def compact(n):
        if n>=1000000:return f'{n/1000000:.2f}M'
        if n>=1000:return f'{n/1000:.1f}K'
        return f'{n:,}'
    @staticmethod
    def duration(n):
        n=int(n);return f'{n//3600}h {(n%3600)//60:02d}m {n%60:02d}s'
    def build_stats(self,parent):
        head=ttk.Frame(parent);head.pack(fill='x',pady=(0,12))
        ttk.Label(head,text='FARMING ANALYTICS',style='Heading.TLabel').pack(side='left')
        ttk.Button(head,text='Export event history CSV',command=self.export_history).pack(side='right',padx=6)
        self.scope_combo=ttk.Combobox(head,textvariable=self.stats_scope,values=self.sessions.labels(),state='readonly',width=26);self.scope_combo.pack(side='right');self.scope_combo.bind('<<ComboboxSelected>>',lambda _: (self.refresh_stats(),self.draw_chart()))
        cards=ttk.Frame(parent);cards.pack(fill='x')
        for i,s in enumerate(self.serials+['combined']):
            f=ttk.Frame(cards,style='Card.TFrame',padding=14);f.grid(row=0,column=i,sticky='nsew',padx=4);cards.columnconfigure(i,weight=1)
            name=tk.StringVar(value=s);ttk.Label(f,textvariable=name,style='Card.TLabel',font=('Segoe UI',12,'bold')).pack(anchor='w',pady=(0,10));labels={'name':name}
            for key,label in [('loot_gold','Gold looted'),('loot_elixir','Elixir looted'),('loot_dark_elixir','Dark elixir looted'),('wall_gold','Gold spent on walls'),('wall_elixir','Elixir spent on walls'),('walls','Walls upgraded'),('runtime_seconds','Worker runtime'),('combat_seconds','Measured combat time'),('rate','Gold + elixir / combat hour'),('worker_rate','Gold + elixir / worker hour'),('gold_rate','Gold / combat hour'),('elixir_rate','Elixir / combat hour'),('dark_elixir_rate','Dark elixir / combat hour'),('recovery_events','Recovery events'),('attacks','Completed attacks'),('timed_results','Timed results'),('timed_missing','Timed results missed'),('results_read','Results counted'),('results_missing','Results missed'),('bonus_missing','Bonus not verified')]:
                row=ttk.Frame(f,style='Card.TFrame');row.pack(fill='x',pady=3);ttk.Label(row,text=label,style='Card.TLabel').pack(side='left');v=tk.StringVar(value='—');ttk.Label(row,textvariable=v,style='Card.TLabel',font=('Segoe UI',10,'bold')).pack(side='right');labels[key]=v
            self.stats_vars[s]=labels
        ttk.Label(parent,text='Loot = verified battle result + verified bonus. Wall spending is recorded after confirmed purchase. Combat rates use matched loot and measured combat time only, starting with GUI 2.2. Worker runtime includes waits and pauses. Unknown-duration battles are excluded from combat rates.',style='Muted.TLabel',wraplength=1050).pack(anchor='w',pady=10)
        self.stats_notice=tk.StringVar(value='');ttk.Label(parent,textvariable=self.stats_notice,style='Muted.TLabel',wraplength=1050).pack(anchor='w')
        ttk.Label(parent,text='Hourly verified loot · selected period',style='Heading.TLabel').pack(anchor='w',pady=(6,2));self.chart=tk.Canvas(parent,bg=PANEL,highlightthickness=0,height=180);self.chart.pack(fill='both',expand=True);self.chart.bind('<Configure>',lambda _:self.draw_chart())
        self.refresh_stats()
    def reset_session(self):
        if not messagebox.askyesno('Reset statistics','Archive this period for both accounts as the next numbered Reset? Dashboard statistics will start from zero. Farming, settings, balances and lifetime totals are unchanged.'):
            return
        try:
            archived=self.sessions.reset(self.serials,self.account_names)
        except Exception as exc:
            messagebox.showerror('Reset failed',str(exc));return
        self.scope_combo.configure(values=self.sessions.labels())
        self.stats_scope.set(CURRENT)
        self.refresh_stats();self.draw_chart()
        self.footer.set('Reset '+str(archived['number'])+' saved in Analytics • new counting period started')

    def refresh_stats(self):
        combined=blank(); current_combined=blank(); errors=[]
        scope=self.stats_scope.get();archived=self.sessions.archive(scope)
        for s in self.serials:
            try:
                lifetime=read_totals(stats_path(self.root_dir,s));current=self.sessions.current(s,lifetime)
                for k in FIELDS:current_combined[k]+=current[k]
                d=self.dashboard_stats[s]
                labels=self.status_widgets[s]
                labels['cycles'].set(str(current['results_read']+current['results_missing']))
                labels['walls'].set(str(current['walls']));labels['recovery'].set(str(current['recovery_events']))
                for r in RESOURCES:
                    d[r].set(f'{current["loot_"+r]+current["bonus_"+r]:,}' if current['results_read'] or not current['results_missing'] else '—')
                d['spent_gold'].set(f'{current["wall_gold"]:,}');d['spent_elixir'].set(f'{current["wall_elixir"]:,}');d['total_walls'].set(f'{current["walls"]:,}');d['runtime'].set(self.duration(current['runtime_seconds']));d['combat_time'].set(self.duration(current['combat_seconds']));rate=self.rate_for(current);d['rate'].set('—' if rate is None else self.compact(int(rate)));overall=self.worker_rate_for(current);d['worker_rate'].set('—' if overall is None else self.compact(int(overall)))
                if archived:totals=archived['accounts'].get(s,blank())
                elif scope==GUI_RUN:
                    baseline=self.stats_baselines.get(s)
                    if baseline is None:raise ValueError('GUI run baseline unavailable; restart GUI when statistics are readable')
                    totals=difference(lifetime,baseline)
                elif scope==LIFETIME:totals=lifetime
                else:totals=current
            except Exception as exc:
                errors.append(s+': '+str(exc));totals=None
            self.show_stats(s,totals)
            if archived and s in archived['names']:self.stats_vars[s]['name'].set(archived['names'][s])
            if totals is not None:
                for k in FIELDS:combined[k]+=totals.get(k,0)
        self.show_stats('combined',None if errors else combined)
        period=''
        if archived:
            start='Beginning of records' if archived['start'] is None else datetime.datetime.fromtimestamp(archived['start']).strftime('%Y-%m-%d %H:%M:%S')
            end=datetime.datetime.fromtimestamp(archived['end']).strftime('%Y-%m-%d %H:%M:%S')
            period=f'{scope} • {start} to {end} | '
        self.stats_notice.set(' | '.join(errors) if errors else period+'A dash means unavailable or unmeasured. Rates need elapsed time. Events count when recorded; an in-progress battle belongs to the period in which its result is recorded.')
        if hasattr(self,'summary'):
            if errors:self.summary.set('Statistics unavailable — see Analytics')
            else:
                total=sum(current_combined['loot_'+r]+current_combined['bonus_'+r] for r in ('gold','elixir'))
                self.summary.set(f'Current period gold + elixir   {self.compact(total)}     |     Walls   {current_combined["walls"]:,}     |     Worker runtime   {self.duration(current_combined["runtime_seconds"])}')
    @staticmethod
    def rate_for(totals,resource=None):
        elapsed=totals['combat_seconds']
        if not elapsed:return None
        loot=totals['combat_'+resource] if resource else totals['combat_gold']+totals['combat_elixir']
        return loot*3600/elapsed
    @staticmethod
    def worker_rate_for(totals):
        elapsed=totals['runtime_seconds']
        return (totals['tracked_gold']+totals['tracked_elixir'])*3600/elapsed if elapsed else None
    def show_stats(self,s,totals):
        labels=self.stats_vars[s];labels['name'].set('Both accounts' if s=='combined' else (self.account_names.get(s,'') or s))
        for k,v in labels.items():
            if k=='name':continue
            if totals is None:v.set('Unavailable');continue
            if k=='worker_rate':
                r=self.worker_rate_for(totals);v.set('—' if r is None else self.compact(int(r)));continue
            if k=='rate' or k.endswith('_rate'):
                r=self.rate_for(totals,None if k=='rate' else k[:-5]);v.set('—' if r is None else self.compact(int(r)));continue
            n=totals['results_read']+totals['results_missing'] if k=='attacks' else totals.get(k,0)
            if k.startswith('loot_'):
                if not totals['results_read'] and totals['results_missing']:v.set('—');continue
                n+=totals['bonus_'+k[5:]]
            v.set(self.duration(n) if k in ('runtime_seconds','combat_seconds') else f'{n:,}')
    def draw_chart(self):
        if not hasattr(self,'chart'):return
        c=self.chart;c.delete('all');w=c.winfo_width();h=c.winfo_height()
        if w<100 or h<70:return
        from collections import defaultdict
        bins=defaultdict(lambda:[0,0])
        try:
            for s in self.serials:
                for stamp,d in history(stats_path(self.root_dir,s),10000):
                    scope=self.stats_scope.get();archive=self.sessions.archive(scope)
                    start=archive['start'] if archive else self.sessions.data['start'] if scope==CURRENT else self.gui_started_at if scope==GUI_RUN else None
                    if start is not None and stamp<start:continue
                    if archive and stamp>archive['end']:continue
                    if 'loot_gold' in d:
                        b=bins[int(stamp//3600)];b[0]+=d.get('loot_gold',0)+d.get('bonus_gold',0);b[1]+=d.get('loot_elixir',0)+d.get('bonus_elixir',0)
        except Exception:return
        if not bins:c.create_text(w/2,h/2,text='No verified battle events yet',fill=MUTED);return
        keys=sorted(bins)[-12:];maximum=max(1,max(max(bins[k]) for k in keys));bw=(w-65)/len(keys)
        for i,k in enumerate(keys):
            x=35+i*bw
            for j,color in enumerate(('#eab308','#d946ef')):
                bar=(h-42)*bins[k][j]/maximum;c.create_rectangle(x+j*bw*.36,h-24-bar,x+(j+1)*bw*.36,h-24,fill=color,outline='')
            c.create_text(x+bw*.36,h-12,text=datetime.datetime.fromtimestamp(k*3600).strftime('%H:%M'),fill=MUTED,font=('Segoe UI',8))
        c.create_text(5,8,anchor='nw',text=self.compact(maximum),fill=MUTED)
    def export_history(self):
        target=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')]);
        if not target:return
        try:
            with open(target,'w',newline='',encoding='utf-8-sig') as f:
                writer=csv.writer(f);writer.writerow(['account','timestamp',*FIELDS])
                for s in self.serials:
                    for stamp,d in history(stats_path(self.root_dir,s),100000):writer.writerow([s,datetime.datetime.fromtimestamp(stamp).isoformat(),*[d.get(k,0) for k in FIELDS]])
            self.footer.set('History exported')
        except Exception as exc:messagebox.showerror('Export failed',str(exc))
    def build_preview_tab(self,p):
        ttk.Label(p,text='LIVE WORKER PREVIEWS',style='Heading.TLabel').pack(anchor='w',pady=(0,8));ttk.Label(p,text='Frames reuse worker screenshots. This is a snapshot preview, not continuous video. Idle accounts show the last available frame.',style='Muted.TLabel',wraplength=1000).pack(anchor='w')
        cards=ttk.Frame(p);cards.pack(fill='both',expand=True,pady=12)
        for i,s in enumerate(self.serials):
            card=ttk.Frame(cards,style='Card.TFrame',padding=10);card.grid(row=0,column=i,sticky='nsew',padx=5);cards.columnconfigure(i,weight=1)
            title=tk.StringVar(value=s);ttk.Label(card,textvariable=title,style='Card.TLabel',font=('Segoe UI',13,'bold')).pack(anchor='w');label=ttk.Label(card,text='No frame yet',style='Card.TLabel',anchor='center');label.pack(fill='both',expand=True,pady=8);age=tk.StringVar(value='Waiting for worker');ttk.Label(card,textvariable=age,style='Card.TLabel').pack(anchor='w');self.preview_views[s]=(label,age,title)
    def refresh_previews(self):
        for s,(label,age,title) in self.preview_views.items():
            title.set((self.account_names.get(s) or s)+'  ·  '+s)
            path=self.profile_path(s).parent/'preview.jpg'
            try:
                stamp=path.stat().st_mtime;size=(max(100,label.winfo_width()-8),max(60,label.winfo_height()-8));old=self.preview_cache.get(s)
                if not old or old[:2]!=(stamp,size):
                    with Image.open(path) as im:
                        frame=im.copy();frame.thumbnail(size);photo=ImageTk.PhotoImage(frame)
                    label.configure(image=photo,text='');self.preview_cache[s]=(stamp,size,photo)
                age.set(('Live worker' if self.running(s) else 'Last frame')+f' · {max(0,int(time.time()-stamp))}s old')
            except (OSError,ValueError):age.set('No readable worker frame')
    def build_diagnostics(self,p):
        ttk.Label(p,text='DIAGNOSTICS & ENVIRONMENT',style='Heading.TLabel').pack(anchor='w')
        pf=ttk.Frame(p);pf.pack(fill='x',pady=12);ttk.Label(pf,text='Worker Python executable').pack(anchor='w');ttk.Entry(pf,textvariable=self.python).pack(side='left',fill='x',expand=True);ttk.Button(pf,text='Browse',command=self.browse_python).pack(side='left',padx=5);ttk.Button(pf,text='Save path',command=self.save_python).pack(side='left')
        self.diag=tk.Text(p,height=15,bg=PANEL,fg=FG,font=('Consolas',10));self.diag.pack(fill='both',expand=True);ttk.Button(p,text='Check setup (read only)',command=self.diagnose).pack(anchor='w',pady=8);self.diagnose()
    def diagnose(self):
        lines=[]
        for label,path in [('Worker Python',self.python.get()),('ADB',self.config_data['adb']),('Tesseract',self.config_data['tesseract'])]:lines.append(f'{label}: '+('Found' if Path(path).is_file() or shutil.which(path) else 'Missing')+' — '+path)
        for name in ['next.png','attack.png','findmatch.png','greenattack.png','siege.png','endbattle.png','surrender.png']:
            lines.append(f'{name}: '+('Found' if (self.root_dir.parent/name).exists() else 'Missing parent-folder asset'))
        for s in self.serials:
            try:validate_profile(self.profiles[s]);lines.append(s+': profile valid')
            except Exception as e:lines.append(s+': '+str(e))
        self.diag.delete('1.0','end');self.diag.insert('1.0','\n'.join(lines));
    def save_name(self,s,quiet=False):
        value=self.name_vars[s].get().strip()
        if value==self.account_names.get(s,''):return True
        names=dict(self.account_names); names[s]=value
        try:
            atomic_json(self.root_dir/'farmbot_account_names.json',names)
        except OSError as exc:
            messagebox.showerror('Cannot save account name',str(exc)); return False
        self.account_names=names
        if not quiet:self.footer.set('Saved account name for '+s)
        return True

    def account_picker(self,parent):
        row=ttk.Frame(parent); row.pack(fill='x',pady=(0,10))
        ttk.Label(row,text='Editing account:').pack(side='left')
        var=tk.StringVar(value=self.active); cb=ttk.Combobox(row,textvariable=var,values=self.serials,state='readonly',width=20); cb.pack(side='left',padx=8)
        cb.bind('<<ComboboxSelected>>',lambda _:self.select_account(var.get()))
        self.account_vars=getattr(self,'account_vars',[])+[var]
        ttk.Button(row,text='Save profile',command=self.save_active).pack(side='right')
        ttk.Button(row,text='Copy profile to other account',command=self.copy_profile).pack(side='right',padx=6)

    def build_settings(self,p):
        self.account_picker(p)
        columns=ttk.Frame(p); columns.pack(fill='both',expand=True)
        left=ttk.Frame(columns,padding=(0,5,20,0)); left.grid(row=0,column=0,sticky='nsew'); right=ttk.Frame(columns,padding=5); right.grid(row=0,column=1,sticky='nsew'); columns.columnconfigure(0,weight=1); columns.columnconfigure(1,weight=1)
        def section(parent,title): ttk.Label(parent,text=title,style='Heading.TLabel').pack(anchor='w',pady=(12,5))
        def field(parent,key,title,choices=None):
            row=ttk.Frame(parent); row.pack(fill='x',pady=5); ttk.Label(row,text=title,wraplength=270).pack(side='left')
            v=tk.StringVar(); self.vars[key]=v
            widget=ttk.Combobox(row,textvariable=v,values=choices,state='readonly',width=18) if choices else ttk.Entry(row,textvariable=v,width=20)
            widget.pack(side='right',padx=(8,0))
        def check(parent,key,title):
            v=tk.BooleanVar(); self.vars[key]=v; ttk.Checkbutton(parent,text=title,variable=v).pack(anchor='w',pady=6)
        section(left,'Farming and wall budget')
        for key,title in [('minimum_gold','Minimum gold wall price'),('minimum_elixir','Minimum elixir wall price'),('minimum_loot','Minimum opponent loot'),('battle_seconds','Battle deadline (seconds)'),('storage_interval','Storage check interval (1–10)'),('max_searches','Opponent search limit')]: field(left,key,title)
        section(left,'Session'); field(left,'mode','Mode',MODES); field(left,'cycles','Attacks (0 = unlimited)'); field(left,'wall_count','Wall test count (0 = exhaust)')
        section(right,'Worker behaviour'); check(right,'recovery','Automatic battle recovery'); check(right,'wall_enabled','Allow automatic wall upgrades'); check(right,'improved_heroes','Pet-independent hero recognition'); check(right,'hero_abilities','Activate verified hero abilities')
        field(right,'hero_confidence','Hero face confidence (0.85–0.98)')
        ttk.Label(right,text='Settings take effect at the next worker launch. The regular-builder and no-gem guards remain enabled. Leave minimum wall prices blank only when unknown.',style='Muted.TLabel',wraplength=390).pack(anchor='w',pady=14)
        ttk.Label(right,text='Modes: observe = read-only; calibrate = live capacities; inspect-wall = no purchase; test-wall = real wall purchases; run = farming and optional walls.',style='Muted.TLabel',wraplength=390).pack(anchor='w',pady=8)

    def build_editor(self,p):
        self.account_picker(p)
        row=ttk.Frame(p); row.pack(fill='x',pady=4)
        ttk.Button(row,text='Empty battlefield',command=self.empty_field).pack(side='left',padx=(0,5));ttk.Button(row,text='Capture current emulator',command=self.capture).pack(side='left'); ttk.Button(row,text='Open 1920×1080 PNG',command=self.open_preview).pack(side='left',padx=6)
        ttk.Combobox(row,textvariable=self.target_mode,values=['Troop point','Hero point','Siege point','Spell target'],state='readonly',width=18).pack(side='left',padx=6)
        ttk.Button(row,text='Clear troop points',command=self.clear_troops).pack(side='left')
        body=ttk.Frame(p); body.pack(fill='both',expand=True,pady=6)
        self.canvas=tk.Canvas(body,bg='#17121f',highlightthickness=1,highlightbackground='#36445a',width=690,height=388); self.canvas.pack(side='left',fill='both',expand=True)
        self.canvas.bind('<Configure>',lambda _:self.draw_preview()); self.canvas.bind('<ButtonPress-1>',self.canvas_down); self.canvas.bind('<B1-Motion>',self.canvas_drag); self.canvas.bind('<ButtonRelease-1>',self.canvas_up)
        side=ttk.Frame(body,padding=(12,0,0,0)); side.pack(side='right',fill='y'); ttk.Label(side,text='Deployment plan',style='Heading.TLabel').pack(anchor='w')
        self.plan=tk.Listbox(side,bg=PANEL,fg=FG,selectbackground='#674398',height=8,width=37); self.plan.pack(fill='x',pady=5)
        ttk.Button(side,text='Remove selected plan item',command=self.remove_item).pack(fill='x')
        ttk.Label(side,text='Reference calibration',style='Heading.TLabel').pack(anchor='w',pady=(15,5))
        ttk.Button(side,text='Register hero face (drag crop)',command=self.begin_hero).pack(fill='x',pady=3)
        ttk.Button(side,text='Register spell icon (drag crop)',command=self.begin_spell).pack(fill='x',pady=3)
        ttk.Label(side,text='Use an actual scouting/battle image. Crop only the hero face or spell bottle, not the pet badge, count or level. Spell casts are opt-in.',style='Muted.TLabel',wraplength=260).pack(anchor='w',pady=6)
        self.editor_hint=tk.StringVar(value='Capture or open a full emulator screenshot; click a battlefield position to set it.')
        ttk.Label(p,textvariable=self.editor_hint,style='Muted.TLabel',wraplength=1050).pack(fill='x',pady=5)

    def build_logs(self,p):
        row=ttk.Frame(p); row.pack(fill='x',pady=(0,8)); self.log_serial=tk.StringVar(value=self.active)
        cb=ttk.Combobox(row,textvariable=self.log_serial,values=self.serials,state='readonly'); cb.pack(side='left'); cb.bind('<<ComboboxSelected>>',lambda _:self.render_log())
        ttk.Button(row,text='Open logs folder',command=lambda:self.open_folder(self.root_dir/'logs')).pack(side='right')
        ttk.Button(row,text='Open captures folder',command=lambda:self.open_folder(self.root_dir/'captures'/self.log_serial.get())).pack(side='right',padx=5)
        frame=ttk.Frame(p); frame.pack(fill='both',expand=True); self.log_text=tk.Text(frame,bg='#17121f',fg=FG,insertbackground=FG,font=('Consolas',10),wrap='word',state='disabled'); self.log_text.pack(side='left',fill='both',expand=True)
        sc=ttk.Scrollbar(frame,command=self.log_text.yview); sc.pack(side='right',fill='y'); self.log_text.configure(yscrollcommand=sc.set)

    def load_form(self):
        p=self.profiles[self.active]
        for k,v in self.vars.items(): v.set('' if p[k] is None else p[k])
        for v in self.account_vars: v.set(self.active)
        self.refresh_plan(); self.draw_preview()
    def collect(self):
        p=copy.deepcopy(self.profiles[self.active]); p.update({k:v.get() for k,v in self.vars.items()}); return validate_profile(p)
    def save_active(self,notify=True):
        try:
            p=self.collect(); atomic_json(self.profile_path(self.active),p); self.profiles[self.active]=p
            if notify:self.footer.set('Saved profile for '+self.active+' • next launch')
            return True
        except Exception as exc:
            messagebox.showerror('Invalid profile',str(exc)); return False
    def select_account(self,s,tab=None):
        if s!=self.active:
            if not self.save_active(False):
                for v in self.account_vars:v.set(self.active)
                return
            self.active=s; self.preview_image=None; self.preview_serial=None; self.crop_kind=None; self.spell_pending=None; self.load_form()
        if tab is not None:self.nb.select(tab)
    def copy_profile(self):
        if not self.save_active():return
        if not messagebox.askyesno('Copy profile','Copy settings and deployment coordinates to the other account? Hero/spell references are kept account-specific.'): return
        for s in self.serials:
            if s==self.active:continue
            p=copy.deepcopy(self.profiles[self.active]); p['hero_refs']=self.profiles[s]['hero_refs']; p['spells']=self.profiles[s]['spells']; atomic_json(self.profile_path(s),p); self.profiles[s]=p
        self.footer.set('Settings copied; hero/spell reference lists preserved.')
    def browse_python(self):
        file=filedialog.askopenfilename(title='Select python.exe');
        if file:self.python.set(file)
    def save_python(self): atomic_json(self.root_dir/'farmbot_desktop.json',{'python':self.python.get()}); self.footer.set('Python path saved')
    def running(self,s): return s in self.processes and self.processes[s]['p'].poll() is None
    def start_all(self):
        if not self.save_active(False):return
        if not messagebox.askyesno('Start both','Start all configured profiles? Run and test-wall modes can spend in-game gold/elixir.'):return
        for s in self.serials:self.start(s,confirmed=True)
    def start(self,s,confirmed=False):
        if self.running(s):self.footer.set(s+' already running');return
        if s==self.active and not self.save_active(False):return
        try:
            p=validate_profile(self.profiles[s]); atomic_json(self.profile_path(s),p)
            if p['mode'] in ('run','test-wall') and not confirmed and not messagebox.askyesno('Start '+s,'This mode can perform attacks or spend gold/elixir. Continue?'):return
            ctl=self.control_dir(s); ctl.mkdir(parents=True,exist_ok=True)
            if p['mode'] in ('run','test-wall') and (ctl/'purchase_pending').exists():
                raise ValueError('Unverified wall purchase; inspect game and resolve purchase_pending before restarting.')
            for name in ('pause','stop'):
                try:(ctl/name).unlink()
                except FileNotFoundError:pass
            cmd=worker_args(self.python.get(),self.root_dir,s,self.profile_path(s),ctl)
            proc=subprocess.Popen(cmd,cwd=str(self.root_dir),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',bufsize=1,creationflags=CREATE_NO_WINDOW)
            self.processes[s]={'p':proc,'start':time.time(),'cycles':0,'walls':0,'recovery':0,'done':False,'storage':{},'state':'starting'}
            self.log_buffers[s]=[]; self.render_log(); self.footer.set('Started '+s+' • '+p['mode'])
            threading.Thread(target=self.read_worker,args=(s,proc),daemon=True).start()
        except Exception as exc:messagebox.showerror('Cannot start worker',str(exc))
    def read_worker(self,s,proc):
        for line in proc.stdout:self.events.put(('log',s,proc,line.rstrip()))
        self.events.put(('exit',s,proc,proc.wait()))
    def pause(self,s):
        if self.running(s):(self.control_dir(s)/'pause').touch(); self.footer.set('Pause requested for '+s+' at next battle boundary')
    def resume(self,s):
        ctl=self.control_dir(s)
        if (ctl/'purchase_pending').exists():
            messagebox.showerror('Manual verification required','A wall purchase may be incomplete. Inspect the wall and balances; clear the purchase_pending marker only after resolving it.');return
        if not self.running(s):
            self.start(s);return
        if (ctl/'stop').exists():
            self.footer.set('Worker is stopping; resume after it exits.');return
        try:(ctl/'pause').unlink()
        except FileNotFoundError:
            self.footer.set(s+' already running; no pause pending');return
        self.footer.set('Resume requested for '+s+' • verify game state before continuing')
    def stop(self,s):
        if self.running(s):
            ctl=self.control_dir(s);(ctl/'stop').touch()
            try:(ctl/'pause').unlink()
            except FileNotFoundError:pass
            self.footer.set('Stop requested for '+s)
    def stop_all(self):
        for s in self.serials:self.stop(s)
    def force(self,s):
        if self.running(s) and messagebox.askyesno('Emergency stop','Terminate immediately? A wall purchase could be left unverified; inspect the game before restarting.'):
            self.processes[s]['p'].terminate(); self.footer.set('Force stop requested for '+s)
    def close(self):
        for s in self.serials:
            if not self.save_name(s,quiet=True):return
        if any(self.running(s) for s in self.serials):
            if not messagebox.askyesno('Close FarmBot','Request stop for all workers and close after they exit?'):return
            self.closing=True; self.stop_all(); self.footer.set('Waiting for workers to stop safely'); return
        self.destroy()
    def open_folder(self,path):
        path.mkdir(parents=True,exist_ok=True)
        if os.name=='nt':os.startfile(str(path))
        else:subprocess.Popen(['xdg-open',str(path)])
    def capture(self):
        s=self.active; self.editor_hint.set('Capturing '+s+' (read-only ADB screenshot)…')
        def work():
            try:
                data=subprocess.check_output([self.config_data['adb'],'-s',s,'exec-out','screencap','-p'],timeout=30,creationflags=CREATE_NO_WINDOW)
                im=Image.open(io.BytesIO(data)).convert('RGB'); self.events.put(('preview',s,im))
            except Exception as exc:self.events.put(('preview_error',s,str(exc)))
        threading.Thread(target=work,daemon=True).start()
    def open_preview(self):
        f=filedialog.askopenfilename(filetypes=[('PNG images','*.png'),('All files','*.*')]);
        if f:
            try:self.set_preview(self.active,Image.open(f).convert('RGB'))
            except Exception as exc:messagebox.showerror('Cannot load preview',str(exc))
    def empty_field(self):
        from PIL import ImageDraw
        im=Image.new('RGB',(1920,1080),'#233829');d=ImageDraw.Draw(im);d.polygon([(960,80),(1790,490),(960,890),(130,490)],fill='#557d40',outline='#91b56b',width=5)
        for i in range(1,16):
            t=i/16;d.line([(960+830*t,80+410*t),(130+830*t,490+400*t)],fill='#628e4c',width=2);d.line([(960-830*t,80+410*t),(1790-830*t,490+400*t)],fill='#628e4c',width=2)
        d.polygon([(960,180),(1570,490),(960,790),(350,490)],outline='#d4b58b',width=5);d.rectangle((0,920,1920,1080),fill='#241e30');self.set_preview(self.active,im);self.schematic=True;self.editor_hint.set('Schematic only • verify positions against a real zoomed-out battle screenshot before running.')
    def set_preview(self,s,im):
        if s!=self.active:return
        if im.size!=(1920,1080):messagebox.showerror('Wrong screenshot size','Use a full 1920×1080 ADB capture, not a cropped desktop screenshot.');return
        self.schematic=False;self.preview_image=im; self.preview_serial=s; self.draw_preview(); self.editor_hint.set('Click to add a point or drag an existing marker. Register references from real screenshots.')
    def draw_preview(self):
        if not hasattr(self,'canvas'):return
        c=self.canvas; c.delete('all'); cw=max(2,c.winfo_width()); ch=max(2,c.winfo_height()); scale=min(cw/1920,ch/1080); w=int(1920*scale);h=int(1080*scale); ox=(cw-w)//2;oy=(ch-h)//2; self.geom=(ox,oy,w,h)
        if not self.preview_image:
            c.create_text(cw/2,ch/2,text='No screenshot loaded\nCapture a live emulator or open a full PNG',fill=MUTED,justify='center'); return
        self.preview_photo=ImageTk.PhotoImage(self.preview_image.resize((max(1,w),max(1,h)),Image.Resampling.BILINEAR if hasattr(Image,'Resampling') else Image.BILINEAR));c.create_image(ox,oy,anchor='nw',image=self.preview_photo)
        p=self.profiles[self.active]; marks=[(x,'T'+str(i+1),'#60a5fa') for i,x in enumerate(p['troop_points'])]+[(p['hero_point'],'H','#fb923c'),(p['siege_point'],'S','#facc15')]+[(r['target'],'P'+str(i+1),'#c084fc') for i,r in enumerate(p['spells'])]
        for (x,y),label,col in marks:
            xx=ox+x*w; yy=oy+y*h; c.create_oval(xx-11,yy-11,xx+11,yy+11,fill=col,outline='white');c.create_text(xx,yy,text=label,fill='black',font=('Segoe UI',9,'bold'))
    def coords(self,x,y):
        ox,oy,w,h=self.geom
        if not w or not h or not (ox<=x<=ox+w and oy<=y<=oy+h):return None
        return [(x-ox)/w,(y-oy)/h]
    def canvas_down(self,e):
        if not self.preview_image:return
        self.drag_start=(e.x,e.y);self.moving_marker=None
        if self.crop_kind:return
        p=self.profiles[self.active];ox,oy,w,h=self.geom
        markers=[('troop_points',i,x) for i,x in enumerate(p['troop_points'])]+[('hero_point',None,p['hero_point']),('siege_point',None,p['siege_point'])]+[('spells',i,r['target']) for i,r in enumerate(p['spells'])]
        for key,i,point in markers:
            if (e.x-ox-point[0]*w)**2+(e.y-oy-point[1]*h)**2<=14**2:self.moving_marker=(key,i);break
    def canvas_drag(self,e):
        if not self.crop_kind or not self.drag_start:return
        if self.drag_id:self.canvas.delete(self.drag_id)
        self.drag_id=self.canvas.create_rectangle(*self.drag_start,e.x,e.y,outline='#60a5fa',width=2)
    def canvas_up(self,e):
        if not self.preview_image or not self.drag_start:return
        start=self.drag_start; self.drag_start=None
        if self.drag_id:self.canvas.delete(self.drag_id);self.drag_id=None
        a=self.coords(*start); b=self.coords(e.x,e.y)
        if a is None or b is None:return
        if self.crop_kind:
            self.finish_crop(a,b);return
        try:
            from farmbot_core import point
            b=point(b); p=self.profiles[self.active]; mode=self.target_mode.get()
            if self.moving_marker and ((e.x-start[0])**2+(e.y-start[1])**2>25):
                key,i=self.moving_marker
                if key=='spells':p[key][i]['target']=b
                elif i is None:p[key]=b
                else:p[key][i]=b
            elif mode=='Troop point':
                if len(p['troop_points'])>=12:raise ValueError('At most 12 troop points')
                p['troop_points'].append(b)
            elif mode=='Hero point':p['hero_point']=b
            elif mode=='Siege point':p['siege_point']=b
            elif mode=='Spell target':
                if not self.spell_pending:raise ValueError('Register a spell icon first')
                self.spell_pending['target']=b;p['spells'].append(self.spell_pending);self.spell_pending=None
            self.refresh_plan();self.draw_preview();self.editor_hint.set('Point set • save profile before starting')
        except Exception as exc:messagebox.showerror('Invalid point',str(exc))
    def begin_hero(self):
        if not self.preview_image or getattr(self,'schematic',False):return messagebox.showinfo('Reference','Capture or open a real battle screenshot first.')
        self.crop_kind='hero';self.editor_hint.set('Drag a tight rectangle around the hero face in the bottom toolbar (avoid pet badge and level).')
    def begin_spell(self):
        if not self.preview_image or getattr(self,'schematic',False):return messagebox.showinfo('Reference','Capture or open a real battle screenshot first.')
        self.crop_kind='spell';self.editor_hint.set('Drag a tight rectangle around the spell bottle/artwork in the bottom toolbar (avoid quantity and level).')
    def finish_crop(self,a,b):
        kind=self.crop_kind;self.crop_kind=None
        x1,x2=sorted([int(a[0]*1920),int(b[0]*1920)]); y1,y2=sorted([int(a[1]*1080),int(b[1]*1080)])
        if not (12<=x2-x1<=120 and 12<=y2-y1<=145 and y1>=910):return messagebox.showerror('Invalid reference','Crop a 12–120 pixel wide, 12–145 pixel high icon inside the battle toolbar.')
        if kind=='hero':
            name=simpledialog.askstring('Hero reference','Enter one of:\n'+', '.join(HEROES),parent=self)
            if not name:return
            hero=next((x for x in HEROES if x.lower()==name.strip().lower()),None)
            if not hero:return messagebox.showerror('Hero','Choose an exact supported hero name.')
        else:
            name=simpledialog.askstring('Spell','Name this spell',parent=self)
            if not name:return
            casts=simpledialog.askinteger('Spell','Maximum casts per battle (1–20)',minvalue=1,maxvalue=20,initialvalue=1,parent=self)
            if casts is None:return
            delay=simpledialog.askfloat('Spell','Delay before each cast (seconds)',minvalue=0,maxvalue=20,initialvalue=0,parent=self)
            if delay is None:return
        d=self.refs_dir(self.active);d.mkdir(parents=True,exist_ok=True); filename=kind+'_'+str(time.time_ns())+'.png';self.preview_image.crop((x1,y1,x2,y2)).save(d/filename)
        if kind=='hero':self.profiles[self.active]['hero_refs'].append({'hero':hero,'file':filename});self.editor_hint.set('Hero face saved. Save profile to activate at next launch.')
        else:self.spell_pending={'name':name,'file':filename,'casts':casts,'delay':delay}; self.target_mode.set('Spell target');self.editor_hint.set('Now click the desired spell target on the battlefield.')
        self.refresh_plan()
    def clear_troops(self):
        if messagebox.askyesno('Reset points','Reset troop points to the original default?'):
            self.profiles[self.active]['troop_points']=[list(self.config_data.get('deployment_point',[.1161,.4833]))];self.refresh_plan();self.draw_preview()
    def refresh_plan(self):
        if not hasattr(self,'plan'):return
        p=self.profiles[self.active];self.plan.delete(0,'end');self.plan_items=[]
        def add(text,key,i=None):self.plan.insert('end',text);self.plan_items.append((key,i))
        def fmt(x):return '({:.1f}%, {:.1f}%)'.format(x[0]*100,x[1]*100)
        for i,x in enumerate(p['troop_points']):add('Troop '+str(i+1)+' '+fmt(x),'troop_points',i)
        add('Heroes '+fmt(p['hero_point']),'hero_point');add('Siege '+fmt(p['siege_point']),'siege_point')
        for i,r in enumerate(p['hero_refs']):add('Hero ref: '+r['hero'],'hero_refs',i)
        for i,r in enumerate(p['spells']):add('Spell: '+r['name']+' ×'+str(r['casts']),'spells',i)
    def remove_item(self):
        sel=self.plan.curselection();
        if not sel:return
        key,i=self.plan_items[sel[0]];p=self.profiles[self.active]
        if i is None:return messagebox.showinfo('Point','Set a replacement point instead.')
        if key=='troop_points' and len(p[key])==1:return messagebox.showinfo('Point','Keep at least one troop point.')
        del p[key][i];self.refresh_plan();self.draw_preview()
    def render_log(self):
        if not hasattr(self,'log_text'):return
        self.log_text.configure(state='normal'); self.log_text.delete('1.0','end');self.log_text.insert('end','\n'.join(self.log_buffers[self.log_serial.get()]));self.log_text.see('end');self.log_text.configure(state='disabled')
    def update_state(self,s,line):
        info=self.processes[s]
        if 'Battle recovery attempt' in line or 'Recoverable battle error' in line or 'Startup ADB recovery' in line or 'Game connection lost; retry' in line or 'Storage recovery attempt' in line:
            info['recovery']+=1
            try:self.recovery_ledgers[s].apply((info['start'],info['recovery']),{'recovery_events':1})
            except Exception as exc:self.log_buffers[s].append('Recovery statistic not saved: '+str(exc))
        if 'STATE ' not in line:return
        try:d=json.loads(line.split('STATE ',1)[1])
        except ValueError:return
        info['state']=d.get('state','unknown')
        storage=d.get('storage') or d.get('after');
        if isinstance(storage,dict):info['storage']=storage
        if 'completed_cycles' in d:info['cycles']=d['completed_cycles']
        if d.get('state')=='wall_upgraded':info['walls']+=1
        if d.get('state')=='wall_batch_upgraded':info['walls']+=d.get('count',0)
    def poll(self):
        changed=False
        stats_changed=False
        for _ in range(500):
            try:e=self.events.get_nowait()
            except queue.Empty:break
            kind,s,*args=e
            if kind=='preview':self.set_preview(s,args[0]);continue
            if kind=='preview_error':self.editor_hint.set('Capture failed: '+args[0]);continue
            proc,data=args
            if s not in self.processes or proc is not self.processes[s]['p']:continue
            if kind=='log':
                stats_changed |= ' INFO STATISTICS ' in data
                self.log_buffers[s].append(data);self.log_buffers[s]=self.log_buffers[s][-1500:];self.update_state(s,data);changed|=s==self.log_serial.get()
            elif kind=='exit':
                stats_changed=True
                self.processes[s]['done']=True;self.processes[s]['exit']=data;self.log_buffers[s].append('Worker exited with code '+str(data));changed|=s==self.log_serial.get()
        if changed:self.render_log()
        for s,labels in self.status_widgets.items():
            info=self.processes.get(s)
            if not info:labels['state'].set('Idle');continue
            st=info['state']; labels['state'].set(('Exited: ' if info['done'] else '')+st.replace('_',' '));storage=info['storage']
            for k,cap in [('gold','gold_capacity'),('elixir','elixir_capacity')]:
                labels[k].set('{:,} / {:,}'.format(storage[k],storage.get(cap,0)) if k in storage else '—')
                labels[k+'_meter']['value']=min(100,100*storage[k]/storage[cap]) if k in storage and storage.get(cap,0)>0 else 0
            labels['builders'].set(str(storage.get('free_builders','—')))
        if stats_changed or time.monotonic()-self.last_stats_refresh>=1:
            self.refresh_stats();self.last_stats_refresh=time.monotonic()
        if time.monotonic()-self.last_history_refresh>=3:
            if self.nb.index(self.nb.select())==5:self.refresh_previews()
            if self.nb.index(self.nb.select())==4:self.draw_chart()
            self.last_history_refresh=time.monotonic()
        if self.closing and not any(self.running(s) for s in self.serials):self.destroy();return
        self.after(250,self.poll)

if __name__=='__main__':
    try:FarmBot().mainloop()
    except Exception as exc:
        root=tk.Tk();root.withdraw();messagebox.showerror('FarmBot startup error',str(exc));root.destroy();sys.exit(1)
