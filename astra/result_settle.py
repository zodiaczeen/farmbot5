"""Read a settled battle result without letting accounting control navigation."""
import time


def settled_result(frame, control, sample, read, sleep=None, attempts=5):
    """Require consecutive independent frames. Never treat an animated zero as final.

    sample returns (fresh_frame, verified_result_control), or (frame, None).
    A complete read needs two matching frames; a zero-only base needs three
    matching frames and a verified bonus (possibly zero). Missing bonus is
    allowed for a stable nonzero base after the bounded retry window.
    """
    sleep = sleep or time.sleep
    last_loot = last_bonus = None
    loot_streak = bonus_streak = 0
    last_frame = frame
    reason = 'Result did not settle'
    for i in range(attempts):
        if i:
            sleep(1.25)
            try:
                frame, control = sample()
            except Exception as exc:
                reason = str(exc)
                break
            if not control:
                reason = 'Result screen no longer verified'
                break
        last_frame = frame
        try:
            loot, bonus = read(frame, control)
        except Exception as exc:
            reason = str(exc)
            loot_streak = bonus_streak = 0
            last_loot = last_bonus = None
            continue
        if loot is None:
            loot_streak = bonus_streak = 0
            last_loot = last_bonus = None
            continue
        if loot == last_loot:
            loot_streak += 1
        else:
            loot_streak = 1
            bonus_streak = 0
            last_bonus = None
        last_loot = loot
        bonus_streak = bonus_streak + 1 if bonus is not None and bonus == last_bonus else int(bonus is not None)
        last_bonus = bonus
        if i >= 1 and any(loot) and loot_streak >= 2 and bonus_streak >= 2:
            return loot, bonus, last_frame, ''
        # Wait for the full sampling window before accepting a genuine zero.
    if last_loot is not None and loot_streak >= 2 and any(last_loot):
        bonus = last_bonus if bonus_streak >= 2 else None
        return last_loot, bonus, last_frame, '' if bonus is not None else 'Bonus did not settle'
    if last_loot is not None and loot_streak >= 3 and bonus_streak >= 3 and last_bonus is not None:
        return last_loot, last_bonus, last_frame, ''
    return None, None, last_frame, reason
