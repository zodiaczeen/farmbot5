import unittest,tempfile
from pathlib import Path
from unittest.mock import MagicMock,patch
import cv2,numpy as np
from reward_recovery import reward_action
from farmbot_worker import ProfileBot
from farmbot_heroes import references,find_heroes
ROOT=Path(__file__).resolve().parent
class Gui23Tests(unittest.TestCase):
    def test_last_pin_and_delivered_actual(self):
        for n,kind in [('reward_last_pin_actual.png','chest'),('reward_delivered_actual.png','continue')]:
            im=cv2.imread(str(ROOT/'regression_fixtures'/n));self.assertIsNotNone(im)
            self.assertEqual(reward_action(im)[0],kind)
    def test_continue_after_animation(self):
        b=ProfileBot.__new__(ProfileBot);b.reward_blocked=False;b.device=MagicMock();b.log=MagicMock()
        actions=[('chest',(960,450)),None,('chest',(960,450)),('continue',(960,800)),('continue',(960,800))]+[None]*5
        with patch('reward_recovery.reward_action',side_effect=actions),patch('astra_bot.Bot.snapshot',return_value='next'),patch('farmbot_worker.time.sleep') as sleep:
            self.assertEqual(b.handle_reward(None),'next')
        self.assertEqual(b.device.tap.call_count,3)
        self.assertEqual(b.device.tap.call_args.kwargs['reason'],'continue verified delivered reward');sleep.assert_any_call(2)
    def test_ninth_tap_and_continue(self):
        b=ProfileBot.__new__(ProfileBot);b.reward_blocked=False;b.device=MagicMock();b.log=MagicMock()
        actions=[('chest',(960,450))]*9+[('continue',(960,800))]*2+[None]*5
        with patch('reward_recovery.reward_action',side_effect=actions),patch('astra_bot.Bot.snapshot',return_value='next'),patch('farmbot_worker.time.sleep'):
            b.handle_reward(None)
        self.assertEqual(b.device.tap.call_count,10)
    def test_legacy_prince_and_champion_crops_ignore_pet_synthetic(self):
        rng=np.random.default_rng(101)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'astra';root.mkdir();(root/'templates').mkdir()
            frame=np.zeros((1080,1920,3),np.uint8)
            for name,x in [('minion.png',320),('champion.png',650)]:
                card=rng.integers(0,256,(100,80,3),dtype=np.uint8);cv2.imwrite(str(root.parent/name),card)
                changed=card.copy();changed[:34]=0;changed[73:]=255;frame[940:1040,x:x+80]=changed
            refs=references(root,'emulator-5554',{'hero_confidence':.89,'hero_refs':[]})
            self.assertEqual({h[0] for h in find_heroes(frame,refs)},{'Minion Prince','Royal Champion'})
    def test_missing_legacy_ref_is_not_invented(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(references(Path(d)/'astra','emulator-5554',{'hero_confidence':.89,'hero_refs':[]}),[])
if __name__=='__main__':unittest.main()
