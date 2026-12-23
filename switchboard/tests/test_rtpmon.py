"""Behavioral tests for the idle link-health poller (switchboard-rtpmon).

Run with plain Python (no pytest):

    python3 switchboard/tests/test_rtpmon.py

Pins the RoundtripUsec->ms parse, reachability mapping, per-phone + rollup shaping,
and the AMI/HA I/O shells (AMI-down cycle skips; publish emits per-phone + summary
sensors) using injected fakes.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

P_PATH = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard" / "rtpmon" / "poller.py"
pm = SourceFileLoader("rtpmon_poller", str(P_PATH)).load_module()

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


# Contacts as ami.contacts_from_blocks returns them (rtt = RoundtripUsec µs). Only
# REGISTERED phones have a contact — note ext 19 (the cordless) has none here.
CONTACTS = {
    "11": {"status": "Avail", "uri": "sip:11@192.168.1.83:5060", "rtt": "1831"},  # healthy wired
    "12": {"status": "Avail", "uri": "sip:12@192.168.1.83:5062", "rtt": "8158"},  # reachable, high RTT (worst)
    "17": {"status": "Unavail", "uri": "sip:17@x", "rtt": ""},       # registered, qualify failing
    "trunk-aor": {"status": "NonQual", "uri": "sip:trunk", "rtt": "nan"},
}
# The CONFIGURED roster (PJSIPShowEndpoints). ext 19 (cordless) is configured but has
# NO contact -> de-registered -> must surface as 'offline', not vanish. 'trunk' filtered.
ENDPOINTS = [
    {"name": "11", "state": "Not in use", "channels": ""},
    {"name": "12", "state": "Not in use", "channels": ""},
    {"name": "17", "state": "Unavailable", "channels": ""},
    {"name": "19", "state": "Unavailable", "channels": ""},   # de-registered cordless
    {"name": "trunk", "state": "Unavailable", "channels": ""},
]
NAMES = {"11": "Kitchen", "12": "Living Room", "17": "Garage", "19": "Cordless"}


def test_rtt_ms() -> None:
    check("rtt: 1831us -> 1.83ms", pm.rtt_ms("1831") == 1.83)
    check("rtt: 8158us -> 8.16ms (cordless)", pm.rtt_ms("8158") == 8.16)
    for junk in ("", "nan", "unavailable", "abc", "-5"):
        check(f"rtt: {junk!r} -> None", pm.rtt_ms(junk) is None)
    check("rtt: None -> None", pm.rtt_ms(None) is None)


def test_is_reachable() -> None:
    # NonQualified/NonQual is how ContactList prints a CREATED contact: a phone
    # that has registered and not yet answered its first qualify (v0.130.3).
    for s in ("Avail", "avail", "Reachable", "Created", "Updated",
              "NonQualified", "NonQual", "nonqualified"):
        check(f"reachable: {s!r} -> True", pm.is_reachable(s) is True)
    for s in ("Unavail", "Unreachable", "Removed", "Unknown", ""):
        check(f"reachable: {s!r} -> False", pm.is_reachable(s) is False)
    for s in ("NonQualified", "NonQual", "Created"):
        check(f"pending: {s!r} -> True", pm.is_pending(s) is True)
    for s in ("Avail", "Reachable", "Updated", "Unavail", "Unknown", ""):
        check(f"pending: {s!r} -> False", pm.is_pending(s) is False)


def test_build_phone_health() -> None:
    rows = pm.build_phone_health(ENDPOINTS, CONTACTS, NAMES)
    by = {r["ext"]: r for r in rows}
    check("build: healthy wired phone reachable, low RTT",
          by["11"]["reachable"] and by["11"]["rtt_ms"] == 1.83)
    check("build: high-RTT phone still reachable", by["12"]["rtt_ms"] == 8.16 and by["12"]["reachable"])
    check("build: registered-but-qualify-failing -> not reachable, still registered",
          by["17"]["reachable"] is False and by["17"]["registered"] is True and by["17"]["rtt_ms"] is None)
    # THE point of v0.23.0: a configured phone with no contact is OFFLINE, not absent.
    check("build: de-registered cordless present as offline (not vanished)",
          "19" in by and by["19"]["registered"] is False and by["19"]["reachable"] is False)
    check("build: offline phone status is Unregistered", by["19"]["status"] == "Unregistered")
    check("build: SIP trunk filtered out", "trunk" not in by and "trunk-aor" not in by)
    check("build: names applied", by["19"]["name"] == "Cordless" and by["11"]["name"] == "Kitchen")
    check("build: contact_ip extracted from a registered phone's URI (DHCP auto-follow source)",
          by["11"]["contact_ip"] == "192.168.1.83")
    check("build: de-registered phone has no contact_ip", by["19"]["contact_ip"] is None)


def test_ip_from_uri() -> None:
    check("uri: user@ip:port", pm.ip_from_uri("sip:19@192.168.1.84:18357") == "192.168.1.84")
    check("uri: angle-bracket + params", pm.ip_from_uri("<sip:11@192.168.1.83:5060>;expires=120") == "192.168.1.83")
    check("uri: hostname (no ipv4) -> None (falls back to static IP)",
          pm.ip_from_uri("sip:19@cordless.local:5060") is None)
    check("uri: ipv6 -> None (IPv4-only probe path)", pm.ip_from_uri("sip:19@[2600::1]:5060") is None)
    check("uri: empty / None -> None", pm.ip_from_uri("") is None and pm.ip_from_uri(None) is None)


def test_summarize() -> None:
    s = pm.summarize(pm.build_phone_health(ENDPOINTS, CONTACTS, NAMES))
    check("summary: 2 reachable (11,12)", s["reachable"] == 2)
    check("summary: 2 unreachable (17 failing + 19 offline)", s["unreachable"] == 2)
    check("summary: 1 offline = the de-registered cordless", s["offline"] == 1 and s["offline_exts"] == ["19"])
    check("summary: worst RTT is the high-RTT phone", s["worst_rtt_ms"] == 8.16 and s["worst_ext"] == "12")
    check("summary: trunk never counted",
          "trunk" not in s["unreachable_exts"] and "trunk-aor" not in s["unreachable_exts"])


def test_room_names() -> None:
    n = pm.room_names({"rooms": [{"ext": "11", "name": "Kitchen"}, {"ext": "12", "name": ""}]})
    check("names: mapped", n["11"] == "Kitchen")
    check("names: blank name falls back to ext", n["12"] == "12")


def test_poll_once_ami_down() -> None:
    class _Down:
        @staticmethod
        def get_status_bundle():
            raise RuntimeError("AMI down")
    sys.modules["ami"] = _Down
    try:
        phones, summ = pm.poll_once(NAMES)
        check("poll: AMI error -> (None, None), no crash", phones is None and summ is None)

        class _Empty:
            @staticmethod
            def get_status_bundle():
                return ([], {}, [])
        sys.modules["ami"] = _Empty
        phones, summ = pm.poll_once(NAMES)
        check("poll: empty roster -> skip cycle (don't blank sensors)", phones is None)

        class _Ok:
            @staticmethod
            def get_status_bundle():
                return (ENDPOINTS, CONTACTS, [])
        sys.modules["ami"] = _Ok
        phones, summ = pm.poll_once(NAMES)
        check("poll: roster+contacts -> phones + summary", phones is not None and summ["worst_ext"] == "12")
        check("poll: de-registered cordless included as offline",
              any(p["ext"] == "19" and not p["registered"] for p in phones))
    finally:
        sys.modules.pop("ami", None)


def test_publish_routing() -> None:
    sets = []

    class _Fake:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state, attrs or {}))
            return True
    sys.modules["ha_client"] = _Fake
    try:
        phones = pm.build_phone_health(ENDPOINTS, CONTACTS, NAMES)
        pm._publish(phones, pm.summarize(phones))
        by = {eid: state for eid, state, _ in sets}
        check("publish: reachable phone -> numeric RTT state", by["sensor.switchboard_link_12"] == 8.16)
        check("publish: de-registered cordless -> 'offline' state (visible, alertable)",
              by.get("sensor.switchboard_link_19") == "offline")
        check("publish: registered-but-failing phone -> 'unavailable'",
              by.get("sensor.switchboard_link_17") == "unavailable")
        check("publish: rollup sensor emitted", "sensor.switchboard_link_health" in by)
        health_attrs = next(a for e, s, a in sets if e == "sensor.switchboard_link_health")
        check("publish: rollup carries offline detail", health_attrs["offline_exts"] == ["19"])
        check("publish: no sensor for the filtered trunk",
              "sensor.switchboard_link_trunk-aor" not in by and "sensor.switchboard_link_trunk" not in by)
        # Every published id must be a valid HA entity id (ha_client.is_entity_id
        # rejects hyphens -> the trunk-aor bug). Guard it here since the fake
        # set_state doesn't apply the real regex.
        check("publish: every entity id is HA-valid (no hyphens)",
              all(re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", e) for e in by))
        link11 = next(a for e, s, a in sets if e == "sensor.switchboard_link_11")
        check("publish: per-phone sensor carries contact_ip (devhealth DHCP auto-follow)",
              link11.get("contact_ip") == "192.168.1.83")
    finally:
        sys.modules.pop("ha_client", None)


def test_warmup_done() -> None:
    # Right after a restart the phones re-register over a few seconds; the poller must
    # keep the fast warm-up cadence until the registered count STABILIZES, so a
    # straggler port isn't frozen 'offline' for a whole interval — and it must not
    # publish an all-offline snapshot that persists.
    # (settled, prev_reachable, reachable, polls)
    check("warmup: AMI down (0 reachable), under cap -> keep warming",
          pm.warmup_done(False, -1, 0, 1) is False)
    check("warmup: count still GROWING (7 then 8) -> keep warming (straggler incoming)",
          pm.warmup_done(False, 7, 8, 3) is False)
    check("warmup: count STABILIZED (8 == 8) -> settle",
          pm.warmup_done(False, 8, 8, 4) is True)
    check("warmup: first poll (prev=-1) with some up -> keep warming (not yet stable)",
          pm.warmup_done(False, -1, 7, 1) is False)
    check("warmup: cap reached with nothing up -> settle anyway (genuinely-down fleet)",
          pm.warmup_done(False, 0, 0, pm.WARMUP_MAX_POLLS) is True)
    check("warmup: latches — never drops back into warm-up if a phone later leaves",
          pm.warmup_done(True, 8, 0, 1) is True)


def test_warmup_waits_for_every_wired_port() -> None:
    # THE Aug-11 BUG: warm-up ended on a false plateau. The reachable count sat
    # flat at 6 across two consecutive 15s polls while exts 15/17/18 were still
    # re-registering, so `reachable <= prev_reachable` said "stable", the poller
    # settled, and then FROZE that stale down-list for a full 300s interval —
    # devhealth read the rollup and the GXW falsely showed "degraded" for ~4
    # minutes, twice in one day. The precise gate is the wired ports themselves.
    check("warmup: count plateaued BUT wired ports still down -> keep warming",
          pm.warmup_done(False, 6, 6, 2, 3) is False)
    check("warmup: every wired port back -> settle (even on the first poll)",
          pm.warmup_done(False, -1, 8, 1, 0) is True)
    check("warmup: cap still wins over a permanently dead port (bounded wait)",
          pm.warmup_done(False, 6, 6, pm.WARMUP_MAX_POLLS, 3) is True)
    check("warmup: latch still wins",
          pm.warmup_done(True, 6, 6, 2, 3) is True)
    # wired_down=None must preserve the old heuristic for a caller with no roster.
    check("warmup: no wired roster -> falls back to the count heuristic",
          pm.warmup_done(False, 8, 8, 4, None) is True)


def test_warmup_holdouts() -> None:
    wired = ["11", "12", "13", "14", "15", "16", "17", "18"]
    # With no durable set (a first boot) only real gateway ports count, as before.
    summ = {"unreachable_exts": ["19", "20"], "offline_exts": ["19", "20"]}
    check("holdouts: no durable set -> cordless + softphone ignored",
          pm.warmup_holdouts(summ, wired) == [])
    summ2 = {"unreachable_exts": ["15", "17"], "offline_exts": ["18", "20"]}
    check("holdouts: names the 3 real gateway ports",
          pm.warmup_holdouts(summ2, wired) == ["15", "17", "18"])
    check("holdouts: de-dupes across both lists",
          pm.warmup_holdouts({"unreachable_exts": ["15"], "offline_exts": ["15"]}, wired) == ["15"])
    check("holdouts: no roster -> nothing", pm.warmup_holdouts(summ2, []) == [])
    check("holdouts: no summary -> nothing", pm.warmup_holdouts(None, wired) == [])
    # 2026-09-14: three restarts settled with down ["19"] and showed the cordless
    # offline for five minutes after it was back. It has registered before, so
    # it holds warm-up now; the softphone that never has still does not.
    ever = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}
    check("holdouts: a cordless that has registered before holds warm-up",
          pm.warmup_holdouts(summ, wired, ever) == ["19"])
    check("holdouts: the never-registered softphone never does",
          "20" not in pm.warmup_holdouts(summ, wired, ever | set()))
    check("holdouts: without a gateway roster the durable set still counts",
          pm.warmup_holdouts(summ, [], ever) == ["19"])


def test_history_append_caps() -> None:
    d = tempfile.mkdtemp()
    pm.STATE_PATH, orig = os.path.join(d, "lh.jsonl"), pm.STATE_PATH
    origmax = pm.MAX_RECORDS
    pm.MAX_RECORDS = 5
    try:
        for _ in range(8):
            pm._append_history(pm.build_phone_health(ENDPOINTS, CONTACTS, NAMES))
        lines = [l for l in open(pm.STATE_PATH).read().splitlines() if l.strip()]
        check("history: capped to MAX_RECORDS", len(lines) == 5)
        rec = json.loads(lines[-1])
        check("history: records per-phone rtt", rec["phones"]["12"]["rtt_ms"] == 8.16)
        check("history: records the offline cordless", rec["phones"]["19"]["registered"] is False)
    finally:
        pm.STATE_PATH, pm.MAX_RECORDS = orig, origmax


def test_is_mass_outage() -> None:
    # The real outage: 8 of 10 phones down (GXW dropped) -> mass outage.
    check("outage: 8/10 down is a fleet outage",
          pm.is_mass_outage({"total": 10, "unreachable": 8}) is True)
    # One handset asleep (+ one empty port) is NOT an outage.
    check("outage: 1/10 down (one port) is not an outage",
          pm.is_mass_outage({"total": 10, "unreachable": 1}) is False)
    check("outage: 2/10 down (cordless asleep + empty port) is not an outage",
          pm.is_mass_outage({"total": 10, "unreachable": 2}) is False)
    # Small fleet still needs the absolute floor (>= OUTAGE_MIN_PORTS).
    check("outage: 2/4 down < min-ports floor -> not an outage",
          pm.is_mass_outage({"total": 4, "unreachable": 2}) is False)
    check("outage: 3/4 down clears both thresholds", pm.is_mass_outage({"total": 4, "unreachable": 3}) is True)
    check("outage: empty summary is not an outage", pm.is_mass_outage({}) is False)


def test_outage_transition() -> None:
    st = {"cycles": 0, "alerted": False}
    big = {"total": 10, "unreachable": 8, "unreachable_exts": list("11 12 13 14 15 16 17 18".split()), "reachable": 2}
    ok = {"total": 10, "unreachable": 1, "reachable": 9}
    # First mass-outage cycle: gated (no page on a single sample).
    check("transition: 1st outage cycle stays silent", pm.outage_transition(big, st) == "" and st["cycles"] == 1)
    # Second consecutive: fire ONCE.
    check("transition: 2nd consecutive cycle fires 'down'", pm.outage_transition(big, st) == "down")
    # Still down: don't re-page.
    check("transition: sustained outage does not re-page", pm.outage_transition(big, st) == "")
    # Recovery: two consecutive clear samples, the same gate as the 'down'.
    check("transition: the first clear sample holds the alert",
          pm.outage_transition(ok, st) == "" and st["alerted"] is True)
    check("transition: the second fires 'up' once", pm.outage_transition(ok, st) == "up")
    check("transition: after recovery, steady state silent", pm.outage_transition(ok, st) == "")
    # A single-sample blip (one bad cycle then recovery) must NOT page.
    st2 = {"cycles": 0, "alerted": False}
    check("transition: single-cycle blip then ok never pages",
          pm.outage_transition(big, st2) == "" and pm.outage_transition(ok, st2) == "")


def test_outage_transition_warmup_never_counts() -> None:
    # During startup warm-up, polls run every WARMUP_DELAY=15s — the
    # consecutive-cycle gate (sized for the 300s steady cadence) would be
    # satisfiable ~30s after any restart, so a GXW taking a minute to
    # re-register would false-alarm as a fleet outage. Warm-up cycles must
    # NEVER count toward 'down'; recovery must still clear promptly.
    big = {"total": 10, "unreachable": 8, "unreachable_exts": ["11", "12"], "reachable": 2}
    ok = {"total": 10, "unreachable": 1, "reachable": 9}
    st = {"cycles": 0, "alerted": False}
    for _ in range(8):  # a full warm-up's worth of mass-outage samples
        check("warmup: outage cycles never fire during warm-up",
              pm.outage_transition(big, st, settled=False) == "")
    check("warmup: cycle counter untouched by warm-up samples", st["cycles"] == 0)
    # Settling with the outage ongoing: the gate starts fresh — still 2 cycles.
    check("warmup: 1st settled cycle silent", pm.outage_transition(big, st, settled=True) == "")
    check("warmup: 2nd settled cycle fires", pm.outage_transition(big, st, settled=True) == "down")
    # An alert latched before a restart (restored from disk since v0.119.0) is
    # cleared by two SETTLED clear samples. Warm-up samples are taken while the
    # fleet is still converging, so they judge neither direction. In one process
    # the latch cannot exist during warm-up: it takes two settled cycles to set.
    st2 = {"cycles": 0, "alerted": True}
    check("warmup: a warm-up sample does not clear a restored latch",
          pm.outage_transition(ok, st2, settled=False) == "" and st2["alerted"] is True)
    check("warmup: ...nor counts toward clearing it", st2.get("clear", 0) == 0)
    check("warmup: the first settled clear sample holds it",
          pm.outage_transition(ok, st2, settled=True) == "" and st2["alerted"] is True)
    check("warmup: the second clears it",
          pm.outage_transition(ok, st2, settled=True) == "up" and st2["alerted"] is False)


def test_partial_flag_actually_reaches_home_assistant() -> None:
    """Test the PUBLISHED attribute, not just summarize()'s return value.

    v0.52.0 shipped this flag computed, unit-tested and mutation-proven — and
    dead, because _publish()'s attribute literal never mentioned it, so Home
    Assistant showed nothing. Computing a value and publishing it are two
    different things; only the second one a user can see."""
    sets = []

    class _Fake:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state, attrs or {})); return True

    sys.modules["ha_client"] = _Fake
    try:
        # ext 19 configured but de-registered => a partial sample.
        phones = pm.build_phone_health(ENDPOINTS, CONTACTS, NAMES)
        pm._publish(phones, pm.summarize(phones))
        rollup = next(a for eid, _, a in sets if eid == "sensor.switchboard_link_health")
        check("published: the partial flag is present as an attribute",
              "worst_rtt_is_partial" in rollup)
        check("published: and it is True when phones are missing",
              rollup["worst_rtt_is_partial"] is True)

        # A whole-fleet-reachable snapshot must publish it as False, not omit it.
        sets.clear()
        healthy = [{"ext": "11", "name": "A", "status": "Avail", "rtt_ms": 2.4,
                    "reachable": True, "registered": True}]
        pm._publish(healthy, pm.summarize(healthy))
        rollup = next(a for eid, _, a in sets if eid == "sensor.switchboard_link_health")
        check("published: False on a complete sample (not omitted)",
              rollup.get("worst_rtt_is_partial") is False)
        # The WIRED sensor is the one DOCS tells you to graph and alert on, so it
        # must describe its own freshness too — v0.51.0 stamped only the rollup.
        wired = next(a for eid, _, a in sets if eid == "sensor.switchboard_wired_link_health")
        check("published: wired sensor carries measured_at", "measured_at" in wired)
        check("published: wired sensor carries poll_interval_s",
              isinstance(wired.get("poll_interval_s"), int))
    finally:
        sys.modules.pop("ha_client", None)


def test_trunk_sensor_carries_its_own_freshness_stamp() -> None:
    """The trunk sensor must describe its own age.

    A pushed HA sensor never expires. devhealth's rollup_is_stale() covers one
    poller dying while another survives to notice — but when the WHOLE add-on
    dies, nothing is left running to publish "unknown", so every sensor freezes
    at its last value and keeps asserting it. Through the 60-minute whole-host
    outage of 2026-08-25 this sensor read "Registered" for the entire hour while
    the PBX did not exist: HA history shows exactly two rows, both "Registered",
    with no 'unavailable' and no gap marker. Only a consumer comparing the stamp
    against now can catch that, so the stamp has to be there to compare."""
    sets = []

    class _FakeHA:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state, attrs or {})); return True

    class _FakeAMI:
        @staticmethod
        def get_registrations_or_none():
            return {pm.TRUNK_REG_NAME: {"status": "Registered", "next_reg": "0"}}

        @staticmethod
        def send_register(_name):
            return True

    sys.modules["ha_client"] = _FakeHA
    sys.modules["ami"] = _FakeAMI
    try:
        pm._trunk_check({}, True, False)
        eid = "sensor.switchboard_trunk_health"
        published = [(st, a) for e, st, a in sets if e == eid]
        check("trunk: the sensor was published at all", len(published) == 1)
        state, attrs = published[0]
        check("trunk: state is the registration status", state == "Registered")
        check("trunk: carries measured_at", "measured_at" in attrs)
        check("trunk: carries poll_interval_s",
              isinstance(attrs.get("poll_interval_s"), int))
        check("trunk: the advertised interval is a real cadence, not zero",
              attrs["poll_interval_s"] >= 30)
        # The stamp is only useful if it parses as a real instant — a consumer
        # has to subtract it from now.
        import datetime as _d
        parsed = _d.datetime.fromisoformat(str(attrs["measured_at"]))
        check("trunk: measured_at parses as an aware timestamp",
              parsed.tzinfo is not None)
    finally:
        sys.modules.pop("ha_client", None)
        sys.modules.pop("ami", None)


def test_worst_rtt_is_flagged_partial_when_phones_are_missing() -> None:
    """The rollup state is a max over REACHABLE phones, so when the slowest phone
    drops off it leaves the sample and the number IMPROVES — the sensor's
    all-time minimum can be its worst moment. The flag warns an automation off
    thresholding a partial sample.

    ★The v0.52.0 version keyed on `unreachable > 0`, which conflated "dropped
    out" with "never there": ext 20 is a configured softphone that NEVER
    registers by design, so the flag was True in 100% of live samples — dead
    information — and it pinned the rollup's icon to "disconnected" on a
    perfectly healthy fleet. The distinction is what this test protects."""
    def phone(ext, rtt=None, up=True, reg=True):
        return {"ext": ext, "name": ext, "status": "Avail" if up else "Unregistered",
                "rtt_ms": rtt, "reachable": up, "registered": reg}

    # The LIVE shape: eight wired + the cordless answering, ext 20 never registers.
    healthy = [phone(e, 2.4) for e in "11 12 13 14 15 16 17 18".split()]
    healthy.append(phone("19", 250.0))
    healthy.append(phone("20", None, up=False, reg=False))
    seen = {p["ext"] for p in healthy if p["reachable"]}

    s_ok = pm.summarize(healthy, ["11"], seen)
    check("partial: worst is the slow cordless", s_ok["worst_rtt_ms"] == 250.0)
    check("partial: a by-design-absent softphone does NOT flag a healthy fleet",
          s_ok["worst_rtt_is_partial"] is False)

    # The slow phone DROPS OFF: fleet worse, number better — this MUST flag.
    degraded = [p for p in healthy if p["ext"] != "19"]
    degraded.append(phone("19", None, up=False, reg=False))
    s_bad = pm.summarize(degraded, ["11"], seen)
    check("partial: losing the slow phone IMPROVES the state (the trap)",
          s_bad["worst_rtt_ms"] == 2.4 and s_bad["worst_rtt_ms"] < s_ok["worst_rtt_ms"])
    check("partial: ...and THAT is flagged", s_bad["worst_rtt_is_partial"] is True)
    check("partial: the missing phone is still named", "19" in s_bad["unreachable_exts"])

    # A registered phone whose qualify fails is also a lost sample.
    failing = [p for p in healthy if p["ext"] != "17"]
    failing.append(phone("17", None, up=False, reg=True))
    check("partial: registered-but-not-answering flags too",
          pm.summarize(failing, ["11"], seen)["worst_rtt_is_partial"] is True)

    # With no history offered, fall back to "any REGISTERED phone missing" —
    # which still ignores the never-registered softphone.
    check("partial: fallback ignores the never-registered softphone",
          pm.summarize(healthy, ["11"], None)["worst_rtt_is_partial"] is False)
    # An EMPTY set falls back to the heuristic rather than being taken
    # literally: the loop that maintains the set is not unit-testable, and an
    # empty EXPECTATION would make the flag silently False forever — the same
    # inert-but-green failure this fix removes.
    check("partial: empty history still ignores the softphone on a healthy fleet",
          pm.summarize(healthy, ["11"], set())["worst_rtt_is_partial"] is False)
    check("partial: empty history DOES catch a registered phone that stopped answering",
          pm.summarize(failing, ["11"], set())["worst_rtt_is_partial"] is True)
    # HONEST LIMIT: with no history, a phone that de-registered ENTIRELY is
    # indistinguishable from one that never registered — both are simply
    # `registered=False`. Only the measured-before set can tell them apart, and
    # it does (asserted above). Pinned so nobody "fixes" the fallback into
    # flagging the by-design-absent softphone again.
    check("partial: fallback cannot see a full de-registration (documented limit)",
          pm.summarize(degraded, ["11"], set())["worst_rtt_is_partial"] is False)

    # ★ 2026-09-14 — THE DURABLE SET CLOSES THAT LIMIT. After a restart
    # measured_before is empty, and then holds only the ports that answered
    # first; link_health read worst_rtt_is_partial FALSE with ext 19 missing.
    ever = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}
    check("partial: a fresh process with the durable set sees the missing cordless",
          pm.summarize(degraded, ["11"], set(), ever)["worst_rtt_is_partial"] is True)
    wired_only = {"11", "12", "13", "14", "15", "16", "17", "18"}
    check("partial: ...and still does on the next cycle, with only the wired ports measured",
          pm.summarize(degraded, ["11"], wired_only, ever)["worst_rtt_is_partial"] is True)
    check("partial: the durable set does not flag a healthy fleet",
          pm.summarize(healthy, ["11"], set(), ever)["worst_rtt_is_partial"] is False)
    check("partial: a decommissioned extension left in the durable file cannot hold it up",
          pm.summarize(healthy, ["11"], set(), ever | {"21"})["worst_rtt_is_partial"] is False)
    unanswering = [p for p in healthy if p["ext"] != "19"]
    unanswering.append(phone("19", None, up=False, reg=True))
    check("partial: a registered phone the durable set has not caught up with still counts",
          pm.summarize(unanswering, ["11"], set(), wired_only)["worst_rtt_is_partial"] is True)


def test_rollup_icon_tracks_the_partial_flag_not_raw_unreachable() -> None:
    # Same conflation, second symptom: keyed on `unreachable` the rollup showed
    # mdi:lan-disconnect FOREVER, because ext 20 never registers. Verified live
    # on 2026-08-22: a 9-of-9 healthy fleet displaying the disconnected icon.
    sets = []

    class _Fake:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, attrs or {})); return True

    sys.modules["ha_client"] = _Fake
    try:
        def phone(ext, rtt=None, up=True, reg=True):
            return {"ext": ext, "name": ext, "status": "Avail" if up else "Unregistered",
                    "rtt_ms": rtt, "reachable": up, "registered": reg}
        healthy = [phone("11", 2.4), phone("19", 9.0),
                   phone("20", None, up=False, reg=False)]
        seen = {"11", "19"}
        pm._publish(healthy, pm.summarize(healthy, ["11"], seen))
        attrs = next(a for eid, a in sets if eid == "sensor.switchboard_link_health")
        check("icon: healthy fleet shows CONNECTED despite the dead softphone",
              attrs.get("icon") == "mdi:lan-connect")

        sets.clear()
        degraded = [phone("11", 2.4), phone("19", None, up=False, reg=False),
                    phone("20", None, up=False, reg=False)]
        pm._publish(degraded, pm.summarize(degraded, ["11"], seen))
        attrs = next(a for eid, a in sets if eid == "sensor.switchboard_link_health")
        check("icon: a real drop-out shows DISCONNECTED",
              attrs.get("icon") == "mdi:lan-disconnect")
    finally:
        sys.modules.pop("ha_client", None)


def test_history_is_written_atomically() -> None:
    # The one durable ledger in /data/state that used to truncate-in-place and
    # rewrite ~1.6 MB every poll. A reader must see the old file or the new one,
    # never a half-written one, and no temp file may be left behind.
    import tempfile as _tf
    d = _tf.mkdtemp()
    saved = pm.STATE_PATH
    try:
        pm.STATE_PATH = os.path.join(d, "linkhealth.jsonl")
        phones = [{"ext": "11", "name": "A", "status": "Avail", "rtt_ms": 2.4,
                   "reachable": True, "registered": True}]
        for _ in range(3):
            pm._append_history(phones)
        recs = [json.loads(l) for l in open(pm.STATE_PATH) if l.strip()]
        check("atomic: every record landed", len(recs) == 3)
        check("atomic: no temp files left behind",
              [f for f in os.listdir(d) if f.startswith(".linkhealth-")] == [])
        check("atomic: records are well-formed", all("ts" in r and "phones" in r for r in recs))

        # THE property, not just the happy path: a failure at the COMMIT point
        # must leave the existing ledger intact. The old in-place rewrite
        # truncated the destination BEFORE writing, so a crash, a full disk, or
        # a container stop inside that window destroyed 1.6 MB of history. Force
        # the commit to fail and prove the ledger survives untouched.
        real_replace = os.replace

        def _boom(*a, **k):
            raise OSError("simulated crash at commit")

        os.replace = _boom
        try:
            pm._append_history(phones)          # must fail SAFELY (errors swallowed)
        finally:
            os.replace = real_replace
        after = [json.loads(l) for l in open(pm.STATE_PATH) if l.strip()]
        check("atomic: a failed commit loses nothing — ledger still intact",
              len(after) == 3 and after == recs)
        check("atomic: and leaves no temp turd behind",
              [f for f in os.listdir(d) if f.startswith(".linkhealth-")] == [])
        # REGRESSION (v0.52.0): mkstemp makes 0600 owned by the writer, and
        # os.replace keeps the TEMP file's mode — not the destination's — so the
        # atomic rewrite silently turned a 0664 asterisk-readable ledger into
        # 0600 root-only. /data/state is asterisk-owned precisely so non-root
        # components can read it.
        import stat as _stat
        mode = _stat.S_IMODE(os.stat(pm.STATE_PATH).st_mode)
        # Least privilege for the actual access pattern: one writer (rtpmon, as
        # root), readers in group asterisk, nothing for world. NOT the sibling
        # ledger's 0664 — that one is written by asterisk-user AGIs.
        check(f"atomic: ledger is 0640 — root writes, group reads (got {oct(mode)})",
              mode == 0o640)
    finally:
        pm.STATE_PATH = saved


def test_trunk_transition() -> None:
    # Mirrors the outage state machine: 2 consecutive settled bad cycles fire
    # once; recovery fires once; warm-up never counts; a MISSING registration
    # object ('') is bad — a trunk configured to register that reports nothing
    # is exactly the silent-death shape found live 2026-08-09.
    st = {"cycles": 0, "alerted": False}
    check("trunk: 1st Rejected cycle silent", pm.trunk_transition("Rejected", st) == "")
    check("trunk: 2nd Rejected cycle fires", pm.trunk_transition("Rejected", st) == "down")
    check("trunk: sustained Rejected does not re-page", pm.trunk_transition("Rejected", st) == "")
    check("trunk: recovery fires 'up' once", pm.trunk_transition("Registered", st) == "up")
    check("trunk: steady Registered silent", pm.trunk_transition("Registered", st) == "")
    st2 = {"cycles": 0, "alerted": False}
    check("trunk: missing registration object is bad",
          pm.trunk_transition("", st2) == "" and st2["cycles"] == 1)
    check("trunk: Unregistered counts as bad too", pm.trunk_transition("Unregistered", st2) == "down")
    st3 = {"cycles": 0, "alerted": False}
    for _ in range(5):
        check("trunk: warm-up cycles never count",
              pm.trunk_transition("Rejected", st3, settled=False) == "")
    check("trunk: warm-up left the counter at zero", st3["cycles"] == 0)
    st4 = {"cycles": 0, "alerted": False}
    check("trunk: single bad cycle then recovery never pages",
          pm.trunk_transition("Rejected", st4) == "" and pm.trunk_transition("Registered", st4) == "")


def test_trunk_check_skips_an_ami_down_cycle() -> None:
    # v0.48.0's documented guard was DEAD CODE: get_registrations() returned {}
    # for BOTH "AMI unreachable" and "no trunk registration exists", so an
    # AMI-down cycle fell through and blanked the sensor to "unknown" — observed
    # on 6/6 restarts. Once settled it would also have counted toward the
    # down-alert and fired a false "outside line down".
    sets, notes = [], []

    class _HA:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state)); return True
        @staticmethod
        def notify(msg, title="", notification_id=""):
            notes.append(title); return True

    class _AmiDown:
        @staticmethod
        def get_registrations_or_none():
            return None            # AMI unreachable

    class _AmiUpNoTrunk:
        @staticmethod
        def get_registrations_or_none():
            return {}              # AMI answered; nothing registered

    sys.modules["ha_client"] = _HA
    try:
        sys.modules["ami"] = _AmiDown
        st = {"cycles": 0, "alerted": False}
        pm._trunk_check(st, settled=True, alerts_on=True)
        check("trunk: AMI-down cycle publishes NOTHING", sets == [])
        check("trunk: AMI-down cycle never notifies", notes == [])
        check("trunk: AMI-down cycle does not count toward the alert", st["cycles"] == 0)

        sys.modules["ami"] = _AmiUpNoTrunk
        pm._trunk_check(st, settled=True, alerts_on=True)
        check("trunk: AMI-up-but-unregistered DOES publish (real signal)",
              any(e == "sensor.switchboard_trunk_health" for e, _ in sets))
        check("trunk: AMI-up-but-unregistered counts toward the alert", st["cycles"] == 1)
    finally:
        sys.modules.pop("ami", None); sys.modules.pop("ha_client", None)


def test_trunk_enabled_parses_options() -> None:
    check("trunk: enabled dict", pm.trunk_enabled({"trunk": {"enabled": True}}))
    check("trunk: disabled dict", not pm.trunk_enabled({"trunk": {"enabled": False}}))
    check("trunk: absent key", not pm.trunk_enabled({}))
    check("trunk: non-dict trunk value", not pm.trunk_enabled({"trunk": "yes"}))
    # registns:false is a SUPPORTED setup (auth per-INVITE, no REGISTER) and the
    # generator emits no [trunk-reg] for it. Watching a registration that by
    # design does not exist published `unknown` forever and fired a persistent,
    # never-clearing "outside line down" on a perfectly healthy trunk.
    check("trunk: registns false -> nothing to watch",
          not pm.trunk_enabled({"trunk": {"enabled": True, "registns": False}}))
    check("trunk: registns true -> watched",
          pm.trunk_enabled({"trunk": {"enabled": True, "registns": True}}))
    check("trunk: registns absent defaults to watched (generator's default)",
          pm.trunk_enabled({"trunk": {"enabled": True}}))


def test_outage_notify_routing() -> None:
    calls = []

    class _Fake:
        @staticmethod
        def notify(msg, title="", notification_id=""):
            calls.append((title, notification_id, msg)); return True
    sys.modules["ha_client"] = _Fake
    try:
        summ = {"total": 10, "unreachable": 8, "reachable": 2, "unreachable_exts": ["11", "12"]}
        pm._notify_outage("down", summ)
        pm._notify_outage("up", summ)
        check("notify: down + up both fire", len(calls) == 2)
        check("notify: same notification_id so recovery replaces outage",
              calls[0][1] == calls[1][1] == "switchboard_link_outage")
        check("notify: outage message names the gateway", "GXW" in calls[0][2] or "gateway" in calls[0][2])
    finally:
        sys.modules.pop("ha_client", None)


# ── v0.47.0: report the wired fleet apart from the Wi-Fi cordless ────────────

def _ph(ext, rtt, reachable=True, registered=True):
    return {"ext": ext, "name": f"Room {ext}", "rtt_ms": rtt,
            "reachable": reachable, "registered": registered}


def test_median_helper() -> None:
    assert pm._median([]) is None
    assert pm._median([None, None]) is None
    assert pm._median([5]) == 5
    assert pm._median([1, 3]) == 2.0            # even → mean of the middle pair
    assert pm._median([9, 1, 3]) == 3           # unsorted input
    # A single huge sample must NOT drag it (the whole point vs a mean).
    assert pm._median([2, 2, 3, 3, 256]) == 3


def test_wired_summary_is_not_masked_by_the_cordless() -> None:
    """THE REGRESSION THIS EXISTS FOR: the rollup state is a fleet worst case, so
    the cordless idling at ~256 ms pins it and hides the wired ports entirely."""
    wired = ["11", "12", "13", "14", "15", "16", "17", "18"]
    phones = [_ph(e, r) for e, r in zip(wired, [2.0, 2.4, 2.3, 2.5, 2.4, 2.5, 2.0, 4.2])]
    phones.append(_ph("19", 256.6))             # the Wi-Fi cordless, idle
    s = pm.summarize(phones, wired)
    assert s["worst_rtt_ms"] == 256.6 and s["worst_ext"] == "19"   # unchanged
    assert s["wired_median_rtt_ms"] == 2.4, s["wired_median_rtt_ms"]
    assert s["wired_max_rtt_ms"] == 4.2
    assert s["wired_count"] == 8
    assert s["other_rtt_ms"] == {"19": 256.6}
    # And the wired figure MOVES when the gateway degrades, even though the
    # cordless still pins the rollup — which is exactly what was impossible before.
    worse = [_ph(e, 40.0) for e in wired] + [_ph("19", 256.6)]
    s2 = pm.summarize(worse, wired)
    assert s2["worst_rtt_ms"] == 256.6, "rollup still pinned by the cordless"
    assert s2["wired_median_rtt_ms"] == 40.0, "wired median must react"


def test_wired_summary_edge_cases() -> None:
    wired = ["11", "12"]
    # No wired list configured → no wired figures, rollup unaffected.
    s = pm.summarize([_ph("19", 12.0)], None)
    assert s["wired_median_rtt_ms"] is None and s["wired_count"] == 0
    assert s["worst_rtt_ms"] == 12.0
    # Unreachable wired ports contribute no RTT.
    s = pm.summarize([_ph("11", None, reachable=False), _ph("12", 3.0)], wired)
    assert s["wired_median_rtt_ms"] == 3.0 and s["wired_count"] == 1
    # Nothing but wired → other_rtt_ms is None, not an empty dict.
    assert pm.summarize([_ph("11", 3.0)], wired)["other_rtt_ms"] is None


def test_wired_exts_parses_the_gateway_ports_option() -> None:
    assert pm.wired_exts({"gateway_ports": "11,12,13"}) == ["11", "12", "13"]
    assert pm.wired_exts({"gateway_ports": " 11 , 12 ,, "}) == ["11", "12"]
    assert pm.wired_exts({}) == []
    assert pm.wired_exts({"gateway_ports": None}) == []


def test_heartbeat_records_liveness_and_the_trunk(tmp_path) -> None:
    """A dated liveness record must land on every cycle, readable from OUTSIDE.

    Two problems, one file. (1) The forensic log cannot tell idle from dead: it
    went 19 h 42 m with no entry on 2026-08-30/31 while the PBX was perfectly
    healthy, because steady-state contact refreshes do not log -- only initial
    registration does. A quiet system and a wedged Asterisk produce byte-identical
    output: none. (2) The outside line had no timestamped health history on ANY
    surface; its state lived only in a pushed HA sensor, which has no history and
    freezes at its last value if the add-on dies.

    The AMI-down cycle is the one that matters most: that is exactly when the
    other publishers go quiet, so a heartbeat that skipped it would go silent at
    the moment its silence is least interpretable."""
    import json as _json

    # Build the summary with the REAL summarize(), never a hand-made dict. The
    # first version of this test invented keys ("expected", "worst_rtt") that
    # summarize() does not produce; the code under test used the same invented
    # names, so the test confirmed the bug instead of catching it and both
    # fields wrote null on every live cycle.
    real_summ = pm.summarize([
        {"ext": "11", "name": "A", "status": "Avail", "rtt_ms": 2.4,
         "reachable": True, "registered": True},
        {"ext": "19", "name": "C", "status": "Avail", "rtt_ms": 12.3,
         "reachable": True, "registered": True},
    ])

    hb = tmp_path / "sub" / "heartbeat.jsonl"          # nested: must mkdir
    real = pm.HEARTBEAT_PATH
    pm.HEARTBEAT_PATH = str(hb)
    try:
        pm._heartbeat(real_summ, "Registered")
        pm._heartbeat(None, None)                       # AMI down this cycle
        pm._heartbeat(real_summ, "Rejected", wired_down=["13", "14"])
    finally:
        pm.HEARTBEAT_PATH = real

    recs = [_json.loads(l) for l in hb.read_text().splitlines() if l.strip()]
    check("heartbeat: one record per cycle, including the AMI-down cycle",
          len(recs) == 3)
    check("heartbeat: identifies which poller wrote it",
          all(r.get("poller") == "rtpmon" for r in recs))
    check("heartbeat: every record is dated", all(r.get("ts") for r in recs))
    check("heartbeat: advertises its own cadence so a reader can judge staleness",
          all(isinstance(r.get("interval_s"), int) and r["interval_s"] >= 30
              for r in recs))
    check("heartbeat: carries the trunk state (its only timestamped history)",
          recs[0]["trunk"] == "Registered" and recs[2]["trunk"] == "Rejected")

    # The AMI-down record must say so rather than look like a healthy zero.
    check("heartbeat: an AMI-down cycle is written, not skipped",
          recs[1]["trunk"] == "unknown" and recs[1].get("ami") == "unreachable")
    check("heartbeat: AMI-down reports reachable as null, NOT 0 "
          "(no phones measured is not the same as no phones up)",
          recs[1]["reachable"] is None)
    # 2026-10-14: the same row read `wired_down: []`, which says "no gateway
    # port is down", while the next two rows named all eight. The key stays.
    check("heartbeat: AMI-down reports wired_down as null, NOT [] "
          "(nothing measured is not the same as nothing down)",
          "wired_down" in recs[1] and recs[1]["wired_down"] is None)
    check("heartbeat: ...and the all-endpoint down list is null too",
          "down" in recs[1] and recs[1]["down"] is None)
    check("heartbeat: names the wired ports that were down",
          recs[2].get("wired_down") == ["13", "14"])

    # Every field copied out of the summary must actually exist in it -- this is
    # what the hand-made dict hid.
    for k in ("reachable", "total", "worst_rtt_ms"):
        check(f"heartbeat: {k} is populated from the real summary, not null",
              recs[0].get(k) is not None)
    check("heartbeat: the worst RTT matches what summarize() computed",
          recs[0]["worst_rtt_ms"] == real_summ["worst_rtt_ms"] == 12.3)
    check("heartbeat: the phone count matches", recs[0]["total"] == 2)
    check("heartbeat: names the worst extension", recs[0]["worst_ext"] == "19")

    # A dated record is only useful if it parses back to an instant.
    import datetime as _d
    check("heartbeat: ts parses as an aware timestamp",
          _d.datetime.fromisoformat(recs[0]["ts"]).tzinfo is not None)


def test_trunk_check_reports_its_status_to_the_caller() -> None:
    """_trunk_check must hand the registration state back, so the heartbeat can
    record it -- and it must still run its alert transition afterwards. An early
    return placed before trunk_transition() would silently disable outside-line
    alerting while every test still passed."""
    class _FakeHA:
        @staticmethod
        def set_state(eid, state, attrs=None): return True
        @staticmethod
        def notify(*a, **k): return True

    class _FakeAMI:
        @staticmethod
        def get_registrations_or_none():
            return {pm.TRUNK_REG_NAME: {"status": "Registered", "next_reg": "0"}}
        @staticmethod
        def send_register(_n): return True

    sys.modules["ha_client"] = _FakeHA
    sys.modules["ami"] = _FakeAMI
    try:
        st = {"cycles": 0, "alerted": False}
        check("trunk: status is returned for the heartbeat",
              pm._trunk_check(st, True, False) == "Registered")

        # AMI unreachable -> None, and the sensor must NOT be blanked.
        class _Dead:
            @staticmethod
            def get_registrations_or_none(): return None
        sys.modules["ami"] = _Dead
        check("trunk: AMI unreachable returns None, not a fake status",
              pm._trunk_check(st, True, False) is None)
    finally:
        sys.modules.pop("ha_client", None)
        sys.modules.pop("ami", None)


def test_run_loop_actually_calls_the_heartbeat_every_cycle() -> None:
    """The run loop must INVOKE the heartbeat -- not merely be able to.

    A unit test on _heartbeat() proves the function works and says nothing about
    whether anything calls it. This project has shipped that exact bug before: a
    feature wired, tested and mutation-proven while the production call site
    never referenced it. Mutation testing caught the same gap here -- replacing
    the call site with a nonexistent name left the whole suite green.

    So this drives the real loop for one iteration, with sleep() raising to break
    out, and asserts the call happened with the cycle's actual data."""
    seen = []

    class _Stop(Exception):
        pass

    slept = []

    def _fake_sleep(_n):
        slept.append(_n)
        raise _Stop()

    phones = [{"ext": "11", "name": "A", "status": "Avail", "rtt_ms": 2.4,
               "reachable": True, "registered": True},
              {"ext": "13", "name": "B", "status": "Unavail", "rtt_ms": None,
               "reachable": False, "registered": True}]
    summ = {"reachable": 1, "expected": 2, "worst_rtt": 2.4}

    saved = {k: getattr(pm, k) for k in
             ("_load_options", "room_names", "wired_exts", "poll_once",
              "_append_history", "_publish", "trunk_enabled", "_trunk_check",
              "_heartbeat")}
    real_sleep = pm.time.sleep
    try:
        pm._load_options = lambda: {"link_health_alerts": False}
        pm.room_names = lambda o: {"11": "A", "13": "B"}
        pm.wired_exts = lambda o: ["11", "13"]
        pm.poll_once = lambda n, w, m, _ever=None: (phones, summ)
        pm._append_history = lambda p: None
        pm._publish = lambda p, s: None
        pm.trunk_enabled = lambda o: True
        pm._trunk_check = lambda st, settled, alerts, registers: "Registered"
        # v0.72.0 — the heartbeat now also receives the cycle PHASE and whether
        # this is the poller's first cycle, so the stub must accept them. A stub
        # with a stale signature is how a call-site change hides behind a green
        # suite; capture them and assert, rather than swallowing them with **kw.
        # v0.77.0 — and the transitions harvested this cycle. run() is now the
        # only caller of endpoint_transitions() (it advances a byte watermark,
        # so whoever calls first is the only caller that sees anything), and it
        # hands the list down rather than letting the heartbeat re-fetch it.
        # And the sleep that will follow the row (2026-09-14): the last warm-up
        # row used to say 15 s and be followed by 300 s of silence.
        pm._heartbeat = lambda s, t, wired_down=None, settled=True, first=False, \
            transitions=None, next_sleep_s=None: seen.append(
                (s, t, wired_down, settled, first, transitions, next_sleep_s))
        pm.time.sleep = _fake_sleep
        try:
            pm.run()
        except _Stop:
            pass
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)
        pm.time.sleep = real_sleep

    check("run loop: the heartbeat was actually called", len(seen) == 1)
    s, t, wd, settled, first, trans, nxt = seen[0]
    check("run loop: it received this cycle's summary", s == summ)
    check("run loop: it received the trunk status from _trunk_check",
          t == "Registered")
    check("run loop: it was told which wired ports were down", wd == ["13"])
    # v0.72.0 — the first cycle of a fresh run is a WARM-UP cycle, and the record
    # must say so. Restart convergence used to be indistinguishable from a fault:
    # the row claimed the steady 300 s cadence while the loop was sleeping 15 s.
    check("run loop: the first cycle is flagged as the poller's own first",
          first is True)
    check("run loop: the first cycle is reported as warm-up, not steady",
          settled is False)
    # The heartbeat must be HANDED the transitions, not left to fetch its own.
    # endpoint_transitions() advances a byte watermark over asterisk.log, so two
    # callers in one cycle means the second sees an empty list -- and the alert
    # and the record would then disagree about what happened.
    check("run loop: the cycle's transitions are passed down, not re-fetched",
          trans is not None)
    check("run loop: the row records the sleep the loop then actually took",
          len(slept) == 1 and nxt == slept[0])


def test_an_ami_down_cycle_writes_null_wired_down_through_the_run_loop() -> None:
    """★ 2026-10-14: the first row after the v0.110.1 restart read
    `ami: unreachable, reachable: null, wired_down: []`, and the rows 15 s and
    30 s later named all eight wired ports down. `[]` is the field's positive
    "nothing is down", made on a cycle that measured nothing.

    Two conversions produced it: run() built the list from `phones or []`, and
    _heartbeat() wrote `list(wired_down or [])`. Fixing either alone leaves the
    other, so this drives the REAL loop into the REAL heartbeat for three
    cycles (AMI down, one port down, all up) and reads the rows back."""
    wired = ["11", "12", "13"]

    def _phone(ext, up):
        return {"ext": ext, "name": ext, "status": "Avail" if up else "Unavail",
                "rtt_ms": 2.5 if up else None, "reachable": up, "registered": True}

    cycles = [None,
              [_phone("11", True), _phone("12", True), _phone("13", False)],
              [_phone("11", True), _phone("12", True), _phone("13", True)]]
    n = {"poll": 0}

    def _poll(names, w, measured, _ever=None):
        phones = cycles[min(n["poll"], len(cycles) - 1)]
        n["poll"] += 1
        if phones is None:
            return None, None                        # what poll_once returns on an AMI failure
        return phones, pm.summarize(phones, w, measured, _ever)

    class _Stop(Exception):
        pass

    def _sleep(_s):
        if n["poll"] >= len(cycles):
            raise _Stop()

    published, handed = [], []
    d = tempfile.mkdtemp()
    names = ("_load_options", "room_names", "wired_exts", "poll_once", "_append_history",
             "_publish", "trunk_enabled", "_scrub_share_log", "load_ever_registered",
             "save_ever_registered", "HEARTBEAT_PATH", "ENDPOINT_LOG_PATH",
             "_transition_offset", "_last_heartbeat_mono", "_heartbeat")
    saved = {k: getattr(pm, k) for k in names}
    real_sleep = pm.time.sleep
    real_heartbeat = pm._heartbeat

    def _recording_heartbeat(*a, **k):
        # Pass straight through to the real writer; only note what run() handed it.
        handed.append(k.get("wired_down", "<not passed>"))
        return real_heartbeat(*a, **k)
    try:
        pm._heartbeat = _recording_heartbeat
        pm._load_options = lambda: {"link_health_alerts": False}
        pm.room_names = lambda o: {e: e for e in wired}
        pm.wired_exts = lambda o: list(wired)
        pm.poll_once = _poll
        pm._append_history = lambda p: None
        pm._publish = lambda p, s: published.append(p)
        pm.trunk_enabled = lambda o: False
        pm._scrub_share_log = lambda st: None
        pm.load_ever_registered = lambda path=None: set()
        pm.save_ever_registered = lambda exts, path=None: True
        pm.HEARTBEAT_PATH = os.path.join(d, "heartbeat.jsonl")
        pm.ENDPOINT_LOG_PATH = os.path.join(d, "absent.log")
        pm._transition_offset = None
        pm._last_heartbeat_mono = None
        pm.time.sleep = _sleep
        try:
            pm.run()
        except _Stop:
            pass
        rows = [json.loads(l) for l in open(pm.HEARTBEAT_PATH) if l.strip()]
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)
        pm.time.sleep = real_sleep
        shutil.rmtree(d, ignore_errors=True)

    check("ami-down loop: one row per cycle", len(rows) == 3)
    down, partial, healthy = rows
    check("ami-down loop: the first row is the AMI-down one",
          down.get("ami") == "unreachable" and down["reachable"] is None)
    check("ami-down loop: nothing was published on it", len(published) == 2)
    check("ami-down loop: run() hands the heartbeat None, not [] (first conversion)",
          handed[0] is None)
    check("ami-down loop: wired_down is present and null, not [] (second conversion)",
          "wired_down" in down and down["wired_down"] is None)
    check("ami-down loop: down is present and null as well",
          "down" in down and down["down"] is None)
    check("ami-down loop: a measured cycle still names the port that is down",
          partial["wired_down"] == ["13"] and partial["down"] == ["13"])
    check("ami-down loop: a measured healthy cycle still says [] (nothing down)",
          healthy["wired_down"] == [] and healthy["down"] == [])


def test_transitions_recover_what_the_poll_slept_through(tmp_path) -> None:
    """A 300 s poll cannot see an outage that starts and ends between samples.

    On 2026-09-01 all eight wired extensions went Unreachable 01:00:07 ->
    01:02:06 MST, and the heartbeat records at 07:58:47Z and 08:03:47Z bracket it
    reading `reachable: 9` on BOTH sides. The surface built to catch exactly that
    published an unbroken all-clear across it -- a 300 s point-sample has a duty
    cycle near 0.3%.

    Asterisk wrote every transition down as it happened, so the poller does not
    need to have been awake; it only needs to read what it slept through."""
    log = tmp_path / "asterisk.log"
    # Seed with a REAL prior transition. A fixture whose history contains no
    # transition cannot detect a reader that replays history -- the mutant
    # survived on exactly that weakness.
    log.write_text(
        "[Aug 30 09:00:00] VERBOSE[308] res_pjsip/pjsip_configuration.c: "
        "Endpoint 99 is now Unreachable\n"
        "[Sep  1 00:00:00] VERBOSE[1] pbx.c: Asterisk Ready.\n")

    real = pm.ENDPOINT_LOG_PATH
    pm.ENDPOINT_LOG_PATH = str(log)
    pm._transition_offset = None
    try:
        # First call establishes the watermark at "now" -- history must NOT be
        # replayed as if it just happened.
        check("transitions: the first call replays no history "
              "(the seeded ext 99 transition must NOT appear)",
              pm.endpoint_transitions() == [])

        # Now the exact outage, written while the poller was asleep.
        with open(log, "a") as fh:
            for e in ("11", "12", "13", "14", "15", "16", "17", "18"):
                fh.write(f"[Sep  1 01:00:0{e[-1]}] VERBOSE[308] "
                         f"res_pjsip/pjsip_configuration.c: Endpoint {e} is now Unreachable\n")
                fh.write(f"[Sep  1 01:00:0{e[-1]}] VERBOSE[308] "
                         f"res_pjsip/pjsip_options.c: Contact {e}/sip:{e}@x is now Unreachable.  RTT: 0.000 msec\n")
            for e in ("11", "12", "13", "14", "15", "16", "17", "18"):
                fh.write(f"[Sep  1 01:01:30] VERBOSE[308] "
                         f"res_pjsip/pjsip_configuration.c: Endpoint {e} is now Reachable\n")

        t = pm.endpoint_transitions()
        check("transitions: the whole outage is recovered", len(t) == 16)
        down = sorted({x["ext"] for x in t if x["state"] == "Unreachable"})
        check("transitions: every wired port is named",
              down == ["11", "12", "13", "14", "15", "16", "17", "18"])
        check("transitions: the recovery is recorded too",
              len([x for x in t if x["state"] == "Reachable"]) == 8)
        # Only the Endpoint lines count -- the Contact lines would double it.
        check("transitions: Contact lines are not double-counted", len(t) == 16)

        # A quiet interval must report nothing, so an empty list is meaningful.
        check("transitions: nothing new -> empty", pm.endpoint_transitions() == [])

        # The cap truncates the log; the reader must not go backwards forever.
        log.write_text("[Sep  1 02:00:00] VERBOSE[308] "
                       "res_pjsip/pjsip_configuration.c: Endpoint 19 is now Unreachable\n")
        t2 = pm.endpoint_transitions()
        check("transitions: a trimmed log is handled, not skipped",
              [x["ext"] for x in t2] == ["19"])
    finally:
        pm.ENDPOINT_LOG_PATH = real
        pm._transition_offset = None

    # And a missing log must never break the poll.
    pm.ENDPOINT_LOG_PATH = "/nonexistent/asterisk.log"
    pm._transition_offset = None
    try:
        check("transitions: a missing log yields [] rather than raising",
              pm.endpoint_transitions() == [])
    finally:
        pm.ENDPOINT_LOG_PATH = real
        pm._transition_offset = None


def test_transitions_read_the_v0107_timestamp(tmp_path) -> None:
    """v0.107.0 stamps lines "[2026-10-01 01:00:17.289 -0700]". The reader keys on
    the message, never on the date, so the new stamp must change nothing."""
    log = tmp_path / "asterisk.log"
    log.write_text("[2026-10-01 00:59:00.000 -0700] VERBOSE[1] pbx.c: Asterisk Ready.\n")
    real = pm.ENDPOINT_LOG_PATH
    pm.ENDPOINT_LOG_PATH = str(log)
    pm._transition_offset = None
    try:
        check("transitions (new stamp): the first call sets the watermark",
              pm.endpoint_transitions() == [])
        with open(log, "a") as fh:
            fh.write("[2026-10-01 01:00:17.289 -0700] VERBOSE[322] "
                     "res_pjsip/pjsip_configuration.c: Endpoint 11 is now Unreachable\n")
            fh.write("[2026-10-01 01:00:17.289 -0700] VERBOSE[322] "
                     "res_pjsip/pjsip_options.c: Contact 11/sip:11@x is now Unreachable.  RTT: 0.000 msec\n")
            fh.write("[2026-10-01 01:01:14.326 -0700] VERBOSE[628] res_pjsip_registrar.c: "
                     "Removed contact 'sip:11@x' from AOR '11' due to request\n")
            fh.write("[2026-10-01 01:01:14.328 -0700] VERBOSE[322] "
                     "res_pjsip/pjsip_configuration.c: Endpoint 11 is now Reachable\n")
        t = pm.endpoint_transitions()
        check("transitions (new stamp): the drop and the recovery, nothing else",
              [(x["ext"], x["state"]) for x in t] == [("11", "Unreachable"), ("11", "Reachable")])
    finally:
        pm.ENDPOINT_LOG_PATH = real
        pm._transition_offset = None


def test_heartbeat_carries_the_transitions(tmp_path) -> None:
    """The heartbeat must SAY that it spanned an outage.

    Without this the record is a bare point-sample: 'everything was up when I
    looked', which is exactly what read all-clear across a real 119 s blackout."""
    import json as _json
    log = tmp_path / "a.log"
    log.write_text("start\n")
    hb = tmp_path / "hb.jsonl"
    real_log, real_hb = pm.ENDPOINT_LOG_PATH, pm.HEARTBEAT_PATH
    pm.ENDPOINT_LOG_PATH, pm.HEARTBEAT_PATH = str(log), str(hb)
    pm._transition_offset = None
    try:
        pm.endpoint_transitions()                     # set the watermark
        with open(log, "a") as fh:
            # Two DIFFERENT extensions: 13 went down, 14 only came back. Using
            # one ext for both states makes the Unreachable filter untestable --
            # the mutant that dropped it survived on that.
            fh.write("[Sep  1 01:00:07] VERBOSE[308] res_pjsip/pjsip_configuration.c: "
                     "Endpoint 13 is now Unreachable\n")
            fh.write("[Sep  1 01:01:30] VERBOSE[308] res_pjsip/pjsip_configuration.c: "
                     "Endpoint 14 is now Reachable\n")
        summ = pm.summarize([{"ext": "13", "name": "A", "status": "Avail",
                              "rtt_ms": 2.4, "reachable": True, "registered": True}])
        pm._heartbeat(summ, "Registered")
        rec = _json.loads(hb.read_text().splitlines()[-1])
        check("heartbeat: reports the transitions it slept through",
              len(rec.get("transitions", [])) == 2)
        check("heartbeat: names ONLY what went unreachable, not what recovered",
              rec.get("went_unreachable") == ["13"])
        # A clean cycle must NOT carry the keys, so their presence is a signal.
        pm._heartbeat(summ, "Registered")
        rec2 = _json.loads(hb.read_text().splitlines()[-1])
        check("heartbeat: a quiet cycle omits the keys entirely",
              "transitions" not in rec2 and "went_unreachable" not in rec2)
    finally:
        pm.ENDPOINT_LOG_PATH, pm.HEARTBEAT_PATH = real_log, real_hb
        pm._transition_offset = None


# ── v0.72.0: the heartbeat describes the cycle it actually ran ───────────────
#
# Four defects, one record. Reading the live file, an auditor could not tell
# restart convergence from an outage, could not learn WHICH phone was missing
# from an 8-of-10 row, and was told a 300 s cadence on rows that were 15 s apart.
# The denominator was 10 forever because ext 20 has never registered in the
# lifetime of the system, so a healthy fleet read "9 of 10" indefinitely.

def _hb_phones(**over):
    """Eight wired + the cordless + the never-registered softphone — the real plant."""
    rows = [{"ext": e, "name": e, "status": "Avail", "rtt_ms": 2.5,
             "reachable": True, "registered": True} for e in
            ("11", "12", "13", "14", "15", "16", "17", "18")]
    rows.append({"ext": "19", "name": "Cordless", "status": "Avail", "rtt_ms": 266.0,
                 "reachable": True, "registered": True})
    rows.append({"ext": "20", "name": "iPhone", "status": "Unregistered", "rtt_ms": None,
                 "reachable": False, "registered": False})
    rows.extend(over.get("extra", []))
    return rows


def test_the_denominator_counts_phones_that_actually_register() -> None:
    """A fleet where every real phone is up must not read "9 of 10" forever."""
    summ = pm.summarize(_hb_phones(), wired_exts=["11","12","13","14","15","16","17","18"])
    check("expected counts only phones that register", summ["expected"] == 9)
    check("total still counts every configured room", summ["total"] == 10)
    check("the never-registered ext is named", summ["never_registered_exts"] == ["20"])

    # THE CASE THE `| measured_before` TERM EXISTS FOR: a cordless that drops off
    # WiFi must STAY in the denominator. Without it a vanishing phone shrinks the
    # target it is measured against and a real outage reads as full health.
    dropped = [p.copy() for p in _hb_phones()]
    for p in dropped:
        if p["ext"] == "19":
            p.update(registered=False, reachable=False, status="Unregistered")
    s2 = pm.summarize(dropped, wired_exts=["11","12","13","14","15","16","17","18"],
                      measured_before={"19"})
    check("a phone measured earlier stays in the denominator (8 of 9, not 8 of 8)",
          s2["reachable"] == 8 and s2["expected"] == 9)


def test_the_heartbeat_names_every_endpoint_it_counts(tmp_path) -> None:
    """The four live 8/10 rows carried `wired_down: []` — they said one phone was
    missing and refused to say which, because the cordless is not wired."""
    phones = [p.copy() for p in _hb_phones()]
    for p in phones:
        if p["ext"] == "19":
            p.update(reachable=False, status="Unavail", rtt_ms=None)
    summ = pm.summarize(phones, wired_exts=["11","12","13","14","15","16","17","18"])
    saved, pm.HEARTBEAT_PATH = pm.HEARTBEAT_PATH, str(tmp_path / "hb.jsonl")
    try:
        pm._heartbeat(summ, "Registered", wired_down=[])
        rec = json.loads(open(pm.HEARTBEAT_PATH).read().strip().split("\n")[-1])
    finally:
        pm.HEARTBEAT_PATH = saved
    check("the down list names the cordless the wired list cannot", rec["down"] == ["19"])
    check("reachable + down accounts for every expected phone",
          rec["reachable"] + len(rec["down"]) == rec["expected"])


def test_the_wired_figures_survive_the_fleet_max_rollup(tmp_path) -> None:
    """`worst_rtt_ms` is a fleet MAX, and on this plant that is almost always the
    WiFi cordless in power-save (~266 ms idle) — which says nothing about the
    eight wired ports sitting at 2.5 ms. The fixture must therefore keep the
    cordless REACHABLE and slow, or the two figures coincide and the assertion
    proves nothing."""
    summ = pm.summarize(_hb_phones(), wired_exts=["11","12","13","14","15","16","17","18"])
    saved, pm.HEARTBEAT_PATH = pm.HEARTBEAT_PATH, str(tmp_path / "hb.jsonl")
    try:
        pm._heartbeat(summ, "Registered", wired_down=[])
        rec = json.loads(open(pm.HEARTBEAT_PATH).read().strip().split("\n")[-1])
    finally:
        pm.HEARTBEAT_PATH = saved
    check("the fleet max is the cordless, not a wired port",
          rec["worst_rtt_ms"] == 266.0 and rec["worst_ext"] == "19")
    check("the wired median is carried and is NOT the fleet max",
          rec["wired_median_rtt_ms"] == 2.5 and rec["wired_median_rtt_ms"] != rec["worst_rtt_ms"])
    check("the wired count is carried", rec["wired_count"] == 8)


def test_the_heartbeat_reports_the_cadence_it_will_actually_sleep(tmp_path) -> None:
    saved, pm.HEARTBEAT_PATH = pm.HEARTBEAT_PATH, str(tmp_path / "hb.jsonl")
    saved_mono = pm._last_heartbeat_mono
    try:
        pm._last_heartbeat_mono = None          # explicit: this must not depend on test order
        pm._heartbeat(None, "Registered", settled=False, first=True)
        pm._heartbeat(None, "Registered", settled=True)
        rows = [json.loads(l) for l in open(pm.HEARTBEAT_PATH) if l.strip()]
    finally:
        pm.HEARTBEAT_PATH = saved
        pm._last_heartbeat_mono = saved_mono
    warm, steady = rows[0], rows[1]
    check("a warm-up cycle reports the warm-up cadence, not the configured one",
          warm["interval_s"] == pm.WARMUP_DELAY and warm["settled"] is False)
    check("a warm-up cycle names its phase", warm["phase"] == "warmup")
    check("a settled cycle reports the real poll interval",
          steady["interval_s"] >= 30 and steady["settled"] is True)
    check("the poller's own first cycle says so", warm.get("poller_started") is True)
    check("later cycles do not claim to be the first", "poller_started" not in steady)
    check("the first record of a process has no previous to measure from",
          warm["since_prev_s"] is None)
    check("elapsed time is MEASURED, not copied from the configured interval",
          isinstance(steady["since_prev_s"], int)
          and steady["since_prev_s"] != steady["interval_s"])


# --------------------------------------------------------------------------- #
# v0.77.0 — F10/F11/F14: the outage every monitor read as healthy.
# --------------------------------------------------------------------------- #
def test_a_fleet_wide_drop_between_samples_is_detected() -> None:
    """2026-09-01 01:00:07 MST — all eight wired FXS ports, gone in fifty seconds.

    asterisk.log lines 525-540: `Endpoint 14 is now Unreachable` at 01:00:07,
    then 15, 12, 11, 13, 18, 16, and 17 at 01:00:57 — every port on the GXW4216,
    each with `RTT: 0.000 msec`. Recovery ran 01:01:13 through 01:02:06, the
    first ports coming back at RTT 1484 ms.

    For 119 seconds not one antique phone in the house could be reached. It fell
    entirely inside a single 300 s poll gap, so both surrounding samples read 9
    of 10 reachable and every monitor in the system reported healthy across it.

    `endpoint_transitions()` was written for this event and cites it by name.
    It has been writing `went_unreachable` into the heartbeat since v0.68.0 —
    where nothing read it. A detector wired to no consumer is indistinguishable
    from a detector that was never built.
    """
    summ = {"total": 10, "reachable": 9, "unreachable": 1,
            "unreachable_exts": ["20"]}
    went = ["11", "12", "13", "14", "15", "16", "17", "18"]
    check("mass-drop: eight of ten dropping at once IS a fleet outage",
          pm.is_mass_drop(went, summ) is True)
    # The point sample taken after recovery is the one the old detector saw.
    check("mass-drop: precondition — the point sample reads HEALTHY",
          pm.is_mass_outage(summ) is False)


def test_the_mass_drop_threshold_matches_the_point_sample_one() -> None:
    """One rule, two inputs. A drop that would not be an outage `now` is not one
    between samples either — otherwise the two detectors disagree about the same
    fleet and whichever fires first defines the truth."""
    summ = {"total": 10, "reachable": 10, "unreachable": 0}
    check("mass-drop: one handset napping is not a fleet event",
          pm.is_mass_drop(["19"], summ) is False)
    check("mass-drop: two ports is still not half the fleet",
          pm.is_mass_drop(["11", "12"], summ) is False)
    check("mass-drop: half the fleet is",
          pm.is_mass_drop(["11", "12", "13", "14", "15"], summ) is True)
    check("mass-drop: nothing dropped is never an event",
          pm.is_mass_drop([], summ) is False)
    check("mass-drop: an unknown fleet size cannot be judged",
          pm.is_mass_drop(["11", "12", "13", "14", "15"], None) is False)
    # The thresholds must agree: same count, same verdict, whichever way it came.
    for n in range(0, 11):
        exts = [str(10 + i) for i in range(n)]
        pt = pm.is_mass_outage({"total": 10, "unreachable": n})
        tr = pm.is_mass_drop(exts, {"total": 10, "unreachable": 0})
        check(f"mass-drop: the two detectors agree at n={n}", pt == tr)


# The two times the between-samples card fired with the phones still down at the
# sample, read from /share/switchboard/heartbeat.jsonl (counts and exts only).
_WIRED8 = ["11", "12", "13", "14", "15", "16", "17", "18"]
_ALL9 = _WIRED8 + ["19"]
_HEALTHY = {"total": 10, "reachable": 9, "unreachable": 1, "unreachable_exts": ["20"],
            "never_registered_exts": ["20"]}
# 2026-11-02T08:01:00Z: the weekly GXW reboot sampled mid-reboot; 08:06:00Z all back.
_GXW_REBOOT = {"total": 10, "reachable": 1, "unreachable": 9, "unreachable_exts": _WIRED8 + ["20"],
               "never_registered_exts": ["20"]}
# 2026-11-08T02:06:52Z: a router reboot after a host reboot; 02:11:52Z all back.
_ROUTER_REBOOT = {"total": 10, "reachable": 0, "unreachable": 10, "unreachable_exts": _ALL9 + ["20"],
                  "never_registered_exts": ["20"]}


def _cards(went, summ, st, settled=True, now=1000.0):
    return pm.mass_drop_reports(went, summ, st, settled, now)


def test_a_drop_still_showing_in_the_sample_is_posted_as_down_then_updated() -> None:
    """★ The card said "came back ... the phones are up now" while the very sample
    it was judged on showed them down. Both real events now: a true card at the
    first sample, replaced under the same id at the second."""
    for name, down, went in (("11-02 GXW reboot", _GXW_REBOOT, _WIRED8),
                             ("11-07 router reboot", _ROUTER_REBOOT, _ALL9)):
        st = {"cycles": 1, "alerted": False}   # outage_transition ran: 1st down sample
        first = _cards(went, down, st, now=1794103612.0)
        check(f"{name}: one card at once, of kind 'down'",
              [c["kind"] for c in first] == ["down"])
        check(f"{name}: it names every dropped phone as still down",
              first and first[0]["down"] == sorted(went))
        check(f"{name}: it stays open for the next sample", "drop_card" in st)
        st.update(cycles=0)                    # the next sample: all back
        second = _cards([], _HEALTHY, st, now=1794103912.0)
        check(f"{name}: the next sample updates it under the SAME id",
              [c["kind"] for c in second] == ["update"]
              and second[0]["nid"] == first[0]["nid"] and second[0]["still"] == [])
        check(f"{name}: and closes it", "drop_card" not in st)


def test_a_partial_recovery_is_never_called_healed() -> None:
    """The review's case: all 8 wired drop, 5 come back, the sample shows 15, 17,
    18 down (with ext 20, 4 < 5: below the fleet threshold). Judged per fleet it
    read as healed; judged per phone it is not."""
    tail = {"total": 10, "reachable": 6, "unreachable": 4,
            "unreachable_exts": ["15", "17", "18", "20"]}
    st = {"cycles": 0, "alerted": False}
    out = _cards(_WIRED8, tail, st)
    check("partial: not the healed card", [c["kind"] for c in out] == ["down"])
    check("partial: names only the phones still down", out and out[0]["down"] == ["15", "17", "18"])
    title, msg = pm.mass_drop_card(out[0], tail, 1300.0)
    check("partial: no 'up now', no 'not a current outage'",
          "up now" not in msg and "not a current outage" not in msg)
    check("partial: no promise of an outage alert the threshold will not give",
          "alert follows" not in msg)
    check("partial: the text names who was still down, not all eight",
          "3 of them were still unreachable" in msg and "(exts 15, 17, 18)" in msg)
    st.update(cycles=0)
    upd = _cards([], tail, st, now=1300.0)     # a stuck port: same three still down
    check("stuck: updated at the next sample, naming who is still down",
          [c["kind"] for c in upd] == ["update"] and upd[0]["still"] == ["15", "17", "18"])
    _t, umsg = pm.mass_drop_card(upd[0], tail, 1300.0)
    check("stuck: the update does not call it over", "not a current outage" not in umsg
          and "15, 17, 18" in umsg)


def test_an_open_card_belongs_to_the_outage_alert_if_that_fires() -> None:
    st = {"cycles": 1, "alerted": False}
    _cards(_ALL9, _ROUTER_REBOOT, st)
    st.update(cycles=2, alerted=True)          # 2nd down sample: the outage alert fired
    check("still down: no second mass-drop card beside the outage alert",
          _cards([], _ROUTER_REBOOT, st) == [])
    check("still down: the open card is closed, not updated later", "drop_card" not in st)
    st = {"cycles": 1, "alerted": False}
    _cards(_ALL9, _ROUTER_REBOOT, st)
    st.update(cycles=2)                        # still a fleet outage, alert not yet met
    check("still down, not yet alerted: the card stays open",
          _cards([], _ROUTER_REBOOT, st) == [] and "drop_card" in st)


def test_a_second_drop_while_a_card_is_open_leaves_neither_card_stale() -> None:
    """The harness's orphan: card A open below the threshold, a second drop B on a
    fleet-outage sample (A held), then a healthy sample: both must be updated."""
    a_tail = {"total": 10, "reachable": 6, "unreachable": 4,
              "unreachable_exts": ["15", "17", "18", "20"], "never_registered_exts": ["20"]}
    big = {"total": 10, "reachable": 1, "unreachable": 9,
           "unreachable_exts": _WIRED8 + ["20"], "never_registered_exts": ["20"]}
    st = {"cycles": 0, "alerted": False}
    a = _cards(_WIRED8, a_tail, st, now=1000.0)
    st.update(cycles=1)
    b = _cards(["11", "12", "13", "14", "16"], big, st, now=1300.0)
    check("orphan: A held through the outage sample, B posted", [c["kind"] for c in b] == ["down"])
    st.update(cycles=0)
    upd = _cards([], _HEALTHY, st, now=1600.0)
    check("orphan: BOTH open cards get their update, each under its own id",
          sorted(c["nid"] for c in upd) == sorted([a[0]["nid"], b[0]["nid"]])
          and all(c["kind"] == "update" and c["still"] == [] for c in upd))


def test_a_cycle_with_no_sample_keeps_the_open_card() -> None:
    st = {"cycles": 1, "alerted": False}
    first = _cards(_ALL9, _ROUTER_REBOOT, st)
    check("no sample: nothing judged", _cards([], None, st) == [])
    check("no sample: the card stays open", "drop_card" in st)
    st.update(cycles=0)
    upd = _cards([], _HEALTHY, st, now=1600.0)
    check("no sample: updated once a sample shows the fleet back",
          [c["kind"] for c in upd] == ["update"] and upd[0]["nid"] == first[0]["nid"])


def test_a_drop_that_healed_before_the_sample_is_still_reported_at_once() -> None:
    st = {"cycles": 0, "alerted": False}
    out = _cards(_WIRED8, _HEALTHY, st)
    check("healed: sent at once as the 'briefly' card", [c["kind"] for c in out] == ["healed"])
    check("healed: the 8 wired ports with the cordless up is not 'all phones'",
          out and out[0]["all"] is False)
    every = _cards(_ALL9, _HEALTHY, {"cycles": 0, "alerted": False})
    check("healed: every registered phone (ext 20 never registered) is 'all phones'",
          every and every[0]["all"] is True)
    check("healed: nothing left open", "drop_card" not in st)
    check("not settled: nothing", _cards(_WIRED8, _ROUTER_REBOOT, {"cycles": 0}, settled=False) == [])
    st2 = {"cycles": 3, "alerted": True}
    check("outage already alerted: a new drop is not reported again",
          _cards(_ALL9, _ROUTER_REBOOT, st2) == [] and "drop_card" not in st2)
    # The cycle the outage alert clears is judged like any other: a mass drop
    # counted there is a real second drop (recovering phones log only Reachable
    # lines), and its card is true.
    redrop = _cards(_ALL9, _HEALTHY, {"cycles": 0, "alerted": False})
    check("the clearing cycle: a real second drop is still reported",
          [c["kind"] for c in redrop] == ["healed"])


def test_each_card_says_only_what_is_true_when_it_is_sent() -> None:
    t1, t2 = 1794103612.0, 1794103912.0
    hhmm = lambda ts: time.strftime("%H:%M", time.localtime(ts))  # noqa: E731
    base = {"nid": "n", "exts": _ALL9, "at": t1}
    down = {**base, "kind": "down", "down": _ALL9, "still": _ALL9}
    title, msg = pm.mass_drop_card(down, _ROUTER_REBOOT, t1)
    check("down card: says they were still unreachable at this check",
          title == "Switchboard: phones dropped"
          and f"all were still unreachable at the {hhmm(t1)} health check" in msg)
    check("down card: promises the outage alert only when the threshold is met",
          "alert follows" in msg)
    check("down card: never claims a recovery", "up now" not in msg and "came back" not in msg)
    upd = {**base, "kind": "update", "down": _ALL9, "still": []}
    _t, umsg = pm.mass_drop_card(upd, _HEALTHY, t2)
    check("update, all back: both check times and the stakes",
          f"By the {hhmm(t2)} check all were reachable again" in umsg and "911" in umsg)
    healed = {**base, "kind": "healed", "exts": _WIRED8, "down": [], "still": [], "all": False}
    title_b, brief = pm.mass_drop_card(healed, _HEALTHY, t2)
    check("healed card, the cordless stayed up: not 'all', not 'nothing was reachable'",
          title_b == "Switchboard: phones dropped briefly" and "up now" in brief
          and "Nothing was reachable" not in brief and "on them would have failed" in brief)
    every = {**healed, "exts": _ALL9, "all": True}
    title_all, all_msg = pm.mass_drop_card(every, _HEALTHY, t2)
    check("healed card, every registered phone: 'all' and 'nothing was reachable'",
          title_all == "Switchboard: all phones dropped briefly" and "Nothing was reachable" in all_msg
          and all_msg.endswith("not a current outage."))
    _t, on_outage = pm.mass_drop_card(every, _ROUTER_REBOOT, t2)
    check("healed card on a fleet-outage sample: no 'not a current outage'",
          "not a current outage" not in on_outage)
    one = {**base, "kind": "down", "exts": _WIRED8, "down": ["15"], "still": ["15"]}
    _t, one_msg = pm.mass_drop_card(one, _HEALTHY, t1)
    check("one phone: singular, and the promise allows for the outage alert",
          "1 of them was still unreachable" in one_msg
          and "updated at a later check, unless a 'phones unreachable' alert takes over" in one_msg)
    worst = {**base, "kind": "update", "down": ["15", "16", "17", "18"], "still": ["15", "17", "18"]}
    longest = max(len(pm.mass_drop_card(c, _ROUTER_REBOOT, t2)[1]) for c in (down, upd, healed, worst))
    # notify_retry adds a ~95-character "Sent late" note inside a 500 limit.
    check("every card leaves room for a late note", longest <= 400)


# The host kernel's boot id as run() reads it (BOOT_ID_PATH): one boot, and
# the next one after a host reboot. Synthetic values, as in test_devhealth.
_BOOT_A = "11111111-1111-4111-8111-111111111111"
_BOOT_B = "22222222-2222-4222-8222-222222222222"


class _Killed(BaseException):
    """The add-on stopped here (v0.130.9): raised from a fake Home Assistant's
    answer. Not an Exception, so no handler in the poller sees it: nothing
    after it in that process runs, as in a real stop."""


def _calls_in(ami, now, reloads=None) -> None:
    """Give a fake ami the two calls that match the provider's calls. `now()` is
    what this check finds: "matched"; "missing" (the identify is not loaded, and
    a reload's lookup fails too); "back" (not loaded, and a reload loads it);
    "slow" (a reload does not answer); "unread" (AMI does not say); "unread
    after" (not loaded, and AMI does not say after the reload); "broken" (ami
    raises). Each reload is noted in the list `reloads`."""
    reloads = [] if reloads is None else reloads
    since = {}                          # what `now` was at the last reload

    def _matched(endpoint):
        assert endpoint == "trunk"
        what, again = now(), since.pop("reload", False)
        if what == "broken":
            raise RuntimeError("ami")
        if what == "unread" or (again and what == "unread after"):
            return None
        return what == "matched" or (again and what == "back")

    def _reload():
        reloads.append(1)
        since["reload"] = now() != "slow"
        return since["reload"]
    ami.calls_matched, ami.reload_identifies = _matched, _reload


def _drive_samples(samples, alerts=True, target=None, pushes=None, state_path=None,
                   push_ok=True, notify_ok=True, retry=None, mod=None, boot=_BOOT_A,
                   trunk=None, trunk_path=None, calls=None, line_opts=None):
    """run() over len(samples) cycles with the REAL outage_transition. Each sample
    is (summ, transitions); cycle 0 is warm-up. A summ of None is a cycle with
    no sample (AMI down); one of _Killed stops the process as it takes that
    sample. Returns (title, message) posts.

    `target` sets the wakeup_push_target option. `pushes`, a list, gives the
    fake ha_client a push() that records (title, message, kwargs) and returns
    `push_ok`; without it the fake has no push at all, as every older fake.
    `notify_ok` is what the fake's notify() answers (each post is recorded
    either way); a function is asked with the post's number, from 1, and None
    is a post sent and not answered (v0.130.5). `push_ok` likewise. `retry`,
    a notify_retry module, is what the poller imports by that name for this
    run (False: no such module, so nothing is kept); without it the import
    resolves as it otherwise would. `state_path` is the outage latch file; by default each call gets a
    fresh one, so one test's outage never reaches the next test's run().
    `mod` is the poller to run (default `pm`; a restart can run a fresh copy,
    _process). `boot` is the host's boot id the run reads (the content of its
    boot id file; None: no such file). The default is one boot for every run,
    so a restart is an add-on restart unless a run says otherwise.
    `trunk`, a list, has the outside line watched: the registration status in
    each cycle (None: AMI does not answer), read by the real _trunk_check;
    without it no line is watched. `calls` is what each cycle finds of its calls
    (see _calls_in; by default matched in each), and `line_opts` are options of
    the line besides `enabled: true`, or instead of it.
    `trunk_path` is the outside line's latch file, by default a fresh one each
    call. A `notify_ok` or `push_ok` function
    that raises _Killed stops the process there, its post recorded."""
    import types
    pm = mod or globals()["pm"]
    notes = []
    ha = types.ModuleType("ha_client")
    def _answer(ok, k):
        return ok(k) if isinstance(ok, types.FunctionType) else ok
    ha.notify = lambda msg, **kw: (notes.append((kw.get("title", ""), msg))
                                   or _answer(notify_ok, len(notes)))
    ha.set_state = lambda *a, **k: True
    if pushes is not None:
        ha.push = lambda msg, **kw: (pushes.append((kw.get("title", ""), msg, kw))
                                     or _answer(push_ok, len(pushes)))
    opts = {"link_health_alerts": alerts}
    if target is not None:
        opts["wakeup_push_target"] = target
    if trunk is not None:
        opts["trunk"] = {"enabled": True, **(line_opts or {})}

    class _Stop(Exception):
        pass
    n = {"c": 0}

    def _sleep(_):
        n["c"] += 1
        if n["c"] >= len(samples):
            raise _Stop

    def _poll(*a, **k):
        summ = samples[min(n["c"], len(samples) - 1)][0]
        if summ is _Killed:
            raise _Killed
        if summ is None:
            return None, None
        down = set(summ.get("unreachable_exts", []))
        phones = [{"ext": e, "reachable": e not in down, "rtt_ms": 5.0, "name": e} for e in _ALL9]
        return phones, summ

    ami = types.ModuleType("ami")

    def _registrations():
        status = trunk[min(n["c"], len(trunk) - 1)]
        return None if status is None else {pm.TRUNK_REG_NAME: {"status": status}}
    ami.get_registrations_or_none = _registrations
    ami.send_register = lambda _name: True
    _calls_in(ami, lambda: calls[min(n["c"], len(calls) - 1)] if calls else "matched")
    real_ami = sys.modules.get("ami")
    keys = ("_load_options", "room_names", "wired_exts", "poll_once", "_append_history",
            "_publish", "_heartbeat", "endpoint_transitions", "warmup_done",
            "OUTAGE_STATE_PATH", *(["TRUNK_STATE_PATH"] if hasattr(pm, "TRUNK_STATE_PATH")
                                   else []))
    saved = {k: getattr(pm, k) for k in keys}
    real_sleep, real_ha = pm.time.sleep, sys.modules.get("ha_client")
    real_retry = sys.modules.get("notify_retry", "absent")
    real_boot_path = getattr(pm, "BOOT_ID_PATH", None)
    boot_path = os.path.join(tempfile.mkdtemp(prefix="sb-rtpmon-boot-"), "boot_id")
    if boot is not None:
        with open(boot_path, "w", encoding="ascii") as fh:
            fh.write(boot + "\n")                  # as the kernel gives it
    try:
        pm.BOOT_ID_PATH = boot_path
        sys.modules["ha_client"] = ha
        if retry is not None:
            sys.modules["notify_retry"] = retry or None    # False: no such module
        pm.OUTAGE_STATE_PATH = state_path or os.path.join(
            tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
        if "TRUNK_STATE_PATH" in keys:
            pm.TRUNK_STATE_PATH = trunk_path or os.path.join(
                tempfile.mkdtemp(prefix="sb-trunk-"), "trunk-alert.json")
        if trunk is not None:
            sys.modules["ami"] = ami
        pm._load_options = lambda: dict(opts)
        pm.room_names = lambda o: {}
        pm.wired_exts = lambda o: list(_WIRED8)
        pm.poll_once = _poll
        pm._append_history = lambda p: None
        pm._publish = lambda p, s: None
        pm._heartbeat = lambda *a, **k: None
        pm.endpoint_transitions = lambda: samples[min(n["c"], len(samples) - 1)][1]
        pm.warmup_done = lambda *a, **k: True
        pm.time.sleep = _sleep
        try:
            pm.run()
        except (_Stop, _Killed):
            pass
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)
        if trunk is not None:
            if real_ami is None:
                sys.modules.pop("ami", None)
            else:
                sys.modules["ami"] = real_ami
        if real_boot_path is None:
            del pm.BOOT_ID_PATH
        else:
            pm.BOOT_ID_PATH = real_boot_path
        pm.time.sleep = real_sleep
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha
        if retry is not None:
            if real_retry == "absent":
                sys.modules.pop("notify_retry", None)
            else:
                sys.modules["notify_retry"] = real_retry
    return notes


def test_the_real_loop_reports_the_11_07_drop_truthfully() -> None:
    drop = [{"ext": e, "state": "Unreachable"} for e in _ALL9]
    notes = _drive_samples([(_HEALTHY, []), (_ROUTER_REBOOT, drop), (_HEALTHY, [])])
    check("loop: a 'down' card at the drop, then its update",
          [t for t, _m in notes] == ["Switchboard: phones dropped"] * 2)
    first = notes[0][1] if notes else ""
    last = notes[-1][1] if notes else ""
    check("loop: neither claims the drop healed before a sample",
          "up now" not in first and "up now" not in last)
    check("loop: the update says all were back", "all were reachable again" in last)


def test_the_real_loop_leaves_a_lasting_outage_to_the_outage_alert() -> None:
    drop = [{"ext": e, "state": "Unreachable"} for e in _ALL9]
    notes = _drive_samples([(_HEALTHY, []), (_ROUTER_REBOOT, drop), (_ROUTER_REBOOT, [])])
    check("lasting: the down card, then the outage alert, and no update",
          [t for t, _m in notes] == ["Switchboard: phones dropped", "Switchboard: phones unreachable"])
    notes_off = _drive_samples([(_HEALTHY, []), (_ROUTER_REBOOT, drop), (_HEALTHY, [])], alerts=False)
    check("lasting: the opt-out silences every mass-drop card", notes_off == [])


def test_the_real_loop_after_an_outage_judges_the_clearing_cycle_like_any_other() -> None:
    """Recovering phones log only Reachable lines (the 11-07 recovery window: nine
    Reachable, no Unreachable): the clearing cycle raises no card of its own. A
    real second drop in that window is reported, as the old code did.

    Since v0.119.0 the alert clears on the second of two clear samples, and it
    is out until then: a drop in the first window is the alert's, and only the
    window that clears it is judged afresh."""
    drop = [{"ext": e, "state": "Unreachable"} for e in _ALL9]
    back = [{"ext": e, "state": "Reachable"} for e in _ALL9]
    outage = [(_HEALTHY, []), (_ROUTER_REBOOT, drop), (_ROUTER_REBOOT, [])]
    notes = _drive_samples(outage + [(_HEALTHY, back), (_HEALTHY, [])])
    check("clearing: down card, outage alert, recovery, and nothing else",
          [t for t, _m in notes] == ["Switchboard: phones dropped", "Switchboard: phones unreachable",
                                     "Switchboard: phones recovered"])
    redrop = drop + back
    notes2 = _drive_samples(outage + [(_HEALTHY, back), (_HEALTHY, redrop)])
    check("clearing: a real second drop healed by the clearing sample is reported",
          [t for t, _m in notes2][-1:] == ["Switchboard: all phones dropped briefly"]
          and "Switchboard: phones recovered" in [t for t, _m in notes2])
    notes3 = _drive_samples(outage + [(_HEALTHY, back + redrop), (_HEALTHY, [])])
    check("clearing: one in the first clear window, with the alert still out, is the alert's",
          [t for t, _m in notes3] == ["Switchboard: phones dropped", "Switchboard: phones unreachable",
                                      "Switchboard: phones recovered"])


def test_the_log_is_harvested_before_the_sample_that_judges_it() -> None:
    """A drop logged after the sample would count as dropped yet read as
    reachable: the harvest must come first in every cycle."""
    import types
    order = []

    class _Stop(Exception):
        pass
    n = {"c": 0}

    def _sleep(_):
        n["c"] += 1
        if n["c"] >= 2:
            raise _Stop
    ha = types.ModuleType("ha_client")
    ha.notify = lambda *a, **k: True
    ha.set_state = lambda *a, **k: True
    keys = ("_load_options", "room_names", "wired_exts", "poll_once", "_append_history",
            "_publish", "_heartbeat", "trunk_enabled", "endpoint_transitions", "warmup_done")
    saved = {k: getattr(pm, k) for k in keys}
    real_sleep, real_ha = pm.time.sleep, sys.modules.get("ha_client")
    try:
        sys.modules["ha_client"] = ha
        pm._load_options = lambda: {"link_health_alerts": False}
        pm.room_names = lambda o: {}
        pm.wired_exts = lambda o: list(_WIRED8)
        pm.poll_once = lambda *a, **k: (order.append("sample") or
                                        ([{"ext": e, "reachable": True, "rtt_ms": 5.0, "name": e}
                                          for e in _ALL9], _HEALTHY))
        pm._append_history = lambda p: None
        pm._publish = lambda p, s: None
        pm._heartbeat = lambda *a, **k: None
        pm.trunk_enabled = lambda o: False
        pm.endpoint_transitions = lambda: order.append("harvest") or []
        pm.warmup_done = lambda *a, **k: True
        pm.time.sleep = _sleep
        try:
            pm.run()
        except _Stop:
            pass
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)
        pm.time.sleep = real_sleep
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha
    check("order: harvest, then sample, every cycle", order == ["harvest", "sample"] * 2)


def test_the_real_loop_never_calls_a_partial_recovery_healed() -> None:
    drop = [{"ext": e, "state": "Unreachable"} for e in _WIRED8]
    tail = {"total": 10, "reachable": 6, "unreachable": 4,
            "unreachable_exts": ["15", "17", "18", "20"]}
    notes = _drive_samples([(_HEALTHY, []), (tail, drop), (_HEALTHY, [])])
    check("loop partial: no 'briefly' card while three dropped phones are down",
          all(t != "Switchboard: all phones dropped briefly" for t, _m in notes))
    check("loop partial: the update lands when they are back",
          notes and "all were reachable again" in notes[-1][1])


def test_the_detector_actually_reaches_a_notification() -> None:
    """The whole finding, and it must be tested through run().

    `went_unreachable` reached a JSONL file and stopped. A unit test on
    `is_mass_drop` plus one on `_notify_mass_drop` would both have passed in
    v0.76.0 — where the detector existed, the data existed, and nothing joined
    them. The first version of THIS test made that same mistake: it drove run()
    only for the warm-up case and then called the notifier by hand, and a mutant
    that deleted the call site entirely survived it. So the assertion has to be
    that driving the real loop, with the real transitions, produces a real
    notification.
    """
    import types
    phones = [{"ext": e, "reachable": True, "rtt_ms": 5.0, "name": e}
              for e in ("11", "12", "13", "14", "15", "16", "17", "18", "19")]
    summ = {"total": 10, "reachable": 9, "unreachable": 1,
            "unreachable_exts": ["20"]}
    drop = [{"ext": e, "state": "Unreachable"} for e in
            ("11", "12", "13", "14", "15", "16", "17", "18")]
    drop += [{"ext": e, "state": "Reachable"} for e in
             ("11", "12", "13", "14", "15", "16", "17", "18")]

    def _drive(transitions, *, settled_after=1, alerts=True, outage_alerted=False):
        """Run the loop for `settled_after`+1 cycles and return the notifications."""
        notes = []
        ha = types.ModuleType("ha_client")
        ha.notify = lambda msg, **kw: notes.append((msg, kw)) or True
        ha.set_state = lambda *a, **k: True

        class _Stop(Exception):
            pass
        n = {"c": 0}

        def _sleep(_):
            n["c"] += 1
            if n["c"] > settled_after:
                raise _Stop
        keys = ("_load_options", "room_names", "wired_exts", "poll_once",
                "_append_history", "_publish", "_heartbeat", "trunk_enabled",
                "endpoint_transitions", "warmup_done", "outage_transition")
        saved = {k: getattr(pm, k) for k in keys}
        real_sleep, real_ha = pm.time.sleep, sys.modules.get("ha_client")
        try:
            sys.modules["ha_client"] = ha
            pm._load_options = lambda: {"link_health_alerts": alerts}
            pm.room_names = lambda o: {}
            pm.wired_exts = lambda o: ["11", "12", "13", "14", "15",
                                       "16", "17", "18"]
            pm.poll_once = lambda a, b, c, _ever=None: (phones, summ)
            pm._append_history = lambda p: None
            pm._publish = lambda p, s: None
            pm._heartbeat = lambda *a, **k: None
            pm.trunk_enabled = lambda o: False
            pm.endpoint_transitions = lambda: transitions
            # Warm-up ends after the first cycle so the second one is settled.
            pm.warmup_done = lambda *a, **k: True
            # Drive the point-sample latch independently of this detector.
            def _ot(sm, st, settled=True):
                st["alerted"] = outage_alerted
                return ""
            pm.outage_transition = _ot
            pm.time.sleep = _sleep      # ...without this, run() sleeps for real
            try:
                pm.run()
            except _Stop:
                pass
        finally:
            for k, v in saved.items():
                setattr(pm, k, v)
            pm.time.sleep = real_sleep
            if real_ha is None:
                sys.modules.pop("ha_client", None)
            else:
                sys.modules["ha_client"] = real_ha
        return notes

    notes = _drive(drop)
    check("consumer: driving the REAL loop produces a notification", len(notes) >= 1)
    body = notes[0][0] if notes else ""
    check("consumer: which names the extensions that dropped",
          all(e in body for e in ("11", "18")))
    check("consumer: and says the phones are back, so it is not read as current",
          "up now" in body)
    check("consumer: it says what was at stake while it lasted", "911" in body)
    check("consumer: a later event does not overwrite an unread one",
          notes and notes[0][1].get("notification_id", "")
          .startswith("switchboard_mass_drop_"))

    # The controls. Each of these is a way the alert could become noise.
    check("consumer: a quiet cycle raises nothing", _drive([]) == [])
    check("consumer: one handset napping raises nothing",
          _drive([{"ext": "19", "state": "Unreachable"}]) == [])
    check("consumer: the opt-out is honoured", _drive(drop, alerts=False) == [])
    check("consumer: an outage that is STILL down is the point-sample "
          "detector's — this must not double-report it",
          _drive(drop, outage_alerted=True) == [])
    check("consumer: warm-up alone never alerts", _drive(drop, settled_after=0) == [])

    # ★ RECOVERY LINES ARE NOT DROPS, and the difference is not academic: after
    # every add-on restart asterisk.log fills with "Endpoint NN is now
    # Reachable" as the gateway re-registers, with no Unreachable line in the
    # window at all. Counting those would fire a fleet-outage alert on every
    # restart — 19 of them in the six days this audit covers.
    #
    # The first version of this test used the SAME eight extensions for both
    # states, so the set deduped to the same eight either way and a mutant that
    # dropped the state filter survived. The exts have to differ.
    reregistration = [{"ext": e, "state": "Reachable"} for e in
                      ("11", "12", "13", "14", "15", "16", "17", "18")]
    check("consumer: a gateway re-registering is not a fleet drop",
          _drive(reregistration) == [])
    mixed = [{"ext": "19", "state": "Unreachable"}] + reregistration
    check("consumer: one real drop beside eight recoveries is still one drop",
          _drive(mixed) == [])


def test_the_heartbeat_uses_the_transitions_it_was_handed() -> None:
    """One watermark, one reader.

    `endpoint_transitions()` advances a byte offset over asterisk.log, so the
    SECOND caller in a cycle sees nothing. If the heartbeat re-fetches instead of
    using what run() passed it, the alert and the durable record disagree about
    the same cycle — and the record, which is the forensic one, is the one that
    comes up empty.
    """
    import tempfile
    calls = {"n": 0}
    real = pm.endpoint_transitions
    d = tempfile.mkdtemp()
    real_path = pm.HEARTBEAT_PATH
    try:
        pm.HEARTBEAT_PATH = os.path.join(d, "hb.jsonl")

        def _counting():
            calls["n"] += 1
            return [{"ext": "99", "state": "Unreachable"}]
        pm.endpoint_transitions = _counting
        handed = [{"ext": "11", "state": "Unreachable"},
                  {"ext": "12", "state": "Unreachable"}]
        pm._heartbeat({"total": 10, "reachable": 10, "unreachable": 0}, None,
                      transitions=handed)
        rec = json.loads(open(pm.HEARTBEAT_PATH).read().splitlines()[-1])
        check("watermark: endpoint_transitions was NOT called again",
              calls["n"] == 0)
        check("watermark: the record carries what run() harvested",
              rec.get("went_unreachable") == ["11", "12"])
        # ...and a direct caller with nothing to hand it still self-serves.
        pm._heartbeat({"total": 10, "reachable": 10, "unreachable": 0}, None)
        rec2 = json.loads(open(pm.HEARTBEAT_PATH).read().splitlines()[-1])
        check("watermark: a caller with no list still fetches its own",
              calls["n"] == 1 and rec2.get("went_unreachable") == ["99"])
    finally:
        pm.endpoint_transitions = real
        pm.HEARTBEAT_PATH = real_path
        shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------- #
# ★★★ The fleet-health record must be able to say "down".
# --------------------------------------------------------------------------- #
def _fleet(up_exts, all_exts=("11", "12", "13", "14", "15", "16", "17", "18", "19", "20")):
    """A plant where `up_exts` are registered+reachable and the rest are neither
    — which is exactly the state of a freshly restarted Asterisk."""
    return [_ph(e, 2.5 if e in up_exts else None,
                reachable=e in up_exts, registered=e in up_exts)
            for e in all_exts]


def test_a_restarted_fleet_reports_down_instead_of_shrinking_the_denominator() -> None:
    """★★★ THE DEFECT. Measured live: `reachable == expected` in 1316 of 1316
    heartbeat rows carrying the field, and `down == []` in all 1316.

    `never_registered` was "not registered AND not in measured_before", and
    `measured_before` is in-memory and starts empty on every restart. So after a
    restart every endpoint that had not yet re-registered was classed
    never-registered, filtered out of `down`, and SUBTRACTED FROM `expected`.
    The denominator shrank to match the numerator, so the two fields a reader
    compares to spot an outage could not disagree.

    Two whole-fleet blackouts (2026-08-19 and 2026-09-07 — every extension and
    the trunk unreachable) were recorded as "9 reachable, down: []".

    `ever_registered` is durable, so a phone that is not back yet is DOWN.
    """
    phones = _fleet(up_exts=())                       # nothing re-registered yet
    ever = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}   # ext 20 never has

    summ = pm.summarize(phones, ["11", "12", "13", "14", "15", "16", "17", "18"],
                        measured_before=set(), ever_registered=ever)

    assert summ["expected"] == 9, (
        f"expected={summ['expected']} — the denominator shrank to match the "
        f"numerator; an outage cannot be distinguished from health")
    assert summ["reachable"] == 0
    assert summ["reachable"] != summ["expected"], (
        "reachable == expected on a totally dead fleet — this is the defect")
    assert sorted(summ["never_registered_exts"]) == ["20"], (
        f"never_registered={summ['never_registered_exts']} — it must mean 'no "
        f"registration has EVER been seen', not 'not up yet in this boot'")


def test_the_partially_recovered_fleet_names_the_missing_phones() -> None:
    """The warmup case that produced the live 1316 rows: some back, some not."""
    phones = _fleet(up_exts=("11", "12", "19"))
    ever = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}
    summ = pm.summarize(phones, ["11", "12", "13", "14", "15", "16", "17", "18"],
                        measured_before=set(), ever_registered=ever)
    assert summ["expected"] == 9 and summ["reachable"] == 3
    assert set(summ["unreachable_exts"]) >= {"13", "14", "15", "16", "17", "18"}
    assert "20" not in summ["unreachable_exts"] or "20" in summ["never_registered_exts"]


def test_a_healthy_fleet_still_reads_nine_of_nine() -> None:
    """The v0.72.0 property that must survive: ext 20 has never registered, so a
    healthy plant reads 9 of 9 — not 9 of 10, which trained readers to ignore
    the field."""
    phones = _fleet(up_exts=("11", "12", "13", "14", "15", "16", "17", "18", "19"))
    ever = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}
    summ = pm.summarize(phones, ["11", "12", "13", "14", "15", "16", "17", "18"],
                        measured_before=set(), ever_registered=ever)
    assert summ["reachable"] == 9 and summ["expected"] == 9
    assert summ["total"] == 10
    assert summ["never_registered_exts"] == ["20"]


def test_the_durable_set_round_trips_and_degrades_safely(tmp_path) -> None:
    """It must never stop the poller. A missing or corrupt file degrades to the
    old per-process reading rather than raising in the supervision loop."""
    p = str(tmp_path / "ever.json")
    assert pm.load_ever_registered(p) == set(), "a missing file must read empty"
    assert pm.save_ever_registered({"11", "19"}, p) is True
    assert pm.load_ever_registered(p) == {"11", "19"}
    open(p, "w").write("{not json")
    assert pm.load_ever_registered(p) == set(), "a corrupt file must not raise"
    assert pm.save_ever_registered({"11"}, "/proc/nope/ever.json") is False, (
        "a failed write must be reported, not swallowed — a silent failure here "
        "restores the very defect this file exists to fix")


def test_the_run_loop_persists_a_newly_registered_extension() -> None:
    """★ Wiring, not data. The durable set is worthless if nothing writes to it,
    and `summarize` cannot tell the difference."""
    import inspect
    src = inspect.getsource(pm.run)
    assert "load_ever_registered()" in src, "the run loop never loads the durable set"
    assert "save_ever_registered(" in src, "the run loop never persists it"
    assert 'p.get("registered")' in src, (
        "the set must grow on REGISTRATION, not reachability — an endpoint with "
        "a contact has registered even while its qualify is failing")
    assert "ever_registered)" in src, "the set is never passed to poll_once"


def test_wired_down_is_always_present_even_when_empty() -> None:
    """It was `if wired_down:`, so the one field naming which gateway ports are
    missing was ABSENT from 2653 of 2765 live rows. A consumer had to infer
    meaning from a missing key, and 'absent' read identically to 'not
    measured'."""
    import inspect
    src = inspect.getsource(pm._heartbeat)
    # 2026-10-14: an unconditional emit, but no longer `list(wired_down or [])`,
    # which turned a cycle that measured nothing into "nothing is down".
    assert ('rec["wired_down"] = list(wired_down) if summ and wired_down is not None '
            'else None') in src, (
        "wired_down is conditional again, or an unmeasured cycle is back to "
        "reading []; the key goes on every row, null only when nothing was "
        "measured")
    # Scan CODE, not comments: the function's own comment quotes the removed
    # `if wired_down:` to explain why it went, so a whole-source substring test
    # matches its own explanation. Fourth self-match of this shape in this repo
    # — forbid the construct, never the characters.
    code = "\n".join(l for l in src.split("\n") if not l.lstrip().startswith("#"))
    assert "if wired_down:" not in code, (
        "the conditional emit is back; wired_down will vanish from healthy rows")


def test_an_empty_durable_set_means_unknown_not_nothing_ever_registered() -> None:
    """★ THE BOOTSTRAP DEFECT v0.95.0 SHIPPED, observed live.

    On the first boot after that upgrade the durable file does not exist, so the
    set loads empty. `configured - set()` then declared the WHOLE ROSTER never
    registered and `expected` collapsed to 0 — while one phone was already back:

        reachable: 1, expected: 0, never_registered: [11..20]   (00:30:03Z)

    A denominator below its own numerator is worse than the defect it replaced.

    The fix is the union with the currently-registered set: a phone that is
    registered right now has self-evidently registered. Mutation-checked — I
    first also changed the branch test from `is None` to a falsy check, and
    reverting THAT failed nothing, because both branches behave identically on a
    cold start. The union is the whole fix; the branch change was dead weight and
    was removed rather than shipped looking load-bearing.
    """
    phones = _fleet(up_exts=("16",))
    summ = pm.summarize(phones, ["11", "12", "13", "14", "15", "16", "17", "18"],
                        measured_before=set(), ever_registered=set())
    assert summ["expected"] >= summ["reachable"], (
        f"expected={summ['expected']} < reachable={summ['reachable']} — the "
        f"denominator fell below its own numerator")
    assert set(summ["never_registered_exts"]) != {p["ext"] for p in phones}, (
        "an empty durable set declared the entire roster never-registered")


def test_expected_is_never_below_reachable_whatever_the_inputs() -> None:
    """The invariant that makes the record readable at all. Driven across every
    combination of durable knowledge and live state, because the live defect
    appeared only where the two disagreed."""
    wired = ["11", "12", "13", "14", "15", "16", "17", "18"]
    everything = {"11", "12", "13", "14", "15", "16", "17", "18", "19"}
    for up in ((), ("16",), ("11", "19"), tuple(sorted(everything))):
        for ever in (None, set(), {"16"}, everything, everything | {"20"}):
            summ = pm.summarize(_fleet(up_exts=up), wired,
                                measured_before=set(), ever_registered=ever)
            assert summ["expected"] >= summ["reachable"], (
                f"up={up} ever={ever}: expected={summ['expected']} < "
                f"reachable={summ['reachable']}")


def test_a_registered_phone_is_never_called_never_registered() -> None:
    """It has self-evidently registered, whatever the durable set says."""
    summ = pm.summarize(_fleet(up_exts=("16", "19")),
                        ["11", "12", "13", "14", "15", "16", "17", "18"],
                        measured_before=set(), ever_registered={"11"})
    assert "16" not in summ["never_registered_exts"]
    assert "19" not in summ["never_registered_exts"]


# --------------------------------------------------------------------------- #
# 2026-09-14 — warm-up waits for the cordless, the heartbeat says when it
# settles, and the outside line cannot complete a phone mass drop.
# --------------------------------------------------------------------------- #
_ALL_EXTS = ("11", "12", "13", "14", "15", "16", "17", "18", "19", "20")
_WIRED = ["11", "12", "13", "14", "15", "16", "17", "18"]


def _drive_restart(tmp_path, cycles, max_sleeps):
    """Run the REAL loop -- poll_once, summarize, _publish, the warm-up gate and
    the heartbeat -- across a restart. `cycles` lists the extensions registered
    at each poll (None = AMI not answering yet); the last entry repeats. The
    durable set knows 11-19, exactly as the live file does; ext 20 has never
    registered. Returns (sleeps, link_health attrs, link_19 states, heartbeat rows)."""
    import types
    ever_path = tmp_path / "ever.json"
    ever_path.write_text(json.dumps({"exts": _WIRED + ["19"]}))
    hb_path = tmp_path / "hb.jsonl"
    n = {"poll": 0}
    endpoints = [{"name": e} for e in _ALL_EXTS] + [{"name": "trunk"}]

    def _bundle():
        up = cycles[min(n["poll"], len(cycles) - 1)]
        n["poll"] += 1
        if up is None:
            raise OSError("AMI not ready")
        contacts = {e: {"status": "Avail", "uri": "sip:" + e + "@192.0.2.10", "rtt": "2500"}
                    for e in up}
        return endpoints, contacts, []

    sleeps, sets = [], []
    ami = types.ModuleType("ami")
    ami.get_status_bundle = _bundle
    ha = types.ModuleType("ha_client")
    ha.set_state = lambda eid, state, attrs=None: sets.append((eid, state, dict(attrs or {}))) or True
    ha.notify = lambda *a, **k: True

    class _Stop(Exception):
        pass

    def _sleep(sec):
        sleeps.append(sec)
        if len(sleeps) >= max_sleeps:
            raise _Stop()

    keys = ("_load_options", "_append_history", "_scrub_share_log", "EVER_REGISTERED_PATH",
            "HEARTBEAT_PATH", "ENDPOINT_LOG_PATH", "_transition_offset", "_last_heartbeat_mono")
    saved = {k: getattr(pm, k) for k in keys}
    real_sleep = pm.time.sleep
    real_mods = {m: sys.modules.get(m) for m in ("ami", "ha_client")}
    real_interval = os.environ.pop("LINK_HEALTH_INTERVAL", None)
    try:
        pm._load_options = lambda: {"gateway_ports": ",".join(_WIRED), "link_health_alerts": False}
        pm._append_history = lambda phones: None
        pm._scrub_share_log = lambda st: None
        pm.EVER_REGISTERED_PATH = str(ever_path)
        pm.HEARTBEAT_PATH = str(hb_path)
        pm.ENDPOINT_LOG_PATH = str(tmp_path / "no-such.log")
        pm._transition_offset = None
        pm._last_heartbeat_mono = None
        sys.modules["ami"] = ami
        sys.modules["ha_client"] = ha
        pm.time.sleep = _sleep
        try:
            pm.run()
        except _Stop:
            pass
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)
        pm.time.sleep = real_sleep
        for m, mod in real_mods.items():
            if mod is None:
                sys.modules.pop(m, None)
            else:
                sys.modules[m] = mod
        if real_interval is not None:
            os.environ["LINK_HEALTH_INTERVAL"] = real_interval
    link = [a for e, _st, a in sets if e == "sensor.switchboard_link_health"]
    l19 = [st for e, st, _a in sets if e == "sensor.switchboard_link_19"]
    rows = [json.loads(ln) for ln in hb_path.read_text().splitlines() if ln.strip()]
    return sleeps, link, l19, rows


def test_warmup_waits_for_the_cordless_and_the_heartbeat_names_the_settle(tmp_path) -> None:
    """The live restart: AMI not up, then the eight wired ports, then (two polls
    later) the cordless. Warm-up used to settle the moment the wired ports were
    back, sleep 300 s, and leave link_19 'offline' after the phone had returned."""
    wired = tuple(_WIRED)
    sleeps, link, l19, rows = _drive_restart(
        tmp_path, [None, wired, wired, wired + ("19",)], max_sleeps=5)

    check("warm-up: held at 15 s until the cordless was back, then settled",
          sleeps == [15, 15, 15, 300, 300])
    check("warm-up: link_19 read offline only while it really was",
          l19[:2] == ["offline", "offline"] and l19[2] == 2.5)
    check("partial: flagged on BOTH warm-up cycles the cordless was missing",
          [a["worst_rtt_is_partial"] for a in link] == [True, True, False, False])
    # REFUTED half of the finding, pinned so nobody "fixes" it: the final warm-up
    # publish is followed by a full-interval sleep, so advertising 15 s would make
    # devhealth and the HA stale automation call every restart stale.
    check("publish: poll_interval_s stays the steady 300 s through warm-up",
          len(link) == 4 and all(a["poll_interval_s"] == 300 for a in link))

    check("heartbeat: one row per cycle", len(rows) == 5)
    check("heartbeat: every row records the sleep that actually followed it",
          [r.get("next_sleep_s") for r in rows] == sleeps)
    settle = rows[3] if len(rows) > 3 else {}
    check("heartbeat: the settling row is still a warm-up row...",
          settle.get("phase") == "warmup" and settle.get("interval_s") == 15)
    check("heartbeat: ...and says a full interval follows it",
          settle.get("next_sleep_s") == 300)
    check("heartbeat: the next row is steady", rows[4]["phase"] == "steady")
    check("heartbeat: the poller's first row is still flagged",
          rows[0].get("poller_started") is True and "poller_started" not in rows[1])


def test_a_cordless_that_never_returns_cannot_hold_warmup_past_the_cap(tmp_path) -> None:
    assert pm.WARMUP_MAX_POLLS == 8
    assert pm.WARMUP_DELAY == 15
    sleeps, link, _l19, rows = _drive_restart(tmp_path, [None, tuple(_WIRED)], max_sleeps=9)
    check("warm-up: a missing cordless holds only up to the cap",
          sleeps == [15] * 7 + [300, 300])
    check("partial: flagged on every cycle it was missing",
          len(link) == 8 and all(a["worst_rtt_is_partial"] is True for a in link))
    check("heartbeat: the capped settle is recorded on its row",
          rows[7]["phase"] == "warmup" and rows[7]["next_sleep_s"] == 300)


def test_a_trunk_drop_cannot_complete_a_phone_mass_drop() -> None:
    """endpoint_transitions() reads every `Endpoint X is now ...` line, and the
    outside line writes them too. is_mass_drop's threshold is half the PHONES,
    so the trunk must not be counted as one of them."""
    import types
    phones = [{"ext": e, "reachable": True, "rtt_ms": 5.0, "name": e} for e in _ALL_EXTS[:9]]
    summ = {"total": 10, "reachable": 9, "unreachable": 1, "unreachable_exts": ["20"]}
    four_and_trunk = ([{"ext": e, "state": "Unreachable"} for e in ("11", "12", "13", "14")]
                      + [{"ext": "trunk", "state": "Unreachable"}])
    # Precondition: counted unfiltered, those five ARE "half the fleet".
    check("mass-drop: precondition — the raw list would meet the threshold",
          pm.is_mass_drop(sorted({t["ext"] for t in four_and_trunk}), summ) is True)

    def _drive(transitions):
        notes, beats = [], []
        ha = types.ModuleType("ha_client")
        ha.notify = lambda msg, **kw: notes.append((msg, kw)) or True
        ha.set_state = lambda *a, **k: True

        class _Stop(Exception):
            pass
        n = {"c": 0}

        def _sleep(_):
            n["c"] += 1
            if n["c"] >= 2:
                raise _Stop
        keys = ("_load_options", "room_names", "wired_exts", "poll_once", "_append_history",
                "_publish", "_heartbeat", "trunk_enabled", "endpoint_transitions",
                "warmup_done", "outage_transition", "_scrub_share_log")
        saved = {k: getattr(pm, k) for k in keys}
        real_sleep, real_ha = pm.time.sleep, sys.modules.get("ha_client")
        try:
            sys.modules["ha_client"] = ha
            pm._load_options = lambda: {"link_health_alerts": True}
            pm.room_names = lambda o: {}
            pm.wired_exts = lambda o: list(_WIRED)
            pm.poll_once = lambda a, b, c, _ever=None: (phones, summ)
            pm._append_history = lambda p: None
            pm._publish = lambda p, s: None
            pm._heartbeat = lambda *a, **k: beats.append(k.get("transitions"))
            pm.trunk_enabled = lambda o: False
            pm.endpoint_transitions = lambda: transitions
            pm.warmup_done = lambda *a, **k: True

            def _ot(sm, st, settled=True):
                st["alerted"] = False
                return ""
            pm.outage_transition = _ot
            pm._scrub_share_log = lambda st: None
            pm.time.sleep = _sleep
            try:
                pm.run()
            except _Stop:
                pass
        finally:
            for k, v in saved.items():
                setattr(pm, k, v)
            pm.time.sleep = real_sleep
            if real_ha is None:
                sys.modules.pop("ha_client", None)
            else:
                sys.modules["ha_client"] = real_ha
        return notes, beats

    notes, beats = _drive(four_and_trunk)
    check("mass-drop: four phones and the outside line are not half of ten phones", notes == [])
    check("mass-drop: the heartbeat still receives the trunk's transition",
          any(t and any(x["ext"] == "trunk" for x in t) for t in beats))
    five = [{"ext": e, "state": "Unreachable"} for e in ("11", "12", "13", "14", "15")]
    notes5, _ = _drive(five)
    check("mass-drop: five phones of ten still is one", len(notes5) == 1)
    notes6, _ = _drive(five + [{"ext": "trunk", "state": "Unreachable"}])
    check("mass-drop: the card names the phones, not the outside line",
          len(notes6) == 1 and "trunk" not in notes6[0][0])
    # The filter is the PHONES, not the wired ports: the cordless is one of the
    # ten the threshold counts, so four ports and the cordless are half.
    with_cordless = [{"ext": e, "state": "Unreachable"} for e in ("11", "12", "13", "14", "19")]
    notes7, _ = _drive(with_cordless)
    check("mass-drop: four wired ports and the cordless are half of ten phones",
          len(notes7) == 1 and "(exts 11, 12, 13, 14, 19)" in notes7[0][0])


# --------------------------------------------------------------------------- #
# v0.119.0 — the 2026-11-12 outage. The host moved to a new address at 18:28
# MST and all nine phones were unregistered from 18:31:04. Every alert was a
# silent drawer card; the outage card would have read "10 of 10 ... (exts 11 ...
# 20)" although ext 20 has never registered, and both rollups read 'unknown'.
# Summaries here come from the REAL summarize(), on the live plant's shape.
# --------------------------------------------------------------------------- #
_EVER9 = set(_ALL9)                    # every phone but the never-registered ext 20
_S_UP = pm.summarize(_fleet(_ALL9), _WIRED8, ever_registered=_EVER9)
_S_ALL_DOWN = pm.summarize(_fleet(()), _WIRED8, ever_registered=_EVER9)
_S_GXW_DOWN = pm.summarize(_fleet(("19",)), _WIRED8, ever_registered=_EVER9)
_TARGET = "mobile_app_test"


def test_the_summary_splits_the_down_phones_by_path_and_leaves_out_ext_20() -> None:
    check("split: every phone down -> the eight ports and the cordless, never ext 20",
          _S_ALL_DOWN["down_wired_exts"] == _WIRED8 and _S_ALL_DOWN["down_other_exts"] == ["19"])
    check("split: precondition — ext 20 is still in the raw unreachable list",
          "20" in _S_ALL_DOWN["unreachable_exts"])
    check("split: a gateway outage with the cordless up -> no off-gateway phone down",
          _S_GXW_DOWN["down_wired_exts"] == _WIRED8 and _S_GXW_DOWN["down_other_exts"] == [])
    check("split: a healthy plant -> nothing down on either path",
          _S_UP["down_wired_exts"] == [] and _S_UP["down_other_exts"] == [])
    check("split: the wired counts are of ports that have registered",
          (_S_ALL_DOWN["wired_expected"], _S_ALL_DOWN["wired_reachable"]) == (8, 0)
          and (_S_UP["wired_expected"], _S_UP["wired_reachable"]) == (8, 8))
    check("split: no gateway list -> every down phone is off the gateway",
          pm.summarize(_fleet(()), None, ever_registered=_EVER9)["down_wired_exts"] == [])


def test_a_never_registered_extension_does_not_count_toward_an_outage() -> None:
    """Counting ext 20 let four real phones down out of nine trip the
    point-sample alert, while the between-samples detector needed five: the two
    detectors disagreed about the same fleet."""
    def summ(down):
        phones = _fleet(tuple(e for e in _ALL9 if e not in down))
        return pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
    four = summ({"11", "12", "13", "14"})
    check("D: precondition — with ext 20 the raw count is five",
          four["unreachable"] == 5 and four["expected"] == 9)
    check("D: four real phones of nine are not a fleet outage", pm.is_mass_outage(four) is False)
    check("D: five real phones of nine are", pm.is_mass_outage(summ({"11", "12", "13", "14", "15"})))
    check("D: the healthy plant (only ext 20 unreachable) is not", pm.is_mass_outage(_S_UP) is False)
    # The agreement test above uses hand-made dicts without ext 20; this one
    # uses the plant's own summaries, where ext 20 is there.
    for n in range(0, 10):
        s = summ(set(_ALL9[:n]))
        check(f"D: the two detectors agree on the real summary at n={n}",
              pm.is_mass_outage(s) == pm.is_mass_drop(_ALL9[:n], s))
    check("D: the denominator is `expected`, not the configured count",
          pm.is_mass_drop(["11", "12", "13"], {"total": 10, "expected": 4}) is True
          and pm.is_mass_drop(["11", "12", "13"], {"total": 10}) is False)
    # On this plant 9 and 10 give the same threshold (5), so pin it where they
    # differ: three of six that register is half; three of eight configured is not.
    check("D: the point-sample denominator is `expected` too",
          pm.is_mass_outage({"total": 8, "expected": 6, "unreachable": 5,
                             "unreachable_exts": ["11", "12", "13", "17", "18"],
                             "never_registered_exts": ["17", "18"]}) is True)
    check("D: a summary without never_registered_exts counts every unreachable phone",
          pm.is_mass_outage({"total": 10, "unreachable": 5}) is True)


def test_the_outage_texts_count_and_name_only_phones_that_register() -> None:
    title, msg, ptitle, pmsg = pm._outage_texts("down", _S_ALL_DOWN)
    check("texts: 9 of 9, not 10 of 10", msg.startswith("9 of 9 phones are unreachable"))
    check("texts: ext 20 is not named",
          "(exts 11, 12, 13, 14, 15, 16, 17, 18, 19)" in msg and "20" not in msg)
    check("texts: the push says the same in plain words",
          ptitle == "Switchboard: phones down"
          and pmsg.startswith("9 of 9 phones can't ring (exts 11, 12, 13, 14, 15, 16, 17, 18, 19)."))
    _t, up, ptitle_up, pup = pm._outage_texts("up", _S_UP)
    check("texts: recovery reads 9 of 9", up == "Phones recovered — 9 of 9 reachable.")
    check("texts: the recovery push says all are back",
          ptitle_up == "Switchboard: phones back" and pup == "All 9 phones are reachable again.")
    partial = pm.summarize(_fleet(("11", "12", "13", "14", "15", "19")), _WIRED8,
                           ever_registered=_EVER9)
    _t, pcard, _pt, ppush = pm._outage_texts("up", partial)
    check("texts: a partial recovery push gives the count and names who is still down",
          ppush == "6 of 9 phones are reachable again; still down: exts 16, 17, 18.")
    check("texts: ...and so does its card",
          pcard == "Phones recovered — 6 of 9 reachable; still down: exts 16, 17, 18.")
    one = pm.summarize(_fleet(tuple(e for e in _ALL9 if e != "14")), _WIRED8,
                       ever_registered=_EVER9)
    check("texts: one phone still down is 'ext', singular, and ext 20 is never named",
          pm._outage_texts("up", one)[3]
          == "8 of 9 phones are reachable again; still down: ext 14.")
    check("texts: a summary without the down list keeps the bare count",
          pm._outage_texts("up", {"total": 10, "unreachable": 1, "reachable": 9})[3]
          == "9 of 10 phones are reachable again.")


def _down_texts(samples, st=None):
    """The 'down' card and push the real chain gives: outage_transition over
    `samples` (all settled), the cause verdict, then _outage_texts. (None, None)
    when no 'down' fires."""
    st = {} if st is None else st
    for s in samples:
        if pm.outage_transition(s, st, settled=True) == "down":
            texts = pm._outage_texts("down", s, host=pm.outage_cause_is_host(s, st))
            return texts[1], texts[3]
    return None, None


def test_the_cause_names_the_host_or_network_when_the_cordless_dropped_too() -> None:
    both, pboth = _down_texts([_S_UP, _S_ALL_DOWN, _S_ALL_DOWN])
    check("C: every port and the cordless dropped together -> the host or the network",
          both and "Switchboard host or the network" in both and "not the gateway" in both
          and "lost power" not in both and "power/uplink" not in both)
    check("C: the push carries the same cause", pboth and "Switchboard host or the network" in pboth)
    gxw, _p = _down_texts([_S_UP, _S_GXW_DOWN, _S_GXW_DOWN])
    check("C: ports down with the cordless up -> the gateway wording, as before",
          gxw and "GXW gateway likely dropped its SIP registrations" in gxw
          and "Switchboard host" not in gxw)
    legacy = {"total": 10, "unreachable": 8, "reachable": 2, "unreachable_exts": ["11", "12"]}
    check("C: a summary without the split keeps the gateway wording",
          "GXW" in pm._outage_texts("down", legacy)[1])
    check("C: the gateway wording is the default",
          "GXW" in pm._outage_texts("down", _S_ALL_DOWN)[1])
    # The between-samples card, through its gateway list: the 11-07 router
    # reboot, every phone down at the first check and all back at the next.
    t1, t2 = 1794103612.0, 1794103912.0
    base = {"nid": "n", "at": t1, "exts": _ALL9, "down": _ALL9}
    upd = {**base, "kind": "update", "still": []}
    _t, host_card = pm.mass_drop_card(upd, _HEALTHY, t2, _WIRED8)
    check("C: a card for every port and the cordless names the host or the network",
          "warning about the Switchboard host or the network" in host_card
          and "gateway or its uplink" not in host_card)
    check("C: ...and still ends 'not a current outage.' on a healthy sample",
          host_card.endswith("not a current outage."))
    ports = {**upd, "exts": _WIRED8, "down": _WIRED8}
    _t, gw_card = pm.mass_drop_card(ports, _HEALTHY, t2, _WIRED8)
    check("C: a card for the ports alone names the gateway, as before",
          "warning about the gateway or its uplink" in gw_card)
    _t, no_list = pm.mass_drop_card(upd, _HEALTHY, t2)
    check("C: with no gateway list the card names the gateway, as before",
          "gateway or its uplink" in no_list)


def test_the_real_loop_names_the_host_when_every_phone_is_down() -> None:
    """Through run(), with the gateway list the loop reads from the options."""
    notes = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])])
    check("loop C: the outage card fires once", [t for t, _m in notes]
          == ["Switchboard: phones unreachable"])
    check("loop C: it counts 9 of 9 and names the host or the network",
          notes and notes[0][1].startswith("9 of 9 ")
          and "Switchboard host or the network" in notes[0][1])
    drop = [{"ext": e, "state": "Unreachable"} for e in _ALL9]
    cards = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, drop), (_S_UP, [])])
    check("loop C: the 11-07 shape (every phone down at a check, back at the next) "
          "names the host on the update",
          [t for t, _m in cards] == ["Switchboard: phones dropped"] * 2
          and "Switchboard host or the network" in cards[1][1])


def test_an_outage_and_its_recovery_push_to_the_phone() -> None:
    """A: all three 11-12 alerts were silent drawer cards. The outage alert and
    its recovery now also go to the phone, as a NON-critical push."""
    pushes = []
    notes = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, []),
                            (_S_UP, [])], target=_TARGET, pushes=pushes)
    check("push: the cards are exactly as before",
          [t for t, _m in notes] == ["Switchboard: phones unreachable",
                                     "Switchboard: phones recovered"])
    check("push: one push for the outage and one for its recovery",
          [t for t, _m, _k in pushes] == ["Switchboard: phones down", "Switchboard: phones back"])
    check("push: to the configured target",
          all(k.get("target") == _TARGET for _t, _m, k in pushes))
    check("push: never critical (Do Not Disturb is for a failed alarm)",
          len(pushes) == 2 and all(k.get("critical") is False for _t, _m, k in pushes))
    check("push: the outage push counts 9 of 9", pushes and pushes[0][1].startswith("9 of 9 "))


def test_no_push_without_a_target_or_with_alerts_off() -> None:
    sequence = [(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, []), (_S_UP, [])]
    for label, kw in (("no target option", {}), ("an empty target", {"target": ""}),
                      ("a blank target", {"target": "   "})):
        pushes = []
        notes = _drive_samples(sequence, pushes=pushes, **kw)
        check(f"no push: {label} -> nothing pushed", pushes == [])
        check(f"no push: {label} -> the cards still post", len(notes) == 2)
    pushes = []
    notes = _drive_samples(sequence, alerts=False, target=_TARGET, pushes=pushes)
    check("no push: link_health_alerts off silences the push too", pushes == [] and notes == [])


def test_a_push_that_fails_is_logged_without_the_target_and_not_retried() -> None:
    import io
    sequence = [(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])]
    err, real_err = io.StringIO(), sys.stderr
    pushes = []
    try:
        sys.stderr = err
        notes = _drive_samples(sequence, target=_TARGET, pushes=pushes, push_ok=False)
        # A fake ha_client without push() at all: the loop must carry on.
        notes2 = _drive_samples(sequence, target=_TARGET)
    finally:
        sys.stderr = real_err
    log = err.getvalue()
    check("failed push: attempted once, never retried", len(pushes) == 1)
    check("failed push: the card is posted regardless", len(notes) == 1)
    check("failed push: one log line per failure", log.count("phone push for the outage alert") == 2)
    check("failed push: the log never carries the option's value", _TARGET not in log)
    check("failed push: a client without push() does not stop the loop", len(notes2) == 1)


def test_a_restart_during_an_outage_neither_repeats_the_down_nor_loses_the_up() -> None:
    """The latch lived in run()'s memory. A restart during an outage lost the
    'up' for good and raised 'down' again once warm-up was over; with a push,
    that second 'down' would sound."""
    path = os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    pushes = []
    first = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])],
                           target=_TARGET, pushes=pushes, state_path=path)
    check("restart: the first run alerts once", [t for t, _m in first]
          == ["Switchboard: phones unreachable"] and len(pushes) == 1)
    saved = json.load(open(path))
    check("restart: the latch is on disk with its 'down' time",
          saved["alerted"] is True and isinstance(saved["down_at"], int))
    pushes.clear()
    # The restart: warm-up, then settled samples with the phones still down.
    second = _drive_samples([(_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []),
                             (_S_UP, []), (_S_UP, [])], target=_TARGET, pushes=pushes,
                            state_path=path)
    check("restart: no second 'down' card or push for the outage already out",
          "Switchboard: phones unreachable" not in [t for t, _m in second]
          and "Switchboard: phones down" not in [t for t, _m, _k in pushes])
    check("restart: the recovery card and push still come",
          [t for t, _m in second] == ["Switchboard: phones recovered"]
          and [t for t, _m, _k in pushes] == ["Switchboard: phones back"])
    check("restart: the latch is cleared on disk", json.load(open(path))["alerted"] is False)
    # And a third run after recovery starts clean: a new outage alerts again.
    third = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], state_path=path)
    check("restart: after the recovery a new outage alerts as usual",
          [t for t, _m in third] == ["Switchboard: phones unreachable"])


def test_a_restored_latch_waits_for_a_settled_sample_to_recover() -> None:
    path = os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    pm.save_outage_state(True, time.time() - 600, path, announced=True)
    warm = _drive_samples([(_S_UP, [])], state_path=path)
    check("restored: a warm-up sample showing the phones up posts nothing", warm == [])
    check("restored: ...and leaves the latch on disk", json.load(open(path))["alerted"] is True)
    one = _drive_samples([(_S_UP, []), (_S_UP, [])], state_path=path)
    check("restored: one settled clear sample posts nothing yet", one == [])
    check("restored: ...and the latch stays on disk", json.load(open(path))["alerted"] is True)
    settled = _drive_samples([(_S_UP, []), (_S_UP, []), (_S_UP, [])], state_path=path)
    check("restored: two settled clear samples post the recovery, once",
          [t for t, _m in settled] == ["Switchboard: phones recovered"])


def test_a_muted_outage_still_keeps_its_latch() -> None:
    path = os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], alerts=False,
                   state_path=path)
    saved = json.load(open(path))
    check("muted: the latch is written whether or not the alert is shown",
          saved["alerted"] is True)
    check("muted: ...and says the 'down' was not shown", saved["announced"] is False)
    check("muted: so a restart does not take it for an alert already out",
          pm.load_outage_alerted(path) is False)


def test_the_outage_latch_round_trips_and_degrades_safely() -> None:
    import io
    d = tempfile.mkdtemp(prefix="sb-outage-")
    p = os.path.join(d, "sub", "link-outage.json")
    now = 1794103912.0
    check("latch: a missing file is not alerted", pm.load_outage_alerted(p, now) is False)
    check("latch: written, nested directory created",
          pm.save_outage_state(True, now - 60, p, announced=True))
    check("latch: read back as alerted", pm.load_outage_alerted(p, now) is True)
    check("latch: 'up' writes it cleared", pm.save_outage_state(False, now, p)
          and pm.load_outage_alerted(p, now) is False)
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        pm.save_outage_state(True, now - pm.OUTAGE_STATE_MAX_AGE_S - 1, p, announced=True)
        old = pm.load_outage_alerted(p, now)
        with open(p, "w") as fh:
            json.dump({"alerted": True, "announced": True}, fh)
        undated = pm.load_outage_alerted(p, now)
    finally:
        sys.stderr = real_err
    check("latch: one older than 7 days is ignored", old is False)
    check("latch: one with no 'down' time is ignored", undated is False)
    check("latch: each ignored latch is logged once", err.getvalue().count("ignoring") == 2)
    check("latch: the bound is 7 days", pm.OUTAGE_STATE_MAX_AGE_S == 7 * 86400)
    pm.save_outage_state(True, now - 7 * 86400 + 60, p, announced=True)
    check("latch: one just inside 7 days is trusted", pm.load_outage_alerted(p, now) is True)
    # Each junk latch is otherwise valid (a 'down' a minute ago), so only the
    # check it is named for can reject it.
    recent = int(now) - 60
    for junk in ("not json", "[1, 2]",
                 '{"alerted": "yes", "down_at": %d, "announced": true}' % recent,
                 '{"alerted": true, "down_at": %d, "announced": "yes"}' % recent,
                 '{"alerted": true, "down_at": %d}' % recent):
        with open(p, "w") as fh:
            fh.write(junk)
        check(f"latch: {junk!r} reads as not alerted", pm.load_outage_alerted(p, now) is False)
    with open(p, "w") as fh:
        fh.write('{"alerted": true, "down_at": %d, "announced": true}' % recent)
    check("latch: precondition — the same latch with true flags is trusted",
          pm.load_outage_alerted(p, now) is True)
    check("latch: announced is recorded only with alerted",
          pm.save_outage_state(False, now, p, announced=True)
          and json.load(open(p))["announced"] is False)
    check("latch: an unwritable path returns False, never raises",
          pm.save_outage_state(True, now, os.path.join(p, "under-a-file", "x.json")) is False)
    check("latch: run() loads the latch at start, in one read (load_outage_record)",
          "load_outage_record(" in __import__("inspect").getsource(pm.run))


def _published(summ, phones=None):
    sets = []

    class _Fake:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state, attrs or {}))
            return True
    real = sys.modules.get("ha_client")
    sys.modules["ha_client"] = _Fake
    try:
        pm._publish(phones or [], summ)
    finally:
        if real is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real
    return {eid: (state, attrs) for eid, state, attrs in sets}


def test_the_rollups_read_unavailable_when_nothing_is_reachable() -> None:
    """E: on 11-12 both rollups read 'unknown' through the whole outage — the
    same word they use for a reachable phone whose RTT is not measured yet."""
    down = _published(_S_ALL_DOWN)
    lh, wl = down["sensor.switchboard_link_health"], down["sensor.switchboard_wired_link_health"]
    check("E: no phone up -> link_health is unavailable", lh[0] == "unavailable")
    check("E: ...with the disconnected icon", lh[1]["icon"] == "mdi:lan-disconnect")
    check("E: no gateway port up -> wired_link_health is unavailable", wl[0] == "unavailable")
    check("E: ...with the disconnected icon", wl[1]["icon"] == "mdi:lan-disconnect")
    gxw = _published(_S_GXW_DOWN)
    check("E: a gateway outage with the cordless up -> the rollup keeps the cordless's RTT",
          gxw["sensor.switchboard_link_health"][0] == 2.5)
    check("E: ...while the wired sensor reads unavailable",
          gxw["sensor.switchboard_wired_link_health"][0] == "unavailable")
    # Reachable, no RTT measured yet: 'unknown' keeps that meaning alone.
    fresh = [_ph(e, None) for e in _ALL9] + [_ph("20", None, reachable=False, registered=False)]
    unmeasured = _published(pm.summarize(fresh, _WIRED8, ever_registered=_EVER9))
    check("E: phones reachable with no RTT yet -> unknown, not unavailable",
          unmeasured["sensor.switchboard_link_health"][0] == "unknown"
          and unmeasured["sensor.switchboard_wired_link_health"][0] == "unknown")
    check("E: ...and the connected icon on the wired sensor",
          unmeasured["sensor.switchboard_wired_link_health"][1]["icon"] == "mdi:lan-connect")
    up = _published(_S_UP)
    check("E: a healthy plant still publishes the numbers",
          up["sensor.switchboard_link_health"][0] == 2.5
          and up["sensor.switchboard_wired_link_health"][0] == 2.5)
    # The unit and state_class never move, whatever the state.
    for eid, key, want in (("sensor.switchboard_link_health", "unit_of_measurement", "ms"),
                           ("sensor.switchboard_wired_link_health", "unit_of_measurement", "ms"),
                           ("sensor.switchboard_wired_link_health", "state_class", "measurement")):
        check(f"E: {eid} {key} is {want} on every cycle",
              all(p[eid][1].get(key) == want for p in (down, gxw, unmeasured, up)))
    check("E: the rollup carries no state_class (it never had one)",
          all("state_class" not in p["sensor.switchboard_link_health"][1]
              for p in (down, gxw, unmeasured, up)))
    no_ports = _published(pm.summarize(_fleet(()), [], ever_registered=_EVER9))
    check("E: with no gateway ports configured the wired sensor is not called failed",
          no_ports["sensor.switchboard_wired_link_health"][0] == "unknown")
    # Ports configured that have never registered (a gateway not set up yet)
    # are absent, not failed, as ext 20 is for the rollup.
    # A fresh install: nothing has ever registered, so nothing is expected and
    # nothing is down. 'unknown', not the failure state.
    fresh_install = pm.summarize(_fleet(()), _WIRED8, ever_registered=set())
    check("E: precondition — nothing has ever registered",
          fresh_install["expected"] == 0 and fresh_install["reachable"] == 0)
    first_boot = _published(fresh_install)["sensor.switchboard_link_health"]
    check("E: ...so link_health reads unknown, not unavailable",
          first_boot[0] == "unknown" and first_boot[1]["icon"] == "mdi:lan-connect")
    never_ports = pm.summarize(_fleet(("19",)), _WIRED8, ever_registered={"19"})
    check("E: precondition — every gateway port is never-registered",
          set(_WIRED8) <= set(never_ports["never_registered_exts"])
          and never_ports["wired_expected"] == 0)
    check("E: ...so the wired sensor does not read unavailable",
          _published(never_ports)["sensor.switchboard_wired_link_health"][0] == "unknown")


def test_the_rollup_publishes_expected_and_never_registered() -> None:
    attrs = _published(_S_ALL_DOWN)["sensor.switchboard_link_health"][1]
    check("D: the rollup carries expected", attrs.get("expected") == 9)
    check("D: ...and the never-registered extensions", attrs.get("never_registered_exts") == ["20"])
    check("D: the existing attributes are unchanged",
          attrs["unreachable_exts"] == _S_ALL_DOWN["unreachable_exts"]
          and "20" in attrs["unreachable_exts"] and attrs["total_phones"] == 10)


# --------------------------------------------------------------------------- #
# v0.119.0 review: "down in the same sample" is not "dropped together", every
# card fits its budget, and the latch says whether the 'down' was shown.
# --------------------------------------------------------------------------- #
_PLANT6 = ("11", "12", "13", "14", "15", "16")   # two gateway ports, four Wi-Fi phones
_PORTS2 = ["11", "12"]


def _sum(up, wired=_WIRED8, all_exts=_ALL_EXTS, ever=_EVER9):
    return pm.summarize(_fleet(tuple(up), all_exts=all_exts), list(wired),
                        ever_registered=set(ever))


def test_the_outage_names_the_host_only_when_every_port_and_an_off_gateway_phone_dropped_together() -> None:
    no_host = lambda m, p: m and "Switchboard host" not in m and "not the gateway" not in p  # noqa: E731
    # Ports 11-14 and the cordless down, 15-18 answering.
    half = _sum(_WIRED8[4:])
    check("cause e: precondition — a fleet outage with four ports still up",
          pm.is_mass_outage(half) and (half["wired_expected"], half["wired_reachable"]) == (8, 4))
    check("cause e: four ports answering through the same host -> the gateway wording",
          no_host(*_down_texts([_S_UP, half, half])))
    # The cordless asleep (or its battery dead) half an hour before the
    # gateway loses power.
    asleep = _sum(_WIRED8)
    check("cause 10: precondition — the cordless down alone is not an outage",
          not pm.is_mass_outage(asleep))
    check("cause 10: a cordless already down when the ports dropped -> the gateway wording",
          no_host(*_down_texts([_S_UP] + [asleep] * 6 + [_S_ALL_DOWN, _S_ALL_DOWN])))
    check("cause: an outage already on at this process's first sample -> the gateway wording",
          no_host(*_down_texts([_S_ALL_DOWN] * 3)))
    lag, _p = _down_texts([_S_UP, _S_GXW_DOWN, _S_ALL_DOWN])
    check("cause: the cordless dropping in the next window still counts as together",
          lag and "Switchboard host or the network" in lag)
    # The same plant shape through run(), with a cycle that has no sample
    # between the last healthy one and the outage.
    gap = _drive_samples([(_S_UP, []), (None, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])])
    check("cause: an AMI-down cycle before the outage -> the gateway wording",
          [t for t, _m in gap] == ["Switchboard: phones unreachable"]
          and "Switchboard host" not in gap[0][1])
    loop10 = _drive_samples([(_S_UP, [])] + [(asleep, [])] * 3 + [(_S_ALL_DOWN, [])] * 2)
    check("cause 10 through run(): the gateway wording",
          len(loop10) == 1 and "GXW gateway likely" in loop10[0][1])
    loop_e = _drive_samples([(_S_UP, []), (half, []), (half, [])])
    check("cause e through run(): the gateway wording",
          len(loop_e) == 1 and "GXW gateway likely" in loop_e[0][1])


def test_the_outage_keeps_the_gateway_wording_when_no_gateway_port_is_down() -> None:
    """Both halves of the rule: Wi-Fi phones down with every port up is not the
    host, and neither is a Wi-Fi drop onto ports that were already down."""
    every = set(_PLANT6)
    up_all = _sum(_PLANT6, _PORTS2, _PLANT6, every)
    wifi_down = _sum(_PORTS2, _PORTS2, _PLANT6, every)
    check("cause R33: precondition — a fleet outage with no port down",
          pm.is_mass_outage(wifi_down) and wifi_down["down_wired_exts"] == []
          and wifi_down["down_other_exts"] == ["13", "14", "15", "16"])
    msg, push = _down_texts([up_all, wifi_down, wifi_down])
    check("cause R33: no gateway port down -> the gateway wording",
          msg and "Switchboard host" not in msg and "not the gateway" not in push)
    ports_out = _sum(("13", "14", "15", "16"), _PORTS2, _PLANT6, every)
    later = _sum(("15", "16"), _PORTS2, _PLANT6, every)
    check("cause: precondition — both ports down alone is not an outage on this plant",
          not pm.is_mass_outage(ports_out) and pm.is_mass_outage(later))
    msg, _p = _down_texts([up_all, ports_out, later, later])
    check("cause: ports already down before the Wi-Fi phones dropped -> the gateway wording",
          msg and "Switchboard host" not in msg)
    none_up = _sum((), _PORTS2, _PLANT6, every)
    msg, _p = _down_texts([up_all, none_up, none_up])
    check("cause: control — everything on that plant dropping at once names the host",
          msg and "Switchboard host or the network" in msg)
    t2 = 1794103912.0
    wifi_card = {"kind": "update", "nid": "n", "at": t2 - 300, "exts": ["13", "14", "15", "16"],
                 "down": ["13", "14", "15", "16"], "still": []}
    _t, card = pm.mass_drop_card(wifi_card, up_all, t2, _PORTS2)
    check("card R33: a drop of Wi-Fi phones alone -> the gateway wording",
          "gateway or its uplink" in card and "Switchboard host" not in card)
    _t, card = pm.mass_drop_card({**wifi_card, "exts": list(_PLANT6), "down": list(_PLANT6)},
                                 up_all, t2, _PORTS2)
    check("card: control — every phone on that plant -> the host",
          "Switchboard host or the network" in card)


def test_the_card_names_the_host_only_for_every_port_with_an_off_gateway_phone_seen_down() -> None:
    drop9 = [{"ext": e, "state": "Unreachable"} for e in _ALL9]
    host = lambda m: "warning about the Switchboard host or the network" in m and "gateway or its uplink" not in m  # noqa: E731
    gateway = lambda m: "warning about the gateway or its uplink" in m and "Switchboard host" not in m  # noqa: E731
    # The weekly GXW reboot, healed by the sample, in the same window as the
    # cordless's contact swap (an Unreachable/Reachable pair for a phone that
    # never went away).
    swap = drop9 + [{"ext": "19", "state": "Reachable"}]
    notes = _drive_samples([(_S_UP, []), (_S_UP, swap)])
    check("card d: one 'briefly' card", len(notes) == 1 and "briefly" in notes[0][0])
    check("card d: an off-gateway Unreachable line alone does not name the host",
          notes and gateway(notes[0][1]))
    # The 11-07 router reboot: every phone down at the first check.
    upd = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, drop9), (_S_UP, [])])
    check("card R40: the update with everyone back names the host",
          len(upd) == 2 and host(upd[1][1]) and upd[1][1].endswith("not a current outage."))
    some = _sum([e for e in _ALL9 if e not in ("15", "17", "18", "19")])
    check("card R39: precondition — four still down is not an outage", not pm.is_mass_outage(some))
    still = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, drop9), (some, [])])
    check("card R39: the update with phones still down names the host",
          len(still) == 2 and "(exts 15, 17, 18, 19)" in still[1][1] and host(still[1][1]))
    # The cordless back by the first check: nothing seen says it dropped with them.
    back = _drive_samples([(_S_UP, []), (_S_GXW_DOWN, drop9), (_S_UP, [])])
    check("card: the cordless already back at the first check -> the gateway wording",
          len(back) == 2 and gateway(back[1][1]))
    ports_some = _sum([e for e in _ALL9 if e not in ("15", "17", "18")])
    back_still = _drive_samples([(_S_UP, []), (_S_GXW_DOWN, drop9), (ports_some, [])])
    check("card: ...on the still-down update too",
          len(back_still) == 2 and gateway(back_still[1][1]))
    # Half the ports and the cordless, every one of them seen down.
    half_drop = [{"ext": e, "state": "Unreachable"} for e in _WIRED8[:4] + ["19"]]
    half = _sum(_WIRED8[4:])
    partial = _drive_samples([(_S_UP, []), (half, half_drop), (_S_UP, [])])
    check("card e: four ports and the cordless -> the gateway wording",
          len(partial) == 2 and gateway(partial[1][1]))


def test_every_mass_drop_card_fits_the_400_character_budget() -> None:
    """notify_retry puts its 'Sent late' note inside a 500-character limit, so
    a card over 400 loses its last words when it is posted late: the host
    cause's update card ran to 437 and lost 'not a current outage.'. Every
    first-check size and every still-down subset size, both causes, with ext 20
    never registered and with it registered."""
    nr = SourceFileLoader("notify_retry_budget", str(
        P_PATH.parents[1] / "webui" / "notify_retry.py")).load_module()
    t1, t2 = 1794103612.0, 1794103912.0
    longest, worst = 0, None
    for exts, ever in ((_ALL9, _EVER9), (_ALL9 + ["20"], set(_ALL_EXTS))):
        healthy = _sum(exts, ever=ever)
        outage = _sum((), ever=ever)
        cards = []
        for k in range(1, len(exts) + 1):
            down = exts[-k:]                       # the off-gateway phones first
            for j in range(0, k + 1):
                for kind in ("down", "update"):
                    cards.append({"kind": kind, "nid": "n", "exts": exts, "down": down,
                                  "at": t1, "still": down[:j]})
        for m in range(1, len(exts) + 1):
            cards.append({"kind": "healed", "nid": "n", "exts": exts[:m], "down": [],
                          "at": t1, "still": [], "all": m == len(exts)})
        for card in cards:
            for summ in (healthy, outage):
                for wired in (_WIRED8, None):
                    msg = pm.mass_drop_card(card, summ, t2, wired)[1]
                    if len(msg) > longest:
                        longest, worst = len(msg), msg
    check(f"budget: every card is within 400 characters ({longest})", longest <= 400)
    check("budget: precondition — the longest names the host",
          worst and "Switchboard host" in worst)
    # The 11-07 shape posted late: the update with everyone back.
    upd = {"kind": "update", "nid": "n", "exts": _ALL9, "down": _ALL9[1:], "at": t1, "still": []}
    msg = pm.mass_drop_card(upd, _HEALTHY, t2, _WIRED8)[1]
    late = nr.compose({"message": msg, "raised": t2, "missed": [], "omitted": 0}, late=True)
    check("budget: posted late, it still ends 'not a current outage.'",
          "Switchboard host" in msg and "not a current outage.\n\nSent late" in late)


def test_a_down_nobody_was_shown_is_raised_after_a_restart() -> None:
    """The latch was saved as 'alert out' on the transition, whether or not
    anyone saw it. After a restart the ongoing outage was never announced, and
    its recovery was pushed."""
    titles = lambda xs: [x[0] for x in xs]  # noqa: E731
    nr = SourceFileLoader("notify_retry_latch", str(
        P_PATH.parents[1] / "webui" / "notify_retry.py")).load_module()
    restarted = [(_S_ALL_DOWN, [])] * 4 + [(_S_UP, [])] * 2

    def latch_file():
        return os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    # (a) Muted at the 'down'; alerts on (and a target) after the restart that
    # applies the option.
    path, p1, p2 = latch_file(), [], []
    first = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], alerts=False,
                           target=_TARGET, pushes=p1, state_path=path)
    check("latch a: precondition — nothing shown while muted", first == [] and p1 == [])
    second = _drive_samples(restarted, target=_TARGET, pushes=p2, state_path=path)
    check("latch a: after the restart the outage is announced, then its recovery",
          titles(second) == ["Switchboard: phones unreachable", "Switchboard: phones recovered"])
    check("latch a: ...and pushed both ways",
          titles(p2) == ["Switchboard: phones down", "Switchboard: phones back"])
    # (b) Home Assistant refused the card (kept in memory) and the push; the
    # add-on restarted before the retry.
    path, p1, p2 = latch_file(), [], []
    nr.clear()
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], target=_TARGET,
                   pushes=p1, push_ok=False, notify_ok=False, retry=nr, state_path=path)
    check("latch b: precondition — the card is only queued, the push failed",
          [p["title"] for p in nr.pending()] == ["Switchboard: phones unreachable"]
          and len(p1) == 1)
    check("latch b: the latch says it was not shown", json.load(open(path))["announced"] is False)
    nr.clear()                                     # the queue dies with the process
    second = _drive_samples(restarted, target=_TARGET, pushes=p2, retry=nr, state_path=path)
    check("latch b: after the restart the outage is announced, then its recovery",
          titles(second) == ["Switchboard: phones unreachable", "Switchboard: phones recovered"]
          and titles(p2) == ["Switchboard: phones down", "Switchboard: phones back"])
    # (c) The card was refused but the push reached the phone: that is shown,
    # and a second 'phones down' would sound twice for one outage.
    path, p1, p2 = latch_file(), [], []
    nr.clear()
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], target=_TARGET,
                   pushes=p1, notify_ok=False, retry=nr, state_path=path)
    check("latch c: a delivered push counts as shown", json.load(open(path))["announced"] is True)
    nr.clear()
    second = _drive_samples(restarted, target=_TARGET, pushes=p2, retry=nr, state_path=path)
    check("latch c: no second 'down' after the restart, and the recovery comes",
          titles(second) == ["Switchboard: phones recovered"]
          and titles(p2) == ["Switchboard: phones back"])
    nr.clear()
    # (d) The card accepted, no target: shown.
    path = latch_file()
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])], state_path=path)
    check("latch d: an accepted card counts as shown", json.load(open(path))["announced"] is True)


class _RefuseFirst:
    """notify()'s answer: refused the first time it is asked, accepted after."""

    def __init__(self):
        self.asked = 0

    def __bool__(self):
        self.asked += 1
        return self.asked > 1


def test_a_down_card_posted_by_its_retry_counts_as_shown_across_a_restart() -> None:
    """Home Assistant refused the 'down' card (kept by notify_retry) and the
    push; the next cycle's flush posted the card, so the reader had it, but the
    latch still said it was not shown. A restart then raised and pushed the
    'down' again (with the gateway cause, since the restarted process saw no
    sample before the outage), or, with the phones back, never sent the
    recovery that closes the card. Its push was refused, so no "phones back"
    push follows (v0.130.7): the latch says the 'down' is out on the card
    alone. Before, a restart took a shown latch for both channels."""
    nr = SourceFileLoader("notify_retry_late_card", str(
        P_PATH.parents[1] / "webui" / "notify_retry.py")).load_module()
    titles = lambda xs: [x[0] for x in xs]  # noqa: E731

    def first_run():
        path = os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
        nr.clear()
        pushes = []
        posts = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []),
                                (_S_ALL_DOWN, [])], target=_TARGET, pushes=pushes,
                               push_ok=False, notify_ok=_RefuseFirst(), retry=nr,
                               state_path=path)
        return path, posts, pushes
    path, posts, pushes = first_run()
    check("late card: precondition — refused at the 'down', posted late by the next flush",
          titles(posts) == ["Switchboard: phones unreachable"] * 2
          and "Sent late" in posts[1][1] and nr.pending() == [])
    check("late card: precondition — the push failed", titles(pushes) == ["Switchboard: phones down"])
    saved = json.load(open(path))
    check("late card: once posted, the latch says it was shown, with its 'down' time",
          saved["alerted"] is True and saved["announced"] is True
          and isinstance(saved["down_at"], int))
    check(f"late card: ...out on the card alone, its push refused ({saved})",
          saved.get("out") == ["card"])
    # Restart with the outage still on, then the phones back.
    nr.clear()
    p2 = []
    second = _drive_samples([(_S_ALL_DOWN, [])] * 4 + [(_S_UP, [])] * 2, target=_TARGET,
                            pushes=p2, retry=nr, state_path=path)
    check("late card: no second 'down' card or push after the restart, and no 'phones "
          "back' push for a 'phones down' push that was refused",
          titles(second) == ["Switchboard: phones recovered"] and titles(p2) == [])
    # Restart with every phone already back: the recovery still comes.
    path, _posts, _p = first_run()
    nr.clear()
    p2 = []
    second = _drive_samples([(_S_UP, [])] * 3, target=_TARGET, pushes=p2, retry=nr,
                            state_path=path)
    check("late card: after a restart into a recovered fleet the recovery card still "
          "comes, with no push",
          titles(second) == ["Switchboard: phones recovered"] and titles(p2) == [])
    # A card the retry gave up on was never shown: raised again after a restart.
    path = os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    nr.clear()
    real_window = nr.RETRY_FOR
    try:
        nr.RETRY_FOR = -1                          # the first refused retry drops it
        _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])],
                       target=_TARGET, pushes=[], push_ok=False, notify_ok=False, retry=nr,
                       state_path=path)
        dropped = nr.status("switchboard_link_outage")
    finally:
        nr.RETRY_FOR = real_window
    check("dropped card: precondition — the retry gave up on it", dropped == "dropped")
    check("dropped card: the latch still says it was not shown",
          json.load(open(path))["announced"] is False)
    nr.clear()
    p2 = []
    second = _drive_samples([(_S_ALL_DOWN, [])] * 4 + [(_S_UP, [])] * 2, target=_TARGET,
                            pushes=p2, retry=nr, state_path=path)
    check("dropped card: after the restart the outage is raised, then its recovery",
          titles(second) == ["Switchboard: phones unreachable", "Switchboard: phones recovered"])
    nr.clear()


def test_no_served_text_says_a_restart_delays_the_recovery_by_one_sample() -> None:
    """After a restart the recovery needs two settled clear samples of the
    restarted process, and the first comes an interval after its warm-up, so a
    restart between the two clear samples delays the 'up' by one to two
    sample intervals plus the warm-up (591 s at 300 s, measured), not "a
    sample"."""
    root = P_PATH.parents[5]
    served = [root / "docs" / "reference" / "health-monitoring.md", root / "CHANGELOG.md",
              root.parent / "README.md"]
    for path in served:
        text = " ".join(path.read_text(encoding="utf-8").split())
        check(f"restart delay: {path.name} does not say the recovery is delayed by a sample",
              "delays the recovery by a sample" not in text
              and "delays the 'up' by a sample" not in text)
    doc = " ".join(__import__("inspect").getdoc(pm.outage_transition).split())
    check("restart delay: nor does outage_transition's docstring",
          "delays the 'up' by a sample" not in doc)


def test_no_served_text_promises_a_critical_alert_for_a_wake_up_that_cannot_ring() -> None:
    """During a phone outage a wake-up whose room is unregistered is deferred
    every tick, then missed once its grace runs out, and a missed wake-up posts
    only the silent 'missed wake-up' card (scheduler._flush_missed_notifications).
    The critical push covers a wake-up that rang and was not delivered. So the
    outage push being non-critical must not be explained by a critical alert
    the wake-up would get: in exactly that case it gets none."""
    root = P_PATH.parents[5]
    served = [root / "docs" / "reference" / n for n in
              ("wake-ups-and-clock.md", "health-monitoring.md", "configuration.md")]
    served += [root / "DOCS.md", root / "CHANGELOG.md", root / "translations" / "en.yaml",
               root.parent / "README.md"]
    for path in served:
        text = " ".join(path.read_text(encoding="utf-8").split())
        check(f"wake-up claim: {path.name} makes no promise for a wake-up that fails to ring",
              "fails to ring still escalates" not in text
              and "still escalates with its own critical" not in text)
    doc = " ".join(__import__("inspect").getdoc(pm._notify_outage).split())
    check("wake-up claim: nor does the outage alert's docstring",
          "escalates with its own critical" not in doc)


def test_the_docs_name_the_cards_that_carry_the_cause() -> None:
    """The 'down' card says what is down and what follows; only the healed and
    update cards carry the warning about a cause."""
    t1 = 1794103612.0
    down = {"kind": "down", "nid": "n", "exts": _ALL9, "down": _ALL9, "at": t1, "still": _ALL9}
    for summ in (_ROUTER_REBOOT, _HEALTHY):
        msg = pm.mass_drop_card(down, summ, t1, _WIRED8)[1]
        check("cause doc: the 'down' card has no cause sentence",
              "warning about" not in msg and "gateway or its uplink" not in msg)
    doc = " ".join((P_PATH.parents[5] / "docs" / "reference" / "health-monitoring.md")
                   .read_text(encoding="utf-8").split())
    check("cause doc: the page does not say every card ends with a cause",
          "Each card ends by calling the drop a warning" not in doc)
    check("cause doc: it names the healed and update cards",
          "The healed and update cards end by calling the drop a warning" in doc)


# --------------------------------------------------------------------------- #
# v0.119.0 — the outage alert clears below where it fires.
#
# It cleared on the first settled sample under the entry threshold T (5 of the
# 9 phones that register), so a fleet hovering at T alternated: four GXW ports
# dead and a fifth re-registering every 15 minutes gave four 'phones down' and
# four 'phones back' pushes in 100 minutes, every 'phones back' reading "5 of 9
# phones are reachable again" while four could not ring.
# --------------------------------------------------------------------------- #
def _down_of(*down):
    """The plant's own summary with `down` (wired ports or the cordless) down."""
    return _sum([e for e in _ALL9 if e not in down])


_FOUR = ("11", "12", "13", "14")


def test_the_outage_clears_only_well_below_where_it_fires() -> None:
    check("hysteresis: T is 5 of the 9 that register; it clears at 3",
          pm.outage_threshold(_S_UP) == 5
          and [pm.outage_is_clear(_down_of(*_WIRED8[:n])) for n in range(6)]
          == [True, True, True, True, False, False])
    check("hysteresis: four down is the band, neither an outage nor clear",
          not pm.is_mass_outage(_down_of(*_FOUR)) and not pm.outage_is_clear(_down_of(*_FOUR)))
    check("hysteresis: a small fleet's band — 3 of 4 fires, 1 of 4 clears",
          pm.outage_threshold({"expected": 4}) == 3
          and pm.outage_is_clear({"expected": 4, "unreachable": 1})
          and not pm.outage_is_clear({"expected": 4, "unreachable": 2}))
    check("hysteresis: an empty summary is clear", pm.outage_is_clear({}))
    five, four, three = _down_of(*_FOUR, "15"), _down_of(*_FOUR), _down_of(*_FOUR[:3])
    st = {}
    seq = [five, five, four, four, five, five, four, three, four, three, five, three, three,
           four, five, five]
    events = [pm.outage_transition(s, st) for s in seq]
    check("hysteresis: one 'down'; nothing while it wanders in the band or back "
          "over T; a band or outage sample restarts the clearing pair; 'up' only on "
          "two consecutive clear samples; a new outage after",
          events == ["", "down", "", "", "", "", "", "", "", "", "", "", "up", "", "", "down"])
    st = {}
    check("hysteresis: unlatched, the band raises nothing however long it lasts",
          [pm.outage_transition(four, st) for _ in range(6)] == [""] * 6)


def test_a_fleet_hovering_at_the_threshold_pushes_once_and_recovers_once() -> None:
    """The 100-minute shape through run(): four ports dead, a fifth down for 15
    minutes and back for 15, at the 300 s cadence; then everything back."""
    five, four = _down_of(*_FOUR, "15"), _down_of(*_FOUR)
    samples = [(_S_UP, [])] + [((five if (i // 3) % 2 == 0 else four), []) for i in range(20)]
    pushes = []
    notes = _drive_samples(samples + [(_S_UP, [])] * 2, target=_TARGET, pushes=pushes)
    check("hover: one 'phones down' push, and one 'phones back' only once all are back",
          [t for t, _m, _k in pushes] == ["Switchboard: phones down", "Switchboard: phones back"])
    check("hover: the recovery push says all of them",
          len(pushes) == 2 and pushes[1][1] == "All 9 phones are reachable again.")
    check("hover: the cards match: one outage, one recovery",
          [t for t, _m in notes] == ["Switchboard: phones unreachable",
                                     "Switchboard: phones recovered"])
    pushes = []
    _drive_samples(samples, target=_TARGET, pushes=pushes)
    check("hover: no 'phones back' while four phones cannot ring",
          [t for t, _m, _k in pushes] == ["Switchboard: phones down"])


def test_a_staggered_recovery_names_the_phones_still_down() -> None:
    """Ports re-register one at a time. The recovery comes on the second clear
    sample, and with phones still down it names them."""
    stages = [_down_of(*_WIRED8[:k]) for k in (8, 8, 7, 6, 5, 4, 3, 2, 1, 0)]
    pushes = []
    notes = _drive_samples([(_S_UP, [])] + [(s, []) for s in stages], target=_TARGET,
                           pushes=pushes)
    ups = [m for t, m, _k in pushes if t == "Switchboard: phones back"]
    check("stagger: one recovery push, on the second sample with at most three down",
          ups == ["7 of 9 phones are reachable again; still down: exts 11, 12."])
    check("stagger: the recovery card names them too",
          [m for t, m in notes if t == "Switchboard: phones recovered"]
          == ["Phones recovered — 7 of 9 reachable; still down: exts 11, 12."])
    check("stagger: nothing more when the last two come back",
          [t for t, _m, _k in pushes] == ["Switchboard: phones down", "Switchboard: phones back"])


def test_a_cycle_with_no_sample_does_not_break_the_clearing_pair() -> None:
    """'Consecutive' counts samples, as the 'down' does: an AMI-down cycle says
    nothing about the phones."""
    notes = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, []),
                            (None, []), (_S_UP, [])])
    check("no sample: the recovery comes on the next clear sample after the gap",
          [t for t, _m in notes] == ["Switchboard: phones unreachable",
                                     "Switchboard: phones recovered"])
    notes = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, []),
                            (_down_of(*_FOUR), []), (_S_UP, [])])
    check("band: a sample in the band between the two restarts the pair",
          [t for t, _m in notes] == ["Switchboard: phones unreachable"])


def test_a_restart_mid_recovery_neither_loses_nor_repeats_the_up() -> None:
    def latch_file():
        return os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")
    titles = lambda xs: [x[0] for x in xs]  # noqa: E731
    # One clear sample in, then the restart.
    path, p1, p2, p3 = latch_file(), [], [], []
    first = _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, [])],
                           target=_TARGET, pushes=p1, state_path=path)
    check("mid-recovery: precondition — the outage is out, its recovery not yet",
          titles(first) == ["Switchboard: phones unreachable"] and titles(p1) == ["Switchboard: phones down"]
          and json.load(open(path))["alerted"] is True)
    second = _drive_samples([(_S_UP, [])] * 3, target=_TARGET, pushes=p2, state_path=path)
    check("mid-recovery: the restarted process sends the recovery once, card and push",
          titles(second) == ["Switchboard: phones recovered"]
          and titles(p2) == ["Switchboard: phones back"])
    check("mid-recovery: ...and clears the latch on disk", json.load(open(path))["alerted"] is False)
    third = _drive_samples([(_S_UP, [])] * 3, target=_TARGET, pushes=p3, state_path=path)
    check("mid-recovery: a later restart sends nothing", third == [] and p3 == [])
    # In the band at the restart, back over T after it, then down to three.
    path, p1, p2 = latch_file(), [], []
    four, five, three = _down_of(*_FOUR), _down_of(*_FOUR, "15"), _down_of(*_FOUR[:3])
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (four, [])],
                   target=_TARGET, pushes=p1, state_path=path)
    second = _drive_samples([(four, []), (five, []), (five, []), (four, []), (three, []),
                             (three, [])], target=_TARGET, pushes=p2, state_path=path)
    check("band restart: no second 'down' for the outage already out",
          titles(p2) == ["Switchboard: phones back"]
          and titles(second) == ["Switchboard: phones recovered"])
    check("band restart: the recovery names the three still down",
          p2 and p2[0][1] == "6 of 9 phones are reachable again; still down: exts 11, 12, 13.")
    # The recovery sent before the restart is not sent again after it.
    path, p2 = latch_file(), []
    _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, []), (_S_UP, []), (_S_UP, [])],
                   target=_TARGET, state_path=path)
    second = _drive_samples([(_S_UP, [])] * 3, target=_TARGET, pushes=p2, state_path=path)
    check("after recovery: a restart sends nothing", second == [] and p2 == [])


# --------------------------------------------------------------------------- #
# v0.119.1: the fleet-outage latch and the host's boot. Home Assistant Core
# keeps persistent notifications in memory and restarts with the host, so a
# host reboot empties the drawer, and the restarted rtpmon still trusted a
# shown latch under 7 days old. And the latch file is in /data/state, which
# the asterisk user can write, so what it holds must never stop the loop, nor
# a save write through a name planted beside it.
# --------------------------------------------------------------------------- #
_processes = {"n": 0}


def _process():
    """A fresh copy of the poller, module state and all: what a restarted
    add-on runs. Loaded under its own name and not left in sys.modules, and
    the webui path its import adds is taken back out."""
    _processes["n"] += 1
    name = f"rtpmon_poller_process_{_processes['n']}"
    path_before = list(sys.path)
    try:
        return SourceFileLoader(name, str(P_PATH)).load_module()
    finally:
        sys.path[:] = path_before
        sys.modules.pop(name, None)


def _nr_copy(name):
    nr = SourceFileLoader(name, str(P_PATH.parents[1] / "webui" / "notify_retry.py")).load_module()
    sys.modules.pop(name, None)
    nr.clear()
    return nr


def _outage_file():
    return os.path.join(tempfile.mkdtemp(prefix="sb-outage-"), "link-outage.json")


def _lives(*runs, state=None):
    """run() through restarts: each run is a dict of _drive_samples arguments
    (`samples` and any others; `target` defaults to _TARGET), run by a fresh
    poller (_process) with a fresh notify_retry (the queue dies with the
    process), against ONE latch file, on _BOOT_A unless it gives its own
    `boot` (a host reboot). Returns ([(card titles, push titles, the latch's
    stderr lines (the saved alert's, the boot id's), the latch file's content
    or None, all of stderr) per run], the latch file). A run's `retry` False
    runs it with no notify_retry."""
    import io
    state = state or _outage_file()
    out = []
    for r in runs:
        r, pushes, err, real_err = dict(r), [], io.StringIO(), sys.stderr
        r.setdefault("target", _TARGET)
        retry = r.pop("retry", None)
        try:
            sys.stderr = err
            notes = _drive_samples(r.pop("samples"), pushes=pushes, state_path=state,
                                   mod=_process(), retry=(_nr_copy("notify_retry_rtpmon_life")
                                                          if retry is None else retry),
                                   **r)
        finally:
            sys.stderr = real_err
        full = err.getvalue()
        log = "".join(ln for ln in full.splitlines(True)
                      if "saved fleet-outage alert" in ln or "boot id" in ln)
        held = None
        if os.path.exists(state):
            with open(state, encoding="utf-8") as fh:
                held = json.load(fh)
        out.append(([t for t, _m in notes], [t for t, _m, _k in pushes], log, held, full))
    return out, state


_OUT_CARD, _BACK_CARD = "Switchboard: phones unreachable", "Switchboard: phones recovered"
_OUT_PUSH, _BACK_PUSH = "Switchboard: phones down", "Switchboard: phones back"
_OUTAGE = [(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])]       # 'down' on cycle 2
_STILL_DOWN_THEN_BACK = [(_S_ALL_DOWN, [])] * 4 + [(_S_UP, [])] * 2


_BACK_UNSURE = (" The latest outage alert is not recorded as shown, so it may not "
                "have been.")
_BACK_AGAIN = [(_S_UP, [])] * 3                                     # 'up' on cycle 2


def _lives_msgs(*runs, state=None):
    """_lives, plus each run's card messages."""
    import types as _t
    msgs: list = []
    real = _drive_samples.__globals__["_drive_samples"]

    def _spy(samples, **kw):
        notes = real(samples, **kw)
        msgs.append([m for _t2, m in notes])
        return notes
    _drive_samples.__globals__["_drive_samples"] = _spy
    try:
        out, state = _lives(*runs, state=state)
    finally:
        _drive_samples.__globals__["_drive_samples"] = real
    return out, state, msgs


def test_a_down_sent_and_never_confirmed_is_closed_after_a_restart() -> None:
    """v0.130.6. The 'down' card and push are sent and Home Assistant answers
    neither (nor the card's retry): either may have reached the reader. The
    latch says so (not shown; unconfirmed on both). Restarted with the phones
    back, two settled clear samples close it, card and push, and the card says
    the 'down' may not have been shown. Before, the latch was taken for one
    never shown, and a 'down' card that had landed stayed up."""
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE + [(_S_ALL_DOWN, [])],
                                       "notify_ok": None, "push_ok": None},
                                      {"samples": _BACK_AGAIN})
    check(f"unconfirmed: precondition — the 'down' was sent, card and push ({r1[0]}, {r1[1]})",
          r1[0][:1] == [_OUT_CARD] and r1[1] == [_OUT_PUSH])
    check(f"unconfirmed: on disk, not shown, unconfirmed on both ({r1[3]})",
          r1[3].get("alerted") is True and r1[3].get("announced") is False
          and r1[3].get("unconfirmed") == ["card", "push"])
    check(f"unconfirmed: closed, card and push ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [_BACK_PUSH])
    check(f"unconfirmed: the card says the 'down' may not have been shown ({msgs[1]})",
          len(msgs[1]) == 1 and msgs[1][0].endswith(_BACK_UNSURE))
    check(f"unconfirmed: the latch is cleared ({r2[3]})", r2[3].get("alerted") is False)
    check("unconfirmed: the restart says what it restored, with no value",
          "restored the fleet-outage alert raised before the restart, not recorded as "
          "shown on its card and phone push: with link health alerts on, it is raised again "
          "if a check finds the phones still down and closed if one finds them back\n"
          in r2[4])


def test_a_restored_unconfirmed_down_closes_only_the_channels_that_may_have_landed() -> None:
    """The 'up' goes only where the 'down' may be: a recovery push for a
    'down' push that was refused would close an alert its reader never had,
    and a card for one Home Assistant refused on every post is the same."""
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE, "notify_ok": None, "push_ok": False},
                                      {"samples": _BACK_AGAIN})
    check(f"card only: saved ({r1[3]})", r1[3].get("unconfirmed") == ["card"])
    check(f"card only: the card closes it, no push ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [])
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE + [(_S_ALL_DOWN, [])],
                                       "notify_ok": False, "push_ok": None},
                                      {"samples": _BACK_AGAIN})
    check(f"push only: saved ({r1[3]})", r1[3].get("unconfirmed") == ["push"])
    check(f"push only: the push closes it, no card ({r2[0]}, {r2[1]})",
          r2[0] == [] and r2[1] == [_BACK_PUSH])
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE, "notify_ok": False, "push_ok": False},
                                      {"samples": _BACK_AGAIN})
    check(f"control: refused on both -> no key, nothing posted ({r1[3]}, {r2[0]}, {r2[1]})",
          "unconfirmed" not in r1[3] and r2[0] == [] and r2[1] == [])


def test_a_down_sent_and_never_confirmed_still_down_after_a_restart_is_raised_again() -> None:
    """The phones are still down after the restart: the 'down' may never have
    been seen, so it is raised again, card and push, on the second settled
    outage sample, in its own words, and saved as shown. Then its recovery,
    with no note: that 'down' was confirmed."""
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE, "notify_ok": None, "push_ok": None},
                                      {"samples": _STILL_DOWN_THEN_BACK})
    check(f"still down: raised again, then recovered ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD, _BACK_CARD] and r2[1] == [_OUT_PUSH, _BACK_PUSH])
    check(f"still down: no note on either card ({msgs[1]})",
          all(_BACK_UNSURE not in m for m in msgs[1]))


def test_a_down_card_refused_then_unanswered_on_retry_is_closed_after_a_restart() -> None:
    """Refused at first (kept, not shown), then its retry is sent and not
    answered: from then the card may be in the drawer, and the latch is
    rewritten to list it as unconfirmed. Restarted with the phones back, it
    is closed."""
    (r1, r2), _s, msgs = _lives_msgs(
        {"samples": _OUTAGE + [(_S_ALL_DOWN, [])], "push_ok": False,
         "notify_ok": lambda k: False if k == 1 else None},
        {"samples": _BACK_AGAIN})
    check(f"retry unanswered: precondition — refused, re-posted ({r1[0]})",
          r1[0] == [_OUT_CARD, _OUT_CARD])
    check(f"retry unanswered: the latch lists the card ({r1[3]})",
          r1[3].get("announced") is False and r1[3].get("unconfirmed") == ["card"])
    check(f"retry unanswered: closed, card only ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [])


def test_an_unconfirmed_down_with_no_retry_module_is_still_closed_after_a_restart() -> None:
    """With no notify_retry the card is posted once (_send's fallback), and its
    None still reaches the latch: the card is listed, and closed after the
    restart."""
    (r1, r2), _s, _m = _lives_msgs({"samples": _OUTAGE, "notify_ok": None, "push_ok": False,
                                    "retry": False},
                                   {"samples": _BACK_AGAIN, "retry": False})
    check(f"no retry module: the card is listed ({r1[3]})", r1[3].get("unconfirmed") == ["card"])
    check(f"no retry module: closed, card only ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [])


def test_a_refused_down_that_replaced_an_unanswered_card_is_closed_after_a_restart() -> None:
    """The first outage's 'down' card got no answer; every post after it is
    refused: its 'up', then a second outage's 'down'. Each replaced the one
    before by id in notify_retry, so the first card, which may have landed, is
    still the one in the drawer. The latch says so from the second 'down'
    itself, so a restart in that very cycle closes it."""
    seq = _OUTAGE + [(_S_UP, [])] * 2 + [(_S_ALL_DOWN, [])] * 2
    (r1, r2), _s, _m = _lives_msgs({"samples": seq, "push_ok": False,
                                    "notify_ok": lambda k: None if k == 1 else False},
                                   {"samples": _BACK_AGAIN})
    check(f"carried: precondition — the last post is the second 'down', after an 'up' ({r1[0]})",
          r1[0][-1:] == [_OUT_CARD] and _BACK_CARD in r1[0])
    check(f"carried: the latch lists the card ({r1[3]})",
          r1[3].get("announced") is False and r1[3].get("unconfirmed") == ["card"])
    check(f"carried: closed after the restart ({r2[0]})", r2[0] == [_BACK_CARD])


def test_an_unconfirmed_down_raised_again_and_refused_is_still_closed_after_a_second_restart() -> None:
    """Review round 1 (v0.130.6). Life 1: the 'down' card and push got no
    answer. Life 2, after a restart, the phones are still down: the 'down' is
    raised again and Home Assistant refuses it. Life 1's card and push may
    still be out, so the latch keeps listing both, and life 3, after a second
    restart with the phones back, closes them. Before, the refused re-raise
    dropped the list and life 3 posted nothing. A re-raise whose push gets no
    answer keeps the card listed too, and one muted (alerts off, nothing
    sent) keeps the list as it was."""
    still_down = [(_S_ALL_DOWN, [])] * 3                               # 'down' on cycle 2
    for label, life_2 in (("refused", {"notify_ok": False, "push_ok": False}),
                          ("card refused, push unanswered", {"notify_ok": False, "push_ok": None}),
                          ("muted", {"alerts": False})):
        (_r1, r2, r3), _s = _lives({"samples": _OUTAGE, "notify_ok": None, "push_ok": None},
                                   {"samples": still_down, **life_2},
                                   {"samples": _BACK_AGAIN})
        check(f"second restart ({label}): life 2's latch lists both ({r2[3]})",
              r2[3].get("alerted") is True and r2[3].get("announced") is False
              and r2[3].get("unconfirmed") == ["card", "push"])
        check(f"second restart ({label}): life 3 closes card and push ({r3[0]}, {r3[1]})",
              r3[0] == [_BACK_CARD] and r3[1] == [_BACK_PUSH])


def test_a_refused_down_over_an_accepted_card_is_closed_after_a_restart() -> None:
    """Review round 1: the first 'down' card was ACCEPTED; its 'up' card was
    refused on every post, so the 'down' card is still in the drawer; a second
    'down' is refused too. Saved as never shown (before v0.130.6), a restart
    with the phones back left 'phones unreachable' up. The card is listed as
    unconfirmed, and closed."""
    seq = _OUTAGE + [(_S_UP, [])] * 2 + [(_S_ALL_DOWN, [])] * 2
    (r1, r2), _s, _m = _lives_msgs({"samples": seq, "push_ok": False,
                                    "notify_ok": lambda k: k == 1},
                                   {"samples": _BACK_AGAIN})
    check(f"over accepted: precondition — down, up, down ({r1[0]})",
          r1[0][0] == _OUT_CARD and _BACK_CARD in r1[0] and r1[0][-1] == _OUT_CARD)
    check(f"over accepted: the card is listed ({r1[3]})",
          r1[3].get("announced") is False and r1[3].get("unconfirmed") == ["card"])
    check(f"over accepted: closed after the restart ({r2[0]})", r2[0] == [_BACK_CARD])


def test_a_restored_shown_down_whose_up_is_refused_marks_a_later_refused_down() -> None:
    """Life 1: the 'down' is shown. Life 2, after a restart: the phones come
    back and the 'up' card is refused on every post, so life 1's card is still
    in the drawer; then the phones go down again and that 'down' is refused
    too. The card is listed as unconfirmed, and life 3 closes it."""
    seq = _BACK_AGAIN + [(_S_ALL_DOWN, [])] * 2                      # 'up' on 2, 'down' on 4
    (_r1, r2, r3), _s = _lives({"samples": _OUTAGE},
                               {"samples": seq, "notify_ok": False, "push_ok": False},
                               {"samples": _BACK_AGAIN})
    check(f"restored shown: precondition — up then down, refused ({r2[0]})",
          r2[0][0] == _BACK_CARD and r2[0][-1] == _OUT_CARD)
    check(f"restored shown: the card is listed ({r2[3]})",
          r2[3].get("announced") is False and r2[3].get("unconfirmed") == ["card"])
    check(f"restored shown: life 3 closes it ({r3[0]})", r3[0] == [_BACK_CARD])


def test_a_down_shown_by_its_push_whose_card_retry_went_unanswered_marks_a_later_down() -> None:
    """The 'down' push is delivered (the alert is shown); its card is refused,
    and the card's retry gets no answer, so it may be in the drawer as well.
    The 'up' card is refused, and a second 'down' is refused on both channels:
    the card is listed as unconfirmed, and a restart with the phones back
    closes it."""
    seq = _OUTAGE + [(_S_UP, [])] * 2 + [(_S_ALL_DOWN, [])] * 2
    (r1, r2), _s, _m = _lives_msgs({"samples": seq, "push_ok": lambda k: k == 1,
                                    "notify_ok": lambda k: None if k == 2 else False},
                                   {"samples": _BACK_AGAIN})
    check(f"push shown: precondition — the first 'down' push delivered ({r1[1]})",
          r1[1][:1] == [_OUT_PUSH] and _BACK_CARD in r1[0] and r1[0][-1] == _OUT_CARD)
    check(f"push shown: the second 'down' lists the card ({r1[3]})",
          r1[3].get("announced") is False and r1[3].get("unconfirmed") == ["card"])
    check(f"push shown: closed after the restart ({r2[0]})", r2[0] == [_BACK_CARD])


def test_an_accepted_up_ends_what_a_later_refused_down_inherits() -> None:
    """The control: the first 'down' and its 'up' card are accepted (an 'up'
    refused once and posted by its retry counts the same), so no outage card
    is in the drawer. A second 'down' refused on every post is saved as never
    shown, and a restart with the phones back posts nothing."""
    for label, seq, ok in (
            ("accepted", _OUTAGE + [(_S_UP, [])] * 2 + [(_S_ALL_DOWN, [])] * 2,
             lambda k: k <= 2),
            ("posted by its retry", _OUTAGE + [(_S_UP, [])] * 3 + [(_S_ALL_DOWN, [])] * 2,
             lambda k: k in (1, 3))):
        (r1, r2), _s, _m = _lives_msgs({"samples": seq, "push_ok": False, "notify_ok": ok},
                                       {"samples": _BACK_AGAIN})
        check(f"up ended it ({label}): precondition ({r1[0]})",
              _BACK_CARD in r1[0] and r1[0][-1] == _OUT_CARD)
        check(f"up ended it ({label}): the second 'down' is never shown ({r1[3]})",
              r1[3].get("announced") is False and "unconfirmed" not in r1[3])
        check(f"up ended it ({label}): nothing after the restart ({r2[0]}, {r2[1]})",
              r2[0] == [] and r2[1] == [])


def test_an_unconfirmed_down_from_another_boot_is_not_closed() -> None:
    """A host reboot emptied the drawer: an unconfirmed latch from the
    previous boot is ignored, logged as such, as a shown one is."""
    (r1, r2), _s, _m = _lives_msgs({"samples": _OUTAGE, "notify_ok": None, "push_ok": None},
                                    {"samples": _BACK_AGAIN, "boot": _BOOT_B})
    check(f"other boot: nothing posted ({r2[0]}, {r2[1]})", r2[0] == [] and r2[1] == [])
    check(f"other boot: one line says why ({r2[2]!r})",
          r2[2].count("\n") == 1 and "host reboot" in r2[2])


def test_load_outage_latch_judges_the_unconfirmed_channels() -> None:
    """The unconfirmed list must be a non-empty list of known channels, on a
    latch not shown and not from another boot, and one more than 7 days old
    must be known to be from this one; anything else is no latch, as an
    unshown one always was. A shown latch ignores the key."""
    import tempfile as _tf
    now = 1_800_000_000.0
    p = os.path.join(_tf.mkdtemp(prefix="sb-outage-"), "link-outage.json")

    def _load(rec, boot=None):
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(rec, fh)
        return pm.load_outage_latch(p, now=now, boot=boot)
    base = {"alerted": True, "down_at": int(now - 60), "announced": False, "boot": _BOOT_A}
    check("latch: card and push", _load({**base, "unconfirmed": ["push", "card"]})
          == (False, ["card", "push"]))
    check("latch: a repeat is one", _load({**base, "unconfirmed": ["card", "card"]})
          == (False, ["card"]))
    for bad in ([], ["sms"], ["card", 1], "card", True, None, [["card"]], {"card": 1}):
        check(f"latch: {bad!r} is no latch", _load({**base, "unconfirmed": bad}) == (False, []))
    check("latch: shown ignores the key",
          _load({**base, "announced": True, "unconfirmed": ["card"]}) == (True, []))
    check("latch: too old, on a boot that cannot be told, is no latch",
          _load({**base, "down_at": int(now - 8 * 86400), "unconfirmed": ["card"]})
          == (False, []))
    check("latch: too old, on this very boot, keeps its channels",
          _load({**base, "down_at": int(now - 8 * 86400), "unconfirmed": ["card"]}, boot=_BOOT_A)
          == (False, ["card"]))
    check("latch: another boot is no latch",
          _load({**base, "unconfirmed": ["card"]}, boot=_BOOT_B) == (False, []))
    check("latch: load_outage_alerted still says False for it",
          pm.load_outage_alerted(p, now=now) is False)
    pm.save_outage_state(True, now, p, announced=False, boot=_BOOT_A, unconfirmed=["push", "x"])
    check("save: unknown channels are not written",
          json.load(open(p)).get("unconfirmed") == ["push"])
    pm.save_outage_state(True, now, p, announced=True, boot=_BOOT_A, unconfirmed=["card"])
    check("save: a shown latch has no key", "unconfirmed" not in json.load(open(p)))
    pm.save_outage_state(False, now, p, unconfirmed=["card"])
    check("save: a cleared latch has no key", "unconfirmed" not in json.load(open(p)))


def test_after_a_host_reboot_a_fleet_still_down_is_announced_again() -> None:
    """The host rebooted with every phone down. Home Assistant lost the
    'phones unreachable' card with its restart, and the restarted rtpmon took
    the saved latch for an alert already out: no card and no push while every
    phone was down. The latch now carries the host's boot id, and one from
    another boot is not restored (one line, no value): the outage is raised
    again, card and push, once, on the restarted monitor's second settled
    outage sample, and saved on the new boot. Its recovery follows."""
    (r1, r2), _s = _lives({"samples": _OUTAGE},
                          {"samples": _STILL_DOWN_THEN_BACK, "boot": _BOOT_B})
    check(f"reboot: precondition — one 'down', card and push, saved as shown on the first "
          f"boot ({r1[3]})", r1[0] == [_OUT_CARD] and r1[1] == [_OUT_PUSH]
          and r1[3].get("announced") is True and r1[3].get("boot") == _BOOT_A)
    check(f"reboot: still down -> announced again, then its recovery ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD, _BACK_CARD] and r2[1] == [_OUT_PUSH, _BACK_PUSH])
    check(f"reboot: one line says why it was not restored, with no value ({r2[2]!r})",
          r2[2].count("\n") == 1 and "host reboot" in r2[2]
          and _BOOT_A not in r2[4] and _BOOT_B not in r2[4])
    (r1, r2), _s = _lives({"samples": _OUTAGE},
                          {"samples": [(_S_ALL_DOWN, [])] * 3, "boot": _BOOT_B})
    check(f"reboot: the 'down' comes on the second settled sample, once ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD] and r2[1] == [_OUT_PUSH])
    check(f"reboot: ...and is saved as shown on the new boot ({r2[3]})",
          r2[3].get("alerted") is True and r2[3].get("announced") is True
          and r2[3].get("boot") == _BOOT_B)
    # A 'down' card Home Assistant refused and the next cycle's retry posted:
    # the latch rewritten to say it was shown carries the boot too.
    (r1, r2), _s = _lives({"samples": _OUTAGE + [(_S_ALL_DOWN, [])], "notify_ok": _RefuseFirst(),
                           "push_ok": False},
                          {"samples": [(_S_ALL_DOWN, [])] * 3, "boot": _BOOT_B})
    check(f"reboot: precondition — refused, then posted by its retry, saved as shown on the "
          f"first boot ({r1[0]}, {r1[3]})", r1[0] == [_OUT_CARD] * 2
          and r1[3].get("announced") is True and r1[3].get("boot") == _BOOT_A)
    check(f"reboot: ...not restored either: announced again ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD] and r2[1] == [_OUT_PUSH])
    root = P_PATH.parents[5]
    flat = lambda p: " ".join(p.read_text(encoding="utf-8").split())  # noqa: E731
    check("reboot: the health monitoring page says the outage alert is not restored after a "
          "host reboot", "Not restored: an outage alert raised before a host reboot"
          in flat(root / "docs" / "reference" / "health-monitoring.md"))
    # The release that says so may have been rotated into the archive.
    check("reboot: so does the changelog",
          any("The fleet-outage alert is not restored after a host reboot" in flat(root / n)
              for n in ("CHANGELOG.md", "CHANGELOG-ARCHIVE.md")))


def test_after_a_host_reboot_a_fleet_already_back_gets_no_recovery() -> None:
    """The phones are back by the time the rebooted host runs rtpmon again.
    The card went with Home Assistant's restart, so no 'phones back' is pushed
    and no recovery card is posted for it."""
    (r1, r2), _s = _lives({"samples": _OUTAGE}, {"samples": [(_S_UP, [])] * 4, "boot": _BOOT_B})
    check("back at reboot: precondition — one 'down' out", r1[0] == [_OUT_CARD])
    check(f"back at reboot: nothing posted or pushed ({r2[0]}, {r2[1]})",
          r2[0] == [] and r2[1] == [])


def test_an_add_on_restart_on_the_same_boot_still_restores_the_outage() -> None:
    """The control: an add-on restart on the same host boot, its card still
    in the drawer, raises no second 'down', and the recovery still comes."""
    (r1, r2), _s = _lives({"samples": _OUTAGE}, {"samples": _STILL_DOWN_THEN_BACK})
    check("same boot: precondition — one 'down' out", r1[0] == [_OUT_CARD] and r1[1] == [_OUT_PUSH])
    check(f"same boot: no second 'down', the recovery comes, nothing logged ({r2[:3]})",
          r2[0] == [_BACK_CARD] and r2[1] == [_BACK_PUSH] and r2[2] == "")


def test_an_outage_latch_saved_without_a_boot_is_judged_as_before() -> None:
    """A v0.119.0 file has no boot id, and with no boot id to read, at the
    'down' or at the restart, a reboot cannot be told from an add-on restart:
    a shown latch is restored as before (no second 'down'; the recovery
    comes). A start with no boot id to read says so, once."""
    v0119 = json.dumps({"alerted": True, "down_at": int(time.time()) - 600, "announced": True})
    for label, first, boot_now, lines in (
            ("a v0.119.0 file, read on a known boot", None, _BOOT_B, [0]),
            ("no boot id at the 'down'", {"samples": _OUTAGE, "boot": None}, _BOOT_B, [1, 0]),
            ("no boot id at the restart", {"samples": _OUTAGE}, None, [0, 1])):
        state = _outage_file()
        if first is None:
            with open(state, "w", encoding="utf-8") as fh:
                fh.write(v0119)
        runs = (() if first is None else (first,)) + (
            {"samples": _STILL_DOWN_THEN_BACK, "boot": boot_now},)
        lives, _s = _lives(*runs, state=state)
        check(f"{label}: no second 'down'; the recovery comes ({lives[-1][:2]})",
              lives[-1][0] == [_BACK_CARD] and lives[-1][1] == [_BACK_PUSH])
        said = [lf[2].count("boot id cannot be read") for lf in lives]
        check(f"{label}: each start without a boot id says so, once ({said})", said == lines)


def test_the_outage_latch_carries_the_boot_and_is_trusted_only_on_its_own() -> None:
    import io
    p = _outage_file()
    now = 1794103912.0
    check("boot id: the kernel's", pm.BOOT_ID_PATH == "/proc/sys/kernel/random/boot_id")
    f = os.path.join(os.path.dirname(p), "boot_id")
    with open(f, "w", encoding="ascii") as fh:
        fh.write(_BOOT_A + "\n")
    check("boot id: the file's id, without its newline", pm.read_boot_id(f) == _BOOT_A)
    for text in ("", "\n"):
        with open(f, "w", encoding="ascii") as fh:
            fh.write(text)
        check(f"boot id: {text!r} is unknown", pm.read_boot_id(f) is None)
    with open(f, "wb") as fh:
        fh.write(b"\xff\xfe\n")
    check("boot id: undecodable is unknown, never raises", pm.read_boot_id(f) is None)
    check("boot id: no such file is unknown", pm.read_boot_id(f + ".missing") is None)
    check("boot id: a directory is unknown", pm.read_boot_id(os.path.dirname(p)) is None)
    pm.save_outage_state(True, now - 60, p, announced=True, boot=_BOOT_A)
    with open(p, encoding="utf-8") as fh:
        saved = json.load(fh)
    check(f"save: the alert carries the boot it was raised on ({saved})",
          saved == {"alerted": True, "down_at": int(now - 60), "announced": True, "boot": _BOOT_A})
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        same = pm.load_outage_alerted(p, now, boot=_BOOT_A)
        other = pm.load_outage_alerted(p, now, boot=_BOOT_B)
    finally:
        sys.stderr = real_err
    check("load: restored on its own boot, not on another", same is True and other is False)
    check(f"load: ...the other logged once, with no boot id ({err.getvalue()!r})",
          err.getvalue().count("\n") == 1 and "host reboot" in err.getvalue()
          and _BOOT_A not in err.getvalue() and _BOOT_B not in err.getvalue())
    check("load: no boot id now -> restored, as before", pm.load_outage_alerted(p, now) is True)
    pm.save_outage_state(True, now - 60, p, announced=True)
    with open(p, encoding="utf-8") as fh:
        check("save: with no boot id read, none is saved", json.load(fh)["boot"] is None)
    check("load: saved with no boot id -> restored on any boot",
          pm.load_outage_alerted(p, now, boot=_BOOT_B) is True)
    pm.save_outage_state(False, now, p, announced=True, boot=_BOOT_A)
    with open(p, encoding="utf-8") as fh:
        check("save: the cleared latch carries no boot",
              json.load(fh) == {"alerted": False, "down_at": None, "announced": False,
                                "boot": None})
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"alerted": True, "down_at": int(now) - 60, "announced": True, "boot": 7}, fh)
    err = io.StringIO()
    try:
        sys.stderr = err
        got = (pm.load_outage_alerted(p, now, boot=_BOOT_A), pm.load_outage_alerted(p, now))
    finally:
        sys.stderr = real_err
    check("load: a boot id that is not text is malformed, on any boot", got == (False, False))
    check(f"load: ...logged each time, with no value ({err.getvalue()!r})",
          err.getvalue().count("\n") == 2 and "7" not in err.getvalue())
    # The 'down' time's bounds: an alert is dated when it is raised, so never
    # after now, and is trusted for 7 days.
    err = io.StringIO()
    try:
        sys.stderr = err
        for at, want in ((now, True), (now + 1, False), (now - 7 * 86400, True),
                         (now - 7 * 86400 - 1, False)):
            pm.save_outage_state(True, at, p, announced=True, boot=_BOOT_A)
            check(f"load: a 'down' {at - now:+.0f} s from now -> {want}",
                  pm.load_outage_alerted(p, now, boot=_BOOT_A) is want)
    finally:
        sys.stderr = real_err


_HUGE = "9" * 400                          # a JSON integer too large for a float
# JSON nested too deep for json.load, which raises RecursionError (not a
# ValueError) on it: at the recursion limit, or, from Python 3.14, once the C
# stack runs short.
_DEEP = "[" * 10 ** 6 + "]" * 10 ** 6


def test_no_saved_outage_file_can_stop_the_loop_or_hold_an_outage_unannounced() -> None:
    """A 'down' time too large for a float made float() raise OverflowError,
    and a file nested too deep to parse made json.load raise RecursionError:
    neither was caught, so rtpmon died at every start and s6 restarted it into
    the same file. A 'down' time of infinity, NaN or later than now passed the
    7-day check (now minus it is never above the bound) and was restored, so
    an outage still on raised no card for as long as the file stayed. Each is
    now ignored and the outage is announced: a bad 'down' time with one line
    and no value, the file that cannot be parsed silently, as any corrupt
    file."""
    recent = int(time.time()) - 600
    rec = '{"alerted": true, "down_at": %s, "announced": true}'
    files = {"a 'down' time too large for a float": (rec % _HUGE, 1),
             "nested too deep to parse": (_DEEP, 0),
             "a 'down' time of infinity": (rec % "1e400", 1),
             "a 'down' time of NaN": (rec % "NaN", 1),
             "a 'down' time an hour after now": (rec % (recent + 4200), 1),
             "the control, a 'down' 10 minutes ago": (rec % recent, 0)}
    for why, (text, lines) in files.items():
        state = _outage_file()
        with open(state, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            (r1,), _s = _lives({"samples": [(_S_ALL_DOWN, [])] * 3}, state=state)
        except Exception as e:  # noqa: BLE001 — the defect: run() died at its start
            r1 = ([], [], f"run() raised {type(e).__name__}", None, "")
        control = why.startswith("the control")
        check(f"{why}: {'restored' if control else 'ignored'} ({r1[:3]})",
              (r1[0], r1[1]) == (([], []) if control else ([_OUT_CARD], [_OUT_PUSH])))
        check(f"{why}: {lines} line(s), no value ({r1[2]!r})",
              r1[2].count("\n") == lines and r1[2].count("ignoring") == lines
              and _HUGE not in r1[4] and "1e400" not in r1[4])


def _across_mounts(system_tmp, save):
    """save() as on the add-on container's mounts: its /tmp is on the overlay
    root and /data a bind mount of its own, and rename(2) refuses to move a
    file between two mounts (EXDEV). Modelled: the system temporary directory
    moved to `system_tmp`, and os.replace refusing, with EXDEV, to move a file
    between two directories. Returns save()'s result and the directories
    os.replace was asked to move a file from. (test_devhealth has the same.)"""
    import errno
    system_tmp.mkdir(parents=True, exist_ok=True)
    real_replace, real_tempdir, moved = os.replace, tempfile.tempdir, []

    def replace(src, dst, *a, **k):
        here, there = (os.path.dirname(os.path.abspath(x)) for x in (src, dst))
        moved.append(here)
        if here != there:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), src, None, dst)
        return real_replace(src, dst, *a, **k)
    try:
        tempfile.tempdir, os.replace = str(system_tmp), replace
        return save(), moved
    finally:
        tempfile.tempdir, os.replace = real_tempdir, real_replace


def test_an_outage_save_never_writes_through_a_name_planted_beside_the_file(tmp_path) -> None:
    """rtpmon runs as root and /data/state is writable by the asterisk user.
    The save wrote `<file>.tmp`, a fixed name, with open(): a link planted at
    that name sent root's write wherever it pointed, and os.replace then put
    the link itself in the latch file's place. The temporary file is now
    mkstemp's, as the link-health ledger's is, and none is left behind when a
    save fails."""
    victim = tmp_path / "victim"
    victim.write_text("not rtpmon's", encoding="utf-8")
    p = tmp_path / "link-outage.json"
    os.symlink(victim, str(p) + ".tmp")
    now = 1794103912.0
    check("planted: the save succeeds",
          pm.save_outage_state(True, now, str(p), announced=True, boot=_BOOT_A) is True)
    check("planted: the file the link points at is untouched",
          victim.read_text(encoding="utf-8") == "not rtpmon's")
    with open(p, encoding="utf-8") as fh:
        held = json.load(fh)
    check(f"planted: the latch file is a regular file of its own, holding the latch ({held})",
          p.is_file() and not p.is_symlink()
          and held == {"alerted": True, "down_at": int(now), "announced": True, "boot": _BOOT_A})
    check(f"planted: readable by root alone, its only reader ({oct(os.stat(p).st_mode)})",
          (os.stat(p).st_mode & 0o777) == 0o600)
    # A temporary file made in the system temporary directory, not beside the
    # latch file, could never be moved into /data/state in the container, and
    # no latch would ever be saved.
    on_data = tmp_path / "state" / "link-outage.json"
    saved, moved = _across_mounts(
        tmp_path / "system-tmp",
        lambda: pm.save_outage_state(True, now, str(on_data), announced=True, boot=_BOOT_A))
    check(f"beside: the save succeeds, the system temporary directory on another mount ({saved})",
          saved is True and json.loads(on_data.read_text(encoding="utf-8")) == held)
    check(f"beside: its temporary file was made in the latch file's directory ({moved})",
          moved == [str(on_data.parent)])
    blocked = tmp_path / "blocked"
    (blocked / "link-outage.json").mkdir(parents=True)
    check("failed move: a directory at the file's name refuses the save",
          pm.save_outage_state(True, now, str(blocked / "link-outage.json")) is False)
    check("failed move: ...leaving no temporary file", os.listdir(blocked) == ["link-outage.json"])
    real_unlink = os.unlink

    def gone(p, *a, **k):
        raise FileNotFoundError(p)                 # removed by another before the clean-up
    try:
        os.unlink = gone
        refused = pm.save_outage_state(True, now, str(blocked / "link-outage.json"))
    except Exception as e:  # noqa: BLE001 — run() calls it unguarded, so it must never raise
        refused = e
    finally:
        os.unlink = real_unlink
    check(f"failed clean-up: still refused, never raised ({refused!r})", refused is False)


# --------------------------------------------------------------------------- #
# v0.130.3 — the first sample after a restart.
# --------------------------------------------------------------------------- #
def _restart_sample(statuses):
    """build_phone_health over the live roster, each phone in `statuses`
    registered with that ContactList status (RTT `nan` unless Reachable), and
    ext 20 configured but never registered, as on the live system."""
    exts = _ALL9 + ["20"]
    eps = [{"name": e, "state": "Not in use", "channels": ""} for e in exts]
    contacts = {e: {"status": st, "uri": f"sip:{e}@192.0.2.10:5060",
                    "rtt": "2500" if st == "Reachable" else "nan"}
                for e, st in statuses.items()}
    return pm.build_phone_health(eps, contacts, {})


def test_the_first_sample_after_a_restart_is_not_a_fleet_outage() -> None:
    """★ 2026-12-12. The link history held 9 `NonQualified` rows in two days, all
    in the first sample after the add-on restart, one per phone. That sample read
    every phone unreachable: each link sensor and both rollups said
    'unavailable' for about 16 s, and the rollup named all nine down. They had
    registered; their first qualify had not come back yet."""
    phones = _restart_sample({e: "NonQualified" for e in _ALL9})
    summ = pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
    check("restart: all nine are reachable and pending, none down",
          summ["reachable"] == 9 and summ["pending_exts"] == _ALL9
          and summ["unreachable_exts"] == ["20"] and summ["down_wired_exts"] == []
          and summ["down_other_exts"] == [])
    check("restart: not a mass outage", not pm.is_mass_outage(summ))
    out = _published(summ, phones)
    check("restart: every phone's sensor reads unknown, not unavailable",
          all(out[f"sensor.switchboard_link_{e}"][0] == "unknown" for e in _ALL9))
    check("restart: ...and the never-registered ext 20 still reads offline",
          out["sensor.switchboard_link_20"][0] == "offline")
    check("restart: neither rollup says unavailable",
          out["sensor.switchboard_link_health"][0] == "unknown"
          and out["sensor.switchboard_wired_link_health"][0] == "unknown")
    check("restart: warm-up waits for all nine, whatever else it knows",
          pm.warmup_holdouts(summ, _WIRED8, _EVER9) == sorted(_ALL9)
          and pm.warmup_holdouts(summ, [], set()) == sorted(_ALL9))
    check("restart: so warm-up does not settle on that sample",
          not pm.warmup_done(False, -1, summ["reachable"], 1,
                             len(pm.warmup_holdouts(summ, _WIRED8, _EVER9))))


def test_a_sample_with_some_phones_still_pending() -> None:
    """Part-way through: the measured phones publish their RTT and set the
    rollups; the pending one reads unknown and still holds warm-up."""
    phones = _restart_sample({**{e: "Reachable" for e in _WIRED8}, "19": "NonQualified"})
    summ = pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
    out = _published(summ, phones)
    check("partial: the wired ports publish their RTT",
          all(out[f"sensor.switchboard_link_{e}"][0] == 2.5 for e in _WIRED8))
    check("partial: the pending cordless reads unknown",
          out["sensor.switchboard_link_19"][0] == "unknown")
    check("partial: the rollups carry the measured RTT",
          out["sensor.switchboard_link_health"][0] == 2.5
          and out["sensor.switchboard_wired_link_health"][0] == 2.5)
    check("partial: the cordless is not down, but the sample says it is partial",
          "19" not in summ["down_other_exts"] and summ["worst_rtt_is_partial"] is True)
    check("partial: warm-up still waits for the cordless",
          pm.warmup_holdouts(summ, _WIRED8, _EVER9) == ["19"])
    done = _restart_sample({e: "Reachable" for e in _ALL9})
    check("partial: and settles once it has answered",
          pm.warmup_holdouts(pm.summarize(done, _WIRED8, ever_registered=_EVER9),
                             _WIRED8, _EVER9) == [])


def test_a_failing_qualify_still_reads_unavailable() -> None:
    """The fix is for a phone not yet measured, not for one that failed."""
    phones = _restart_sample({**{e: "Reachable" for e in _WIRED8}, "19": "Unreachable"})
    summ = pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
    out = _published(summ, phones)
    check("failing: an Unreachable phone is down and reads unavailable",
          summ["down_other_exts"] == ["19"] and summ["pending_exts"] == []
          and out["sensor.switchboard_link_19"][0] == "unavailable")

def _replay_restart(first: str, then: str = "Unreachable", samples: int = 14):
    """The run() loop's order over a restart: one sample of `first`, then
    `then`, through warm-up and into settled samples. Returns the host verdict
    of every 'down' and the outage state."""
    st = {"cycles": 0, "clear": 0, "alerted": False}
    settled, prev, fired = False, -1, []
    for k in range(samples):
        phones = _restart_sample({e: first if k == 0 else then for e in _ALL9})
        summ = pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
        if pm.outage_transition(summ, st, settled) == "down":
            fired.append(pm.outage_cause_is_host(summ, st))
        holdouts = pm.warmup_holdouts(summ, _WIRED8, _EVER9)
        settled, prev = (pm.warmup_done(settled, prev, summ["reachable"], k + 1,
                                        len(holdouts)), summ["reachable"])
    return fired, st


def test_a_restart_into_an_outage_is_not_blamed_on_the_host() -> None:
    """★ v0.130.3 review. The add-on restarts while the gateway and the cordless
    are already unreachable. Its first sample has every phone pending, since the
    contacts are the ones saved before the restart; counted reachable, that
    sample was kept as the all-clear before the outage, so the outage read as
    all nine dropping together and the alert named the host. A sample with a
    pending phone is never that baseline, so the cause is judged as it is when
    the first sample already shows them down."""
    fired, st = _replay_restart("NonQualified")
    baseline, _ = _replay_restart("Unreachable")
    check("restart into an outage: one alert, not the host",
          fired == [False] and fired == baseline)
    check("restart into an outage: the pending sample was not kept",
          st.get("before_outage") is None)


def _cause_after(middle: dict) -> list:
    """Two all-clear samples, then `middle` (states by extension), then four
    with all nine unreachable: the host verdict of each 'down'."""
    st = {"cycles": 0, "clear": 0, "alerted": False}
    up = {e: "Reachable" for e in _ALL9}
    fired = []
    for phones in [up, up, middle] + [{e: "Unreachable" for e in _ALL9}] * 4:
        summ = pm.summarize(_restart_sample(phones), _WIRED8, ever_registered=_EVER9)
        if pm.outage_transition(summ, st, True) == "down":
            fired.append(pm.outage_cause_is_host(summ, st))
    return fired


def test_a_pending_sample_is_a_gap_for_the_outage_cause() -> None:
    """★ Round two of the review. A phone that has just registered again is
    pending for a sample. Keeping the older all-clear across it let a sample
    that predates what the pending one would have shown stand as the moment
    before the outage, so rtpmon named the host while devhealth, which reads the
    same sample as no reading, named the gateway. The pending sample is now a
    gap, as a cycle with no sample is, and both give the gateway wording."""
    up = {e: "Reachable" for e in _ALL9}
    check("all clear before the outage: the host", _cause_after(up) == [True])
    check("cordless pending before the outage: the gateway wording",
          _cause_after({**up, "19": "NonQualified"}) == [False])
    check("one port pending before the outage: the gateway wording",
          _cause_after({**up, "11": "NonQualified"}) == [False])
    check("cordless already down, a port pending: the gateway wording",
          _cause_after({**up, "19": "Unreachable", "11": "NonQualified"}) == [False])
    st = {"cycles": 0, "clear": 0, "alerted": False}
    pm.outage_transition(pm.summarize(_restart_sample(up), _WIRED8,
                                      ever_registered=_EVER9), st, True)
    pm.outage_transition(pm.summarize(_restart_sample({**up, "19": "NonQualified"}),
                                      _WIRED8, ever_registered=_EVER9), st, True)
    check("pending blip: the baseline is dropped", "last_clear" not in st)


def test_the_rollup_names_its_pending_phones() -> None:
    phones = _restart_sample({**{e: "Reachable" for e in _WIRED8}, "19": "NonQualified"})
    summ = pm.summarize(phones, _WIRED8, ever_registered=_EVER9)
    attrs = _published(summ, phones)["sensor.switchboard_link_health"][1]
    check("rollup: pending_exts published", attrs.get("pending_exts") == ["19"])
    done = _restart_sample({e: "Reachable" for e in _ALL9})
    attrs = _published(pm.summarize(done, _WIRED8, ever_registered=_EVER9),
                       done)["sensor.switchboard_link_health"][1]
    check("rollup: empty once measured", attrs.get("pending_exts") == [])


def test_a_push_with_no_answer_is_logged_as_sent_not_as_not_delivered() -> None:
    """ha_client.push() returns None when the push was sent and Home Assistant
    did not answer in time (v0.130.5): it may have reached the phone."""
    import io
    err, real_err = io.StringIO(), sys.stderr
    pushes = []
    try:
        sys.stderr = err
        _drive_samples([(_S_UP, []), (_S_ALL_DOWN, []), (_S_ALL_DOWN, [])],
                       target=_TARGET, pushes=pushes, push_ok=None)
    finally:
        sys.stderr = real_err
    log = err.getvalue()
    check("no-answer push: sent once", len(pushes) == 1)
    check("no-answer push: logged as sent, not confirmed",
          "phone push for the outage alert (down) was sent; Home Assistant did not confirm it" in log)
    check("no-answer push: never called not delivered", "was not delivered" not in log)
    check("no-answer push: the log never carries the option's value", _TARGET not in log)

# ── v0.130.7: the outage close is owed until it lands; channels are recorded ──

_CLOSED_CARD = "Switchboard: phone outage cleared"
_DATED_RE = (r"\d\d:\d\d on (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2} "
             r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)")
_CLEARED_LATCH = {"alerted": False, "down_at": None, "announced": False, "boot": None}


def test_an_up_refused_and_lost_to_a_restart_is_closed_after_it() -> None:
    """v0.130.7. The 'down' is shown; the 'up' card and push are refused (no
    retry posts them), and the add-on restarts. Before, the latch had been
    cleared when the 'up' fired, and the "phones unreachable" card stayed for
    good. The cleared latch now carries the close owed (one v0.130.6 reads as
    no latch), and the restarted process posts it at once: card only, in the
    past tense, dated. No push: a push is never sent late."""
    (l1, l2, l3), _s, msgs = _lives_msgs(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False, "push_ok": False},
        {"samples": _BACK_AGAIN})
    check(f"owed: precondition — shown, then the 'up' refused ({l1[0]}, {l2[0]})",
          l1[0] == [_OUT_CARD] and l2[0] == [_BACK_CARD] and l2[1] == [_BACK_PUSH])
    held = l2[3] or {}
    owed = held.get("owed") or {}
    check(f"owed: the cleared latch carries it ({held})",
          {k: held.get(k) for k in _CLEARED_LATCH} == _CLEARED_LATCH
          and set(owed) == {"cleared", "unconfirmed", "boot", "down"}
          and isinstance(owed["cleared"], int) and owed["unconfirmed"] is False
          and owed["boot"] == _BOOT_A and owed["down"] == [])
    check(f"owed: v0.130.6's read of it is no latch ({pm.load_outage_latch(_s)})",
          pm.load_outage_latch(_s) == (False, []))
    check(f"owed: the restart posts the close, card only ({l3[0]}, {l3[1]})",
          l3[0] == [_CLOSED_CARD] and l3[1] == [])
    check(f"owed: past tense, dated ({msgs[2]})",
          re.fullmatch(r"The phone outage alert cleared at " + _DATED_RE + r": the phones came "
                       r"back\. No card saying so is recorded as shown\.", msgs[2][0]) is not None)
    check(f"owed: once accepted, the latch is cleared ({l3[3]})", l3[3] == _CLEARED_LATCH)
    check("owed: the log says it is posted",
          "with no card saying so recorded as shown: its close is posted now" in l3[4])


def test_an_up_accepted_at_once_owes_nothing() -> None:
    """The control: an 'up' card accepted on its first post replaces the
    'down' card, and the cleared latch is the one earlier versions wrote."""
    (l1, l2), _s = _lives({"samples": _OUTAGE}, {"samples": _BACK_AGAIN})
    check(f"accepted: 'down' then 'up' on both channels ({l1[:2]}, {l2[:2]})",
          l2[0] == [_BACK_CARD] and l2[1] == [_BACK_PUSH])
    check(f"accepted: the cleared latch, exactly as before ({l2[3]})", l2[3] == _CLEARED_LATCH)


def test_an_up_sent_while_alerts_are_off_is_closed_once_they_are_on() -> None:
    """link_health_alerts off (turning it on takes a restart): the phones
    come back and nothing is sent. The close is owed; a restart still off
    says so and posts nothing; the first with alerts on posts it."""
    (l1, l2, l3, l4), _s = _lives(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "alerts": False},
        {"samples": _BACK_AGAIN, "alerts": False}, {"samples": _BACK_AGAIN})
    check(f"muted: nothing sent ({l2[:2]}), the close owed ({l2[3]})",
          l2[0] == [] and l2[1] == [] and (l2[3] or {}).get("owed"))
    check(f"muted: still off -> nothing posted, still owed ({l3[:2]})",
          l3[0] == [] and l3[1] == [] and l3[3] == l2[3]
          and "link health alerts are off, so nothing is posted until they are on" in l3[4])
    check(f"muted: alerts on -> the close, card only ({l4[:2]})",
          l4[0] == [_CLOSED_CARD] and l4[1] == [] and l4[3] == _CLEARED_LATCH)


def test_a_down_not_confirmed_as_shown_says_so_in_its_late_close() -> None:
    """The 'down' card and push get no answer and no retry keeps them: the
    latch lists both as unconfirmed. Restarted with the phones back, the 'up'
    that closes it is refused. The late close after the next restart says the
    'down' may not have been shown."""
    (l1, l2, l3), _s, msgs = _lives_msgs(
        {"samples": _OUTAGE, "notify_ok": None, "push_ok": None, "retry": False},
        {"samples": _BACK_AGAIN, "notify_ok": False, "retry": False},
        {"samples": _BACK_AGAIN})
    check(f"unconfirmed: owed, the 'down' not shown ({l2[3]})",
          ((l2[3] or {}).get("owed") or {}).get("unconfirmed") is True)
    check(f"unconfirmed: the close carries the note ({msgs[2]})",
          l3[0] == [_CLOSED_CARD] and msgs[2][0].endswith(pm.OUTAGE_UNCONFIRMED_NOTE))


def test_an_up_refused_for_hours_is_kept_until_it_lands() -> None:
    """With the add-on up, Home Assistant refuses the 'up' card for hours.
    Before, notify_retry dropped it after an hour and the outage card stayed.
    Now it is kept, retried each cycle for the hour and then hourly, and lands
    with one late note; never accepted, it is given up on after 7 days, with
    one line, and the latch stops carrying it."""
    import io
    import types
    for accept_at, cycles in ((15, 60), (None, 2100)):
        nr = _nr_copy("notify_retry_rtpmon_window")
        clk = {"t": 1_797_460_000.0}
        nr.time = types.SimpleNamespace(time=lambda: clk["t"], monotonic=lambda: clk["t"],
                                        localtime=time.localtime, strftime=time.strftime)
        real_flush = nr.flush

        def _flush(ha, **kw):
            clk["t"] += 300                          # one 300 s cycle per flush
            return real_flush(ha, **kw)
        nr.flush = _flush
        state, at = _outage_file(), []

        def _ok(k):
            if k == 1:
                return True                          # the 'down' card
            at.append(clk["t"])                      # an 'up' post, by cycle time
            return accept_at is not None and len(at) >= accept_at
        samples = _OUTAGE + [(_S_UP, [])] * (cycles - len(_OUTAGE))
        err, real_err = io.StringIO(), sys.stderr
        try:
            sys.stderr = err
            notes = _drive_samples(samples, pushes=[], target=_TARGET, state_path=state,
                                   retry=nr, notify_ok=_ok)
        finally:
            sys.stderr = real_err
        gaps = [round((b - a) / 300) for a, b in zip(at, at[1:])]
        check(f"window {accept_at}: each cycle for the hour, then hourly ({gaps[:14]}…)",
              set(gaps[:11]) == {1} and set(gaps[13:]) == {12})
        with open(state, encoding="utf-8") as fh:
            held = json.load(fh)
        if accept_at is not None:
            last = notes[-1][1]
            check(f"window: lands with one late note ({last!r})",
                  notes[-1][0] == _BACK_CARD and last.count("Sent late") == 1
                  and "Not delivered" not in last)
            check(f"window: once posted, nothing is owed ({held})", held == _CLEARED_LATCH)
        else:
            check(f"window: about one post an hour past the first hour ({len(at)})",
                  170 <= len(at) <= 185)
            log = err.getvalue()
            check("window: given up on after 7 days, with one line",
                  log.count("close owed since") == 1
                  and "the outage card may still be in Home Assistant's notifications" in log)
            check(f"window: the latch stops carrying it ({held})", held == _CLEARED_LATCH)


def test_a_phones_back_push_follows_only_a_phones_down_push_that_may_be_on_the_phone() -> None:
    """v0.130.7, the push. A 'down' whose push was refused gets no 'phones
    back' push, in-process or after a restart (the latch records the card
    alone); one whose push got no answer, re-raised after a restart with its
    push refused this time, still gets one: the first may be on the phone."""
    out, _s = _lives({"samples": _OUTAGE + _BACK_AGAIN, "push_ok": False})
    check(f"refused push: no 'phones back' in-process ({out[0][1]})",
          out[0][1] == [_OUT_PUSH] and out[0][0] == [_OUT_CARD, _BACK_CARD])
    (l1, l2), _s = _lives({"samples": _OUTAGE, "push_ok": False}, {"samples": _BACK_AGAIN})
    check(f"refused push: the latch says the card alone ({l1[3]})", l1[3].get("out") == ["card"])
    check(f"refused push: no 'phones back' after a restart ({l2[:2]})",
          l2[0] == [_BACK_CARD] and l2[1] == [])
    (l1, l2), _s = _lives({"samples": _OUTAGE, "notify_ok": None, "push_ok": None, "retry": False},
                          {"samples": _STILL_DOWN_THEN_BACK, "push_ok": lambda k: k > 1})
    check(f"re-raised: unconfirmed on both, then re-raised with its push refused ({l2[1]})",
          l1[3].get("unconfirmed") == ["card", "push"] and l2[1] == [_OUT_PUSH, _BACK_PUSH])
    out, _s = _lives({"samples": _OUTAGE + _BACK_AGAIN, "push_ok": None})
    check(f"unanswered push: it may be on the phone, so 'phones back' follows ({out[0][1]})",
          out[0][1] == [_OUT_PUSH, _BACK_PUSH])


def test_a_down_card_that_may_have_landed_is_recorded_whatever_its_push_did() -> None:
    """A 'down' shown by its push, whose card got no answer, on its first post
    or on a retry: the card may be in the drawer, and the latch now says so
    (out on both; v0.130.6 kept no channel list, and missed the first case
    in memory too). The 'up' after a restart, refused, then owes the close."""
    for why, ok, retry in (("first post unanswered", None, None),
                           ("first post unanswered, no retry", None, False),
                           ("refused, then its retry unanswered",
                            lambda k: None if k > 1 else False, None)):
        (l1, l2, l3), _s = _lives(
            {"samples": _OUTAGE + [(_S_ALL_DOWN, [])], "notify_ok": ok, "push_ok": True,
             "retry": retry},
            {"samples": _BACK_AGAIN, "notify_ok": False}, {"samples": _BACK_AGAIN})
        check(f"{why}: shown, out on both ({l1[3]})",
              l1[3].get("announced") is True and "out" not in l1[3])
        check(f"{why}: the refused 'up' owes the close ({l2[3]})", bool(l2[3].get("owed")))
        check(f"{why}: closed after the next restart ({l3[0]})", l3[0] == [_CLOSED_CARD])


def test_a_down_shown_by_its_push_alone_lists_no_card_after_a_restart() -> None:
    """Gap 4b. The 'down' card is refused and never posted; its push is
    delivered. The latch records the push alone, so after a restart the 'up'
    push still goes, and a later 'down' not shown lists no card: v0.130.6
    took the shown latch for both channels and listed a card that never
    landed."""
    (l1, l2), _s = _lives(
        {"samples": _OUTAGE, "notify_ok": False, "push_ok": True, "retry": False},
        {"samples": _BACK_AGAIN + _OUTAGE[1:], "notify_ok": False, "push_ok": False,
         "retry": False})
    check(f"push alone: recorded ({l1[3]})", l1[3].get("out") == ["push"])
    check(f"push alone: the 'up' push goes, its card owes nothing ({l2[1]})",
          l2[1] == [_BACK_PUSH, _OUT_PUSH])
    check(f"push alone: the later 'down' not shown lists no card ({l2[3]})",
          l2[3].get("alerted") is True and l2[3].get("announced") is False
          and "unconfirmed" not in l2[3])


def test_a_new_down_ends_a_close_owed() -> None:
    """A new 'down' card replaces the drawer's card, by id: the close owed by
    a refused 'up' ends. With no retry, that close is still owed when the new
    'down' fires. The new outage's own 'up', refused too, then owes a close of
    its own, so the latch describes the SECOND outage, cleared at its own
    'up'. Kept past the new 'down', the first close was saved in its place,
    with the first clear's time."""
    _n, _p, _e, first = _clocked_life(_OUTAGE + _BACK_AGAIN, {"t": 1_797_460_000.0},
                                      notify_ok=lambda k: k != 2, retry=False)
    check(f"new down: precondition — the refused 'up' leaves the close owed ({first})",
          bool((first or {}).get("owed")))
    clk, at = {"t": 1_797_460_000.0}, []

    def _ok(k):
        at.append(clk["t"])                      # each card post, by cycle time
        return k not in (2, 4)                   # each 'up' card refused
    notes, _p, _e, held = _clocked_life(_OUTAGE + _BACK_AGAIN + _OUTAGE[1:] + _BACK_AGAIN, clk,
                                        notify_ok=_ok, retry=False)
    titles = [t for t, _m in notes]
    check(f"new down: down, up refused, down, up refused ({titles})",
          titles == [_OUT_CARD, _BACK_CARD, _OUT_CARD, _BACK_CARD])
    owed = (held or {}).get("owed") or {}
    check(f"new down: the close owed is the second outage's, cleared at its own 'up' "
          f"({held}; 'up' posts at {at[1::2]})",
          (held or {}).get("alerted") is False and len(at) == 4
          and owed.get("cleared") == int(at[3]) and owed["cleared"] > at[1])


def test_a_close_owed_from_before_a_host_reboot_is_not_posted() -> None:
    """A host reboot empties the drawer: the close is not posted, and one
    line says why, naming no boot id."""
    (_l1, l2, l3), _s = _lives(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False},
        {"samples": _BACK_AGAIN, "boot": _BOOT_B})
    check(f"reboot: owed before, nothing posted after ({l2[3]}, {l3[0]})",
          bool(l2[3].get("owed")) and l3[0] == [] and l3[1] == [])
    check(f"reboot: one line ({l3[4]!r})",
          l3[4].count("ignoring a saved fleet-outage close") == 1 and "host reboot" in l3[4]
          and _BOOT_A not in l3[4] and _BOOT_B not in l3[4])


def test_no_saved_close_owed_or_channel_list_can_stop_the_loop() -> None:
    """The latch file is writable by the asterisk user. A malformed close owed
    is ignored with one line and no value, and nothing is posted; a malformed
    channel list on a shown latch counts as both channels (never as no latch:
    that would cost a 'down' shown its recovery); an alert beside a close owed
    wins. A save of a value that cannot be written fails, and leaves no
    temporary file."""
    import io
    now = time.time()
    good = {"cleared": int(now) - 600, "unconfirmed": False, "boot": _BOOT_A}
    bad = {"cleared infinity": ("cleared", "1e400"), "cleared too large": ("cleared", "9" * 400),
           "cleared NaN": ("cleared", "NaN"), "cleared a string": ("cleared", '"1797460000"'),
           "cleared true": ("cleared", "true"), "cleared an hour ahead": ("cleared", str(int(now) + 3600)),
           # Far back: before the bound, its give-up line raised at every start.
           "cleared far back (OverflowError)": ("cleared", "-1e300"),
           "cleared far back (OSError)": ("cleared", "-1e17"),
           "cleared far back, an integer": ("cleared", "-10000000000000000000"),
           "cleared at 0": ("cleared", "0"),
           "cleared over a year ago": ("cleared", str(int(now) - 366 * 86400)),
           "unconfirmed a string": ("unconfirmed", '"yes"'), "boot a number": ("boot", "7")}
    files = {why: json.dumps({**_CLEARED_LATCH, "owed": {**good, key: "@"}}).replace('"@"', tok)
             for why, (key, tok) in bad.items()}
    for why, tok in (("a list", "[]"), ("a string", '"x"'), ("null", "null")):
        files[f"owed {why}"] = json.dumps({**_CLEARED_LATCH, "owed": "@"}).replace('"@"', tok)
    for why, text in files.items():
        state = _outage_file()
        with open(state, "w", encoding="utf-8") as fh:
            fh.write(text)
        (l1,), _s = _lives({"samples": _BACK_AGAIN}, state=state)
        check(f"{why}: nothing posted ({l1[:2]})", l1[0] == [] and l1[1] == [])
        check(f"{why}: one line, no value ({l1[4]!r})",
              l1[4].count("ignoring a saved fleet-outage close") == 1
              and "1797460000" not in l1[4] and "1e400" not in l1[4])
        check(f"{why}: written over at the start, so not logged again ({l1[3]})",
              "owed" not in (l1[3] or {})
              and pm.load_outage_record(state, now, _BOOT_A)["ignored"] is False)
    state = _outage_file()
    with open(state, "w", encoding="utf-8") as fh:
        json.dump({**_CLEARED_LATCH, "owed": {**good, "cleared": int(now) - 8 * 86400}}, fh)
    (l1,), _s = _lives({"samples": _BACK_AGAIN}, state=state)
    check(f"cleared 8 days ago: given up on, nothing posted, with the line saying the card "
          f"may still be up ({l1[4]!r})",
          l1[0] == [] and l1[1] == [] and l1[4].count("close owed since") == 1
          and f"since {pm._dated(int(now) - 8 * 86400)} is not recorded" in l1[4]
          and "the outage card may still be in Home Assistant's notifications" in l1[4]
          and "owed" not in (l1[3] or {}))
    for why, down, want in (("no list", None, None), ("a string", "11", None),
                            ("text", ["11", "a b"], None), ("too long", ["1"] * 65, None),
                            ("64, in 190 characters", ["1"] * 64, ["1"] * 64),
                            ("50 in 298 characters", [str(1000 + i) for i in range(50)], None),
                            ("38 in 191 characters", [str(100 + i) for i in range(37)] + ["123456"],
                             None),
                            ("a number", [11], None), ("empty", [], []),
                            ("two", ["11", "12"], ["11", "12"])):
        rec = pm._owed_trusted({**good, "down": down} if down is not None else good, now)
        check(f"down {why}: {want} ({rec})", rec is not None and rec["down"] == want)
    shown = {"alerted": True, "down_at": int(now) - 600, "announced": True, "boot": _BOOT_A}
    for why, tok in (("a string", '"push"'), ("a dict", '{"card": 1}'), ("empty", "[]"),
                     ("unknown", '["sms"]'), ("mixed", '["card", 1]'), ("nested", '[["card"]]'),
                     ("true", "true"), ("null", "null")):
        state = _outage_file()
        with open(state, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({**shown, "out": "@"}).replace('"@"', tok))
        err, real_err = io.StringIO(), sys.stderr
        try:
            sys.stderr = err
            rec = pm.load_outage_record(state, now, _BOOT_A)
        finally:
            sys.stderr = real_err
        check(f"out {why}: counted as both, with one line ({rec}, {err.getvalue()!r})",
              rec["alerted"] is True and rec["out"] == ["card", "push"]
              and err.getvalue().count("\n") == 1)
        (l1,), _s = _lives({"samples": _BACK_AGAIN}, state=state)
        check(f"out {why}: the 'up' goes on both ({l1[:2]})",
              l1[0] == [_BACK_CARD] and l1[1] == [_BACK_PUSH])
    state = _outage_file()
    with open(state, "w", encoding="utf-8") as fh:
        json.dump({**shown, "owed": good}, fh)
    check("an alert beside a close owed wins",
          pm.load_outage_record(state, now, _BOOT_A)["owed"] is None
          and pm.load_outage_latch(state, now, _BOOT_A) == (True, []))
    d = tempfile.mkdtemp(prefix="sb-outage-")
    p = os.path.join(d, "link-outage.json")
    for why, at in (("infinity", float("inf")), ("NaN", float("nan")), ("a string", "x")):
        check(f"save of a 'down' time {why}: fails, never raises, no temporary file left",
              pm.save_outage_state(True, at, p, announced=True) is False and os.listdir(d) == [])
    check("save of a close owed at infinity: fails, no temporary file left",
          pm.save_outage_state(False, now, p, owed={"cleared": float("inf")}) is False
          and os.listdir(d) == [])


def test_each_close_owed_describes_its_own_outage() -> None:
    """A second outage's close owed is its own: a 'down' ends the first, so
    the second 'up', refused, records whether ITS 'down' was shown. Here the
    first 'down' is shown and the second is not (card and push refused, its
    card possibly in the drawer under the first): the close says so."""
    out, _s = _lives({"samples": _OUTAGE + _BACK_AGAIN + _OUTAGE[1:] + _BACK_AGAIN,
                      "notify_ok": lambda k: k == 1, "push_ok": lambda k: k == 1,
                      "retry": False})
    check(f"two outages: the cards ({out[0][0]})",
          out[0][0] == [_OUT_CARD, _BACK_CARD, _OUT_CARD, _BACK_CARD])
    check(f"two outages: the close owed is the second's, its 'down' not shown ({out[0][3]})",
          (out[0][3].get("owed") or {}).get("unconfirmed") is True)


def test_a_down_card_posted_by_its_retry_makes_the_close_owed_say_shown() -> None:
    """The 'down' card is refused, then posted by its retry: shown. Its 'up'
    is refused, and the close owed says the 'down' was shown, so the late
    close carries no note that it may not have been."""
    (l1, l2), _s, msgs = _lives_msgs(
        {"samples": _OUTAGE + [(_S_ALL_DOWN, [])] + _BACK_AGAIN,
         "notify_ok": lambda k: k == 2, "push_ok": False}, {"samples": _BACK_AGAIN})
    check(f"posted by its retry: owed, the 'down' shown ({l1[3]})",
          (l1[3].get("owed") or {}).get("unconfirmed") is False)
    check(f"posted by its retry: the close, with no note ({msgs[1]})",
          l2[0] == [_CLOSED_CARD] and not msgs[1][0].endswith(pm.OUTAGE_UNCONFIRMED_NOTE))


def test_a_close_owed_still_pending_keeps_the_card_listed_for_a_new_down() -> None:
    """After a restart the close is posted and refused (kept). The phones go
    down again and that 'down' is refused on both channels: the old outage
    card may still be in the drawer, so the latch lists the card as
    unconfirmed, and the next restart, with the phones back, closes it."""
    (_l1, _l2, l3, l4), _s = _lives(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False},
        {"samples": [(_S_ALL_DOWN, [])] * 4, "notify_ok": False, "push_ok": False},
        {"samples": _BACK_AGAIN})
    check(f"pending close: the new 'down' lists the card ({l3[3]})",
          l3[3].get("alerted") is True and l3[3].get("unconfirmed") == ["card"])
    check(f"pending close: closed after the next restart ({l4[0]}, {l4[1]})",
          l4[0] == [_BACK_CARD] and l4[1] == [])


# ── v0.130.7, continued: the close owed across restarts and over its window ──

# The 'up' can fire with phones still down: up to T - 2 (3 of 9 here).
_S_PART3 = pm.summarize(_fleet([e for e in _ALL9 if e not in ("11", "13", "17")]), _WIRED8,
                        ever_registered=_EVER9)
_S_PART1 = pm.summarize(_fleet([e for e in _ALL9 if e != "19"]), _WIRED8,
                        ever_registered=_EVER9)
_GIVE_UP = "the outage card may still be in Home Assistant's notifications"


def _clocked_life(samples, clk, state=None, step=300, **kw):
    """One run() of _drive_samples by a fresh poller (_process) on a fake
    clock: `clk` ({"t": seconds}) is what both the poller and its
    notify_retry read, moved on `step` s at the top of each cycle, before the
    flush. `retry` None (the default) gives it a fresh notify_retry; False,
    none; a module, that one. Either module reads `clk`. Other keywords go to
    _drive_samples; `target` defaults to _TARGET. Returns (card (title,
    message) posts, push titles, all of stderr, the latch file's content or
    None)."""
    import io
    import types
    state = state or _outage_file()
    fake = types.SimpleNamespace(time=lambda: clk["t"], monotonic=lambda: clk["t"],
                                 localtime=time.localtime, strftime=time.strftime,
                                 sleep=time.sleep)
    mod = _process()
    mod.time = fake
    flush = mod._flush_notifications

    def _cycle_top():
        clk["t"] += step
        flush()
    mod._flush_notifications = _cycle_top
    retry = kw.pop("retry", None)
    if retry is None:
        retry = _nr_copy("notify_retry_rtpmon_clocked")
    if retry is not False:
        retry.time = fake
    kw.setdefault("target", _TARGET)
    pushes, err, real_err = [], io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        notes = _drive_samples(samples, pushes=pushes, state_path=state, mod=mod,
                               retry=retry, **kw)
    finally:
        sys.stderr = real_err
    held = None
    if os.path.exists(state):
        with open(state, encoding="utf-8") as fh:
            held = json.load(fh)
    return notes, [t for t, _m, _k in pushes], err.getvalue(), held


def _plant_owed(cleared, **extra):
    """A latch file holding a cleared latch with a close owed since `cleared`,
    the 'down' shown, on _BOOT_A; `extra` adds to (or overrides) the close."""
    state = _outage_file()
    with open(state, "w", encoding="utf-8") as fh:
        json.dump({**_CLEARED_LATCH, "owed": {"cleared": int(cleared), "unconfirmed": False,
                                              "boot": _BOOT_A, **extra}}, fh)
    return state


def test_an_up_card_sent_and_never_answered_owes_its_close() -> None:
    """The 'up' card is sent and Home Assistant does not answer: it may have
    landed, or not. Only a card accepted ends the close owed, so the cleared
    latch carries it, and after a restart the close is posted, card only.
    Taken as shown, an unanswered 'up' that never landed, lost with the
    process, left the outage card in the drawer for good."""
    for why, retry in (("no notify_retry", False), ("notify_retry keeps it", None)):
        (_l1, l2, l3), _s = _lives(
            {"samples": _OUTAGE},
            {"samples": _BACK_AGAIN, "notify_ok": None, "retry": retry},
            {"samples": _BACK_AGAIN})
        owed = (l2[3] or {}).get("owed") or {}
        check(f"{why}: the 'up' card sent, not answered; the latch owes the close "
              f"({l2[0]}, {l2[3]})",
              l2[0] == [_BACK_CARD] and owed.get("unconfirmed") is False
              and owed.get("down") == [])
        check(f"{why}: the restart posts the close, card only ({l3[0]}, {l3[1]})",
              l3[0] == [_CLOSED_CARD] and l3[1] == [])
        check(f"{why}: accepted, the latch is cleared ({l3[3]})", l3[3] == _CLEARED_LATCH)


def test_a_late_close_not_answered_is_still_owed_at_the_next_restart() -> None:
    """The close a restart posts gets no answer: it may have landed, or not.
    Only a close accepted ends what is owed, so the latch keeps it, and the
    next restart posts it again. Taken as shown, a close that never landed was
    forgotten with the process, and the outage card stayed."""
    for why, retry in (("no notify_retry", False), ("notify_retry keeps it", None)):
        (_l1, l2, l3, l4), _s = _lives(
            {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False, "retry": False},
            {"samples": _BACK_AGAIN, "notify_ok": None, "retry": retry},
            {"samples": _BACK_AGAIN})
        check(f"{why}: the late close sent, never answered ({l3[0]})",
              l3[0][:1] == [_CLOSED_CARD] and set(l3[0]) == {_CLOSED_CARD})
        check(f"{why}: still owed after it ({l2[3]} -> {l3[3]})",
              bool((l2[3] or {}).get("owed")) and l3[3] == l2[3])
        check(f"{why}: the next restart posts it again, card only ({l4[:2]}, {l4[3]})",
              l4[0] == [_CLOSED_CARD] and l4[1] == [] and l4[3] == _CLEARED_LATCH)


def test_a_late_close_is_kept_for_seven_days_from_the_clear() -> None:
    """The close a restart posts is kept by notify_retry for what is left of
    OUTAGE_STATE_MAX_AGE_S after the clear. Refused after a restart just after
    the clear: retried each cycle for the hour, then hourly, and the latch
    still owes it. After a restart 6 days after the clear, never accepted:
    retried hourly up to 7 days from the clear and never past them, then given
    up on with one line, and the latch stops carrying it. Kept for
    notify_retry's hour, it was dropped after an hour; kept 7 days from the
    restart, it was posted past the window the docs promise."""
    at: list = []
    clk = {"t": 1_797_460_000.0}

    def _refuse(_k):
        at.append(clk["t"])                      # a close post, by cycle time
        return False
    state = _outage_file()
    _clocked_life(_OUTAGE, clk, state)
    _n, _p, _e, owed = _clocked_life(_BACK_AGAIN, clk, state, notify_ok=False, retry=False)
    _n, _p, err, held = _clocked_life([(_S_UP, [])] * 48, clk, state, notify_ok=_refuse)
    gaps = [round((b - a) / 300) for a, b in zip(at, at[1:])]
    check(f"after a restart: each cycle for the hour, then hourly, past the hour ({gaps})",
          set(gaps[:11]) == {1} and set(gaps[13:]) == {12} and at[-1] - at[0] > 3 * 3600)
    check(f"after a restart: still owed ({owed} -> {held})",
          bool((owed or {}).get("owed")) and held == owed and "close owed since" not in err)
    at.clear()
    clk["t"] = 1_797_460_000.0
    cleared = int(clk["t"]) - 6 * 86400 - 150
    end = cleared + pm.OUTAGE_STATE_MAX_AGE_S
    _n, _p, err, held = _clocked_life([(_S_UP, [])] * 320, clk, _plant_owed(cleared, down=[]),
                                      notify_ok=_refuse)
    check(f"6 days on: retried to 7 days from the clear, never past them "
          f"({[round((t - end) / 60) for t in at[-3:]]} min from the end, {len(at)} posts)",
          bool(at) and max(at) <= end and max(at) > end - 3600 - 300)
    check(f"6 days on: given up on with one line ({err!r})",
          err.count("close owed since") == 1 and _GIVE_UP in err
          and f"since {pm._dated(cleared)} is not recorded" in err)
    check(f"6 days on: the latch stops carrying it ({held})", held == _CLEARED_LATCH)


def test_a_late_close_is_dated_at_the_clear() -> None:
    """The close posted after a restart says when the alert cleared, not when
    it was posted: a day or more can lie between them, and the card is read
    for the time the phones came back."""
    clk = {"t": 1_797_460_000.0}
    cleared = int(clk["t"]) - 86400 - 3700
    notes, _p, _e, held = _clocked_life(_BACK_AGAIN, clk, _plant_owed(cleared, down=[]))
    msg = notes[0][1] if notes else ""
    check(f"dated at the clear, {pm._dated(cleared)} ({msg!r})",
          [t for t, _m in notes] == [_CLOSED_CARD]
          and msg.startswith(f"The phone outage alert cleared at {pm._dated(cleared)}: ")
          and pm._dated(clk["t"]) not in msg and held == _CLEARED_LATCH)


def test_a_late_close_posted_by_its_retry_ends_what_is_owed() -> None:
    """The close a restart posts is refused, then posted by its retry: it has
    landed, so the latch is cleared and the next restart posts nothing. Not
    followed to its retry, the close stayed owed and was posted again at the
    next restart."""
    (_l1, l2, l3, l4), _s = _lives(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False},
        {"samples": _BACK_AGAIN, "notify_ok": lambda k: k != 1}, {"samples": _BACK_AGAIN})
    check(f"retried: refused, then posted by its retry ({l3[0]})",
          bool((l2[3] or {}).get("owed")) and l3[0] == [_CLOSED_CARD, _CLOSED_CARD])
    check(f"retried: the latch is cleared ({l3[3]})", l3[3] == _CLEARED_LATCH)
    check(f"retried: the next restart posts nothing ({l4[:2]})", l4[0] == [] and l4[1] == [])


def test_an_accepted_late_close_leaves_no_card_for_the_next_down() -> None:
    """After a restart the close is accepted: no outage card is left in the
    drawer. The phones then go down and that 'down' is refused, card and push,
    so nothing of it can be on screen: it is saved with no channel
    unconfirmed, and the next restart, with the phones back, posts nothing.
    Still counted as out, the closed card made the refused 'down' list its
    card, and a "phones recovered" followed an alert never shown."""
    (_l1, _l2, l3, l4), _s = _lives(
        {"samples": _OUTAGE}, {"samples": _BACK_AGAIN, "notify_ok": False},
        {"samples": _OUTAGE, "notify_ok": lambda k: k == 1, "push_ok": False},
        {"samples": _BACK_AGAIN})
    check(f"accepted close: then a 'down' refused, card and push ({l3[:2]})",
          l3[0] == [_CLOSED_CARD, _OUT_CARD] and l3[1] == [_OUT_PUSH])
    check(f"accepted close: the 'down' is saved with no channel unconfirmed ({l3[3]})",
          (l3[3] or {}).get("alerted") is True and l3[3].get("announced") is False
          and "unconfirmed" not in l3[3])
    check(f"accepted close: the next restart posts nothing ({l4[:2]})",
          l4[0] == [] and l4[1] == [])


def test_a_late_close_names_the_phones_its_up_saw_still_down() -> None:
    """The 'up' can fire with phones still down (outage_is_clear allows up to
    T - 2), and its card names them. The late close names them too, from the
    list the latch saves; with all back it says so; and a close saved with no
    list (as a planted latch holds it) claims only that enough came back."""
    for why, back, exts, want in (
            ("3 still down", _S_PART3, ["11", "13", "17"],
             "the phones came back, except exts 11, 13, 17"),
            ("1 still down", _S_PART1, ["19"], "the phones came back, except ext 19"),
            ("all back", _S_UP, [], "the phones came back")):
        (_l1, l2, l3), _s, msgs = _lives_msgs(
            {"samples": _OUTAGE},
            {"samples": [(back, [])] * 3, "notify_ok": False, "retry": False},
            {"samples": _BACK_AGAIN})
        check(f"{why}: the 'up' fired and was refused; the latch saves the list ({l2[0]}, {l2[3]})",
              l2[0] == [_BACK_CARD] and ((l2[3] or {}).get("owed") or {}).get("down") == exts)
        check(f"{why}: the late close names them ({msgs[2]})",
              l3[0] == [_CLOSED_CARD]
              and re.fullmatch(r"The phone outage alert cleared at " + _DATED_RE + ": "
                               + re.escape(want) + r"\. No card saying so is recorded as "
                               r"shown\.", msgs[2][0]) is not None)
    clk = {"t": 1_797_460_000.0}
    notes, _p, _e, _h = _clocked_life(_BACK_AGAIN, clk, _plant_owed(clk["t"] - 600))
    check(f"no list saved: enough came back ({notes})",
          [t for t, _m in notes] == [_CLOSED_CARD]
          and ": enough phones came back to end it. No card" in notes[0][1])


def test_a_new_down_names_a_pending_late_close_at_its_clear_time() -> None:
    """A close posted after a restart and still kept (refused) is replaced by
    a new 'down' card, by id, whose note names it as not delivered: at the
    time the alert cleared, dated, as the close itself says. Named at its
    write time, the note gave the restart's time for the clear."""
    clk = {"t": 1_797_460_000.0}
    cleared = int(clk["t"]) - 2 * 86400 - 1800
    nr = _nr_copy("notify_retry_rtpmon_named")
    notes, _p, _e, _h = _clocked_life(_OUTAGE, clk, _plant_owed(cleared, down=[]), retry=nr,
                                      notify_ok=lambda k: k >= 4)
    titles = [t for t, _m in notes]
    check(f"pending close: refused at the restart and twice more, then the 'down' ({titles})",
          titles == [_CLOSED_CARD] * 3 + [_OUT_CARD])
    when = nr._when(cleared, clk["t"])
    note = f"Not delivered at the time: phone outage cleared at {when}."
    check(f"pending close: named at its clear time, dated, {when} ({notes[-1][1]!r})",
          " on " in when and notes[-1][1].endswith(note))


def test_a_close_owed_while_alerts_are_off_is_given_up_after_seven_days() -> None:
    """link_health_alerts off: an 'up' while the outage card is out owes its
    close, and nothing is sent. Nothing retries it, so the poller gives it up
    itself once OUTAGE_STATE_MAX_AGE_S has passed since the clear, with one
    line, and the latch stops carrying it: a restart with alerts on then posts
    nothing. Likewise for a close restored while alerts are still off. Never
    given up on, it stayed owed, and the next restart inside its window posted
    a close days after the card it closed was meant to go. The fake clock
    starts nearly 7 days before now, so the restart with alerts on runs
    inside the window the close would have had."""
    start = float(int(time.time()) - pm.OUTAGE_STATE_MAX_AGE_S + 7200)
    long_up = [(_S_UP, [])] * 2040                         # 7 days and 2 hours of cycles
    for why, lives in (("in one process", [(_OUTAGE, True), (_BACK_AGAIN + long_up, False)]),
                       ("restored", [(_OUTAGE, True), (_BACK_AGAIN, False), (long_up, False)])):
        clk, state = {"t": start}, _outage_file()
        runs = [_clocked_life(s, clk, state, alerts=on) for s, on in lives]
        cards = [[t for t, _m in r[0]] for r in runs]
        check(f"{why}: precondition — the 'down' shown, then nothing sent "
              f"({cards}, {[r[1] for r in runs]})",
              cards[0] == [_OUT_CARD] and all(c == [] for c in cards[1:])
              and all(r[1] == [] for r in runs[1:]))
        if why == "restored":
            check(f"{why}: the 'up' while off owes the close ({runs[1][3]})",
                  bool((runs[1][3] or {}).get("owed")))
        err, held = runs[-1][2], runs[-1][3]
        check(f"{why}: given up on after 7 days, with one line ({err.count('close owed since')})",
              err.count("close owed since") == 1 and _GIVE_UP in err)
        check(f"{why}: the latch stops carrying it ({held})", held == _CLEARED_LATCH)
        (l_on,), _s = _lives({"samples": _BACK_AGAIN}, state=state)
        check(f"{why}: a restart with alerts on posts nothing, and logs nothing of it "
              f"({l_on[:2]})",
              l_on[0] == [] and l_on[1] == [] and "fleet-outage" not in l_on[4])


def test_a_latch_not_restored_is_written_over_so_it_is_logged_once() -> None:
    """A latch that is not restored (malformed, dated after now, past its
    window, or from before a host reboot) gets one line at the start and is
    written over then, so the next start logs nothing about it. Left on disk,
    it was logged again at every start."""
    now = int(time.time())
    owed = {"cleared": now - 600, "unconfirmed": False, "boot": _BOOT_A}
    shown = {"alerted": True, "down_at": now - 600, "announced": True, "boot": _BOOT_A}
    for why, latch, boot in (
            ("an alert with no 'down' time", {**shown, "down_at": None}, _BOOT_A),
            ("an alert dated after now", {**shown, "down_at": now + 3600}, _BOOT_A),
            ("an alert more than 7 days old, its boot not saved",
             {**shown, "down_at": now - 8 * 86400, "boot": None}, _BOOT_A),
            ("an alert with a malformed boot id", {**shown, "boot": 7}, _BOOT_A),
            ("an alert from before a host reboot", shown, _BOOT_B),
            ("a malformed close owed", {**_CLEARED_LATCH, "owed": "x"}, _BOOT_A),
            ("a close owed past its window",
             {**_CLEARED_LATCH, "owed": {**owed, "cleared": now - 8 * 86400}}, _BOOT_A),
            ("a close owed from before a host reboot", {**_CLEARED_LATCH, "owed": owed}, _BOOT_B)):
        state = _outage_file()
        with open(state, "w", encoding="utf-8") as fh:
            json.dump(latch, fh)
        (l1, l2), _s = _lives({"samples": _BACK_AGAIN, "boot": boot},
                              {"samples": _BACK_AGAIN, "boot": boot}, state=state)
        said = [ln for ln in l1[4].splitlines()
                if "saved fleet-outage" in ln or "close owed since" in ln]
        check(f"{why}: one line at the first start ({said})", len(said) == 1)
        check(f"{why}: written over then ({l1[3]})", l1[3] == _CLEARED_LATCH)
        check(f"{why}: nothing about it at the next start ({l2[4]!r})",
              "saved fleet-outage" not in l2[4] and "close owed" not in l2[4]
              and l2[3] == _CLEARED_LATCH)
        check(f"{why}: nothing posted ({l1[:2]}, {l2[:2]})",
              l1[0] == [] and l1[1] == [] and l2[0] == [] and l2[1] == [])


def _aged_latch(**kw):
    """The phones' latch of an alert raised 8 days ago on _BOOT_A, shown on both
    channels unless `kw` says otherwise."""
    state = _outage_file()
    with open(state, "w", encoding="utf-8") as fh:
        json.dump({"alerted": True, "down_at": int(time.time()) - 8 * 86400,
                   "announced": True, "boot": _BOOT_A, **kw}, fh)
    return state


_AGED = ("restored the fleet-outage alert raised before the restart, more than 7 days ago: "
         "with link health alerts on")
_LATE_CARD = "Switchboard: phone outage cleared"
# (name, the latch's fields, what its recovery posts: (cards, pushes), its note)
_AGED_LATCHES = (
    ("shown on both", {}, [_BACK_CARD], [_BACK_PUSH], False),
    ("shown by its card alone", {"out": ["card"]}, [_BACK_CARD], [], False),
    ("shown by its push alone", {"out": ["push"]}, [_BACK_CARD], [_BACK_PUSH], False),
    ("not shown, perhaps on both", {"announced": False, "unconfirmed": ["card", "push"]},
     [_BACK_CARD], [_BACK_PUSH], True),
    ("not shown, perhaps on its card", {"announced": False, "unconfirmed": ["card"]},
     [_BACK_CARD], [], True),
    ("not shown, perhaps on its push", {"announced": False, "unconfirmed": ["push"]},
     [], [_BACK_PUSH], None))


def test_a_phone_outage_of_over_a_week_is_closed_after_the_restart_that_ended_it() -> None:
    """v0.130.10. Every phone kept off for 8 days by wrong room secrets in the
    options; correcting them takes a restart, and the phones are back in the new
    process. The saved alert was ignored for its age, and its card stayed up
    for good. Raised on this very host boot, it is closed by two settled
    clear samples: one that was shown as any shown alert is (its card always,
    its push if the 'down' push may be out, no note), one that was not on the
    channels it may be out on. The next start posts nothing."""
    for name, rec, cards, pushes, note in _AGED_LATCHES:
        (r1, r2), _s, msgs = _lives_msgs({"samples": _BACK_AGAIN}, {"samples": _BACK_AGAIN},
                                         state=_aged_latch(**rec))
        check(f"8 days, {name}: closed on its channels ({r1[0]}, {r1[1]})",
              r1[0] == cards and r1[1] == pushes)
        check(f"8 days, {name}: the note only on the card of one not shown ({msgs[0]})",
              [m.endswith(_BACK_UNSURE) for m in msgs[0]] == [note] * len(cards))
        check(f"8 days, {name}: cleared, and nothing at the next start ({r1[3]}, {r2[:2]})",
              r1[3] == _CLEARED_LATCH and r2[0] == [] and r2[1] == []
              and "fleet-outage" not in r2[4])
        want = _AGED if rec.get("announced", True) else (
            "raised before the restart, not recorded as shown on its "
            + " and ".join("phone push" if c == "push" else c for c in rec["unconfirmed"])
            + ": with link health alerts on")
        check(f"8 days, {name}: the start says which it is, in one line ({r1[4]!r})",
              want in r1[4] and r1[4].count("fleet-outage") == 1)


def test_a_phone_outage_of_over_a_week_still_on_after_a_restart_is_raised_again() -> None:
    """The other half of the 7 days: an alert that old holds nothing back, shown
    or not. The outage is raised again over its card, once, on both channels,
    from the second settled sample, and dated then, so the next restart takes
    it for one already out and its recovery closes it."""
    for name, rec, _c, _p, _n in _AGED_LATCHES:
        (r1, r2), _s, msgs = _lives_msgs({"samples": [(_S_ALL_DOWN, [])] * 5},
                                         {"samples": _STILL_DOWN_THEN_BACK},
                                         state=_aged_latch(**rec))
        check(f"8 days on, {name}: raised again, once, card and push ({r1[0]}, {r1[1]})",
              r1[0] == [_OUT_CARD] and r1[1] == [_OUT_PUSH])
        check(f"8 days on, {name}: saved as shown, dated now ({r1[3]})",
              r1[3].get("announced") is True and time.time() - r1[3]["down_at"] < 3600
              and "out" not in r1[3] and "unconfirmed" not in r1[3])
        check(f"8 days on, {name}: not raised a third time, and closed ({r2[0]}, {r2[1]})",
              r2[0] == [_BACK_CARD] and r2[1] == [_BACK_PUSH]
              and not msgs[1][0].endswith(_BACK_UNSURE))
    # Raised again and refused on both channels: what may be out stays listed.
    for name, rec, listed in (("shown on both", {}, ["card", "push"]),
                              ("shown by its card alone", {"out": ["card"]}, ["card"]),
                              ("shown by its push alone", {"out": ["push"]}, ["push"])):
        (r1, r2), _s, msgs = _lives_msgs(
            {"samples": [(_S_ALL_DOWN, [])] * 3, "notify_ok": False, "push_ok": False},
            {"samples": _BACK_AGAIN}, state=_aged_latch(**rec))
        check(f"8 days on, {name}, refused: still listed ({r1[3]})",
              r1[3]["announced"] is False and r1[3].get("unconfirmed") == listed)
        check(f"8 days on, {name}, refused: closed on those alone ({r2[0]}, {r2[1]}, {msgs[1]})",
              r2[0] == [_BACK_CARD] * ("card" in listed)
              and r2[1] == [_BACK_PUSH] * ("push" in listed)
              and all(m.endswith(_BACK_UNSURE) for m in msgs[1]))


def test_an_aged_phone_outage_waits_unwritten_until_it_is_closed_or_raised_again() -> None:
    """Between the two levels (four of nine phones down, fewer than raise it and
    more than clear it) neither happens: nothing is posted, and the file stays
    as it was, so the next start restores it again. A drop between samples is
    not held for it."""
    state = _aged_latch()
    with open(state, encoding="utf-8") as fh:
        before = fh.read()
    (r1, r2), _s = _lives({"samples": [(_down_of(*_FOUR), [])] * 5}, {"samples": _BACK_AGAIN},
                          state=state)
    check(f"8 days, four down: nothing posted ({r1[0]}, {r1[1]})", r1[0] == [] and r1[1] == [])
    check(f"8 days, four down: the latch as it was ({r1[3]})", r1[3] == json.loads(before))
    check(f"8 days, four down: closed after the next start ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [_BACK_PUSH] and _AGED in r2[4])
    healed = [{"ext": e, "state": s} for e in _ALL9 for s in ("Unreachable", "Reachable")]
    (r1,), _s = _lives({"samples": [(_S_UP, []), (_S_UP, healed)]}, state=_aged_latch())
    check(f"8 days, a drop between samples: its card is not held ({r1[0]})",
          len(r1[0]) == 1 and r1[0][0] not in (_OUT_CARD, _BACK_CARD))


def test_the_recovery_of_an_aged_phone_outage_is_owed_until_it_lands() -> None:
    """Refused, not sent with alerts off, or stopped while it was posted, the
    recovery of an alert more than 7 days old is owed like any other: the next
    start posts the late close, card only. Its window runs from the clear, not
    from the 'down' 8 days before."""
    def _stop(_k):
        raise _Killed
    for name, rec, _c, _p, note in _AGED_LATCHES[:2] + _AGED_LATCHES[4:5]:
        for why, how in (("refused", {"notify_ok": False}), ("unanswered", {"notify_ok": None}),
                         ("not sent", {"alerts": False})):
            (r1, r2, r3), _s, msgs = _lives_msgs({"samples": _BACK_AGAIN, **how},
                                                 {"samples": _BACK_AGAIN},
                                                 {"samples": _BACK_AGAIN}, state=_aged_latch(**rec))
            owed = r1[3].get("owed") or {}
            check(f"8 days, {name}, recovery {why}: owed, dated by the clear ({r1[3]})",
                  owed.get("unconfirmed") is note and time.time() - owed["cleared"] < 3600)
            check(f"8 days, {name}, recovery {why}: the late close, once, card only "
                  f"({r2[0]}, {r2[1]}, {r3[0]})",
                  r2[0] == [_LATE_CARD] and r2[1] == [] and r3[0] == [] and r3[1] == []
                  and msgs[1][0].endswith(_BACK_UNSURE) is note)
    (r1, r2), _s = _lives({"samples": _BACK_AGAIN, "notify_ok": _stop}, {"samples": _BACK_AGAIN},
                          state=_aged_latch())
    check(f"8 days, stopped in its recovery: saved as cleared, its close owed ({r1[3]})",
          r1[3]["alerted"] is False and r1[3].get("owed", {}).get("unconfirmed") is False)
    check(f"8 days, stopped in its recovery: the late close, no late push ({r2[0]}, {r2[1]})",
          r2[0] == [_LATE_CARD] and r2[1] == [])


def test_an_aged_phone_outage_from_another_or_an_unknown_boot_is_ignored() -> None:
    """A host reboot empties the drawer, and where the boot cannot be told one may
    have happened in 8 days: nothing to close, one line, and an outage still on
    is raised as a new one. Exactly 7 days old, one raised on this boot is still
    taken for one already out."""
    for name, saved, boot in (("another boot", _BOOT_B, _BOOT_A), ("a boot not saved", None, _BOOT_A),
                              ("a boot that cannot be read", _BOOT_A, None),
                              ("neither boot known", None, None)):
        (r1,), _s = _lives({"samples": _BACK_AGAIN, "boot": boot}, state=_aged_latch(boot=saved))
        check(f"8 days, {name}: ignored, one line ({r1[0]}, {r1[1]}, {r1[4]!r})",
              r1[0] == [] and r1[1] == [] and "restored the" not in r1[4]
              and r1[4].count("ignoring a saved fleet-outage alert") == 1)
        (r1,), _s = _lives({"samples": [(_S_ALL_DOWN, [])] * 4, "boot": boot},
                           state=_aged_latch(boot=saved))
        check(f"8 days, {name}, still down: raised ({r1[0]}, {r1[1]})",
              r1[0] == [_OUT_CARD] and r1[1] == [_OUT_PUSH])
    now = 1_800_000_000.0
    for age, alerted, channels in ((7 * 86400, True, []), (7 * 86400 + 1, False, ["card", "push"]),
                                   (400 * 86400, False, ["card", "push"])):
        rec = pm.load_outage_record(_aged_latch(down_at=int(now) - age), now, _BOOT_A)
        check(f"{age} s old, on this boot: {'held' if alerted else 'holds nothing back'} ({rec})",
              rec["alerted"] is alerted and rec["unconfirmed"] == channels
              and rec["shown"] is True and rec["ignored"] is False)
    # Older than any date: a time that is not a finite number is none.
    rec = pm.load_outage_record(_aged_latch(down_at=float("-inf")), now, _BOOT_A)
    check(f"dated minus infinity, on this boot: ignored ({rec})",
          rec["ignored"] is True and rec["unconfirmed"] == [] and rec["alerted"] is False)
    # A malformed channel list never costs it its recovery.
    (r1,), _s = _lives({"samples": _BACK_AGAIN}, state=_aged_latch(out="card"))
    check(f"8 days, channels malformed: counted as both, one line ({r1[0]}, {r1[1]}, {r1[4]!r})",
          r1[0] == [_BACK_CARD] and r1[1] == [_BACK_PUSH] and r1[4].count("malformed") == 1)


def test_a_late_close_names_the_phones_still_down_in_full_or_not_at_all() -> None:
    """The phones a recovery found still down are kept for the late close
    only as a list it can name in full: at most 190 characters joined, so
    the card's 500 characters keep its last sentence. A longer list is not
    kept, and the close says only that enough phones came back, which is
    true for any list. Cut at 64 names, it said the phones past them came
    back."""
    now = 1_797_460_000.0
    for why, down, whole in (("3 phones", ["11", "13", "17"], True),
                             ("64 names in 190 characters", [str(i % 10) for i in range(64)], True),
                             ("65 names in 193 characters", [str(i % 10) for i in range(65)], False),
                             ("50 names in 298 characters", [str(1000 + i) for i in range(50)], False)):
        state = _outage_file()
        pm.save_outage_state(False, now, state, boot=_BOOT_A,
                             owed={"cleared": now - 60, "unconfirmed": False, "down": down})
        with open(state, encoding="utf-8") as fh:
            saved = json.load(fh)["owed"]
        check(f"{why}: {'kept' if whole else 'not kept'} ({len(saved.get('down') or [])} saved)",
              saved.get("down") == down if whole else "down" not in saved)
        notes, _p, _e, _h = _clocked_life(_BACK_AGAIN, {"t": now}, state)
        msg = notes[0][1] if notes else ""
        back = f"except exts {', '.join(down)}. No card" if whole else \
            "enough phones came back to end it. No card"
        check(f"{why}: the close says {back[:30]!r}…, whole, under 500 ({len(msg)}: {msg[:90]!r}…)",
              back in msg and msg.endswith("is recorded as shown.") and len(msg) <= 500)
    for ts in (-1e300, -1e17, float("nan")):
        check(f"_dated({ts}) does not raise ({pm._dated(ts)!r})", pm._dated(ts) == "an unknown time")


def test_a_late_close_at_the_end_of_its_window_is_not_kept_past_it() -> None:
    """Restored moments before its window ends and posted just after it (a
    start that straddles the end): the close is posted, as the start-up line
    says, kept for a second, so refused it is dropped at the next cycle with
    the give-up line. Kept for 0, it got notify_retry's hour, and was retried
    past the 7 days."""
    clk = {"t": 1_797_460_000.0}
    cleared = int(clk["t"] - pm.OUTAGE_STATE_MAX_AGE_S + 150)     # cycles are 300 s
    posts: list = []

    def _refuse(_k):
        posts.append(clk["t"] - cleared - pm.OUTAGE_STATE_MAX_AGE_S)
        return False
    _n, _p, err, held = _clocked_life([(_S_UP, [])] * 6, clk, _plant_owed(cleared, down=[]),
                                      notify_ok=_refuse)
    check(f"posted once, just past the window, never retried ({posts} s past)",
          len(posts) == 1 and 0 < posts[0] <= 300)
    check(f"given up on with one line ({err!r})",
          err.count("close owed since") == 1 and _GIVE_UP in err and "posted now" in err)
    check(f"the latch stops carrying it ({held})", held == _CLEARED_LATCH)


def test_a_late_close_retried_on_a_later_day_keeps_its_last_sentence() -> None:
    """The longest list a close owed keeps (_OWED_DOWN_CHARS), with the
    not-recorded note and two-digit days, still fits the card when the
    first post is refused and notify_retry posts it on the next day with its
    longest note ("Sent late: written at ..."): the list and the last
    sentence arrive whole. At 200 characters, that retry cut the last
    sentence."""
    import datetime as _dt
    t0 = time.mktime(_dt.datetime(2026, 12, 12, 23, 50).timetuple())     # local time
    size = pm._OWED_DOWN_CHARS
    n = (size - 5) // 5
    down = [str(100 + i) for i in range(n)] + ["1" * (size - 5 * n)]
    clk, calls = {"t": t0}, []

    def _first_refused(_k):
        calls.append(clk["t"])
        return len(calls) > 1
    notes, _p, _e, held = _clocked_life(
        _BACK_AGAIN, clk, _plant_owed(t0 - 2 * 86400, down=down, unconfirmed=True),
        notify_ok=_first_refused)
    msg = notes[1][1] if len(notes) > 1 else ""
    check(f"precondition: a list of {len(', '.join(down))} characters, kept whole "
          f"({pm._down_fits(down)})", len(", ".join(down)) == size and pm._down_fits(down))
    check(f"refused at 23:55, posted by its retry the next day "
          f"({[time.strftime('%d %H:%M', time.localtime(c)) for c in calls]})",
          len(calls) == 2 and time.localtime(calls[0]).tm_mday == 12
          and time.localtime(calls[1]).tm_mday == 13)
    check(f"the retry names every phone and keeps its last sentence, with the late note "
          f"({len(msg)}: …{msg[-160:]!r})",
          f"except exts {', '.join(down)}. No card saying so is recorded as shown. The "
          "latest outage alert is not recorded as shown, so it may not have been." in msg
          and "Sent late: written at 23:55 on Sat 12 Dec" in msg and len(msg) <= 500
          and held == _CLEARED_LATCH)


# --------------------------------------------------------------------------- #
# v0.130.9: a stop between a post and the save that records it, and the
# outside line's alert across restarts.
# --------------------------------------------------------------------------- #
def _stop_at(n, ok=True):
    """A `notify_ok` or `push_ok`: the process stops at post `n` (from 1),
    which has landed (the harness records each post before it is answered).
    The posts before it are answered `ok`, or `ok(k)`."""
    def answer(k):
        if k == n:
            raise _Killed
        return ok(k) if callable(ok) else ok
    return answer


def test_a_down_whose_card_landed_as_the_add_on_stopped_is_closed_after_the_restart() -> None:
    """v0.130.9. The latch was written once the card and the push had been
    answered, so an add-on stopped in between left an accepted "phones
    unreachable" and no latch: with the phones back after the restart nothing
    closed it. The latch is now written first, not confirmed as shown on the
    channels about to be used."""
    for name, target, kill, want in (
            ("at the card", _TARGET, {"notify_ok": _stop_at(1)}, ["card", "push"]),
            ("at the push", _TARGET, {"push_ok": _stop_at(1)}, ["card", "push"]),
            ("at the card, no push target", "", {"notify_ok": _stop_at(1)}, ["card"])):
        first = {"samples": _OUTAGE, "target": target, **kill}
        (r1, r2), _s, msgs = _lives_msgs(first, {"samples": _BACK_AGAIN, "target": target})
        check(f"{name}: precondition — the 'down' card landed ({r1[0]})", r1[0] == [_OUT_CARD])
        check(f"{name}: on disk before the post, not confirmed as shown ({r1[3]})",
              (r1[3] or {}).get("alerted") is True and r1[3].get("announced") is False
              and r1[3].get("unconfirmed") == want and r1[3].get("boot") == _BOOT_A)
        check(f"{name}: closed after the restart, on those channels ({r2[0]}, {r2[1]})",
              r2[0] == [_BACK_CARD] and r2[1] == ([_BACK_PUSH] if target else []))
        check(f"{name}: with the note, and the latch cleared ({msgs[1]}, {r2[3]})",
              msgs[1][0].endswith(_BACK_UNSURE) and r2[3] == _CLEARED_LATCH)
        (_r1, r2), _s = _lives(first, {"samples": _STILL_DOWN_THEN_BACK, "target": target})
        check(f"{name}: an outage still on is raised again, then recovers ({r2[0]}, {r2[1]})",
              r2[0] == [_OUT_CARD, _BACK_CARD]
              and r2[1] == ([_OUT_PUSH, _BACK_PUSH] if target else []))


def test_a_down_raised_again_as_the_add_on_stopped_lists_the_card_it_posted() -> None:
    """The first 'down' reached nobody for sure but the phone (its card was
    refused, its push got no answer), so the latch lists the push alone. The
    restarted process raises it again, its card lands, and the add-on stops.
    The next one closes the card too; before, the list was still the first
    one's and the card stayed. With no push target left, the push listed
    before the restart is kept: that push is still unconfirmed."""
    for target, name in ((_TARGET, "push target set"), ("", "push target since removed")):
        (r1, r2, r3), _s = _lives(
            {"samples": _OUTAGE, "notify_ok": False, "push_ok": None},
            {"samples": [(_S_ALL_DOWN, [])] * 3, "notify_ok": _stop_at(1), "target": target},
            {"samples": _BACK_AGAIN})
        check(f"{name}: precondition — the push alone is unconfirmed ({r1[3]})",
              r1[3].get("unconfirmed") == ["push"])
        check(f"{name}: raised again, and the latch lists both ({r2[0]}, {r2[3]})",
              r2[0] == [_OUT_CARD] and r2[3].get("unconfirmed") == ["card", "push"])
        check(f"{name}: both are closed ({r3[0]}, {r3[1]})",
              r3[0] == [_BACK_CARD] and r3[1] == [_BACK_PUSH])


def test_an_up_whose_card_landed_as_the_add_on_stopped_does_not_silence_the_next_outage() -> None:
    """The latch was cleared once the 'up' card and push had been answered. An
    add-on stopped in between restarted with the outage latched as shown, so
    phones down again after the restart raised nothing at all, behind a card
    saying they had recovered. The latch is now cleared first, its close owed."""
    for name, kill in (("at the card", {"notify_ok": _stop_at(2)}),
                       ("at the push", {"push_ok": _stop_at(2)})):
        first = {"samples": _OUTAGE + [(_S_UP, [])] * 2, **kill}
        (r1, r2), _s = _lives(first, {"samples": [(_S_ALL_DOWN, [])] * 3})
        check(f"{name}: precondition — the 'up' card landed ({r1[0]})",
              r1[0] == [_OUT_CARD, _BACK_CARD])
        check(f"{name}: on disk before the post, cleared, its close owed ({r1[3]})",
              (r1[3] or {}).get("alerted") is False
              and (r1[3].get("owed") or {}).get("unconfirmed") is False
              and r1[3]["owed"].get("down") == [] and r1[3]["owed"].get("boot") == _BOOT_A)
        check(f"{name}: the next outage is raised, card and push ({r2[0]}, {r2[1]})",
              r2[0] == [_CLOSED_CARD, _OUT_CARD] and r2[1] == [_OUT_PUSH])
        (_r1, r2), _s = _lives(first, {"samples": _BACK_AGAIN})
        check(f"{name}: with the phones still up, the dated close, no push ({r2[0]}, {r2[1]})",
              r2[0] == [_CLOSED_CARD] and r2[1] == [] and r2[3] == _CLEARED_LATCH)


def test_an_up_of_a_down_shown_by_its_push_alone_is_cleared_before_it_is_posted() -> None:
    """The 'down' card was refused on every post and its push delivered, so no
    close is owed; the latch still says shown. The 'up' clears it first all
    the same, with a close owed while the post is out, so the next outage is
    not held back."""
    (r1, r2), _s = _lives({"samples": _OUTAGE + [(_S_UP, [])] * 2,
                           "notify_ok": _stop_at(4, ok=False)},
                          {"samples": [(_S_ALL_DOWN, [])] * 3})
    check(f"push alone: precondition — stopped at the 'up' card ({r1[0]}, {r1[1]})",
          r1[0] == [_OUT_CARD] * 3 + [_BACK_CARD] and r1[1] == [_OUT_PUSH])
    check(f"push alone: cleared before the post ({r1[3]})",
          r1[3].get("alerted") is False and bool(r1[3].get("owed")))
    check(f"push alone: the next outage is raised ({r2[0]}, {r2[1]})",
          r2[0][-1:] == [_OUT_CARD] and r2[1] == [_OUT_PUSH])


def test_an_up_of_a_down_not_shown_is_sent_again_after_a_stop() -> None:
    """A 'down' nobody confirmed is latched as such, and that latch holds no
    later 'down' back, so its 'up' is not written ahead: stopped as its card
    landed, the restarted process sends it again. A repeated "phones back" is
    harmless; one written off before its push was sent would be lost."""
    first = {"samples": _OUTAGE + [(_S_UP, [])] * 2, "push_ok": None,
             "notify_ok": _stop_at(4, ok=None)}
    (r1, r2), _s = _lives(first, {"samples": _BACK_AGAIN})
    check(f"not shown: precondition — stopped at the 'up' card ({r1[0]}, {r1[1]})",
          r1[0][-1:] == [_BACK_CARD] and r1[1] == [_OUT_PUSH])
    check(f"not shown: still latched, unconfirmed on both ({r1[3]})",
          r1[3].get("alerted") is True and r1[3].get("unconfirmed") == ["card", "push"])
    check(f"not shown: the 'up' goes out on both ({r2[0]}, {r2[1]})",
          r2[0] == [_BACK_CARD] and r2[1] == [_BACK_PUSH])
    (_r1, r2), _s = _lives(first, {"samples": [(_S_ALL_DOWN, [])] * 3})
    check(f"not shown: down again, it is raised ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD] and r2[1] == [_OUT_PUSH])


def test_a_stop_during_the_up_of_a_partial_recovery_keeps_the_phones_still_down() -> None:
    """The 'up' can fire with a phone still down. The close saved before it is
    posted names that phone, so the late close does not say all came back."""
    back = {**_S_UP, "reachable": 8, "unreachable": 1, "unreachable_exts": ["17"],
            "expected": 9}
    (r1, r2), _s, msgs = _lives_msgs({"samples": _OUTAGE + [(back, [])] * 2,
                                      "notify_ok": _stop_at(2)}, {"samples": [(back, [])]})
    check(f"partial: precondition — stopped at the 'up' card ({r1[0]})",
          r1[0] == [_OUT_CARD, _BACK_CARD])
    check(f"partial: the close saved names it ({r1[3]})",
          (r1[3].get("owed") or {}).get("down") == ["17"])
    check(f"partial: and so does the late close ({msgs[1]})",
          len(msgs[1]) == 1 and "the phones came back, except ext 17." in msgs[1][0])


def test_the_close_saved_before_an_up_only_the_push_announced_is_as_complete() -> None:
    """The 'down' card is refused on every post and its push is delivered: no
    outage card is up, but the reader was told. The 'up' of it, with a phone
    still down, is saved as a close owed naming that phone, and after a stop at
    its card the late close says so."""
    back = {**_S_UP, "reachable": 8, "unreachable": 1, "unreachable_exts": ["17"],
            "expected": 9}
    clk, state = {"t": 1_797_460_000.0}, _outage_file()
    # posts: the 'down', its retries on the next cycles, then the 'up'
    notes, pushes, _e, held = _clocked_life(_OUTAGE + [(back, [])] * 2, clk, state,
                                            notify_ok=False, push_ok=True)
    posts = [t for t, _m in notes]
    stop = posts.index(_BACK_CARD) + 1
    check(f"push only: precondition — the 'down' card never landed ({posts}, {pushes})",
          posts[:stop - 1] == [_OUT_CARD] * (stop - 1) and pushes[:1] == [_OUT_PUSH])
    clk, state = {"t": 1_797_460_000.0}, _outage_file()
    notes, _p, _e, held = _clocked_life(_OUTAGE + [(back, [])] * 2, clk, state,
                                        notify_ok=_stop_at(stop, ok=False), push_ok=True)
    seen = [t for t, _m in notes]
    check(f"push only: stopped at the 'up' card, its close is owed and names the phone "
          f"({seen}, {held})", seen == posts[:stop] and held.get("alerted") is False
          and (held.get("owed") or {}).get("down") == ["17"]
          and held["owed"].get("unconfirmed") is False)
    notes, pushes, _e, held = _clocked_life([(back, [])], clk, state)
    check(f"push only: and the late close says so ({notes}, {pushes})",
          len(notes) == 1 and "the phones came back, except ext 17." in notes[0][1]
          and pushes == [] and "owed" not in held)


def test_the_retry_of_a_refused_card_keeps_the_push_and_the_time_of_its_down() -> None:
    """The 'down' card is refused and its push gets no answer, so the latch
    lists the push. Saved before the card's retry, it lists both, at the
    'down' time and not the retry's; stopped there, both are closed. Refused
    again, it is the push alone once more, still at the 'down' time."""
    down = _OUTAGE + [(_S_ALL_DOWN, [])] * 3
    clk = {"t": 1_797_460_000.0}
    _n, _p, _e, held = _clocked_life(down, clk, step=300, notify_ok=False, push_ok=None)
    raised = int(1_797_460_000 + 3 * 300)               # cycle 2, the third step
    check(f"push unanswered: refused again, the push alone, at its time ({held})",
          held.get("unconfirmed") == ["push"] and held.get("down_at") == raised)
    clk, state = {"t": 1_797_460_000.0}, _outage_file()
    notes, _p, _e, held = _clocked_life(down, clk, state, notify_ok=_stop_at(3, ok=False),
                                        push_ok=None)
    check(f"push unanswered: precondition — stopped at the second retry ({len(notes)})",
          len(notes) == 3)
    check(f"push unanswered: before a retry, both, at the 'down' time ({held})",
          held.get("unconfirmed") == ["card", "push"] and held.get("down_at") == raised)
    notes, pushes, _e, _h = _clocked_life(_BACK_AGAIN, clk, state)
    check(f"push unanswered: both are closed ({[t for t, _m in notes]}, {pushes})",
          [t for t, _m in notes] == [_BACK_CARD] and pushes == [_BACK_PUSH])


def _with_failing_saves(fail):
    """A fresh poller whose outage-latch saves fail at the numbers in `fail`
    (from 1), and the list each save's (alerted, announced) is added to."""
    mod, saves = _process(), []
    real = mod.save_outage_state

    def save(alerted, at, path=None, **kw):
        if path is not None:                            # the outside line's
            return real(alerted, at, path=path, **kw)
        saves.append((alerted, bool(alerted and kw.get("announced"))))
        return False if len(saves) in fail else real(alerted, at, **kw)
    mod.save_outage_state = save
    return mod, saves


def _failing_life(samples, fail, state, **kw):
    """One life of _with_failing_saves: (its saves, stderr, the latch file)."""
    import contextlib
    import io
    mod, saves = _with_failing_saves(fail)
    with contextlib.redirect_stderr(io.StringIO()) as err:
        _drive_samples(samples, pushes=[], target=_TARGET, state_path=state, mod=mod,
                       retry=_nr_copy("notify_retry_rtpmon_failing"), **kw)
    held = None
    if os.path.exists(state):
        with open(state, encoding="utf-8") as fh:
            held = json.load(fh)
    return saves, err.getvalue(), held


def test_an_outage_latch_that_could_not_be_saved_is_saved_in_a_later_cycle() -> None:
    """v0.130.9. A save that failed was not tried again. One that failed at a
    'down' left its card up after a restart with the phones back; one at an
    'up' left the latch saying the 'down' was out, so an outage that began
    before the restarted poller had seen the phones clear was held as one
    already announced. Now each cycle tries the latest save again until it
    succeeds, and one line is logged until then."""
    line = "could not save the fleet-outage alert's state; trying again each cycle"
    state = _outage_file()
    saves, err, held = _failing_life(_OUTAGE + [(_S_ALL_DOWN, [])] * 4, (1, 2, 3, 4), state)
    check(f"save fails at the 'down': tried until it succeeds, then no more ({saves})",
          saves == [(True, False)] + [(True, True)] * 4 and held.get("announced") is True)
    check(f"save fails at the 'down': logged once ({err!r})", err.count(line) == 1)
    (r2,), _s = _lives({"samples": _BACK_AGAIN}, state=state)
    check(f"save fails at the 'down': closed after the restart ({r2[0]})", r2[0] == [_BACK_CARD])
    state = _outage_file()
    saves, err, held = _failing_life(_OUTAGE + [(_S_UP, [])] * 5, (3, 4, 5), state)
    check(f"save fails at the 'up': tried until it succeeds ({saves}, {held})",
          saves == [(True, False), (True, True)] + [(False, False)] * 4
          and held == _CLEARED_LATCH)
    (r2,), _s = _lives({"samples": [(_S_ALL_DOWN, [])] * 3}, state=state)
    check(f"save fails at the 'up': the next outage is raised ({r2[0]}, {r2[1]})",
          r2[0] == [_OUT_CARD] and r2[1] == [_OUT_PUSH])
    # A save that fails before a post, and one that succeeds after it: nothing
    # is left to try, and a later failure is logged again.
    saves, err, _h = _failing_life(_OUTAGE + [(_S_ALL_DOWN, [])] * 2 + [(_S_UP, [])] * 3,
                                   (1, 3), _outage_file())
    check(f"save fails before each post alone: two saves an event ({saves})",
          saves == [(True, False), (True, True), (False, False), (False, False)])
    check(f"save fails twice, apart: logged each time ({err!r})", err.count(line) == 2)


def test_a_refused_down_whose_retry_landed_as_the_add_on_stopped_is_closed() -> None:
    """notify_retry posts a refused 'down' card again at the top of a later
    cycle. The latch says before that post that the card may be out, whether
    the 'down' was shown by its push or not shown at all, and says again that
    it is not once it is refused again."""
    down = _OUTAGE + [(_S_ALL_DOWN, [])] * 2
    for name, target, before in (
            ("shown by its push", _TARGET, {"announced": True, "out": ["push"]}),
            ("not shown", "", {"announced": False})):
        same = {"samples": down, "target": target}
        (r0,), _s = _lives({**same, "notify_ok": False})
        got = {k: r0[3].get(k) for k in ("announced", "out", "unconfirmed") if k in r0[3]}
        check(f"{name}: refused on every post, the latch lists no card ({r0[3]})", got == before)
        (r1, r2), _s = _lives({**same, "notify_ok": _stop_at(2, ok=False)},
                              {"samples": _BACK_AGAIN, "target": target})
        check(f"{name}: precondition — stopped at the retry ({r1[0]})", r1[0] == [_OUT_CARD] * 2)
        check(f"{name}: the latch says the card may be out ({r1[3]})",
              r1[3].get("alerted") is True and "out" not in r1[3]
              and r1[3].get("unconfirmed") == (None if target else ["card"]))
        check(f"{name}: and it is closed after the restart ({r2[0]}, {r2[1]})",
              r2[0] == [_BACK_CARD] and r2[1] == ([_BACK_PUSH] if target else []))


# --- the outside line ------------------------------------------------------- #
_LINE_DOWN = "Switchboard: outside line down"
_LINE_BACK = "Switchboard: outside line recovered"
_LINE_CLOSED = "Switchboard: outside line alert cleared"
_REG, _REJ = "Registered", "Rejected"
_LINE_OUT = [_REG, _REJ, _REJ]                          # 'down' on cycle 2
_LINE_UNSURE = pm.TRUNK_UNCONFIRMED_NOTE if hasattr(pm, "TRUNK_UNCONFIRMED_NOTE") else "?"


def _trunk_file(text=None):
    path = os.path.join(tempfile.mkdtemp(prefix="sb-trunk-"), "trunk-alert.json")
    if text is not None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    return path


def _trunk_lives(*runs, path=None):
    """run() through restarts with the outside line watched and every phone
    up. Each run: `line` (its registration status in each cycle, None when
    AMI does not answer) and any _drive_samples argument; or `clk` and `step`,
    for a run on that fake clock (_clocked_life). A fresh poller and
    notify_retry each time, against one latch file. Returns [(cards
    [(title, message)], stderr, the latch file's content or None)] per run,
    the pushes of every run together, and the file."""
    import io
    path, out, pushed = path or _trunk_file(), [], []
    for r in runs:
        r = dict(r)
        line = r.pop("line")
        kw = {"samples": [(_S_UP, [])] * len(line), "trunk": line, "trunk_path": path,
              "target": _TARGET, **r}
        if "clk" in kw:
            notes, pushes, err, _held = _clocked_life(kw.pop("samples"), kw.pop("clk"), **kw)
        else:
            pushes, buf, real_err = [], io.StringIO(), sys.stderr
            kw.setdefault("retry", _nr_copy("notify_retry_rtpmon_trunk"))
            try:
                sys.stderr = buf
                notes = _drive_samples(kw.pop("samples"), pushes=pushes, mod=_process(), **kw)
            finally:
                sys.stderr = real_err
            err = buf.getvalue()
        pushed += pushes
        held = None
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                try:
                    held = json.load(fh)
                except (ValueError, RecursionError):
                    held = "not JSON"           # a planted file nothing wrote over
        out.append((notes, err, held))
    return out, pushed, path


def _t(life):
    return [t for t, _m in life[0]]


def test_the_outside_line_alert_is_closed_when_it_recovers_during_a_restart() -> None:
    """v0.130.9. The alert was in memory only: a line that came back while the
    add-on restarted got no recovery, and "outside line down" stayed in the
    drawer for good. It is latched now, in a file of its own, and the first
    cycle that reads Registered closes it, warm-up included."""
    (r1, r2, r3), pushed, _p = _trunk_lives({"line": _LINE_OUT}, {"line": [_REG]},
                                            {"line": [_REG] * 3})
    check(f"line: precondition — the card was shown ({_t(r1)})", _t(r1) == [_LINE_DOWN])
    check(f"line: latched as shown, with its time and boot ({r1[2]})",
          r1[2].get("alerted") is True and r1[2].get("announced") is True
          and abs(r1[2].get("down_at", 0) - time.time()) < 60 and r1[2].get("boot") == _BOOT_A
          and "unconfirmed" not in r1[2] and "out" not in r1[2])
    check(f"line: closed in the restarted process's first cycle ({r2[0]})",
          r2[0] == [(_LINE_BACK, "The outside line has recovered — inbound calling is back.")])
    check(f"line: the latch is cleared ({r2[2]})", r2[2] == _CLEARED_LATCH)
    check(f"line: a later restart posts nothing ({_t(r3)})", r3[0] == [])
    check(f"line: card only, never a push ({pushed})", pushed == [])


def test_an_outside_line_still_down_after_a_restart_is_not_raised_twice() -> None:
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT},
                                    {"line": [_REJ, None, "", _REJ, "Unregistered", _REG, _REG]})
    check(f"line: no second 'down', and one recovery ({_t(r1)}, {_t(r2)})",
          _t(r1) == [_LINE_DOWN] and _t(r2) == [_LINE_BACK])
    # Down again after it: a new alert, latched afresh.
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG, _REJ, _REJ]}, {"line": [_REG]})
    check(f"line: down, back, down again, then closed after the restart ({_t(r1)}, {_t(r2)})",
          _t(r1) == [_LINE_DOWN, _LINE_BACK, _LINE_DOWN] and _t(r2) == [_LINE_BACK])


def test_an_outside_line_latch_stays_right_over_two_restarts() -> None:
    """What a restart restores, it keeps: the next restart finds the same."""
    # Shown, and still down over two restarts: still shown.
    (_r1, r2, r3), _p, _f = _trunk_lives({"line": _LINE_OUT}, {"line": [_REJ] * 3},
                                         {"line": [_REJ] * 3 + [_REG]})
    check(f"line twice: never raised again ({_t(r2)}, {_t(r3)})",
          r2[0] == [] and _t(r3) == [_LINE_BACK] and r2[2].get("announced") is True)
    check(f"line twice: closed with no note ({r3[0]})", _LINE_UNSURE not in r3[0][0][1])
    # Shown, and its recovery refused after the restart: the close owed says so.
    (_r1, r2, r3), _p, _f = _trunk_lives({"line": _LINE_OUT},
                                         {"line": [_REG], "notify_ok": False}, {"line": [_REG]})
    check(f"line twice, shown and its recovery refused: owed, with no note ({r2[2]}, {r3[0]})",
          (r2[2].get("owed") or {}).get("unconfirmed") is False
          and _t(r3) == [_LINE_CLOSED] and _LINE_UNSURE not in r3[0][0][1])
    # Not confirmed, and the line cannot be read in the next life: neither
    # raised again nor closed, so the file still says it.
    first = {"line": _LINE_OUT, "notify_ok": None}
    (r1, r2, r3), _p, _f = _trunk_lives(first, {"line": [None] * 3}, {"line": [_REG]})
    check(f"line twice, unread: the latch as it was ({r1[2]}, {r2[2]})",
          r2[2] == r1[2] and r2[0] == [])
    check(f"line twice, unread: closed when it can be read ({_t(r3)})", _t(r3) == [_LINE_BACK])
    # Not confirmed, then a recovery that is refused: its close is owed.
    (_r1, r2, r3), _p, _f = _trunk_lives(first, {"line": [_REG], "notify_ok": False},
                                         {"line": [_REG]})
    check(f"line twice, recovery refused: owed, with the note ({r2[2]})",
          (r2[2].get("owed") or {}).get("unconfirmed") is True)
    check(f"line twice, recovery refused: closed by the next life ({r3[0]})",
          _t(r3) == [_LINE_CLOSED] and r3[0][0][1].endswith(_LINE_UNSURE))
    # A close owed that is refused, then a 'down' refused over it: the first
    # 'down' card is still in the drawer, so the latch lists it.
    (_r1, r2, r3), _p, _f = _trunk_lives(
        {"line": _LINE_OUT + [_REG], "notify_ok": lambda k: k == 1},
        {"line": [_REJ] * 3, "notify_ok": False}, {"line": [_REG]})
    check(f"line twice, 'down' refused over a close owed: may be out ({r2[2]})",
          r2[2].get("alerted") is True and r2[2].get("unconfirmed") == ["card"])
    check(f"line twice, 'down' refused over a close owed: closed ({_t(r3)})",
          _t(r3) == [_LINE_BACK])


def test_an_outside_line_alert_not_confirmed_as_shown() -> None:
    """Sent and not answered: the latch says so. Back after the restart, it is
    closed with the note; still down, it is raised again in its own words. One
    refused on every post, with no earlier card out, reached nobody: it is
    raised again if the line is still down, and closed by nothing."""
    first = {"line": _LINE_OUT, "notify_ok": None}
    (r1, r2), _p, _f = _trunk_lives(first, {"line": [_REG]})
    check(f"line unanswered: latched as not confirmed ({r1[2]})",
          r1[2].get("alerted") is True and r1[2].get("announced") is False
          and r1[2].get("unconfirmed") == ["card"])
    check(f"line unanswered: closed with the note ({r2[0]})",
          r2[0] == [(_LINE_BACK, "The outside line has recovered — inbound calling is back."
                                 + _LINE_UNSURE)] and r2[2] == _CLEARED_LATCH)
    check(f"line unanswered: the start says what it restored ({r2[1]!r})",
          "restored the outside-line alert raised before the restart, not recorded as shown: "
          "with link health alerts on, it is raised again if a check finds the line still "
          "down and closed if one finds it well" in r2[1])
    (r1, r2, r3), _p, _f = _trunk_lives(first, {"line": [_REJ] * 4}, {"line": [_REG]})
    check(f"line unanswered: raised once more while still down ({_t(r2)}, {r2[2]})",
          _t(r2) == [_LINE_DOWN] and r2[2].get("announced") is True)
    check(f"line unanswered: then closed, with no note ({r3[0]})",
          _t(r3) == [_LINE_BACK] and _LINE_UNSURE not in r3[0][0][1])
    refused = {"line": _LINE_OUT, "notify_ok": False}
    (r1, r2), _p, _f = _trunk_lives(refused, {"line": [_REG] * 2})
    check(f"line refused: nothing to close ({r1[2]}, {_t(r2)})",
          r1[2].get("alerted") is True and "unconfirmed" not in r1[2] and r2[0] == [])
    (r1, r2), _p, _f = _trunk_lives(refused, {"line": [_REJ] * 3})
    check(f"line refused: raised by the restarted process ({_t(r2)})", _t(r2) == [_LINE_DOWN])


def test_an_outside_line_card_refused_and_then_posted_by_its_retry_counts_as_shown() -> None:
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REJ], "notify_ok": lambda k: k > 1},
                                    {"line": [_REJ] * 3 + [_REG]})
    check(f"line retry: posted on the next cycle, latched as shown ({_t(r1)}, {r1[2]})",
          _t(r1) == [_LINE_DOWN] * 2 and r1[2].get("announced") is True)
    check(f"line retry: not raised twice, then recovered ({_t(r2)})", _t(r2) == [_LINE_BACK])
    # The retry gets no answer: it may have landed.
    (r1, r2), _p, _f = _trunk_lives(
        {"line": _LINE_OUT + [_REJ], "notify_ok": lambda k: None if k > 1 else False},
        {"line": [_REG]})
    check(f"line retry unanswered: not confirmed as shown, and closed ({r1[2]}, {_t(r2)})",
          r1[2].get("unconfirmed") == ["card"] and _t(r2) == [_LINE_BACK])


def test_an_outside_line_recovery_refused_and_lost_to_a_restart_is_closed_after_it() -> None:
    """The recovery card is refused, and the queue dies with the process. The
    cleared latch carries the close owed, and the restarted process posts it
    in its first cycle: past tense, dated, no claim about the line now. A line
    down again is raised as usual, over it."""
    import re
    first = {"line": _LINE_OUT + [_REG] * 2, "notify_ok": lambda k: k == 1}
    (r1, r2, r3), pushed, _f = _trunk_lives(first, {"line": [_REG] * 2}, {"line": [_REG]})
    owed = (r1[2] or {}).get("owed") or {}
    check(f"line owed: the cleared latch carries it ({r1[2]})",
          r1[2].get("alerted") is False and owed.get("unconfirmed") is False
          and owed.get("boot") == _BOOT_A and abs(owed.get("cleared", 0) - time.time()) < 60)
    check(f"line owed: posted once, dated, in the past tense ({r2[0]})",
          _t(r2) == [_LINE_CLOSED]
          and re.fullmatch(r"The outside-line alert cleared at " + _DATED_RE + r": the line "
                           r"had recovered\. No card saying so is recorded as shown\.",
                           r2[0][0][1]) is not None)
    check(f"line owed: the log says so ({r2[1]!r})",
          "the outside-line alert cleared at" in r2[1] and "its close is posted now" in r2[1])
    check(f"line owed: then nothing is owed ({r2[2]}, {_t(r3)})",
          r2[2] == _CLEARED_LATCH and r3[0] == [])
    check(f"line owed: never a push ({pushed})", pushed == [])
    (_r1, r2), _p, _f = _trunk_lives(first, {"line": [_REJ] * 3})
    check(f"line owed: a line down again is raised over it ({_t(r2)}, {r2[2]})",
          _t(r2) == [_LINE_CLOSED, _LINE_DOWN] and r2[2].get("alerted") is True)
    # The 'down' never confirmed either: the close says that too.
    (_r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG], "notify_ok": None},
                                     {"line": [_REG]})
    check(f"line owed, 'down' unanswered: the note ({r2[0]})",
          _t(r2) == [_LINE_CLOSED] and r2[0][0][1].endswith(_LINE_UNSURE))


def test_an_outside_line_recovery_is_kept_past_the_hour_until_it_lands() -> None:
    """notify_retry gives an ordinary card an hour. Home Assistant refuses the
    recovery for 5 hours, and then takes it: it is posted, with its late note.
    Before, it was given up on after the hour and the 'down' card stayed. One
    never taken is given up on 7 days after the clear, with a line saying the
    card may still be up."""
    clk, hours = {"t": 1_797_460_000.0}, []
    t0 = clk["t"]

    def _after_five_hours(k):
        hours.append((clk["t"] - t0) / 3600)
        return k == 1 or hours[-1] > 5
    (r1,), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG] * 80, "clk": clk,
                                  "notify_ok": _after_five_hours})
    check(f"line hour: posted once Home Assistant takes it, and not again ({hours}, {r1[2]})",
          set(_t(r1)[1:]) == {_LINE_BACK} and "Sent late" in r1[0][-1][1]
          and hours[-2] <= 5 < hours[-1] < 6.2 and r1[2] == _CLEARED_LATCH
          and "close owed since" not in r1[1])
    check(f"line hour: hourly after the first hour, so not once a cycle ({len(r1[0])} posts)",
          10 < len(r1[0]) < 22)
    clk = {"t": 1_797_460_000.0}
    (r1,), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG] * 60, "clk": clk, "step": 4 * 3600,
                                  "notify_ok": lambda k: k == 1})
    check(f"line window: given up on after 7 days, once ({r1[1]!r})",
          r1[1].count("the outside-line close owed since") == 1
          and "the outside line card may still be in Home Assistant's notifications" in r1[1])
    check(f"line window: nothing is owed after it ({r1[2]})", r1[2] == _CLEARED_LATCH)


def _trunk_owed_file(cleared, **extra):
    return _trunk_file(json.dumps({**_CLEARED_LATCH, "owed": {
        "cleared": int(cleared), "unconfirmed": False, "boot": _BOOT_A, **extra}}))


def test_a_late_outside_line_close_that_is_refused_is_retried_and_then_done_with() -> None:
    """The close restored after a restart is refused, and its retry lands: the
    latch stops carrying it. A 'down' that replaces it before it lands names it
    at its clear time, not at the time it was written. One whose window ends
    as it is posted is not retried past the window."""
    (r1, r2), _p, _f = _trunk_lives({"line": [_REG] * 3, "notify_ok": lambda k: k > 1},
                                    {"line": [_REG]},
                                    path=_trunk_owed_file(time.time() - 7200))
    check(f"late close: refused, then posted by its retry ({_t(r1)}, {r1[2]})",
          _t(r1) == [_LINE_CLOSED] * 2 and r1[2] == _CLEARED_LATCH and r2[0] == [])
    cleared = int(time.time()) - 2 * 86400
    # Refused in cycles 0, 1 and 2; the 'down' of cycle 2 is the fourth post.
    (r1,), _p, _f = _trunk_lives({"line": [_REJ] * 3, "notify_ok": lambda k: k > 3},
                                 path=_trunk_owed_file(cleared))
    named = [m for t, m in r1[0] if t == _LINE_DOWN]
    check(f"late close: the 'down' over it names it at its clear time ({named})",
          len(named) == 1 and named[0].endswith(
              f"outside line alert cleared at {pm._dated(cleared)}."))
    clk = {"t": 1_797_460_000.0}
    (r1,), _p, _f = _trunk_lives(
        {"line": [_REG] * 6, "clk": clk, "notify_ok": False},
        path=_trunk_owed_file(clk["t"] - pm.OUTAGE_STATE_MAX_AGE_S + 150))   # 300 s cycles
    check(f"late close at the end of its window: posted once, then given up on ({_t(r1)}, "
          f"{r1[1]!r})", _t(r1) == [_LINE_CLOSED] and r1[1].count("close owed since") == 1
          and r1[2] == _CLEARED_LATCH)
    # One whose window had ended before the start: a line, and nothing posted.
    (r1, r2), _p, _f = _trunk_lives({"line": [_REG] * 2}, {"line": [_REG]},
                                    path=_trunk_owed_file(time.time() - 8 * 86400))
    check(f"late close past its window: said once, not posted ({_t(r1)}, {r1[1]!r})",
          r1[0] == [] and r1[1].count("the outside-line close owed since") == 1
          and "the outside line card may still be in Home Assistant's notifications" in r1[1]
          and "close owed since" not in r2[1])


def test_an_outside_line_close_is_owed_only_for_a_card_that_may_be_up() -> None:
    """A 'down' refused on every post left no card, so its recovery owes no
    close: refused too, nothing is said about it after the restart. And a new
    'down' ends the close owed: its card replaces the old one, so no line gives
    that close up 7 days on."""
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG] * 2, "notify_ok": False},
                                    {"line": [_REG] * 2})
    check(f"line never shown: nothing is owed ({r1[2]}, {_t(r2)})",
          r1[2] == _CLEARED_LATCH and r2[0] == [])
    clk = {"t": 1_797_460_000.0}
    (r1,), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG] + [_REJ] * 60, "clk": clk,
                                  "step": 4 * 3600, "notify_ok": lambda k: k not in (2, 3, 4)})
    check(f"line down again: precondition — the recovery was refused until the new 'down', "
          f"which was taken ({_t(r1)})", _t(r1) == [_LINE_DOWN] + [_LINE_BACK] * 3 + [_LINE_DOWN])
    check(f"line down again: nothing is given up on ({r1[1]!r}, {r1[2]})",
          "close owed since" not in r1[1] and r1[2].get("announced") is True)


def test_a_retried_outside_line_card_is_noted_at_once() -> None:
    """A recovery its retry posts took the 'down' card's place, so a later
    'down' that is refused leaves none that may be up. And what a retry did is
    in the latch before the cycle goes on to its other posts."""
    (r1,), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REG] * 2 + [_REJ] * 3,
                                  "notify_ok": lambda k: k in (1, 3)})
    check(f"line retried: precondition — the recovery landed on its retry ({_t(r1)})",
          _t(r1)[:4] == [_LINE_DOWN, _LINE_BACK, _LINE_BACK, _LINE_DOWN])
    check(f"line retried: the refused 'down' may not be up ({r1[2]})",
          r1[2].get("alerted") is True and not r1[2].get("announced")
          and not r1[2].get("unconfirmed"))
    real = pm._card_status, pm._card_unanswered
    try:
        pm._card_status, pm._card_unanswered = (lambda _n: ""), (lambda _n: False)
        for kept, st, want in (
                ("down", {"alerted": True, "announced": False, "card_out": False, "owed": None},
                 {"alerted": True, "announced": True}),
                ("up", {"alerted": False, "announced": True, "card_out": True,
                        "owed": {"cleared": time.time(), "unconfirmed": False}},
                 {"alerted": False, "owed": None})):
            path = _trunk_file()
            pm._trunk_after_retry({**st, "kept": kept, "at": time.time(), "path": path,
                                   "boot": _BOOT_A, "saved": None})
            with open(path, encoding="utf-8") as fh:
                held = json.load(fh)
            check(f"line retried: '{kept}' posted, and saved then ({held})",
                  all(held.get(k) == v for k, v in want.items()))
    finally:
        pm._card_status, pm._card_unanswered = real


def test_an_outside_line_close_still_retried_is_not_given_up_on() -> None:
    """The retries count on a clock that does not step, the window here on one
    that can: while a retry is kept, no line says the close is given up on."""
    import contextlib
    import io
    for kept, gone in (("up", False), (None, True)):
        st = {"kept": kept, "owed_due": False, "card_out": True,
              "owed": {"cleared": time.time() - 8 * 86400, "unconfirmed": False}}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            pm._trunk_owed(st, True)
        check(f"line window, kept={kept}: given up on = {gone} ({err.getvalue()!r})",
              (st["owed"] is None) is gone and ("close owed since" in err.getvalue()) is gone)


def test_an_outside_line_close_owed_with_alerts_off_waits_for_them() -> None:
    """Alerts turned off while the 'down' card is up: the recovery is not sent
    and its close is owed. It is said once per start, not posted while they are
    off, posted at the first start with them on, and given up on when its
    window ends."""
    (r1, r2, r3, r4), _p, _f = _trunk_lives(
        {"line": _LINE_OUT}, {"line": [_REJ, _REG, _REG], "alerts": False},
        {"line": [_REG] * 2, "alerts": False}, {"line": [_REG]})
    check(f"line muted: precondition ({_t(r1)})", _t(r1) == [_LINE_DOWN])
    check(f"line muted: not sent, and owed ({_t(r2)}, {r2[2]})",
          r2[0] == [] and bool((r2[2] or {}).get("owed")))
    check(f"line muted: still off, said once and still owed ({_t(r3)}, {r3[1]!r})",
          r3[0] == [] and r3[1].count("link health alerts are off, so nothing is posted until "
                                      "they are on") == 1 and bool(r3[2].get("owed")))
    check(f"line muted: on again, posted ({_t(r4)}, {r4[2]})",
          _t(r4) == [_LINE_CLOSED] and r4[2] == _CLEARED_LATCH)
    # A minute on: the first life stamps the alert by the real clock, and one
    # dated after the second life's start would be ignored.
    clk = {"t": time.time() + 60}
    (_r1, r2), _p, _f = _trunk_lives(
        {"line": _LINE_OUT},
        {"line": [_REG] * 50, "alerts": False, "clk": clk, "step": 4 * 3600})
    check(f"line muted: given up on at the end of its window ({r2[1]!r}, {r2[2]})",
          r2[1].count("the outside-line close owed since") == 1 and r2[2] == _CLEARED_LATCH)
    # Raised while alerts are off: nobody was told, so nothing is closed, and it
    # is raised once they are on.
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT, "alerts": False}, {"line": [_REG]})
    check(f"line muted 'down': nothing to close ({r1[2]}, {_t(r2)})",
          r1[0] == [] and r1[2].get("announced") is False and r2[0] == [])
    (r1, r2), _p, _f = _trunk_lives({"line": _LINE_OUT, "alerts": False}, {"line": [_REJ] * 3})
    check(f"line muted 'down': raised once alerts are on ({_t(r2)})", _t(r2) == [_LINE_DOWN])


def test_the_outside_line_alert_does_not_outlive_a_host_reboot() -> None:
    """A host reboot emptied the drawer: a line still down is raised again, a
    line back posts nothing, and a close owed from before it is dropped. Each
    is logged once and written over."""
    for name, first, line, want in (
            ("still down", {"line": _LINE_OUT}, [_REJ] * 3, [_LINE_DOWN]),
            ("back", {"line": _LINE_OUT}, [_REG] * 2, []),
            ("close owed", {"line": _LINE_OUT + [_REG], "notify_ok": lambda k: k == 1},
             [_REG] * 2, [])):
        (_r1, r2, r3), _p, _f = _trunk_lives(first, {"line": line, "boot": _BOOT_B},
                                             {"line": [_REG] * 2, "boot": _BOOT_B})
        check(f"line reboot, {name}: {want} ({_t(r2)})", _t(r2) == want)
        check(f"line reboot, {name}: one line, naming the outside line ({r2[1]!r})",
              r2[1].count("ignoring a saved outside-line") == 1
              and "before a host reboot" in r2[1] and "fleet-outage" not in r2[1])
        check(f"line reboot, {name}: not logged again ({r3[1]!r})", "ignoring" not in r3[1])


def test_the_outside_line_latch_is_right_at_every_post() -> None:
    """The latch is written before each post as well as after it, so an add-on
    stopped as a card lands restarts knowing of it: a 'down' is closed, or
    raised again; an 'up' does not hold the next 'down' back; a refused card's
    retry is one of these posts too."""
    down, back = {"line": [_REJ] * 3}, {"line": [_REG]}
    for name, first in (
            ("the 'down'", {"line": _LINE_OUT, "notify_ok": _stop_at(1)}),
            ("its retry", {"line": _LINE_OUT + [_REJ], "notify_ok": _stop_at(2, ok=False)})):
        (r1, r2), _p, _f = _trunk_lives(first, back)
        check(f"line stopped at {name}: not confirmed as shown ({r1[2]})",
              (r1[2] or {}).get("alerted") is True and r1[2].get("announced") is False
              and r1[2].get("unconfirmed") == ["card"])
        check(f"line stopped at {name}: closed ({r2[0]})",
              _t(r2) == [_LINE_BACK] and r2[0][0][1].endswith(_LINE_UNSURE))
        (_r1, r2), _p, _f = _trunk_lives(first, down)
        check(f"line stopped at {name}: raised again ({_t(r2)})", _t(r2) == [_LINE_DOWN])
    first = {"line": _LINE_OUT + [_REG], "notify_ok": _stop_at(2)}
    (r1, r2), _p, _f = _trunk_lives(first, down)
    check(f"line stopped at the 'up': cleared, its close owed ({r1[2]})",
          (r1[2] or {}).get("alerted") is False and bool(r1[2].get("owed"))
          and r1[2]["owed"].get("boot") == _BOOT_A)
    check(f"line stopped at the 'up': the next 'down' is raised ({_t(r2)})",
          _t(r2) == [_LINE_CLOSED, _LINE_DOWN])
    # A recovery refused, and the add-on stopped at its retry: still owed.
    (r1, r2), _p, _f = _trunk_lives(
        {"line": _LINE_OUT + [_REG] * 2,
         "notify_ok": _stop_at(3, ok=lambda k: k == 1)}, back)
    check(f"line stopped at the retry of the 'up': still owed, and closed ({r1[2]}, {_t(r2)})",
          _t(r1) == [_LINE_DOWN, _LINE_BACK, _LINE_BACK] and bool(r1[2].get("owed"))
          and _t(r2) == [_LINE_CLOSED] and r2[2] == _CLEARED_LATCH)
    # The late close itself: stopped as it is posted, it is owed until one is
    # accepted; stopped once it has been, at the cycle's sample, it is not.
    owed = _trunk_owed_file(time.time() - 600)
    (r1, r2, r3), _p, _f = _trunk_lives({**back, "notify_ok": _stop_at(1)},
                                        {**back, "samples": [(_Killed, [])]}, back, path=owed)
    check(f"line stopped at the late close: still owed ({_t(r1)}, {r1[2]})",
          _t(r1) == [_LINE_CLOSED] and bool(r1[2].get("owed")))
    check(f"line stopped after it was accepted: saved, and not posted again "
          f"({_t(r2)}, {r2[2]}, {_t(r3)})",
          _t(r2) == [_LINE_CLOSED] and r2[2] == _CLEARED_LATCH and r3[0] == [])
    # Refused on every post: the latch does not go on saying it may be out.
    (r1,), _p, _f = _trunk_lives({"line": _LINE_OUT + [_REJ] * 2, "notify_ok": False})
    check(f"line refused again: the card is not listed ({len(r1[0])} posts, {r1[2]})",
          len(r1[0]) == 3 and "unconfirmed" not in r1[2])


def test_no_saved_outside_line_file_can_stop_the_loop_or_silence_the_line() -> None:
    """The file is in /data/state, which the asterisk user can write. Whatever
    it holds, the loop runs, a line that is down is raised, one that is up
    posts at most a close, and nothing logged carries a value from it. A latch
    ignored for its time, or a close that is malformed, has one line; a file
    that is no latch has none."""
    now = int(time.time())
    rec = '{"alerted": true, "down_at": %s, "announced": %s}'
    owed = '{"alerted": false, "owed": %s}'
    files = {"empty": "", "not JSON": "{", "a list": "[]", "null": "null", "too deep": _DEEP,
             "huge time": rec % (_HUGE, "true"), "infinite time": rec % ("1e400", "true"),
             "NaN time": rec % ("NaN", "true"), "later than now": rec % (now + 4000, "true"),
             "a week and a day old": rec % (now - 8 * 86400, "true"),
             "announced is text": rec % (now - 60, '"true"'),
             "alerted is text": '{"alerted": "true", "down_at": %d}' % now,
             "unconfirmed on a push, which this alert never uses":
                 '{"alerted": true, "down_at": %d, "unconfirmed": ["push"]}' % (now - 60),
             "unconfirmed is a dict":
                 '{"alerted": true, "down_at": %d, "unconfirmed": {"card": 1}}' % (now - 60),
             "owed is a list": owed % "[1]", "owed undated": owed % "{}",
             "owed huge": owed % ('{"cleared": %s}' % _HUGE),
             "owed infinite": owed % '{"cleared": 1e400}',
             "owed later than now": owed % ('{"cleared": %d}' % (now + 4000))}
    for why, text in files.items():
        (r1, r2), _p, _f = _trunk_lives({"line": [_REJ] * 3}, {"line": [_REG]},
                                        path=_trunk_file(text))
        check(f"line file, {why}: the line's 'down' is raised and closed ({_t(r1)}, {_t(r2)})",
              _t(r1) == [_LINE_DOWN] and _t(r2) == [_LINE_BACK])
        check(f"line file, {why}: no value in the log ({r1[1][:300]!r})",
              _HUGE not in r1[1] and "1e400" not in r1[1] and "fleet-outage" not in r1[1])
        dated = "time" in why or "later" in why or "week" in why or "owed" in why
        check(f"line file, {why}: one line if it is a latch ignored ({r1[1][:300]!r})",
              r1[1].count("ignoring a saved outside-line") == int(dated))
        (r1,), _p, _f = _trunk_lives({"line": [_REG] * 2}, path=_trunk_file(text))
        check(f"line file, {why}: a line that is up posts nothing ({_t(r1)})", r1[0] == [])


def test_the_outside_line_latch_is_written_on_each_change_and_only_then() -> None:
    """A steady line writes nothing. A 'down' and an 'up' write twice each,
    before the post and after it. A save that fails is tried again in the next
    cycle, and logged once."""
    import contextlib
    import io
    def run_counting(line, fail=()):
        mod, writes = _process(), []
        real = mod.save_outage_state

        def spy(*a, path=None, **kw):
            if path is None:
                return real(*a, path=path, **kw)
            writes.append(dict(kw))
            return False if len(writes) in fail else real(*a, path=path, **kw)
        mod.save_outage_state = spy
        path = _trunk_file()
        _drive_samples([(_S_UP, [])] * len(line), trunk=line, trunk_path=path, mod=mod,
                       retry=_nr_copy("notify_retry_rtpmon_writes"))
        return writes, path
    writes, path = run_counting([_REG] * 6 + [None, _REG])
    check(f"line writes: none for a steady line ({writes})",
          writes == [] and not os.path.exists(path))
    writes, _path = run_counting([_REG] + [_REJ] * 6 + [_REG] * 4)
    check(f"line writes: two for the 'down', two for the 'up' ({writes})",
          [(w["alerted"], w.get("announced"), w.get("unconfirmed"), bool(w.get("owed")))
           for w in writes]
          == [(True, False, ["card"], False), (True, True, [], False),
              (False, None, None, True), (False, None, None, False)])
    with contextlib.redirect_stderr(io.StringIO()) as err:
        writes, path = run_counting([_REG] + [_REJ] * 4, fail=(1, 2, 3))
    line = "could not save the outside-line alert's state; trying again each cycle"
    check(f"line writes: failed saves are logged once ({err.getvalue()!r})",
          err.getvalue().count(line) == 1)
    with open(path, encoding="utf-8") as fh:
        held = json.load(fh)
    check(f"line writes: a failed save is tried again, then no more ({len(writes)}, {held})",
          len(writes) == 4 and held.get("announced") is True)
    # The save before the post succeeds, and the one after it is the first to fail.
    with contextlib.redirect_stderr(io.StringIO()):
        writes, path = run_counting([_REG] + [_REJ] * 4, fail=(2, 3))
    with open(path, encoding="utf-8") as fh:
        held = json.load(fh)
    check(f"line writes: so is one that fails after the post ({len(writes)}, {held})",
          len(writes) == 4 and held.get("announced") is True)


def test_an_unwatched_outside_line_keeps_its_latch_and_still_closes_what_is_owed() -> None:
    """The trunk switched off, or set not to register, since the alert: there
    is no status to read, so the latch waits, however old it gets. A close
    owed is about the past, so it is posted all the same."""
    path = _trunk_file()
    _trunk_lives({"line": _LINE_OUT}, path=path)
    with open(path, encoding="utf-8") as fh:
        before = fh.read()
    notes = _drive_samples([(_S_UP, [])] * 3, mod=_process(), trunk_path=path)
    with open(path, encoding="utf-8") as fh:
        check(f"line unwatched: nothing posted, the latch as it was ({notes})",
              notes == [] and fh.read() == before)
    path = _trunk_file()
    _trunk_lives({"line": _LINE_OUT + [_REG], "notify_ok": lambda k: k == 1}, path=path)
    notes = _drive_samples([(_S_UP, [])] * 2, mod=_process(), trunk_path=path)
    check(f"line unwatched: the close owed is posted ({[t for t, _m in notes]})",
          [t for t, _m in notes] == [_LINE_CLOSED])


def test_an_outside_line_down_for_over_a_week_is_closed_after_the_restart_that_fixed_it() -> None:
    """A line down for 8 days (a changed password), its options corrected, which
    takes a restart, and registered in the new process: forgotten for its age,
    its alert left "outside line down" up for good. Raised on this host boot, it
    is closed, or raised again if the line is still down; it holds nothing back.
    On another boot, or one that cannot be told, it is ignored: the drawer may
    have been emptied since."""
    at = int(time.time()) - 8 * 86400
    shown = {"alerted": True, "down_at": at, "announced": True, "boot": _BOOT_A}
    unsure = {**shown, "announced": False, "unconfirmed": ["card"]}
    aged = lambda rec: _trunk_file(json.dumps(rec))  # noqa: E731
    for name, rec, note in (("shown", shown, False), ("not confirmed", unsure, True)):
        (r1, r2), _p, _f = _trunk_lives({"line": [_REG]}, {"line": [_REG]}, path=aged(rec))
        check(f"line down 8 days, {name}: closed, the note only if not shown ({r1[0]})",
              _t(r1) == [_LINE_BACK] and r1[0][0][1].endswith(_LINE_UNSURE) is note
              and r1[2] == _CLEARED_LATCH and r2[0] == [])
        check(f"line down 8 days, {name}: the start says so ({r1[1]!r})",
              ("restored the outside-line alert raised before the restart, "
               + ("not recorded as shown" if note else "more than 7 days ago") + ": with link "
               "health alerts on") in r1[1])
        (r1, r2), _p, _f = _trunk_lives({"line": [_REJ] * 4}, {"line": [_REG]}, path=aged(rec))
        check(f"line down 8 days, {name}, and still down: raised again, once, then closed "
              f"({_t(r1)}, {_t(r2)})", _t(r1) == [_LINE_DOWN] and _t(r2) == [_LINE_BACK])
        (r1, r2), _p, _f = _trunk_lives({"line": [_REG], "notify_ok": False},
                                        {"line": [_REG]}, path=aged(rec))
        check(f"line down 8 days, {name}, its recovery refused: owed, and closed ({r2[0]})",
              _t(r2) == [_LINE_CLOSED] and r2[0][0][1].endswith(_LINE_UNSURE) is note)
    for name, rec, boot in (("raised on another boot", {**shown, "boot": _BOOT_B}, _BOOT_A),
                            ("raised on a boot not recorded", {**shown, "boot": None}, _BOOT_A),
                            ("restarted on a boot not known", shown, None),
                            ("on boots not known, then and now", {**shown, "boot": None},
                             None)):
        (r1,), _p, _f = _trunk_lives({"line": [_REG], "boot": boot}, path=aged(rec))
        check(f"line down 8 days, {name}: ignored ({_t(r1)}, {r1[1]!r})",
              r1[0] == [] and r1[1].count("ignoring a saved outside-line alert") == 1)
    path = aged(shown)
    notes = _drive_samples([(_S_UP, [])] * 3, mod=_process(), trunk_path=path)
    with open(path, encoding="utf-8") as fh:
        check(f"line down 8 days, unwatched: waits ({notes})",
              notes == [] and json.load(fh) == shown)


def test_the_outside_line_card_says_a_re_register_was_sent_only_when_one_was() -> None:
    """The watchdog sends one for Rejected or Stopped, and (since v0.131.1) at the
    second check in a row that reads Unregistered. The card said so for a missing
    registration, and for a re-register the phone system did not accept."""
    import types
    real = {k: sys.modules.get(k) for k in ("ami", "ha_client")}
    said = {}
    try:
        for name, status, sends, accepts in (
                ("Rejected", "Rejected", 2, True), ("Stopped", "Stopped", 2, True),
                ("Rejected, not accepted", "Rejected", 2, False),
                ("Unregistered", "Unregistered", 1, True),
                ("Unregistered, not accepted", "Unregistered", 1, False),
                ("missing", None, 0, True)):
            cards, kicks = [], []
            ami, ha = types.ModuleType("ami"), types.ModuleType("ha_client")
            ami.get_registrations_or_none = lambda: (
                {} if status is None else {pm.TRUNK_REG_NAME: {"status": status}})  # noqa: B023
            ami.send_register = lambda _n: (kicks.append(1), accepts)[1]  # noqa: B023
            ha.set_state = lambda *a, **k: True
            ha.notify = lambda msg, **k: (cards.append(msg), True)[1]  # noqa: B023
            sys.modules["ami"], sys.modules["ha_client"] = ami, ha
            st = {"cycles": 0, "alerted": False}
            for _ in range(2):
                pm._trunk_check(st, settled=True, alerts_on=True)
            check(f"re-register, {name}: precondition — one card, {sends} sent ({len(kicks)})",
                  len(cards) == 1 and len(kicks) == sends)
            said[name] = "An automatic re-register has been sent" in cards[0]
            check(f"re-register, {name}: the advice is there ({cards[0]!r})",
                  "f this alert does not clear within a few minutes, check the WAN link"
                  in cards[0] and "it recovers. " + ("An" if said[name] else "If") in cards[0])
    finally:
        for k, v in real.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    check(f"re-register: said only when one was sent ({said})",
          said == {"Rejected": True, "Stopped": True, "Rejected, not accepted": False,
                   "Unregistered": True, "Unregistered, not accepted": False,
                   "missing": False})


# --------------------------------------------------------------------------- #
# What "Rejected" stands for (v0.131.0). AMI says it of a provider that refused
# the registration and of one that did not answer, with a retry scheduled or
# not. Asterisk's log line says which (webui/trunk_reason.py, tested on its own);
# these pin what the watchdog does with the answer.
# --------------------------------------------------------------------------- #
_TR_PATH = P_PATH.parents[1] / "webui" / "trunk_reason.py"
_LINE = ("[2026-12-20 16:08:06.528 -0700] WARNING[13223] res_pjsip_outbound_registration.c: "
         "{} 'sip:pop7.example.net:5060'{} 'sip:100077_house@example.org', {}")
_LINE_AT = 1766272086.0 + 365 * 86400      # 2026-12-20T16:08:06-07:00
_ON = " on registration attempt to"
_SILENT = _LINE.format("No response received from", _ON, "retrying in '60'")
_REFUSED = _LINE.format("403 Forbidden fatal response received from", _ON,
                        "retrying in '300' seconds")
_ERROR = _LINE.format("Temporal response '503' received from", _ON, "retrying in '60'")
# The provider's own Retry-After, which Asterisk obeys before its settings.
_LONG_WAIT = _LINE.format("Temporal response '503' received from", _ON, "retrying in '3600'")
_GAVE_UP = _LINE.format("Maximum retries reached when attempting outbound registration to",
                        " with client", "stopping registration attempt")
_REFUSED_STOP = _LINE.format("Fatal response '403' received from", _ON,
                             "stopping outbound registration")


_UNREADABLE = "(AMI does not answer)"
_WARMING_UP = "(warm-up) "      # before a status: read at a check not yet settled


def _watch_line(log: str | None, status: str | list | None = "Rejected", cycles: int = 1,
                accepts: bool = True, after: float = 10, broken: bool = False,
                calls: list | None = None, registers: bool = True) -> dict:
    """`cycles` settled checks by the real _trunk_check, `after` seconds past
    the log's line, with the real trunk_reason reading a log that holds `log`
    (None: no file). A list for `status` is what each check reads in turn, and
    `calls` what each finds of the provider's calls (see _calls_in; by default
    matched in each). `registers` is _trunk_check's.
    Returns the sensor's last state and attributes, the cards, in `order` each
    log read and re-register as they came, in `sent` the re-registers sent by
    each check, in `reloads` its reloads, in `matched` the inbound_matched it
    published ("-": nothing), and in `err` what it logged."""
    import io
    import types
    names = ("ami", "ha_client", "trunk_reason")
    real = {k: sys.modules.get(k) for k in names}
    out = {"state": None, "attrs": {}, "cards": [], "order": [], "sent": [],
           "reloads": [], "matched": [], "err": "", "published": 0}
    readings = status if isinstance(status, list) else [status] * (len(calls or ()) or cycles)
    calls = calls or ["matched"] * len(readings)
    now_read: list = [None, None]
    reloads: list = []
    reason = SourceFileLoader("trunk_reason_rtpmon", str(_TR_PATH)).load_module()
    folder = tempfile.mkdtemp(prefix="sb-rtpmon-line-")
    reason.LOG_PATH = os.path.join(folder, "asterisk.log")
    if log is not None:
        Path(reason.LOG_PATH).write_text(log + "\n", encoding="utf-8")
    read = reason.last_failure

    def _read(now=None, path=None):
        out["order"].append("read")
        if broken:
            raise RuntimeError("unreadable")
        return read(_LINE_AT + after, path)
    reason.last_failure = _read
    ami, ha = types.ModuleType("ami"), types.ModuleType("ha_client")
    ami.get_registrations_or_none = lambda: (
        None if now_read[0] == _UNREADABLE else {} if now_read[0] is None
        else {pm.TRUNK_REG_NAME: {"status": now_read[0], "next_reg": "0"}})
    ami.send_register = lambda _n: (out["order"].append("register"), accepts)[1]
    _calls_in(ami, lambda: now_read[1], reloads)
    ha.set_state = lambda _e, state, attrs: out.update(
        state=state, attrs=attrs, published=out["published"] + 1) or True
    ha.notify = lambda msg, **k: (out["cards"].append(msg), True)[1]
    st = {"cycles": 0, "alerted": False}
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        sys.modules.update(ami=ami, ha_client=ha, trunk_reason=reason)
        for reading, found in zip(readings, calls, strict=True):
            before, published = out["order"].count("register"), out["published"]
            reloaded = len(reloads)
            now_read[:] = reading and reading.removeprefix(_WARMING_UP), found
            out["returned"] = pm._trunk_check(st, now_read[0] == reading, True, registers)
            out["sent"].append(out["order"].count("register") - before)
            out["reloads"].append(len(reloads) - reloaded)
            out["matched"].append(out["attrs"].get("inbound_matched", "absent")
                                  if out["published"] > published else "-")
    finally:
        sys.stderr = real_err
        out["err"] = err.getvalue()
        for k, v in real.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        shutil.rmtree(folder, ignore_errors=True)
    return out


def test_the_outside_line_sensor_says_why_it_is_rejected() -> None:
    """The state stays AMI's word, which an automation may match; the words that
    say what it stands for are attributes beside it, and null when unknown."""
    import datetime as _d
    check("precondition: the log line's time", _LINE_AT == _d.datetime.fromisoformat(
        "2026-12-20T16:08:06-07:00").timestamp())
    for name, log, status, detail, retrying in (
            ("no answer", _SILENT, "Rejected", "no answer", True),
            ("refused", _REFUSED, "Rejected", "refused (403)", True),
            ("an error", _ERROR, "Rejected", "provider error (503)", True),
            ("given up", _GAVE_UP, "Rejected", "stopped trying", False),
            ("refused and given up", _REFUSED_STOP, "Rejected",
             "refused (403), stopped trying", False),
            ("the log does not say", "", "Rejected", None, None),
            ("no log", None, "Rejected", None, None),
            ("registered since", _SILENT, "Registered", None, None),
            ("unregistered", _SILENT, "Unregistered", None, None)):
        got = _watch_line(log, status)
        a = got["attrs"]
        check(f"sensor, {name}: the state is AMI's word", got["state"] == status == got["returned"])
        check(f"sensor, {name}: detail {a.get('detail')!r}, retrying {a.get('retrying')!r}",
              "detail" in a and "retrying" in a
              and a["detail"] == detail and a["retrying"] is retrying)
        check(f"sensor, {name}: no host and no account",
              not any(s in repr(got) for s in ("pop7", "example.org", "100077", "sip:")))
    got = _watch_line(_SILENT, broken=True)
    check("a reader that raises is a cause unknown, and the check goes on",
          got["state"] == "Rejected" and got["attrs"]["detail"] is None
          and got["order"] == ["read", "register"])


def test_no_re_register_is_sent_while_asterisk_is_retrying() -> None:
    """PJSIPRegister cancels the retry already scheduled, and a provider slow to
    answer its un-register can then leave no attempt scheduled at all. The
    re-register is for a line Asterisk has given up on, and for one it may have."""
    for name, log, after, sends in (("retrying after silence", _SILENT, 10, 0),
                                    ("retrying after a refusal", _REFUSED, 10, 0),
                                    ("retrying after an error", _ERROR, 10, 0),
                                    ("told to wait an hour", _LONG_WAIT, 10, 1),
                                    ("over five minutes to go",
                                     _LONG_WAIT.replace("3600", "360"), 59, 1),
                                    ("five minutes to go",
                                     _LONG_WAIT.replace("3600", "360"), 60, 0),
                                    ("an hour's wait, nearly over", _LONG_WAIT, 3500, 0),
                                    ("refused just now", _REFUSED, 0, 0),
                                    ("given up", _GAVE_UP, 10, 1),
                                    ("refused and given up", _REFUSED_STOP, 10, 1),
                                    ("the retry announced is long past", _SILENT, 3600, 1),
                                    ("the log does not say", "", 10, 1),
                                    ("no log", None, 10, 1)):
        got = _watch_line(log, after=after)
        check(f"re-register, {name}: {sends} sent ({got['order']})",
              got["order"].count("register") == sends)
        check(f"re-register, {name}: counted and said on the sensor",
              got["attrs"]["auto_reregister_attempts"] == sends
              and got["attrs"]["last_kick_sent"] is (True if sends else None))
        check(f"re-register, {name}: the log was read first", got["order"][0] == "read")
    config = (P_PATH.parents[3] / "bin" / "switchboard-config").read_text(encoding="utf-8")
    waits = [int(n) for n in re.findall(r'"(?:\w+_)?retry_interval = (\d+)"', config)]
    check(f"re-register: every wait the add-on sets is left to Asterisk ({waits})",
          len(waits) == 3 and max(waits) == pm.TRUNK_RETRY_MAX_S)
    for status in ("Registered", "Unregistered", None):
        check(f"re-register, {status!r}: none, whatever an old line says",
              _watch_line(_GAVE_UP, status)["order"] == [])   # Unregistered: once


def test_a_line_left_unregistered_is_registered_again() -> None:
    """A provider slow to answer a re-register's un-register leaves the line
    Unregistered with no attempt scheduled, and the watchdog never sent another:
    inbound calls were dead until a restart. One such reading can be the seconds
    before the first REGISTER of a start or a re-register, so it takes two in a
    row."""
    un, reg, rej = "Unregistered", "Registered", "Rejected"
    warm = _WARMING_UP + un
    for name, readings, want in (
            ("one reading", [un], [0]),
            ("two in a row", [un, un], [0, 1]),
            ("and back", [un, un, reg, reg], [0, 1, 0, 0]),
            # Slow every time: one a check, never more, and it is not given up on.
            ("for good", [un] * 9, [0] + [1] * 8),
            ("one, twice, with the line back between", [un, reg, un], [0, 0, 0]),
            ("one on each side of a retry", [un, rej, un, un], [0, 0, 0, 1]),
            ("one on each side of a missing registration", [un, None, un], [0, 0, 0]),
            ("a check that could not read it says nothing", [un, _UNREADABLE, un], [0, 0, 1]),
            ("a start", [warm, warm, warm, reg], [0, 0, 0, 0]),
            ("a start does not count", [warm, warm, un, un], [0, 0, 0, 1]),
            ("again, much later", [un, un, reg, un, reg, un, un], [0, 1, 0, 0, 0, 0, 1])):
        got = _watch_line(_SILENT, readings)
        check(f"unregistered, {name}: {want} sent ({got['sent']})", got["sent"] == want)
        check(f"unregistered, {name}: counted and said on the sensor",
              got["attrs"]["auto_reregister_attempts"] == sum(want)
              and got["attrs"]["last_kick_sent"] is (True if want[-1] else None))
    got = _watch_line(_SILENT, [un] * 3, accepts=False)
    check(f"unregistered, not accepted: tried again, not counted ({got['sent']})",
          got["sent"] == [0, 1, 1] and got["attrs"]["auto_reregister_attempts"] == 0
          and got["attrs"]["last_kick_sent"] is None)
    got = _watch_line(_GAVE_UP, [rej, un, un])
    check(f"given up, re-registered, left unregistered: sent again ({got['sent']})",
          got["sent"] == [1, 0, 1])


_NO_ADDRESS = ("Asterisk has no address for the outside line's provider, so it does not "
               "recognise the provider's calls — inbound calls will fail until it recovers. "
               "Asterisk is told to look the address up again at each check; if this alert does "
               "not clear within a few minutes, check the network's DNS, then restart the add-on.")
_BACK = "The outside line has recovered — inbound calling is back."


def test_a_line_whose_calls_match_nothing_is_repaired() -> None:
    """The host's network came up 40 s after the add-on: Asterisk could not look
    the provider up, dropped [trunk-identify], and refused every incoming call
    while the line read "Registered" everywhere, until the module was reloaded by
    hand. Two checks in a row, for the first may come before its start is over."""
    reg, warm, dead = "Registered", _WARMING_UP + "Registered", _UNREADABLE
    yes, no = True, False
    for name, readings, calls, reloads, matched, cards in (
            ("nothing wrong", [warm, reg, reg], ["matched"] * 3, [0, 0, 0], [yes] * 3, []),
            ("a start with no network", [warm, warm, reg], ["missing", "back", "matched"],
             [0, 1, 0], [no, yes, yes], []),
            ("missing once", [reg] * 3, ["missing", "matched", "missing"],
             [0, 0, 0], [no, yes, no], []),
            ("no network for the whole warm-up", [warm] * 4 + [reg],
             ["missing"] * 4 + ["back"], [0, 1, 1, 1, 1], [no] * 4 + [yes], []),
            ("for good", [reg] * 5, ["missing"] * 5, [0, 1, 1, 1, 1], [no] * 5, [_NO_ADDRESS]),
            ("found at the third check", [reg] * 4, ["missing", "missing", "back", "matched"],
             [0, 1, 1, 0], [no, no, yes, yes], [_NO_ADDRESS, _BACK]),
            ("a reload that does not answer in time", [reg] * 3, ["missing", "slow", "matched"],
             [0, 1, 0], [no, no, yes], [_NO_ADDRESS, _BACK]),
            ("never read", [reg] * 4, ["unread"] * 4, [0] * 4, [None] * 4, []),
            ("ami raises", [reg] * 4, ["broken"] * 4, [0] * 4, [None] * 4, []),
            ("missing, then not read", [reg] * 5, ["missing"] + ["unread"] * 4,
             [0] * 5, [no] + [None] * 4, []),
            ("not read between", [reg] * 3, ["missing", "unread", "missing"],
             [0, 0, 1], [no, None, no], [_NO_ADDRESS]),
            ("not read back", [reg] * 3, ["missing", "unread after", "matched"],
             [0, 1, 0], [no, None, yes], []),
            # An alert is closed by a check that found it matched, and by no other.
            ("alerted, then not read", [reg] * 5, ["missing"] * 2 + ["unread"] * 2 + ["matched"],
             [0, 1, 0, 0, 0], [no, no, None, None, yes], [_NO_ADDRESS, _BACK]),
            # Asterisk may have restarted: the two in a row begin again.
            ("AMI away between", [warm, dead, warm, warm], ["missing", "missing", "missing", "back"],
             [0, 0, 0, 1], [no, "-", no, yes], []),
            ("again, much later", [reg] * 6,
             ["missing", "back", "matched", "missing", "missing", "back"],
             [0, 1, 0, 0, 1, 1], [no, yes, yes, no, no, yes], [_NO_ADDRESS, _BACK])):
        got = _watch_line(None, readings, calls=calls)
        check(f"calls in, {name}: reloads {reloads} ({got['reloads']})", got["reloads"] == reloads)
        check(f"calls in, {name}: published {matched} ({got['matched']})",
              got["matched"] == matched)
        check(f"calls in, {name}: cards ({got['cards']})", got["cards"] == cards)
        check(f"calls in, {name}: the state is AMI's word, and no re-register",
              got["state"] == reg and sum(got["sent"]) == 0)
        icon = "mdi:phone-alert" if matched[-1] is False else "mdi:phone-voip"
        check(f"calls in, {name}: icon {icon}", got["attrs"]["icon"] == icon)


def test_the_repair_of_a_line_whose_calls_match_nothing_is_logged_once() -> None:
    lost, back = "refuses them", "recognises the outside line's calls again"
    got = _watch_line(None, "Registered", calls=["missing"] * 6 + ["back", "matched"])
    check(f"calls in: one line when lost, one when back ({got['err']!r})",
          got["err"].count(lost) == 1 and got["err"].count(back) == 1
          and len(got["err"].splitlines()) == 2)
    for calls in (["matched"] * 3, ["missing", "matched", "matched"], ["unread"] * 3):
        got = _watch_line(None, "Registered", calls=calls)
        check(f"calls in, {calls}: nothing logged ({got['err']!r})", got["err"] == "")


def test_a_line_down_for_both_reasons_is_back_when_both_are_gone() -> None:
    """One alert for the outside line: the card names the registration while that
    is down, and the recovery waits for the calls to be matched too."""
    reg, rej = "Registered", "Rejected"
    got = _watch_line(_SILENT, [rej, rej, reg, reg, reg],
                      calls=["missing", "missing", "missing", "back", "matched"])
    check(f"both: one 'down', for the registration, and one 'up' ({got['cards']})",
          len(got["cards"]) == 2 and got["cards"][1] == _BACK
          and got["cards"][0].startswith("The outside line is not registered: the provider"))
    check(f"both: reloaded whatever the registration says ({got['reloads']})",
          got["reloads"] == [0, 1, 1, 1, 0])
    got = _watch_line(_SILENT, [rej, rej, reg], calls=["missing", "missing", "back"])
    check(f"both: back in the check that repairs it ({got['cards']})",
          len(got["cards"]) == 2 and got["cards"][1] == _BACK)
    # A check that could not read the calls: only the last reading holds the line down,
    # and it takes nothing from what the registration says.
    for name, line, calls in (
            ("never read", [rej, rej, reg], ["unread"] * 3),
            ("missing once, since matched", [reg, reg, rej, rej, reg],
             ["missing", "matched", "matched", "matched", "unread"])):
        got = _watch_line(_SILENT, line, calls=calls)
        check(f"registered again, calls {name}: back ({got['cards']})",
              len(got["cards"]) == 2 and got["cards"][1] == _BACK)
    got = _watch_line(_SILENT, [rej, rej], calls=["missing", "unread"])
    check(f"not registered, calls missing and then not read: raised ({got['cards']})",
          len(got["cards"]) == 1)


def test_a_line_that_does_not_register_has_its_calls_checked_too() -> None:
    """`registns: false`: there is no registration to judge, no sensor and no
    re-register, and its calls are matched by the same section."""
    got = _watch_line(None, [None] * 4, calls=["missing", "missing", "back", "matched"],
                      registers=False)
    check(f"not registering: repaired, and one card each way ({got['reloads']}, {got['cards']})",
          got["reloads"] == [0, 1, 1, 0] and got["cards"] == [_NO_ADDRESS, _BACK])
    check("not registering: no sensor, no re-register, no status for the heartbeat",
          got["published"] == 0 and got["order"] == [] and got["returned"] is None)
    for calls in (["matched"] * 4, ["unread"] * 4):
        got = _watch_line(None, [None] * 4, calls=calls, registers=False)
        check(f"not registering, {calls[0]}: nothing said ({got['cards']})",
              got["cards"] == [] and got["reloads"] == [0] * 4)
    # Through the loop, by the options alone.
    for name, kw, want in (
            ("registering", {"trunk": [_REG] * 3, "calls": ["missing"] * 3}, [_LINE_DOWN]),
            ("not registering", {"trunk": [""] * 3, "calls": ["missing"] * 3,
                                 "line_opts": {"registns": False}}, [_LINE_DOWN]),
            ("not registering, matched", {"trunk": [""] * 3,
                                          "line_opts": {"registns": False}}, []),
            ("switched off", {"trunk": [""] * 3, "calls": ["missing"] * 3,
                              "line_opts": {"enabled": False}}, []),
            ("not registering, alerts off", {"trunk": [""] * 3, "calls": ["missing"] * 3,
                                             "line_opts": {"registns": False},
                                             "alerts": False}, []),
            # Cycle 0 is warm-up, so this is one settled check.
            ("not registering, one check", {"trunk": [""] * 2, "calls": ["missing"] * 2,
                                            "line_opts": {"registns": False}}, [])):
        notes = _drive_samples([(_S_UP, [])] * len(kw["trunk"]), **kw)
        check(f"run, {name}: {want} ({notes})", [t for t, _m in notes] == want)


def test_a_restored_alert_is_not_closed_by_a_check_that_read_nothing() -> None:
    """The latch does not say what the alert was for. The first check after a
    restart read the registration and not the calls, and posted "inbound calling
    is back" over a line that still refused them all."""
    for name, opts, line in (("registering", None, _REG),
                             ("not registering", {"registns": False}, "")):
        for how, first in (("shown", {}), ("not shown", {"notify_ok": None})):
            (r1, r2, r3), _p, _f = _trunk_lives(
                {"line": [line] * 3, "calls": ["missing"] * 3, "line_opts": opts, **first},
                {"line": [line] * 2, "calls": ["unread"] * 2, "line_opts": opts},
                {"line": [line] * 3, "calls": ["unread", "matched", "matched"],
                 "line_opts": opts})
            check(f"restored, {name}, {how}: nothing while the calls are not read ({r2[0]})",
                  _t(r1) == [_LINE_DOWN] and r2[0] == [] and r2[2].get("alerted") is True)
            check(f"restored, {name}, {how}: closed by the check that read them ({r3[0]})",
                  _t(r3) == [_LINE_BACK] and r3[0][0][1].startswith(_BACK)
                  and r3[2] == _CLEARED_LATCH)
    # Nor by one after Asterisk was away, whose address may be gone since.
    (r1,), _p, _f = _trunk_lives({"line": [_REG, _REJ, _REJ, None, _REG, _REG],
                                  "calls": ["matched"] * 4 + ["unread", "matched"]})
    check(f"Asterisk away: closed only once the calls were read ({_t(r1)})",
          _t(r1) == [_LINE_DOWN, _LINE_BACK])
    (r1,), _p, _f = _trunk_lives({"line": [_REG, _REJ, _REJ, None, _REG],
                                  "calls": ["matched"] * 4 + ["unread"]})
    check(f"Asterisk away: not by a check that read nothing ({_t(r1)})",
          _t(r1) == [_LINE_DOWN] and r1[2].get("alerted") is True)
    # With no alert there is nothing to hold: a registered line is well, and the
    # bad checks on either side of it are not two in a row.
    (r1,), _p, _f = _trunk_lives({"line": [_REG, _REJ, None, _REG, _REJ], "calls": ["unread"] * 5})
    check(f"Asterisk away, no alert: a registered line starts the count again ({r1[0]})",
          r1[0] == [])
    # With no alert restored there is nothing to hold: a registered line is well,
    # and the bad checks on either side of it are not two in a row.
    (r1,), _p, _f = _trunk_lives({"line": [_REG, _REJ, _REG, _REJ], "calls": ["unread"] * 4})
    check(f"restored, no alert: a registered line starts the count again ({r1[0]})",
          r1[0] == [])


def test_the_outside_line_card_says_what_happened() -> None:
    """The card said "The outside line's SIP registration is Rejected" for a
    provider that had not answered, and sent the reader after a refusal."""
    fails = " — inbound calls will fail until it recovers. "
    clear = " this alert does not clear within a few minutes, check "
    wan, login = "the WAN link", "the trunk's username and password"
    portal = " and the VoIP.ms portal."
    by_itself = "Asterisk keeps trying by itself; if"
    sent = "An automatic re-register has been sent; if"
    not_reg = "The outside line is not registered"
    for name, log, status, accepts, want in (
            ("no answer", _SILENT, "Rejected", True,
             f"{not_reg}: the provider has not answered{fails}{by_itself}{clear}{wan}{portal}"),
            ("refused", _REFUSED, "Rejected", True,
             f"{not_reg}: the provider refused the registration (SIP 403){fails}{by_itself}"
             f"{clear}{login}{portal}"),
            ("an error", _ERROR, "Rejected", True,
             f"{not_reg}: the provider answered with an error (SIP 503){fails}{by_itself}"
             f"{clear}{wan}{portal}"),
            ("told to wait an hour, re-register sent", _LONG_WAIT, "Rejected", True,
             f"{not_reg}: the provider answered with an error (SIP 503){fails}{sent}"
             f"{clear}{wan}{portal}"),
            ("told to wait an hour, none accepted", _LONG_WAIT, "Rejected", False,
             f"{not_reg}: the provider answered with an error (SIP 503){fails}If"
             f"{clear}{wan}{portal}"),
            ("given up, re-register sent", _GAVE_UP, "Rejected", True,
             f"{not_reg}, and Asterisk has stopped trying{fails}{sent}{clear}{wan}{portal}"),
            ("given up, re-register not accepted", _GAVE_UP, "Rejected", False,
             f"{not_reg}, and Asterisk has stopped trying{fails}If{clear}{wan}{portal}"),
            ("refused and given up", _REFUSED_STOP, "Rejected", True,
             f"{not_reg}: the provider refused the registration (SIP 403), and Asterisk has "
             f"stopped trying{fails}{sent}{clear}{login}{portal}"),
            ("the log does not say", "", "Rejected", True,
             f"The outside line's SIP registration is Rejected{fails}{sent}{clear}{wan}{portal}"),
            ("unregistered, re-register sent", _SILENT, "Unregistered", True,
             f"The outside line's SIP registration is Unregistered{fails}{sent}{clear}{wan}"
             f"{portal}"),
            ("unregistered, re-register not accepted", _SILENT, "Unregistered", False,
             f"The outside line's SIP registration is Unregistered{fails}If{clear}{wan}{portal}"),
            ("unregistered at this check only", _SILENT, ["Rejected", "Unregistered"], True,
             f"The outside line's SIP registration is Unregistered{fails}If{clear}{wan}{portal}"),
            ("no registration at all", _SILENT, None, True,
             f"The outside line's SIP registration is missing{fails}If{clear}{wan}{portal}")):
        got = _watch_line(log, status, cycles=2, accepts=accepts)
        check(f"card, {name}: {got['cards']}", got["cards"] == [want])


def test_the_outside_line_and_the_phones_keep_separate_latches() -> None:
    """Both alerts out at the restart, then both back: each is closed by its
    own card, and each file holds its own alert."""
    line_at, fleet_at = _trunk_file(), _outage_file()
    first = _drive_samples(_OUTAGE + [(_S_ALL_DOWN, [])], trunk=_LINE_OUT + [_REJ],
                           trunk_path=line_at, state_path=fleet_at, mod=_process(),
                           retry=_nr_copy("notify_retry_rtpmon_both1"))
    check(f"both: precondition ({[t for t, _m in first]})",
          sorted(t for t, _m in first) == sorted([_OUT_CARD, _LINE_DOWN]))
    second = _drive_samples(_BACK_AGAIN, trunk=[_REG] * 3, trunk_path=line_at,
                            state_path=fleet_at, mod=_process(),
                            retry=_nr_copy("notify_retry_rtpmon_both2"))
    check(f"both: each closed by its own card ({[t for t, _m in second]})",
          sorted(t for t, _m in second) == sorted([_BACK_CARD, _LINE_BACK]))
    check("both: two files by default, side by side in /data/state",
          'os.environ.get("SWITCHBOARD_TRUNK_ALERT",\n                                  '
          '"/data/state/trunk-alert.json")' in P_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
