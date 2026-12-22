"""Tests for the wake-up spoken-time parser + store. Plain python3, no deps.

    python3 switchboard/tests/test_wakeup.py
"""
import datetime
import os
import re
import tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

WK = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard" / "wakeup"
timeparse = SourceFileLoader("sw_timeparse", str(WK / "timeparse.py")).load_module()

import _tempdirs  # noqa: E402

# Run on its own, this file makes a folder as it is imported, before its runner
# starts: it goes in the run's folder too (_tempdirs.py).
_tempdirs.private_root()

# Point the store at a throwaway file BEFORE loading it (PATH is read at import).
os.environ["SWITCHBOARD_WAKEUPS"] = os.path.join(tempfile.mkdtemp(), "wakeups.json")
store = SourceFileLoader("sw_store", str(WK / "store.py")).load_module()

_failures = 0


def check(name, cond):
    global _failures
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    # Under pytest the print + counter are DECORATIVE — only the __main__
    # runner reads _failures, so a failing check would still 'pass' the
    # test. Assert too, so both harnesses actually enforce every check.
    assert cond, name


def eq(spoken, expected):
    got = timeparse.parse(spoken)
    check(f"parse {spoken!r} -> {expected}  (got {got})", got == expected)


def test_timeparse():
    # Bare / am-pm
    eq("seven am", "07:00")
    eq("seven a m", "07:00")
    eq("seven", "07:00")
    eq("seven o'clock", "07:00")
    eq("seven oclock", "07:00")
    eq("seven p m", "19:00")
    # Hour + minutes
    eq("seven thirty", "07:30")
    eq("seven thirty am", "07:30")
    eq("seven thirty pm", "19:30")
    eq("six forty five", "06:45")
    eq("seven oh five", "07:05")
    eq("seven o five", "07:05")
    eq("seven fifteen pm", "19:15")
    # past / to / quarter / half
    eq("half past six", "06:30")
    eq("quarter past seven", "07:15")
    eq("quarter to eight", "07:45")
    eq("ten to seven", "06:50")
    eq("twenty past six", "06:20")
    # noon / midnight / twelve
    eq("noon", "12:00")
    eq("midnight", "00:00")
    eq("twelve thirty pm", "12:30")
    eq("twelve am", "00:00")
    eq("twelve pm", "12:00")
    # digit clocks
    eq("7:30", "07:30")
    eq("07:30", "07:30")
    eq("19:30", "19:30")
    # military
    eq("nineteen thirty", "19:30")
    eq("seven hundred", "07:00")
    eq("nineteen hundred", "19:00")
    # time-of-day words
    eq("eight in the morning", "08:00")
    eq("eight in the evening", "20:00")
    # "afternoon" must NOT collide with the "noon" substring (review HIGH)
    eq("two in the afternoon", "14:00")
    eq("five in the afternoon", "17:00")
    eq("four o'clock in the afternoon", "16:00")
    eq("at noon", "12:00")
    eq("high noon", "12:00")
    # military with a leading filler word
    eq("oh seven hundred", "07:00")
    eq("zero seven thirty", "07:30")
    # leading disfluency / lead-in must not reject a clearly-spoken time (audit)
    eq("um seven thirty", "07:30")
    eq("uh seven thirty", "07:30")
    eq("so seven thirty", "07:30")
    eq("okay seven thirty", "07:30")
    eq("make it seven thirty", "07:30")
    eq("how about seven thirty", "07:30")
    eq("around seven", "07:00")
    eq("um quarter past six", "06:15")
    # relative "to" must resolve am/pm on the TARGET hour before subtracting (audit):
    # "quarter to one pm" is 12:45, not 00:45.
    eq("quarter to one pm", "12:45")
    eq("quarter to twelve", "11:45")
    eq("twenty to eight", "07:40")
    # nonsense -> None
    eq("hello there operator", None)
    eq("", None)
    eq("kitchen please", None)
    eq("um uh so", None)


def test_store_set_get():
    now = 1781000000.0
    base = datetime.datetime.fromtimestamp(now).replace(minute=0, second=0, microsecond=0)
    ahead = base + datetime.timedelta(hours=1)
    e = store.set_wakeup("11", ahead.strftime("%H:%M"), now_epoch=now)
    check("store: target is today when time is still ahead", e["target_epoch"] == int(ahead.timestamp()))
    check("store: get returns the entry", store.get("11")["hhmm"] == ahead.strftime("%H:%M"))
    check("store: all_wakeups includes it", "11" in store.all_wakeups())
    behind = base - datetime.timedelta(hours=1)
    e2 = store.set_wakeup("12", behind.strftime("%H:%M"), now_epoch=now)
    check("store: target rolls to tomorrow when time has passed",
          e2["target_epoch"] == int((behind + datetime.timedelta(days=1)).timestamp()))
    check("store: cancel returns True + removes", store.cancel("12") is True and store.get("12") is None)
    check("store: cancel of a missing ext is False", store.cancel("99") is False)


def test_store_cancel_if():
    now = 1781000000.0
    e = store.set_wakeup("13", "06:30", now_epoch=now)
    tgt = e["target_epoch"]
    # Wrong epoch (e.g. it was re-set) must NOT delete it.
    check("cancel_if: stale epoch does not remove", store.cancel_if("13", tgt - 999) is False and store.get("13") is not None)
    # Matching epoch removes it.
    check("cancel_if: matching epoch removes", store.cancel_if("13", tgt) is True and store.get("13") is None)


def test_store_due():
    for k in list(store.all_wakeups()):
        store.cancel(k)
    now = 1781000000.0
    store.set_wakeup("11", "07:00", now_epoch=now)
    tgt = store.get("11")["target_epoch"]
    fired, missed = store.due(tgt - 10)
    check("due: before the time -> nothing", not fired and not missed)
    fired, missed = store.due(tgt + 5)
    check("due: at/after the time within grace -> fired", any(x[0] == "11" for x in fired))
    check("due: a fired wake-up is left for the scheduler to remove", store.get("11") is not None)
    fired, missed = store.due(tgt + store.GRACE_SECONDS + 60)
    check("due: past the grace window -> missed and removed",
          any(x[0] == "11" for x in missed) and store.get("11") is None)


# ── per-room wake-up scenes (v0.45.0) ────────────────────────────────────────

import importlib.machinery as _mach  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_sp = _mach.SourceFileLoader(
    "agi_speech_forscenes",
    str(_Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
        / "switchboard" / "operator" / "agi_speech.py")).load_module()


def test_channel_ext_parses_pjsip_channels() -> None:
    assert _sp.channel_ext({"agi_channel": "PJSIP/12-0000000a"}) == "12"
    assert _sp.channel_ext({"agi_channel": "PJSIP/19-00000001"}) == "19"
    # Not a room endpoint → "" so the caller falls back instead of guessing.
    assert _sp.channel_ext({"agi_channel": "Local/s@wakeup-deliver-0001;2"}) == ""
    assert _sp.channel_ext({"agi_channel": "PJSIP/trunk-00000005"}) == ""
    assert _sp.channel_ext({"agi_channel": ""}) == ""
    assert _sp.channel_ext({}) == ""


def test_wakeup_scene_for_prefers_room_then_falls_back() -> None:
    wk = {"scene": "scene.house_default",
          "scenes": {"12": "scene.wakeup_kitchen", "19": "scene.wakeup_master_bedroom"}}
    assert _sp.wakeup_scene_for(wk, "12") == "scene.wakeup_kitchen"
    assert _sp.wakeup_scene_for(wk, "19") == "scene.wakeup_master_bedroom"
    # A room with no entry of its own keeps the whole-house scene: adding
    # per-room scenes must never silently drop existing behavior.
    assert _sp.wakeup_scene_for(wk, "13") == "scene.house_default"
    assert _sp.wakeup_scene_for(wk, "") == "scene.house_default"
    # No global scene configured and no per-room entry → nothing fires.
    assert _sp.wakeup_scene_for({"scenes": {"12": "scene.k"}}, "13") == ""
    assert _sp.wakeup_scene_for({}, "12") == ""
    # Malformed 'scenes' must not raise.
    assert _sp.wakeup_scene_for({"scene": "scene.a", "scenes": "nope"}, "12") == "scene.a"


def test_every_wakeup_attempt_leaves_a_record(tmp_path) -> None:
    """A wake-up that rings out must not vanish.

    The QoS ledger is written from the dialplan's hangup extension, so it can
    only ever describe a leg that ANSWERED. The 06:18 wake-up on 2026-09-03 rang
    ext 19 and produced no record of any kind -- "ring queued=True", "Called 19",
    "is ringing", then silence for 98 minutes. Nothing distinguished "the phone
    never rang" from "the user ignored it", on an alarm clock.

    A ring-queued record with no matching call record IS the no-answer signal."""
    import json as _json
    import sys as _sys
    from importlib.machinery import SourceFileLoader

    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    _sys.path.insert(0, str(webui))
    delivery = SourceFileLoader("delivery", str(webui / "delivery.py")).load_module()

    out = tmp_path / "sub" / "delivery.jsonl"     # nested: the writer must mkdir
    real = delivery.OUTCOME_PATH
    delivery.OUTCOME_PATH = str(out)
    try:
        delivery.record("19", "wakeup", "ring-queued", hhmm="06:18", ring_seconds=60)
        delivery.record("14", "wakeup", "deferred", hhmm="07:00",
                        device_state="In use")
        delivery.record("19", "wakeup", "originate-refused", hhmm="06:30")
        delivery.record("19", "announce", "unreachable", device_state="UNAVAILABLE")
    finally:
        delivery.OUTCOME_PATH = real

    recs = [_json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    check("wakeup record: one line per attempt", len(recs) == 4)
    check("wakeup record: every line is dated", all(r.get("ts") for r in recs))
    check("wakeup record: the ring is recorded",
          recs[0]["kind"] == "wakeup" and recs[0]["outcome"] == "ring-queued")
    check("wakeup record: it carries the scheduled time", recs[0]["hhmm"] == "06:18")
    check("wakeup record: and the ring window, so a no-answer is datable",
          recs[0]["ring_seconds"] == 60)
    check("wakeup record: a deferral is recorded, not just logged",
          recs[1]["outcome"] == "deferred" and recs[1]["device_state"] == "In use")
    check("wakeup record: a refused originate is distinguishable from a ring",
          recs[2]["outcome"] == "originate-refused")
    # Wake-ups and announcements share the file and must stay distinguishable.
    check("wakeup record: kind separates the alarm clock from announcements",
          [r["kind"] for r in recs] == ["wakeup", "wakeup", "wakeup", "announce"])
    check("wakeup record: absent optionals are omitted, not written as null",
          "device_state" not in recs[0] and "hhmm" not in recs[3])

    # An unwritable path must never stop an alarm ringing.
    delivery.OUTCOME_PATH = "/proc/cannot/write/here.jsonl"
    try:
        delivery.record("19", "wakeup", "ring-queued")
        check("wakeup record: an unwritable path is swallowed", True)
    finally:
        delivery.OUTCOME_PATH = real


def test_tick_records_the_attempt_it_actually_made(tmp_path) -> None:
    """tick() must WRITE the record, not merely be able to.

    Recording is done by a shared helper with its own tests -- but a helper that
    is never called is worth nothing, and mutation testing showed both call
    sites in tick() surviving while the helper was fully covered. That is the
    eighth gap of this shape in this work, so the caller gets driven directly.

    Two paths matter: a wake-up that fires (ring-queued) and one deferred
    because the room was busy at its appointed minute. Both were previously only
    lines in a container log that carries no timestamps."""
    import json as _json
    import sys as _sys
    from importlib.machinery import SourceFileLoader

    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    _sys.path.insert(0, str(webui))
    delivery = SourceFileLoader("delivery", str(webui / "delivery.py")).load_module()

    out = tmp_path / "d.jsonl"
    saved_path = delivery.OUTCOME_PATH
    delivery.OUTCOME_PATH = str(out)

    # scheduler.py resolves store/ami/ha_client at IMPORT time from absolute
    # container paths, so pre-register stand-ins before loading it.
    class _Pre:
        @staticmethod
        def due(now): return ([], [])
        @staticmethod
        def cancel_if(ext, epoch): return True
        @staticmethod
        def get_endpoints(): return []
        @staticmethod
        def originate_wakeup(ext, ring): return True
        @staticmethod
        def notify(*a, **k): return True

    pre_saved = {k: _sys.modules.get(k) for k in ("store", "ami", "ha_client", "delivery")}
    for k in ("store", "ami", "ha_client"):
        _sys.modules[k] = _Pre
    _sys.modules["delivery"] = delivery
    try:
        sched = SourceFileLoader(
            "sw_scheduler",
            str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
                / "switchboard" / "wakeup" / "scheduler.py")).load_module()
    finally:
        for k, v in pre_saved.items():
            if v is None:
                _sys.modules.pop(k, None)
            else:
                _sys.modules[k] = v

    saved = {k: getattr(sched, k, None) for k in ("store", "ami", "ha_client", "_delivery")}
    try:
        sched._delivery = delivery

        class _Store:
            @staticmethod
            def due(now):
                return ([("19", {"hhmm": "06:18", "target_epoch": now}),
                         ("14", {"hhmm": "07:00", "target_epoch": now})], [])
            @staticmethod
            def cancel_if(ext, epoch): return True

        class _AMI:
            @staticmethod
            def get_endpoints():
                # The real shape: a list of {"name", "state"} dicts. An earlier
                # version of this stub invented endpoint_states(), which made
                # tick() take the AMI-down path and defer BOTH wake-ups -- the
                # recording was correct, the fixture was not.
                return [{"name": "19", "state": "Not in use"},   # idle -> rings
                        {"name": "14", "state": "In use"}]        # busy -> deferred
            @staticmethod
            def originate_wakeup(ext, ring): return True

        sched.store = _Store
        sched.ami = _AMI
        sched.ha_client = None
        sched.tick()
    finally:
        for k, v in saved.items():
            if v is not None:
                setattr(sched, k, v)
        delivery.OUTCOME_PATH = saved_path

    recs = [_json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    by_ext = {r["ext"]: r for r in recs}
    check("tick: the wake-up that fired is recorded", "19" in by_ext)
    check("tick: it is recorded as a queued ring",
          by_ext.get("19", {}).get("outcome") == "ring-queued")
    check("tick: with the scheduled time, so a no-answer is datable",
          by_ext.get("19", {}).get("hhmm") == "06:18")
    check("tick: the DEFERRED wake-up is recorded too", "14" in by_ext)
    check("tick: named as deferred, with the state that caused it",
          by_ext.get("14", {}).get("outcome") == "deferred"
          and by_ext.get("14", {}).get("device_state") == "In use")
    check("tick: both are tagged as wake-ups, not announcements",
          all(r["kind"] == "wakeup" for r in recs))


# ── v0.70.0: a ring that is never answered must be DETECTED ─────────────────
#
# THE FAILURE THIS PINS. `ami.originate_wakeup` returns True the moment AMI
# accepts the request. The scheduler treated that as delivery — it wrote
# `ring-queued` and consumed the wake-up — so a ring-out and a wake-up that
# actually woke somebody produced byte-identical records. Measured on the live
# system: 2026-09-03 06:18 and 2026-09-04 06:12 both rang ext 19 unanswered and
# every ledger read healthy.
#
# [wakeup-deliver] runs ONLY on answer and now records `answered`, so the two
# facts can finally be joined. These tests assert the join, not the strings.

def _reconciler(tmp_path):
    """Load the scheduler with delivery pointed at a temp ledger."""
    import sys as _sys
    from importlib.machinery import SourceFileLoader
    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    _sys.path.insert(0, str(webui))
    delivery = SourceFileLoader("delivery", str(webui / "delivery.py")).load_module()
    delivery.OUTCOME_PATH = str(tmp_path / "d.jsonl")

    class _Pre:
        @staticmethod
        def due(now): return ([], [])
        @staticmethod
        def cancel_if(ext, epoch): return True
        @staticmethod
        def get_endpoints(): return []
        @staticmethod
        def originate_wakeup(ext, ring): return True
        @staticmethod
        def notify(*a, **k): return True
        @staticmethod
        def push(*a, **k): return True

    pre = {k: _sys.modules.get(k) for k in ("store", "ami", "ha_client", "delivery")}
    for k in ("store", "ami", "ha_client"):
        _sys.modules[k] = _Pre
    _sys.modules["delivery"] = delivery
    try:
        sched = SourceFileLoader(
            "sw_sched_reconcile",
            str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
                / "switchboard" / "wakeup" / "scheduler.py")).load_module()
    finally:
        for k, v in pre.items():
            if v is None: _sys.modules.pop(k, None)
            else: _sys.modules[k] = v
    sched._delivery = delivery
    return sched, delivery


def _judge_at(sched, now):
    """_reconcile_rings(now) with the scheduler's own clock reading `now` too: a
    second ring is timed from when it was placed (v0.130.8), read from it."""
    import types
    sched.time = types.SimpleNamespace(time=lambda: now)
    sched._reconcile_rings(now)


def test_ringout_is_detected_and_rung_again(tmp_path):
    sched, delivery = _reconciler(tmp_path)
    rings, pushes = [], []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): rings.append(ext); return True

        @staticmethod
        def get_endpoints():
            # v0.84.0 — the RE-RING is now gated on the same endpoint state the
            # first ring is, because an Async Originate returns success whether
            # or not a channel is ever created. A stub without this makes the
            # reconciler skip the second ring and the test reads as a failure of
            # the reconciler rather than of the stub.
            return [{"name": "19", "state": "Not in use"}]
    class _HA:
        @staticmethod
        def push(msg, title="", target="", critical=False):
            pushes.append({"critical": critical, "target": target}); return True
        @staticmethod
        def notify(*a, **k): return True
    sched.ami, sched.ha_client = _AMI, _HA

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": False}

    # Too early to judge — the phone may still be ringing.
    sched._reconcile_rings(t0 + sched.RETRY_AFTER - 1)
    check("reconcile: does not judge a ring that is still in its window",
          rings == [] and "19" in sched._ringing)

    # Past the window with no `answered` record: ring again.
    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)
    check("reconcile: an unanswered ring is rung a SECOND time", rings == ["19"])
    check("reconcile: the retry is remembered", sched._ringing["19"]["retried"] is True)
    check("reconcile: no push yet — the second ring has not been judged", pushes == [])


def test_a_delivered_wakeup_is_never_escalated(tmp_path):
    """The control. Without this, a fix that escalates everything would pass.

    v0.77.0 — this used to record only `answered` and assert no escalation. That
    made it the control for the WRONG claim: `answered` is written the instant
    the leg is picked up, before a word is played, so the test was asserting
    that a pickup is a delivery. It is not, and the difference was live on
    2026-09-02 at 06:15:21. The control now records the milestone that means the
    time was actually spoken; `test_a_wakeup_answered_in_silence_escalates`
    covers the case this one used to swallow.
    """
    sched, delivery = _reconciler(tmp_path)
    rings, pushes = [], []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): rings.append(ext); return True

        @staticmethod
        def get_endpoints():
            # v0.84.0 — the RE-RING is now gated on the same endpoint state the
            # first ring is, because an Async Originate returns success whether
            # or not a channel is ever created. A stub without this makes the
            # reconciler skip the second ring and the test reads as a failure of
            # the reconciler rather than of the stub.
            return [{"name": "19", "state": "Not in use"}]
    class _HA:
        @staticmethod
        def push(*a, **k): pushes.append(1); return True
        @staticmethod
        def notify(*a, **k): return True
    sched.ami, sched.ha_client = _AMI, _HA

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": False}
    # [wakeup-deliver] ran to the point where the greeting and the time have
    # both played — the sleeper demonstrably heard it.
    delivery.record("19", "wakeup", "answered")
    delivery.record("19", "wakeup", "spoken")

    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)
    check("reconcile: a DELIVERED wake-up is not rung again", rings == [])
    check("reconcile: a DELIVERED wake-up raises no alert", pushes == [])
    check("reconcile: the delivered ring stops being tracked", "19" not in sched._ringing)


def test_a_wakeup_answered_in_silence_escalates(tmp_path):
    """The single worst outcome this feature has, and it read as a success.

    2026-09-02 06:15:21 MST. asterisk.log: `PJSIP/19-00000002 answered` ->
    `Set(SW_STAGE=scene)` -> `Wait("1")` -> `Spawn extension (wakeup-deliver, s,
    7) exited non-zero`. The far end dropped one second after answering, during
    the Wait that precedes the greeting. Telemetry on that leg: `billsec=0
    rxcount=34 txcount=0` — Asterisk transmitted ZERO audio packets.

    Somebody picked up an alarm call and heard nothing, and because `answered`
    had already been written the scheduler filed it as ANSWERED, consumed the
    wake-up, and every ledger and notification path read healthy.
    """
    sched, delivery = _reconciler(tmp_path)
    rings, pushes = [], []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): rings.append(ext); return True

        @staticmethod
        def get_endpoints():
            # v0.84.0 — the RE-RING is now gated on the same endpoint state the
            # first ring is, because an Async Originate returns success whether
            # or not a channel is ever created. A stub without this makes the
            # reconciler skip the second ring and the test reads as a failure of
            # the reconciler rather than of the stub.
            return [{"name": "19", "state": "Not in use"}]

    class _HA:
        @staticmethod
        def push(msg, **k): pushes.append(msg); return True

        @staticmethod
        def notify(*a, **k): return True
    sched.ami, sched.ha_client = _AMI, _HA
    # The operator's diagnostic is the only place the two failures are
    # distinguished before the second ring, so it is worth asserting: a mutant
    # that collapsed the wording survived the whole suite when only the push
    # was checked.
    logged = []
    _real_log = sched.log
    sched.log = lambda m: logged.append(m)

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:15",
                            "started": t0, "since": t0, "retried": False}
    delivery.record("19", "wakeup", "answered")     # picked up...
    # ...and nothing else. No `spoken`: the greeting never played.

    _judge_at(sched, t0 + sched.RETRY_AFTER + 1)
    check("silent-answer: the phone is rung a SECOND time", rings == ["19"])
    import json as _j
    recs = [_j.loads(l) for l in
            open(delivery.OUTCOME_PATH).read().splitlines() if l.strip()]
    check("silent-answer: recorded as answered-silent, not as a delivery",
          any(o["outcome"] == "answered-silent" for o in recs))

    _judge_at(sched, t0 + 2 * sched.RETRY_AFTER + 2)
    check("silent-answer: the second failure escalates audibly", len(pushes) == 1)
    check("silent-answer: and the push says WHICH failure it was",
          "picked up" in pushes[0] and "played no audio" in pushes[0])
    check("silent-answer: the ring stops being tracked", "19" not in sched._ringing)
    check("silent-answer: the log names WHICH failure, not just 'unanswered'",
          any("answered but played nothing" in m for m in logged))
    sched.log = _real_log


def test_two_unanswered_rings_escalate_audibly(tmp_path):
    sched, delivery = _reconciler(tmp_path)
    pushes, cards = [], []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): return True
    class _HA:
        @staticmethod
        def push(msg, title="", target="", critical=False):
            pushes.append({"critical": critical, "target": target, "msg": msg}); return True
        @staticmethod
        def notify(msg, title="", notification_id=""): cards.append(msg); return True
    sched.ami, sched.ha_client = _AMI, _HA

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": True}
    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)

    check("escalate: a second unanswered ring pushes to the phone", len(pushes) == 1)
    check("escalate: the push is CRITICAL so it sounds through Do Not Disturb",
          pushes and pushes[0]["critical"] is True)
    check("escalate: it names the time so the message is actionable",
          pushes and "06:18" in pushes[0]["msg"])
    check("escalate: no duplicate drawer card when the push succeeded", cards == [])
    check("escalate: tracking stops after the final verdict", "19" not in sched._ringing)


def test_push_failure_falls_back_to_the_drawer_card(tmp_path):
    """A dead push target must not swallow the signal entirely."""
    sched, delivery = _reconciler(tmp_path)
    cards = []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): return True
    class _HA:
        @staticmethod
        def push(*a, **k): return False        # e.g. the companion app is gone
        @staticmethod
        def notify(msg, title="", notification_id=""): cards.append(msg); return True
    sched.ami, sched.ha_client = _AMI, _HA

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": True}
    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)
    check("escalate: a failed push falls back to the notification card", len(cards) == 1)


def test_outcomes_since_respects_ext_kind_outcome_and_time(tmp_path):
    """The join itself. A reader that matches too loosely would mark a ring-out
    answered — the exact failure it exists to catch, inverted."""
    import sys as _sys
    from importlib.machinery import SourceFileLoader
    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    delivery = SourceFileLoader("delivery_join", str(webui / "delivery.py")).load_module()
    delivery.OUTCOME_PATH = str(tmp_path / "j.jsonl")
    import time as _t
    t0 = _t.time()
    delivery.record("19", "wakeup", "answered")
    check("join: finds the matching record", delivery.outcomes_since("19", "wakeup", "answered", t0 - 5))
    check("join: a different ext does not match", not delivery.outcomes_since("14", "wakeup", "answered", t0 - 5))
    check("join: a different kind does not match", not delivery.outcomes_since("19", "announce", "answered", t0 - 5))
    check("join: a different outcome does not match", not delivery.outcomes_since("19", "wakeup", "ring-queued", t0 - 5))
    check("join: a record from BEFORE the ring does not count",
          not delivery.outcomes_since("19", "wakeup", "answered", t0 + 3600))
    check("join: a missing file is not an answer",
          not SourceFileLoader("d2", str(webui / "delivery.py")).load_module().outcomes_since("19", "wakeup", "answered", 0))


def test_an_unwritable_ledger_is_not_read_as_nobody_answered(tmp_path):
    """THE REGRESSION THIS CLOSES, and it was live.

    v0.70.0's reconciler asks "was an `answered` record written?". If the ledger
    cannot be WRITTEN at all, that answer is always no — for a wake-up somebody
    picked up exactly as much as for one that rang out.

    On the live system /share/switchboard was created root-owned 0644 while the
    AGI runs as `asterisk`, so every `answered` write failed with EACCES and
    `delivery.record()` swallowed it. Every ANSWERED wake-up would therefore have
    been rung a second time and then escalated with a critical, DND-bypassing
    push telling the owner nobody had picked up.

    A missing instrument is not a measurement. Escalating on one is worse than
    not escalating at all."""
    sched, delivery = _reconciler(tmp_path)
    rings, pushes = [], []

    class _AMI:
        @staticmethod
        def originate_wakeup(ext, ring): rings.append(ext); return True

        @staticmethod
        def get_endpoints():
            # v0.84.0 — the RE-RING is now gated on the same endpoint state the
            # first ring is, because an Async Originate returns success whether
            # or not a channel is ever created. A stub without this makes the
            # reconciler skip the second ring and the test reads as a failure of
            # the reconciler rather than of the stub.
            return [{"name": "19", "state": "Not in use"}]
    class _HA:
        @staticmethod
        def push(*a, **k): pushes.append(1); return True
        @staticmethod
        def notify(*a, **k): return True
    sched.ami, sched.ha_client = _AMI, _HA
    delivery.is_writable = lambda: False        # the live EACCES condition

    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": False}
    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)

    check("an unwritable ledger does not trigger a second ring", rings == [])
    check("an unwritable ledger does not fire a critical push", pushes == [])
    check("the unjudgeable ring stops being tracked", "19" not in sched._ringing)

    # And the control: with a writable ledger the same setup DOES escalate, so
    # the guard cannot be a blanket "never escalate".
    delivery.is_writable = lambda: True
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:18", "started": t0, "since": t0, "retried": False}
    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)
    check("a WRITABLE ledger still detects the ring-out", rings == ["19"])


def test_record_reports_whether_it_actually_wrote(tmp_path):
    """`record()` swallowing EACCES is what made the live failure invisible."""
    import sys as _sys
    from importlib.machinery import SourceFileLoader
    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    d = SourceFileLoader("delivery_rep", str(webui / "delivery.py")).load_module()
    d.OUTCOME_PATH = str(tmp_path / "ok.jsonl")
    check("a successful write reports True", d.record("19", "wakeup", "answered") is True)
    # Point it at a path that cannot be created: a FILE used as a directory.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    d.OUTCOME_PATH = str(blocker / "nested" / "x.jsonl")
    check("a failed write reports False, it does not pretend to have succeeded",
          d.record("19", "wakeup", "answered") is False)


def test_is_writable_actually_probes_the_filesystem(tmp_path):
    """The reconciler's fail-safe is only as good as this probe.

    A previous version of this suite stubbed `is_writable` in every test, so a
    mutant that made it return True unconditionally survived — the guard would
    have been re-armed into the exact regression it exists to prevent, with a
    green suite. This exercises the real function."""
    import os as _os
    from importlib.machinery import SourceFileLoader
    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    d = SourceFileLoader("delivery_probe", str(webui / "delivery.py")).load_module()

    ok = tmp_path / "w" / "d.jsonl"
    d.OUTCOME_PATH = str(ok)
    check("a creatable path is writable", d.is_writable() is True)

    d.record("19", "wakeup", "answered")
    check("an existing writable file is writable", d.is_writable() is True)

    # Now make the real file unwritable and confirm the probe NOTICES.
    _os.chmod(ok, 0o444)
    try:
        # root ignores the mode bits, so only assert when the test user is not root.
        if _os.geteuid() != 0:
            check("a read-only ledger reports NOT writable", d.is_writable() is False)
        else:
            check("running as root — mode bits do not apply, probe skipped", True)
    finally:
        _os.chmod(ok, 0o644)

    # A path whose parent is a FILE cannot be created at all.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    d.OUTCOME_PATH = str(blocker / "nested" / "x.jsonl")
    check("an uncreatable path reports NOT writable", d.is_writable() is False)


def test_the_escalation_does_not_claim_a_ring_that_never_happened(tmp_path):
    """★ The push used to assert "The phone rang twice and nobody picked up".

    The scheduler cannot know that. `ami.originate_wakeup` issues an Async
    Originate, which AMI answers "queued" the instant it accepts the request —
    before any channel exists. If Asterisk then fails to create the dialog, the
    phone never rings. Five such errors are in the durable log:

      Endpoint '19': Could not create dialog to invalid URI '19'

    four of them for the cordless, three inside an add-on restart window. On
    those the alarm-clock escalation woke somebody at 6am to tell them their
    phone had rung twice, which it had not.

    The re-ring is now gated on the same endpoint state the first ring is, so
    the scheduler knows whether it went out — and says only that.
    """
    sched, delivery = _reconciler(tmp_path)
    pushes = []

    class _HA:
        @staticmethod
        def push(msg, **k): pushes.append(msg); return True

        @staticmethod
        def notify(msg, **k): pushes.append(msg); return True

    class _AMIUnavailable:
        @staticmethod
        def originate_wakeup(ext, ring):
            raise AssertionError("the re-ring must not be attempted at all")

        @staticmethod
        def get_endpoints():
            # The restart-convergence shape: the handset has not re-registered.
            return [{"name": "19", "state": "Unavailable"}]

    sched.ami, sched.ha_client = _AMIUnavailable, _HA
    t0 = 1_000_000.0
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:15",
                            "started": t0, "since": t0, "retried": False}

    sched._reconcile_rings(t0 + sched.RETRY_AFTER + 1)     # first judgement
    import json as _j
    recs = [_j.loads(l) for l in
            open(delivery.OUTCOME_PATH).read().splitlines() if l.strip()]
    check("re-ring: an unavailable handset is NOT rung a second time",
          any(r["outcome"] == "re-ring-skipped" for r in recs))
    check("re-ring: and the skip records the device state that caused it",
          any(r.get("device_state") == "Unavailable" for r in recs))

    # ★ v0.100.0 — THE SKIP ESCALATES ON THE SPOT, and this half of the test used
    # to fabricate the state that made it look as though it did.
    #
    # It set `{"retried": True, "rang_again": False}` by hand and judged again.
    # The code cannot produce that pair: `retried` is set True only in the branch
    # that also sets `rang_again` True. So the assertions below were reading a
    # message arm that was DEAD — the careful "second attempt was not made"
    # wording, written and fixed once in v0.84.0, could never be reached from the
    # path it was written for, because that path escalated to nobody at all. The
    # skip recorded a row and stopped.
    #
    # Note this is the very mistake the comment forty lines down warns about,
    # committed in the same test. Driving it end to end is what exposed it.
    check("re-ring: a skipped second attempt escalates immediately",
          len(pushes) == 1)
    check("re-ring: and does NOT claim the phone rang twice",
          "rung twice" not in pushes[0])
    check("re-ring: it says the second attempt was not made",
          "second attempt was not made" in pushes[0])
    check("re-ring: and names why, rather than leaving it unexplained",
          "handset was not available" in pushes[0])
    check("re-ring: the verdict is recorded alongside the push",
          any(r["outcome"] == "undelivered" and r.get("reason") == "re-ring-skipped"
              for r in [_j.loads(l) for l in
                        open(delivery.OUTCOME_PATH).read().splitlines() if l.strip()]))
    check("re-ring: and the ring is no longer tracked",
          "19" not in sched._ringing)

    # ★ ...and when the second ring DID go out, it must say so — driven END TO
    # END, never by hand-setting the flag in the fixture.
    #
    # A first version of this test wrote `"rang_again": True` into the dict
    # itself, which asserted the MESSAGE FORMATTING given a flag and nothing
    # about whether the code ever sets it. It did not: `rang_again` was a local
    # stored after the if/else, and the success branch `continue`d past the
    # store, so the flag was False on every re-ring that actually happened. The
    # escalation added to stop the alert over-claiming was under-claiming
    # instead, and this test passed throughout.
    pushes.clear()
    rings = []
    sched.ami = type("A", (), {
        "originate_wakeup": staticmethod(lambda e, r: rings.append(e) or True),
        "get_endpoints": staticmethod(
            lambda: [{"name": "19", "state": "Not in use"}])})
    sched._ringing.clear()
    sched._ringing["19"] = {"target_epoch": t0, "hhmm": "06:15",
                            "started": t0, "since": t0, "retried": False}
    # Pass 1: the handset is available, so the re-ring goes out and the code —
    # not the fixture — records that it did.
    _judge_at(sched, t0 + sched.RETRY_AFTER + 1)
    check("re-ring: an available handset IS rung a second time", rings == ["19"])
    check("re-ring: and the code itself records that it rang",
          sched._ringing.get("19", {}).get("rang_again") is True)
    # Pass 2: that second ring also goes unanswered -> escalate.
    _judge_at(sched, t0 + 2 * sched.RETRY_AFTER + 2)
    check("re-ring: a real second ring IS reported as one",
          pushes and "rung twice" in pushes[0])
    check("re-ring: and it does NOT claim the attempt was skipped",
          pushes and "second attempt was not made" not in pushes[0])


def test_a_missed_wakeup_is_recorded_and_its_notification_retried(tmp_path):
    """2026-10-04: a power cut took the host down from 01:46 to 08:15. At 08:15 the
    scheduler found the 08:00 wake-up already missed, logged one line, and made ONE
    notify attempt while Home Assistant Core was still booting — so the miss left
    no ledger row and no notification. Now: a `missed` row with the cause, and a
    notification retried every tick until Home Assistant accepts it."""
    import json as _json
    import sys as _sys

    webui = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
             / "switchboard" / "webui")
    _sys.path.insert(0, str(webui))
    delivery = SourceFileLoader("delivery", str(webui / "delivery.py")).load_module()
    out = tmp_path / "d.jsonl"
    saved_path = delivery.OUTCOME_PATH
    delivery.OUTCOME_PATH = str(out)

    class _Pre:
        @staticmethod
        def due(now): return ([], [])
        @staticmethod
        def get_endpoints(): return []
        @staticmethod
        def notify(*a, **k): return True
    pre_saved = {k: _sys.modules.get(k) for k in ("store", "ami", "ha_client", "delivery")}
    for k in ("store", "ami", "ha_client"):
        _sys.modules[k] = _Pre
    _sys.modules["delivery"] = delivery
    try:
        sched = SourceFileLoader(
            "sw_scheduler_missed",
            str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
                / "switchboard" / "wakeup" / "scheduler.py")).load_module()
    finally:
        for k, v in pre_saved.items():
            if v is None:
                _sys.modules.pop(k, None)
            else:
                _sys.modules[k] = v

    calls = []

    class _HA:
        answers = [False, True]           # Core still booting, then up
        @classmethod
        def notify(cls, message, title="", notification_id=""):
            calls.append((notification_id, message))
            return cls.answers.pop(0) if cls.answers else True

    started = sched._STARTED

    class _Store:
        first = True
        @classmethod
        def due(cls, now):
            if cls.first:
                cls.first = False
                return ([], [("19", {"hhmm": "08:00", "target_epoch": started - 900}),   # before start
                             ("14", {"hhmm": "07:00", "target_epoch": started + 1})])    # while running
            return ([], [])

    saved = {k: getattr(sched, k, None) for k in ("store", "ami", "ha_client", "_delivery", "_reconcile_rings")}
    try:
        sched._delivery = delivery
        sched.store = _Store
        sched.ami = _Pre
        sched.ha_client = _HA
        sched._reconcile_rings = lambda now: None
        sched._pending_missed.clear()

        sched.tick()
        rows = [_json.loads(l) for l in out.read_text().splitlines()]
        missed = {r["ext"]: r for r in rows if r.get("outcome") == delivery.WAKEUP_MISSED}
        check("missed: both misses are ledger rows", set(missed) == {"19", "14"})
        check("missed: due before the scheduler started -> not-running",
              missed["19"].get("reason") == delivery.MISSED_NOT_RUNNING)
        check("missed: due while it ran -> grace-expired",
              missed["14"].get("reason") == delivery.MISSED_GRACE_EXPIRED)
        check("missed: the outage message names the outage, not a busy phone",
              any("19" in nid and "was not running" in msg for nid, msg in calls)
              and not any("19" in nid and "busy or offline" in msg for nid, msg in calls))
        check("missed: a notify Home Assistant refused stays pending, and the one "
              "behind it waits for the next tick",
              set(sched._pending_missed) == {"19", "14"} and len(calls) == 1)

        sched.tick()
        check("missed: the next tick starts with the one that waited, posts both and "
              "clears them once accepted",
              not sched._pending_missed
              and [nid[-2:] for nid, _ in calls] == ["19", "14", "19"])
    finally:
        for k, v in saved.items():
            if v is not None:
                setattr(sched, k, v)
        sched._pending_missed.clear()
        delivery.OUTCOME_PATH = saved_path


# --------------------------------------------------------------------------- #
# v0.130.2: a time said twice, or corrected in the same breath. The reply was read
# left to right for an hour and its minutes, and a tens word takes the unit after
# it, so "Six thirty. Six thirty a.m." took the second "six" as the six of
# thirty-six and set 06:36; whatever followed was dropped, so "Seven thirty, no,
# six thirty a.m." set 07:30.

def test_a_missed_wakeup_card_gives_up_in_the_words_of_its_last_attempt() -> None:
    """notify() returns None for a post sent and not answered (v0.130.5): the
    card may exist, so the give-up line says 'not confirmed', not 'not accepted'."""
    import sys as _sys

    class _Pre:
        @staticmethod
        def due(now): return ([], [])
        @staticmethod
        def get_endpoints(): return []
        @staticmethod
        def notify(*a, **k): return True
    pre_saved = {k: _sys.modules.get(k) for k in ("store", "ami", "ha_client")}
    for k in ("store", "ami", "ha_client"):
        _sys.modules[k] = _Pre
    try:
        sched = SourceFileLoader(
            "sw_scheduler_missed_words",
            str(Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share"
                / "switchboard" / "wakeup" / "scheduler.py")).load_module()
    finally:
        for k, v in pre_saved.items():
            if v is None:
                _sys.modules.pop(k, None)
            else:
                _sys.modules[k] = v
    for answer, word in ((None, "still not confirmed"), (False, "still not accepted")):
        lines, calls = [], []

        class _HA:
            @staticmethod
            def notify(message, title="", notification_id="", _a=answer):
                calls.append(notification_id)
                return _a

        sched.ha_client, sched.log = _HA, lines.append
        sched._pending_missed.clear()
        sched._pending_missed["14"] = {"since": 1000.0, "message": "m"}
        sched._flush_missed_notifications(1010.0)
        check(f"{answer}: kept after its post", "14" in sched._pending_missed and len(calls) == 1)
        sched._flush_missed_notifications(1000.0 + sched.NOTIFY_RETRY_FOR + 1)
        check(f"{answer}: given up past its window", not sched._pending_missed)
        check(f"{answer}: the give-up line says '{word}' ({lines})",
              len(lines) == 1 and word in lines[0])


# --------------------------------------------------------------------------- #
_HOUR_WORDS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
               "ten", "eleven", "twelve"]
_MINUTE_WORDS = {"oh five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "twenty five": 25,
                 "thirty": 30, "thirty-five": 35, "forty": 40, "forty five": 45, "fifty": 50,
                 "fifty-five": 55}


def _hour_minutes():
    """(words, hour, minutes) for each hour and minute said the ordinary way."""
    for h, hw in enumerate(_HOUR_WORDS, 1):
        for mw, m in _MINUTE_WORDS.items():
            yield f"{hw} {mw}", h, m


def _same(spoken, want):
    got = timeparse.parse(spoken)
    assert got == want, f"{spoken!r}: wanted {want}, got {got}"


def test_a_time_said_twice_is_that_time():
    for words, h, m in _hour_minutes():
        am, pm = f"{h % 12:02d}:{m:02d}", f"{h % 12 + 12:02d}:{m:02d}"
        plain = am if h < 12 else pm          # with neither said: 12 is noon
        _same(words, plain)                   # precondition: said once
        for sep in (" ", ", ", ". ", "! ", ", yes, ", ". Yes. ", ", um, "):
            _same(f"{words}{sep}{words}", plain)
            _same(f"{words}{sep}{words}{sep}{words}", plain)
            _same(f"{words}{sep}{words} a.m.", am)
            _same(f"{words.capitalize()} p.m.{sep}{words} p.m.", pm)
            _same(f"{words} p.m.{sep}{words}", pm)
            _same(f"Please wake me at {words}{sep}{words} in the morning. Thanks.", am)
    eq("Six thirty. Six thirty a.m.", "06:30")
    eq("six thirty six thirty a.m.", "06:30")
    eq("Half past six. Six thirty.", "06:30")
    eq("6:30. 6:30 a.m.", "06:30")
    eq("6.30 a.m. 6.30 a.m.", "06:30")
    eq("630. 630 a.m.", "06:30")
    eq("Six thirty. 6:30 a.m.", "06:30")
    eq("Noon. Noon.", "12:00")


def test_an_hour_said_twice_is_one_hour():
    for h, hw in enumerate(_HOUR_WORDS, 1):
        _same(f"{hw} a.m. {hw} a.m.", f"{h % 12:02d}:00")
        _same(f"{hw.capitalize()} p.m. {hw}.", f"{h % 12 + 12:02d}:00")
        _same(f"{hw}, {hw} thirty a.m.", f"{h % 12:02d}:30")
        _same(f"{hw}. {hw} fifteen p.m.", f"{h % 12 + 12:02d}:15")
    for h, hw in enumerate(_HOUR_WORDS[:9], 1):
        _same(f"{hw} {hw}", f"{h:02d}:00")
        _same(f"{hw}, {hw} a.m.", f"{h:02d}:00")
    # A number that is also minutes is said twice for a time: ten past ten.
    eq("ten ten", "10:10")
    eq("eleven eleven a.m.", "11:11")
    eq("twelve twelve", "12:12")
    eq("twenty twenty", "20:20")
    eq("twenty one twenty one", "21:21")
    eq("ten ten ten ten", "10:10")
    eq("six oh six", "06:06")
    # ...and a zero is not an hour said twice.
    eq("zero zero thirty", "00:30")
    eq("oh oh five", "00:05")
    eq("oh, oh, oh", None)
    eq("06 06", "06:06")
    eq("seven seven seven", "07:00")
    eq("twenty twenty five", "20:25")
    eq("ten ten thirty", "10:30")
    eq("Ten ten, room twelve.", "10:10")
    eq("Ten ten. Oh, thank you.", "10:10")
    eq("Five oh five a.m., O.K.", "05:05")
    eq("Ten to ten. I want to sleep in.", "09:50")
    eq("Wake me at five to five, I need to catch a flight.", "04:55")
    eq("Ten to ten. Ten to ten a.m.", "09:50")
    # An hour and, later, the same hour with minutes are two things said.
    for um in ("uh", "um", "umm", "aum", "M", "er", "yes"):     # as whisper has written it
        eq(f"{um}, six, {um}, six thirty.", "06:30")
        eq(f"Seven thirty, no, {um}, six thirty.", "06:30")
    eq("Wake me at six, my bus is at six thirty.", "06:00")
    eq("Seven, please. Breakfast is at seven thirty.", "07:00")


def _asked_again(spoken):
    assert timeparse.parse(spoken) is None and timeparse.unsettled(spoken), (
        f"{spoken!r}: wanted to be asked again, got {timeparse.parse(spoken)}")


def test_two_different_times_are_asked_again():
    """Neither is set: 6:37, what "six thirty, seven thirty" used to set, is
    neither of them."""
    for words, _h, _m in _hour_minutes():
        if words.startswith("seven "):
            continue
        _asked_again(f"{words}. Seven fifteen.")
        _asked_again(f"{words}, seven fifteen a.m.")
        _asked_again(f"{words} a.m. seven fifteen a.m.")
        _asked_again(f"{words} a.m. Seven a.m.")
        _asked_again(f"{words} a.m. {words} p.m.")
        _asked_again(f"Change it from {words} to seven fifteen.")
    for h in _HOUR_WORDS[:5] + _HOUR_WORDS[6:]:
        _asked_again(f"Change it from six to {h}.")
        _asked_again(f"Change it from six o'clock to {h} o'clock.")
    for spoken in ("six a.m. seven a.m.", "change it from six a.m. to seven a.m.",
                   "change it from 6:30 to 7:30", "Noon. Midnight.",
                   "6:30, 7:30.", "6:30, 10:30.", "6:30. 10:30 a.m.", "6:30. 12:00.", "6:30, 18:30",
                   "6.30, 10.30 a.m.", "6.30 a.m. 7.30 a.m.", "seven hundred, eight hundred"):
        _asked_again(spoken)
    # A "to" or a "from" that names one time.
    eq("Change it to seven thirty.", "07:30")
    eq("ten minutes to seven", "06:50")
    eq("twenty to seven", "06:40")


def test_a_time_corrected_aloud_is_the_last_one():
    for words, h, m in _hour_minutes():
        am, pm = f"{h % 12:02d}:{m:02d}", f"{h % 12 + 12:02d}:{m:02d}"
        for take_back in ("no", "no, no", "sorry", "no, sorry", "wait", "no, wait", "actually",
                          "I mean", "make that", "make it", "scratch that", "or rather",
                          "change that to", "no, I said", "sorry, I meant", "no, let's say"):
            _same(f"Seven twenty, {take_back}, {words} a.m.", am)
            _same(f"seven twenty a.m. {take_back} {words} p.m.", pm)
            _same(f"Seven, {take_back}, {words} a.m. Thank you.", am)
            _same(f"Seven, {take_back}, {words} in the morning please", am)
            # The am/pm said with the first time holds when the second has none.
            _same(f"Seven twenty p.m., {take_back}, {words}", pm)
    for h, hw in enumerate(_HOUR_WORDS[:9], 1):
        _same(f"Seven twenty, no, {hw}.", f"{h:02d}:00")
        _same(f"Seven twenty, no, {hw} would be better.", f"{h:02d}:00")
    eq("Seven thirty, no, six thirty a.m.", "06:30")
    eq("Seven thirty. Sorry, could you make that six thirty.", "06:30")
    eq("Seven, no, eight, no, nine a.m.", "09:00")
    eq("Seven, no, six. Sorry.", "06:00")
    eq("Seven twenty, no, six thirty. Six thirty a.m.", "06:30")
    eq("7:30, no, 630.", "06:30")
    eq("Seven, I mean 730.", "07:30")
    # Only the am/pm taken back.
    eq("Five forty p.m., no, a.m.", "05:40")
    eq("Five forty a.m. Sorry, p.m.", "17:40")
    # Nothing to go to: the time said stands, as before.
    eq("Seven thirty, no.", "07:30")
    eq("Seven thirty, sorry.", "07:30")
    eq("Seven thirty p.m. No wake-up call this morning.", "19:30")
    eq("six thirty, no later than seven", "06:30")
    eq("six thirty rather than seven thirty", "06:30")
    eq("six thirty a.m. rather than seven a.m.", "06:30")
    eq("Change it to seven a.m. instead of six a.m.", "07:00")


def test_a_correction_that_may_not_be_a_time_is_asked_again():
    """What follows "no" or "make it" is taken as the time only when it says
    nothing else. A number in anything else is not the time: "wait, one thing"
    would be 1 a.m."""
    # A bare number can be the minutes or the hour.
    for spoken in ("Six fifteen, no, thirty.", "six ten, no, fifteen a.m.", "seven, no, forty five",
                   "Six fifteen, no, twenty thank you.", "Six fifteen, sorry, thirteen okay",
                   "Six fifteen, no, thirty. Never mind.", "six fifteen, no, ten",
                   "six fifteen, no, twelve", "seven thirty, no, oh"):
        _asked_again(spoken)
    eq("six fifteen, no, ten a.m.", "10:00")
    eq("six o'clock, no, ten", "10:00")
    eq("six, no, eleven", "11:00")
    eq("seven thirty, no, nine", "09:00")
    for spoken in ("Six thirty a.m., and make it two rings.", "Six thirty a.m. Wait, one thing.",
                   "Six thirty a.m. And make it a loud one.", "Six thirty a.m. No one else.",
                   "Six thirty a.m. No, I only need one wake-up call.",
                   "Six thirty a.m. Sorry, this is extension twelve.",
                   "Seven fifteen, actually. My meeting's at nine.",
                   "Seven a.m., no phone calls until eight.",
                   # The word that says so may stand before a comma of its own.
                   "Six thirty a.m. No rush, I need to be in by nine.",
                   "Six thirty. Sorry to bother you, I need to be in at nine.",
                   "Six thirty. Sorry, just one wake-up call.",
                   "Six thirty. Sorry, I need to be in by nine."):
        _asked_again(spoken)
    # ...and "make it" to somewhere corrects nothing.
    eq("Wake me up at seven so I can make it to work by eight.", "07:00")
    eq("Wake me at six thirty so I can make it to church at nine.", "06:30")
    eq("I need to make it there, so six thirty.", "06:30")
    eq("Set it for seven thirty so I make it in by nine.", "07:30")
    eq("Wake me at six thirty so I'll make it by eight.", "06:30")
    eq("Seven, make it for eight.", "08:00")


def test_what_follows_not_is_not_the_time():
    eq("Seven thirty, not six thirty.", "07:30")
    eq("Seven thirty, no, not six thirty.", "07:30")
    eq("Seven a.m., not six a.m.", "07:00")
    eq("Six thirty, not seven thirty p.m.", "18:30")
    eq("Six, not seven, a.m.", "06:00")
    eq("Seven thirty, not six forty, five.", "07:30")
    eq("Seven thirty, but not six thirty.", "07:30")
    # ...not even when it is the same hour.
    eq("Seven, not seven thirty.", "07:00")
    eq("I said seven, not seven thirty.", "07:00")
    eq("Six a.m. not six thirty.", "06:00")
    eq("Change it to seven instead of seven thirty.", "07:00")
    for spoken in ("Not six thirty, seven thirty.", "Not six thirty, seven.", "No, not six thirty, seven a.m.",
                   "Not seven, eight a.m.", "Not 6:30, 7 a.m.", "Not six a.m. Seven a.m.",
                   "Not six thirty but seven thirty.", "Not six but seven.",
                   "It's not six, it's seven.", "I said not six, seven.",
                   # Which half of the day is not read out of "not".
                   "Six a.m., not p.m.", "Seven thirty, not a.m. p.m.",
                   "Seven, not in the morning but in the evening."):
        _asked_again(spoken)
    eq("why not six thirty", "06:30")
    eq("why not six, fifteen", "06:15")
    eq("not to worry, seven", "07:00")
    eq("I'm not sure, six, thirty", "06:30")
    eq("why not midnight a.m.", "00:00")


def test_a_take_back_before_any_time_is_a_lead_in():
    for lead in ("No, ", "No. ", "Sorry, ", "Wait, ", "Actually, ", "I mean ", "Make it ",
                 "Make that ", "Change it to ", "No, no, ", "No, sorry, "):
        for words, h, m in _hour_minutes():
            _same(f"{lead}{words} a.m.", f"{h % 12:02d}:{m:02d}")
    eq("make it 730", "07:30")
    eq("No, 630 a.m.", "06:30")
    eq("make it nineteen", "19:00")


def test_a_comma_inside_one_time_does_not_split_it():
    """whisper puts commas and stops inside one time. Each of these reads as it
    did on 0.130.1."""
    eq("Six, ten, eight a.m.", "06:10")         # live 2026-12-09: 6:10 was meant
    eq("Six thirty-five, eight, seven.", "06:35")
    eq("Six, thirty a.m.", "06:30")
    eq("Six. Thirty a.m.", "06:30")
    eq("Six forty, five a.m.", "06:45")
    eq("Six. Forty. Five.", "06:45")
    eq("Six a.m. Thirty.", "06:30")
    eq("6.15 a.m.", "06:15")
    eq("6. 25 a.m.", "06:25")
    eq("6, 45 a.m.", "06:45")
    eq("06.06 a.m.", "06:06")
    eq("Ten, to seven.", "06:50")
    eq("Quarter, past six, a.m.", "06:15")
    eq("Six thirty a.m. December 12.", "06:30")
    eq("Ten ten a.m. December 12.", "10:10")
    eq("Twelve o'clock, midnight.", "00:00")
    eq("12:00, midnight", "00:00")
    eq("Twelve o'clock, noon.", "12:00")
    # ...nor when the time is said twice.
    eq("Six forty, five a.m. Six forty, five a.m.", "06:45")
    eq("Six forty, five. Yes, six forty, five.", "06:45")
    eq("Six forty, five a.m. Six forty-five.", "06:45")
    for spoken in ("", "no", "um", "cancel", "Six thirty.", "ten more minutes", "hello"):
        assert timeparse.unsettled(spoken) is False, spoken
    # A length of time is not a time, however often it is said.
    eq("five minutes, five minutes", None)
    eq("ten minutes, ten minutes", None)


def test_no_reply_takes_long_or_raises():
    """A take-back must not double the work of one reply: a page request can be
    as long as it likes."""
    import random
    import time as _time
    t0 = _time.monotonic()
    for unit, end in (("1 no ", "1 min"), ("six, no, ", "five minutes"), ("six no ", "6:99"),
                      ("not six, ", "seven"), ("from six to ", "seven"), ("a.m. ", "six"),
                      ("six thirty ", ""), ("| ", "|")):
        timeparse.parse(unit * 500 + end)
    took = _time.monotonic() - t0
    check(f"parse: long replies are quick ({took:.2f} s)", took < 5)
    rng = random.Random(1302)
    vocab = ("six seven thirty forty five ten twelve oh zero quarter half past to a.m. p.m. no not "
             "sorry make it that from o'clock hundred noon midnight 6:30 6.30 630 06 99 , . ? | "
             "morning evening minutes cancel the um instead of rather than").split()
    for _ in range(20_000):
        spoken = " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 9)))
        got, again = timeparse.parse(spoken), timeparse.unsettled(spoken)
        assert got is None or (re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", got) and not again), spoken


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
