"""Conservative template and OCR readers for the inspected 1920x1080 UI."""
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np
import pytesseract

from policy import GuardFailure

ROOT = Path(__file__).resolve().parent
Box = Tuple[int, int, int, int]


@dataclass(frozen=True)
class Match:
    x: int
    y: int
    score: float
    width: int
    height: int


class Vision:
    def __init__(self, tesseract: str):
        pytesseract.pytesseract.tesseract_cmd = tesseract
        self.cache = {}
        from digit_reader import DigitReader
        self.digits = DigitReader()

    @staticmethod
    def frame(data: bytes):
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if image is None or image.shape[:2] != (1080, 1920):
            raise GuardFailure('Requires a valid 1920x1080 emulator PNG; no guessed scaling')
        return image

    @staticmethod
    def crop(image, box: Box):
        x1, y1, x2, y2 = box
        if not (0 <= x1 < x2 <= image.shape[1] and 0 <= y1 < y2 <= image.shape[0]):
            raise GuardFailure('Invalid image region')
        return image[y1:y2, x1:x2]

    def template(self, name: str):
        if name not in self.cache:
            if Path(name).name != name:
                raise GuardFailure('Template name must not contain a path')
            # Existing assets are read directly, never copied or modified.
            path = ROOT.parent / name if name.endswith('.png') else ROOT / 'templates' / (name + '.png')
            image = cv2.imread(str(path))
            if image is None:
                raise GuardFailure('Missing template: {}'.format(path))
            self.cache[name] = image
        return self.cache[name]

    def match(self, image, name: str, box: Box = (0, 0, 1920, 1080),
              threshold: float = 0.90) -> Optional[Match]:
        template = self.template(name)
        search = self.crop(image, box)
        h, w = template.shape[:2]
        if h > search.shape[0] or w > search.shape[1]:
            return None
        result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, point = cv2.minMaxLoc(result)
        if not np.isfinite(score) or score < threshold:
            return None
        return Match(point[0] + box[0] + w // 2, point[1] + box[1] + h // 2, score, w, h)

    def candidates(self, image, name: str, box: Box, limit: int = 20):
        template = self.template(name)
        search = self.crop(image, box)
        h, w = template.shape[:2]
        if h > search.shape[0] or w > search.shape[1]:
            return []
        scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
        points = []
        for _ in range(limit):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if not np.isfinite(score) or score < 0.93:
                break
            points.append(Match(x + box[0] + w // 2, y + box[1] + h // 2, score, w, h))
            scores[max(0, y-h):y+h, max(0, x-w):x+w] = -1
        return points

    def strict_match(self, image, name: str, box: Box, threshold: float = 0.95, max_error: float = 24.0):
        """Also reject dimmed controls behind popups; correlation alone cannot."""
        found = self.match(image, name, box, threshold)
        if not found:
            return None
        template = self.template(name)
        left, top = found.x - found.width // 2, found.y - found.height // 2
        actual = image[top:top + found.height, left:left + found.width]
        error = float(np.abs(actual.astype(np.float32) - template.astype(np.float32)).mean())
        if error > max_error:
            return None
        if float(actual.mean()) < float(template.mean()) * 0.78:
            return None
        return found

    def text(self, image, box: Box, digits: bool = False, variant: int = 0, price=False) -> str:
        crop = self.crop(image, box)
        if digits:
            # Isolate the bright glyph fill from bar borders and text outlines.
            threshold = (200 if price else 220) + variant * 10
            mask = cv2.inRange(crop, (threshold, threshold, threshold), (255, 255, 255))
            # Unaffordable prices have red glyphs; include their fill too.
            red = cv2.inRange(crop, (70, 70, 220), (170, 170, 255))
            if cv2.countNonZero(mask) < 10:
                mask = red
            ys, xs = mask.nonzero()
            if len(xs) == 0:
                return ''
            crop = 255 - mask[ys.min():ys.max()+1, xs.min():xs.max()+1]
            crop = cv2.copyMakeBorder(crop, 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
            crop = cv2.resize(crop, None, fx=3, fy=3)
            config = '--psm {} -c tessedit_char_whitelist=0123456789/'.format(13 if price else 7)
            return pytesseract.image_to_string(crop, config=config, timeout=8).strip()
        crop = cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        if variant:
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            _, crop = cv2.threshold(gray, 180, 255, cv2.THRESH_BINARY_INV)
        else:
            crop = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        config = '--psm 7'
        if digits:
            config += ' -c tessedit_char_whitelist=0123456789/'
        return pytesseract.image_to_string(crop, config=config, timeout=8).strip()

    def number(self, image, box: Box, maximum: int = 1000000000, price=False, tooltip=False) -> int:
        crop = self.crop(image, box)
        votes = Counter()
        support = {}
        for threshold in ((180, 195, 200, 205, 220) if tooltip else (180, 200, 220)):
            mask = cv2.inRange(crop, (threshold, threshold, threshold), (255, 255, 255))
            if price and cv2.countNonZero(mask) < 10:
                mask = cv2.inRange(crop, (70, 70, 220), (170, 170, 255))
            ys, xs = mask.nonzero()
            if not len(xs):
                continue
            prepared = 255 - mask[ys.min():ys.max()+1, xs.min():xs.max()+1]
            prepared = cv2.copyMakeBorder(prepared, 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
            prepared = cv2.resize(prepared, None, fx=3, fy=3)
            for psm in (7, 13):
                text = pytesseract.image_to_string(prepared,
                    config='--psm {} -c tessedit_char_whitelist=0123456789'.format(psm), timeout=8)
                clean = re.sub(r'\s+', '', text)
                if re.fullmatch(r'\d{1,10}', clean) and int(clean) <= maximum:
                    value = int(clean)
                    votes[value] += 1
                    support.setdefault(value, set()).add(threshold)
        ordered = votes.most_common()
        if (not ordered or ordered[0][1] < 2 or len(support[ordered[0][0]]) < 2 or
                (len(ordered) > 1 and ordered[0][1] == ordered[1][1])):
            # Narrow repeated glyphs (e.g. 115 gems) can defeat whole-line OCR.
            # Require independent masks to agree on every isolated digit.
            isolated = []
            for threshold in (200, 220):
                mask = cv2.inRange(crop, (threshold, threshold, threshold), (255, 255, 255))
                _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
                digits = []
                for x, y, w, h, area in sorted(stats[1:].tolist()):
                    if h < 10 or area < 20:
                        continue
                    glyph = 255 - mask[y:y+h, x:x+w]
                    glyph = cv2.copyMakeBorder(glyph, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=255)
                    glyph = cv2.resize(glyph, None, fx=4, fy=4)
                    readings = set()
                    for psm in (10, 13):
                        result = pytesseract.image_to_string(glyph,
                            config='--psm {} -c tessedit_char_whitelist=0123456789'.format(psm), timeout=8).strip()
                        if re.fullmatch(r'\d', result):
                            readings.add(result)
                    if len(readings) != 1:
                        digits = []
                        break
                    digits.append(readings.pop())
                isolated.append(''.join(digits))
            if isolated[0] and isolated[0] == isolated[1] and int(isolated[0]) <= maximum:
                return int(isolated[0])
            raise GuardFailure('No numeric OCR consensus: {}'.format(dict(votes)))
        return ordered[0][0]

    def ui_number(self, image, box, maximum=1000000000):
        return self.digits.read(self.crop(image, box), maximum)

    def lines(self, image, box: Box):
        """OCR lines with screen-space bounds, for name-driven UI navigation."""
        crop = self.crop(image, box)
        enlarged = cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        data = pytesseract.image_to_data(cv2.cvtColor(enlarged, cv2.COLOR_BGR2RGB),
                                        config='--psm 11', output_type=pytesseract.Output.DICT, timeout=10)
        groups = {}
        for i, word in enumerate(data['text']):
            if not word.strip() or float(data['conf'][i]) < 55:
                continue
            key = (data['block_num'][i], data['par_num'][i], data['line_num'][i])
            groups.setdefault(key, []).append(i)
        output = []
        for indices in groups.values():
            text = ' '.join(data['text'][i] for i in indices)
            left = min(data['left'][i] for i in indices) // 2 + box[0]
            top = min(data['top'][i] for i in indices) // 2 + box[1]
            right = max(data['left'][i] + data['width'][i] for i in indices) // 2 + box[0]
            bottom = max(data['top'][i] + data['height'][i] for i in indices) // 2 + box[1]
            output.append((text, (left, top, right, bottom)))
        return sorted(output, key=lambda item: (item[1][1], item[1][0]))

    def named_control(self, image, pattern, box):
        for text, bounds in self.lines(image, box):
            if re.fullmatch(pattern, text.strip(), re.I):
                return bounds
        return None

    def selected_filter(self, image, box):
        hsv = cv2.cvtColor(self.crop(image, box), cv2.COLOR_BGR2HSV)
        yellow = cv2.inRange(hsv, np.array([15, 130, 180]), np.array([40, 255, 255]))
        return float((yellow > 0).mean()) > 0.30

    def builder_list(self, image):
        return bool(self.strict_match(image, 'builder_list_header', (1520, 5, 1810, 65), 0.95))

    def building_filters(self, image):
        from filter_navigation import verified_dialog
        return verified_dialog(image)

    def attack_cooldown(self, image):
        """Detect the gray 'Attack available in: ...' cooldown button on the Multiplayer Battle card."""
        if self.match(image, 'find_match_current', (0, 650, 600, 950), 0.90):
            return None
        crop = self.crop(image, (50, 720, 540, 865))
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        gray_ratio = float(np.mean((hsv[:, :, 1] <= 42) & (hsv[:, :, 2] >= 115) & (hsv[:, :, 2] <= 232)))
        if gray_ratio < 0.25:
            return None
        white = 255 - cv2.inRange(crop, (195, 195, 195), (255, 255, 255))
        white = cv2.copyMakeBorder(white, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=255)
        enlarged = cv2.resize(white, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        text = pytesseract.image_to_string(enlarged, config='--psm 6', timeout=8).strip()
        if re.search(r'attack\s*avail', text, re.I):
            return text
        return None

    @staticmethod
    def same_list_position(before, after):
        # Compare bright label glyphs only, ignoring most animated scenery and timers.
        def labels(frame):
            return cv2.inRange(frame[80:965, 1480:1750], (200, 200, 200), (255, 255, 255))
        a, b = labels(before), labels(after)
        union = np.count_nonzero(cv2.bitwise_or(a, b))
        return union > 100 and np.count_nonzero(cv2.bitwise_xor(a, b)) / union < 0.025

    def wall_entry(self, image):
        if not self.builder_list(image):
            raise GuardFailure('Wall search requires Buildings & Heroes list')
        # Match the invariant word independently of the changing quantity suffix.
        template = self.template('wall_list_word')
        mask = lambda a: cv2.inRange(a, (200, 200, 200), (255, 255, 255))
        x1, y1, x2, y2 = (1480, 75, 1560, 965)
        scores = cv2.matchTemplate(mask(image[y1:y2, x1:x2]), mask(template), cv2.TM_CCOEFF_NORMED)
        h, w = template.shape[:2]
        matches = np.where(scores >= 0.90)
        if len(matches[0]):
            i = min(range(len(matches[0])), key=lambda i: (matches[0][i], -scores[matches[0][i], matches[1][i]]))
            x, y = int(matches[1][i]) + x1, int(matches[0][i]) + y1
            return (x, y, x+w, y+h)
        # OCR fallback retains exact wall-name semantics, without requiring a quantity.
        return self.named_control(image, r'Wall(?:\s*[x\u00d7]\s*\d+)?', (1480, 75, 1760, 965))

    def wall_offers(self, image):
        """Read controls relative to their currency marker, including moved layouts."""
        level = self.wall_level(image)
        offers = {}
        for resource in ('gold', 'elixir'):
            marker = self.match(image, 'wall_' + resource + '_currency', (300, 740, 1500, 1060), 0.95)
            scale = 1.0
            if not marker:
                # The inspected builder-list layout renders controls at 90% size.
                template = cv2.resize(self.template('wall_' + resource + '_currency'), None, fx=0.9, fy=0.9)
                scores = cv2.matchTemplate(image[740:1060, 300:1400], template, cv2.TM_CCOEFF_NORMED)
                _, score, _, (x, y) = cv2.minMaxLoc(scores)
                if np.isfinite(score) and score >= 0.93:
                    h, w = template.shape[:2]
                    marker = Match(x + 300 + w // 2, y + 740 + h // 2, score, w, h)
                    scale = 0.9
            if not marker:
                # Elixir is not offered for the lowest wall levels.
                if resource == 'elixir' and level < 8:
                    continue
                raise GuardFailure('Missing wall currency: ' + resource)
            left = marker.x - marker.width // 2
            top = marker.y - marker.height // 2
            from wall_price_digits import read_price
            from batch_wall import BatchTitleFailure
            price_box = (left - int(139 * scale), top - 3, left - 3, top + int(30 * scale))
            try:
                cost = read_price(self.crop(image, price_box))
                if cost is None:
                    cost = self.number(image, price_box, 100000000, price=True)
                if not 0 < cost <= 100000000:
                    raise GuardFailure('Invalid wall price')
            except GuardFailure as exc:
                raise BatchTitleFailure('Single-wall price not verified: ' + str(exc)) from exc
            button = (left - int(139 * scale), top + int(110 * scale),
                      left + int(20 * scale), min(1080, top + int(155 * scale)))
            template = self.template('wall_upgrade_label')
            if scale != 1.0:
                template = cv2.resize(template, None, fx=scale, fy=scale)
            region = self.crop(image, button)
            if template.shape[0] > region.shape[0] or template.shape[1] > region.shape[1]:
                raise GuardFailure('Upgrade label outside expected control')
            score = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))[1]
            if not np.isfinite(score) or score < 0.90:
                raise GuardFailure('Missing single-wall Upgrade control')
            offers[resource] = (cost, button)
        return offers

    def home(self, image) -> bool:
        return bool(self.strict_match(image, 'home_battle', (0, 850, 250, 1080), 0.90) and
                    self.strict_match(image, 'home_build', (1660, 850, 1920, 1080), 0.90))

    def require_home(self, image):
        if not self.home(image):
            raise GuardFailure('Expected unobstructed home village')

    def resource_tooltip(self, image):
        """A Max tooltip obscures the resource HUD, even if home buttons remain visible."""
        for resource, box in (('gold', (1350, 85, 1450, 140)),
                              ('elixir', (1350, 160, 1450, 215)),
                              ('dark_elixir', (1350, 235, 1450, 290))):
            if self.strict_match(image, 'capacity_max', box, 0.92):
                return resource
        return None

    def wall_selected(self, image):
        return bool(self.match(image, 'wall_label', (580, 670, 1180, 760), 0.92))

    def matchmaking_unavailable(self, image):
        """Detect the white-cloud 'Unable to attack Village! Try again later.' screen and its Return Home button."""
        if image is None or image.shape[:2] != (1080, 1920):
            return None
        # Verify bright cloud background in upper half before matching templates.
        cloud = image[60:320, 200:1720]
        if float(np.mean(cloud)) < 215.0:
            return None
        msg_hit = self.match(image, 'matchmaking_unavailable_text', (480, 500, 1440, 680), 0.80)
        if not msg_hit:
            return None
        return self.strict_match(image, 'matchmaking_return_home', (0, 810, 300, 1080), 0.90)

    def welcome_back(self, image):
        """Detect 'Welcome Back Chief!' / 'Your village was raided by...' defense summary dialog and its green Okay button."""
        if image is None or image.shape[:2] != (1080, 1920):
            return None
        okay = self.strict_match(image, 'welcome_back_okay', (780, 800, 1180, 990), 0.88)
        if not okay:
            return None
        if self.match(image, 'welcome_back_banner', (520, 50, 1400, 210), 0.82):
            return okay
        # Alternate Clash defense-log layout ('Your village was raided by:' / 'While you were away')
        try:
            crop = self.crop(image, (420, 110, 1500, 440))
            white = 255 - cv2.inRange(crop, (195, 195, 195), (255, 255, 255))
            text = pytesseract.image_to_string(white, config='--psm 6', timeout=6)
            if re.search(r'raided\s+by|while\s+you\s+were\s+away|welcome\s+back', text, re.I):
                return okay
        except Exception:
            pass
        return None

    def clean_storage_home(self, image):
        return self.home(image) and not self.resource_tooltip(image) and not self.wall_selected(image)

    def ground_point(self, image):
        """Find a green patch in the village interior, away from HUD controls.
        This is a non-spending dismissal candidate, not proof of an empty tile.
        """
        self.require_home(image)
        box = (270, 260, 1650, 660)
        hsv = cv2.cvtColor(self.crop(image, box), cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (35, 55, 65), (95, 255, 255))
        padded = cv2.copyMakeBorder(mask, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        dist = cv2.distanceTransform(padded, cv2.DIST_L2, 5)
        _, radius, _, (x, y) = cv2.minMaxLoc(dist)
        if radius < 20:
            raise GuardFailure('No suitable ground patch; manually clear selection and tooltip')
        return x + box[0] - 1, y + box[1] - 1

    def recovery_ground_point(self, image, excluded=()):
        """Alternative non-spending dismissal candidate, away from HUD and toolbar.

        Tries green grass first, then falls back to the smoothest low-edge patch
        for custom non-green sceneries (shadow/dark/stone/snow/volcano) and safe
        top-center neutral margin when dismissing a resource tooltip.
        """
        self.require_home(image)
        box = (270, 180, 1260, 720)
        crop = self.crop(image, box)
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (35, 55, 65), (95, 255, 255))
        for x, y in excluded:
            cv2.circle(mask, (int(x)-box[0], int(y)-box[1]), 60, 0, -1)
        padded = cv2.copyMakeBorder(mask, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        dist = cv2.distanceTransform(padded, cv2.DIST_L2, 5)
        _, radius, _, (x, y) = cv2.minMaxLoc(dist)
        if radius >= 20:
            return x + box[0] - 1, y + box[1] - 1

        # Non-green sceneries (dark/shadow/stone/snow/volcano): try safe neutral
        # top-center margins first so dismissal never taps a collector or storage.
        for candidate in ((960, 36), (760, 36), (1120, 36)):
            if not any((candidate[0]-ex)**2 + (candidate[1]-ey)**2 < 60**2 for ex, ey in excluded):
                return candidate

        # Scenery-independent smooth open patch fallback if all neutral margins were tried.
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 55, 130)
        smooth = (cv2.dilate(edges, np.ones((7, 7), np.uint8)) == 0).astype(np.uint8) * 255
        for ex, ey in excluded:
            cv2.circle(smooth, (int(ex)-box[0], int(ey)-box[1]), 60, 0, -1)
        spad = cv2.copyMakeBorder(smooth, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        sdist = cv2.distanceTransform(spad, cv2.DIST_L2, 5)
        _, srad, _, (sx, sy) = cv2.minMaxLoc(sdist)
        if srad >= 10:
            return sx + box[0] - 1, sy + box[1] - 1

        raise GuardFailure('No suitable alternative ground patch; manually clear selection and tooltip')

    def builders(self, image) -> int:
        box = (1690, 755, 1790, 818)
        if self.match(image, 'builder_goblin', box, 0.92):
            return 0  # Never count the paid Goblin Builder.
        if not self.match(image, 'builder_regular', box, 0.92):
            raise GuardFailure('Cannot identify the regular builder indicator')
        text = self.text(image, (1704, 816, 1780, 852), digits=True)
        count = re.fullmatch(r'\s*([0-6])\s*/\s*([1-6])\s*', text)
        if not count or int(count[1]) > int(count[2]):
            raise GuardFailure('Uncertain builder count: {!r}'.format(text))
        return int(count[1])

    def resources(self, image):
        if self.resource_tooltip(image):
            raise GuardFailure('Resource tooltip covers HUD; close it before reading balances')
        return {
            'gold': self.ui_number(image, (1510, 38, 1828, 77)),
            'elixir': self.ui_number(image, (1510, 111, 1828, 151)),
            'gems': self.ui_number(image, (1722, 262, 1828, 300), 1000000),
        }

    def wall_level(self, image) -> int:
        # GUI249 selected wall glyph recognition
        from selected_wall_digits import selected_level
        from batch_wall import BatchTitleFailure
        try:
            return selected_level(self, image)
        except BatchTitleFailure as glyph_error:
            # Keep the prior strict OCR reader for unrepresented font layouts.
            try:
                return self._wall_level_legacy(image)
            except GuardFailure as exc:
                raise BatchTitleFailure(str(exc) + '; ' + str(glyph_error)) from exc

    def _wall_level_legacy(self, image) -> int:
        # Do not inspect a wall's appearance: skins and levels vary by account.
        matches = []
        # Two inspected UI layouts: village selection and builder-list selection.
        for box in ((770, 690, 1145, 745), (510, 597, 900, 642)):
            crop = self.crop(image, box)
            crop = 255 - cv2.inRange(crop, (100, 240, 240), (255, 255, 255))
            crop = cv2.copyMakeBorder(crop, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255)
            text = pytesseract.image_to_string(cv2.resize(crop, None, fx=3, fy=3),
                                              config='--psm 7', timeout=8).strip()
            match = re.fullmatch(r'Wall\s*\(\s*Level\s*(\d{1,2})\s*\)', text, re.I)
            if match:
                matches.append(int(match[1]))
        if len(matches) != 1 or not 1 <= matches[0] <= 99:
            raise GuardFailure('Selected object does not have an unambiguous Wall (Level N) name')
        return matches[0]

    def wall_dialog(self, image, resource: str):
        header = (590, 40, 1340, 108)
        if not self.strict_match(image, 'wall_confirm_header', header, 0.95):
            raise GuardFailure('Not the inspected wall confirmation dialog')
        # Match the punctuation visually and exclude it from OCR. Tesseract
        # can otherwise interpret the question mark in Level 15? as a digit 2.
        question = self.strict_match(image, 'wall_title_question', (1100, 40, 1340, 108), 0.95)
        if not question:
            raise GuardFailure('Wall confirmation question mark not verified')
        right = question.x - question.width // 2 - 1
        text = self.text(image, (header[0], header[1], right, header[3]))
        from wall_confirm_digits import verified_level
        color = self.crop(image, (header[0], header[1], right, header[3]))
        crop = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
        check = pytesseract.image_to_string(cv2.resize(crop, None, fx=3, fy=3),
                                             config='--psm 7', timeout=8).strip()
        target = verified_level(text, check, color, self.digits)
        if not self.strict_match(image, 'wall_confirm_' + resource, (1420, 925, 1495, 1000), 0.95):
            raise GuardFailure('Confirmation currency does not match full resource')
        if not self.strict_match(image, 'wall_confirm_label', (1260, 875, 1430, 925), 0.95):
            raise GuardFailure('Missing expected confirmation control')
        if not self.strict_match(image, 'wall_time_none', (1540, 930, 1700, 1000), 0.95):
            raise GuardFailure('Upgrade is not instant')
        cost = self.number(image, (1207, 941, 1425, 982), 100000000, price=True)
        return target, cost
