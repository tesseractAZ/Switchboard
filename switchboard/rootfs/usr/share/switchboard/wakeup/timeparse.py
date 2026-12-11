"""Parse a spoken time into "HH:MM" (24-hour), or None.

Rotary phones can't key in digits mid-call, so a wake-up time is *spoken* and
transcribed by whisper. whisper's output for a time is varied — "seven a m",
"7:30", "half past six", "quarter to eight", "nineteen thirty", "noon" — so this
parser is deliberately forgiving. It never has to be perfect: the wake-up flow
stores the parsed time and reads it back, and a wrong time is corrected by
dialling the wake-up code again.

Pure + stdlib; unit-tested in tests/test_wakeup.py.
"""

from __future__ import annotations

import re

_ONES = {
    "zero": 0, "oh": 0, "o": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}
# The ways whisper writes a zero, and the words that make a count a duration.
_ZEROS = ("oh", "o", "zero", "0", "00")
_DURATION = frozenset({"more", "minute", "minutes", "min", "mins", "second", "seconds",
                       "sec", "secs", "moment", "hour", "hours"})


# A hesitation, spelled as whisper spells it ("um", "umm", "aum", "uh", "er").
_HESITATION = re.compile(r"u+[hm]+|a+(?:h+|um+)|e+r+m*|h?m+|yes|yeah")


def _nonzero(word: str) -> bool:
    """Is `word` a number other than zero (a number word, a tens word, digits)?"""
    return ((word in _ONES and _ONES[word] > 0) or word in _TENS
            or (word.isdigit() and int(word) > 0))


# Words that take back what was said before them: "seven thirty, no, six thirty".
# Each counts only between a time and something that can replace it (see _read),
# so "actually, seven" and "make it seven" are the lead-ins they always were.
_TAKE_BACK = re.compile(
    r"\b(?:no(?! (?:later|earlier|sooner|more|less)\b)|sorry|wait|actually|i mean|"
    r"(?<!to )(?<!can )(?<!could )make (?:it|that)(?! (?:in )?by\b)|scratch that|"
    r"change (?:it|that)|"
    r"correction|rather(?! than\b))\b")
# Words that refuse what comes after them.
_REFUSE = re.compile(r"\b(?:not|instead of|rather than)\b")
# Words that make a piece of a reply more than a bare number.
_CLOCK_WORDS = frozenset({"past", "to", "after", "til", "till", "before", "oclock",
                          "hundred", "noon", "midnight"})
# Words that may stand with the time a caller goes on to after a take-back. With
# any other ("make it two rings", "sorry, this is extension twelve") its number
# may be no time at all.
_BESIDE_A_TIME = frozenset("""
    am pm morning afternoon evening night tonight today tomorrow monday tuesday
    wednesday thursday friday saturday sunday in the at on by about around for to a
    please thanks thank you okay ok well then wake me up call set
    make it that change i s d m ll said say mean meant want wanted need would like
    be is was let lets instead better sorry no wait actually rather
""".split())


def _beside_a_time(w: str) -> bool:
    return w in _BESIDE_A_TIME or bool(_HESITATION.fullmatch(w))


def _clauses(text: str) -> str:
    """`text` in lower case, letters, digits and colons only, with each comma,
    full stop and the like as a "|" of its own: "Six thirty. Seven a.m." is
    "six thirty | seven am". The stop inside a clock reading ("6.30", as whisper
    often writes one) is a space, not a "|"."""
    t = (text or "").lower().strip()
    t = t.replace("a.m.", " am ").replace("p.m.", " pm ")
    t = t.replace("o'clock", " oclock ").replace("o' clock", " oclock ").replace("o clock", " oclock ")
    t = re.sub(r"\ba\.?\s*m\b", " am ", t)
    t = re.sub(r"\bp\.?\s*m\b", " pm ", t)
    t = t.replace("-", " ")
    t = re.sub(r"(?<![\d:.])(\d{1,2})[.,]\s*(?=\d\d\b(?!:))", r"\1 ", t)
    t = re.sub(r"[.,;!?]", " | ", t)
    t = re.sub(r"[^a-z0-9:| ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    # "Twelve o'clock, midnight" is one time.
    return re.sub(r"\b((?:twelve|12)(?: oclock|:00)?) \| (?=midnight\b)", r"\1 ", t)


def _plain(clauses: str) -> str:
    """_clauses' text without its "|" marks."""
    return re.sub(r"[| ]+", " ", clauses).strip()


def _ampm(text: str):
    """Return 'am'/'pm'/None inferred from the phrase."""
    if " pm " in f" {text} " or "evening" in text or "tonight" in text or "afternoon" in text or "night" in text:
        return "pm"
    if " am " in f" {text} " or "morning" in text:
        return "am"
    return None


def _lead_trim(tokens):
    """Drop leading disfluency / lead-in words until the first time-bearing token.

    whisper prepends things the fixed strip-list on the core doesn't cover — "um",
    "uh", "so", "okay", "make it", "how about", "around", "like" — and the word-
    number branches below require an anchor at tokens[0]. Advance to the first token
    that is a number word, quarter/half, or contains a digit; if there is no such
    anchor, leave the tokens as-is (they'll fail to parse -> None, unchanged)."""
    for i, w in enumerate(tokens):
        if w in _ONES or w in _TENS or w in ("quarter", "half") or any(c.isdigit() for c in w):
            return tokens[i:]
    return tokens


def _two_word_number(tokens):
    """Consume a 1-or-2 word cardinal from the front of tokens -> (value, rest).
    Handles "twenty three", "thirty", "seven". Returns (None, tokens) if none."""
    if not tokens:
        return None, tokens
    w = tokens[0]
    if w.isdigit():
        return int(w), tokens[1:]
    if w in _TENS:
        if len(tokens) > 1 and tokens[1] in _ONES and 1 <= _ONES[tokens[1]] <= 9:
            return _TENS[w] + _ONES[tokens[1]], tokens[2:]
        return _TENS[w], tokens[1:]
    if w in _ONES:
        return _ONES[w], tokens[1:]
    return None, tokens


def _apply_ampm(h: int, m: int, ampm) -> str:
    if not (0 <= m <= 59):
        return None
    if ampm == "am":
        if h == 12:
            h = 0
        elif not (1 <= h <= 12):
            return None
    elif ampm == "pm":
        if h == 12:
            pass
        elif 1 <= h <= 11:
            h += 12
        elif not (0 <= h <= 23):
            return None
    else:
        # No am/pm said. A wake-up is almost always a morning, so 1-11 -> AM;
        # 12 -> noon; 13-23 already 24h.
        if not (0 <= h <= 23):
            return None
    if not (0 <= h <= 23):
        return None
    return f"{h:02d}:{m:02d}"


def _core(t: str) -> str:
    """The words of `t` that can carry a time: the am/pm, time-of-day and lead-in
    words are dropped, and so is everything before the first number."""
    core = re.sub(r"\b(am|pm|morning|evening|afternoon|night|tonight|at|the|in|please|wake|me|up|call|for|a|set)\b", " ", t)
    # Drop any leading disfluency/lead-in so "um seven thirty" / "make it seven
    # thirty" parse like "seven thirty" (the word-number branches need an anchor
    # at the front). The digit-clock/noon/midnight paths read the full text, so
    # they are already filler-robust and unaffected.
    return " ".join(_lead_trim(core.split()))


def _without_repeat(tokens):
    """`tokens` with a time said twice in a row said once: "six thirty six
    thirty" is "six thirty", and "six six thirty" (an hour said twice before its
    minutes) the same. Read left to right, the tens word took the repeat's hour as
    its unit, and 6:36 was set.

    Only number and clock words are compared, so "six thirty yes six thirty" is a
    repeat too; but an hour said before its minutes is one only with nothing but a
    hesitation between ("seven, not seven thirty" is 7:00). A repeated bare hour is
    one only from 1 to 9: 6:06 is said "six oh six", but "ten ten" is 10:10 and
    "twenty one twenty one" 21:21, and "06 06" is a clock reading. Nothing is taken
    as a repeat where a length of time is named (see _DURATION)."""
    if any(w in _DURATION for w in tokens):
        return tokens
    words = [w for w in tokens if _time_word(w)]
    while words and words[-1] in _ZEROS:        # a closing "Oh, thank you" or "O.K."
        words.pop()
    n = len(words)
    if (n > 2 and [w for w in tokens if not _HESITATION.fullmatch(w)][:2] == words[:2]
            and words[0] == words[1] != words[2] and words[2] not in _CLOCK_WORDS):
        hour, minutes = _two_word_number(words[:1])[0], _two_word_number(words[2:])[0]
        if hour is not None and (1 <= hour <= 9 or (
                10 <= hour <= 12 and tokens[:3] == words[:3] and not 1 <= (minutes or 0) <= 12)):
            return words[1:]
    for k in range(1, n // 2 + 1):
        # "Ten to ten. I want to sleep" is not "ten to" said twice.
        if (n % k == 0 and words == words[:k] * (n // k)
                and words[k - 1] not in ("past", "to", "after", "til", "till", "before")):
            hour, rest = _two_word_number(words[:k])
            if hour is not None and not rest and (
                    not 1 <= hour <= 9 or words[0].startswith("0")):
                continue
            return words[:k]
    return tokens


def _time_word(w: str) -> bool:
    """Is `w` a word a spoken time is made of?"""
    return (w in _ONES or w in _TENS or w in _CLOCK_WORDS or w in ("quarter", "half")
            or any(c.isdigit() for c in w))


def _has_number(t: str) -> bool:
    """Is there a number, noon or midnight in `t`?"""
    return any(w in _ONES or w in _TENS or w in ("noon", "midnight")
               or any(c.isdigit() for c in w) for w in t.split())


def _has_minutes(t: str) -> bool:
    """Does `t` say more than an hour: "six thirty", "6:30", "630", "quarter past
    six", "six o'clock", "noon"?"""
    if re.search(r"\b(\d{1,2}:\d{2}|\d{3,4})\b", t):
        return True
    words = _core(t).split()
    if len(words) > 1 and words[0] in _ZEROS:
        words = words[1:]
    hour, rest = _two_word_number(words)
    return (any(w in _CLOCK_WORDS for w in words)
            or (hour is not None and bool(rest) and (rest[0] in _ZEROS or _nonzero(rest[0]))))


def _whole_times(clauses: str, ampm) -> list:
    """Each time in a reply (_clauses' text) that stands on its own, as HH:MM.

    An am/pm ends a time, and so does a comma or a full stop after an hour with
    its minutes. A bare number beside a comma is not a time by itself: whisper
    puts a comma inside one ("Six, ten a.m.", "Six forty, five a.m."). What is
    refused after a time ("seven thirty, not six thirty") is not one either."""
    out: list = []
    clauses = re.sub(r"\b(twenty|thirty|forty|fifty) \| (one|two|three|four|five|six|seven|"
                     r"eight|nine)(?= ?(?:\||am\b|pm\b|$))", r"\1 \2", clauses)
    parts = re.split(r"\b(am|pm)\b", clauses)
    said = False
    for i in range(0, len(parts), 2):
        mark = parts[i + 1] if i + 1 < len(parts) else None
        pieces = []
        for piece in parts[i].split("|"):
            refused = _REFUSE.search(piece)
            if refused and (said or _has_number(piece[:refused.start()])):
                piece = piece[:refused.start()]
            if _has_number(piece):
                pieces.append(piece.strip())
                said = True
        whole = [p for p in pieces if _has_minutes(p)]
        if not whole and len(pieces) == 1:
            # A bare hour with its own am/pm ("six am"), or one said alone after a
            # time that had one ("six am six").
            hour, rest = _two_word_number(_core(pieces[0]).split())
            if hour is not None and 1 <= hour <= 12 and not rest and (
                    mark or (i > 0 and pieces[0] == _core(pieces[0]))):
                whole = pieces
        out += [hhmm for hhmm in (_parse_one(p, mark or ampm) for p in whole) if hhmm]
    return out


def _settle(clauses: str, ampm):
    """_read for a reply with nothing taken back in it."""
    times = _whole_times(clauses, ampm)
    if len(times) > 1:
        # Said more than once: the same time is that time, and two different ones
        # are not settled by anything else in the reply.
        return (times[0], False) if len(set(times)) == 1 else (None, True)
    return _parse_one(_plain(clauses), ampm), False


def _read(clauses: str):
    """(HH:MM or None, unsettled) for a reply (_clauses' text). `unsettled` is True
    when the reply says times and does not settle on one, so the time is None
    and the caller has to be asked again. Where it can be doubted which is
    meant, it is: a question more costs less than a wake-up at the wrong time."""
    t = _plain(clauses)
    ampm = _ampm(t)
    if re.search(r"\bnot\b", t):
        # "not six thirty, seven", "it's not six but seven", and "six, not am, pm"
        # either way round.
        numbers = [p for p in re.split(r"\||\bbut\b", clauses) if _has_number(p)]
        refused = len(numbers) > 1 and re.search(r"(?<!why )\bnot\b", numbers[0])
        if refused and not _has_number(numbers[0][:refused.start()]):
            return None, True
        if (_has_number(t) and re.search(r"\b(am|morning)\b", t)
                and re.search(r"\b(pm|afternoon|evening|night|tonight)\b", t)):
            return None, True
    # "change it from six to seven" is not six minutes to seven.
    m = re.search(r"\bfrom\b(.*)\bto\b(.*)", t)
    if m and _parse_one(m[1].strip(), ampm) and _parse_one(m[2].strip(), ampm):
        return None, True
    # "seven thirty, no, six thirty": the time after the last take-back counts.
    for m in reversed(list(_TAKE_BACK.finditer(clauses))):
        before, after = _plain(clauses[:m.start()]), clauses[m.end():]
        first = _parse_one(before, _ampm(before))
        if first is None or re.match(r"[| ]*not\b", after):
            continue                # no time yet to take back, or the same one again
        heard = _plain(after)
        said = _ampm(heard)
        numbers = [p for p in after.split("|") if _has_number(p)]
        if not numbers:
            if said and all(_beside_a_time(w) for w in heard.split()):
                return _parse_one(before, said), False     # "seven pm, no, am"
            continue
        up_to = _plain(after[:after.rindex(numbers[-1]) + len(numbers[-1])])
        if (not all(_time_word(w) or _beside_a_time(w) for w in up_to.split())
                or re.search(r"\bbe in (?:at|by)\b", up_to)):
            return None, True
        words = [w for w in heard.split() if _time_word(w)]
        if len(words) > 1 and words[0] in _ZEROS:
            words = words[1:]
        number, rest = _two_word_number(words)
        if number is not None and not rest and number < 100:
            # A bare number: an hour, or the minutes of the time before it?
            highest = 12 if said or first.endswith(":00") else 9
            if not 1 <= number <= highest:
                return None, True
        hhmm, unsettled = _settle(after, said or _ampm(before))
        return hhmm, unsettled or hhmm is None
    return _settle(clauses, ampm)


def parse(text: str):
    """"HH:MM" for a spoken time, or None: no time, or more than one (see
    unsettled)."""
    return _read(_clauses(text))[0]


def unsettled(text: str) -> bool:
    """Does `text` say times without settling on one ("six thirty. seven
    thirty.")? parse gives None for it, but it is not a reply with no time in it:
    time_reply (switchboard-stt) never takes it as a cancel."""
    return _read(_clauses(text))[1]


def _parse_one(t: str, ampm):
    """"HH:MM" or None for `t` (_plain's text) read as one time."""
    if not t:
        return None
    core = _core(t)

    # Word-boundary match so "afternoon" doesn't trigger "noon". Skip when a
    # relative phrase is present ("half past noon") so it falls through rather
    # than confidently returning the wrong 12:00.
    _rel = re.search(r"\b(past|to|after|til|till|before)\b", core)
    if not _rel:
        if re.search(r"\bnoon\b", t):
            return "12:00"
        if re.search(r"\bmidnight\b", t):
            return "00:00"

    # Digit clock: 7:30, 07:30, 19:30
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", t)
    if m:
        return _apply_ampm(int(m.group(1)), int(m.group(2)), ampm)

    # Bare 3-4 digit military-ish: "0730", "730", "1930"
    m = re.fullmatch(r"(\d{3,4})", core)
    if m:
        v = m.group(1).zfill(4)
        return _apply_ampm(int(v[:2]), int(v[2:]), ampm)

    tokens = core.split()

    # A leading "oh"/"zero"/"o" is filler before a military-style time
    # ("oh seven hundred" -> 07:00, "zero seven thirty" -> 07:30) — don't consume
    # it as hour 0. (An "oh" between hour and minutes is handled separately.)
    if len(tokens) > 1 and tokens[0] in ("oh", "o", "zero"):
        tokens = tokens[1:]
    tokens = _without_repeat(tokens)

    # "(quarter|half) (past|to) <hour>"  and  "<minutes> (past|to) <hour>"
    if "past" in tokens or "to" in tokens or "after" in tokens or "til" in tokens or "till" in tokens or "before" in tokens:
        rel = "to" if ("to" in tokens or "til" in tokens or "till" in tokens or "before" in tokens) else "past"
        idx = next((i for i, w in enumerate(tokens) if w in ("past", "to", "after", "til", "till", "before")), None)
        if idx is not None:
            left = tokens[:idx]
            right = tokens[idx + 1:]
            # minutes from the left side
            if left and left[0] == "quarter":
                mins = 15
            elif left and left[0] == "half":
                mins = 30
            else:
                mins, _ = _two_word_number(left)
            hour, _ = _two_word_number(right)
            if mins is not None and hour is not None:
                if rel == "to":
                    # "ten to seven" = 10 min before the 7 o'clock target. Resolve
                    # the TARGET hour with am/pm FIRST (base = HH:00), then subtract
                    # the minutes — otherwise decrementing 1->0 before am/pm turns
                    # "quarter to one pm" into 00:45 instead of 12:45.
                    base = _apply_ampm(hour, 0, ampm)
                    if base is None:
                        return None
                    total = (int(base[:2]) * 60 - (mins % 60)) % (24 * 60)
                    return f"{total // 60:02d}:{total % 60:02d}"
                return _apply_ampm(hour, mins % 60, ampm)

    # "<hour> hundred"  (e.g. "seven hundred" -> 7:00, "nineteen hundred")
    if "hundred" in tokens:
        hi = tokens.index("hundred")
        hour, _ = _two_word_number(tokens[:hi])
        if hour is not None:
            return _apply_ampm(hour, 0, ampm)

    # "<hour> oclock"
    if "oclock" in tokens:
        hour, _ = _two_word_number(tokens[: tokens.index("oclock")])
        if hour is not None:
            return _apply_ampm(hour, 0, ampm)

    # A zero with no other number after it is not a time. whisper writes a
    # breath, a cough or a clipped word as "Oh." / "O." / "0.", and noise as a
    # repetition loop ("Oh, oh, oh."); read as the hour 0 each set 00:00, which
    # at the change prompt silently REPLACED a 6:30 wake-up with midnight.
    # "zero zero thirty" (00:30) and "oh oh five" keep their minutes; "oh seven
    # hundred", "seven oh five", "midnight" and a digit clock are read above or
    # never start with a zero.
    if tokens and tokens[0] in _ZEROS and not any(_nonzero(w) for w in tokens[1:]):
        return None
    # A count followed by a length of time is not a clock time: "ten more
    # minutes" (a caller dialling in mid-ring to snooze) set 10:00 and "one
    # second" 01:00, each replacing the wake-up. Relative times ("ten past
    # seven", "five to six") are read above and never reach here.
    if any(w in _DURATION for w in tokens[1:]):
        return None

    # "<hour> [oh] <minutes>" / "<hour> <minutes>" / bare "<hour>"
    hour, rest = _two_word_number(tokens)
    if hour is None:
        return None
    if not rest:
        return _apply_ampm(hour, 0, ampm)
    # "<hour> oh <m>" -> minutes 0X
    if rest[0] in ("oh", "o", "zero") and len(rest) > 1:
        lo, _ = _two_word_number(rest[1:])
        if lo is not None and lo < 10:
            return _apply_ampm(hour, lo, ampm)
    mins, _ = _two_word_number(rest)
    if mins is not None:
        # A "military" reading like "nineteen thirty" -> 19:30 keeps hour as-is.
        return _apply_ampm(hour, mins, ampm)
    return _apply_ampm(hour, 0, ampm)
