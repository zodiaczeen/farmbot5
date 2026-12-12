import json,tempfile,threading,time,unittest,urllib.request,urllib.error,sys,shutil
from pathlib import Path
from host import Controller,serve
ENGINE=Path(__file__).resolve().parent/'engine_reference'
if not ENGINE.exists():ENGINE=Path(__file__).resolve().parent.parent/'astra'
class HostTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        for n in ('farmbot_core.py','farmbot_stats.py','farmbot_sessions.py','config.json','wall_limits.json'):
            shutil.copy2(ENGINE/n,self.root/n)
        (self.root/'farmbot_worker.py').write_text("import time,sys,json\nfrom pathlib import Path\nc=Path(sys.argv[sys.argv.index('--controls')+1]);print(' INFO STATE '+json.dumps({'state':'home','storage':{'gold':123}}),flush=True)\nwhile not (c/'stop').exists():time.sleep(.02)\n")
        self.c=Controller(self.root,sys.executable)
        self.c.cloudflare_enabled=False
        self.s=self.c.serials[0];self.srv=serve(self.c,0);self.thread=threading.Thread(target=self.srv.serve_forever,daemon=True);self.thread.start();self.base='http://127.0.0.1:'+str(self.srv.server_port)
    def tearDown(self):
        self.c.stop_all()
        for p in self.c.procs.values():p.wait(timeout=3)
        self.srv.shutdown();self.srv.server_close();self.tmp.cleanup()
    def req(self,path,body=None,auth=True,origin=None):
        headers={'Cookie':'fb_session='+self.c.token} if auth else {}
        if body is not None:headers['Content-Type']='application/json'
        if origin:headers['Origin']=origin
        r=urllib.request.Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
        try:
            with urllib.request.urlopen(r,timeout=5) as f:return f.status,f.read(),f.headers
        except urllib.error.HTTPError as e:return e.code,e.read(),e.headers
    def test_pair(self):
        self.assertEqual(self.req('/api/status',auth=False)[0],401)
        self.assertEqual(self.req('/api/pair',{'token':'wrong'},False)[0],403)
        code,_,h=self.req('/api/pair',{'token':self.c.token},False);self.assertEqual(code,200);self.assertIn('HttpOnly',h['Set-Cookie'])
    def test_origin(self):self.assertEqual(self.req('/api/reset',{},origin='https://evil.example')[0],400)
    def test_profile(self):
        self.assertEqual(self.req('/api/profile',{'serial':self.s,'name':'Test','profile':{'minimum_gold':4000000}})[0],200)
        self.assertEqual(self.c.profile(self.s)['minimum_gold'],4000000);self.assertEqual(self.c.names[self.s],'Test')
        self.assertEqual(self.req('/api/profile',{'serial':self.s,'profile':{'minimum_gold':-1}})[0],400)
    def test_worker(self):
        self.assertEqual(self.req('/api/action',{'serial':self.s,'action':'start'})[0],200)
        p=self.c.procs[self.s]; self.c.action(self.s,'start');self.assertIs(self.c.procs[self.s],p)
        end=time.monotonic()+2
        while self.c.states[self.s]['state']!='home' and time.monotonic()<end:time.sleep(.02)
        self.assertEqual(self.c.states[self.s]['storage']['gold'],123)
        self.c.action(self.s,'pause');self.assertTrue((self.c.ctl(self.s)/'pause').exists())
        self.c.action(self.s,'resume');self.assertFalse((self.c.ctl(self.s)/'pause').exists())
        self.assertEqual(self.req('/api/profile',{'serial':self.s,'profile':{'minimum_gold':3}})[0],400)
        self.c.action(self.s,'stop');p.wait(timeout=2)
    def test_pending(self):
        self.c.ctl(self.s).mkdir(parents=True);(self.c.ctl(self.s)/'purchase_pending').touch()
        self.assertEqual(self.req('/api/action',{'serial':self.s,'action':'start'})[0],400)
    def test_ledger_reset(self):
        from farmbot_stats import Ledger
        Ledger(self.c.stats_path(self.root,self.s)).apply('sample',{'loot_gold':100,'results_read':1,'walls':2})
        self.assertEqual(self.c.status()['accounts'][0]['current']['loot_gold'],100)
        self.assertEqual(self.req('/api/reset',{})[0],200)
        self.assertEqual(self.c.status()['accounts'][0]['current']['loot_gold'],0)
        self.assertEqual(self.c.status('Reset 1')['accounts'][0]['stats']['loot_gold'],100)
        self.assertEqual(self.c.status('Since installation')['accounts'][0]['stats']['walls'],2)
    def test_security(self):
        self.assertEqual(self.req('/api/desktop')[0],400);self.assertEqual(self.req('/api/input',{'kind':'key','key':'enter'})[0],400)
        self.assertEqual(self.req('/api/preview?serial=../../etc')[0],400)
    def test_assets(self):
        self.assertEqual(self.req('/',auth=False)[0],200);self.assertEqual(self.req('/app.js',auth=False)[0],200)
        self.assertEqual(self.req('/host.py',auth=False)[0],401)
if __name__=='__main__':unittest.main(verbosity=2)
