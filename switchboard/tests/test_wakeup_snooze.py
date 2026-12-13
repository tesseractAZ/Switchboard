"""A wake-up the room snoozes from its own phone is not a failed wake-up.

    python3 -m pytest switchboard/tests/test_wakeup_snooze.py

★ 2026-09-14, 05:40 to 06:25 MST. Ext 19 dialled 42 during three of its own
ringing wake-ups and each time spoke a later time into the handset (12:42:13Z,
13:10:20Z, 13:20:35Z). The reconciler joined only on the delivery milestones, so
it rang the phone a second time after two of those snoozes and sent three
critical, Do-Not-Disturb-bypassing pushes saying nobody had picked up — to the
person who had just picked the phone up to say when to call back.

THE RULE (an owner decision): a wake-up SET or CANCEL dialled on the ringing
room's OWN phone, at or after the judged ring started, means somebody there is
awake. No second ring, no push, and its own outcome, `snoozed`. The same change
from the dashboard or the console does NOT count — whoever made it may be setting
it for a sleeper — and neither does a change dialled before the ring began.

These tests drive the real dial-42 AGI (the only thing that writes `phone`) into
the real scheduler tick, against a real store and a real ledger, on a clock that
replays the morning. The dashboard and console setters are driven through their
own callers in test_app.py and test_console.py.

★ v0.130.3 — A CALL FROM THE RINGING ROOM NOW TAKES THE WAKE-UP ITSELF. The AGI
reads the ledger, finds the room's ring still open, stops it and delivers the
wake-up on the call, then offers a new time (section 3, `dial_32`). The snooze
rule above is reached only by a call whose AGI could not read the ledger, and
sections 1 and 2 drive exactly that (`dial_42`), which is why they still hold.
"""
import datetime
import json
import os
import sys
import time
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / "rootfs" / "usr" / "share" / "switchboard"
AGI = ROOT / "rootfs" / "var" / "lib" / "asterisk" / "agi-bin" / "switchboard-wakeup.agi"


def Z(hms: str, day: int = 14) -> float:
    """An epoch for HH:MM:SS UTC on 2026-09-<day>."""
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime.datetime(2026, 9, day, h, m, s,
                             tzinfo=datetime.timezone.utc).timestamp()


@pytest.fixture
def mst():
    """The live system's zone: MST, UTC-7, no daylight saving.

    store.next_epoch() turns "06:20" into the NEXT local 06:20, so the replay's
    spoken times only land on the incident's epochs in the zone they were spoken
    in. A POSIX TZ string rather than a zone name, so no tz database is needed.
    """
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


def _clocked(clock):
    """A `datetime` module whose now() is the replay clock, for store + delivery."""
    class _DT(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(clock[0], tz)
    return types.SimpleNamespace(datetime=_DT, timezone=datetime.timezone,
                                 timedelta=datetime.timedelta)


class _World:
    """The real store, ledger, scheduler and dial-42 AGI on one fake clock."""

    def __init__(self, tmp_path):
        self.clock = [Z("00:00:00")]
        self.rings, self.pushes, self.cards, self.logs = [], [], [], []

        self.delivery = SourceFileLoader(
            "delivery_snooze", str(SHARE / "webui" / "delivery.py")).load_module()
        self.delivery.OUTCOME_PATH = str(tmp_path / "delivery-outcomes.jsonl")
        self.delivery.datetime = _clocked(self.clock)

        self.store = SourceFileLoader(
            "store_snooze", str(SHARE / "wakeup" / "store.py")).load_module()
        self.store.PATH = str(tmp_path / "wakeups.json")
        self.store.datetime = _clocked(self.clock)

        world = self
        # What AMI reports for each room. None is AMI itself unreachable.
        self.states = {"14": "Not in use", "19": "Not in use"}

        class _AMI:
            @staticmethod
            def get_endpoints():
                if world.states is None:
                    raise OSError("AMI unreachable")
                return [{"name": n, "state": st}
                        for n, st in sorted(world.states.items())]

            @staticmethod
            def originate_wakeup(ext, ring):
                world.rings.append((world.clock[0], ext))
                return True

        class _HA:
            @staticmethod
            def push(msg, **k):
                world.pushes.append(msg)
                return True

            @staticmethod
            def notify(msg, **k):
                world.cards.append(msg)
                return True

        saved_mods = {k: sys.modules.get(k)
                      for k in ("store", "ami", "ha_client", "delivery")}
        saved_path = list(sys.path)
        sys.modules["store"] = self.store
        sys.modules["ami"] = _AMI
        sys.modules["ha_client"] = _HA
        sys.modules["delivery"] = self.delivery
        try:
            self.sched = SourceFileLoader(
                "sched_snooze", str(SHARE / "wakeup" / "scheduler.py")).load_module()
            self.agi = SourceFileLoader("wakeup_agi_snooze", str(AGI)).load_module()
        finally:
            sys.path[:] = saved_path
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

        # The live options on 2026-09-14: wakeup_ring_seconds 90,
        # wakeup_retry_seconds 120.
        self.sched.RING, self.sched.RETRY_AFTER = 90, 120
        self.sched.time = types.SimpleNamespace(time=lambda: self.clock[0])
        self.sched.log = self.logs.append
        self.sched._ringing.clear()
        assert self.sched.store is self.store and self.sched._delivery is self.delivery
        assert self.agi.store is self.store and self.agi.delivery is self.delivery
        self._pending_ring = self.agi.pending_ring

    def at(self, t):
        self.clock[0] = t
        return self

    def dial_42(self, ext, heard):
        """`ext` dials the wake-up code and the recogniser hears `heard`, on an
        AGI that could NOT read the ring ledger. Since v0.130.3 that is the only
        way a call from a ringing room reaches the snooze rule; `dial_32` is the
        same call when the ledger can be read."""
        self.agi.pending_ring = lambda ext: None
        try:
            self._call(ext, heard)
        finally:
            self.agi.pending_ring = self._pending_ring

    def _call(self, ext, heard, mode=""):
        self.sent = []

        def agi(cmd):
            self.sent.append(cmd)
            return "200 result=0"
        self.agi.read_env = lambda: {"agi_channel": f"PJSIP/{ext}-0000000d"}
        self.agi.agi = agi
        self.agi.recognize = lambda attempt: heard
        self.agi.main(mode)
        vals = [c.split('"')[1] for c in self.sent
                if c.startswith("SET VARIABLE WAKEUP_RESULT ")]
        return vals[-1] if vals else None

    def dial_32(self, ext, heard, hangs_up_before_greeting=False):
        """`ext` dials the wake-up code, as the dialplan runs the call.

        When the AGI hands the call the wake-up (WAKEUP_RESULT=deliver), the
        dialplan runs [wakeup-deliver] on it: its scene pass writes `answered`
        and its heard pass `spoken`, then the offer runs the AGI again with
        mode "offer", where the recogniser hears `heard` too. A caller who
        hangs up before the greeting gets only the `answered` row. Returns the
        WAKEUP_RESULT of each AGI run."""
        first = self._call(ext, heard)
        if first != "deliver":
            return [first]
        self.milestone(ext, "answered")
        if hangs_up_before_greeting:
            return [first]
        self.milestone(ext, "spoken")
        return [first, self._call(ext, heard, mode="offer")]

    def milestone(self, ext, outcome):
        """What [wakeup-deliver] and the hangup handler write on a live leg."""
        self.delivery.record(ext, "wakeup", outcome)

    def tick(self):
        self.sched.tick()

    def rows(self, **match):
        p = Path(self.delivery.OUTCOME_PATH)
        rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()] \
            if p.exists() else []
        return [r for r in rows if all(r.get(k) == v for k, v in match.items())]

    def run(self, events, start, end):
        """Replay `events` [(t, fn)] between scheduler ticks every 20 s."""
        events = sorted(events, key=lambda e: e[0])
        t = start
        while t <= end:
            while events and events[0][0] <= t:
                et, fn = events.pop(0)
                self.at(et)
                fn()
            self.at(t).tick()
            t += 20
        assert not events, "an event fell after the last tick"


# --------------------------------------------------------------------------- #
# 1. The morning itself.
# --------------------------------------------------------------------------- #
def test_the_morning_of_2026_09_14_replayed(tmp_path, mst):
    """★ The whole 12:40-13:29Z sequence, through the real tick.

    Before the fix this exact replay rings ext 19 at 13:12:03 and 13:22:03 and
    pushes four times. After it, the only push is ext 14's — which nobody
    answered and nobody snoozed — and all three snoozes stand down.

    Each call here is `dial_42`, an AGI that cannot read the ring ledger: the
    path that still reaches this rule. The same morning with the ledger
    readable is test_the_morning_of_2026_09_14_with_the_dial_in below.
    """
    w = _World(tmp_path)
    # The night before: ext 19 set its 05:40 by phone (21:34 MST), and ext 14's
    # 05:50 was already in the store with no ledger row, as it was that morning.
    w.at(Z("16:53:40", day=13)).store.set_wakeup("14", "05:50")
    w.at(Z("04:34:25")).dial_42("19", "05:40")

    events = [
        (Z("12:42:25"), lambda: w.dial_42("19", "06:00")),   # snooze during the RE-ring
        (Z("13:00:11"), lambda: w.milestone("19", "answered")),
        (Z("13:00:18"), lambda: w.milestone("19", "spoken")),
        (Z("13:00:45"), lambda: w.dial_42("19", "06:10")),   # after a DELIVERED ring
        (Z("13:10:31"), lambda: w.dial_42("19", "06:20")),   # snooze during the ring
        (Z("13:20:46"), lambda: w.dial_42("19", "06:25")),   # snooze during the ring
        (Z("13:25:10"), lambda: w.milestone("19", "answered")),  # picked up in silence
        (Z("13:27:13"), lambda: w.milestone("19", "answered")),
        (Z("13:27:18"), lambda: w.milestone("19", "spoken")),
    ]
    w.run(events, Z("12:40:03"), Z("13:29:03"))

    rang = [(datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
             .strftime("%H:%M:%S"), ext) for t, ext in w.rings]
    assert rang == [
        ("12:40:03", "19"), ("12:42:03", "19"),   # 05:40, re-rung: no set yet
        ("12:50:03", "14"), ("12:52:03", "14"),   # 05:50, ext 14 never snoozed
        ("13:00:03", "19"),                       # 06:00, delivered
        ("13:10:03", "19"),                       # 06:10 — NOT rung again at 13:12:03
        ("13:20:03", "19"),                       # 06:20 — NOT rung again at 13:22:03
        ("13:25:03", "19"), ("13:27:03", "19"),   # 06:25, silent pickup still re-rung
    ], rang

    assert len(w.pushes) == 1, w.pushes
    assert "05:50" in w.pushes[0] and "extension 14" in w.pushes[0], w.pushes
    assert w.cards == []
    assert w.rows(ext="19", outcome="undelivered") == []
    assert [r["reason"] for r in w.rows(ext="14", outcome="undelivered")] == ["no-answer"]

    snoozed = [(r["hhmm"], r["new_hhmm"], r["attempt"], r["change"])
               for r in w.rows(outcome="snoozed")]
    assert snoozed == [("05:40", "06:00", 2, "set"),
                       ("06:10", "06:20", 1, "set"),
                       ("06:20", "06:25", 1, "set")], snoozed
    assert all(r["ext"] == "19" and r["kind"] == "wakeup"
               for r in w.rows(outcome="snoozed"))

    # A heard wake-up stays DELIVERED even though the room set another after it.
    delivered = [m for m in w.logs if m.endswith(") DELIVERED")]
    assert len(delivered) == 2 and "(06:00)" in delivered[0] and "(06:25)" in delivered[1]
    # ...and the phone set from the night before did not excuse the 05:40 ring.
    assert w.rows(ext="19", outcome="no-answer", hhmm="05:40")


# --------------------------------------------------------------------------- #
# 2. What counts, and what does not.
# --------------------------------------------------------------------------- #
def _ring(w, ext, hhmm, t_set, t_ring):
    """Put `hhmm` in the store at `t_set` and let the tick at `t_ring` ring it."""
    w.at(t_set).store.set_wakeup(ext, hhmm)
    w.at(t_ring).tick()
    assert w.rings[-1] == (t_ring, ext), w.rings


def test_a_phone_cancel_during_the_ring_is_a_snooze_too(tmp_path, mst):
    """"Cancel" said to stop the ringing removes NOTHING — the scheduler already
    consumed the entry when it rang — and is exactly as awake as a new time."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "CANCEL")
    cancel = w.rows(outcome="cancelled")
    assert [(r["source"], r["removed"]) for r in cancel] == [("phone", False)], cancel

    w.at(Z("13:12:03")).tick()
    assert len(w.rings) == 1 and w.pushes == [] and w.cards == []
    [s] = w.rows(outcome="snoozed")
    assert s["change"] == "cancelled" and "new_hhmm" not in s, s


def test_a_dashboard_set_during_the_ring_still_escalates(tmp_path, mst):
    """Somebody setting a later time from a screen may be doing it FOR a sleeper.
    The ring is judged exactly as it was before snoozing existed."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31"))
    entry = w.store.set_wakeup("19", "06:20")
    w.delivery.record_wakeup_change("19", w.delivery.SOURCE_WEB, entry=entry)
    w.at(Z("13:12:03")).tick()
    w.at(Z("13:14:03")).tick()
    assert [e for _, e in w.rings] == ["19", "19"], "the dashboard set stood down the re-ring"
    assert len(w.pushes) == 1 and w.rows(outcome="snoozed") == []


def test_another_rooms_phone_does_not_snooze_this_one(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("14", "06:20")
    w.at(Z("13:12:03")).tick()
    assert [e for _, e in w.rings] == ["19", "19"]
    assert w.rows(outcome="snoozed") == []


def test_a_change_the_same_second_the_ring_started_counts(tmp_path, mst):
    """The ledger stamps whole seconds and the tick does not start on one. A
    snooze inside that second must not read as older than the ring."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03") + 0.6)
    w.at(Z("13:10:03") + 0.9).dial_42("19", "06:20")
    w.at(Z("13:12:04")).tick()
    assert len(w.rings) == 1 and w.rows(outcome="snoozed")


def test_a_ledger_that_cannot_be_read_fails_toward_the_alarm(tmp_path, mst):
    """★ The asymmetric failure. The milestone join stops tracking when its read
    raises; the snooze read must not, or a broken instrument silences a sleeper."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "06:20")     # a real snooze, unreadable below

    def _broken(ext, since):
        raise OSError("ledger unreadable")
    w.delivery.room_changed_wakeup = _broken
    w.at(Z("13:12:03")).tick()
    assert [e for _, e in w.rings] == ["19", "19"], "an unreadable ledger stood the alarm down"
    assert any("could not read wake-up changes" in m for m in w.logs), w.logs
    assert w.rows(outcome="snoozed") == []


# --------------------------------------------------------------------------- #
# 3. The rows themselves.
# --------------------------------------------------------------------------- #
def test_the_names_are_a_durable_on_disk_format():
    """Renaming one orphans every historical row, and SOURCE_PHONE is read by a
    different program from the one that writes it."""
    d = SourceFileLoader("delivery_names", str(SHARE / "webui" / "delivery.py")).load_module()
    assert (d.WAKEUP_SET, d.WAKEUP_CANCELLED, d.WAKEUP_SNOOZED) == ("set", "cancelled", "snoozed")
    assert (d.SOURCE_PHONE, d.SOURCE_WEB, d.SOURCE_CONSOLE) == ("phone", "web", "console")


def test_a_phone_row_says_who_and_when_and_nothing_that_was_said(tmp_path, mst):
    """These rows land in /share. The recogniser heard a sentence; the row keeps
    only the time it parsed to."""
    w = _World(tmp_path)
    w.at(Z("13:10:31")).dial_42("19", "06:20")
    w.at(Z("13:11:00")).dial_42("19", "CANCEL")
    s, c = w.rows(ext="19")
    assert set(s) == {"ts", "ext", "kind", "outcome", "source", "hhmm", "target_epoch"}, s
    assert (s["outcome"], s["source"], s["hhmm"], s["target_epoch"]) == \
        ("set", "phone", "06:20", int(Z("13:20:00")))
    assert set(c) == {"ts", "ext", "kind", "outcome", "source", "removed"}, c
    assert (c["outcome"], c["source"], c["removed"]) == ("cancelled", "phone", True)


def test_a_failed_ledger_write_never_reaches_the_agi_channel(tmp_path, mst, capsys):
    """★ stdout IS the AGI protocol.

    delivery.record() reports a failed write with print(). In the dial-42 AGI that
    line would reach Asterisk as a command, and the next reply the script read
    would be the answer to it rather than to its own SET VARIABLE. The wake-up
    must still be set, and the failure must be reported on stderr instead.
    """
    w = _World(tmp_path)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    w.delivery.OUTCOME_PATH = str(blocker / "delivery-outcomes.jsonl")
    sent = []
    w.agi.read_env = lambda: {"agi_channel": "PJSIP/19-0000000d"}
    w.agi.agi = lambda cmd: sent.append(cmd) or "200 result=0"
    w.agi.recognize = lambda attempt: "06:20"
    capsys.readouterr()
    w.at(Z("13:10:31")).agi.main()
    out, err = capsys.readouterr()
    assert out == "", f"the AGI channel received {out!r}"
    assert "record FAILED" in err, err
    assert w.store.get("19")["hhmm"] == "06:20"
    assert 'SET VARIABLE WAKEUP_RESULT "set"' in sent, sent


# --------------------------------------------------------------------------- #
# 4. The edges of the window (review of this fix, 2026-09-14).
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("set_at", ["13:09:30", "13:09:59"])
def test_a_phone_set_before_the_ring_is_not_a_snooze(tmp_path, mst, set_at):
    """★ THE LOWER EDGE, and the direction that silences a sleeper if it drifts.

    The phone that set a wake-up writes exactly the row a snooze writes — same
    room, same source — so only the time tells "set this ring" from "snoozed this
    ring". Widening the cut to catch a slow snooze would excuse every wake-up set
    on its own phone shortly before it rang. In review `int(since_ts) - 240`
    passed every wake-up test; the replay above only reaches lookbacks of 257 s
    or more. Both times here are real: a time already past sets tomorrow's.
    """
    w = _World(tmp_path)
    w.at(Z(set_at)).dial_42("19", "06:10")
    for t in ("13:10:03", "13:12:03", "13:14:03"):
        w.at(Z(t)).tick()
    assert [(round(t - Z("13:10:03")), e) for t, e in w.rings] == \
        [(0, "19"), (120, "19")], w.rings
    assert len(w.pushes) == 1 and w.rows(outcome="snoozed") == []
    [row] = w.rows(ext="19", outcome="set")     # present, and simply too old
    assert row["source"] == "phone"


@pytest.mark.parametrize("second, change, new_hhmm", [
    ("06:25", "set", "06:25"),
    ("CANCEL", "cancelled", None),
    # A sound-alike of cancel ("Campful.") with the 06:20 just set: a cancel.
    ("CANCEL-LIKE", "cancelled", None),
])
def test_the_newest_phone_change_names_the_snooze(tmp_path, mst, second, change,
                                                  new_hhmm):
    """Two changes inside one ring: the snoozed row names the LAST one, which is
    what the store now holds and what will (or will not) ring next."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "06:20")
    w.at(Z("13:11:10")).dial_42("19", second)
    w.at(Z("13:12:03")).tick()
    [s] = w.rows(outcome="snoozed")
    assert (s["change"], s.get("new_hhmm")) == (change, new_hhmm), s
    assert (w.store.get("19") or {}).get("hhmm") == new_hhmm


def test_the_hold_is_ninety_seconds(tmp_path):
    """Pinned as a literal. The hold tests below drive the real value, so a
    changed constant would move their timing with it."""
    assert _World(tmp_path).sched.SNOOZE_HOLD_SECONDS == 90


@pytest.mark.parametrize("on_a_call", ["In use", "Busy", "On Hold", "Ring+Inuse"])
def test_a_snooze_still_being_dialled_holds_the_verdict(tmp_path, mst, on_a_call):
    """★ The gap the review found. A snooze lands about 11 s after dialling 42;
    a verdict falling due inside that call found no row, read the room as busy,
    skipped the re-ring and pushed — seconds before the set landed.

    The wired-phone order: the 13:10:03 ring times out, somebody lifts the
    handset and dials 42, the verdict falls due at 13:12:03 mid-call, and the
    set lands at 13:12:07 while they are still listening to the confirmation.
    """
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.states["19"] = on_a_call
    w.at(Z("13:12:03")).tick()
    assert w.pushes == [] and len(w.rings) == 1
    assert [r["outcome"] for r in w.rows(ext="19")] == ["ring-queued"], \
        "a held ring must not be half-judged"
    assert any("holding the verdict" in m for m in w.logs), w.logs
    w.at(Z("13:12:07")).dial_42("19", "06:20")
    w.at(Z("13:12:23")).tick()                  # still on the call
    w.states["19"] = "Not in use"
    w.at(Z("13:12:43")).tick()
    assert len(w.rings) == 1 and w.pushes == [] and w.cards == []
    assert [r["outcome"] for r in w.rows(ext="19")] == \
        ["ring-queued", "set", "snoozed"]
    [s] = w.rows(outcome="snoozed")
    assert (s["attempt"], s["new_hhmm"]) == (1, "06:20"), s


def test_a_room_still_on_a_call_is_judged_after_ninety_seconds(tmp_path, mst):
    """The hold is BOUNDED. A handset genuinely on a call, with nobody snoozing,
    delays the verdict by 90 s and then gets exactly the verdict it always got."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.states["19"] = "In use"
    for t in ("13:12:03", "13:12:23", "13:12:43", "13:13:03", "13:13:23"):
        w.at(Z(t)).tick()
    assert w.pushes == [], "the verdict was reached inside the hold"
    w.at(Z("13:13:33")).tick()                  # 90 s after the hold began
    assert len(w.rings) == 1 and len(w.pushes) == 1, (w.rings, w.pushes)
    [skip] = w.rows(outcome="re-ring-skipped")
    assert skip["device_state"] == "In use"
    assert [r["reason"] for r in w.rows(outcome="undelivered")] == ["re-ring-skipped"]


def test_each_ring_gets_its_own_hold(tmp_path, mst):
    """A call that ends with no change lets the second ring go out, and the
    SECOND ring's verdict can wait for a snooze too — on a fresh bound, not on
    what the first hold left behind."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.states["19"] = "In use"                  # a call, but no wake-up change
    w.at(Z("13:12:03")).tick()
    w.states["19"] = "Not in use"
    w.at(Z("13:12:23")).tick()                  # the call ended: ring again
    assert [t for t, _ in w.rings] == [Z("13:10:03"), Z("13:12:23")], w.rings
    assert w.pushes == []
    w.states["19"] = "In use"                  # the re-ring rang out; 42 dialled
    w.at(Z("13:14:23")).tick()                  # 140 s after the FIRST hold began
    assert w.pushes == [], "the second ring inherited the first ring's hold"
    w.at(Z("13:14:31")).dial_42("19", "06:30")
    w.at(Z("13:14:43")).tick()
    assert len(w.rings) == 2 and w.pushes == []
    [s] = w.rows(outcome="snoozed")
    assert (s["attempt"], s["new_hhmm"]) == (2, "06:30"), s


@pytest.mark.parametrize("state", [None, "Unavailable", "Ringing", ""])
def test_a_state_that_is_not_a_call_never_holds(tmp_path, mst, state):
    """An AMI that cannot answer, an offline handset and a phone being rung are
    not evidence that anybody is at it. Each is judged at once, as before."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    if state is None:
        w.states = None
    else:
        w.states["19"] = state
    w.at(Z("13:12:03")).tick()
    assert len(w.rings) == 1 and len(w.pushes) == 1, (w.rings, w.pushes)
    assert not any("holding the verdict" in m for m in w.logs), w.logs


# --------------------------------------------------------------------------- #
# 3. Dialling in while the wake-up rings (v0.130.3).
# --------------------------------------------------------------------------- #
def D(hms: str) -> float:
    """An epoch for HH:MM:SS UTC on 2026-12-12."""
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime.datetime(2026, 12, 12, h, m, s,
                             tzinfo=datetime.timezone.utc).timestamp()


def _delivered(w):
    return [m for m in w.logs if m.endswith(") DELIVERED")]


def test_the_morning_of_2026_12_12_replayed(tmp_path, mst):
    """★ Ext 79's 07:15 wake-up (set from the dashboard the evening before) rang
    at 14:15:19Z. At 14:16:28Z, 69 s into the ring, that handset dialled 32 and
    said nothing. Through v0.130.2 the call asked for a time, heard silence, and
    the room was rung again at 14:17:19Z. Now that call IS the wake-up: one ring,
    no push, and the ledger says why the ring ended early."""
    w = _World(tmp_path)
    w.states["79"] = "Not in use"
    w.at(D("02:46:00")).store.set_wakeup("79", "07:15")
    results = []
    w.run([(D("14:16:28"), lambda: results.append(w.dial_32("79", "")))],
          D("14:15:19"), D("14:21:19"))

    assert [t for t, _ in w.rings] == [D("14:15:19")], w.rings
    assert results == [["deliver", "declined"]], results
    assert w.pushes == [] and w.cards == []
    assert [m for m in _delivered(w)] == ["wake-up for ext 79 (07:15) DELIVERED"]
    order = [r["outcome"] for r in w.rows(ext="79")]
    assert order == ["ring-queued", "dialled-in", "answered", "spoken"], order
    [dial] = w.rows(outcome="dialled-in")
    assert (dial["hhmm"], dial["stopped"]) == ("07:15", 0)
    assert w.rows(outcome="no-answer") == w.rows(outcome="ring-requeued") == []
    assert w.store.get("79") is None, "silence at the offer set nothing"


def test_a_time_said_at_the_offer_is_a_new_wake_up_and_the_ring_stays_delivered(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    assert w.at(Z("13:10:31")).dial_32("19", "06:20") == ["deliver", "set"]
    w.run([], Z("13:10:43"), Z("13:20:03"))
    assert [t for t, _ in w.rings] == [Z("13:10:03"), Z("13:20:03")], w.rings
    assert w.rows(outcome="snoozed") == [], "heard, so delivered — not snoozed"
    assert _delivered(w) == ["wake-up for ext 19 (06:10) DELIVERED"]
    [s] = w.rows(outcome="set", source="phone")
    assert s["hhmm"] == "06:20" and w.pushes == []


def test_a_call_in_the_gap_after_the_ring_ended_still_takes_it(tmp_path, mst):
    """The ring stopped at 90 s; the verdict is due at 120 s. A call between
    the two is still reaching for that wake-up."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    assert w.at(Z("13:11:50")).dial_32("19", "") == ["deliver", "declined"]
    w.run([], Z("13:12:03"), Z("13:16:03"))
    assert len(w.rings) == 1 and w.pushes == []


def test_a_call_after_the_verdict_is_an_ordinary_call(tmp_path, mst):
    """Rung twice, escalated: the ring is settled, and the call asks for a time."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.run([], Z("13:10:23"), Z("13:14:03"))
    assert len(w.rings) == 2 and len(w.pushes) == 1
    assert w.at(Z("13:14:30")).dial_32("19", "") == ["none"]
    assert w.rows(outcome="dialled-in") == []


def test_hanging_up_before_the_greeting_is_judged_as_usual(tmp_path, mst):
    """The ring was stopped but nothing was heard: the second ring still goes
    out, and calling back gets the wake-up again."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    assert w.at(Z("13:10:31")).dial_32("19", "", hangs_up_before_greeting=True) == ["deliver"]
    w.at(Z("13:12:03")).tick()
    assert [t for t, _ in w.rings] == [Z("13:10:03"), Z("13:12:03")], w.rings
    assert w.rows(outcome="answered-silent")
    assert w.at(Z("13:12:20")).dial_32("19", "") == ["deliver", "declined"]
    w.run([], Z("13:12:23"), Z("13:16:03"))
    assert len(w.rings) == 2 and w.pushes == []
    assert len(w.rows(outcome="dialled-in")) == 2


def test_another_rooms_open_ring_does_not_take_this_call(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "14", "06:10", Z("13:00:45"), Z("13:10:03"))
    assert w.at(Z("13:10:31")).dial_32("19", "06:30") == ["set"]
    assert w.rows(outcome="dialled-in") == []


@pytest.mark.parametrize("after, takes_it", [(270, True), (271, False)])
def test_the_ring_stays_open_for_its_window(tmp_path, mst, after, takes_it):
    """window_s on the row (RETRY_AFTER + the 90 s hold + three polls) bounds it,
    so a ring the scheduler lost track of (a restart) does not stay open."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    [q] = w.rows(outcome="ring-queued")
    assert q["window_s"] == 120 + 90 + 3 * 20
    w.sched._ringing.clear()
    got = w.at(Z("13:10:03") + after).dial_32("19", "")
    assert (got[0] == "deliver") is takes_it, got


def test_both_ring_rows_carry_the_window(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:12:03")).tick()
    assert [r["window_s"] for r in w.rows(ext="19")
            if r["outcome"] in ("ring-queued", "ring-requeued")] == [270, 270]


# --------------------------------------------------------------------------- #
# 4. A set for tomorrow is not a snooze (v0.130.3).
# --------------------------------------------------------------------------- #
def test_a_time_already_past_is_read_back_as_tomorrow_and_is_not_a_snooze(tmp_path, mst):
    """★ During the 06:10 ring (13:10Z), "six oh five" is a time already past:
    store.next_epoch makes it tomorrow. The read-back now says so, and the ring
    is judged as usual instead of standing the alarm down."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "06:05")
    assert 'SET VARIABLE WAKEUP_DAY "tomorrow"' in w.sent
    w.at(Z("13:12:03")).tick()
    assert [t for t, _ in w.rings] == [Z("13:10:03"), Z("13:12:03")], w.rings
    assert w.rows(outcome="snoozed") == []
    notes = [m for m in w.logs if "for TOMORROW" in m]
    assert len(notes) == 1 and "06:05" in notes[0], w.logs


def test_a_later_time_today_is_read_back_without_tomorrow_and_snoozes(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "06:20")
    assert 'SET VARIABLE WAKEUP_DAY "today"' in w.sent
    w.at(Z("13:12:03")).tick()
    assert len(w.rings) == 1 and [r["new_hhmm"] for r in w.rows(outcome="snoozed")] == ["06:20"]


def test_a_next_day_set_while_on_the_call_is_noted_once(tmp_path, mst):
    """The judge waits while the room is on a call; the refusal is logged once,
    not on every pass of the hold."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "06:05")
    w.states["19"] = "In use"
    for t in ("13:12:03", "13:12:23", "13:12:43"):
        w.at(Z(t)).tick()
    assert len([m for m in w.logs if "for TOMORROW" in m]) == 1


def test_the_morning_of_2026_09_14_with_the_dial_in(tmp_path, mst):
    """The same morning as section 1, with each call able to read the ledger.
    The phone rings at exactly the same moments and ext 14 is still the only
    push, but every call from a ringing room is now a DELIVERED wake-up whose
    new time came from the offer, not a snooze."""
    w = _World(tmp_path)
    w.at(Z("16:53:40", day=13)).store.set_wakeup("14", "05:50")
    w.at(Z("04:34:25")).dial_32("19", "05:40")
    events = [
        (Z("12:42:25"), lambda: w.dial_32("19", "06:00")),   # during the RE-ring
        (Z("13:00:11"), lambda: w.milestone("19", "answered")),
        (Z("13:00:18"), lambda: w.milestone("19", "spoken")),
        (Z("13:00:45"), lambda: w.dial_32("19", "06:10")),   # after a DELIVERED ring
        (Z("13:10:31"), lambda: w.dial_32("19", "06:20")),   # during the ring
        (Z("13:20:46"), lambda: w.dial_32("19", "06:25")),   # during the ring
        (Z("13:25:10"), lambda: w.milestone("19", "answered")),  # picked up in silence
        (Z("13:27:13"), lambda: w.milestone("19", "answered")),
        (Z("13:27:18"), lambda: w.milestone("19", "spoken")),
    ]
    w.run(events, Z("12:40:03"), Z("13:29:03"))
    rang = [(datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
             .strftime("%H:%M:%S"), ext) for t, ext in w.rings]
    assert rang == [
        ("12:40:03", "19"), ("12:42:03", "19"),
        ("12:50:03", "14"), ("12:52:03", "14"),
        ("13:00:03", "19"), ("13:10:03", "19"), ("13:20:03", "19"),
        ("13:25:03", "19"), ("13:27:03", "19"),
    ], rang
    assert len(w.pushes) == 1 and "extension 14" in w.pushes[0], w.pushes
    assert w.rows(outcome="snoozed") == []
    assert [r["hhmm"] for r in w.rows(outcome="dialled-in")] == ["05:40", "06:10", "06:20"]
    assert [m.split("(")[1][:5] for m in _delivered(w)] == [
        "05:40", "06:00", "06:10", "06:20", "06:25"]


# --------------------------------------------------------------------------- #
# 5. The v0.130.3 review.
# --------------------------------------------------------------------------- #
def test_the_window_outlasts_a_held_verdict_on_the_default_timings(tmp_path, mst):
    """★ With the add-on's defaults (ring 60, retry 90) a ring judged on the
    tick 100 s in, and held for a room on a call, reaches its verdict on the tick
    200 s in, later still when the loop runs over. A window of one tick closed at
    200 s exactly, so a call to 32 just before that late tick asked for a time."""
    w = _World(tmp_path)
    w.sched.RING, w.sched.RETRY_AFTER = 60, 90
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:00"))
    w.states["19"] = "In use"
    for k in range(1, 10):                              # up to 13:13:00
        w.at(Z("13:10:00") + 20 * k).tick()
    assert len(w.rings) == 1 and w.pushes == []
    [q] = w.rows(outcome="ring-queued")
    assert q["window_s"] == 90 + 90 + 3 * 20
    # The verdict is due on the 13:13:20 tick, which runs a few seconds late.
    assert w.at(Z("13:13:23")).dial_32("19", "") == ["deliver", "declined"]
    w.at(Z("13:13:27")).tick()
    assert w.pushes == [] and _delivered(w) == ["wake-up for ext 19 (06:10) DELIVERED"]


def test_a_takeover_near_the_end_of_a_hold_starts_it_again(tmp_path, mst):
    """★ The room was on another call when the verdict fell due, which started
    the 90 s hold. That call ended, the room dialled 32 just before the hold ran
    out, and the tick between the takeover and its greeting judged the ring
    undelivered and pushed while the wake-up was playing on that call."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.states["19"] = "In use"                            # an unrelated call
    for t in ("13:12:03", "13:12:23", "13:12:43", "13:13:03", "13:13:23"):
        w.at(Z(t)).tick()
    w.states["19"] = "Not in use"
    assert w.at(Z("13:13:38"))._call("19", "") == "deliver"
    w.milestone("19", "answered")
    w.states["19"] = "In use"                            # the takeover call
    w.at(Z("13:13:43")).tick()
    assert w.rows(outcome="undelivered") == [] and w.pushes == []
    w.at(Z("13:13:45")).milestone("19", "spoken")
    w.at(Z("13:14:03")).tick()
    assert w.pushes == [] and _delivered(w) == ["wake-up for ext 19 (06:10) DELIVERED"]


def test_a_takeover_that_never_reaches_the_greeting_is_still_judged(tmp_path, mst):
    """The hold a takeover starts is the same 90 s, and no longer."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.states["19"] = "In use"
    for t in ("13:12:03", "13:12:23", "13:12:43", "13:13:03", "13:13:23"):
        w.at(Z(t)).tick()
    assert w.at(Z("13:13:38"))._call("19", "") == "deliver"
    w.milestone("19", "answered")
    for t in ("13:13:43", "13:14:03", "13:14:23", "13:14:43", "13:15:03"):
        w.at(Z(t)).tick()
    assert w.pushes == []
    w.at(Z("13:15:23")).tick()                           # 105 s after the dial-in
    assert len(w.pushes) == 1
    assert ("The room's phone dialled 32 to take the wake-up, but the greeting was "
            "never heard; the second attempt was not made") in w.pushes[0], w.pushes
    restarted = [m for m in w.logs if "took the ring over" in m]
    assert len(restarted) == 1 and "holding the verdict 90s" in restarted[0], w.logs


def test_a_takeover_of_the_second_ring_says_so_in_the_push(tmp_path, mst):
    """The scene pass writes `answered` from the caller's own channel, so the
    push used to say the phone was picked up but played no audio: the ring
    itself was never picked up."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:12:03")).tick()
    assert len(w.rings) == 2
    assert w.at(Z("13:12:40")).dial_32("19", "", hangs_up_before_greeting=True) == ["deliver"]
    w.run([], Z("13:12:43"), Z("13:17:03"))
    assert len(w.pushes) == 1
    assert ("The room's phone dialled 32 on the second ring to take the wake-up, "
            "but the greeting was never heard.") in w.pushes[0], w.pushes


def test_a_takeover_of_the_first_ring_is_still_named_after_the_second(tmp_path, mst):
    """★ Round two of the review. The second ring's verdict reads only rows
    since the second ring started, so a room that dialled 32 on the first ring
    and then let the second ring out was told nobody had picked up."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    assert w.at(Z("13:11:30")).dial_32("19", "", hangs_up_before_greeting=True) == ["deliver"]
    w.run([], Z("13:11:43"), Z("13:16:03"))
    assert len(w.rings) == 2 and len(w.pushes) == 1
    assert ("The room's phone dialled 32 on the first ring to take the wake-up, but "
            "the greeting was never heard, and the second ring went unanswered."
            ) in w.pushes[0], w.pushes


def test_a_silent_pickup_of_the_first_ring_is_named_after_the_second(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:20")).milestone("19", "answered")
    w.run([], Z("13:10:23"), Z("13:16:03"))
    assert len(w.pushes) == 1
    assert ("The phone was picked up on the first ring but played no audio, and "
            "the second ring went unanswered.") in w.pushes[0], w.pushes


def test_an_unanswered_ring_still_says_nobody_picked_up(tmp_path, mst):
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.run([], Z("13:10:23"), Z("13:16:03"))
    assert len(w.pushes) == 1 and "rung twice and nobody picked up." in w.pushes[0]


def test_a_cancel_is_not_hidden_by_a_later_set_for_tomorrow(tmp_path, mst):
    """★ Fallback path. "Cancel", then "six" (already past, so tomorrow), in
    the same ring: the set for tomorrow is not a snooze, but the cancel before
    it is still somebody at the phone and awake."""
    w = _World(tmp_path)
    _ring(w, "19", "06:10", Z("13:00:45"), Z("13:10:03"))
    w.at(Z("13:10:31")).dial_42("19", "CANCEL")
    w.at(Z("13:11:20")).dial_42("19", "06:00")
    w.run([], Z("13:12:03"), Z("13:16:03"))
    assert len(w.rings) == 1 and w.pushes == []
    assert [(r["change"], r.get("new_hhmm")) for r in w.rows(outcome="snoozed")] == [
        ("cancelled", None)]
    assert not [m for m in w.logs if "for TOMORROW" in m]


def test_a_set_for_tomorrow_is_judged_at_the_moment_it_was_made(tmp_path, mst):
    """★ Across midnight. During the 23:58 ring, "midnight oh five" at 23:59:30
    is read back as tomorrow; the verdict falls after midnight, when 00:05 is
    today. The scheduler must apply the date rule as the caller heard it."""
    w = _World(tmp_path)
    w.at(Z("06:00:00", day=15)).store.set_wakeup("19", "23:58")
    w.run([(Z("06:59:30", day=15), lambda: w.dial_42("19", "00:05"))],
          Z("06:58:00", day=15), Z("07:01:00", day=15))
    assert 'SET VARIABLE WAKEUP_DAY "tomorrow"' in w.sent
    assert w.rows(outcome="snoozed") == []
    assert [t for t, _ in w.rings] == [Z("06:58:00", day=15), Z("07:00:00", day=15)]
    assert len([m for m in w.logs if "for TOMORROW" in m]) == 1

