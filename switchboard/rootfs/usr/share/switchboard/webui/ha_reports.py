"""Spoken Home-Assistant status read-outs for the dial-a-status menu (and reused
by smart wake-up for the weather line).

The ``format_*`` functions are PURE (given numbers/strings) so they're unit-tested
without HA; the ``*_report`` wrappers fetch live state via ha_client + weather and
degrade to an "unavailable" sentence rather than raising, so a voice flow always
has something to say.
"""

from __future__ import annotations

import datetime
import math
import re

import ha_client
import weather

# The dial-a-status "power" branch reads whatever entities the INSTALL points it
# at (the status_power_* options, staged into features.json). There are no
# built-in defaults on purpose: this map previously hardcoded one particular
# home's EcoFlow sensor ids behind a comment claiming they were "overridable",
# which nothing implemented — so every other install silently queried entities
# that did not exist and got an empty report with no explanation. A blank entity
# is skipped; if ALL of them are blank the report says so out loud.
DEFAULT_POWER: dict[str, str] = {}


def _num(state):
    try:
        v = float(state)
    except (TypeError, ValueError):
        return None
    # HA can report "nan"/"inf" (a wedged integration); float() accepts them, and a
    # non-finite value would be spoken verbatim and poison every comparison
    # (NaN < x is always False). Treat it as "no reading".
    return v if math.isfinite(v) else None


def _cap(s: str) -> str:
    return (s[:1].upper() + s[1:]) if s else s


def _and_join(parts: list) -> str:
    parts = [p for p in parts if p]
    if len(parts) <= 1:
        return parts[0] if parts else ""
    if len(parts) == 2:
        return parts[0] + " and " + parts[1]
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


def _hours(h: float) -> str:
    r = round(h, 1)
    if abs(r - round(r)) < 0.05:
        r = int(round(r))
    return f"{r} hour" + ("" if r == 1 else "s")


# --------------------------------------------------------------------------- #
# Power
# --------------------------------------------------------------------------- #
def format_power(grid, batt, runway, solar) -> str:
    """Pure. grid: 'on'/'off'/None; batt %, runway hours, solar % (numbers or None)."""
    sentences = []
    if grid == "on":
        sentences.append("Grid power is connected.")
    elif grid == "off":
        sentences.append("Grid power is out. You're running on battery.")
    stats = []
    if batt is not None:
        stats.append(f"the home battery is at {int(round(batt))} percent")
    if runway is not None:
        stats.append(f"there's about {_hours(runway)} of runway")
    if solar is not None and solar > 0:
        stats.append(f"solar is covering {int(round(solar))} percent of the load")
    if stats:
        sentences.append(_cap(_and_join(stats)) + ".")
    if not sentences:
        return "Power status is unavailable right now."
    return " ".join(sentences)


def power_report(entities: dict | None = None) -> str:
    e = {k: v for k, v in {**DEFAULT_POWER, **(entities or {})}.items() if v}
    if not e:
        # Nothing configured — say so rather than returning an empty string that
        # the caller would voice as the generic "unavailable right now".
        return ("Power reporting isn't set up. Add the power entities in the "
                "Switchboard add-on configuration.")

    def st(key):
        eid = e.get(key)
        s = ha_client.get_state(eid) if eid else None
        return (s or {}).get("state") if isinstance(s, dict) else None

    grid = st("grid")
    return format_power(grid if grid in ("on", "off") else None,
                        _num(st("battery")), _num(st("runway")), _num(st("solar")))


# --------------------------------------------------------------------------- #
# House (thermostats + how many lights are on)
# --------------------------------------------------------------------------- #
def format_house(climates: list, lights_on: int, lights_total: int, lights_unavailable: int = 0) -> str:
    """Pure. climates: [(name, current_temp_or_None, hvac_mode)]; light counts ints.

    ``lights_unavailable`` are lights HA can't reach (unavailable/unknown). They are
    NOT off — reporting them as off would tell the caller "all lights are off" when
    the lighting network is actually down, so they are excluded from the on/off
    count and surfaced separately."""
    sentences = []
    for name, temp, _mode in climates or []:
        if temp is not None and name:
            sentences.append(f"The {name} is {int(round(temp))} degrees.")
    reachable = lights_total - lights_unavailable
    if lights_total and reachable <= 0:
        sentences.append("The lights are unavailable right now.")
    elif lights_total:
        if lights_on == 0:
            sentences.append("All lights are off.")
        elif lights_on == 1:
            sentences.append("1 light is on.")
        else:
            sentences.append(f"{lights_on} lights are on.")
        if lights_unavailable > 0:
            n = lights_unavailable
            sentences.append(f"{n} light{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} unavailable.")
    if not sentences:
        return "House status is unavailable right now."
    return " ".join(sentences)


def house_report() -> str:
    climates = []
    for s in ha_client.get_states():
        if isinstance(s, dict) and str(s.get("entity_id", "")).startswith("climate."):
            a = s.get("attributes") or {}
            climates.append((a.get("friendly_name") or s.get("entity_id", "").split(".")[-1],
                             _num(a.get("current_temperature")), s.get("state")))
    lights = ha_client.get_lights()
    on = sum(1 for l in lights if str(l.get("state")) == "on")
    unavail = sum(1 for l in lights if str(l.get("state")).lower() in ("unavailable", "unknown", "none", ""))
    return format_house(climates, on, len(lights), unavail)


# --------------------------------------------------------------------------- #
# Weather (NWS via the home's coordinates)
# --------------------------------------------------------------------------- #
def weather_line() -> str:
    """The spoken weather sentence, or '' when it cannot be determined.

    Callers that must DECIDE whether to speak use this. weather_report() below
    returns a human sentence for the dial-45 menu, including the "unavailable"
    fallback — and the wake-up AGI used to detect failure by sniffing that
    sentence for the word "unavailable", which coupled a control decision to
    prose. Reword the fallback and the AGI would happily read "Weather is
    unavailable right now." to someone who just woke up."""
    lat, lon, _unit = ha_client.ha_location()
    if lat is None or lon is None:
        return ""
    return weather.speak_weather(weather.fetch_forecast(lat, lon))


def weather_report() -> str:
    return weather_line() or "Weather is unavailable right now."


# --------------------------------------------------------------------------- #
# Calendar (smart wake-up: next event) — optional; '' when there is no event to
# speak, None when the calendar could not be read
# --------------------------------------------------------------------------- #
def format_calendar(events: list) -> str:
    """Pure: 'Your next event is <summary> at <h:mm AM/PM>.' from HA calendar
    events (first with a summary), or '' if none/malformed. All-day events omit
    the time."""
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        summary = str(ev.get("summary", "") or "").strip()
        if not summary:
            continue
        start = ev.get("start") if isinstance(ev.get("start"), dict) else {}
        when = ""
        dt = (start or {}).get("dateTime")
        if isinstance(dt, str):
            m = re.search(r"T(\d{2}):(\d{2})", dt)
            if m:
                h = int(m.group(1))
                ap = "AM" if h < 12 else "PM"
                h = h % 12 or 12
                when = f" at {h}:{m.group(2)} {ap}"
        return f"Your next event is {summary}{when}."
    return ""


def calendar_report(entity_id: str) -> str | None:
    """The spoken next event of the coming 18 hours, '' when there is none to
    speak, None when the calendar could not be read (v0.130.8)."""
    now = datetime.datetime.now().astimezone()
    end = now + datetime.timedelta(hours=18)
    events = ha_client.get_calendar_events(entity_id, now.isoformat(), end.isoformat())
    return None if events is None else format_calendar(events)
