"""The pieces of v0.130.3's wake-up changes, one at a time.

    python3 -m pytest switchboard/tests/test_wakeup_dial_in.py

★ 2026-12-12. Ext 79's 07:15 wake-up was ringing when that handset dialled the
wake-up code. The call asked for a time, the room was rung again a minute later,
and nothing recorded how the first ring ended. test_wakeup_snooze.py replays the
morning through the real scheduler; this file pins each part on its own:

  * which channels the dial-32 AGI hangs up, and which it never touches;
  * the ledger reader that says a ring is still open;
  * "tomorrow" in a read-back, and the date rule it shares with the scheduler;
  * the `failed` handler's ring-ended row;
  * the dialplan and the originate that carry it.
"""
import contextlib
import datetime
import io
import json
import os
import re
import sys
import time
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / "rootfs" / "usr" / "share" / "switchboard"
AGI_DIR = ROOT / "rootfs" / "var" / "lib" / "asterisk" / "agi-bin"


@pytest.fixture
def mst():
    """The live zone, MST (UTC-7, no daylight saving), as a POSIX TZ string."""
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "MST7"
    time.tzset()
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


def L(y, mo, d, h, mi, s=0) -> float:
    """An epoch for a LOCAL wall-clock time (under the `mst` fixture)."""
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


def _clocked(clock):
    class _DT(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(clock[0], tz)
    return types.SimpleNamespace(datetime=_DT, timezone=datetime.timezone,
                                 timedelta=datetime.timedelta)


class _Parts:
    """The real store, ledger and dial-32 AGI on one clock."""

    def __init__(self, tmp_path):
        self.clock = [L(2026, 12, 12, 7, 15, 19)]
        self.store = SourceFileLoader("store_dial_in", str(SHARE / "wakeup" / "store.py")).load_module()
        self.store.PATH = str(tmp_path / "wakeups.json")
        self.store.datetime = _clocked(self.clock)
        self.delivery = SourceFileLoader(
            "delivery_dial_in", str(SHARE / "webui" / "delivery.py")).load_module()
        self.delivery.OUTCOME_PATH = str(tmp_path / "delivery-outcomes.jsonl")
        self.delivery.datetime = _clocked(self.clock)
        saved_mods = {k: sys.modules.get(k) for k in ("store", "delivery")}
        saved_path = list(sys.path)
        sys.modules["store"] = self.store
        sys.modules["delivery"] = self.delivery
        try:
            self.agi = SourceFileLoader(
                "wakeup_agi_dial_in", str(AGI_DIR / "switchboard-wakeup.agi")).load_module()
        finally:
            sys.path[:] = saved_path
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.sent = []

    def at(self, t):
        self.clock[0] = t
        return self

    def row(self, ext, outcome, **extra):
        self.delivery.record(ext, "wakeup", outcome, **extra)

    def rows(self):
        p = Path(self.delivery.OUTCOME_PATH)
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] \
            if p.exists() else []


@pytest.fixture
def parts(tmp_path, mst):
    return _Parts(tmp_path)


# --------------------------------------------------------------------------- #
# 1. Which channels the dial-32 AGI hangs up.
# --------------------------------------------------------------------------- #
class _Pbx:
    """Answers the AGI's GET FULL VARIABLE / EXEC the way Asterisk does, over a
    table of live channels and their variables."""

    def __init__(self, channels):
        self.channels = channels
        self.hung_up = []

    def __call__(self, cmd):
        m = re.fullmatch(r'GET FULL VARIABLE "\$\{CHANNELS\((.*)\)\}"', cmd)
        if m:
            names = [n for n in self.channels if re.search(m.group(1), n)]
            return f"200 result=1 ({' '.join(names)})"
        m = re.fullmatch(r'GET FULL VARIABLE "\$\{IMPORT\(([^,]+),(\w+)\)\}"', cmd)
        if m:
            return f"200 result=1 ({self.channels.get(m.group(1), {}).get(m.group(2), '')})"
        m = re.fullmatch(r"EXEC SoftHangup (\S+)", cmd)
        if m:
            self.hung_up.append(m.group(1))
            return "200 result=0"
        return "200 result=0"


def test_only_the_unanswered_wake_up_ring_is_hung_up(parts):
    pbx = _Pbx({
        "PJSIP/79-0000000a": {"SW_WAKEUP_RING": "1"},                       # the ring
        "PJSIP/79-0000000b": {},                                            # this call
        "PJSIP/79-0000000c": {},                                            # a real call
        "PJSIP/79-0000000d": {"SW_WAKEUP_RING": "1", "SW_STAGE": "greeting"},  # answered
        "PJSIP/790-0000000e": {"SW_WAKEUP_RING": "1"},                      # ext 790
        "PJSIP/7-0000000f": {"SW_WAKEUP_RING": "1"},                        # ext 7
    })
    parts.agi.agi = pbx
    names = parts.agi.ringing_wakeups("79", "PJSIP/79-0000000b")
    assert names == ["PJSIP/79-0000000a"] and pbx.hung_up == []
    assert parts.agi.stop_ringing(names) == 1
    assert pbx.hung_up == ["PJSIP/79-0000000a"]


def test_a_call_that_is_itself_marked_is_never_hung_up_by_itself(parts):
    pbx = _Pbx({"PJSIP/79-0000000b": {"SW_WAKEUP_RING": "1"}})
    parts.agi.agi = pbx
    assert parts.agi.ringing_wakeups("79", "PJSIP/79-0000000b") == []


def test_nothing_to_hang_up_when_asterisk_has_no_answer(parts):
    parts.agi.agi = lambda cmd: "200 result=0"
    assert parts.agi.ringing_wakeups("79", "PJSIP/79-0000000b") == []


# --------------------------------------------------------------------------- #
# 2. The reader that says a ring is open.
# --------------------------------------------------------------------------- #
def test_a_queued_ring_is_open_until_it_is_settled(parts):
    t0 = parts.clock[0]
    parts.row("79", "ring-queued", hhmm="07:15", ring_seconds=90, window_s=230)
    assert parts.at(t0 + 69).delivery.pending_wakeup_ring("79")["hhmm"] == "07:15"
    parts.row("79", "dialled-in", hhmm="07:15", stopped=1)
    parts.row("79", "answered")
    assert parts.delivery.pending_wakeup_ring("79") is not None, \
        "a dial-in or a pickup alone has not delivered anything"
    parts.row("79", "spoken")
    assert parts.delivery.pending_wakeup_ring("79") is None


@pytest.mark.parametrize("closer", ["spoken", "audio-delivered", "snoozed",
                                    "undelivered", "unjudgeable"])
def test_each_settling_row_closes_the_ring(parts, closer):
    parts.row("79", "ring-queued", hhmm="07:15", window_s=230)
    parts.row("79", closer)
    assert parts.at(parts.clock[0] + 5).delivery.pending_wakeup_ring("79") is None


def test_a_second_ring_reopens_it(parts):
    t0 = parts.clock[0]
    parts.row("79", "ring-queued", hhmm="07:15", window_s=230)
    parts.at(t0 + 120).row("79", "no-answer", hhmm="07:15", attempt=1)
    assert parts.delivery.pending_wakeup_ring("79") is not None
    parts.row("79", "ring-requeued", hhmm="07:15", attempt=2, window_s=230)
    assert parts.at(t0 + 300).delivery.pending_wakeup_ring("79")["outcome"] == "ring-requeued"


@pytest.mark.parametrize("window, age, open_", [
    (230, 230, True), (230, 231, False),
    (None, 300, True), (None, 301, False),       # no window_s: the default
    ("junk", 300, True), ("junk", 301, False),   # a garbled one: the default
])
def test_the_window_on_the_row_bounds_it(parts, window, age, open_):
    t0 = parts.clock[0]
    parts.row("79", "ring-queued", hhmm="07:15", window_s=window)
    assert (parts.at(t0 + age).delivery.pending_wakeup_ring("79") is not None) is open_


def test_only_this_rooms_wake_up_rows_count(parts):
    parts.row("14", "ring-queued", hhmm="07:15", window_s=230)
    parts.delivery.record("79", "announce", "ring-queued")
    assert parts.delivery.pending_wakeup_ring("79") is None


def test_an_unreadable_ledger_is_no_ring(parts, tmp_path):
    parts.delivery.OUTCOME_PATH = str(tmp_path / "missing" / "ledger.jsonl")
    assert parts.delivery.pending_wakeup_ring("79") is None
    parts.delivery.pending_wakeup_ring = lambda ext: (_ for _ in ()).throw(OSError("boom"))
    assert parts.agi.pending_ring("79") is None


# --------------------------------------------------------------------------- #
# 3. The takeover and the offer.
# --------------------------------------------------------------------------- #
def _run(parts, heard, mode="", channel="PJSIP/79-0000000b", pbx=None):
    sent = []

    def agi(cmd):
        sent.append(cmd)
        return pbx(cmd) if pbx else "200 result=0"
    attempts = []
    parts.agi.read_env = lambda: {"agi_channel": channel}
    parts.agi.agi = agi
    parts.agi.recognize = lambda attempt: attempts.append(attempt) or heard
    parts.agi.main(mode)
    vars_ = {}
    for c in sent:
        m = re.fullmatch(r'SET VARIABLE (\w+) "(.*)"', c)
        if m:
            vars_[m.group(1)] = m.group(2)
    return vars_, sent, attempts


def test_the_takeover_marks_the_call_and_records_why(parts):
    parts.row("79", "ring-queued", hhmm="07:15", window_s=230)
    pbx = _Pbx({"PJSIP/79-0000000a": {"SW_WAKEUP_RING": "1"}, "PJSIP/79-0000000b": {}})
    v, sent, attempts = _run(parts, "", pbx=pbx)
    assert v == {"SW_DIALLED": "1", "SW_TAG": "wakeup-deliver", "WAKEUP_RESULT": "deliver"}
    assert attempts == [], "nothing is asked for: the call plays the wake-up"
    assert not any(c.startswith("STREAM FILE") for c in sent)
    assert pbx.hung_up == ["PJSIP/79-0000000a"]
    dial = parts.rows()[-1]
    assert (dial["outcome"], dial["hhmm"], dial["stopped"]) == ("dialled-in", "07:15", 1)


def test_the_dial_in_row_is_written_before_the_ring_is_hung_up(parts):
    """The hangup starts Asterisk's `failed` handler, which writes `ring-ended`
    from a process of its own: `dialled-in` must already be there."""
    parts.row("79", "ring-queued", hhmm="07:15", window_s=270)
    seen = []

    class _Watching(_Pbx):
        def __call__(self, cmd):
            if cmd.startswith("EXEC SoftHangup"):
                seen.append([r["outcome"] for r in parts.rows()])
            return super().__call__(cmd)
    pbx = _Watching({"PJSIP/79-0000000a": {"SW_WAKEUP_RING": "1"},
                     "PJSIP/79-00000009": {"SW_WAKEUP_RING": "1"}})
    _run(parts, "", pbx=pbx)
    assert seen and all(o[-1] == "dialled-in" for o in seen), seen
    assert parts.rows()[-1]["stopped"] == 2


def test_a_failed_dial_in_row_never_reaches_the_agi_channel(parts, tmp_path, capsys):
    """stdout is the AGI protocol: record() reports a failed write with print()."""
    parts.row("79", "ring-queued", hhmm="07:15", window_s=230)
    parts.agi.pending_ring = lambda ext: {"hhmm": "07:15"}
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    parts.delivery.OUTCOME_PATH = str(blocker / "ledger.jsonl")
    capsys.readouterr()
    v, _, _ = _run(parts, "")
    out = capsys.readouterr()
    assert v["WAKEUP_RESULT"] == "deliver"
    assert "record FAILED" not in out.out and "record FAILED" in out.err


def test_the_offer_never_takes_over_and_asks_once(parts):
    parts.row("79", "ring-queued", hhmm="07:15", window_s=230)
    v, sent, attempts = _run(parts, "", mode="offer")
    assert v == {"WAKEUP_RESULT": "declined"} and attempts == [0]
    streamed = [c.split()[2].rsplit("/", 1)[-1] for c in sent if c.startswith("STREAM FILE")]
    assert streamed == ["sw-wakeup-ask", "sw-beep"] or streamed == ["sw-wakeup-ask"], streamed


def _staged(stage):
    """Asterisk answering GET FULL VARIABLE for SW_STAGE on the offer's call."""
    def pbx(cmd):
        if cmd == 'GET FULL VARIABLE "${SW_STAGE}"':
            return f"200 result=1 ({stage})" if stage else "200 result=0"
        return "200 result=0"
    return pbx


def test_the_offer_records_the_delivery_witness_before_it_asks(parts):
    """★ Round two of the review. Cleared SW_TAG means the hangup no longer
    writes `audio-delivered`, the witness that does not depend on the delivery
    AGI's own `spoken`. The offer runs only after [wakeup-deliver] walked past
    the greeting on a live channel, so the witness is written there, first."""
    parts.at(L(2026, 12, 12, 7, 16, 50))
    v, sent, _ = _run(parts, "07:30", mode="offer", pbx=_staged("complete"))
    outs = [(r["outcome"], r.get("stage"), r.get("witness")) for r in parts.rows()]
    assert outs[0] == ("audio-delivered", "complete", "offer"), outs
    assert outs[1][0] == "set" or "set" in [o for o, _s, _w in outs[1:]], outs
    first_stream = next(i for i, c in enumerate(sent) if c.startswith("STREAM FILE"))
    assert sent.index('GET FULL VARIABLE "${SW_STAGE}"') < first_stream


@pytest.mark.parametrize("stage", ["", "greeting", "time"])
def test_no_witness_unless_the_delivery_completed(parts, stage):
    _run(parts, "", mode="offer", pbx=_staged(stage))
    assert "audio-delivered" not in [r["outcome"] for r in parts.rows()]


def test_a_call_to_32_writes_no_witness(parts):
    _run(parts, "", pbx=_staged("complete"))
    assert "audio-delivered" not in [r["outcome"] for r in parts.rows()]


def test_a_failed_witness_never_reaches_the_agi_channel(parts, tmp_path, capsys):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    parts.delivery.OUTCOME_PATH = str(blocker / "ledger.jsonl")
    capsys.readouterr()
    v, _, _ = _run(parts, "", mode="offer", pbx=_staged("complete"))
    out = capsys.readouterr()
    assert v["WAKEUP_RESULT"] == "declined"
    assert "record FAILED" not in out.out and "record FAILED" in out.err


def test_a_time_at_the_offer_is_set_from_the_phone(parts):
    parts.at(L(2026, 12, 12, 7, 16, 50))
    v, _, _ = _run(parts, "07:30", mode="offer")
    assert (v["WAKEUP_RESULT"], v["WAKEUP_DAY"]) == ("set", "today")
    assert parts.store.get("79")["hhmm"] == "07:30"
    assert parts.rows()[-1]["source"] == "phone"


def test_an_ordinary_call_with_no_ring_open_is_unchanged(parts):
    v, _, attempts = _run(parts, "")
    assert v == {"WAKEUP_RESULT": "none"} and attempts == [0, 1]


# --------------------------------------------------------------------------- #
# 4. "Tomorrow".
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("target, at, want", [
    ((2026, 12, 13, 7, 10), (2026, 12, 12, 7, 16), True),    # the live case
    ((2026, 12, 12, 7, 30), (2026, 12, 12, 7, 16), False),   # later today
    ((2026, 12, 13, 0, 5), (2026, 12, 12, 23, 50), True),    # just past midnight
    ((2026, 12, 12, 23, 59), (2026, 12, 12, 0, 0), False),
])
def test_is_another_day_compares_local_dates(parts, target, at, want):
    assert parts.store.is_another_day(L(*target), L(*at)) is want


@pytest.mark.parametrize("junk", [None, 0, -5, "1797127013", True, float("nan"),
                                  float("inf"), 1e20])
def test_is_another_day_never_places_junk_on_a_date(parts, junk):
    assert parts.store.is_another_day(junk, L(2026, 12, 12, 7, 16)) is False


def test_a_time_already_past_is_read_back_as_tomorrow(parts):
    parts.at(L(2026, 12, 12, 7, 16, 28))
    v, _, _ = _run(parts, "07:10")
    assert (v["WAKEUP_RESULT"], v["WAKEUP_DAY"]) == ("set", "tomorrow")
    assert int(v["WAKEUP_EPOCH"]) == int(L(2026, 12, 13, 7, 10))


def test_the_opening_read_back_says_tomorrow_too(parts):
    parts.at(L(2026, 12, 11, 19, 46)).store.set_wakeup("79", "07:15")
    epoch = parts.store.get("79")["target_epoch"]
    _, sent, _ = _run(parts.at(L(2026, 12, 11, 22, 0)), "")
    i = sent.index(f"EXEC SayUnixTime {epoch},,IMp")
    assert sent[i + 1] == 'STREAM FILE digits/tomorrow ""'
    _, sent, _ = _run(parts.at(L(2026, 12, 12, 2, 0)), "")
    i = sent.index(f"EXEC SayUnixTime {epoch},,IMp")
    assert not sent[i + 1].startswith("STREAM FILE digits/tomorrow")


# --------------------------------------------------------------------------- #
# 5. The `failed` handler's row.
# --------------------------------------------------------------------------- #
def _ended(args, tmp_path, ledger=None):
    """Run switchboard-wakeup-deliver.agi as `ended <args>` against a real
    ledger (or `ledger`); returns (rows, logs, stdout)."""
    logs = []
    sp = types.ModuleType("agi_speech")
    sp.read_env = lambda: {"agi_channel": "OutgoingSpoolFailed"}
    sp.log = lambda tag, msg: logs.append(msg)
    sp.load_features = lambda: (_ for _ in ()).throw(AssertionError("not read"))
    dl = SourceFileLoader("delivery_ended", str(SHARE / "webui" / "delivery.py")).load_module()
    dl.OUTCOME_PATH = str(ledger or tmp_path / "ledger.jsonl")
    saved_mods = {k: sys.modules.get(k) for k in ("agi_speech", "delivery", "ha_client", "ha_reports")}
    saved_argv, saved_path = sys.argv[:], list(sys.path)
    sys.modules["agi_speech"], sys.modules["delivery"] = sp, dl
    sys.argv = ["switchboard-wakeup-deliver.agi", "ended", *args]
    out = io.StringIO()
    try:
        mod = SourceFileLoader("deliver_agi_ended",
                               str(AGI_DIR / "switchboard-wakeup-deliver.agi")).load_module()
        with contextlib.redirect_stdout(out):
            mod.main()
    finally:
        sys.argv, sys.path[:] = saved_argv, saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    p = Path(dl.OUTCOME_PATH)
    rows = [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []
    return rows, logs, out.getvalue()


@pytest.mark.parametrize("code, reason", [("3", "no-answer"), ("5", "busy"),
                                          ("0", "failed"), ("1", "hung-up"),
                                          ("8", "congestion"), ("99", "other"),
                                          ("", "other")])
def test_a_ring_that_ended_unanswered_is_recorded(tmp_path, code, reason):
    rows, logs, out = _ended(["79", code], tmp_path)
    assert [(r["ext"], r["kind"], r["outcome"], r["reason"]) for r in rows] == [
        ("79", "wakeup", "ring-ended", reason)]
    assert rows[0].get("code") == (int(code) if code else None)
    assert out == "" and "ext 79" in logs[0]


def test_a_failed_ring_ended_row_never_reaches_the_agi_channel(tmp_path, capsys):
    """stdout is the AGI protocol: record() reports a failed write with print()."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    capsys.readouterr()
    rows, logs, out = _ended(["79", "3"], tmp_path, ledger=blocker / "ledger.jsonl")
    assert rows == [] and out == ""
    assert "record FAILED" in capsys.readouterr().err


@pytest.mark.parametrize("args", [[], [""], ["trunk", "3"], ["7 9", "3"]])
def test_no_row_for_an_extension_it_cannot_name(tmp_path, args):
    rows, logs, _ = _ended(args, tmp_path)
    assert rows == [] and logs


# --------------------------------------------------------------------------- #
# 6. The dialplan and the originate.
# --------------------------------------------------------------------------- #
def _contexts():
    sbc = SourceFileLoader("sbc_dial_in", str(ROOT / "rootfs" / "usr" / "bin" / "switchboard-config")).load_module()
    text = "\n".join(sbc.render_wakeup_context())
    out, name = {}, None
    for line in text.splitlines():
        m = re.fullmatch(r"\[([a-z-]+)\]", line)
        if m:
            name = m.group(1)
            out[name] = []
        elif name:
            out[name].append(line)
    return out


def test_the_ring_ended_context_has_no_hangup_extension():
    """Asterisk runs `h` on the stand-in channel after `failed`; in a context
    with an `h` that would file a call-quality row for a call that never
    connected (checked against Asterisk 20 on 2026-12-12)."""
    ctx = _contexts()
    assert any(l.startswith("exten = failed,1,") for l in ctx["wakeup-deliver"])
    i = next(i for i, l in enumerate(ctx["wakeup-deliver"]) if l.startswith("exten = failed,1,"))
    assert ctx["wakeup-deliver"][i + 1] == " same = n,Goto(wakeup-ring-ended,s,1)"
    ended = ctx["wakeup-ring-ended"]
    assert not any(l.startswith("exten = h") for l in ended), ended
    assert "AGI(switchboard-wakeup-deliver.agi,ended,${FILTER(0-9,${SW_WAKEUP_EXT})}," \
           "${FILTER(0-9,${REASON})})" in ended[0]


def test_the_offer_clears_the_result_before_it_runs():
    """Otherwise an AGI that never ran leaves "deliver" behind, and the call
    goes round the delivery again."""
    w = _contexts()["wakeup"]
    i = w.index("exten = offer,1,Set(WAKEUP_RESULT=)")
    assert w[i + 1:i + 4] == [" same = n,Set(SW_TAG=)",
                              " same = n,AGI(switchboard-wakeup.agi,offer)",
                              " same = n,Goto(s,result)"]
    deliver = ' same = n,GotoIf($["${WAKEUP_RESULT}" = "deliver"]?wakeup-deliver,s,1)'
    assert w.index(deliver) == w.index(
        " same = n(result),NoOp(wakeup result=${WAKEUP_RESULT} epoch=${WAKEUP_EPOCH})") + 1


def test_the_offer_hangs_up_as_a_call_to_the_wake_up_line():
    """Cleared at the offer, SW_TAG no longer files the call as a delivery when
    it ends: a late `audio-delivered` would otherwise count for a wake-up the
    offer set, if that one had started ringing by then. The hangup then takes
    the context's own name."""
    text = "\n".join(_contexts()["wakeup"])
    assert "Set(SW_TAG=)" in text and "Gosub(switchboard-rtpqos,s,1(${SW_KIND}))" in text
    assert ":wakeup)}" in text.replace(" ", "")


def test_a_dialled_in_delivery_skips_the_repeat_and_offers():
    d = _contexts()["wakeup-deliver"]
    skip = ' same = n,GotoIf($["${SW_DIALLED}" = "1"]?done)'
    assert d.index(skip) == d.index(" same = n,AGI(switchboard-wakeup-deliver.agi,speak)") + 1
    done = d.index(" same = n(done),Set(SW_STAGE=complete)")
    assert d[done + 1] == ' same = n,GotoIf($["${SW_DIALLED}" = "1"]?wakeup,offer,1)'
    assert d[done + 2] == " same = n,Hangup()"


def test_the_originate_marks_the_ring():
    ami = SourceFileLoader("ami_dial_in", str(SHARE / "webui" / "ami.py")).load_module()
    sent = []
    ami._ami_command = lambda lines, **k: sent.append(lines) or []
    ami.originate_wakeup("79", 90)
    assert "Variable: SW_WAKEUP_RING=1" in sent[0] and "Variable: SW_WAKEUP_EXT=79" in sent[0]
    assert ami.originate_wakeup("7 9", 90) is False and len(sent) == 1


def test_the_window_written_on_a_ring_row_is_the_schedulers_own():
    sched_src = (SHARE / "wakeup" / "scheduler.py").read_text()
    assert "return int(RETRY_AFTER + SNOOZE_HOLD_SECONDS + 3 * POLL)" in sched_src
    assert sched_src.count("window_s=_ring_window()") == 2
