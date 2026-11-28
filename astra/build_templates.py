"""Reproduce exact template crops from visually inspected local ADB captures."""
import json
from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parent
HOME = 'emulator-5554_village_20261125_165428_666884.png'
HOME2 = 'emulator-5556_village_20261125_165430_029707.png'
WALL = 'emulator-5556_wall_selected_20261125_165603_473786.png'
GOLD = 'emulator-5556_wall_gold_preview_20261125_165627_277452.png'
ELIXIR = 'emulator-5556_wall_elixir_preview_20261125_165659_713069.png'
CROPS = {
    'builder_list_header': ('emulator-5556_builder_list_20261125_215317_923080.png', (1535, 15, 1790, 55)),
    'home_battle': (HOME, (42, 1011, 205, 1050)),
    'home_build': (HOME, (1740, 1009, 1859, 1049)),
    'builder_regular': (HOME2, (1727, 779, 1765, 816)),
    'builder_goblin': (HOME, (1719, 778, 1772, 816)),
    'wall_level15': (HOME, (632, 746, 662, 775)),
    'wall_level19': (HOME2, (487, 642, 518, 671)),
    'wall_label': (WALL, (778, 698, 890, 737)),
    'wall_gold_currency': (WALL, (1230, 761, 1258, 791)),
    'wall_elixir_currency': (WALL, (1441, 761, 1468, 791)),
    'wall_upgrade_label': (WALL, (1093, 876, 1249, 913)),
    'wall_confirm_header': (GOLD, (629, 52, 1047, 101)),
    'wall_confirm_gold': (GOLD, (1434, 934, 1487, 990)),
    'wall_confirm_elixir': (ELIXIR, (1434, 934, 1487, 990)),
    'wall_confirm_label': (GOLD, (1277, 884, 1414, 916)),
    'wall_time_none': (GOLD, (1565, 946, 1677, 984)),
    'wall_close': (GOLD, (1659, 46, 1735, 118)),
    'find_match_current': ('emulator-5554_battle_menu_settled_20261125_165752_317950.png', (157, 751, 433, 796)),
    'capacity_max': ('emulator-5554_gold_capacity_20261125_165452_939386.png', (1365, 98, 1430, 129)),
}


def main():
    output = ROOT / 'templates'
    output.mkdir(exist_ok=True)
    manifest = {}
    for name, (source, box) in CROPS.items():
        with Image.open(str(ROOT / 'captures' / source)) as frame:
            frame.crop(box).save(str(output / (name + '.png')))
        manifest[name] = {'source': 'captures/' + source, 'box': box}
    (output / 'provenance.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    print('Created {} exact PNG crops'.format(len(manifest)))


if __name__ == '__main__':
    main()
