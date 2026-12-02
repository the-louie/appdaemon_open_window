"""Door left open too long (T-65): the pure rules.

No AppDaemon import and no clock of its own: `now` is always passed in, so every
rule is a plain unit test (the predbat_rules pattern). The module name must stay
unique estate-wide, because AppDaemon puts every app directory on one import path.

Owner answers 2026-12-02: one band set for all doors, repeat every 15 min until
the door closes, no motion hold-off.
"""

import math

DEFAULT_BANDS = [
    {"below": 0, "minutes": 10},
    {"below": 8, "minutes": 15},
    {"below": 15, "minutes": 30},
    {"below": 20, "minutes": 120},
    {"below": None, "minutes": None},
]
DEFAULT_UNKNOWN_TEMP_MINUTES = 15
DEFAULT_REPEAT_AFTER_S = 900
DEFAULT_TEMP_MAX_AGE_S = 3600

OPEN, CLOSED = "on", "off"


def validate_bands(bands):
    """Return the bands as a list of (below, minutes) tuples, or raise ValueError.

    `below` strictly increasing, the last band a catch-all (`below: null`).
    `minutes` a positive int, or null for "never warn".
    """
    if not isinstance(bands, list) or not bands:
        raise ValueError("bands must be a non-empty list")
    out, last = [], None
    for i, band in enumerate(bands):
        if not isinstance(band, dict) or set(band) != {"below", "minutes"}:
            raise ValueError(f"bands[{i}] must have exactly 'below' and 'minutes'")
        below, minutes = band["below"], band["minutes"]
        if below is not None:
            if isinstance(below, bool) or not isinstance(below, (int, float)):
                raise ValueError(f"bands[{i}].below must be a number or null")
            if last is not None and below <= last:
                raise ValueError(f"bands[{i}].below must be above the band before it")
            last = below
        elif i != len(bands) - 1:
            raise ValueError(f"bands[{i}]: only the last band may have below: null")
        if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0):
            raise ValueError(f"bands[{i}].minutes must be a positive integer or null")
        out.append((below, minutes))
    if out[-1][0] is not None:
        raise ValueError("the last band must be the catch-all (below: null)")
    return out


def threshold_minutes(bands, temp, unknown_minutes=DEFAULT_UNKNOWN_TEMP_MINUTES):
    """Minutes a door may stand open at `temp`, or None for never.

    The first band whose `below` is above `temp` wins. An unknown temperature
    fails toward warning (O4), not silence.
    """
    if temp is None:
        return unknown_minutes
    for below, minutes in bands:
        if below is None or temp < below:
            return minutes
    return None  # unreachable with validated bands


def pick_temperature(primary, last_good, fallback, now, max_age_s=DEFAULT_TEMP_MAX_AGE_S):
    """Choose the outdoor temperature. Returns (temp, source, last_good).

    `primary` is the primary sensor's state string (or None); `last_good` is
    (value, epoch) of its last numeric reading, or None; `fallback` the fallback
    reading (a number or None). Order: primary, last good primary younger than
    `max_age_s`, fallback, unknown.
    """
    value = to_float(primary)
    if value is not None:
        return value, "primary", (value, now)
    if last_good is not None and now - last_good[1] < max_age_s:
        return last_good[0], "last_good", last_good
    value = to_float(fallback)
    if value is not None:
        return value, "fallback", last_good
    return None, "unknown", last_good


def to_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(out) or math.isinf(out) else out


def reconcile(stored, live_state, last_changed_epoch, now):
    """The door's record after a (re)start. Returns a dict or None (closed).

    - live open, stored record: keep it (the timer survives the restart).
    - live open, nothing stored: open since `last_changed`. After an HA restart
      that is the restart time, so the timer only ever runs late, never early.
    - live closed: None.
    - live unavailable/unknown: keep what was stored (frozen), else None.
    """
    if live_state == OPEN:
        if stored:
            return dict(stored)
        since = last_changed_epoch if last_changed_epoch is not None else now
        return {"open_since": min(since, now), "warned": False}
    if live_state == CLOSED:
        return None
    return dict(stored) if stored else None


def is_due(record, now, minutes):
    """Should this open door be warned about now?

    Latched: once warned it stays "too long" until it closes, whatever the
    temperature does, so there is no flapping across a band edge and no
    hysteresis is needed. Repeats are then paced by notification_policy (D2).
    """
    if not record:
        return False
    if record.get("warned"):
        return True
    if minutes is None:
        return False
    return now - record["open_since"] >= minutes * 60


def d2_key(entity, target):
    return f"door:{entity}|{target}"


def forget_door(d2_state, entity):
    """Drop every D2 key of `entity`, so a re-opening is news. Returns a new dict."""
    prefix = f"door:{entity}|"
    return {k: v for k, v in d2_state.items() if not k.startswith(prefix)}


def format_message(name, open_s, temp, source):
    """'Altandörren har stått öppen i 32 min (3,1 °C ute)'."""
    minutes = int(open_s // 60)
    if temp is None:
        tail = "utetemperatur okänd"
    else:
        tail = f"{temp:.1f}".replace(".", ",") + " °C ute"
        if source == "last_good":
            tail += ", senaste kända"
        elif source == "fallback":
            tail += ", enligt prognosen"
    return f"{name} har stått öppen i {minutes} min ({tail})"
