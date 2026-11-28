"""Optional Chromium smoke test: simulated worker and ledger, no game inputs."""
from test_host import HostTests
from playwright.sync_api import sync_playwright
from pathlib import Path
import os

def main():
    t=HostTests();t.setUp()
    try:
        from farmbot_stats import Ledger
        for i,s in enumerate(t.c.serials):
            t.c.names[s]=('Account 1','Deepurock')[i];t.c.states[s]={'state':'demo / idle','storage':{'gold':21400000-i*3200000,'elixir':12600000-i*3100000,'gold_capacity':30000000,'elixir_capacity':30000000,'free_builders':2}}
            Ledger(t.c.stats_path(t.root,s)).apply('demo',{'loot_gold':42000000-i*4000000,'loot_elixir':36000000+i*5000000,'walls':17+i*8,'runtime_seconds':3600,'combat_seconds':1800,'combat_gold':42000000-i*4000000,'combat_elixir':36000000+i*5000000,'results_read':24})
            from PIL import Image,ImageDraw
            path=t.c.profile_path(s).parent/'preview.jpg';path.parent.mkdir(parents=True,exist_ok=True);im=Image.new('RGB',(640,360),'#15101e');d=ImageDraw.Draw(im);d.text((230,165),'DEMO / NO LIVE GAME',fill='white');im.save(path)
        with sync_playwright() as p:
            browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM','/usr/bin/chromium'),args=['--no-sandbox']);ctx=browser.new_context(viewport={'width':1240,'height':1100});page=ctx.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(t.base);page.locator('#token').fill(t.c.token);page.locator('#pairBtn').click();page.wait_for_selector('#cards .account');assert page.locator('#cards .account').count()==2
            out=os.environ.get('FB_SCREENSHOT_DIR');
            if out:page.screenshot(path=str(Path(out)/'FarmBot5_desktop_preview.png'),full_page=True)
            page.locator('[data-page=accounts]').click();page.locator('input[name=minimum_gold]').fill('4000000');page.locator('input[name=name]').fill('Demo changed');page.locator('#settings button').click();page.wait_for_timeout(700);assert t.c.profile(t.s)['minimum_gold']==4000000
            page.locator('[data-page=strategy]').click();page.locator('#board').click(position={'x':130,'y':150});page.locator('#saveStrategy').click();page.wait_for_timeout(700);assert len(t.c.profile(t.s)['troop_points'])==2
            page.locator('[data-page=analytics]').click();page.wait_for_selector('#stats .account');assert page.locator('#stats .account').count()==3
            page.set_viewport_size({'width':412,'height':850});page.locator('[data-page=overview]').click();page.wait_for_selector('#cards .account');page.wait_for_timeout(300);assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth+1');
            if out:page.screenshot(path=str(Path(out)/'FarmBot5_mobile_preview.png'),full_page=True)
            assert not errors,errors;print('Browser smoke test PASS: pairing, desktop and mobile layout, account editing, strategy save, analytics; no JS exceptions.')
            browser.close()
    finally:t.tearDown()
if __name__=='__main__':main()
