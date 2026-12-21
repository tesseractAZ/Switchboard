"""A due wake-up rings before anything is posted to Home Assistant (v0.130.8).

    python3 -m pytest switchboard/tests/test_wakeup_tick_order.py

Through v0.130.7 a tick posted the kept cards, the missed-wake-up notifications
and another room's undelivered-wake-up push before it rang what was due. A Home
Assistant that takes a request and never answers can hold each post for its whole
time limit, so the alarm clock ran late by up to one limit per post, and the ring
was timed from the tick's start: the wait came off the time before its verdict.

Everything here runs on one virtual clock that the phone system and Home
Assistant ADVANCE, as the real ones do while the scheduler waits on them. The
store and the ledger are the real modules.
"""
import datetime
import json
import sys
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

SHARE = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard"
T0 = 1_797_000_000.0        # a whole second; the first tick
HA_LIMIT = 5.0              # what one post to a hung Home Assistant costs


def check(name: str, cond: bool) -> None:
    assert cond, name


class _House:
    """The scheduler, its store and its ledger, with a phone system and a Home
    Assistant that take time. `events` is what reached either, in order:
    (seconds after T0, "ring" / "push" / "card", room or notification id)."""

    def __init__(self, tmp_path, rooms=("71", "72")):
        self.now = T0
        self.events = []
        self.logs = []
        self.ha = True              # what a post returns; None or False: not accepted
        self.ha_cost = 0.0
        self.ami_cost = 0.0         # how long an Originate takes to be answered
        self.refuse = set()         # rooms whose Originate the phone system refuses
        self.while_placing = {}     # room -> what happens while its Originate waits
        self.states = {r: "Not in use" for r in rooms}
        self.ring_ends = {}         # room -> when its phone stops ringing
        house = self

        class _DT(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.fromtimestamp(house.now, tz)
        clocked = types.SimpleNamespace(datetime=_DT, timezone=datetime.timezone,
                                        timedelta=datetime.timedelta)
        self.delivery = SourceFileLoader(
            "delivery_order", str(SHARE / "webui" / "delivery.py")).load_module()
        self.delivery.OUTCOME_PATH = str(tmp_path / "delivery-outcomes.jsonl")
        self.delivery.datetime = clocked
        self.store = SourceFileLoader(
            "store_order", str(SHARE / "wakeup" / "store.py")).load_module()
        self.store.PATH = str(tmp_path / "wakeups.json")
        self.store.datetime = clocked

        class _AMI:
            @staticmethod
            def get_endpoints():
                return [{"name": r, "state": house.state_of(r)} for r in sorted(house.states)]

            @staticmethod
            def originate_wakeup(ext, ring):
                house.mark("ring", ext)
                if ext in house.refuse:
                    return False
                house.while_placing.get(ext, lambda: None)()
                house.now += house.ami_cost
                house.ring_ends[ext] = house.now + ring
                return True

        class _HA:
            @staticmethod
            def push(msg, **k):
                return house.posted("push", msg)

            @staticmethod
            def notify(msg, title="", notification_id=""):
                return house.posted("card", notification_id)

        names = ("store", "ami", "ha_client", "delivery", "notify_retry")
        saved, saved_path = {k: sys.modules.get(k) for k in names}, list(sys.path)
        sys.modules.update(store=self.store, ami=_AMI, ha_client=_HA, delivery=self.delivery)
        sys.modules["notify_retry"] = SourceFileLoader(
            "notify_retry_order", str(SHARE / "webui" / "notify_retry.py")).load_module()
        try:
            self.sched = SourceFileLoader(
                "sched_order", str(SHARE / "wakeup" / "scheduler.py")).load_module()
        finally:
            sys.path[:] = saved_path
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.sched.time = types.SimpleNamespace(time=lambda: self.now)
        self.sched.log = self.logs.append
        self.sched._STARTED = T0 - 86400
        self.sched.notify_retry.clear()
        assert self.sched._ringing == {} and self.sched._pending_missed == {}

    def mark(self, kind, what):
        self.events.append((round(self.now - T0, 3), kind, what))

    def posted(self, kind, what):
        self.mark(kind, what)
        self.now += self.ha_cost
        return self.ha

    def hang(self):
        """Home Assistant takes every request and answers none."""
        self.ha, self.ha_cost = None, HA_LIMIT

    def state_of(self, room):
        return "Ringing" if self.now < self.ring_ends.get(room, 0) else self.states[room]

    def due(self, room, at=T0):
        data = self.store._read()
        data[room] = {"hhmm": "05:40", "target_epoch": int(at)}
        self.store._write(data)

    def miss(self, *rooms):
        for r in rooms:
            self.sched._pending_missed[r] = {"since": self.now, "message": f"missed {r}"}

    def tick_at(self, after):
        self.now = max(self.now, T0 + after)
        self.sched.tick()

    def kinds(self):
        return [k for _, k, _ in self.events]

    def outcomes(self, room):
        p = Path(self.delivery.OUTCOME_PATH)
        rows = [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []
        return [r["outcome"] for r in rows if r["ext"] == room]


def test_a_due_wake_up_rings_before_any_card_is_posted(tmp_path):
    h = _House(tmp_path)
    h.hang()
    h.miss("73", "74", "75")
    h.sched._card("kept from an earlier tick", "t", "switchboard_kept")
    h.events.clear()
    start = h.now = T0
    h.ami_cost = 3.0
    h.due("71")
    h.sched.tick()
    check(f"the ring is first, at the tick's own start ({h.events})",
          h.events[0] == (0.0, "ring", "71"))
    check("the cards were still tried", "card" in h.kinds())
    check("the ring is timed from when it was placed",
          h.sched._ringing["71"]["started"] == start + 3.0)


def test_a_hung_home_assistant_costs_a_tick_one_post_per_queue(tmp_path):
    h = _House(tmp_path)
    h.hang()
    h.miss("73", "74", "75")
    h.sched.tick()
    check(f"one missed-wake-up post, not three ({h.events})", h.kinds() == ["card"])
    check("all three are kept", set(h.sched._pending_missed) == {"73", "74", "75"})
    check("only the one that was sent is 'not confirmed'",
          [r for r, i in h.sched._pending_missed.items() if i.get("unanswered")] == ["73"])
    h.ha, h.ha_cost = True, 0.0
    h.sched.tick()
    check("all three go out once it answers", h.sched._pending_missed == {})


def test_the_missed_wake_ups_take_turns_so_each_is_posted_before_it_is_given_up_on(tmp_path):
    """Several rooms missed together (a power cut) share one hour. Always
    starting with the same one, a Home Assistant that answers nothing for that
    hour was sent the first alone, and the others were given up on, as 'still
    not accepted', without ever having been sent."""
    h = _House(tmp_path)
    h.hang()
    h.miss("73", "74", "75")
    for t in (0, 20, 40, 60):
        h.tick_at(t)
    check(f"one post a pass, in turn ({h.events})",
          [w for _, _, w in h.events] == ["switchboard_missed_wakeup_" + r
                                          for r in ("73", "74", "75", "73")])
    h.tick_at(h.sched.NOTIFY_RETRY_FOR + 20)
    check("all are given up on, as sent and not confirmed", h.sched._pending_missed == {}
          and sum("still not confirmed" in l and "giving up" in l for l in h.logs) == 3)


def test_a_refusal_and_a_raise_both_make_the_rest_wait(tmp_path):
    h = _House(tmp_path)
    h.miss("73", "74")
    h.ha = False
    h.sched._flush_missed_notifications(h.now)
    check("a refusal: one post", h.kinds() == ["card"])
    h.events.clear()

    def boom(*a, **k):
        h.mark("card", "raised")
        raise OSError("socket gone")
    h.sched.ha_client = types.SimpleNamespace(notify=boom)
    h.sched._flush_missed_notifications(h.now)
    check("a raise: one post", h.kinds() == ["card"] and len(h.sched._pending_missed) == 2)


def test_the_ones_behind_a_refusal_still_reach_the_end_of_their_hour(tmp_path):
    h = _House(tmp_path)
    h.ha = False
    h.sched._pending_missed.update({
        "73": {"since": h.now, "message": "m"},
        "74": {"since": h.now - h.sched.NOTIFY_RETRY_FOR - 1, "message": "m"}})
    h.sched._flush_missed_notifications(h.now)
    check("the expired one is given up on, though the one before it was refused",
          set(h.sched._pending_missed) == {"73"})
    check("and the log says so", any("ext 74" in l and "giving up" in l for l in h.logs))


def test_another_rooms_failed_alarm_does_not_hold_up_a_due_one(tmp_path):
    """71 rang twice unheard and is escalated on the tick 72 falls due: the push
    waits for 72's ring. It used to go out first, and so did its card."""
    h = _House(tmp_path)
    h.due("71")
    for t in range(0, 200, 20):
        h.tick_at(t)
        if h.sched._ringing.get("71", {}).get("retried") and t >= 180:
            break
    check("71 is on its second ring", h.sched._ringing["71"]["retried"])
    h.hang()
    h.events.clear()
    push, on_file = h.sched.ha_client.push, []

    def pushed(msg, **k):
        on_file.append(h.outcomes("71"))
        return push(msg, **k)
    h.sched.ha_client = types.SimpleNamespace(push=pushed, notify=h.sched.ha_client.notify)
    h.due("72", T0 + 200)
    h.tick_at(200)
    check(f"72's ring comes first, on time ({h.events})", h.events[0] == (200.0, "ring", "72"))
    check(f"then 71's push, then its card, once ({h.events})", h.kinds()[1:] == ["push", "card"])
    check(f"71's record did not wait: it is on file at the push ({on_file})",
          len(on_file) == 1 and "undelivered" in on_file[0])


def test_a_refused_room_does_not_hold_up_the_next_one_due(tmp_path):
    h = _House(tmp_path)
    h.hang()
    h.refuse = {"71"}
    h.due("71")
    h.due("72")
    h.sched.tick()
    check(f"both calls are placed before the push ({h.events})",
          h.events[:3] == [(0.0, "ring", "71"), (0.0, "ring", "72"), (0.0, "push",
                           "The 05:40 wake-up call for extension 71 was not delivered. "
                           "The phone system refused to place the call, so the phone "
                           "never rang.")])


def test_an_alert_card_not_accepted_is_not_posted_again_in_the_same_pass(tmp_path):
    """Refused or not answered, an alert's card is kept. The kept cards were then
    posted at the end of the same pass, that card included: one more time limit
    before the next pass could ring. They wait for the next pass, which starts
    on time and posts it again."""
    for name, ha in (("not answered", None), ("refused", False)):
        d = tmp_path / name.replace(" ", "")
        d.mkdir()
        h = _House(d)
        h.hang()
        h.ha = ha
        h.refuse = {"71"}
        h.due("71")
        h.sched.tick()
        check(f"{name}: one push, one card ({h.events})", h.kinds() == ["ring", "push", "card"])
        h.ha, h.ha_cost = True, 0.0
        h.tick_at(20)
        check(f"{name}: the next pass posts it ({h.events})", h.kinds()[3:] == ["card"])
    # Accepted alerts hold nothing back.
    h = _House(tmp_path)
    h.ha = False
    h.sched._card("kept from an earlier tick", "t", "switchboard_kept")
    h.ha, h.refuse = True, {"71"}
    h.events.clear()
    h.due("71")
    h.sched.tick()
    check(f"accepted: the kept card goes out in the same pass ({h.events})",
          h.kinds() == ["ring", "push", "card"] and h.events[-1][2] == "switchboard_kept")


def test_a_room_rung_again_on_this_pass_is_not_rung_for_its_next_wake_up_too(tmp_path):
    """07:40's second ring and 07:42's first fall on one pass. The phone system
    has accepted the second ring and the phone does not read as ringing yet, so
    a second call went out to a phone already being rung."""
    h = _House(tmp_path)
    h.due("71")
    h.sched.tick()
    h.ring_ends = type("Slow", (dict,), {"get": lambda self, k, d=0: 0})()   # never "Ringing"
    h.due("71", T0 + 100)
    h.tick_at(100)
    check(f"one ring on that pass ({h.events})",
          [e for e in h.events if e[0] >= 100] == [(100.0, "ring", "71")])
    check("the second wake-up is deferred, and still due",
          h.outcomes("71")[-1] == "deferred" and "71" in h.store._read())
    check(f"the log says why ({h.logs})",
          any("deferred" in l and "rung again on this pass" in l for l in h.logs))
    h.tick_at(120)
    check("and rings on the next pass that finds the phone idle",
          [e for e in h.events if e[0] >= 120][0] == (120.0, "ring", "71"))


def test_a_held_alert_goes_out_once_and_only_from_its_own_tick(tmp_path):
    h = _House(tmp_path)
    h.refuse = {"71"}
    h.due("71")
    h.sched.tick()
    h.sched.tick()
    check(f"one push ({h.events})", h.kinds().count("push") == 1)
    check("nothing is held between ticks", h.sched._held_alerts is None)
    h.sched._escalate("71", "05:40", "d", reason="no-answer", attempt=2)
    check("outside a tick it is sent at once", h.kinds().count("push") == 2)


def test_the_alerts_go_out_even_when_placing_the_calls_raised(tmp_path):
    h = _House(tmp_path)
    h.refuse = {"71"}
    h.due("71")
    h.miss("73")

    def broken(ext, epoch):
        raise SystemError("store lost")
    real_log = h.sched.log

    def log(msg):
        real_log(msg)
        if "could not clear" in msg:
            raise ValueError("stop the pass here")
    h.store.cancel_if, h.sched.log = broken, log
    try:
        h.sched.tick()
        raised = False
    except ValueError:
        raised = True
    check("the pass raised", raised)
    check(f"71's push and 73's card still went out ({h.events})",
          h.kinds() == ["ring", "push", "card"])
    check("and nothing is left held", h.sched._held_alerts is None)


def test_the_verdict_waits_the_whole_time_after_a_slow_placement(tmp_path):
    """Two rooms due on one tick, and the phone system takes 30 s over each (long,
    to stand for many rooms). The second is placed 60 s after the tick began:
    timed from the tick, it would be judged with its phone still ringing, which
    reads as a handset that is not available: no second ring, and a critical
    push."""
    h = _House(tmp_path)
    h.ami_cost = 30.0
    h.due("71")
    h.due("72")
    h.sched.tick()
    placed = {r: h.sched._ringing[r]["started"] - T0 for r in ("71", "72")}
    check(f"each ring has its own time ({placed})", placed == {"71": 30.0, "72": 60.0})
    h.ami_cost = 0.0
    for t in range(80, 201, 20):          # before 71's second ring is judged
        h.tick_at(t)
        check(f"no push ({t} s)", "push" not in h.kinds())
    again = [t for t, k, r in h.events if k == "ring" and r == "72"][1]
    check(f"72 is rung again once its own time is up ({again})",
          again >= 60 + h.sched.RETRY_AFTER)
    check("neither re-ring was skipped",
          "re-ring-skipped" not in h.outcomes("71") + h.outcomes("72"))


def test_a_second_ring_is_timed_from_when_it_was_placed(tmp_path):
    h = _House(tmp_path)
    h.due("71")
    h.sched.tick()
    h.ami_cost = 3.0
    h.tick_at(100)
    r = h.sched._ringing["71"]
    check(f"started: once accepted ({r['started'] - T0})", r["started"] == T0 + 103)
    check("since: the tick that placed it", r["since"] == T0 + 100)


def test_an_answer_while_the_phone_system_is_still_replying_counts(tmp_path):
    """The phone can be picked up before the Originate is answered. Its rows are
    then older than `started`, and read from there the wake-up was heard by
    nobody: a second ring and a critical push to somebody already up."""
    for ring in ("first", "second"):
        d = tmp_path / ring
        d.mkdir()
        h = _House(d)
        h.due("71")
        if ring == "second":
            h.sched.tick()

        def heard():
            h.now += 1.0
            h.delivery.record("71", "wakeup", "answered")
            h.delivery.record("71", "wakeup", "spoken")
        h.ami_cost, h.while_placing = 3.0, {"71": heard}
        h.tick_at(100 if ring == "second" else 0)
        h.ami_cost, h.while_placing = 0.0, {}
        rings = h.kinds().count("ring")
        for t in range(120, 400, 20):
            h.tick_at(t)
        check(f"{ring} ring: not rung again ({h.events})", h.kinds().count("ring") == rings)
        check(f"{ring} ring: no push", "push" not in h.kinds())
        check(f"{ring} ring: delivered", h.sched._ringing == {}
              and any("DELIVERED" in l for l in h.logs))


def test_every_row_written_while_the_phone_system_is_still_replying_counts(tmp_path):
    """One row alone, from the same seconds as above: the measured audio is a
    delivery, and a silent pick-up or a call to 32 is named in the alert."""
    for outcome, story in (("audio-delivered", None),
                           ("answered", "picked up on the first ring but played no audio"),
                           ("dialled-in", "dialled 32 on the first ring")):
        d = tmp_path / outcome
        d.mkdir()
        h = _House(d)
        h.due("71")

        def row():
            h.now += 1.0
            h.delivery.record("71", "wakeup", outcome)
        h.ami_cost, h.while_placing = 3.0, {"71": row}
        h.sched.tick()
        h.ami_cost, h.while_placing = 0.0, {}
        for t in range(20, 300, 20):
            h.tick_at(t)
        pushes = [w for _, k, w in h.events if k == "push"]
        if story is None:
            check(f"{outcome}: delivered ({h.events})", h.kinds() == ["ring"])
        else:
            check(f"{outcome}: rung twice, and the push says why ({pushes})",
                  h.kinds().count("ring") == 2 and len(pushes) == 1 and story in pushes[0])


def test_a_set_for_tomorrow_while_the_phone_system_is_still_replying_is_noted(tmp_path):
    h = _House(tmp_path)
    h.due("71")

    def tomorrow():
        h.now += 1.0
        h.delivery.record_wakeup_change("71", h.delivery.SOURCE_PHONE, entry={
            "hhmm": "05:39", "target_epoch": int(h.now) + 86340})
    h.ami_cost, h.while_placing = 3.0, {"71": tomorrow}
    h.sched.tick()
    h.ami_cost, h.while_placing = 0.0, {}
    h.tick_at(100)
    check(f"the log says why it is no snooze ({h.logs})",
          any("set 05:39 for TOMORROW" in l for l in h.logs))
    check("and the room is rung again", h.kinds() == ["ring", "ring"])


def test_a_snooze_dialled_while_the_phone_system_is_still_replying_counts(tmp_path):
    h = _House(tmp_path)
    h.due("71")

    def snoozed():
        h.now += 1.0
        h.delivery.record_wakeup_change("71", h.delivery.SOURCE_PHONE, removed=False)
    h.ami_cost, h.while_placing = 3.0, {"71": snoozed}
    h.sched.tick()
    h.ami_cost, h.while_placing = 0.0, {}
    h.tick_at(100)
    check("the cancel stands the ring down", h.outcomes("71")[-1] == h.delivery.WAKEUP_SNOOZED)
    check("no second ring, no push", h.kinds() == ["ring"])


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
