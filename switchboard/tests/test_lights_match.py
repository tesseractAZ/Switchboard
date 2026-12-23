"""Tests for the home-automation matcher + the operator automation-intent gate.

Plain python3, no deps:

    python3 switchboard/tests/test_lights_match.py

Covers:
  * lights_match.match_area  (exact / fuzzy / clipped / "the kitchen lights" /
    list / cancel / nomatch / ambiguous)
  * lights_match.match_light (by name, fuzzy, list, nomatch)
  * lights_match.match_intent (on / off / list / cancel / none + fuzzy fallback)
  * lights_match.is_automation_request and match.is_automation (the operator gate)
  * a guard that a real room name does NOT trip the automation gate
"""

from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OP = ROOT / "rootfs" / "usr" / "share" / "switchboard" / "operator"
STT = ROOT / "rootfs" / "usr" / "bin" / "switchboard-stt"
# Load lights_match first so match.is_automation can import it off the same dir.
import sys
sys.path.insert(0, str(OP))
lm = SourceFileLoader("sw_lights_match", str(OP / "lights_match.py")).load_module()
matcher = SourceFileLoader("sw_match", str(OP / "match.py")).load_module()
# The STT wrapper's pure rooms-mode decision (automation token vs room ext). It
# does its own `import match`/`import lights_match` off the same operator dir,
# which resolves against OP (already on sys.path above).
stt = SourceFileLoader("sw_stt", str(STT)).load_module()

_failures = 0
_count = 0


def check(name, cond):
    global _failures, _count
    _count += 1
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    # Under pytest the print + counter are DECORATIVE — only the __main__
    # runner reads _failures, so a failing check would still 'pass' the
    # test. Assert too, so both harnesses actually enforce every check.
    assert cond, name


# --------------------------------------------------------------------------- #
# Fixtures (shaped like ha_client.lights_by_area() output)
# --------------------------------------------------------------------------- #
AREAS = ["Kitchen", "Living Room", "Master Bedroom", "Office", "Garage", "Basement"]
KITCHEN_LIGHTS = [
    {"entity_id": "light.kitchen_main", "name": "Kitchen Main"},
    {"entity_id": "light.kitchen_under_cabinet", "name": "Under Cabinet"},
    {"entity_id": "light.kitchen_sink", "name": "Sink"},
]
OFFICE_LIGHTS = [
    {"entity_id": "light.office_lamp", "name": "Desk Lamp"},
    {"entity_id": "light.office_ceiling", "name": "Ceiling"},
]


def area(text):
    return lm.match_area(text, AREAS)


def light_id(text, lights):
    got = lm.match_light(text, lights)
    return got.get("entity_id") if got else None


# --------------------------------------------------------------------------- #
def test_area():
    check("area 'kitchen' -> Kitchen", area("kitchen") == "Kitchen")
    check("area 'the kitchen' -> Kitchen", area("the kitchen") == "Kitchen")
    check("area 'the kitchen lights' -> Kitchen", area("the kitchen lights") == "Kitchen")
    check("area 'living room' -> Living Room", area("living room") == "Living Room")
    check("area 'the living room please' -> Living Room", area("the living room please") == "Living Room")
    check("area 'master bedroom' -> Master Bedroom", area("master bedroom") == "Master Bedroom")
    check("area 'office' -> Office", area("office") == "Office")
    check("area 'garage' -> Garage", area("garage") == "Garage")
    # Narrowband clipping (whisper drops word tails).
    check("area clipped 'master bed' -> Master Bedroom", area("master bed") == "Master Bedroom")
    check("area clipped 'base' -> Basement", area("base") == "Basement")
    check("area fuzzy 'kitchin' -> Kitchen", area("kitchin") == "Kitchen")
    check("area fuzzy 'offise' -> Office", area("offise") == "Office")
    # Misc.
    check("area 'list' -> None (it's an intent)", area("list") is None)
    check("area 'nonsense' -> None", area("nonsense") is None)
    check("area '' -> None", area("") is None)


def test_area_ambiguous():
    amb = ["Bedroom One", "Bedroom Two"]
    check("area ambiguous 'bedroom' -> None", lm.match_area("bedroom", amb) is None)


def test_area_unassigned():
    # HA buckets unassigned lights under the '' area, announced as "Unassigned".
    # Saying "Unassigned" must match and return the ORIGINAL '' key so it indexes
    # lights_by_area() correctly.
    check("area 'unassigned' -> '' (only unassigned)", lm.match_area("unassigned", [""]) == "")
    check("area 'unassigned' -> '' (mixed list)",
          lm.match_area("unassigned", ["Kitchen", "", "Office"]) == "")
    # A real area in a list that ALSO contains the unassigned bucket still matches.
    check("area 'kitchen' -> Kitchen (mixed w/ unassigned)",
          lm.match_area("kitchen", ["Kitchen", "", "Office"]) == "Kitchen")
    # The unassigned bucket must not steal a real-area utterance.
    check("area 'office' -> Office (mixed w/ unassigned)",
          lm.match_area("office", ["Kitchen", "", "Office"]) == "Office")


def test_light():
    check("light 'kitchen main'", light_id("kitchen main", KITCHEN_LIGHTS) == "light.kitchen_main")
    check("light 'under cabinet'", light_id("under cabinet", KITCHEN_LIGHTS) == "light.kitchen_under_cabinet")
    check("light 'the sink light'", light_id("the sink light", KITCHEN_LIGHTS) == "light.kitchen_sink")
    check("light 'desk lamp'", light_id("desk lamp", OFFICE_LIGHTS) == "light.office_lamp")
    check("light 'ceiling'", light_id("ceiling", OFFICE_LIGHTS) == "light.office_ceiling")
    # Clipped / fuzzy.
    check("light clipped 'cabinet'", light_id("cabinet", KITCHEN_LIGHTS) == "light.kitchen_under_cabinet")
    check("light 'list' -> None", lm.match_light("list", KITCHEN_LIGHTS) is None)
    check("light 'nonsense' -> None", lm.match_light("nonsense", KITCHEN_LIGHTS) is None)
    check("light '' -> None", lm.match_light("", KITCHEN_LIGHTS) is None)


def test_intent():
    # on
    check("intent 'on'", lm.match_intent("on") == "on")
    check("intent 'turn on'", lm.match_intent("turn on") == "on")
    check("intent 'switch on'", lm.match_intent("switch on") == "on")
    check("intent 'turn the lights on'", lm.match_intent("turn the lights on") == "on")
    # off
    check("intent 'off'", lm.match_intent("off") == "off")
    check("intent 'turn off'", lm.match_intent("turn off") == "off")
    check("intent 'switch off'", lm.match_intent("switch off") == "off")
    check("intent 'turn off the lights'", lm.match_intent("turn off the lights") == "off")
    check("intent 'shut off'", lm.match_intent("shut off") == "off")
    # list
    check("intent 'list'", lm.match_intent("list") == "list")
    check("intent 'what are my options'", lm.match_intent("what are my options") == "list")
    check("intent 'which ones'", lm.match_intent("which ones") == "list")
    # cancel
    check("intent 'cancel'", lm.match_intent("cancel") == "cancel")
    check("intent 'never mind'", lm.match_intent("never mind") == "cancel")
    check("intent 'stop'", lm.match_intent("stop") == "cancel")
    check("intent 'goodbye'", lm.match_intent("goodbye") == "cancel")
    check("intent 'exit'", lm.match_intent("exit") == "cancel")
    # none / precedence
    check("intent 'kitchen' -> None", lm.match_intent("kitchen") is None)
    check("intent '' -> None", lm.match_intent("") is None)
    check("intent cancel beats off ('stop, never mind')",
          lm.match_intent("stop never mind") == "cancel")
    # fuzzy single-word fallback
    check("intent fuzzy 'cancl' -> cancel", lm.match_intent("cancl") == "cancel")
    check("intent fuzzy 'lst' -> list (dropped vowel)", lm.match_intent("lst") == "list")
    # Live whisper mishears of a spoken "list" (observed on real calls: the
    # recognizer, biased toward room/light names, returned these sound-alikes).
    check("intent fuzzy 'Lift' -> list (live mishear)", lm.match_intent("Lift") == "list")
    check("intent fuzzy 'lisp' -> list", lm.match_intent("lisp") == "list")
    check("intent fuzzy 'lest' -> list (the docstring's own example)",
          lm.match_intent("lest") == "list")
    check("intent lone 'Left' -> list (known far mishear, single word only)",
          lm.match_intent("Left") == "list")
    check("'left hallway' is NOT hijacked to list (stays area/light-matchable)",
          lm.match_intent("left hallway") is None)
    check("'lamp' is NOT list (real light name must stay selectable)",
          lm.match_intent("lamp") is None)
    # The looser 0.75 ratio applies ONLY to the literal word 'list' — near
    # misses of the ACTING intents must not fire ('in' is 0.5 to 'on'; 'of' at
    # 0.8 was already accepted; something like 'awf' must not become off).
    check("intent 'awf' does not act as off", lm.match_intent("awf") is None)
    # Regression (review-caught): everyday words score exactly 0.75 vs "what"
    # ('heat'/'that'/'chat'/'watt') — they must stay None or a light named
    # "Heat Lamp" is misrouted to 'list' before match_light runs and becomes
    # unselectable by voice, looping the options list forever.
    check("intent 'heat' -> None (0.75 vs 'what' must not fire)",
          lm.match_intent("heat") is None)
    check("intent 'heat lamp' -> None", lm.match_intent("heat lamp") is None)
    check("intent 'that' -> None", lm.match_intent("that") is None)
    check("light 'Heat Lamp' remains selectable by voice",
          lm.match_light("heat lamp",
                         [{"entity_id": "light.bathroom_heat_lamp", "name": "Heat Lamp"},
                          {"entity_id": "light.vanity", "name": "Vanity"}])
          is not None)


def test_automation_gate():
    # lights_match.is_automation_request
    check("auto 'lights'", lm.is_automation_request("lights") is True)
    check("auto 'light'", lm.is_automation_request("light") is True)
    check("auto 'automation'", lm.is_automation_request("automation") is True)
    check("auto 'home automation'", lm.is_automation_request("home automation") is True)
    check("auto 'home control'", lm.is_automation_request("home control") is True)
    check("auto 'the lights please'", lm.is_automation_request("the lights please") is True)
    # Must NOT trip on a real room / unrelated speech.
    check("auto 'kitchen' -> False", lm.is_automation_request("kitchen") is False)
    check("auto 'master bedroom' -> False", lm.is_automation_request("master bedroom") is False)
    check("auto 'connect me to the office' -> False",
          lm.is_automation_request("connect me to the office") is False)
    check("auto '' -> False", lm.is_automation_request("") is False)
    # Ordinary words within fuzzy range of the short 'lights'/'lighting' targets
    # must NOT trip the gate (audit: 'flights'->'lights' was 0.92 and mis-routed).
    for w in ("flights", "nights", "rights", "sights", "the flights"):
        check(f"auto {w!r} -> False", lm.is_automation_request(w) is False)
    # ... but a genuine automation-family typo still recovers.
    check("auto 'automaton' -> True", lm.is_automation_request("automaton") is True)
    # bare 'control' no longer diverts a room name.
    check("auto 'control room' -> False", lm.is_automation_request("control room") is False)
    check("auto 'control the lights' -> True", lm.is_automation_request("control the lights") is True)

    # match.is_automation (operator gate) delegates to the same logic.
    check("match.is_automation 'lights'", matcher.is_automation("lights") is True)
    check("match.is_automation 'home automation'", matcher.is_automation("home automation") is True)
    check("match.is_automation 'kitchen' -> False", matcher.is_automation("kitchen") is False)
    check("match.is_automation '' -> False", matcher.is_automation("") is False)

    # Regression: the automation gate must not break ordinary room matching.
    rooms = [{"ext": "11", "name": "Kitchen"}, {"ext": "16", "name": "Office"}]
    ext, _score, _reason = matcher.match("the office please", rooms)
    check("room match still works ('office' -> 16)", ext == "16")


def test_feature_intent():
    # The operator hands a caller off to any other feature. feature_intent maps a
    # spoken request to a feature token (clock/status/directory/announce/page);
    # wake-up + lights are handled separately (is_wakeup_request/is_automation).
    fi = matcher.feature_intent
    check("feature: 'what time is it' -> clock", fi("what time is it") == "clock")
    check("feature: 'the time please' -> clock", fi("the time please") == "clock")
    check("feature: 'clock' -> clock", fi("clock") == "clock")
    # REGRESSION: a caller who just says "time" (what whisper transcribed as
    # 'Time.' on a real call) must reach the clock — bare "time" was missing.
    check("feature: bare 'time' -> clock", fi("time") == "clock")
    check("feature: 'Time.' (whisper punctuation) -> clock", fi("Time.") == "clock")
    # ...but "time" as a word-fragment inside another word must NOT trip it.
    for w in ("anytime", "overtime", "sometime", "bedtime"):
        check(f"feature: {w!r} -> None (no substring hijack)", fi(w) is None)
    check("feature: 'the weather' -> status", fi("what's the weather") == "status")
    check("feature: 'power' -> status", fi("power") == "status")
    check("feature: 'house status' -> status", fi("house status") == "status")
    check("feature: 'directory assistance' -> directory", fi("directory assistance") == "directory")
    check("feature: 'phone book' -> directory", fi("phone book") == "directory")
    check("feature: 'make an announcement' -> announce", fi("make an announcement") == "announce")
    check("feature: 'page everyone' -> page", fi("page everyone") == "page")
    check("feature: 'intercom' -> page", fi("intercom") == "page")
    # Apostrophes/contractions must normalize (the transcript drops apostrophes so
    # "who's" -> "whos"): a phrase written with an apostrophe would otherwise be
    # dead. Both the straight and curly apostrophe, and the spelled-out form.
    check("feature: \"who's here\" -> directory", fi("who's here") == "directory")
    check("feature: 'who is here' -> directory", fi("who is here") == "directory")
    check("feature: \"what's the time\" -> clock", fi("what's the time") == "clock")
    check("feature: \"how's the house\" -> status", fi("how's the house") == "status")
    # Real room names / a plain connect request must NOT trip a feature — they
    # have to keep resolving to a room, exactly like the automation gate above.
    for room in ("kitchen", "living room", "master bedroom", "office", "garage",
                 "basement", "study", "the office please", "connect me to the kitchen"):
        check(f"feature: {room!r} -> None (stays a room)", fi(room) is None)
    check("feature: '' -> None", fi("") is None)


def test_stt_rooms_decision():
    """switchboard-stt --mode rooms now does ONE whisper pass: it prints the
    literal token 'automation' for a lights request, otherwise a room extension.
    resolve_rooms_text is that pure decision (no I/O), unit-tested here."""
    rooms = [{"ext": "11", "name": "Kitchen"},
             {"ext": "13", "name": "Garage"},
             {"ext": "16", "name": "Office"}]
    # Automation phrases short-circuit to the 'automation' token.
    check("stt 'turn on the lights' -> automation",
          stt.resolve_rooms_text("turn on the lights", rooms) == "automation")
    check("stt 'home automation' -> automation",
          stt.resolve_rooms_text("home automation", rooms) == "automation")
    check("stt 'lights' -> automation",
          stt.resolve_rooms_text("lights", rooms) == "automation")
    # Room names resolve to their extension (gate stays conservative).
    check("stt 'garage' -> 13", stt.resolve_rooms_text("garage", rooms) == "13")
    check("stt 'office' -> 16", stt.resolve_rooms_text("the office please", rooms) == "16")
    check("stt 'kitchen' -> 11", stt.resolve_rooms_text("kitchen", rooms) == "11")
    # No match -> '' (empty, so the AGI re-prompts).
    check("stt nonsense -> ''", stt.resolve_rooms_text("zzzzz qqqq", rooms) == "")
    check("stt '' -> ''", stt.resolve_rooms_text("", rooms) == "")
    # A wake-up request short-circuits to the 'wakeup' token (operator hand-off).
    check("stt 'wake up call' -> wakeup",
          stt.resolve_rooms_text("wake up call", rooms) == "wakeup")
    check("stt 'wake me up' -> wakeup",
          stt.resolve_rooms_text("wake me up at seven", rooms) == "wakeup")
    check("stt 'set an alarm' -> wakeup",
          stt.resolve_rooms_text("set an alarm", rooms) == "wakeup")
    # ... and a plain room name is NOT mistaken for a wake-up.
    check("stt 'kitchen' is not a wake-up", stt.resolve_rooms_text("kitchen", rooms) == "11")
    # Every other feature request short-circuits to its token (operator hand-off);
    # checked AFTER wakeup/automation AND after a confident room match.
    check("stt 'what time is it' -> clock",
          stt.resolve_rooms_text("what time is it", rooms) == "clock")
    check("stt bare 'time' -> clock (real-call regression)",
          stt.resolve_rooms_text("time", rooms) == "clock")
    check("stt weather -> status",
          stt.resolve_rooms_text("what's the weather", rooms) == "status")
    check("stt 'directory assistance' -> directory",
          stt.resolve_rooms_text("directory assistance", rooms) == "directory")
    check("stt 'make an announcement' -> announce",
          stt.resolve_rooms_text("make an announcement", rooms) == "announce")
    check("stt 'page everyone' -> page",
          stt.resolve_rooms_text("page everyone", rooms) == "page")
    # A room name still wins over a feature (an exact room name scores ~1.0).
    check("stt 'garage' still -> 13 (not a feature)",
          stt.resolve_rooms_text("garage", rooms) == "13")

    # --- intent-vs-entity collision (the reason resolution is score-based) ------
    # REGRESSION: a bare feature word must NOT be swallowed by an unrelated room
    # it only fuzzy-rhymes with. "page" scores ~0.67 against a room named "Garage"
    # (both clear the 0.6 room threshold) — but 0.67 < ROOM_CONFIDENT, so the
    # feature word wins and the caller gets the intercom, not the Garage phone.
    # (This fixture HAS a Garage at ext 13, exactly the live-config collision.)
    check("stt 'page' -> page (NOT Garage-by-fuzz)",
          stt.resolve_rooms_text("page", rooms) == "page")
    check("stt 'solar' -> status (NOT Garage-by-fuzz)",
          stt.resolve_rooms_text("solar", rooms) == "status")
    check("stt 'charge' -> status (NOT Garage-by-fuzz)",
          stt.resolve_rooms_text("charge", rooms) == "status")
    check("stt 'weather' -> status (no confident room)",
          stt.resolve_rooms_text("weather", rooms) == "status")
    # ...yet a handset genuinely NAMED after a feature keyword still connects by
    # name: an exact room match scores ~1.0 >= ROOM_CONFIDENT and wins outright.
    kw_rooms = rooms + [{"ext": "22", "name": "Weather"}]
    check("stt 'weather' room -> 22 (exact room wins over status)",
          stt.resolve_rooms_text("weather", kw_rooms) == "22")
    # ...and a LOW-confidence but real room match (misheard/clipped, not a feature
    # word) still resolves via the third tier — "kitchin" -> Kitchen.
    check("stt 'kitchin' -> 11 (fuzzy room, tier 3)",
          stt.resolve_rooms_text("kitchin", rooms) == "11")


def _operator_says(text, name, synonyms=None):
    """What "0" does with ``text`` in a home with a room called ``name`` (71) and
    one nothing sounds like."""
    return stt.resolve_rooms_text(
        text, [{"ext": "70", "name": "Zzyzx"}, {"ext": "71", "name": name}], synonyms)


def test_a_request_does_not_ring_a_room_one_of_its_words_begins():
    """REGRESSION: "Is the power off?" rang the Office. A heard word that begins a
    room's word, or is begun by one, scores 0.9 (clipped word tails), and a room
    scored 0.9 beats a feature word."""
    for text, name, want in (
            ("Is the power off?", "Office", "status"),
            ("Is the power on or off?", "Office", "status"),
            ("Power off.", "Office", "status"),
            ("Are we off the grid?", "Office", "status"),
            ("Is the power out?", "Outdoor Kitchen", "status"),
            ("Is the power back on?", "Backyard", "status"),
            ("Is the power back on?", "Back Porch", "status"),
            ("Is the grid down?", "Downstairs", "status"),
            ("How close is the battery to full?", "Closet", "status"),
            ("How are the batteries, and the power?", "Play Area", "status"),
            ("Is the solar working?", "Work Room", "status"),
            ("How much solar are we making?", "Solarium", "status"),
            ("What's the forecast for Sunday?", "Sun Room", "status"),
            ("House status.", "Pool House", "status"),
            ("Home status.", "Homework Room", "status"),
            # A person's name on a handset.
            ("What time is it?", "Tim", "clock"),
            ("What's the weather tomorrow?", "Tom's Room", "status"),
            ("How is the battery?", "Howard", "status"),
            ("Make an announcement.", "Ann", "announce"),
            ("All call.", "Allison", "page"), ("Page everyone.", "Eve", "page"),
            ("The time, please.", "Tim", "clock"), ("Time.", "Tim", "clock"),
            ("Announcement.", "Ann", "announce"),
            ("We don't have any power.", "Don", "status"),
            ("We don\u2019t have any power.", "Don", "status"),
            ("Why don't we have power?", "Donna", "status"),
            ("Is everything okay with the power?", "Eve", "status"),
            ("How much solar have we generated today?", "Gene", "status"),
            # Any word can do it, and part of a room's name is not the room.
            ("How many hours are left on the battery?", "Man Cave", "status"),
            ("Power.", "Powder Room", "status"),
            ("Is the power on?", "Power Room", "status"),
            ("Is the power off in the living area?", "Living Room", "status"),
            ("What time is it in Denver?", "Den", "clock"),
            ("Is the power off in the basem", "Basement", "status"),
            # A room's synonym is its name as well.
            ("Is the power off?", "Study", "status")):
        got = _operator_says(text, name, {"71": ["office"]})
        check(f"operator {text!r}, a room called {name}: {want} ({got})", got == want)


def test_a_room_that_was_named_still_wins_over_a_feature_word():
    """The other side: a whole name, a name that is all that was said, cut short
    or not, and what the caller asked to page."""
    for text, name in (
            # Said alone.
            ("Office", "Office"), ("The office, please.", "Office"), ("Offi.", "Office"),
            ("Off.", "Office"), ("The off, please.", "Office"), ("Back.", "Backyard"),
            ("Down.", "Downstairs"), ("Base.", "Basement"), ("The work.", "Workshop"),
            ("House.", "Pool House"), ("Connect me to the out.", "Outside"),
            # Said alone, and a feature's word too.
            ("Weather.", "Weather"), ("Weather.", "Weather Station"), ("Solar.", "Solarium"),
            ("Solar. Solar.", "Solarium"), ("The weather stat, please.", "Weather Station"),
            ("Umm, solar.", "Solarium"),
            # And misheard by a letter, with "room" to say what it is.
            ("Power room.", "Powder Room"), ("The power room, please.", "Powder Room"),
            # The whole name, everyday words or not.
            ("What's the weather?", "Weather"), ("Is the power off in the office?", "Office"),
            ("Is the power on in the pool house?", "Pool House"),
            ("Page the back porch.", "Back Porch"),
            ("Is the power on in the power room?", "Power Room"),
            ("What's the weather in Tom's room?", "Tom's Room"),
            ("What's the weather in Tom's room?", "Tom"),
            # Split in two by the recognizer, or run together.
            ("Is the grid up in the back yard?", "Backyard"),
            ("Is the power off in the sun room?", "Sunroom"),
            ("Is the power off in the sunroom?", "Sun Room"),
            ("Is the power off in the backyard?", "Back Yard"),
            ("Is the power off in the back yard bath?", "Backyard Bath"),
            # Its words apart, or without the "the" it is written with.
            ("Is the power off in the back, uh, porch?", "Back Porch"),
            ("Is power off in my office?", "The Office"),
            ("Is the power off in the inlaw suite?", "In-Law Suite"),
            # A number in it, written the other way.
            ("Is the power off in bedroom two?", "Bedroom 2"),
            ("Is the power off in bedroom 2?", "Bedroom Two"),
            ("Is the power off in bedroom, uh, 2?", "Bedroom Two"),
            # A number is not a name.
            ("Is the power off at seventy-one?", "Office")):
        got = _operator_says(text, name)
        check(f"operator {text!r}, a room called {name}: 71 ({got})", got == "71")
    got = _operator_says("Is the grid up in the sun?", "71", {"71": ["the room", "sun"]})
    check(f"operator, a synonym that is all filler names nothing: 71 by the other ({got})",
          got == "71")
    got = _operator_says("Is the power off in the room?", "Office", {"71": ["the room"]})
    check(f"operator, a synonym that is all filler names nothing: status ({got})",
          got == "status")
    # Another room's name is no name of this one.
    got = stt.resolve_rooms_text("Is the power off up stairs?",
                                 [{"ext": "71", "name": "Office"}, {"ext": "72", "name": "Upstairs"}])
    check(f"operator, one room in passing and another by name: not the Office ({got})",
          got == "status")
    got = _operator_says("Is the power off in the den?", "Study", {"71": ["office", "den"]})
    check(f"operator, one synonym in passing and another in full: 71 ({got})", got == "71")
    # Beside another room, as before: one named in full is rung, and between two
    # cut short the operator does not choose.
    both = [{"ext": "71", "name": "Office"}, {"ext": "72", "name": "Kitchen"}]
    for text, want in (("Is the power off in the kitchen?", "72"),
                       ("Is the power off in the kitch", "status")):
        got = stt.resolve_rooms_text(text, both)
        check(f"operator {text!r}, an Office and a Kitchen: {want} ({got})", got == want)


def test_what_the_caller_asked_to_page_is_a_room_unless_it_is_every_phone():
    """A wrong answer here rings every phone in the house, so in a request to page
    a name counts as it would with no feature word: cut short, misheard, or an
    everyday word that is somebody's name."""
    for text, name in (
            ("Page the kitch.", "Kitchen"), ("Page the gar.", "Garage"),
            ("Page the offi.", "Office"), ("Page the off.", "Office"),
            ("Page Will.", "William"), ("Page Will, please.", "William's Room"),
            ("Page the back.", "Back Porch"), ("Page the back yard.", "Backyard Phone"),
            ("Page the home theatre.", "Home Theater"),
            ("Page the guest house.", "Guest Room"),
            ("Can you page the kitch when you get a moment?", "Kitchen"),
            ("Will you call the back on the intercom?", "Back Porch"),
            ("Get the kitch on the intercom.", "Kitchen"),
            ("Intercom the kitch.", "Kitchen"),
            ("The intercom. Ring the kitch.", "Kitchen"),
            # Whatever stands between "page" and the name, or if the name is first.
            ("Page, uh, Will.", "William"), ("Page... Will.", "William"),
            ("Page the, umm, kitch.", "Kitchen"), ("Can you page, um, the base?", "Basement"),
            ("Page, solar.", "Solarium"), ("Page Mr. William.", "Mr. Williams"),
            ("The kitch on the intercom, please.", "Kitchen"),
            ("I want to talk to Will on the intercom.", "William"),
            ("Give Will a page.", "William"), ("Will you page Will?", "William"),
            # What follows it.
            ("Page Will and tell everyone dinner is ready.", "William"),
            ("Page the kitch, that's all.", "Kitchen"),
            ("Page the kitch and announce dinner.", "Kitchen"),
            ("Page the kitch for an announcement.", "Kitchen"),
            ("Page Will so we can all eat.", "William"),
            ("Page Will to tell everybody dinner is ready.", "William"),
            ("Page Will I need him.", "William"),
            # What stands before it.
            ("What time is it? Page the kitch.", "Kitchen"),
            ("It's time to page Will.", "William"),
            ("The power is out so page the kitch.", "Kitchen"),
            ("All right, page Will.", "William"), ("Is everybody home? Page Will.", "William"),
            ("Don't page everyone, just page Will.", "William"),
            ("Page the phone in the, uh, master.", "Master Bedroom"),
            ("Page and.", "Andy"), ("Page Allis.", "Allison"),
            # Half of the name was heard, and the other half misheard.
            ("Page the pull house.", "Pool House"), ("Page the home Jim.", "Home Gym"),
            # No phone was named: better one that may be wrong than all of them.
            ("Page. Back in a moment.", "Backyard")):
        got = _operator_says(text, name)
        check(f"page {text!r}, a room called {name}: 71 ({got})", got == "71")
    for text, name in (
            ("Page everyone.", "Everett"), ("Page everybody.", "Eve"), ("Page them all.", "Allison"),
            ("Page all the phones.", "Phone Booth"), ("Page the phones.", "Phone Booth"),
            ("Page the house.", "Pool House"), ("Page the whole house.", "Pool House"),
            ("Page the entire home.", "Home Theater"), ("Page all.", "Page Hall"),
            ("Page the house for dinner.", "Pool House"), ("Page umm the house.", "Pool House"),
            ("Page the whole house for dinner.", "Pool House"),
            ("Page the entire house now.", "Pool House"),
            ("Ring the whole house on the intercom.", "Pool House"),
            ("Buzz the house on the intercom.", "Pool House"),
            ("Give the whole house a page.", "Pool House"), ("Send the house a page.", "Pool House"),
            ("Page the phone.", "Phone Booth"), ("Get everybody on the intercom.", "Eve"),
            ("Make a page to the whole house.", "Pool House"),
            # The words that ask for it say nothing of whom to page.
            ("Send out a page.", "Outside"), ("Put a page out.", "Outside"),
            ("Can you page the phones?", "Candace"), ("Will you page us?", "Willow"),
            ("Can you do a page?", "Candace"), ("Can you page the candle?", "Candace"),
            ("Get everyone on the intercom.", "Eve"),
            ("Why don't you page everyone?", "Don"), ("Just page everyone.", "Justin"),
            # Nor does anything said beside "page everyone" or "page the house".
            ("Is the power back on? Page everyone.", "Backyard"),
            ("Is the power back on? Page everybody.", "Backyard"),
            ("Page all of them. Back in a moment.", "Backyard"),
            ("Page the house. Back in a moment.", "Backyard"),
            ("Page the house and tell everyone dinner is ready.", "Pool House")):
        got = _operator_says(text, name)
        check(f"page {text!r}, a room called {name}: every phone ({got})", got == "page")
    # Another feature's request that only mentions the intercom, or a call, is none.
    for text, name, want in (
            ("Call me when the power is back on.", "Backyard", "status"),
            ("Announce on the intercom that Will is home.", "William", "announce"),
            ("Make an announcement over the intercom to the family.", "Family Room", "announce")):
        got = _operator_says(text, name)
        check(f"page: {text!r} is no request to page ({got})", got == want)


def test_a_request_to_page_a_room_is_never_turned_into_every_phone():
    """The guarantee behind the cases above, over what may stand around a name:
    where match() is sure of a room, "every phone" is the answer only if the name
    was heard in nothing but the words for every phone, or "page everyone" and
    "page the house" were said."""
    before = ("Page", "Page the", "Page, uh,", "Page... the, umm,", "Can you page", "Will you page",
              "All right, page", "Okay, all right. Page the", "Is everybody home? Page",
              "It's time to page", "The power is out so page the", "Intercom the", "Intercom,",
              "I want to talk to", "Connect me to the", "Don't page everyone, page")
    after = (".", ", please.", " so we can all eat.", " and tell everyone dinner is ready.",
             ", that's all.", " that's all.", " right away.",
             " because everyone is waiting.", " and the whole house.")
    names = (("Will", "William"), ("Tom", "Tom's Room"), ("master", "Master Bedroom"),
             ("kitch", "Kitchen"), ("back", "Back Porch"), ("guest", "Guest House"),
             ("pull house", "Pool House"), ("solar", "Solarium"), ("Mr. William", "Mr. Williams"))
    lost = []
    for heard, name in names:
        for b in before:
            for a in after:
                text = f"{b} {heard}{' on the intercom' if 'to' in b.split()[-2:] else ''}{a}"
                got = _operator_says(text, name)
                if got != "71":
                    lost.append((text, name, got))
    check(f"page: {len(lost)} of {len(names) * len(before) * len(after)} lost ({lost[:4]})",
          not lost)


def _in_a_home(text, *names, synonyms=None):
    """What "0" does with ``text`` in a home with rooms of these names: the name of
    the room it rings, or its other answer."""
    got = stt.resolve_rooms_text(
        text, [{"ext": str(71 + i), "name": n} for i, n in enumerate(names)], synonyms)
    return names[int(got) - 71] if got.isdigit() else got


def test_a_name_that_holds_another_rooms_name_is_reached():
    """REGRESSION: with a Kitchen and an Outdoor Kitchen, "the outdoor kitchen" says
    both names whole. That tied, so the operator asked again each time, and "page
    the outdoor kitchen" rang every phone."""
    for text, names, want in (
            ("The outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("The outdoor kitchen.", ("Outdoor Kitchen", "Kitchen"), "Outdoor Kitchen"),
            ("Outdoor kitchen. Outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("Page the outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("Page the home office.", ("Office", "Home Office"), "Home Office"),
            ("The guest house, please.", ("Guest Room", "Guest House"), "Guest House"),
            ("Is the power off in the home office?", ("Office", "Home Office"), "Home Office"),
            ("The upstairs guest bath.", ("Bath", "Guest Bath", "Upstairs Guest Bath"),
             "Upstairs Guest Bath"),
            # As it is written, small words and stops included.
            ("The bath in the hall.", ("Bath", "Bath in the Hall"), "Bath in the Hall"),
            ("Mr. Smith's office.", ("Office", "Mr. Smith's Office"), "Mr. Smith's Office"),
            ("Mr Smith's office.", ("Office", "Mr. Smith's Office"), "Mr. Smith's Office"),
            ("John Jr please.", ("John", "John Jr."), "John Jr."),
            ("The guest room bath.", ("Bath", "Guest Bath"), "Guest Bath"),
            ("The outdoor uh kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("The outdoor umm kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("Outdoor kitchen outdoor kitchen outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"),
             "Outdoor Kitchen"),
            # A number that ends it.
            ("Bedroom two.", ("Bedroom", "Bedroom Two"), "Bedroom Two"),
            ("bedroom two", ("Bedroom", "Bedroom Two"), "Bedroom Two"),
            ("Page bedroom two, please.", ("Bedroom", "Bedroom Two"), "Bedroom Two"),
            ("Bedroom two on the intercom.", ("Bedroom", "Bedroom Two"), "Bedroom Two"),
            ("Bedroom 2 now.", ("Bedroom", "Bedroom 2"), "Bedroom 2"),
            ("Suite twenty one.", ("Suite Twenty", "Suite Twenty One"), "Suite Twenty One"),
            # A number that ends some other name, or that counts something.
            ("The guest bath two.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("Page the guest bath two.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("The guest bath 2.", ("Bath", "Guest Bath", "Guest Bath Two"), ""),
            ("The guest bath, two.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("The guest bath number two.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("The second guest bath.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("Page the 2nd guest bath.", ("Bath", "Guest Bath", "Guest Bath 2"), ""),
            ("Oh, the guest bath, please.", ("Bath", "Guest Bath", "Den"), "Guest Bath"),
            ("Just a second. Outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"), "Outdoor Kitchen"),
            ("The second floor bath.", ("Bath", "Second Floor Bath"), "Second Floor Bath"),
            ("Suite twenty two.", ("Suite", "Suite Twenty"), ""),
            ("Try the garage one more, please.", ("Garage", "Garage One"), ""),
            ("Call the garage one moment.", ("Garage", "Garage One"), ""),
            ("Give me one moment.", ("Room 1", "Bedroom 1", "Kitchen"), ""),
            ("The kitchen, one moment.", ("Room 1", "Kitchen"), "Kitchen"),
            ("Guest bedroom two.", ("Guest Bedroom One", "Guest Bedroom Two"), "Guest Bedroom Two"),
            # The shorter one is still reached, by its own name.
            ("The kitchen.", ("Kitchen", "Outdoor Kitchen"), "Kitchen"),
            ("Page the office.", ("Office", "Home Office"), "Office"),
            # Both were named, or the longer one was not said as one: ask again.
            ("The kitchen, or the outdoor kitchen.", ("Kitchen", "Outdoor Kitchen"), ""),
            ("The pool, by the house.", ("Pool", "Pool House"), ""),
            ("The pool in the house.", ("Pool", "Pool House"), ""),
            ("I'm home. Get me the office.", ("Office", "Home Office"), ""),
            ("Is anyone home? The office, please.", ("Office", "Home Office"), ""),
            ("I'm home. Office, please.", ("Office", "Home Office"), ""),
            ("The upstairs bath, by the stairs.", ("Bath", "Stairs Bath"), ""),
            ("Mr J Smith's office.", ("Office", "Mr. Smith's Office"), ""),
            ("Not the garage, the workshop.", ("Garage", "Workshop", "Garage Workshop"), ""),
            ("From the garage to the workshop.", ("Garage", "Workshop", "Garage Workshop"), ""),
            ("Call the bedroom in two minutes.", ("Bedroom", "Bedroom Two"), ""),
            ("The bedroom. One moment, please.", ("Bedroom", "Bedroom One"), ""),
            ("The kitchen and the office.", ("Kitchen", "Office"), ""),
            ("The home office and the gym.", ("Office", "Home Office", "Gym"), ""),
            ("The home office.", ("Home Office", "Home Office"), ""),
            # Almost the same name, which holds nothing of the other.
            ("The kitchen.", ("Kitchen", "Kitchens"), "")):
        got = _in_a_home(text, *names)
        check(f"names {text!r}, {names}: {want!r} ({got!r})", got == want)
    # A room with no extension is no room to choose.
    got = stt.resolve_rooms_text("The home office.", [
        {"ext": "71", "name": "Office"}, {"ext": "72", "name": "Home Office"}, {"name": "Home"}])
    check(f"names: a room with no extension changes nothing ({got!r})", got == "72")
    # A synonym is a name too, and one heard elsewhere is another room named.
    kitchens = ("Kitchen", "Outdoor Kitchen")
    for text, want in (("The outdoor kitchen.", "Outdoor Kitchen"),
                       ("The outdoor kitchen, the den.", "")):
        got = _in_a_home(text, *kitchens, synonyms={"71": ["den"]})
        check(f"names {text!r}, Kitchen also Den: {want!r} ({got!r})", got == want)


def test_a_request_to_page_one_of_two_rooms_is_asked_again():
    """Every phone is the answer only when no room was named."""
    for text, names, want in (
            ("Page the back.", ("Back Porch", "Backyard"), ""),
            ("Page the pull house.", ("Pool House", "Guest House"), ""),
            ("Page Will and Tom.", ("William", "Tom's Room"), ""),
            # The words that ask are no name, so there is one room.
            ("Will you page Tom?", ("Tom's Room", "Will's Room"), "Tom's Room"),
            ("Will you page the home office?", ("Will", "Office", "Home Office"), "Home Office"),
            # No room was named.
            ("Can you do a page?", ("Candace", "Candle Room"), "page"),
            ("Can you page the candle?", ("Candace", "Canning Room"), "page"),
            ("Will you page us?", ("Willow", "William"), "page"),
            ("Page all.", ("Allison", "Allie"), "page"),
            ("Page the house.", ("Pool House", "Guest House"), "page"),
            ("Page the whole house.", ("Pool House", "Guest House"), "page"),
            ("Make a page to the whole house.", ("Pool House", "Guest House"), "page"),
            ("Page all the phones.", ("Phone Booth", "Phone Room"), "page"),
            ("Send a page out.", ("Outside", "Outhouse"), "page"),
            ("Get a page out to everyone.", ("Outdoor Kitchen", "Outdoor Shower"), "page"),
            ("Page every phone.", ("Kitchen Phone", "Office Phone"), "page"),
            ("Page every room.", ("Eve's Room", "Eve's Bath"), "page"),
            ("Intercom to every room.", ("Eve's Room", "Eve's Bath"), "page"),
            ("Page every room, dinner is out back.", ("Back Porch", "Backyard"), "page"),
            ("Ring every phone on the intercom.", ("Kitchen Phone", "Office Phone"), "page"),
            ("Can you do an all call to every phone?", ("Candace", "Kitchen Phone"), "page"),
            ("Do a whole house page.", ("Pool House", "Guest House"), "page"),
            ("Get the entire house on the intercom for dinner.", ("Pool House", "Guest House"), "page"),
            # It was ruled out, or "all" says something else.
            ("Don't page the whole house, page the pull house.", ("Pool House", "Guest House"), ""),
            ("The intercom, but don't whole house it, the back.", ("Back Porch", "Backyard"), ""),
            ("All right, page the back.", ("Back Porch", "Backyard"), ""),
            ("Page the back, that's all.", ("Back Porch", "Backyard"), ""),
            # Another feature's request is answered, whatever two rooms it sounds like.
            ("Is the power back on?", ("Back Porch", "Backyard"), "status")):
        got = _in_a_home(text, *names)
        check(f"page {text!r}, {names}: {want!r} ({got!r})", got == want)
    got = _in_a_home("Page the back.", "Porch", "Garage",
                     synonyms={"71": ["back porch"], "72": ["back lot"]})
    check(f"page: two rooms by their synonyms are asked again too ({got!r})", got == "")


def test_said_whole_name():
    names = ["Top Floor", "All Lights", "Unassigned", "Bedroom 2", "Left Hallway"]
    w = lm.said_whole_name
    check("whole 'Top Floor' -> 0", w("Top Floor", names) == 0)
    check("whole 'top floor.' -> 0 (case, punctuation)", w("top floor.", names) == 0)
    check("whole 'all lights' -> 1", w("all lights", names) == 1)
    check("whole 'bedroom two' -> 3 (number words)", w("bedroom two", names) == 3)
    check("whole 'all' -> None (filler counts)", w("all", names) is None)
    check("whole 'top' -> None (part of a name)", w("top", names) is None)
    check("whole 'left' -> None (part of a name)", w("left", names) is None)
    check("whole 'the top floor' -> None (extra word)", w("the top floor", names) is None)
    check("whole '' -> None", w("", names) is None)
    check("whole duplicate -> None", w("Office", ["Office", "office"]) is None)


def test_wakeup_gate():
    check("wakeup 'wake up call'", matcher.is_wakeup_request("wake up call") is True)
    check("wakeup 'wakeup'", matcher.is_wakeup_request("wakeup") is True)
    check("wakeup 'wake me up'", matcher.is_wakeup_request("please wake me up") is True)
    check("wakeup 'morning call'", matcher.is_wakeup_request("morning call") is True)
    check("wakeup not a room", matcher.is_wakeup_request("kitchen") is False)
    check("wakeup not lights", matcher.is_wakeup_request("turn on the lights") is False)
    check("wakeup empty", matcher.is_wakeup_request("") is False)


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
