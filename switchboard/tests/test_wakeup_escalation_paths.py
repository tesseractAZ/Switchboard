"""Every way a wake-up can fail must reach a person, not just a file.

    python3 -m pytest switchboard/tests/test_wakeup_escalation_paths.py

★ THE INVARIANT: if the alarm did not go off, somebody is told.

Four distinct paths end a wake-up in failure, and until v0.100.0 exactly ONE of
them escalated. The other three wrote a row to the delivery ledger and stopped —
a file nobody reads at six in the morning, which is the hour that matters:

    originate-refused   the PBX refused the call; the phone never rang
    re-ring-skipped     the handset was not available for the second attempt
    re-ring-failed      the handset WAS available and the second ring still
                        did not go out
    no-answer /         rang twice, or was picked up in silence
    answered-silent     — the one path that did escalate

The give-away was in the source. The message arm for "the second attempt was not
made" was UNREACHABLE: `retried` is set True only in the branch that also sets
`rang_again` True, so the ternary choosing between them could never take that
arm. Wording had been written, reviewed, and fixed once (v0.84.0) for a case that
never got as far as being said out loud — and the test covering it reached that
arm by writing the impossible pair into the fixture by hand.
"""
import itertools
import json
import os
import re
import stat
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHED_SRC = ROOT / "rootfs" / "usr" / "share" / "switchboard" / "wakeup" / "scheduler.py"

T0 = 1_000_000.0


def _load(tmp_path, tag=""):
    """Load the scheduler with a temp ledger and recording stand-ins.

    load_module() on a name that is already loaded re-runs the source INSIDE the
    module object it finds, so two loads under one name are one module, and the
    second silently replaces the first's state. A test that needs two schedulers
    side by side passes a distinct `tag`."""
    delivery = SourceFileLoader(f"delivery_esc{tag}", str(
        ROOT / "rootfs" / "usr" / "share" / "switchboard" / "webui"
        / "delivery.py")).load_module()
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

    saved = {k: sys.modules.get(k) for k in ("store", "ami", "ha_client", "delivery")}
    for k in ("store", "ami", "ha_client"):
        sys.modules[k] = _Pre
    sys.modules["delivery"] = delivery
    try:
        sched = SourceFileLoader(f"sched_esc{tag}", str(SCHED_SRC)).load_module()
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    pushes, cards = [], []

    class _HA:
        @staticmethod
        def push(msg, **k):
            pushes.append((msg, k))
            return True

        @staticmethod
        def notify(msg, **k):
            cards.append((msg, k))
            return True

    sched._delivery = delivery
    sched.ha_client = _HA
    sched.log = lambda m: None
    sched._ringing.clear()
    return sched, delivery, pushes, cards


def _rows(delivery):
    p = Path(delivery.OUTCOME_PATH)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def _ring(sched, retried=False):
    sched._ringing["19"] = {"target_epoch": T0, "hhmm": "06:15",
                            "started": T0, "since": T0, "retried": retried}


# --------------------------------------------------------------------------- #
# 1. The three paths that were silent.
# --------------------------------------------------------------------------- #
def test_a_skipped_re_ring_escalates(tmp_path):
    """The handset was not available for the second attempt. The alarm did not
    go off. Recording that and saying nothing is the defect."""
    sched, delivery, pushes, _ = _load(tmp_path)

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Unavailable"}]
        @staticmethod
        def originate_wakeup(ext, ring):
            raise AssertionError("must not re-ring an unavailable handset")

    sched.ami = _AMI
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)

    assert len(pushes) == 1, f"a skipped re-ring raised {len(pushes)} pushes"
    msg = pushes[0][0]
    assert "second attempt was not made" in msg
    assert "handset was not available" in msg
    assert "rung twice" not in msg, "it must not claim a ring that never happened"
    outcomes = [(r["outcome"], r.get("reason")) for r in _rows(delivery)]
    assert ("undelivered", "re-ring-skipped") in outcomes, outcomes


def test_a_re_ring_the_pbx_refuses_escalates(tmp_path):
    """★ The handset WAS available and the second ring still did not go out.
    This path recorded nothing at all — not even a row — and returned."""
    sched, delivery, pushes, _ = _load(tmp_path)

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Not in use"}]
        @staticmethod
        def originate_wakeup(ext, ring): return False

    sched.ami = _AMI
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)

    assert len(pushes) == 1, f"a refused re-ring raised {len(pushes)} pushes"
    assert "refused" in pushes[0][0], pushes[0][0]
    outcomes = [(r["outcome"], r.get("reason")) for r in _rows(delivery)]
    assert ("undelivered", "re-ring-failed") in outcomes, outcomes
    assert any(r["outcome"] == "re-ring-failed" for r in _rows(delivery)), (
        "the attempt itself must leave a row, not only the verdict")


def test_a_re_ring_that_raises_escalates_and_says_which(tmp_path):
    """AMI unreachable on the second attempt is a different cause from AMI
    refusing it, and the person woken at 6am deserves the right one."""
    sched, delivery, pushes, _ = _load(tmp_path)

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Not in use"}]
        @staticmethod
        def originate_wakeup(ext, ring):
            raise OSError("AMI unreachable")

    sched.ami = _AMI
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)
    assert len(pushes) == 1
    assert "could not be reached" in pushes[0][0], pushes[0][0]
    assert "refused it" not in pushes[0][0], "the two causes must not be conflated"


def test_an_originate_the_pbx_refuses_escalates(tmp_path):
    """★ The quietest of the four: the phone never rang at all.

    Safe to push here ONLY because v0.99.0 made the store entry be consumed on
    refusal. Before that this path re-fired every twenty seconds, and a push on
    each would have been a notification storm rather than an alarm — so this
    test also pins the consumption it depends on.
    """
    sched, delivery, pushes, _ = _load(tmp_path)
    cancelled = []

    class _Store:
        @staticmethod
        def due(now):
            return ([("19", {"hhmm": "06:15", "target_epoch": T0})], [])

        @staticmethod
        def cancel_if(ext, epoch):
            cancelled.append(ext)
            return True

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Not in use"}]
        @staticmethod
        def originate_wakeup(ext, ring): return False

    sched.store, sched.ami = _Store, _AMI
    sched.tick()

    assert len(pushes) == 1, f"a refused originate raised {len(pushes)} pushes"
    assert "never rang" in pushes[0][0], pushes[0][0]
    assert cancelled == ["19"], "without the consumption this would push every tick"
    outcomes = [(r["outcome"], r.get("reason")) for r in _rows(delivery)]
    assert ("undelivered", "originate-refused") in outcomes, outcomes


# --------------------------------------------------------------------------- #
# 2. ...without escalating things that are NOT failures.
# --------------------------------------------------------------------------- #
def test_a_delivered_wakeup_escalates_nothing(tmp_path):
    """The obvious control. A guard that fires on everything is not a guard."""
    sched, delivery, pushes, cards = _load(tmp_path)
    delivery.record("19", "wakeup", "spoken")

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Not in use"}]
        @staticmethod
        def originate_wakeup(ext, ring):
            raise AssertionError("a delivered wake-up must not be rung again")

    sched.ami = _AMI
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)
    assert pushes == [] and cards == []
    assert not any(r["outcome"] == "undelivered" for r in _rows(delivery))


def test_an_ami_outage_at_dispatch_does_not_escalate(tmp_path):
    """AMI being unreachable when the wake-up is due does not mean it failed —
    the entry stays due and the next tick tries again. Escalating here would
    cry wolf during a blip and then ring the phone anyway."""
    sched, delivery, pushes, _ = _load(tmp_path)
    cancelled = []

    class _Store:
        @staticmethod
        def due(now):
            return ([("19", {"hhmm": "06:15", "target_epoch": T0})], [])
        @staticmethod
        def cancel_if(ext, epoch):
            cancelled.append(ext)
            return True

    class _AMI:
        @staticmethod
        def get_endpoints(): return [{"name": "19", "state": "Not in use"}]
        @staticmethod
        def originate_wakeup(ext, ring):
            raise OSError("AMI unreachable")

    sched.store, sched.ami = _Store, _AMI
    sched.tick()
    assert pushes == [], "an AMI blip woke somebody up"
    assert cancelled == [], "and it dropped the wake-up instead of retrying"


def test_a_ring_still_in_flight_is_left_alone(tmp_path):
    """Before RETRY_AFTER there is nothing to judge."""
    sched, delivery, pushes, _ = _load(tmp_path)
    sched.ami = type("A", (), {
        "get_endpoints": staticmethod(lambda: []),
        "originate_wakeup": staticmethod(lambda e, r: True)})
    _ring(sched)
    sched._reconcile_rings(T0 + 1)
    assert pushes == [] and _rows(delivery) == []


# --------------------------------------------------------------------------- #
# 3. The structural guard: no path may record `undelivered` and stay quiet.
# --------------------------------------------------------------------------- #
def test_every_undelivered_record_goes_through_the_escalation():
    """★ THE CLASS, not the four instances.

    The defect was a caller writing an `undelivered` row and returning. There is
    now exactly one place that writes that outcome, and it hands the alert to
    _alert() — at once, or, inside a tick, when the tick has placed its calls —
    so a future path cannot record a missed alarm silently without deleting this
    test first.
    """
    src = SCHED_SRC.read_text()
    code = re.sub(r'"""(?:.|\n)*?"""', "",
                  "\n".join(l.split("#", 1)[0] for l in src.split("\n")))
    writes = re.findall(r'_record\(\s*ext\s*,\s*"undelivered"', code)
    assert len(writes) == 1, (
        f"{len(writes)} places write an `undelivered` record; it must be written "
        f"only by _escalate(), which hands the alert to _alert()")
    # Each function's own body only: _alert is defined right after _escalate,
    # and _card (the card, kept and retried if Home Assistant refuses it) right
    # after that, and neither must be what satisfies the one before.
    escalate = code[code.index("def _escalate"):code.index("def _alert")]
    assert '_record(ext, "undelivered"' in escalate
    assert "_alert(ext, msg)" in escalate and "_held_alerts.append(" in escalate
    alert = code[code.index("def _alert"):code.index("def _card")]
    assert "ha_client.push(" in alert and "_card(" in alert
    # ...and what a tick holds, it sends.
    tick = code[code.index("def tick"):code.index("def _place_calls")]
    assert "_alert(ext, msg) for ext, msg in held" in tick


def test_the_escalation_falls_back_to_a_card_when_the_push_fails(tmp_path):
    """A failed push must not lose the signal — that was the v0.70.0 design and
    it has to survive the refactor that gave three more callers access to it."""
    sched, delivery, pushes, cards = _load(tmp_path)

    class _HA:
        @staticmethod
        def push(msg, **k):
            raise OSError("no route to HA")
        @staticmethod
        def notify(msg, **k):
            cards.append((msg, k))
            return True

    sched.ha_client = _HA
    sched.ami = type("A", (), {
        "get_endpoints": staticmethod(lambda: [{"name": "19", "state": "Unavailable"}]),
        "originate_wakeup": staticmethod(lambda e, r: True)})
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)
    assert pushes == [] and len(cards) == 1, (cards, pushes)
    assert cards[0][1].get("notification_id", "").endswith("_19")


def test_the_push_is_critical_so_it_beats_do_not_disturb(tmp_path):
    """Every caller, not just the original one. An alarm clock that failed is
    exactly the case Do Not Disturb should not swallow."""
    sched, delivery, pushes, _ = _load(tmp_path)
    sched.ami = type("A", (), {
        "get_endpoints": staticmethod(lambda: [{"name": "19", "state": "Unavailable"}]),
        "originate_wakeup": staticmethod(lambda e, r: True)})
    _ring(sched)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)
    assert pushes[0][1].get("critical") is True, pushes[0][1]


# --------------------------------------------------------------------------- #
# A ledger replaced by a link (2026-09-14).
# --------------------------------------------------------------------------- #
def test_a_ledger_replaced_by_a_link_is_not_written_through_and_not_judged(tmp_path):
    """★ The scheduler runs as root, and delivery-outcomes.jsonl sits in a
    directory `asterisk` can write. record() appended to it, trimmed it and added
    group-write to it by name, so a link planted in its place took all three to
    whatever the link pointed at.

    Refusing the write is only half of it. The AGI's `answered` and `spoken`
    records are refused by the same link, so the reconciler can no longer learn
    that anybody picked up — and is_writable() followed the link too and called
    the ledger writable. A ring somebody answered would have been escalated with
    a critical push. It must be judged as the unwritable ledger it is."""
    sched, delivery, pushes, cards = _load(tmp_path)
    # Positive control, through the scheduler's own writer: a real ledger is
    # appended to, made group-writable, and called writable.
    sched._record("19", "ring-queued", hhmm="06:15", attempt=1)
    assert [r["outcome"] for r in _rows(delivery)] == ["ring-queued"]
    assert os.stat(delivery.OUTCOME_PATH).st_mode & stat.S_IWGRP
    assert delivery.is_writable()

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "options.json"
    secret.write_text('{"secret": "x"}\n' * 20)
    os.chmod(secret, 0o600)
    before = secret.read_bytes()
    link = tmp_path / "linked.jsonl"
    link.symlink_to(secret)
    delivery.OUTCOME_PATH = str(link)
    delivery.MAX_BYTES = 64                   # a trim through the link WOULD bite

    sched._record("19", "ring-queued", hhmm="06:15", attempt=1)
    assert not delivery.is_writable(), "a link was called a writable ledger"

    _ring(sched, retried=True)
    sched._reconcile_rings(T0 + sched.RETRY_AFTER + 1)

    assert pushes == [] and cards == [], f"an unjudgeable ring escalated: {pushes} {cards}"
    assert "19" not in sched._ringing, "the unjudgeable ring was left to be judged again"
    assert secret.read_bytes() == before, "an append or a trim went through the link"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600, "group-write went through the link"


# --------------------------------------------------------------------------- #
# The verdict window must cover the ring (log review 2026-10-14).
# --------------------------------------------------------------------------- #
# Nothing enforced wakeup_retry_seconds > wakeup_ring_seconds: the schema ranges
# are independent, the manual states the rule, and the scheduler read the raw
# value. A ring raised past the retry had the verdict fall due mid-ring, where the
# room reads 'Ringing' — no hold, no re-ring — and a critical push said the
# handset was not available.
_RUN = ROOT / "rootfs" / "etc" / "s6-overlay" / "s6-rc.d" / "wakeup-scheduler" / "run"
_LOADS = itertools.count(1)


def _load_with(tmp_path, monkeypatch, ring=None, retry=None):
    """_load() with the two options as the run script would export them. None
    leaves the variable unset. Every call is its own module, read with its own
    environment, so an earlier scheduler keeps the timings it was loaded with."""
    monkeypatch.delenv("WAKEUP_POLL_SECONDS", raising=False)
    for name, value in (("WAKEUP_RING_SECONDS", ring), ("WAKEUP_RETRY_SECONDS", retry)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    tmp_path.mkdir(parents=True, exist_ok=True)
    sched, delivery, pushes, cards = _load(tmp_path, tag=f"_w{next(_LOADS)}")
    sched.LOGGED = []
    sched.log = sched.LOGGED.append
    sched.store = type("S", (), {"PATH": str(tmp_path / "wakeups.json")})
    return sched, delivery, pushes, cards


def test_a_retry_inside_the_ring_is_raised_to_the_ring_plus_a_poll(tmp_path, monkeypatch):
    sched, *_ = _load_with(tmp_path, monkeypatch, ring=120, retry=90)
    assert sched.POLL == 20, sched.POLL
    assert sched.RETRY_CONFIGURED == 90
    assert sched.RETRY_AFTER == 140, sched.RETRY_AFTER


def test_the_boundary_and_the_defaults_are_left_alone(tmp_path, monkeypatch):
    """The clamp may only ever LENGTHEN the window, and only when it is too
    short. The shipped defaults (ring 60, retry 90) and the live install's
    (ring 90, retry 120) are untouched; ring + one poll exactly is enough."""
    for ring, retry, want in ((60, 90, 90), (90, 120, 120), (90, 110, 110),
                              (90, 109, 110), (600, 600, 620), (10, 30, 30)):
        sched, *_ = _load_with(tmp_path / f"r{ring}-{retry}", monkeypatch,
                               ring=ring, retry=retry)
        assert sched.RETRY_AFTER == want, (ring, retry, sched.RETRY_AFTER)


def test_an_unset_or_empty_retry_follows_the_ring(tmp_path, monkeypatch):
    """The scheduler's own fallback, ring + 30 s, which the run script's fixed
    `:-90` used to make unreachable. Empty is read as unset, not as a crash."""
    for i, retry in enumerate((None, "", "  ")):
        sched, *_ = _load_with(tmp_path / f"e{i}", monkeypatch, ring=150, retry=retry)
        assert sched.RETRY_CONFIGURED == 180 and sched.RETRY_AFTER == 180, (
            retry, sched.RETRY_CONFIGURED, sched.RETRY_AFTER)


def test_a_phone_still_ringing_is_not_judged_unanswered(tmp_path, monkeypatch):
    """★ The failure itself, end to end through _reconcile_rings().

    Ring 120 s, retry left at 90: the first tick past 90 s used to find the room
    'Ringing', skip the re-ring and push a critical alert about a phone ringing
    in the room. With the clamp the ring is left alone until it has had its full
    120 s and a poll, and is then judged — and rung again — as usual."""
    sched, delivery, pushes, cards = _load_with(tmp_path / "clamped", monkeypatch,
                                                ring=120, retry=90)
    rang = []
    state = ["Ringing"]
    sched.ami = type("A", (), {
        "get_endpoints": staticmethod(lambda: [{"name": "19", "state": state[0]}]),
        "originate_wakeup": staticmethod(lambda e, r: rang.append((e, r)) or True)})
    _ring(sched)
    sched._reconcile_rings(T0 + 100)
    assert pushes == [] and cards == [], f"a ringing phone was escalated: {pushes}"
    assert _rows(delivery) == [] and "19" in sched._ringing
    sched._reconcile_rings(T0 + 139)
    assert "19" in sched._ringing and rang == []

    state[0] = "Not in use"                 # the ring timed out unanswered
    sched._reconcile_rings(T0 + 140)
    assert rang == [("19", 120)], rang
    assert pushes == []

    # The self-check: the unclamped window, on the same fixture, IS the defect.
    sched2, _d2, pushes2, _c2 = _load_with(tmp_path / "raw", monkeypatch,
                                           ring=120, retry=90)
    sched2.RETRY_AFTER = sched2.RETRY_CONFIGURED
    sched2.ami = type("A", (), {
        "get_endpoints": staticmethod(lambda: [{"name": "19", "state": "Ringing"}]),
        "originate_wakeup": staticmethod(lambda e, r: True)})
    _ring(sched2)
    sched2._reconcile_rings(T0 + 100)
    assert len(pushes2) == 1, "the fixture cannot see the false push it exists to stop"
    assert sched2 is not sched and sched.RETRY_AFTER == 140, (
        "the second load replaced the clamped scheduler in place")


def test_the_startup_line_names_the_ring_and_the_retry(tmp_path, monkeypatch):
    """Driven through main() itself, with the loop already stopped."""
    sched, *_ = _load_with(tmp_path, monkeypatch, ring=90, retry=120)
    monkeypatch.setattr(sched, "signal", type("Sig", (), {
        "SIGTERM": 15, "SIGINT": 2, "signal": staticmethod(lambda *a: None)}))
    sched._stop = True
    sched.main()
    started = [m for m in sched.LOGGED if m.startswith("scheduler started")]
    assert len(started) == 1, sched.LOGGED
    assert "ring 90s" in started[0] and "retry 120s" in started[0], started[0]
    assert not [m for m in sched.LOGGED if "wake-up retry" in m], sched.LOGGED


def test_a_clamped_retry_is_said_out_loud(tmp_path, monkeypatch):
    sched, *_ = _load_with(tmp_path, monkeypatch, ring=120, retry=90)
    sched._log_wakeup_bounds()
    assert any("ring 120s, retry 140s" in m for m in sched.LOGGED), sched.LOGGED
    warn = [m for m in sched.LOGGED if m.startswith("WARNING: wake-up retry")]
    assert len(warn) == 1, sched.LOGGED
    assert "90s" in warn[0] and "140s" in warn[0] and "wakeup_retry_seconds" in warn[0]


def test_the_clamp_advice_is_one_the_options_form_accepts(tmp_path, monkeypatch):
    """With a ring within one poll of the retry option's maximum (600 s), no
    allowed retry clears the clamp; the WARNING must not ask for one."""
    sched, *_ = _load_with(tmp_path / "long", monkeypatch, ring=590, retry=600)
    sched._log_wakeup_bounds()
    warn = [m for m in sched.LOGGED if m.startswith("WARNING: wake-up retry")]
    assert len(warn) == 1 and "Set wakeup_retry_seconds" not in warn[0], warn
    assert "cannot go above 600s" in warn[0] and "580s or less" in warn[0], warn
    sched, *_ = _load_with(tmp_path / "short", monkeypatch, ring=120, retry=90)
    sched._log_wakeup_bounds()
    warn = [m for m in sched.LOGGED if m.startswith("WARNING: wake-up retry")]
    assert "Set wakeup_retry_seconds to at least wakeup_ring_seconds + 20." in warn[-1], warn


def test_the_run_script_leaves_an_empty_retry_unset(tmp_path):
    """Runs the run script's own lines under bash with the option reader stubbed.
    An empty read must leave the variable UNSET — not empty, and not a number
    chosen here — even when the environment already carries one."""
    run = _RUN.read_text()
    start = run.index('WRT="$(switchboard-opt wakeup_retry_seconds)"')
    end = run.index("\n", run.index("unset WAKEUP_RETRY_SECONDS")) + 1
    block = run[start:end]
    assert "${WRT:-" not in block and "${WRT-" not in block, "a fixed fallback is back"
    for value, want in (("", "UNSET"), ("120", "120"), ("45", "45")):
        script = (f"switchboard-opt() {{ printf '%s' '{value}'; }}\n" + block
                  + 'printf "%s" "${WAKEUP_RETRY_SECONDS-UNSET}"\n')
        got = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                             env=dict(os.environ, WAKEUP_RETRY_SECONDS="77")).stdout
        assert got == want, (value, got)
