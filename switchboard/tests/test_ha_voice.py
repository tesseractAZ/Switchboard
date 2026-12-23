"""Tests for the HA-integrated voice foundation: NWS weather formatting, the
power/house spoken read-outs, the dial-a-status matcher, and ha_client's generic
guards. All pure (no HA / no network) — run with plain python3.
"""
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for p in ("rootfs/usr/share/switchboard/webui", "rootfs/usr/share/switchboard/operator"):
    d = str(_ROOT / p)
    if d not in sys.path:
        sys.path.insert(0, d)

import ha_client        # noqa: E402
import ha_reports       # noqa: E402
import status_match     # noqa: E402
import weather          # noqa: E402

_failures = 0


def check(name: str, cond: bool) -> None:
    global _failures
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    # Under pytest the print + counter are DECORATIVE — only the __main__
    # runner reads _failures, so a failing check would still 'pass' the
    # test. Assert too, so both harnesses actually enforce every check.
    assert cond, name


def test_speak_weather() -> None:
    periods = [
        {"name": "Tonight", "temperature": 75, "temperatureUnit": "F", "shortForecast": "Clear"},
        {"name": "Wednesday", "temperature": 101, "temperatureUnit": "F", "shortForecast": "Sunny"},
    ]
    got = weather.speak_weather(periods)
    check("weather: two-period sentence",
          got == "Tonight, clear, 75 degrees. Wednesday, sunny, 101 degrees.")
    check("weather: empty -> ''", weather.speak_weather([]) == "")
    check("weather: count trims", weather.speak_weather(periods, count=1) == "Tonight, clear, 75 degrees.")
    check("weather: bad rows tolerated", weather.speak_weather([None, {"name": "Now"}]) == "Now.")


def test_format_power() -> None:
    check("power: grid on + all stats",
          ha_reports.format_power("on", 41, 5.8, 71.8) ==
          "Grid power is connected. The home battery is at 41 percent, "
          "there's about 5.8 hours of runway, and solar is covering 72 percent of the load.")
    check("power: grid out",
          ha_reports.format_power("off", 41, None, None).startswith(
              "Grid power is out. You're running on battery. The home battery is at 41 percent."))
    check("power: nothing -> unavailable",
          ha_reports.format_power(None, None, None, None) == "Power status is unavailable right now.")
    check("power: zero solar omitted", "solar" not in ha_reports.format_power("on", 50, None, 0))
    check("power: whole-hour runway", "1 hour of runway" in ha_reports.format_power(None, None, 1.0, None))


def test_format_house() -> None:
    check("house: thermostat + lights",
          ha_reports.format_house([("West Hallway", 74, "cool")], 3, 34) ==
          "The West Hallway is 74 degrees. 3 lights are on.")
    check("house: all off", ha_reports.format_house([], 0, 10) == "All lights are off.")
    check("house: one light", ha_reports.format_house([], 1, 5) == "1 light is on.")
    check("house: nothing -> unavailable",
          ha_reports.format_house([], 0, 0) == "House status is unavailable right now.")
    # Unavailable lights are NOT off: a dead lighting network must not be spoken as
    # "all lights are off" (audit data-correctness fix).
    check("house: all lights unavailable != off",
          ha_reports.format_house([], 0, 3, 3) == "The lights are unavailable right now.")
    check("house: some unavailable surfaced separately",
          ha_reports.format_house([], 1, 3, 1) == "1 light is on. 1 light is unavailable.")
    check("house: two unavailable plural",
          "2 lights are unavailable" in ha_reports.format_house([], 0, 4, 2))


def test_num_rejects_non_finite() -> None:
    # HA can report nan/inf; float() accepts them and they must not reach speech/math.
    for junk in ("nan", "inf", "-inf", "NaN", "Infinity"):
        check(f"_num({junk!r}) -> None", ha_reports._num(junk) is None)
    check("_num('28') -> 28.0", ha_reports._num("28") == 28.0)
    check("_num('2.5') -> 2.5", ha_reports._num("2.5") == 2.5)


def test_the_topic_named_to_the_operator() -> None:
    """2026-12-20: "Weather." to the operator reached the status menu, which asked
    for a topic the caller had already named. topic_named() is what the operator
    hands over: a topic only when the words name exactly one, else the menu."""
    for text, want in (
            ("Weather.", "weather"), ("what's the weather", "weather"), ("forecast", "weather"),
            ("What's the temperature outside?", "weather"), ("the weather at home", "weather"),
            ("power", "power"), ("battery", "power"), ("the home battery", "power"),
            ("is the power out at the house", "power"), ("solar", "power"), ("grid", "power"),
            ("energy", "power"), ("electricity", "power"), ("charge", "power"),
            ("house status", "house"), ("home status", "house"), ("how's the house", "house"),
            ("thermostat", "house"), ("inside temperature", "house"),
            # The menu: no topic, one that could be either, or more than one.
            ("status", ""), ("Status, please.", ""), ("temperature", ""), ("how hot is it", ""),
            ("how cold", ""), ("degrees", ""), ("weather and power", ""),
            ("the weather and the thermostat", ""), ("", ""),
            # "house" and "home" beside another topic: where, or a second topic.
            ("the house battery", "power"), ("power at home", "power"),
            ("home energy status", "power"), ("is the power on in the house", "power"),
            ("weather for the house tomorrow", "weather"), ("the thermostat at the house", "house"),
            ("house thermostat", "house"), ("Weather and house status.", ""),
            ("House status and weather.", ""), ("How's the house and the weather?", ""),
            ("Power and house status.", ""), ("home status and the battery", ""),
            ("the power at home and the house status", ""),
            # A temperature is the house's own, or it could be either's.
            ("the temperature in the house", "house"), ("house temperature", "house"),
            ("what's the home temperature", "house"), ("how hot is the house", "house"),
            ("what's the temperature of my house", "house"), ("temperature at home", ""),
            ("What will the temperature be at the house tomorrow?", ""),
            ("What's the temperature at home tonight?", ""),
            ("how cold will it be in the house later", ""),
            ("house temperature this weekend", ""), ("house temperature next week", ""),
            ("house temperature tomorrow", ""), ("house temperature tonight", ""),
            ("house temperature later", ""), ("what will the house temperature be", ""),
            ("the house and the thermostat", "house"),
            # Each part of a request is read on its own.
            ("What's the status of the house and the weather?", ""),
            ("Can I ask for the house status and the weather?", ""),
            ("What's the temperature in the house and outside?", ""),
            ("House, weather.", ""), ("Weather. House.", ""), ("weather or power", ""),
            ("the inside and the outside temperature", ""), ("power plus the forecast", ""),
            ("the house also the weather", ""), ("the house then the power", ""),
            ("the house or the weather", ""), ("house status plus the forecast", ""),
            ("the house and the battery", ""),
            ("Hi, what's the weather at home?", "weather"), ("Status, weather.", ""),
            ("solar, grid and battery", "power"), ("Does the house have power?", "power"),
            ("Is the house on battery?", "power"), ("what's the house's battery at", "power"),
            # A temperature goes with the weather or the house, never with power.
            ("The temperature and the battery.", ""), ("the battery temperature", ""),
            ("What's the temperature, and is the power on?", ""),
            ("How's the weather? Is it cold?", "weather"),
            ("the thermostat and the temperature", ""),
            # The house's readings are the ones now.
            ("What will the inside temperature be tomorrow?", ""),
            ("What will the thermostat be tonight?", ""), ("climate next week", ""),
            ("How will it be inside later?", ""), ("Will it get hot inside?", ""), ("House temperature Tomorrow", ""),
            ("What will the temperature be outside tomorrow?", "weather"),
            ("How's the house tonight?", ""), ("Will you give me the house status?", "house"),
            ("will you tell me the inside temperature", "house"),
            # Every word has to be known: what is not understood may be the question.
            ("Is the power out and is it raining?", ""), ("How's the house, is it snowing?", ""),
            ("What's the temperature inside and out?", ""),
            ("What's the temperature outside and in?", ""),
            ("What's the house temperature going to be in the morning?", ""),
            ("What was the temperature in the house last night?", ""),
            ("What'll the temperature be in the house?", ""),
            ("What was the weather yesterday?", ""), ("the weather in Denver", ""),
            ("What's the battery on the cordless phone?", ""), ("Who's in charge here?", ""),
            ("How much solar will we make tomorrow?", ""), ("Not the weather.", ""),
            ("House status as well as the weather", ""), ("House/weather", ""),
            ("Weather & house", ""), ("House - weather", ""),
            # A temperature in one part is not settled by a house in another.
            ("I'm home. What's the temperature?", ""), ("I'm home. Status, please.", ""),
            ("What's the temperature, at home?", ""), ("At home, what's the temperature?", ""),
            ("How's the house, and what's the temperature?", ""),
            # A part that names no topic can still be a question.
            ("Can I get the status and the weather?", ""), ("Power and status.", ""),
            ("What's the temperature in and outside the house?", ""),
            ("What's the temperature outside and in right now?", ""),
            ("What's the weather, and what's the temperature at the house?", ""),
            # Plain requests, with what a caller puts round them.
            ("Yeah, I'd like the weather.", "weather"), ("Okay, so what's the weather?", "weather"),
            ("Good morning, what's the weather?", "weather"),
            ("Good evening. The house status, please.", "house"),
            ("Can you tell me what the weather is going to be like tomorrow?", "weather"),
            ("Will it rain this afternoon, what's the forecast?", "weather"),
            ("current weather conditions", "weather"), ("weather around the house", "weather"),
            ("what's the outdoor temperature", "weather"), ("how warm is it outside", "weather"),
            ("what's the indoor temperature", "house"), ("the house's temperature", "house"),
            ("the house\u2019s temperature", "house"), ("how warm is it inside", "house"),
            ("how long will the battery last tonight", "power"), ("battery level", "power"),
            ("What's the battery percentage?", "power"), ("Operator, just the weather.", "weather"),
            ("how much solar are we making", "power"), ("is the power still out", "power"),
            ("is the power back on", "power"), ("is the grid down", "power"),
            ("how much energy are we using", ""), ("is the battery charging", "power"),
            ("uh, how much battery is left", "power"), ("are the lights on in the house", "house"),
            ("status of the house", "house"), ("status at home", "house"),
            # Whole words only: the menu's fuzzy reading is for a reply to it.
            ("weath", ""), ("feather", ""), ("one", ""), ("two", "")):
        got = status_match.topic_named(text)
        check(f"topic named: {text!r} -> {want!r} ({got!r})", got == want)
    check("topic named: no text", status_match.topic_named(None) == "")
    check("topic named: the topics", status_match.TOPICS == ("power", "weather", "house"))
    check("topic named: the menu still reads a bare 'temperature' and 'status' as house",
          status_match.match("temperature") == status_match.match("status") == "house")


def test_every_status_phrase_of_the_operator_hands_over_a_topic_or_the_menu() -> None:
    """The operator's phrases for this feature, each with what it hands over. A
    phrase added there has to be decided here."""
    import match as matcher
    phrases = next(p for token, p in matcher._FEATURE_PHRASES if token == "status")
    got = {p: status_match.topic_named(p) for p in phrases}
    check(f"topic per phrase ({got})", got == {
        "weather": "weather", "forecast": "weather", "temperature": "", "power": "power",
        "battery": "power", "solar": "power", "grid": "power", "energy": "power",
        "electricity": "power", "charge": "power", "house status": "house",
        "home status": "house", "hows the house": "house", "how is the house": "house",
        "thermostat": "house", "status": ""})


def test_status_match() -> None:
    check("match: power", status_match.match("power") == "power")
    check("match: weather", status_match.match("weather") == "weather")
    check("match: house", status_match.match("house") == "house")
    check("match: home -> house", status_match.match("home") == "house")
    check("match: battery -> power", status_match.match("battery") == "power")
    check("match: forecast -> weather", status_match.match("forecast") == "weather")
    check("match: clipped 'weath' -> weather", status_match.match("weath") == "weather")
    check("match: spoken 'two' -> weather", status_match.match("two") == "weather")
    check("match: empty -> ''", status_match.match("") == "")
    check("match: gibberish -> ''", status_match.match("banana potato") == "")
    check("digit: 1 -> power", status_match.from_digit("1") == "power")
    check("digit: 3 -> house", status_match.from_digit("3") == "house")
    check("digit: 9 -> ''", status_match.from_digit("9") == "")
    check("bye: goodbye", status_match.is_goodbye("goodbye"))
    check("bye: no", status_match.is_goodbye("no thanks"))
    check("bye: done", status_match.is_goodbye("i'm done"))
    check("bye: hang up", status_match.is_goodbye("hang up"))
    check("bye: 'power' is not goodbye", not status_match.is_goodbye("power"))
    check("bye: empty is not goodbye", not status_match.is_goodbye(""))
    # A polite filler alongside a real request must NOT hang up mid-menu (audit).
    check("bye: 'power thanks' serves power, not goodbye", not status_match.is_goodbye("power thanks"))
    check("bye: 'no the weather' serves weather", not status_match.is_goodbye("no the weather"))
    check("match: 'power thanks' -> power", status_match.match("power thanks") == "power")
    # An explicit category keyword beats a bare spoken ordinal (audit).
    check("match: 'the one about the weather' -> weather",
          status_match.match("the one about the weather") == "weather")
    check("match: bare 'one' -> power", status_match.match("one") == "power")


def test_format_calendar() -> None:
    check("cal: timed event",
          ha_reports.format_calendar([{"summary": "Dentist", "start": {"dateTime": "2026-07-01T09:00:00-07:00"}}]) ==
          "Your next event is Dentist at 9:00 AM.")
    check("cal: PM time",
          ha_reports.format_calendar([{"summary": "Meeting", "start": {"dateTime": "2026-07-01T14:30:00-07:00"}}]) ==
          "Your next event is Meeting at 2:30 PM.")
    check("cal: all-day omits time",
          ha_reports.format_calendar([{"summary": "Holiday", "start": {"date": "2026-07-01"}}]) ==
          "Your next event is Holiday.")
    check("cal: skips empty summary",
          ha_reports.format_calendar([{"summary": ""}, {"summary": "Real", "start": {}}]) ==
          "Your next event is Real.")
    check("cal: empty -> ''", ha_reports.format_calendar([]) == "")


def test_ha_client_guards() -> None:
    check("ha: valid entity id", ha_client.is_entity_id("sensor.foo_bar_1"))
    check("ha: rejects malformed id", not ha_client.is_entity_id("Sensor.Foo") and not ha_client.is_entity_id("nope"))
    # A non-allow-listed domain is rejected BEFORE any network I/O.
    check("ha: call_service rejects unlisted domain", ha_client.call_service("shell_command", "x", {}) is False)
    check("ha: call_service rejects bad service name", ha_client.call_service("light", "turn on!", {}) is False)
    check("ha: get_state rejects malformed id (no I/O)", ha_client.get_state("bad id") is None)


def test_a_failed_push_does_not_log_its_target(monkeypatch, capsys) -> None:
    """The push target is an option value naming a phone, and the fleet-outage
    push (0.119.0) reaches this line on every refused push. The log says a push
    failed and with what status, never to which device."""
    monkeypatch.setattr(ha_client, "_request", lambda *a, **k: (500, None))
    assert ha_client.push("phones down", target="notify.mobile_app_example_handset") is False
    err = capsys.readouterr().err
    assert "push" in err and "failed" in err and "status=500" in err, err
    assert "example_handset" not in err and "mobile_app" not in err, err


def test_announce_audio() -> None:
    import array
    import os
    import tempfile
    import wave

    import announce_audio
    rate = 8000  # small rate keeps the synth fast
    chime = announce_audio.synth_chime(rate)
    check("chime: non-empty int16 samples",
          isinstance(chime, array.array) and chime.typecode == "h" and len(chime) > 0)
    check("chime: samples in int16 range", all(-32768 <= x <= 32767 for x in chime[::40]))
    speech = array.array("h", [1200, -1200] * 4000)  # fake 8000-sample speech
    tmp = os.path.join(tempfile.mkdtemp(), "ann.wav")
    announce_audio.write_combined(tmp, speech, rate)
    with wave.open(tmp, "rb") as w:
        check("combined: mono 16-bit at the chosen rate",
              w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == rate)
        frames = w.getnframes()
    gap = int(0.45 * rate)
    check("combined: length = 2 chimes + speech + 2 gaps",
          frames == 2 * len(chime) + len(speech) + 2 * gap)
    check("lan_ip: returns a string", isinstance(announce_audio.lan_ip(), str))


def test_notify() -> None:
    # A missed wake-up is surfaced as an HA persistent notification (was log-only).
    captured = {}
    orig = ha_client._request
    try:
        ha_client._request = lambda method, path, body=None: (captured.update(method=method, path=path, body=body) or (200, "[]"))
        ok = ha_client.notify("msg", "Switchboard: missed wake-up", "switchboard_missed_wakeup_14")
        check("notify: True on accept", ok is True)
        check("notify: hits persistent_notification.create",
              captured["path"] == "/services/persistent_notification/create" and captured["method"] == "POST")
        check("notify: id sanitized to [a-z0-9_]",
              captured["body"]["notification_id"] == "switchboard_missed_wakeup_14")
        # a hostile notification id is sanitized to [a-z0-9_]
        ha_client.notify("m", "t", "Bad ID! @#$")
        check("notify: hostile id sanitized", captured["body"]["notification_id"] == "bad_id_____")
        ha_client._request = lambda *a, **k: (404, "")
        check("notify: False on non-200", ha_client.notify("m") is False)
    finally:
        ha_client._request = orig


def test_resolve_entities() -> None:
    # resolve_entities must distinguish 'entity missing' from 'HA unreachable' so a
    # transient outage can't suppress a valid announce (adversarial-review regression).
    real = [{"entity_id": "media_player.west_hallway", "state": "idle"},
            {"entity_id": "media_player.guest_thermostat", "state": "idle"}]
    orig = ha_client.get_states
    try:
        ha_client.get_states = lambda: real  # HA reachable
        present, missing, up = ha_client.resolve_entities(
            ["media_player.west_hallway", "media_player.dead_one"])
        check("resolve: HA up -> real present/missing + ha_up",
              present == ["media_player.west_hallway"] and missing == ["media_player.dead_one"] and up is True)
        present, missing, up = ha_client.resolve_entities(["media_player.dead_a", "media_player.dead_b"])
        check("resolve: HA up + all missing -> present empty (honest fail)",
              present == [] and len(missing) == 2 and up is True)
        ha_client.get_states = lambda: []  # HA unreachable
        keep = ["media_player.west_hallway", "media_player.guest_thermostat"]
        present, missing, up = ha_client.resolve_entities(keep)
        check("resolve: HA down -> keep all, ha_up False (no false unavailable)",
              present == keep and missing == [] and up is False)
    finally:
        ha_client.get_states = orig


def test_negative_cache() -> None:
    # With no candidate host reachable (no HA_BASE_URL / SUPERVISOR_TOKEN), a failed
    # _request negative-caches so back-to-back calls during an outage short-circuit
    # instead of each re-paying the connect-timeout penalty.
    import os
    os.environ.pop("HA_BASE_URL", None)
    os.environ.pop("HA_TOKEN", None)
    os.environ.pop("SUPERVISOR_TOKEN", None)
    ha_client._cached = None
    ha_client._dead_until = 0.0
    check("neg-cache: unreachable -> (None, None)", ha_client._request("GET", "/") == (None, None))
    check("neg-cache: sets a back-off window", ha_client._dead_until > 0)
    check("neg-cache: short-circuits while dead", ha_client._request("GET", "/states") == (None, None))
    ha_client._dead_until = 0.0  # don't leak state into other checks


def test_power_entities_have_no_built_in_defaults() -> None:
    """The dial-a-status power branch must query only what THIS install configured.

    ha_reports used to ship one particular home's EcoFlow entity ids as
    DEFAULT_POWER, behind a comment claiming they were "overridable via
    features.json" — nothing implemented that override, so every other install
    silently queried entities that did not exist and got a blank report. The
    entity ids are per-install options now; a default here would resurrect the
    bug for anyone who leaves them unset."""
    check("ha_reports: no built-in power entity defaults",
          ha_reports.DEFAULT_POWER == {})
    # With nothing configured the caller must SAY so, not return "" (which the
    # AGI would voice as the generic "that status is unavailable right now").
    msg = ha_reports.power_report({})
    check("power_report: unconfigured says so explicitly", "isn't set up" in msg)
    check("power_report: unconfigured points at the add-on configuration",
          "configuration" in msg.lower())
    msg_none = ha_reports.power_report(None)
    check("power_report: None behaves like empty", msg_none == msg)
    # A blank entity id must be dropped rather than queried.
    check("power_report: blank ids are dropped, not queried",
          ha_reports.power_report({"grid": "", "battery": ""}) == msg)


def test_a_calendar_that_could_not_be_read_is_not_an_empty_one() -> None:
    """get_calendar_events() returned [] for a failed read, exactly as for a
    calendar with nothing in it, so no caller could tell them apart (v0.130.8)."""
    event = [{"summary": "Dentist", "start": {"date": "2026-07-01"}}]
    cases = [
        ("no address reached, or backing off", (None, None), None, None),
        ("sent and not answered", (None, ha_client.NO_REPLY), None, None),
        ("no such calendar", (400, "bad request"), None, None),
        ("a failure that still carries a list", (500, "[]"), None, None),
        ("not JSON", (200, "<html>"), None, None),
        ("an empty body", (200, ""), None, None),
        ("JSON, not a list", (200, '{"message": "x"}'), None, None),
        ("nothing in it", (200, "[]"), [], ""),
        ("an event", (200, json.dumps(event)), event, "Your next event is Dentist."),
    ]
    real, real_log, lines = ha_client._request, ha_client._log, []
    try:
        ha_client._log = lines.append
        for name, reply, events, spoken in cases:
            asked = []
            ha_client._request = lambda m, p, body=None, _r=reply: asked.append(p) or _r
            lines.clear()
            check(f"calendar, {name}: events",
                  ha_client.get_calendar_events("calendar.home", "a", "b") == events)
            answered_badly = events is None and reply[0] is not None
            check(f"calendar, {name}: a bad answer is logged ({lines})",
                  len(lines) == answered_badly and (not lines or "calendar read failed" in lines[0]))
            check(f"calendar, {name}: report", ha_reports.calendar_report("calendar.home") == spoken)
            check(f"calendar, {name}: it was asked for", len(asked) == 2)
        asked.clear()
        lines.clear()
        check("calendar: a name that is not an entity id is not read either",
              ha_reports.calendar_report("my calendar") is None and asked == [])
        check(f"calendar: and the log does not repeat the name ({lines})",
              len(lines) == 1 and "not an entity id" in lines[0] and "my calendar" not in lines[0])
    finally:
        ha_client._request, ha_client._log = real, real_log


def test_weather_line_is_truth_valued_not_prose() -> None:
    """The wake-up must decide from a VALUE, not by sniffing a sentence.

    On 2026-08-21 the 06:00 wake-up played its greeting and time and then said
    nothing about the weather. The NWS fetch had timed out, weather_report()
    returned the human fallback "Weather is unavailable right now.", and the AGI
    detected that by testing `"unavailable" not in w.lower()` — so a control
    decision hung on the exact wording of a spoken sentence. Reword the fallback
    and the caller gets read the failure message at 6 a.m."""
    import weather as _w
    real_fetch, real_loc = _w.fetch_forecast, ha_client.ha_location
    try:
        # No location -> no line at all, and NO network attempt.
        called = []
        ha_client.ha_location = lambda: (None, None, None)
        _w.fetch_forecast = lambda *a, **k: called.append(1) or []
        check("weather_line: '' when the home location is unreadable",
              ha_reports.weather_line() == "")
        check("weather_line: does not even try NWS without coordinates", called == [])

        # Location fine, forecast empty (timeout/outage) -> still ''.
        ha_client.ha_location = lambda: (33.4, -112.0, "°F")
        _w.fetch_forecast = lambda *a, **k: []
        check("weather_line: '' when the forecast fetch fails",
              ha_reports.weather_line() == "")
        # ...while the human-facing report still says something sayable.
        check("weather_report: still returns the spoken fallback for dial-45",
              "unavailable" in ha_reports.weather_report().lower())

        # Happy path.
        _w.fetch_forecast = lambda *a, **k: [
            {"name": "Today", "temperature": 111, "temperatureUnit": "F",
             "shortForecast": "Sunny"}]
        line = ha_reports.weather_line()
        check("weather_line: real forecast produces a spoken line", bool(line))
        check("weather_line: and never contains the failure word",
              "unavailable" not in line.lower())
    finally:
        _w.fetch_forecast, ha_client.ha_location = real_fetch, real_loc


def test_grid_url_is_cached_ON_DISK_so_a_wakeup_makes_one_request(tmp_path) -> None:
    """The /points -> forecast-URL lookup is static per location, but the cache
    was a module-level dict — and the wake-up runs as a FRESH AGI PROCESS every
    morning, so it was always cold. Every wake-up therefore made TWO network
    requests where one would do, doubling both the latency and the odds of the
    timeout that actually cost the 2026-08-21 readout."""
    import weather as _w
    real_get, real_path, real_mem = _w._get, _w.GRID_CACHE_PATH, dict(_w._grid_cache)
    hits = []
    try:
        _w.GRID_CACHE_PATH = str(tmp_path / "grid.json")
        _w._grid_cache.clear()

        def fake_get(url):
            hits.append(url)
            return {"properties": {"forecast": "https://api.weather.gov/gridpoints/PSR/1,2/forecast"}}
        _w._get = fake_get

        u1 = _w._forecast_url(33.4771961, -112.0631842)
        check("grid: first call does the /points lookup", len(hits) == 1)
        check("grid: and returns the forecast URL", u1.endswith("/forecast"))

        # A FRESH process: in-memory cache empty, disk cache present.
        _w._grid_cache.clear()
        u2 = _w._forecast_url(33.4771961, -112.0631842)
        check("grid: a fresh process reuses the DISK cache", len(hits) == 1)
        check("grid: and gets the same URL", u2 == u1)

        # An unwritable cache must not break the forecast, just cost the hop.
        _w._grid_cache.clear()
        _w.GRID_CACHE_PATH = "/proc/nonexistent/grid.json"
        u3 = _w._forecast_url(33.4771961, -112.0631842)
        check("grid: unwritable cache still returns a URL", u3 == u1)
    finally:
        _w._get, _w.GRID_CACHE_PATH = real_get, real_path
        _w._grid_cache.clear(); _w._grid_cache.update(real_mem)


def test_forecast_is_retried_because_a_wakeup_gets_one_shot() -> None:
    # api.weather.gov intermittently stalls, and the wake-up has exactly one
    # chance each morning. A single 6 s timeout cost the 2026-08-21 readout.
    import weather as _w
    calls = {"n": 0}

    def flaky(lat, lon):
        calls["n"] += 1
        return [] if calls["n"] == 1 else [
            {"name": "Today", "temperature": 80, "temperatureUnit": "F",
             "shortForecast": "Clear"}]

    real = _w._fetch_forecast_once
    try:
        _w._fetch_forecast_once = flaky
        got = _w.fetch_forecast(33.4, -112.0)
        check("forecast: a transient failure is retried", calls["n"] == 2)
        check("forecast: and the retry's data is returned", bool(got))
        calls["n"] = 0
        _w._fetch_forecast_once = lambda lat, lon: (calls.update(n=calls["n"] + 1) or [])
        check("forecast: gives up after the configured attempts",
              _w.fetch_forecast(33.4, -112.0, attempts=2) == [] and calls["n"] == 2)
    finally:
        _w._fetch_forecast_once = real


def test_the_forecast_url_must_be_api_weather_gov() -> None:
    ok = "https://api.weather.gov/gridpoints/TWC/90,49/forecast"
    check("weather: the real forecast URL passes", weather._nws_url(ok))
    for bad in ("http://api.weather.gov/gridpoints/x/forecast",
                "https://api.weather.gov.example.net/x",
                "https://api.weather.gov@example.net/x",
                "https://api.weather.gov:8443/x",
                "file:///etc/passwd", "", None):
        check(f"weather: refuses {bad!r}", not weather._nws_url(bad))
    raised = False
    try:
        weather._get("https://example.net/x")
    except ValueError:
        raised = True
    check("weather: _get refuses a foreign URL before any request", raised)
    # A poisoned disk cache entry is ignored, not fetched.
    real_load, real_get = weather._grid_cache_load, weather._get
    weather._grid_cache.clear()
    weather._grid_cache_load = lambda: {"32.2,-110.9": "https://evil.example/x"}
    weather._get = lambda url: {"properties": {"forecast": ok}}
    try:
        check("weather: a bad cached URL is replaced by a fresh lookup",
              weather._forecast_url(32.2, -110.9) == ok)
    finally:
        weather._grid_cache_load, weather._get = real_load, real_get
        weather._grid_cache.clear()


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
