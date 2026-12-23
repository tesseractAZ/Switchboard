"""Switchboard operator — transcript → extension matcher.

Dependency-free (stdlib only, musl-safe). Takes whatever the speech recognizer
produced (whisper.cpp free text, biased by a room-name prompt/grammar) and the
configured rooms, and decides which extension the caller asked for. Engine- and
transport-agnostic: identical for any recognizer and whether invoked from AGI,
ARI, or a web endpoint.

Resolution order:
  1. An explicit extension number spoken ("extension eleven", "one one", "14",
     "seventy one", "seven one", "eighty"). See _spoken_ext for how a run of
     number words is read. A number said with a unit ("seventy-two degrees",
     "75%", "eleven o'clock") is a quantity, not an extension.
  2. A room name / synonym, scored by token-overlap AND fuzzy ratio (max of the
     two), so filler ("uh, the living room please") and light misrecognition
     ("kitchin" -> Kitchen) still resolve. A transcript made only of number
     words that names no room is not scored against names at all ("Seventy."
     never fuzzes into "Basement"), unless every word said is a word of one
     room's name or synonym ("two" for a room called "Bedroom Two").
  3. When 1 found no room and 2 found none that was clearly named, the number
     again with the pauses in it ignored: "Seventy... six." is 76. It scores
     below a number said whole, so a caller who also says "never mind" (411) or
     asks for a feature (the operator) gets that instead.

Anti-misroute: if the top two candidates are within `margin` of each other and
both clear `threshold`, the result is AMBIGUOUS and we return None so the
operator re-prompts — connecting the *wrong* room is worse than asking again,
because the caller only finds out when a person answers. One tie is settled: a
name said whole that holds the others' names ("Outdoor Kitchen" and "Kitchen").

Returns (ext|None, score, reason) where reason ∈
{number, name, nomatch, ambiguous, empty}.
"""

from __future__ import annotations

import difflib
import re

# Words that carry no routing signal.
FILLER = {
    "uh", "um", "er", "ah", "please", "the", "a", "an", "to", "connect",
    "me", "i", "id", "would", "like", "want", "reach", "call", "get", "put",
    "through", "extension", "ext", "room", "number", "operator", "hello",
    "hi", "with", "speak", "talk", "for", "my", "in", "on", "is", "this",
}

NUM_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19",
    # Tens. A tens word directly followed by a unit (one..nine, or a lone digit
    # 1-9) is ONE number: "seventy one" / "Seventy-one." -> 71, never 70 then 1.
    # The directory's read-out says "extension 72", which a caller hears as
    # "seventy-two" and repeats in that form. "fourty" is a common misspelling.
    "twenty": "20", "thirty": "30", "forty": "40", "fourty": "40", "fifty": "50",
    "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
}

_TENS = frozenset(("twenty", "thirty", "forty", "fourty", "fifty", "sixty",
                   "seventy", "eighty", "ninety"))
_TENS_DIGITS = {NUM_WORDS[w]: w for w in sorted(_TENS)}  # "70" -> "seventy"
# The unit that may follow a tens word inside the same number. Zero/"oh" is not
# one: "seventy oh" stays 70 then 0.
_UNITS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
          "six": "6", "seven": "7", "eight": "8", "nine": "9"}
# A tens word glued to its unit in one token ("seventyone", "seventy1"). The whole
# token must match, so a longer word that merely starts with a tens word is
# never split.
_GLUED_TENS = re.compile(
    r"(twenty|thirty|fou?rty|fifty|sixty|seventy|eighty|ninety)"
    r"(one|two|three|four|five|six|seven|eight|nine|[1-9])")


# Sentence and clause punctuation (and an ellipsis) between two number words is
# a break. A tens word is first read without taking a unit across it, so
# "Seventy. Seven one." is 70, then 7 1, and reaches 71; 77 is never tried.
# Only when that finds no room is the number read again with the breaks ignored
# (_without_pauses), so a hesitation between a tens word and its unit
# ("Seventy... six.", "Seventy, uh, seven.") is still one number. A hyphen joins
# like a space ("seventy-one"); so do the Unicode dashes U+2010..U+2015 and the
# minus sign U+2212, which the catch-all substitution below turns into spaces
# with every other character.
_BREAK = "."
_CLAUSE_PUNCT = re.compile(r"[.,?!;:\u2026]+")

# A unit word right after a number makes that number a quantity, not an
# extension: "Is it seventy-two degrees?", "battery at 75%", "eleven o'clock".
# The apostrophe in "o'clock" is dropped like any other character, so it arrives
# as two tokens. The signs are spelled out before the catch-all substitution
# would drop them.
_QUANTITY_UNITS = frozenset(("degree", "degrees", "percent", "fahrenheit",
                             "celsius", "oclock"))
_QUANTITY_UNIT_PAIRS = frozenset((("o", "clock"), ("per", "cent")))
_UNIT_SIGNS = (("%", " percent "), ("\u00b0", " degrees "))

# More hesitations than FILLER holds. Only the reading that ignores the pauses
# drops them: in the first, one ends a run of digits, so "Seven, umm, seven two."
# is 7, then 72 (joined, 7 7 2 would ring 77).
_HESITATIONS = frozenset(("uhh", "umm", "uhm", "erm", "hm", "hmm", "mm"))

# What a caller asks for while looking a number up: "one moment", "two seconds".
_STALLS = frozenset(("moment", "moments", "second", "seconds", "sec", "secs",
                     "minute", "minutes"))

# At or above this score a room was clearly named: every word of the name was
# heard, or one of them cut short. The same 0.9 as switchboard-stt's
# ROOM_CONFIDENT and directory.py's _STRONG_MATCH.
_NAME_CONFIDENT = 0.9
# The score of a number pieced together across a pause: below those 0.9s, so the
# callers' own words (cancel, list, a feature) come before it.
_PIECED_SCORE = 0.85


def normalize(text: str) -> list[str]:
    """Lowercase, drop punctuation, split, and remove filler words."""
    text = (text or "").lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return [t for t in text.split() if t and t not in FILLER]


def _number_tokens(text: str) -> list[str]:
    """normalize() for the number path: the same words, with a _BREAK token
    where sentence or clause punctuation stood between two of them, and without
    the quantities (_drop_quantities).

    "Seventy. Seven one."  -> ["seventy", ".", "seven", "one", "."]
    "Seventy-one, please." -> ["seventy", "one", "."]
    "Battery at 75%."      -> ["battery", "at", "."]
    Filler words go as in normalize(), and adjacent breaks collapse into one
    ("Seventy, uh, one" -> ["seventy", ".", "one"])."""
    text = (text or "").lower()
    for sign, word in _UNIT_SIGNS:
        text = text.replace(sign, word)
    text = _CLAUSE_PUNCT.sub(f" {_BREAK} ", text)
    text = re.sub(r"[^a-z0-9. ]+", " ", text)  # every "." left is a break
    out: list[str] = []
    for tok in text.split():
        if tok == _BREAK:
            if out and out[-1] != _BREAK:
                out.append(_BREAK)
        elif tok not in FILLER:
            out.append(tok)
    return _drop_quantities(out)


def _unit(tok: str) -> str | None:
    """'1'..'9' when ``tok`` is a unit word or a lone digit 1-9, else None."""
    if tok in _UNITS:
        return _UNITS[tok]
    if len(tok) == 1 and tok in "123456789":
        return tok
    return None


def _number_group(tok: str) -> str | None:
    """The digits one token stands for on its own, or None for a non-number word.

    "7" -> "7", "76" -> "76", "seven" -> "7", "oh" -> "0", "fourteen" -> "14",
    "seventy" -> "70", "seventyone" -> "71"."""
    if tok.isdigit():
        return tok
    if tok in NUM_WORDS:
        return NUM_WORDS[tok]
    glued = _GLUED_TENS.fullmatch(tok)
    if glued:
        return NUM_WORDS[glued.group(1)][0] + (_unit(glued.group(2)) or "")
    return None


def _unit_len(toks: list[str], i: int) -> int:
    """How many tokens the unit starting at token ``i`` takes: 1 for a word of
    _QUANTITY_UNITS, 2 for a pair of _QUANTITY_UNIT_PAIRS, 0 when none does."""
    if i < len(toks) and toks[i] in _QUANTITY_UNITS:
        return 1
    return 2 if tuple(toks[i:i + 2]) in _QUANTITY_UNIT_PAIRS else 0


def _drop_quantities(toks: list[str]) -> list[str]:
    """``toks`` without the numbers a unit follows, and without those units. All
    the number words said in a row before the unit go, whether or not a _BREAK
    stands among them, so "72.5 degrees" and "70 to 72 degrees" go whole:

      "kitchen seventy two degrees" -> ["kitchen"]
      "72 . 5 degrees"              -> []
      "seventy one seven"           -> unchanged
    """
    out: list[str] = []
    start: int | None = None       # where the current row of numbers begins in out
    i = 0
    while i < len(toks):
        n = _unit_len(toks, i) if start is not None else 0
        if n:
            del out[start:]
            start = None
            while n:               # "degrees fahrenheit"
                i += n
                n = _unit_len(toks, i)
            continue
        if _number_group(toks[i]) is not None:
            start = len(out) if start is None else start
        elif toks[i] != _BREAK:
            start = None
        out.append(toks[i])
        i += 1
    return out


def _without_pauses(toks: list[str]) -> list[str]:
    """``toks`` (from _number_tokens) read as if the caller had not paused: no
    _BREAK and no _HESITATIONS left, and a tens number the recognizer wrote as digits spelled out,
    so a unit joins it as it joins the word. The "one" of "one moment" is no
    digit (_STALLS), so it does not join either.

    "Seventy... six."        -> ["seventy", "six"]
    "70... 6."               -> ["seventy", "6"]
    "Seventy... one moment." -> ["seventy", "moment"]"""
    toks = [t for t in toks if t != _BREAK and t not in _HESITATIONS]
    return [_TENS_DIGITS.get(t, t) for t, after in zip(toks, toks[1:] + [""])
            if after not in _STALLS or _number_group(t) is None]


def _number_runs(toks: list[str]) -> list[list[str]]:
    """Split the tokens into runs of consecutive number tokens, each run a list
    of digit groups in spoken order. A non-number word ends a run and is never
    part of one (FILLER words are already gone, so "seventy uh one" is one run).
    A tens word folds in the unit that directly follows it, unless a _BREAK
    (sentence or clause punctuation, from _number_tokens) stands between them.
    A break does not end a run, so digits said one by one still join across a
    comma ("One, four." -> 14):

      "seventy one"        -> [["71"]]
      "seven one"          -> [["7", "1"]]
      "one twenty"         -> [["1", "20"]]
      "seventy kitchen"    -> [["70"]]          (the name word stays a word)
      "eleven or twelve"   -> [["11"], ["12"]]
      "seventy . seven one" -> [["70", "7", "1"]] (no fold across the break)
    """
    runs: list[list[str]] = []
    cur: list[str] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok == _BREAK:
            i += 1
            continue
        group = _number_group(tok)
        if group is None:
            if cur:
                runs.append(cur)
                cur = []
            i += 1
            continue
        if tok in _TENS and i + 1 < len(toks):
            unit = _unit(toks[i + 1])
            if unit:
                group = group[0] + unit
                i += 1
        cur.append(group)
        i += 1
    if cur:
        runs.append(cur)
    return runs


def _run_readings(run: list[str]) -> list[str]:
    """The numbers one run of number words can be read as, in the order they
    are tried: the whole run joined, then, left to right, each multi-digit group
    on its own and each stretch of digits said one by one, joined (followed by
    those digits on their own).

      ["7", "1"]       -> ["71", "7", "1"]
      ["1", "20"]      -> ["120", "1", "20"]
      ["72", "76"]     -> ["7276", "72", "76"]
      ["7", "1", "73"] -> ["7173", "71", "7", "1", "73"]

    A leading "Oh" is as likely an interjection as the digit 0 ("Oh, seven
    one."), so right after the whole run come the readings of the run without
    its leading zeros:

      ["0", "7", "1"]  -> ["071", "71", "7", "1", "0"]
    """
    out = ["".join(run)]
    if run[0] == "0" and len(run) > 1:
        out += _run_readings(run[1:])
    i = 0
    while i < len(run):
        if len(run[i]) > 1:
            out.append(run[i])
            i += 1
            continue
        j = i
        while j < len(run) and len(run[j]) == 1:
            j += 1
        if j - i > 1:
            out.append("".join(run[i:j]))
        out += run[i:j]
        i = j
    return list(dict.fromkeys(out))  # drop repeats, keep the order


def _spoken_ext(toks: list[str], valid: set[str]) -> str | None:
    """Pull an extension number out of the tokens, if one was clearly spoken.

    ``toks`` comes from _number_tokens, as is or through _without_pauses.
    Candidates are tried in this order, and the first that is a configured
    extension wins (so a number that is not a real room never routes):

      1. run by run, in spoken order (see _run_readings):
         a. the whole run, its groups joined in spoken order: "seven one" ->
            71, "one zero one" -> 101, "seventy one" -> 71, "one twenty" ->
            120 (a digit then a tens word reads as a 3-digit number, the way
            room numbers are said);
         b. then each number inside it, left to right: a group on its own
            ("fourteen", "76", "twenty", "seventy one" -- one group, so never
            70 or 1 on their own), or a stretch of digits said one by one
            ("seven one" in "seven one seventy three" -> 71);
      2. last, the first two lone digits anywhere in the utterance, joined:
         "seven ... one" -> 71.

    So "one twenty" reaches 120 when 120 is a room, and otherwise falls back to
    its single groups (20 when 20 is a room). Every reading of a run is tried
    before any reading of the next run, so when two spoken numbers are both
    rooms ("eleven fourteen", "Eleven, eleven. Or twelve.") the first one said
    wins."""
    runs = _number_runs(toks)
    ordered = [c for run in runs for c in _run_readings(run)]
    singles = [g for run in runs for g in run if len(g) == 1]
    if len(singles) >= 2:  # "seven ... one" -> "71"
        ordered.append(singles[0] + singles[1])
    for c in ordered:
        if c in valid:
            return c
    return None


def _all_number_words(toks: list[str]) -> bool:
    """True when every token (filler already dropped) stands for a number."""
    return bool(toks) and all(_number_group(t) is not None for t in toks)


def _candidate_phrases(rooms: list[dict], synonyms: dict | None) -> dict[str, list[list[str]]]:
    """ext -> list of normalized token-lists (the room name + any synonyms)."""
    out: dict[str, list[list[str]]] = {}
    for r in rooms:
        ext = str(r.get("ext", "")).strip()
        if not ext:
            continue
        phrases = [str(r.get("name", ext))]
        if synonyms and ext in synonyms:
            phrases += list(synonyms[ext])
        out[ext] = [p for p in (normalize(x) for x in phrases) if p]
    return out


def _score(toks: list[str], spoken: str, ptoks: list[str]) -> float:
    if not ptoks:
        return 0.0
    overlap = len(set(toks) & set(ptoks)) / len(set(ptoks))
    fuzzy = difflib.SequenceMatcher(None, spoken, " ".join(ptoks)).ratio()
    score = max(overlap, fuzzy)
    if set(ptoks) <= set(toks):  # every candidate word was heard
        score = max(score, 0.95)
    # Word-prefix bonus: the recognizer clips word tails on a narrowband line
    # ("Basement" -> "Base", "Dining" -> "Din"). If a heard word is a clean
    # prefix of a candidate word (or vice versa), treat it as a strong match so
    # the right room wins decisively over incidental fuzzy overlap.
    for st in toks:
        if len(st) >= 3:
            for pt in ptoks:
                if len(pt) >= 3 and (pt.startswith(st) or st.startswith(pt)):
                    score = max(score, 0.9)
    return score


# Automation-intent phrases. A spoken "lights"/"automation"/"home control" at
# the operator jumps into the voice home-automation flow instead of room
# matching. Kept conservative: only a clear automation phrase wins, so a real
# room name ("Office", "Garage") always falls through to match() unchanged.
_AUTOMATION_WORDS = (
    "automation", "automations", "home automation", "home control",
    "control", "lights", "light", "lighting", "the lights",
)


def is_automation(transcript: str) -> bool:
    """True only when the transcript clearly asks for home automation / lights
    (so the operator sets OP_RESULT=automation); False otherwise → fall through
    to room matching. Delegates to lights_match when present, with a stdlib-only
    fallback so this module never hard-depends on the sibling at import."""
    try:
        import lights_match  # noqa: PLC0415  (sibling on the same sys.path)
        return lights_match.is_automation_request(transcript)
    except Exception:  # noqa: BLE001  (matcher missing/broken → safe local check)
        low = " " + re.sub(r"[^a-z0-9 ]+", " ", (transcript or "").lower()) + " "
        low = re.sub(r"\s+", " ", low)
        return any(f" {w} " in low for w in _AUTOMATION_WORDS)


# Multi-word first so "wake up call" matches before a bare "wake"/"call" could;
# all are phrases no room name contains, so a real room never trips this.
_WAKEUP_PHRASES = (
    "wake up call", "wakeup call", "wake me up", "wake up", "wakeup",
    "morning call", "alarm call", "set a wake", "set an alarm", "wake call",
)


def is_wakeup_request(transcript: str) -> bool:
    """True only when the caller clearly asks the operator for a wake-up/alarm,
    so it routes into the wake-up flow instead of a room connection. Conservative
    (whole-phrase, word-boundary) so an ordinary room name never trips it."""
    low = " " + re.sub(r"[^a-z0-9 ]+", " ", (transcript or "").lower()) + " "
    low = re.sub(r"\s+", " ", low)
    return any(f" {w} " in low for w in _WAKEUP_PHRASES)


# Other system features the operator can hand a caller off to (besides a room
# connection, wake-up, or lights). Grouped by the token the operator routes on;
# weather/power/house all reach the dial-a-status menu, so they share "status".
# Whole-phrase word-boundary matching (like the wake-up/automation gates). The
# caller (resolve_rooms_text) checks these AFTER a *confident* room match but
# BEFORE a low-confidence fuzzy one — so a handset named after a feature keyword
# ("Weather") still connects by name, yet a bare feature word ("page") isn't
# swallowed by an unrelated room it merely rhymes with ("Garage"). They also come
# before a confident match on part of a name that was not asked for (named_in_passing).
# Order below = precedence among the feature words themselves.
# Phrases are stored in NORMALIZED form (see feature_intent): apostrophes are
# dropped so contractions join — "who's" -> "whos", "what's" -> "whats" — because
# the transcript is normalized the same way before matching. Writing "who's here"
# here would be dead: it could never match the normalized "whos here".
_FEATURE_PHRASES = (
    ("directory", ("directory assistance", "directory", "phone book", "phonebook",
                   "phone directory", "room list", "list of rooms", "list the rooms",
                   "whos here", "who is here")),
    ("announce",  ("make an announcement", "an announcement", "announcement",
                   "announce", "over the speakers", "on the speakers")),
    ("page",      ("page everyone", "page everybody", "page all", "page the house",
                   "all call", "intercom", "page")),
    ("clock",     ("what time is it", "whats the time", "current time", "the time",
                   "time please", "tell me the time", "what time", "time is it",
                   "time", "the current time", "got the time", "clock")),
    ("status",    ("weather", "forecast", "temperature", "power", "battery",
                   "solar", "grid", "energy", "electricity", "charge",
                   "house status", "home status", "hows the house", "how is the house",
                   "thermostat", "status")),
)


def feature_intent(transcript: str) -> str | None:
    """The non-room system feature the caller is asking the operator to hand them
    off to, or None. One of: ``clock`` (talking clock), ``status`` (dial-a-status:
    weather/power/house), ``directory`` (directory assistance), ``announce``
    (announce to speakers), ``page`` (all-call intercom). Wake-up and lights are
    handled separately by is_wakeup_request / lights_match.is_automation_request,
    which the operator checks first."""
    # Drop apostrophes FIRST (so contractions join: "who's" -> "whos"), then map
    # every other non-alphanumeric run to a single space; whole-phrase boundaries
    # come from the leading/trailing space. _FEATURE_PHRASES is stored to match.
    low = re.sub(r"['’]", "", (transcript or "").lower())
    low = " " + re.sub(r"[^a-z0-9 ]+", " ", low) + " "
    low = re.sub(r"\s+", " ", low)
    for token, phrases in _FEATURE_PHRASES:
        if any(f" {p} " in low for p in phrases):
            return token
    return None


# In a request to page, these are every phone and not a room,
_EVERY_PHONE = frozenset(("all", "every", "everybody", "everyone"))
# and so are these with no other word beside them. With one they may be half of a
# name, the other half misheard: "the pull house".
_THE_HOUSE = frozenset(("entire", "home", "house", "phone", "phones", "whole"))
# Every phone, whatever else is said, unless it is ruled out ("Don't page
# everyone, page Will."). The filler words are gone: "page the whole house".
_PAGE_ALL = re.compile(r"(?<!\bdont )\bpage (?:all|every|everybody|everyone"
                       r"|(?:entire |whole )?house)\b")
# In a request that names no one room, so is this, wherever it stands: "Do a whole
# house page."
_WHOLE_HOUSE = re.compile(r"(?<!\bdont )(?<!\bdont page )\b(?:every phone|(?:entire|whole) house)\b")
# The words that ask for it, which say nothing of whom to page. "Can you page" is
# no sign of a Candace, nor "will you" of a Willow; "Page Will, I need him" is.
_PAGING = frozenset(("page", "intercom", "ring", "buzz", "give", "send"))
_ASKING = re.compile(r"(?<!\bpage )\b(?:can|could|will|would) (?:you|we|i|someone|somebody)\b"
                     r"|\b(?:send|put|get) (?:a page )?out\b")


def _words(text: str) -> list[str]:
    """Every word, filler too. "Don't" is one word, so not the whole name Don; the
    "s" of "Tom's" stands apart, and leaves Tom."""
    text = re.sub(r"n['’]t\b", "nt", (text or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", text).split()


def _paged(transcript: str) -> list[str] | None:
    """The words of a request to page that may say whom to page, or none when it
    is for every phone. None when it is no such request.

      "All right, page Will."  -> ["right", "will"]
      "Page the whole house."  -> []
      "What time is it?"       -> None"""
    heard = _words(transcript)
    if "page" not in heard and feature_intent(transcript) != "page":
        return None
    said = [w for w in _ASKING.sub(" ", " ".join(heard)).split()
            if w not in FILLER and w not in _HESITATIONS]
    if _PAGE_ALL.search(" ".join(said)):
        return []
    said = [w for w in said if w not in _PAGING and w not in _EVERY_PHONE]
    return [] if set(said) <= _THE_HOUSE else said


def named_in_passing(transcript: str, ext: str, rooms: list[dict],
                     synonyms: dict | None = None) -> bool:
    """Whether a request for a feature holds the name of room ``ext`` only by
    accident. match() takes a word that begins a room's word, or is begun by one,
    for the name with its end cut off or misheard, and any word of a request can
    be that. Beside a feature word it is a sign of the room only when

    - the whole name was heard, as it is written or split or run together,
    - the name, cut short or not, is all that was said, or
    - the request is to page, and it was not the words for every phone, or those
      that ask, that made the match. A wrong answer here rings one phone; to page
      instead would ring them all.

      "Is the power off?"                 Office    -> True
      "Is the power off in the office?"   Office    -> False
      "Is the grid up in the back yard?"  Backyard  -> False
      "Solar."                            Solarium  -> False
      "The time, please."                 Tim       -> True
      "Page the kitch."                   Kitchen   -> False
    """
    heard = _words(transcript)
    spelled = [NUM_WORDS.get(w, w) for w in heard]
    runs = {"".join(spelled[i:i + n]) for i in range(len(spelled)) for n in (1, 2, 3, 4)}
    # "Is the power on?" says more than the start of "Power Room".
    said = [w for w in heard if w not in _HESITATIONS and (w not in FILLER or w in ("is", "on"))]
    paged = _paged(transcript)
    names = [str(r.get("name", ext)) for r in rooms if str(r.get("ext", "")).strip() == ext]
    for name in names + list((synonyms or {}).get(ext, [])):
        ptoks = normalize(name)
        if not ptoks:
            continue
        # "room" is no sign of which room, and it is part of the name all the same.
        words = [w for w in _words(name) if w == "room" or w not in FILLER]
        whole = {NUM_WORDS.get(w, w) for w in words}
        if whole <= runs or "".join(NUM_WORDS.get(w, w) for w in _words(name)) in runs:
            return False
        if (all(any(w.startswith(h) for w in words) for h in said)
                and not set(said) <= _EVERY_PHONE):          # "All call." is no Allison
            return False
        if paged is None:
            # All that was said, and misheard by a letter: "Power room." for the
            # Powder Room.
            told = " ".join(w for w in heard if w == "room" or w not in FILLER)
            if difflib.SequenceMatcher(None, told, " ".join(words)).ratio() >= _NAME_CONFIDENT:
                return False
        elif _score(paged, " ".join(paged), ptoks) >= _NAME_CONFIDENT:
            return False
    return True


def match(transcript: str, rooms: list[dict], synonyms: dict | None = None,
          threshold: float = 0.6, margin: float = 0.08) -> tuple[str | None, float, str]:
    """Resolve a transcript to an extension. See module docstring."""
    toks = normalize(transcript)
    if not toks:
        return None, 0.0, "empty"
    valid = {str(r.get("ext", "")).strip() for r in rooms if str(r.get("ext", "")).strip()}
    heard = _number_tokens(transcript)

    ext = _spoken_ext(heard, valid)
    if ext:
        return ext, 1.0, "number"
    words = [t for t in heard if t != _BREAK]
    if words != toks:
        # A quantity was said and dropped ("It's seventy-two degrees."), so what
        # is left is no mumbled room name: only a room clearly named counts.
        threshold = max(threshold, _NAME_CONFIDENT)
    named = _match_words(words, rooms, synonyms, threshold, margin, transcript)
    # A room clearly named wins over a number pieced together across a pause:
    # "Seventy. One moment, the kitchen." is the kitchen, not 71.
    if named[0] is None or named[1] < _NAME_CONFIDENT:
        ext = _spoken_ext(_without_pauses(heard), valid)
        if ext:
            return ext, _PIECED_SCORE, "number"
    return named


# What may stand inside a name and still leave it said as one.
_INSIDE_A_NAME = _HESITATIONS | {"uh", "um", "er", "ah", "room"}

# What may follow the number that ends a name. Before any other word it may be a
# count: "the office one more time" is no Office One.
_AFTER_A_NUMBER = r"(?:\.|" + "|".join(sorted(FILLER | {"now", "thank", "thanks"})) + r")"
# Right before a name these make it another room's: "the second guest bath".
_NO_ORDINAL = "".join(rf"(?<!\b{w} )" for w in (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth",
    "tenth")) + "".join(rf"(?<!\d{end} )" for end in ("st", "nd", "rd", "th"))


def _is_number(word: str) -> bool:
    """A number, in digits or as a word. "Oh" is one only among others."""
    return word.isdigit() or (word in NUM_WORDS and word != "oh")


def _as_said(text: str) -> str:
    """``text`` as one string of words with nothing taken out that keeps two of
    them apart: the filler stays, and a "." stands for each pause. Only what may
    stand inside a name goes (_INSIDE_A_NAME)."""
    text = re.sub(r"[^a-z0-9.]+", " ", _CLAUSE_PUNCT.sub(" . ", text.lower()))
    return " ".join(w for w in text.split() if w not in _INSIDE_A_NAME)


def _without_name(said: str, name: str) -> str:
    """``said`` with a "." for each time ``name`` was said in it as one phrase.
    Both are as _as_said() gives them, ``said`` with a space at either end."""
    after = rf"(?={_AFTER_A_NUMBER} |$)" if _is_number(name.split(" ")[-1]) else ""
    return re.sub(rf"(?<= ){_NO_ORDINAL}{re.escape(name)} {after}", ". ", said)


def _longest_name(tied: list[str], rooms: list[dict], synonyms: dict | None,
                  transcript: str) -> str | None:
    """Of rooms whose names were heard equally well, the one whose name holds all
    the others': "outdoor kitchen" says Kitchen too, and means the other. None
    unless it was said as one, and what else was said names none of the others
    whole and holds no number, which may be the end of another room's name:

      "The outdoor kitchen."                Kitchen, Outdoor Kitchen -> the latter
      "The kitchen, or the outdoor kitchen" Kitchen, Outdoor Kitchen -> None
      "I'm home. Get me the office."        Office, Home Office      -> None
      "The guest bath two."                 Bath, Guest Bath, Guest Bath 2 -> None"""
    said = f" {_as_said(transcript)} "
    toks = set(normalize(transcript))
    names: dict[str, list[tuple[set[str], str]]] = {ext: [] for ext in tied}
    for r in rooms:
        ext = str(r.get("ext", "")).strip()
        for name in [str(r.get("name", ext)), *(synonyms or {}).get(ext, [])] if ext in names else []:
            words = set(normalize(name))
            if words and words <= toks:
                names[ext].append((words, name))
    for ext in tied:
        others = [names[o] for o in tied if o != ext]
        for words, name in names[ext]:
            # As it is written, or without its stops ("Mr. Smith's Office").
            written = _as_said(name)
            plain = " ".join(w for w in written.split() if w != _BREAK)
            rest = _without_name(_without_name(said, written), plain)
            left = set(normalize(rest))
            if not any(map(_is_number, left)) and all(
                    theirs and all(w < words and not w <= left for w, _n in theirs)
                    for theirs in others):
                return ext
    return None


def page_which(transcript: str, rooms: list[dict], synonyms: dict | None = None,
               threshold: float = 0.6, margin: float = 0.08) -> str:
    """What a request to page is for when match() found it ambiguous: the room its
    telling words name (_paged), "" when they fit two rooms, for the operator to
    ask again, and "page", every phone, when they name none."""
    said = " ".join(w for w in _words(transcript) if w not in FILLER and w not in _HESITATIONS)
    if _WHOLE_HOUSE.search(said):
        return "page"
    ext, score, _reason = _match_words(_paged(transcript) or [], rooms, synonyms, threshold, margin,
                                       transcript)
    return "page" if score < _NAME_CONFIDENT else ext or ""


def _match_words(toks: list[str], rooms: list[dict], synonyms: dict | None,
                 threshold: float, margin: float,
                 transcript: str) -> tuple[str | None, float, str]:
    """The room-name half of match(): score ``toks``, the telling words of
    ``transcript``, against every room's name and synonyms."""
    if not toks:
        return None, 0.0, "nomatch"
    candidates = _candidate_phrases(rooms, synonyms)
    # Only number words, and they name no room: the caller said a number, so do
    # not fuzz it into a name ("Seventy." -> "Basement", "forty" -> "Foyer").
    # A room whose name or synonym holds every word said still gets scored, so
    # "two" can reach "Bedroom Two" and "twelve" a room called "Twelve".
    if _all_number_words(toks) and not any(
            set(toks) <= set(p) for phrases in candidates.values() for p in phrases):
        return None, 0.0, "nomatch"

    spoken = " ".join(toks)
    scored = sorted(
        ((ext, max((_score(toks, spoken, p) for p in phrases), default=0.0))
         for ext, phrases in candidates.items()),
        key=lambda kv: kv[1], reverse=True,
    )
    if not scored or scored[0][1] < threshold:
        return None, round(scored[0][1], 3) if scored else 0.0, "nomatch"
    # Anti-misroute: reject a near-tie between two plausible rooms.
    best, score = scored[0]
    tied = [ext for ext, s in scored if s >= threshold and score - s < margin]
    if len(tied) > 1:
        best = _longest_name(tied, rooms, synonyms, transcript)
        if best is None:
            return None, round(score, 3), "ambiguous"
    return best, round(score, 3), "name"


# --------------------------------------------------------------------------- #
# Self-test:  python3 match.py
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    rooms = [
        {"ext": "11", "name": "Kitchen"},
        {"ext": "12", "name": "Living Room"},
        {"ext": "14", "name": "Master Bedroom"},
        {"ext": "15", "name": "Study"},
        {"ext": "17", "name": "Workshop"},
    ]
    syn = {"15": ["office", "den"], "17": ["garage", "shop"]}
    cases = [
        ("kitchen", "11"), ("the living room please", "12"), ("uh, master bedroom", "14"),
        ("connect me to the study", "15"), ("office", "15"), ("the garage", "17"),
        ("kitchin", "11"), ("living", "12"), ("extension eleven", "11"),
        ("one four", "14"), ("17", "17"), ("master", "14"),
        ("kitch", "11"), ("the work", "17"),       # recognizer-clipped word -> prefix match
        ("nobody", None), ("the basement", None), ("", None),
    ]
    passed = 0
    for transcript, expected in cases:
        got, score, reason = match(transcript, rooms, syn)
        ok = got == expected
        passed += ok
        print(f"  [{'ok ' if ok else 'FAIL'}] {transcript!r:34} -> ext={got} ({reason}, {score})  exp {expected}")
    # Ambiguity: two rooms whose names collide under fuzzing should re-prompt, not guess.
    amb_rooms = [{"ext": "21", "name": "Bedroom One"}, {"ext": "22", "name": "Bedroom Two"}]
    got, score, reason = match("bedroom", amb_rooms)
    amb_ok = got is None and reason == "ambiguous"
    passed += amb_ok
    print(f"  [{'ok ' if amb_ok else 'FAIL'}] {'bedroom (ambiguous)':34} -> ext={got} ({reason}, {score})  exp None/ambiguous")
    # Real-world regression: whisper clipped "Basement" -> "Base." over the
    # narrowband line; the prefix bonus must resolve it to Basement (was an
    # ambiguous tie with Master Bedroom before).
    prod = [{"ext": "14", "name": "Master Bedroom"}, {"ext": "18", "name": "Basement"}]
    got, score, reason = match("Base.", prod)
    base_ok = got == "18"
    passed += base_ok
    print(f"  [{'ok ' if base_ok else 'FAIL'}] {'Base. -> Basement':34} -> ext={got} ({reason}, {score})  exp 18")
    total = len(cases) + 2
    print(f"\n{passed}/{total} passed")
    raise SystemExit(0 if passed == total else 1)
