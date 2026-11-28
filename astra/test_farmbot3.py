import unittest, tempfile, os, copy
from pathlib import Path
import numpy as np
import cv2
from farmbot_core import default_profile, validate_profile, apply_profile, worker_args, atomic_json, load_json
from farmbot_heroes import pet_free_crop, find_heroes, match_face, references

ROOT=Path(os.environ.get('FARMBOT_TEST_ENGINE',Path(__file__).resolve().parent))

class FarmBotTests(unittest.TestCase):
    def setUp(self):
        self.config={'deployment_point':[.1161,.4833],'minimum_combined_loot':1000000,'battle_seconds':120,'max_searches':30,'wall_minimums':{'emulator-5554':{'gold':4,'elixir':5}}}
        self.p=default_profile(self.config,{'emulator-5556':{'gold':3000000,'elixir':3000000}},'emulator-5556')
    def test_profiles_are_independent(self):
        p=copy.deepcopy(self.p); p['minimum_gold']=8000000
        config=apply_profile(self.config,'emulator-5556',p)
        self.assertEqual(config['wall_minimums']['emulator-5556']['gold'],8000000)
        self.assertEqual(config['wall_minimums']['emulator-5554']['gold'],4)
        self.assertNotIn('emulator-5556',self.config['wall_minimums'])
    def test_invalid_points_rejected(self):
        self.p['troop_points']=[[.5,.96]]
        with self.assertRaises(ValueError):validate_profile(self.p)
    def test_bounds(self):
        self.p['storage_interval']=11
        with self.assertRaises(ValueError):validate_profile(self.p)
    def test_spell_reference_path_rejected(self):
        self.p['spells']=[{'file':'../bad.png','name':'Rage','target':[.5,.4],'casts':2,'delay':0}]
        with self.assertRaises(ValueError):validate_profile(self.p)
    def test_worker_command_has_one_serial(self):
        args=worker_args('python',Path('C:/bot/astra'),'emulator-5556','a.json','control')
        self.assertEqual(args[args.index('--serial')+1],'emulator-5556');self.assertNotIn('emulator-5554',args)
    def test_profile_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'profile.json';atomic_json(path,self.p);self.assertEqual(load_json(path),self.p)
    def test_pet_change_does_not_change_crop(self):
        rng=np.random.default_rng(2); im=rng.integers(0,255,(50,46,3),dtype=np.uint8)
        changed=im.copy();changed[:21,:]=0
        np.testing.assert_array_equal(pet_free_crop(im),pet_free_crop(changed))
    def test_greyed_card_rejected(self):
        rng=np.random.default_rng(3);im=rng.integers(0,255,(35,40,3),dtype=np.uint8)
        frame=np.zeros((1080,1920,3),np.uint8); frame[980:1015,300:340]=cv2.cvtColor(cv2.cvtColor(im,cv2.COLOR_BGR2GRAY),cv2.COLOR_GRAY2BGR)
        self.assertIsNone(match_face(frame,im,.85))
    def test_observed_heroes(self):
        f=ROOT/'regression_fixtures'/'remaining_army.png'
        if not f.exists():self.skipTest('Existing v1.2 fixture unavailable')
        frame=cv2.imread(str(f));refs=references(ROOT,'emulator-5556',self.p)
        self.assertEqual({h[0] for h in find_heroes(frame,refs)}, {'Barbarian King','Archer Queen','Grand Warden','Dragon Duke'})

if __name__=='__main__':unittest.main()
