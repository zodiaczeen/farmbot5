"""Separate FarmBot profile worker. Reuses v2.2 without editing its source."""
import argparse
import logging
import subprocess
import time
import os
from pathlib import Path
import astra_bot as engine
from farmbot_core import apply_profile, atomic_json, load_json, validate_profile
from farmbot_heroes import references, find_heroes, match_face, find_siege_card
from policy import GuardFailure
from farmbot_stats import Ledger, stats_path, read_result, result_delta, wall_delta, combat_delta

ROOT=Path(__file__).resolve().parent

class StopRequested(KeyboardInterrupt): pass

class ProfileBot(engine.Bot):
    def __init__(self, config, instance, mode, logger):
        super().__init__(config,instance,mode,logger)
        self.profile=config['farmbot_profile']; self.controls=Path(config['farmbot_controls']); self.transaction_pending=False
        self.device.humanize=bool(self.profile.get('humanize_input', True))
        self._ld_window_titles = {(instance.get('device_window') or instance['window']).strip().lower()}
        original=self.device.command
        def controlled(*args,**kwargs):
            if (self.controls/'stop').exists() and not self.transaction_pending: raise StopRequested()
            return original(*args,**kwargs)
        self.device.command=controlled
        original_tap=self.device.tap
        def timed_tap(x,y,reason,delay=1.2):
            self._wait_for_human(abort_stale_frame=True)
            started=time.monotonic()
            result=original_tap(x,y,reason,delay)
            if reason=='confirm verified battle ending' and self.combat_start is not None and self.combat_end is None:self.combat_end=started
            return result
        self.device.tap=timed_tap
        original_hold=self.device.hold
        def guarded_hold(x,y,milliseconds=1500):
            self._wait_for_human(abort_stale_frame=True)
            return original_hold(x,y,milliseconds)
        self.device.hold=guarded_hold
        original_swipe=self.device.swipe_list
        def guarded_swipe(upwards=True,short=False):
            self._wait_for_human(abort_stale_frame=True)
            return original_swipe(upwards,short)
        self.device.swipe_list=guarded_swipe
        self.ledger=Ledger(stats_path(ROOT,instance['serial'])); self.stats_battle=0; self.stats_result_seen=False; self.stats_wall_event=0
        self.combat_start=None;self.combat_end=None;self.resume_initial=True;self.reward_blocked=False
        self.runtime_mark=time.monotonic(); self.runtime_seq=0; self.preview_mark=0.0; self.connection_seq=0
        self.refs=references(ROOT,instance['serial'],self.profile) if self.profile['improved_heroes'] else []
        self.log.info('FarmBot GUI 2.4.18 profile loaded; face references: %s', sorted({r[0] for r in self.refs}))
        if self.profile['improved_heroes']:
            for hero,asset in (('Minion Prince','minion.png'),('Royal Champion','champion.png')):
                if not any(r[0]==hero for r in self.refs):
                    self.log.warning('No reference for %s; add %s or calibrate a face in Deployment & heroes',hero,asset)

    def checkpoint_runtime(self,force=False):
        if self.mode!='run':return
        now=time.monotonic();elapsed=int(now-self.runtime_mark)
        if elapsed>=30 or (force and elapsed>0):
            if self.record_stats(('runtime',self.runtime_seq),{'runtime_seconds':elapsed}):
                self.runtime_seq+=1;self.runtime_mark+=elapsed

    def _check_local_pc_human_input(self):
        """Detect direct mouse/touch clicks on this emulator's LDPlayer window on the PC."""
        if os.name != 'nt' or getattr(self, 'controls', None) is None:
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32
            if not (user32.GetAsyncKeyState(0x01) & 0x8000):
                return
            fg = user32.GetForegroundWindow()
            if not fg:
                return
            length = user32.GetWindowTextLengthW(fg)
            if length <= 0 or length > 64:
                return
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(fg, buf, length + 1)
            title = buf.value.strip().lower()
            if title in getattr(self, '_ld_window_titles', set()):
                hold_file = self.controls / 'human_hold'
                atomic_json(hold_file, round(time.time() + 10.0, 3))
        except Exception:
            pass

    def _human_hold_remaining(self):
        controls = getattr(self, 'controls', None)
        if controls is None:
            return 0.0
        self._check_local_pc_human_input()
        hold_file = controls / 'human_hold'
        if not hold_file.is_file():
            return 0.0
        try:
            until = float(hold_file.read_text(encoding='utf-8').strip())
        except (OSError, ValueError):
            return 0.0
        return max(0.0, until - time.time())

    def _wait_for_human(self, abort_stale_frame=False):
        """Hold bot execution immediately whenever human touch/mouse activity is detected."""
        if getattr(self, 'transaction_pending', False):
            return False
        controls = getattr(self, 'controls', None)
        if controls is None:
            return False
        rem = self._human_hold_remaining()
        if rem <= 0:
            return False
        self.log.info('Human interaction detected; holding bot (%.1fs remaining)', rem)
        super().status('paused_human', hold_remaining=round(rem, 1))
        last_status = time.monotonic()
        while True:
            if (controls / 'stop').exists():
                raise StopRequested()
            rem = self._human_hold_remaining()
            if rem <= 0:
                break
            if time.monotonic() - last_status >= 2.0:
                super().status('paused_human', hold_remaining=round(rem, 1))
                last_status = time.monotonic()
            time.sleep(0.2)
        self.reward_blocked = False
        self.combat_start = None
        self.combat_end = None
        super().status('resuming_after_human')
        self.log.info('Human interaction finished; re-evaluating game state')
        if abort_stale_frame:
            raise GuardFailure('Human interaction cleared; re-evaluate current screen')
        return True

    def _sleep(self, seconds):
        return self._interruptible_sleep(seconds)

    def _interruptible_sleep(self, seconds, check_pause=False):
        controls = getattr(self, 'controls', None)
        if controls is None:
            time.sleep(seconds)
            return
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if (controls/'stop').exists() and not getattr(self, 'transaction_pending', False):
                raise StopRequested()
            if check_pause and (controls/'pause').exists():
                return
            self._wait_for_human(abort_stale_frame=False)
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.2, remaining))

    def _pc_is_online(self, timeout=1.5):
        """Fast TCP probe to reliable HTTP/HTTPS and DNS endpoints (works on mobile hotspots & campus Wi-Fi)."""
        import socket
        probes = (
            ('connectivitycheck.gstatic.com', 80),
            ('www.google.com', 443),
            ('cloudflare.com', 443),
            ('1.1.1.1', 80),
            ('1.1.1.1', 443),
            ('8.8.8.8', 53),
        )
        for host, port in probes:
            sock = None
            try:
                sock = socket.create_connection((host, port), timeout=timeout)
                return True
            except OSError:
                continue
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        return False

    def _wait_for_internet(self):
        """Wait automatically while PC has no internet; resume the instant it returns."""
        if self._pc_is_online():
            return False
        self.log.warning('PC internet offline; waiting automatically to reconnect and tap Try Again')
        super().status('waiting_internet', reason='No internet connection; will auto-resume when online')
        last_status = time.monotonic()
        while not self._pc_is_online():
            self._interruptible_sleep(2.0)
            self.checkpoint_runtime()
            if time.monotonic() - last_status >= 15.0:
                super().status('waiting_internet', reason='Still waiting for internet; will auto-resume when online')
                last_status = time.monotonic()
        self.log.info('PC internet restored; resuming automatically')
        return True

    def snapshot(self,label=None):
        from game_connection import connection_dialog
        import cv2
        frame=super().snapshot(label)
        now=time.monotonic()
        if now-self.preview_mark>=0.45:
            self.preview_mark=now
            # Reuse worker capture; do not launch another ADB call from the GUI.
            try:
                path=self.controls.parent/'preview.jpg'
                temp=path.with_name(f'preview.{os.getpid()}.tmp')
                ok,data=cv2.imencode('.jpg',cv2.resize(frame,(1280,720)),[cv2.IMWRITE_JPEG_QUALITY,80])
                if ok:
                    temp.write_bytes(data.tobytes())
                    for attempt in range(3):
                        try:
                            os.replace(str(temp),str(path))
                            break
                        except PermissionError:
                            if attempt==2:
                                try:temp.unlink()
                                except OSError:pass
                            else:
                                time.sleep(0.02)
            except OSError:pass
        self.checkpoint_runtime()
        if self.mode!='run' or label=='failure':return frame
        action=connection_dialog(frame)
        if not action:
            if label=='loot_results' or self.transaction_pending:return frame
            return self.handle_reward(frame)
        if self.transaction_pending:raise GuardFailure('Connection lost during wall purchase; inspect balance before retry')
        if not getattr(self,'profile',{}).get('recovery',True):
            raise GuardFailure('Connection dialog detected with automatic recovery disabled')
        self.combat_start=None;self.combat_end=None  # interrupted combat has unknown duration
        attempt=0
        while action:
            kind,point=action
            attempt+=1;self.connection_seq+=1
            waited_offline=False
            if kind in ('connection_error','connection_lost') or not self._pc_is_online():
                waited_offline=self._wait_for_internet()
            if kind=='other_device':
                msg='Another device connected; auto-reloading village'
            elif kind=='inactivity':
                msg='Inactivity popup detected; reloading game'
            else:
                msg='Internet restored; tapping Try Again' if waited_offline else 'Connection dialog detected; tapping Try Again'
            self.log.warning('%s (kind=%s attempt=%s)',msg,kind,attempt)
            super().status('game_reconnecting',attempt=attempt,kind=kind,reason=msg)
            if not waited_offline:
                if kind=='other_device':
                    self._interruptible_sleep(min(60,5*3**min(attempt-1,3)))
                elif attempt>1:
                    self._interruptible_sleep(min(30,3*2**min(attempt-2,4)))
            frame=super().snapshot();action=connection_dialog(frame)
            if action:
                kind,point=action
                if kind in ('connection_error','connection_lost') and not self._pc_is_online():
                    continue
                if kind=='other_device':
                    tap_reason='reload village after other device connected'
                elif kind=='inactivity':
                    tap_reason='reload verified inactive game'
                else:
                    tap_reason='retry verified game connection'
                self.device.tap(*point,reason=tap_reason,delay=5)
                frame=super().snapshot();action=connection_dialog(frame)
            self.checkpoint_runtime()
        # Discard the interrupted operation. Outer state-aware recovery rechecks UI.
        raise GuardFailure('Game connection dialog cleared; re-evaluate current screen')

    def handle_reward(self,frame):
        from reward_recovery import reward_action
        action=reward_action(frame)
        if not action:
            self.reward_blocked=False
            return frame
        if getattr(self,'reward_blocked',False):
            raise GuardFailure('Reward screen still present after bounded attempts; inspect manually')

        def settle(frame,action):
            # The chest may briefly disappear during the opening animation.
            for _ in range(4):
                if action:return frame,action
                time.sleep(.5)
                frame=super(ProfileBot,self).snapshot()
                action=reward_action(frame)
            return frame,action

        if action[0]=='ldplayer_promo':
            for _ in range(3):
                if not action or action[0]!='ldplayer_promo':break
                self.device.tap(*action[1],reason='dismiss LDPlayer Top-Up promotion popup',delay=1.2)
                frame=super().snapshot('reward_after_ldplayer_promo');action=reward_action(frame)
            if not action:
                self.reward_blocked=False
                return frame
        if action[0] in ('items_okay', 'items_next'):
            for _ in range(8):
                if not action or action[0] not in ('items_okay', 'items_next'):break
                reason = 'dismiss verified Items Delivered OKAY popup' if action[0]=='items_okay' else 'advance verified Items Delivered carousel'
                self.device.tap(*action[1],reason=reason,delay=1.2)
                frame=super().snapshot('reward_after_items_okay');action=reward_action(frame)
            if not action:
                self.reward_blocked=False
                return frame
        if action[0]=='claim':
            found=self.result(frame)
            if found and not self.stats_result_seen:self.account_result(frame,found)
            self.device.tap(*action[1],reason='claim verified free reward',delay=.5)
            frame=super().snapshot('reward_after_claim');action=reward_action(frame)
            frame,action=settle(frame,action)
        for _ in range(9):
            if not action or action[0]!='chest':break
            self.device.tap(*action[1],reason='open verified reward chest',delay=.5)
            frame=super().snapshot();action=reward_action(frame)
            frame,action=settle(frame,action)
        if action and action[0]=='continue':
            self._interruptible_sleep(2)
            frame=super().snapshot('reward_before_continue');action=reward_action(frame)
            if action and action[0]=='continue':
                self.device.tap(*action[1],reason='continue verified delivered reward',delay=.5)
                frame=super().snapshot('reward_after_continue');action=reward_action(frame)
                frame,action=settle(frame,action)
        if action:
            self.reward_blocked=True
            self.log.warning('Reward still present after bounded attempts; waiting for manual resolution')
            raise GuardFailure('Reward screen did not clear')
        return frame

    def run(self,cycles):
        if self.mode in ('run','test-wall') and (self.controls/'purchase_pending').exists():
            raise GuardFailure('Unverified wall purchase from earlier worker; inspect balances before clearing purchase_pending')
        try:return super().run(cycles)
        finally:self.checkpoint_runtime(force=True)

    def reconcile(self):
        """Resume from a verified game state, never assume the pause screen survived."""
        if self.transaction_pending:raise GuardFailure('Unverified purchase; manual inspection required')
        self.status('resume_check')
        try:
            frame=self.snapshot('resume_check')
        except GuardFailure as exc:
            msg = str(exc)
            if 'Game connection dialog cleared' in msg or 'Human interaction cleared' in msg:
                self.log.info('Resume check interrupted (%s); entering state-aware recovery', msg)
                self.recover_battle(None, 'search')
                return
            raise
        if self.vision.home(frame):return
        # Existing recovery recognizes scout, battle, confirmation, results and matchmaking.
        # An interrupted active battle is finished safely rather than redeploying blindly.
        if self.stats_result_seen:
            state,_=self.observe_game(frame)
            # Unknown frames and result screens must keep the current accounting key.
            if state in ('scout','battle','confirmation','menu','match_confirmation'):
                self.stats_battle+=1;self.stats_result_seen=False
        self.recover_battle(None,'search')

    def home_storage(self, live_capacities=True):
        while True:
            try:
                return super().home_storage(live_capacities=live_capacities)
            except GuardFailure as exc:
                msg = str(exc)
                if not self.transaction_pending and ('Human interaction cleared' in msg or 'Game connection dialog cleared' in msg):
                    self.log.info('Storage check interrupted (%s); reconciling and retrying', msg)
                    self.reconcile()
                    continue
                raise

    def _home_storage_once(self,live_capacities=True):
        if self.mode=='run' and not self.wall_session:
            if getattr(self,'resume_initial',False):
                self.reconcile();self.resume_initial=False
            else:
                # Storage is not always the current screen, especially after a manual
                # action or a connection interruption between attacks.
                frame=self.snapshot()
                if not self.vision.home(frame):
                    self.log.info('Storage precheck: not home; scanning current game state')
                    self.reconcile()
            self.maybe_collect_resources()
        return super()._home_storage_once(live_capacities)

    def _receipt_path(self):
        controls = getattr(self, 'controls', None)
        return (controls / 'last_result_receipt.json') if controls is not None else None

    def _clear_result_receipt(self):
        try:
            ledger = getattr(self, 'ledger', None)
            if ledger is not None and hasattr(ledger, 'clear_receipt'):
                ledger.clear_receipt()
        except Exception:
            pass
        p = self._receipt_path()
        if p is not None:
            try:
                p.unlink()
            except OSError:
                pass

    def _matches_result_receipt(self, loot, bonus):
        p = self._receipt_path()
        if p is None or not p.is_file() or loot is None:
            return False
        try:
            import json
            saved = json.loads(p.read_text(encoding='utf-8'))
            return (saved.get('loot') == list(loot)
                    and saved.get('bonus') == (list(bonus) if bonus is not None else None))
        except Exception:
            return False

    def _save_result_receipt(self, loot, bonus):
        p = self._receipt_path()
        if p is None or loot is None:
            return
        try:
            import json
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({
                'loot': list(loot),
                'bonus': list(bonus) if bonus is not None else None,
                'saved_at': time.time(),
            }), encoding='utf-8')
        except OSError:
            pass

    def pause_boundary(self,storage):
        if not (self.controls/'pause').exists():return None
        super().status('paused_by_user')
        while (self.controls/'pause').exists():
            if (self.controls/'stop').exists():raise StopRequested()
            time.sleep(.25)
        if (self.controls/'stop').exists():raise StopRequested()
        self.reward_blocked=False
        self.reconcile()
        if storage is None:
            return None
        # Resume may follow manual gameplay, spending or a changed builder count.
        return self.home_storage()

    def result(self,image):
        observed=time.monotonic()
        found=super().result(image)
        if found and getattr(self,'combat_start',None) is not None and self.combat_end is None:
            self.combat_end=observed
        return found

    def combat_duration(self):
        if self.combat_start is None or self.combat_end is None:return None
        return max(1,round(self.combat_end-self.combat_start))

    def record_stats(self,key,delta,receipt=None):
        self._last_stats_deduped=False
        try:
            if self.ledger.apply(key,delta,receipt=receipt):
                self.log.info('STATISTICS %s',delta)
                return True
            self._last_stats_deduped=True
            return False
        except Exception as exc:
            self.log.warning('Statistics not saved: %s',exc)
            return False

    def account_result(self,frame,found):
        from result_settle import settled_result
        def sample():
            # Raw capture: do not trigger reward claiming recursively during accounting.
            fresh=engine.Bot.snapshot(self)
            return fresh,self.result(fresh)
        loot,bonus,evidence,reason=settled_result(frame,found,sample,read_result)
        if loot is not None and self._matches_result_receipt(loot,bonus):
            self.log.info('Result already accounted in prior worker session; skipping duplicate ledger write')
            self.stats_result_seen=True
            return
        if loot is None:self.log.warning('Result loot not verified; excluded from totals: %s',reason)
        elif bonus is None:self.log.warning('League bonus not verified; excluded from totals: %s',reason)
        delta=result_delta(loot,bonus)
        delta.update(combat_delta(loot,bonus,self.combat_duration()))
        import json as _json
        receipt_key = _json.dumps({'loot': list(loot), 'bonus': list(bonus) if bonus is not None else None}, sort_keys=True) if loot is not None else None
        applied = self.record_stats(('battle',self.stats_battle),delta,receipt=receipt_key)
        if receipt_key is not None and not applied and getattr(self,'_last_stats_deduped',False) is True:
            # Deduplicated atomically inside SQLite transaction (e.g. crash right after prior commit).
            self.log.info('Result deduplicated atomically by SQLite receipt; skipping duplicate write')
            self.stats_result_seen=True
            return
        self.stats_result_seen=bool(applied)
        if self.stats_result_seen and loot is not None:
            self._save_result_receipt(loot,bonus)
            self._record_highlight(evidence,loot,bonus)
        # GUI247 error-only captures
        if loot is None or bonus is None or not self.stats_result_seen:
            from capture_policy import save_error_frame
            save_error_frame(self,evidence,'loot_results_unverified')

    def _record_highlight(self,frame,loot,bonus):
        """Keep top-5 biggest loot raids per account as compact JPEGs (<500 KB total)."""
        try:
            import cv2
            if frame is None or not hasattr(frame,'shape'): return
            gold,elixir,dark=int(loot[0]),int(loot[1]),int(loot[2])
            total=gold+elixir
            if total<500000: return
            serial=self.instance['serial']
            hdir=ROOT/'best_raids'/serial
            hdir.mkdir(parents=True,exist_ok=True)
            index_path=hdir/'highlights.json'
            entries=load_json(index_path,[]) if index_path.exists() else []
            if len(entries)>=5 and total<=min(int(e.get('total',0)) for e in entries):
                return
            fname=f'raid_{int(time.time())}_{total}.jpg'
            thumb=cv2.resize(frame,(960,540),interpolation=cv2.INTER_AREA)
            cv2.imwrite(str(hdir/fname),thumb,[int(cv2.IMWRITE_JPEG_QUALITY),78])
            entries.append({
                'file':fname,
                'time':round(time.time(),2),
                'gold':gold,'elixir':elixir,'dark_elixir':dark,
                'total':total,
                'bonus_gold':int(bonus[0]) if bonus else 0,
                'bonus_elixir':int(bonus[1]) if bonus else 0,
            })
            entries.sort(key=lambda e:int(e.get('total',0)),reverse=True)
            keep,evict=entries[:5],entries[5:]
            for old in evict:
                try:(hdir/old['file']).unlink()
                except OSError:pass
            atomic_json(index_path,keep)
        except Exception as exc:
            self.log.warning('Best-raid highlight save failed: %s',exc)

    def maybe_collect_resources(self):
        """Optionally tap verified collector bubbles (colored icon inside white/cream pill) on home every 30m."""
        if not self.profile.get('auto_collect'): return
        now=time.monotonic()
        if now-getattr(self,'_last_collect_at',-float('inf'))<1800: return
        try:
            import cv2, numpy as np
            taps=0
            tapped=[]
            for _ in range(6):
                frame=self.snapshot()
                if not self.vision.home(frame): break
                roi=frame[190:700,360:1560]
                hsv=cv2.cvtColor(roi,cv2.COLOR_BGR2HSV)
                gold_m=cv2.inRange(hsv,(20,175,200),(34,255,255))
                elix_m=cv2.inRange(hsv,(142,140,185),(168,255,255))
                mask=cv2.bitwise_or(gold_m,elix_m)
                _,_,stats,centroids=cv2.connectedComponentsWithStats(mask)
                chosen=None
                for i in range(1,len(stats)):
                    x,y,w,h,area=stats[i]
                    if not (16<=w<=48 and 16<=h<=48 and 0.7<=w/max(1,h)<=1.4 and area>=160): continue
                    # Require Clash's white/cream circular bubble ring around the colored resource icon.
                    # Rejects plain solid yellow/magenta circles, buildings, or scenery!
                    rx1,ry1=max(0,x-14),max(0,y-14)
                    rx2,ry2=min(hsv.shape[1],x+w+14),min(hsv.shape[0],y+h+14)
                    ring=hsv[ry1:ry2,rx1:rx2]
                    white_pill=float(np.mean((ring[:,:,1]<=50)&(ring[:,:,2]>=205)))
                    if not (0.20<=white_pill<=0.78): continue
                    cx,cy=int(centroids[i][0])+360,int(centroids[i][1])+190
                    if any((cx-px)**2+(cy-py)**2<55**2 for px,py in tapped): continue
                    chosen=(cx,cy)
                    break
                if chosen is None: break
                tapped.append(chosen)
                self.device.tap(chosen[0],chosen[1],'collect home resource bubble',0.45)
                taps+=1
            self._last_collect_at=now
            if taps: self.log.info('Auto-collected %d resource bubble(s)',taps)
        except Exception as exc:
            self.log.debug('Auto-collect skipped: %s',exc)

    def handle_event_reward(self,frame=None):
        """Detect seasonal 'Pick a Reward!' popup (30%/75%/100%) and always tap a Thumbs Up card (random tie-break)."""
        try:
            from event_reward import detect_event_reward
        except Exception:
            return False
        cur = frame if frame is not None else self.snapshot()
        info = detect_event_reward(cur)
        if not info:
            return False
        # Wait briefly so any drop-in flash animation on the 3 cards settles before reading thumbs-up badges.
        time.sleep(0.45)
        fresh = self.snapshot()
        info2 = detect_event_reward(fresh)
        if not info2:
            return True
        if not info2.get('has_thumbs_up'):
            time.sleep(0.45)
            fresh2 = self.snapshot()
            info3 = detect_event_reward(fresh2)
            if not info3:
                return True
            info2 = info3
        idx = info2['chosen_index']
        tx, ty = info2['chosen_point']
        thumbs_1b = [i + 1 for i in info2['thumbs_up']]
        self.log.info('EVENT REWARD popup: thumbs_up=%s scores=%s -> picking card %d at (%d,%d)',
                      thumbs_1b, info2['scores'], idx + 1, tx, ty)
        self.status('event_reward', card=idx + 1, thumbs_up=thumbs_1b)
        self.device.tap(tx, ty, f'pick event reward card {idx + 1} (thumbs_up={thumbs_1b})', 0.65)
        return True

    def observe_game(self,frame):
        """Classify the current frame; an unavailable detector must not mask later states."""
        from battle_dialog import confirmation_point
        from event_reward import detect_event_reward
        detectors=(
            ('event_reward',lambda:detect_event_reward(frame)),
            ('result',lambda:self.result(frame)),
            ('welcome_back',lambda:self.vision.welcome_back(frame)),
            ('home',lambda:self.vision.home(frame)),
            ('matchmaking_error',lambda:self.vision.matchmaking_unavailable(frame)),
            ('confirmation',lambda:confirmation_point(frame)),
            ('scout',lambda:self.scout(frame)),
            ('battle',lambda:self.match_any(frame,['endbattle.png','surrender.png'],(0,500,450,1030),.92)),
            ('menu',lambda:self.match_any(frame,['find_match_current','findmatch.png'],(0,650,600,950))),
            ('match_confirmation',lambda:self.vision.match(frame,'greenattack.png',(300,450,1900,1080),.93)),
        )
        for state,detector in detectors:
            try:
                found=detector()
                if found:return state,found
            except Exception as exc:
                self.log.debug('State detector %s unavailable: %s',state,exc)
        return 'unknown',None

    def leave_result(self,frame,found):
        """Account from the recognized frame. Missing telemetry never blocks navigation."""
        if not self.stats_result_seen:
            try:self.account_result(frame,found)
            except Exception as exc:
                self.log.warning('Result accounting failed; continuing recovery: %s',exc)
                from capture_policy import save_error_frame
                save_error_frame(self,frame,'loot_results_accounting_error')
        # OCR/database work can take time. Revalidate the control before input.
        fresh=self.snapshot()
        control=self.result(fresh)
        if not control:
            self.log.info('Result changed or not reverified; rescan current game state')
            return False
        super().tap_match(control,'return home',3)
        return True

    def exit_step(self,frame,state,control):
        """At most one verified exit action, followed by a new state observation."""
        if state=='event_reward':return self.handle_event_reward(frame)
        if state=='result':return self.leave_result(frame,control)
        if state=='welcome_back':
            super().tap_match(control,'dismiss welcome back defense summary',2.0)
            return True
        if state=='matchmaking_error':
            super().tap_match(control,'return home from matchmaking unavailable',2.5)
            return True
        if state=='confirmation':
            self.device.tap(*control,reason='confirm verified battle ending',delay=2)
            return True
        if state in ('battle','scout'):
            end=control if state=='battle' else self.match_any(frame,['endbattle.png','surrender.png'],(0,500,450,1030),.92)
            if end:
                super().tap_match(end,'end battle',1.5)
                return True
        return False

    def return_home(self,from_scout=False):
        self.status('return_home')
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            frame=self.snapshot();state,control=self.observe_game(frame)
            self.log.debug('Return-home observed state: %s',state)
            if state=='home':
                self._clear_result_receipt()
                self.snapshot('returned_home')
                return
            if state not in ('event_reward','result','matchmaking_error','confirmation','battle','scout') or not self.exit_step(frame,state,control):self._interruptible_sleep(1)
        raise GuardFailure('Return-home state scan timed out; re-enter recovery')

    def status(self,state,**details):
        super().status(state,**details)
        self.checkpoint_runtime()
        if state=='before_battle':
            self._clear_result_receipt()
            self.stats_battle+=1;self.stats_result_seen=False;self.combat_start=None;self.combat_end=None
        elif state=='home':
            self._clear_result_receipt()
        elif state=='cycle_complete' and not self.stats_result_seen:
            delta=result_delta(None,None);delta.update(combat_delta(None,None,self.combat_duration()))
            self.stats_result_seen=self.record_stats(('battle',self.stats_battle),delta)
        elif state in ('wall_upgraded','wall_batch_upgraded'):
            self.stats_wall_event+=1
            try:self.record_stats(('wall',self.stats_wall_event),wall_delta(state,details))
            except Exception as exc:self.log.warning('Wall statistics event rejected: %s',exc)
        if state in ('confirm_wall','confirm_wall_batch'):
            if (self.controls/'stop').exists(): raise StopRequested()
            (self.controls/'purchase_pending').write_text('Inspect wall purchase before resuming',encoding='utf-8')
            self.transaction_pending=True
        elif state in ('wall_upgraded','wall_batch_upgraded'):
            self.transaction_pending=False
            try:(self.controls/'purchase_pending').unlink()
            except FileNotFoundError:pass

    def recover_battle(self,resource,phase):
        if not self.profile['recovery']:
            raise GuardFailure('Battle recovery disabled in this profile; inspect current screen')
        if self.transaction_pending:raise GuardFailure('Unverified purchase; manual inspection required')
        attempt=0
        last_unknown_frame=None
        static_unknown_since=None
        # F3: Require battle/result evidence (or confirmed deployment) before crediting a raid as completed.
        completed=(phase=='return') or (getattr(self,'combat_start',None) is not None) or bool(getattr(self,'stats_result_seen',False))
        while True:
            controls = getattr(self, 'controls', None)
            if controls is not None and (controls / 'pause').exists():
                super().status('paused_by_user')
                while (controls / 'pause').exists():
                    if (controls / 'stop').exists():
                        raise StopRequested()
                    time.sleep(.25)
                if (controls / 'stop').exists():
                    raise StopRequested()
                self.reward_blocked = False
            attempt+=1
            try:
                self.device.connected()
                frame=self.snapshot('battle_recovery' if attempt==1 or attempt%6==0 else None)
                state,control=self.observe_game(frame)
                self.log.info('Recovery %s: observed=%s (previous phase=%s)',attempt,state,phase)
                if state=='home':
                    self._clear_result_receipt()
                    self.ensure_storage_home(frame)
                    return 'completed' if completed else 'retry'
                if state in ('event_reward','result','welcome_back','matchmaking_error','confirmation','battle'):
                    if state in ('event_reward','result','confirmation','battle'):
                        completed=True
                    self.exit_step(frame,state,control)
                elif state=='scout':
                    self._clear_result_receipt()
                    if not self.find_opponent(resource,resume=True):return 'retry'
                    phase='deploy'
                    self.deploy()
                    completed=True
                    phase='return'
                elif state=='menu':
                    super().tap_match(control,'recover matchmaking menu',2)
                    phase='search';completed=False
                elif state=='match_confirmation':
                    super().tap_match(control,'recover matchmaking confirmation',2)
                    phase='search';completed=False
                else:
                    self.log.warning('Recovery: no verified control on current frame')
                if state == 'unknown' and hasattr(frame, 'shape') and hasattr(frame, 'astype'):
                    try:
                        import numpy as _np
                        small = frame[::8, ::8].astype(_np.int16)
                        if last_unknown_frame is not None and last_unknown_frame.shape == small.shape and float(_np.abs(small - last_unknown_frame).mean()) < 1.0:
                            if static_unknown_since is None:
                                static_unknown_since = time.monotonic()
                        else:
                            last_unknown_frame = small
                            static_unknown_since = time.monotonic()
                    except Exception:
                        pass
                else:
                    last_unknown_frame = None
                    static_unknown_since = None
            except Exception as exc:
                self.log.warning('Battle recovery attempt rejected: %s',exc,exc_info=True)
            if attempt%6==0:
                if self._wait_for_internet():
                    continue
                # If Clash of Clans crashed OR was backgrounded by LDPlayer launcher/ads, bring it back to front.
                try:
                    # pidof returns 1 for an absent process. Keep other failures visible to ADB.
                    pid_out=self.device.command('shell','pidof com.supercell.clashofclans || [ "$?" -eq 1 ]')
                    need_launch = not pid_out.strip()
                    if not need_launch:
                        focus = self.device.command('shell', 'dumpsys window | grep -E "mCurrentFocus|mFocusedApp" || true')
                        if isinstance(focus, bytes):
                            focus = focus.decode('utf-8', errors='replace')
                        focus_low = str(focus or '').lower()
                        # Dismiss verified Android ANR popups safely without touching lock screen / shade
                        if any(tok in focus_low for tok in ('application not responding', 'not responding', 'apperrordialog')):
                            self.log.warning('Android ANR dialog detected (%s); dismissing safely before relaunch', focus.strip()[:140])
                            super().status('game_reconnecting', attempt=attempt, kind='anr_dismiss', reason='Android ANR popup detected; dismissing safely')
                            try:
                                self.device.command('shell', 'am', 'broadcast', '-a', 'android.intent.action.CLOSE_SYSTEM_DIALOGS')
                                self.device.command('shell', 'input', 'keyevent', 'KEYCODE_DPAD_DOWN')
                                self.device.command('shell', 'input', 'keyevent', 'KEYCODE_ENTER')
                                self._interruptible_sleep(2)
                            except Exception:
                                pass
                            need_launch = True
                        else:
                            # Refocus a verified launcher. System UI can also mean the
                            # lock screen or notification shade, which the user controls.
                            need_launch = any(package in focus_low for package in (
                                'com.android.launcher', 'com.ldmnq.launcher',
                                'com.ldmnq.ldlauncher', 'com.google.android.apps.nexuslauncher',
                            ))
                            # If Clash of Clans itself is in foreground but frozen pixel-identical on an
                            # unknown/loading splash screen for >=60s (18+ recovery attempts), force-restart it!
                            if (not need_launch and attempt >= 18 and 'com.supercell.clashofclans' in focus_low
                                    and static_unknown_since is not None and (time.monotonic() - static_unknown_since) >= 60.0):
                                self.log.warning('Clash of Clans frozen on static loading/unknown screen for %.0fs; force-restarting app', time.monotonic() - static_unknown_since)
                                super().status('game_reconnecting', attempt=attempt, kind='frozen_relaunch', reason='Clash of Clans frozen on loading screen; restarting app')
                                try:
                                    self.device.command('shell', 'am', 'force-stop', 'com.supercell.clashofclans')
                                    self._interruptible_sleep(2)
                                except Exception:
                                    pass
                                last_unknown_frame = None
                                static_unknown_since = None
                                need_launch = True
                    if need_launch:
                        self.log.warning('Clash of Clans not in foreground; launching/refocusing automatically')
                        super().status('game_reconnecting',attempt=attempt,kind='app_relaunch',reason='Clash of Clans closed or covered; relaunching')
                        self.device.command('shell','monkey','-p','com.supercell.clashofclans','-c','android.intent.category.LAUNCHER','1')
                        self._interruptible_sleep(8)
                        continue
                except (GuardFailure, OSError, subprocess.SubprocessError) as exc:
                    self.log.warning('Game relaunch check failed: %s', exc)
                self.status('battle_recovery_wait',attempts=attempt,reason='Rechecking current game state; no blind input')
                self._interruptible_sleep(10)
            else:self._interruptible_sleep(1)

    def upgrade_wall(self,storage):
        if not self.profile['wall_enabled'] and self.mode=='run':
            # Do not change storage policy or silently spend when disabled.
            raise GuardFailure('Automatic wall spending disabled; storage requires manual action')
        return super().upgrade_wall(storage)

    @staticmethod
    def xy(p): return int(1920*p[0]),int(1080*p[1])

    def deploy(self):
        # Same v2.2 verified deployment flow, extended only at deployment points,
        # portrait recognition and optional explicitly calibrated spell casts.
        from army_reader import troop_badges, hero_slots, has_health_bar
        self.status('deploy')
        if not self.scout(self.snapshot()): raise GuardFailure('Cannot deploy outside verified scouting screen')
        self.zoom_out()
        image=self.snapshot('deployment_start')
        troop_box=(0,820,1920,1080)
        slots=troop_badges(image)
        if not slots: raise GuardFailure('No visible counted troop cards recognized')
        deadline=time.monotonic()+self.config['battle_seconds']
        import random as _rand
        humanize=bool(self.profile.get('humanize_input',True))
        points=list(self.profile['troop_points'])
        if humanize and len(points)>1:
            if _rand.random()<0.5:
                points.reverse()
            shift=_rand.randrange(len(points))
            points=points[shift:]+points[:shift]
        holds=empty=0
        while holds<self.config['max_troop_holds']*max(2,len(slots)):
            image=self.snapshot()
            if self.result(image): return
            remaining=troop_badges(image)
            if not remaining:
                empty+=1
                if empty>=2: break
                time.sleep(.25); continue
            empty=0
            self.device.tap(*remaining[0],reason='select counted troop card',delay=.15)
            started=time.monotonic()
            self.device.hold(*self.xy(points[holds%len(points)]),milliseconds=2000)
            if self.combat_start is None:self.combat_start=started
            holds+=1
        else: raise GuardFailure('Troop deployment limit reached')
        image=self.snapshot('after_troops')
        if self.scout(image) or troop_badges(image): raise GuardFailure('Troop deployment not verified')
        siege=self.vision.match(image,self.config['siege'],troop_box,.75)
        if siege:
            self.tap_match(siege,'select siege',.15)
            self.device.tap(*self.xy(self.profile['siege_point']),'deploy siege',.4)
        else:
            cyan_siege=find_siege_card(image,troop_box)
            if cyan_siege:
                sx,sy,sscore=cyan_siege
                self.log.info('Universal siege card detected at (%d,%d) score=%.2f', sx, sy, sscore)
                self.device.tap(sx,sy,'select siege',.15)
                self.device.tap(*self.xy(self.profile['siege_point']),'deploy siege',.4)
        image=self.snapshot('before_heroes')
        if self.handle_event_reward(image):
            image=self.snapshot('before_heroes')
        hero_order = list(self.profile.get('hero_order') or [])
        order_rank = {h: idx for idx, h in enumerate(hero_order)}
        hero_delay = max(0.05, min(5.0, float(self.profile.get('hero_deploy_delay', 0.65))))
        if self.profile['improved_heroes']:
            heroes=list(find_heroes(image,self.refs))
            if order_rank:
                heroes.sort(key=lambda h: order_rank.get(h[0], 999))
            elif humanize and len(heroes)>1:
                _rand.shuffle(heroes)
            self.log.info('Pet-independent hero matches (order=%s, delay=%.2fs): %s',
                          [h[0] for h in heroes], hero_delay, [(h[0],round(h[-1],3)) for h in heroes])
            for idx_h, (hero,template,threshold,name,orig_x,_,_) in enumerate(heroes):
                image=self.snapshot()
                if self.result(image): return
                if self.handle_event_reward(image):
                    image=self.snapshot()
                    if self.result(image): return
                found=match_face(image,template,threshold)
                if not found:
                    # Retry once after a short settle in case an ability flash/popup transiently occluded the card
                    time.sleep(.35)
                    image=self.snapshot()
                    if self.result(image): return
                    if self.handle_event_reward(image):
                        image=self.snapshot()
                        if self.result(image): return
                    found=match_face(image,template,threshold)
                    if not found and orig_x is not None:
                        slot_box=(max(0,int(orig_x)-95),910,min(1920,int(orig_x)+95),1080)
                        found=match_face(image,template,max(.83,threshold-.04),box=slot_box)
                if not found:
                    self.log.warning('Hero not reverified: %s',hero); continue
                x,y,_=found
                tap_y=min(y,978)
                self.device.tap(x,tap_y,'select '+hero,.15)
                self.device.tap(*self.xy(self.profile['hero_point']),'deploy '+hero,hero_delay)
                after=self.snapshot()
                if self.result(after): return
                if self.profile['hero_abilities']:
                    active_hb = has_health_bar(after,x)
                    if not active_hb:
                        time.sleep(.45)
                        after=self.snapshot()
                        if self.result(after): return
                        active_hb = has_health_bar(after,x)
                    if active_hb:
                        self.device.tap(x,tap_y,'activate '+hero,.35)
                        chk=self.snapshot()
                        if self.result(chk): return
                        still_color = match_face(chk,template,max(.84,threshold-.04),box=(max(0,x-65),925,min(1920,x+65),1080))
                        if still_color and has_health_bar(chk,x):
                            self.log.info('Retrying activate %s (portrait still colored after first tap)',hero)
                            self.device.tap(x,tap_y,'retry activate '+hero,.25)
                    else:
                        self.log.warning('No verified active health bar for %s',hero)
        else:
            heroes=list(hero_slots(self.vision,image))
            for name in self.config['heroes']:
                try: icon=self.vision.match(image,name,troop_box,.72)
                except GuardFailure: continue
                if icon and not any(abs(icon.x-other.x)<65 for _,other in heroes): heroes.append((name,icon))
            if order_rank:
                legacy_alias = {
                    'farm_hero_king': 'Barbarian King', 'king.png': 'Barbarian King',
                    'farm_hero_queen': 'Archer Queen', 'queen.png': 'Archer Queen',
                    'farm_hero_warden': 'Grand Warden', 'warden.png': 'Grand Warden',
                    'farm_hero_champion': 'Royal Champion', 'champion.png': 'Royal Champion',
                    'minion.png': 'Minion Prince',
                    'farm_hero_fourth': 'Dragon Duke', 'duke.png': 'Dragon Duke',
                }
                heroes.sort(key=lambda item: order_rank.get(legacy_alias.get(item[0], item[0]), 999))
            elif humanize and len(heroes)>1:
                _rand.shuffle(heroes)
            for name,_ in heroes:
                image=self.snapshot()
                if self.result(image): return
                icon=self.vision.match(image,name,troop_box,.84 if not name.endswith('.png') else .72)
                if not icon: continue
                tap_y=min(icon.y,978)
                self.device.tap(icon.x,tap_y,'select '+name,.15)
                self.device.tap(*self.xy(self.profile['hero_point']),'deploy '+name,hero_delay)
                after=self.snapshot()
                if self.result(after): return
                if self.profile['hero_abilities']:
                    active_hb = has_health_bar(after,icon.x)
                    if not active_hb:
                        time.sleep(.45)
                        after=self.snapshot()
                        if self.result(after): return
                        active_hb = has_health_bar(after,icon.x)
                    if active_hb:
                        self.device.tap(icon.x,tap_y,'activate '+name,.35)
        self.snapshot('after_heroes')
        if self.cast_spells(): return
        self.status('battle_wait',seconds=self.config['battle_seconds'])
        early_end=bool(self.profile.get('early_end_battle',False))
        want_de=bool(self.profile.get('minimum_dark_elixir')) or bool(getattr(self,'last_raid_dark_target',False))
        last_rem=None
        last_rem_at=time.monotonic()
        while time.monotonic()<deadline:
            frame=self.snapshot()
            if self.handle_event_reward(frame):
                continue
            if self.result(frame): return
            if early_end and self.combat_start is not None and (time.monotonic()-self.combat_start)>=12.0:
                rem=self.read_battle_remaining_loot(frame)
                rem_de=self.read_dark_elixir(frame) if want_de else None
                if rem is not None:
                    de_still_high = want_de and (rem_de is None or rem_de > 800)
                    if rem[0]+rem[1]<=80000 and not de_still_high:
                        self.log.info('Smart early-end battle: remaining loot low (%s, de=%s)',rem,rem_de)
                        self.status('early_end_battle',remaining_gold=rem[0],remaining_elixir=rem[1],remaining_dark=rem_de,reason='Remaining loot below threshold')
                        return
                    if want_de and rem_de is None:
                        # Dark Elixir OCR failed; never treat repeated unreadable DE as stalled loot.
                        last_rem=None
                        last_rem_at=time.monotonic()
                    else:
                        sig=(rem[0],rem[1],rem_de)
                        if sig==last_rem:
                            if time.monotonic()-last_rem_at>=9.0:
                                self.log.info('Smart early-end battle: loot stalled for 9s at %s',sig)
                                self.status('early_end_battle',remaining_gold=rem[0],remaining_elixir=rem[1],remaining_dark=rem_de,reason='Loot unchanged for 9s')
                                return
                        else:
                            last_rem=sig
                            last_rem_at=time.monotonic()
            self._interruptible_sleep(min(1.5,max(0,deadline-time.monotonic())))

    def cast_spells(self):
        import cv2, random as _rand
        humanize=bool(self.profile.get('humanize_input',True))
        for rule in self.profile['spells']:
            path=ROOT/'farmbot_profiles'/self.instance['serial']/'refs'/rule['file']
            template=cv2.imread(str(path)) if path.exists() else None
            if template is None:
                self.log.warning('Spell reference missing: %s',rule['name']); continue
            for _ in range(rule['casts']):
                if rule['delay']:
                    d=float(rule['delay'])*( _rand.uniform(0.84,1.22) if humanize else 1.0 )
                    self._interruptible_sleep(max(0.05,d))
                image=self.snapshot()
                if self.handle_event_reward(image):
                    image=self.snapshot()
                if self.result(image): return True
                found=match_face(image,template,.93,box=(0,910,1920,1080))
                if not found:
                    self.log.warning('Spell card not verified: %s',rule['name']); break
                x,y,_=found
                # Require a purple spell header in the vicinity of the matched icon.
                hsv=cv2.cvtColor(image[910:960,max(0,x-40):min(1920,x+40)],cv2.COLOR_BGR2HSV)
                mask=cv2.inRange(hsv,(112,70,45),(155,255,255))
                if (mask>0).mean()<.08:
                    self.log.warning('Not a verified spell card: %s',rule['name']); break
                self.device.tap(x,y,'select spell '+rule['name'],.15)
                tx,ty=rule['target'][0],rule['target'][1]
                if humanize:
                    tx=max(0.03,min(0.97,tx+_rand.uniform(-0.012,0.012)))
                    ty=max(0.06,min(0.76,ty+_rand.uniform(-0.012,0.012)))
                self.device.tap(*self.xy([tx,ty]),'cast '+rule['name'],.35)
        return False

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--serial',required=True)
    parser.add_argument('--profile',type=Path,required=True); parser.add_argument('--controls',type=Path,required=True)
    args=parser.parse_args()
    config=engine.load_config(ROOT/'config.json')
    instance=next((i for i in config['instances'] if i['serial']==args.serial),None)
    if not instance: parser.error('Unknown emulator serial')
    profile=validate_profile(load_json(args.profile)); config=apply_profile(config,args.serial,profile)
    config['farmbot_controls']=str(args.controls)
    engine.worker(config,instance,profile['mode'],profile['cycles'],ProfileBot)

if __name__=='__main__': main()
