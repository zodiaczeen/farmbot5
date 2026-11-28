"""Bounded input geometry; random samples never leave the verified control."""
import random

from policy import GuardFailure


def sample_region(box, rng=None, inset_fraction=0.22):
    x1, y1, x2, y2 = box
    if not (0 <= x1 < x2 <= 1920 and 0 <= y1 < y2 <= 1080):
        raise GuardFailure('Invalid touch region')
    if not 0 <= inset_fraction < 0.5:
        raise GuardFailure('Invalid touch inset')
    rng = rng or random.SystemRandom()
    margin_x = int((x2 - x1) * inset_fraction)
    margin_y = int((y2 - y1) * inset_fraction)
    return (rng.randint(int(x1 + margin_x), int(x2 - margin_x - 1)),
            rng.randint(int(y1 + margin_y), int(y2 - margin_y - 1)))


def match_region(match):
    left = match.x - match.width // 2
    top = match.y - match.height // 2
    return left, top, left + match.width, top + match.height
