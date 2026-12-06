"""Spoken extension numbers at the operator (dial 0) and directory assistance (411).

    python3 switchboard/tests/test_operator_numbers.py

operator/match.py reads an extension number out of a whisper transcript before
it tries room names (_spoken_ext). Up to 0.129.0 it knew the words zero..twenty
only, so on a plan whose rooms sit at 71-80 "seventy one", "Seventy-one." and
"eighty" resolved to nothing, while "71" and "seven one" worked. The directory's
read-out says "extension 72", which a caller hears as "seventy-two", so the
caller is invited to say exactly the form that failed.

Covered here:
  * every 2-digit extension spoken as words, in the surface forms whisper hands
    back (space, hyphen, capitalised with a trailing period, glued);
  * the ambiguity rules: "twenty one" is 21 (never 20 then 1), "one twenty" is
    120 when 120 is a room, a tens word never folds in a following name word;
  * the forms that already worked (eleven..nineteen, twenty alone, "one four",
    "19", "seven one", "eight oh", "extension 76");
  * digit-by-digit 3- to 6-digit extensions ("one zero one" -> 101);
  * the valid-set check: a number that is not a configured room never routes,
    and a transcript of number words alone that names no room is not fuzzed
    into a room name ("Seventy." never reaches "Basement");
  * sentence and clause punctuation: a tens word never takes a unit across it
    ("Seventy. Seven one." is 71, as on 0.129.0, never 77), while a hyphen,
    a Unicode dash or a space still joins;
  * the first number said that is a room wins, run by run;
  * both callers: directory.resolve (411) and switchboard-stt resolve_rooms_text
    (the operator).
"""
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OP = ROOT / "rootfs" / "usr" / "share" / "switchboard" / "operator"
STT = ROOT / "rootfs" / "usr" / "bin" / "switchboard-stt"
# switchboard-stt does its own `import match` / `import lights_match` off the
# operator dir, so that dir goes on sys.path before the wrapper loads.
sys.path.insert(0, str(OP))
matcher = SourceFileLoader("sw_match_numbers", str(OP / "match.py")).load_module()
directory = SourceFileLoader("sw_directory_numbers", str(OP / "directory.py")).load_module()
stt = SourceFileLoader("sw_stt_numbers", str(STT)).load_module()

_failures = 0


def check(name: str, cond: bool) -> None:
    global _failures
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    # Under pytest the print + counter are DECORATIVE: only the __main__ runner
    # reads _failures. Assert too, so both harnesses enforce every check.
    assert cond, name


# The reference plan: rooms 71-80 (eight FXS ports, the cordless, the softphone).
ROOMS_7X = [
    {"ext": "71", "name": "Family Room"}, {"ext": "72", "name": "Kitchen"},
    {"ext": "73", "name": "Living Room"}, {"ext": "74", "name": "Master Bedroom"},
    {"ext": "75", "name": "Guest Room"}, {"ext": "76", "name": "Office"},
    {"ext": "77", "name": "Basement"}, {"ext": "78", "name": "Gym"},
    {"ext": "79", "name": "Cordless"}, {"ext": "80", "name": "Computer"},
]
# The earlier plan: rooms 11-20.
ROOMS_1X = [{"ext": str(n), "name": f"Room {chr(ord('A') + n - 11)}"} for n in range(11, 21)]

_UNIT_WORDS = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
_TENS_WORDS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty",
               7: "seventy", 8: "eighty", 9: "ninety"}


def _ext(transcript: str, rooms: list) -> str | None:
    ext, _score, _reason = matcher.match(transcript, rooms)
    return ext


def _number(transcript: str, rooms: list) -> str | None:
    """The spoken-number reading alone (no room-name fallback), from the same
    punctuation-aware tokens match() reads numbers from."""
    valid = {r["ext"] for r in rooms}
    return matcher._spoken_ext(matcher._number_tokens(transcript), valid)


def _surface_forms(n: int) -> list[str]:
    """The ways whisper writes a 2-digit number 20..99 spoken as words."""
    tens, unit = divmod(n, 10)
    t, u = _TENS_WORDS[tens], _UNIT_WORDS[unit]
    if not unit:
        return [t, t.capitalize() + ".", t.upper(), f"extension {t}", f"{t} please"]
    return [f"{t} {u}", f"{t}-{u}", f"{t.capitalize()}-{u}.", f"{t.capitalize()} {u}.",
            f"{t.upper()}-{u.upper()}", f"{t}{u}", f"extension {t} {u}", f"{t}-{u}, please.",
            f"{t} {unit}"]


# --------------------------------------------------------------------------- #
# New: tens words and tens + unit compounds
# --------------------------------------------------------------------------- #
def test_reference_plan_rooms_resolve_spoken_as_words() -> None:
    for n in range(71, 81):
        for form in _surface_forms(n):
            got = _ext(form, ROOMS_7X)
            check(f"{form!r} -> {n} (got {got})", got == str(n))


def test_the_forms_named_in_the_report_resolve() -> None:
    # The transcripts that resolved to nothing on 0.129.0.
    for form, want in [("seventy one", "71"), ("seventy-one", "71"),
                       ("extension seventy two", "72"), ("seventy six please", "76"),
                       ("eighty", "80"), ("Seventy-one.", "71"),
                       ("Connect me to seventy-eight, please.", "78"),
                       ("Uh, seventy nine.", "79"), ("Oh, seventy-one.", "71")]:
        ext, score, reason = matcher.match(form, ROOMS_7X)
        check(f"{form!r} -> {want} by number", (ext, score, reason) == (want, 1.0, "number"))


def test_every_two_digit_extension_resolves_spoken_as_words() -> None:
    rooms = [{"ext": str(n), "name": f"Room {n}"} for n in range(10, 100)]
    teens = ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
             "seventeen", "eighteen", "nineteen"]
    for n, word in zip(range(10, 20), teens):
        check(f"{word!r} -> {n}", _number(word, rooms) == str(n))
    for n in range(20, 100):
        for form in _surface_forms(n):
            check(f"{form!r} -> {n}", _number(form, rooms) == str(n))


def test_fourty_misspelling_reads_as_forty() -> None:
    rooms = [{"ext": "40", "name": "A"}, {"ext": "42", "name": "B"}]
    check("'fourty' -> 40", _number("fourty", rooms) == "40")
    check("'fourty two' -> 42", _number("fourty two", rooms) == "42")
    check("'fourtytwo' -> 42", _number("fourtytwo", rooms) == "42")


# --------------------------------------------------------------------------- #
# Ambiguity rules
# --------------------------------------------------------------------------- #
def test_twenty_one_is_twenty_one_never_twenty_then_one() -> None:
    both = [{"ext": "20", "name": "A"}, {"ext": "21", "name": "B"}]
    check("'twenty one' with 20 and 21 -> 21", _ext("twenty one", both) == "21")
    check("'twenty-one' with 20 and 21 -> 21", _ext("twenty-one", both) == "21")
    # With 21 not a room the caller still did not ask for 20: no number match.
    only_20 = [{"ext": "20", "name": "Porch"}]
    check("'twenty one' with only 20 -> no number", _number("twenty one", only_20) is None)
    check("'twenty one' with only 20 does not dial 20", _ext("twenty one", only_20) != "20")
    check("'twenty' alone with only 20 -> 20", _ext("twenty", only_20) == "20")


def test_digit_then_tens_reads_as_one_three_digit_number() -> None:
    # Decision: "one twenty" is read in spoken order as 120, the way a 3-digit
    # room number is said; "one twenty one" is 121.
    rooms = [{"ext": "120", "name": "A"}, {"ext": "121", "name": "B"}, {"ext": "20", "name": "C"}]
    check("'one twenty' -> 120", _ext("one twenty", rooms) == "120")
    check("'one twenty one' -> 121", _ext("one twenty one", rooms) == "121")
    check("'one-twenty-one.' -> 121", _ext("One-twenty-one.", rooms) == "121")
    # When 120 is not a room the single groups are tried, as before: 20.
    no_120 = [{"ext": "20", "name": "C"}, {"ext": "12", "name": "D"}]
    check("'one twenty' with no 120 -> 20 (single-group fallback)",
          _number("one twenty", no_120) == "20")
    # Never 12 (that would split the tens word).
    check("'one twenty' never reads as 12", _number("one twenty", [{"ext": "12", "name": "D"}]) is None)


def test_tens_word_does_not_swallow_a_following_word() -> None:
    check("runs: 'seventy kitchen' -> [['70']]",
          matcher._number_runs(["seventy", "kitchen"]) == [["70"]])
    # 70 is not a room, so the name decides.
    check("'seventy kitchen' -> Kitchen (72) by name", _ext("seventy kitchen", ROOMS_7X) == "72")
    # Zero / "oh" is not a unit: "seventy oh" is 70 then 0, never 70 + 0 folded.
    check("runs: 'seventy oh' -> [['70', '0']]",
          matcher._number_runs(["seventy", "oh"]) == [["70", "0"]])
    check("runs: 'seven one' -> [['7', '1']]",
          matcher._number_runs(["seven", "one"]) == [["7", "1"]])
    check("runs: 'eleven or twelve' -> [['11'], ['12']]",
          matcher._number_runs(["eleven", "or", "twelve"]) == [["11"], ["12"]])
    # A glued tens word must match the whole token: longer words are not split.
    for word in ("seventyish", "twentyfold", "ninetyone1", "seventyten", "seventyzero"):
        check(f"{word!r} is not a number", matcher._number_group(word) is None)
    check("'seventeen' stays 17", _number("seventeen", [{"ext": "17", "name": "A"},
                                                        {"ext": "71", "name": "B"}]) == "17")
    check("'seventy seven' -> 77 (not 70 then 7)", _ext("seventy seven", ROOMS_7X) == "77")


def test_two_numbers_said_the_first_one_wins() -> None:
    # The pick used to come from iterating a set, so it varied by hash seed.
    check("'eleven fourteen' -> 11", _number("eleven fourteen", ROOMS_1X) == "11")
    check("'fourteen eleven' -> 14", _number("fourteen eleven", ROOMS_1X) == "14")
    check("'seventy two or seventy six' -> 72",
          _number("seventy two or seventy six", ROOMS_7X) == "72")


def test_a_later_run_never_beats_the_first_number_said() -> None:
    # Every reading of one run is tried before any reading of the next: a later
    # run's joined form ("twelve") must not beat an earlier run's own groups.
    for form, rooms, want in [
            ("Eleven, eleven. Or twelve.", ROOMS_1X, "11"),
            ("Seventy-two, seventy-two, or seventy-six.", ROOMS_7X, "72"),
            ("seventy two seventy six, or seventy three", ROOMS_7X, "72"),
            # Digits said one by one are a number of their own inside a run.
            ("seven one seventy three", ROOMS_7X, "71"),
            ("Seven two, seventy six.", ROOMS_7X, "72"),
            ("seventy six seven two", ROOMS_7X, "76")]:
        ext, score, reason = matcher.match(form, rooms)
        check(f"{form!r} -> {want} (got {ext})", (ext, score, reason) == (want, 1.0, "number"))
    check("readings: ['7', '1', '73'] -> 7173, 71, 7, 1, 73",
          matcher._run_readings(["7", "1", "73"]) == ["7173", "71", "7", "1", "73"])
    check("readings: ['1', '20'] -> 120, 1, 20",
          matcher._run_readings(["1", "20"]) == ["120", "1", "20"])
    check("readings: ['7', '1'] -> 71, 7, 1",
          matcher._run_readings(["7", "1"]) == ["71", "7", "1"])
    # The whole run still comes first: "one twenty" is 120 when 120 is a room.
    rooms = [{"ext": "120", "name": "A"}, {"ext": "20", "name": "C"}]
    check("'one twenty' with 120 and 20 -> 120", _ext("one twenty", rooms) == "120")


# --------------------------------------------------------------------------- #
# Sentence and clause punctuation
# --------------------------------------------------------------------------- #
def test_a_tens_word_never_takes_a_unit_across_a_sentence_break() -> None:
    # 0.129.0 answered each of these; a tens word joining the next sentence's
    # first digit turned them into the wrong room or into nothing.
    for form, rooms, want in [("Seventy. Seven one.", ROOMS_7X, "71"),
                              ("Eighty, eight-zero.", ROOMS_7X, "80"),
                              ("Eighty. Eight oh.", ROOMS_7X, "80"),
                              ("Twenty, two-oh.", ROOMS_1X, "20"),
                              ("Twenty. Two zero.", ROOMS_1X, "20")]:
        ext, score, reason = matcher.match(form, rooms)
        check(f"{form!r} -> {want} (got {ext})", (ext, score, reason) == (want, 1.0, "number"))
    # Every break mark, the ellipsis included, and filler around it.
    for mark in (".", ",", "?", "!", ";", ":", "...", "\u2026", ", uh,"):
        form = f"Seventy{mark} seven one."
        check(f"{form!r} -> 71", _number(form, ROOMS_7X) == "71")
    check("tokens: 'Seventy. Seven one.'",
          matcher._number_tokens("Seventy. Seven one.") == ["seventy", ".", "seven", "one", "."])
    check("tokens: 'Seventy, uh, one' collapses the breaks",
          matcher._number_tokens("Seventy, uh, one") == ["seventy", ".", "one"])
    check("runs: 'seventy . seven one' -> [['70', '7', '1']]",
          matcher._number_runs(["seventy", ".", "seven", "one"]) == [["70", "7", "1"]])
    # A break does not end a run: digits said one by one still join across it.
    for form, want in [("One, four.", "14"), ("Eight, oh.", "80"), ("Seven, one.", "71")]:
        check(f"{form!r} -> {want}", _ext(form, ROOMS_7X + ROOMS_1X) == want)
    rooms = [{"ext": "101", "name": "A"}]
    check("'One, zero, one.' -> 101", _ext("One, zero, one.", rooms) == "101")


def test_a_hyphen_a_dash_or_a_space_still_joins_tens_and_unit() -> None:
    joiners = [" ", "-", " - ", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014",
               "\u2015", "\u2212"]
    for j in joiners:
        form = f"Seventy{j}one."
        check(f"{form!r} -> 71", _ext(form, ROOMS_7X) == "71")
        form = f"seventy{j}seven"
        check(f"{form!r} -> 77", _ext(form, ROOMS_7X) == "77")


# --------------------------------------------------------------------------- #
# Regression: forms that already worked
# --------------------------------------------------------------------------- #
def test_earlier_plan_forms_unchanged() -> None:
    for form, want in [("eleven", "11"), ("fourteen", "14"), ("nineteen", "19"),
                       ("twenty", "20"), ("one four", "14"), ("19", "19"),
                       ("one one", "11"), ("1 4", "14"), ("one nine", "19"),
                       ("extension eleven", "11"), ("Fourteen.", "14"),
                       ("one, four", "14"), ("ext 17", "17")]:
        ext, score, reason = matcher.match(form, ROOMS_1X)
        check(f"{form!r} -> {want}", (ext, score, reason) == (want, 1.0, "number"))


def test_reference_plan_digit_forms_unchanged() -> None:
    for form, want in [("71", "71"), ("71.", "71"), ("seven one", "71"), ("7 2", "72"),
                       ("7-2", "72"), ("eight zero", "80"), ("eight oh", "80"),
                       ("Eight, oh.", "80"), ("extension 76", "76"), ("Seven-nine.", "79")]:
        check(f"{form!r} -> {want}", _ext(form, ROOMS_7X) == want)


def test_digit_by_digit_three_to_six_digit_extensions() -> None:
    rooms = [{"ext": "101", "name": "A"}, {"ext": "1234", "name": "B"},
             {"ext": "12345", "name": "C"}, {"ext": "123456", "name": "D"},
             {"ext": "711", "name": "E"}, {"ext": "71", "name": "F"}]
    for form, want in [("one zero one", "101"), ("one oh one", "101"), ("1 0 1", "101"),
                       ("101", "101"), ("one two three four", "1234"),
                       ("one two three four five", "12345"),
                       ("one two three four five six", "123456"),
                       ("seven one one", "711"), ("seven one", "71")]:
        check(f"{form!r} -> {want}", _ext(form, rooms) == want)


def test_room_names_still_resolve() -> None:
    for form, want in [("kitchen", "72"), ("the gym please", "78"), ("office", "76"),
                       ("computer", "80"), ("family room", "71")]:
        ext, _score, reason = matcher.match(form, ROOMS_7X)
        check(f"{form!r} -> {want} by name", ext == want and reason == "name")


# --------------------------------------------------------------------------- #
# The valid-set check
# --------------------------------------------------------------------------- #
def test_a_number_that_is_not_a_room_never_routes() -> None:
    rooms = [r for r in ROOMS_7X if r["ext"] != "75"]
    check("'seventy five' with no 75 -> no number", _number("seventy five", rooms) is None)
    check("'75' with no 75 -> no number", _number("75", rooms) is None)
    # Feature codes 31-37 are not rooms.
    for form in ("thirty one", "thirty-two", "thirty seven", "31"):
        check(f"{form!r} (a feature code) -> no number", _number(form, ROOMS_7X) is None)
    check("'seventy' (70 is not a room) -> no number", _number("seventy", ROOMS_7X) is None)
    check("'ninety nine' -> nothing", _ext("ninety nine", ROOMS_7X) is None)
    # The whole matcher, not only the number reading: none of these reaches a
    # room by name either.
    for form, plan in [("seventy five", rooms), ("Seventy-five.", rooms), ("75", rooms),
                       ("thirty one", ROOMS_7X), ("Thirty-two.", ROOMS_7X),
                       ("thirty seven", ROOMS_7X), ("31", ROOMS_7X),
                       ("seventy", ROOMS_7X), ("Seventy.", ROOMS_7X),
                       ("ninety nine", ROOMS_7X), ("Eighty-one.", ROOMS_7X)]:
        got = matcher.match(form, plan)
        check(f"match({form!r}) -> no room (got {got})", got == (None, 0.0, "nomatch"))


def test_number_words_alone_are_never_fuzzed_into_a_room_name() -> None:
    # "Seventy" scores 0.667 against "Basement" and "forty" 0.6 against "Foyer":
    # a number that is not a room went to whichever name it happened to rhyme with.
    for form in ("Seventy.", "seventy to", "seventy for", "Seventy, uh, please.",
                 "five", "oh", "Seventy. One."):
        got = matcher.match(form, ROOMS_7X)
        check(f"{form!r} -> nomatch (got {got})", got == (None, 0.0, "nomatch"))
    foyer = [{"ext": "11", "name": "Foyer"}]
    check("'forty' with a Foyer -> nomatch", matcher.match("forty", foyer) == (None, 0.0, "nomatch"))
    # A name word next to the number still decides by name.
    ext, _score, reason = matcher.match("seventy kitchen", ROOMS_7X)
    check("'seventy kitchen' -> Kitchen by name", (ext, reason) == ("72", "name"))
    ext, _score, reason = matcher.match("Seventy. Basement.", ROOMS_7X)
    check("'Seventy. Basement.' -> Basement by name", (ext, reason) == ("77", "name"))


def test_room_names_that_hold_number_words_still_resolve() -> None:
    rooms = [{"ext": "21", "name": "Bedroom One"}, {"ext": "22", "name": "Bedroom Two"},
             {"ext": "300", "name": "Twelve Oaks"}, {"ext": "40", "name": "Studio"}]
    syn = {"40": ["fifty four"]}
    for form, want in [("two", "22"), ("Two.", "22"), ("bedroom one", "21"),
                       ("Twelve.", "300"), ("twelve oaks", "300"), ("fifty four", "40"),
                       ("Fifty-four.", "40")]:
        ext, _score, reason = matcher.match(form, rooms, syn)
        check(f"{form!r} -> {want} by name (got {ext})", (ext, reason) == (want, "name"))
    # Every word said must be a word of that one room's name: a longer number
    # that merely ends in "one" is not "Bedroom One".
    for form in ("thirty one", "Thirty. One.", "one oh", "eleven two"):
        got = matcher.match(form, rooms, syn)
        check(f"{form!r} -> nomatch (got {got})", got == (None, 0.0, "nomatch"))


# --------------------------------------------------------------------------- #
# Both callers
# --------------------------------------------------------------------------- #
def test_directory_assistance_connects_the_spoken_form_of_its_own_readout() -> None:
    def resolve(text):
        return directory.resolve(text, lambda t: matcher.match(t, ROOMS_7X))
    # The directory says "Kitchen, extension 72.", heard as "seventy-two".
    check("directory reads 'extension 72'",
          directory.announce_text("Kitchen", "72") == "Kitchen, extension 72.")
    for form, want in [("Seventy-two.", "72"), ("seventy two", "72"),
                       ("extension seventy six", "76"), ("Eighty.", "80"), ("72", "72")]:
        check(f"411 {form!r} -> connect {want}", resolve(form) == ("connect", want))


def test_operator_connects_a_spoken_extension() -> None:
    for form, want in [("Seventy-one.", "71"), ("seventy one", "71"), ("eighty", "80"),
                       ("extension seventy eight please", "78"), ("seven nine", "79"),
                       ("Kitchen.", "72")]:
        got = stt.resolve_rooms_text(form, ROOMS_7X)
        check(f"operator {form!r} -> {want} (got {got!r})", got == want)
    # A feature code said as words is not a room and is not a feature word.
    check("operator 'thirty one' -> ''", stt.resolve_rooms_text("thirty one", ROOMS_7X) == "")
    # A number that is not a room re-prompts; it never fuzzes into a room name.
    for form in ("Seventy.", "seventy to", "Eighty-one."):
        got = stt.resolve_rooms_text(form, ROOMS_7X)
        check(f"operator {form!r} -> '' (got {got!r})", got == "")
    check("operator 'Seventy. Seven one.' -> 71",
          stt.resolve_rooms_text("Seventy. Seven one.", ROOMS_7X) == "71")


def test_directory_assistance_reprompts_on_a_number_that_is_not_a_room() -> None:
    def resolve(text):
        return directory.resolve(text, lambda t: matcher.match(t, ROOMS_7X))
    for form in ("Seventy.", "seventy for", "Ninety-nine."):
        check(f"411 {form!r} -> reprompt (got {resolve(form)})", resolve(form) == ("reprompt", None))
    check("411 'Eighty. Eight oh.' -> connect 80", resolve("Eighty. Eight oh.") == ("connect", "80"))


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
