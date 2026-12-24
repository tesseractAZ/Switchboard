"""Behavioral tests for the device-health monitor's pure logic.

    python3 switchboard/tests/test_devhealth.py

Pins classify_cordless (the ok/degraded/critical rules that decide whether the alarm
cordless is healthy), classify_gateway (deriving GXW health from which ports are down),
health_transition (the alert state machine), and judge_rtp_records / newest_call (newest
ledger-matched call MOS, recency-gated and corroborated against the ledger).
The poll loop itself, run(), is driven against a fake WP826 API and a real ledger
file (see _drive_cordless); the WP826's HTTPS socket is exercised only as far as the
certificate-pin check (mirrors how test_rtpmon.py leaves the AMI socket untested).
"""
import json
import os
import stat
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard" / "devhealth" / "poller.py"
dh = SourceFileLoader("devhealth_poller", str(_SRC)).load_module()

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


TH = {"battery_crit": 15, "battery_warn": 30, "wifi_min": 2, "mos_min": 3.4, "mos_window": 900}


def _last_call_mos(rtp, now=None, ledger_ts=None):
    """The (mos, age) view these long-standing assertions were written against,
    over the functions probe_cordless actually calls. `ledger_ts` numbers become
    untagged legs; None keeps the ungated behaviour."""
    ledger = None if ledger_ts is None else [{"ts": float(t), "tag": ""} for t in ledger_ts]
    best = dh.newest_call(dh.judge_rtp_records(rtp, ledger), now=now)
    return (None, None) if best is None else (best["mos"], best["age_s"])


def test_classify_cordless():
    # Healthy: registered/reachable, charging-ish, good wifi, good MOS.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": True, "wifi_signal": 4, "last_mos": 4.4}, TH)
    check("cordless: all-good -> ok", lvl == "ok" and why == [])

    # Fully offline (no TCP, no API) -> CRITICAL (the alarm endpoint is gone).
    lvl, why = dh.classify_cordless({"reachable": False, "api_ok": False}, TH)
    check("cordless: unreachable -> critical", lvl == "critical" and "offline" in why[0])

    # Battery low AND discharging under crit -> CRITICAL (imminent drop).
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 10, "charging": False,
         "wifi_connected": True, "wifi_signal": 4}, TH)
    check("cordless: battery 10% discharging -> critical", lvl == "critical" and any("battery" in r for r in why))

    # Battery low but CHARGING -> not a battery alarm (only wifi/other could degrade).
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 10, "charging": True,
         "wifi_connected": True, "wifi_signal": 4}, TH)
    check("cordless: battery 10% but charging -> ok", lvl == "ok")

    # Battery in warn band, discharging -> DEGRADED (not critical).
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 25, "charging": False,
         "wifi_connected": True, "wifi_signal": 4}, TH)
    check("cordless: battery 25% discharging -> degraded", lvl == "degraded" and any("low" in r for r in why))

    # Wi-Fi disconnected -> DEGRADED.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": False}, TH)
    check("cordless: wifi disconnected -> degraded", lvl == "degraded" and any("Wi-Fi disconnected" in r for r in why))

    # Weak Wi-Fi signal -> DEGRADED.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": True, "wifi_signal": 1}, TH)
    check("cordless: weak wifi -> degraded", lvl == "degraded" and any("weak" in r for r in why))

    # RECENT poor MOS (last call 30s ago) -> DEGRADED.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": True, "wifi_signal": 4, "last_mos": 2.9, "last_mos_age_s": 30,
         "last_mos_ledger_tx": "impaired"}, TH)
    check("cordless: recent poor MOS -> degraded", lvl == "degraded" and any("MOS" in r for r in why))

    # ...but ONLY when the ledger's own measurement of that leg agrees. Three
    # false 'degraded' episodes on 2026-09-14 rested on a handset 2.2 for legs
    # the ledger measured at 0 % loss on the stream the handset hears
    # (loss_tx_pct); on the 12:42:31Z leg that stream's score, mes_rx, was 88.0.
    # A missing judgement is no support either.
    for tx in ("clean", "unmeasured", None):
        snap = {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
                "wifi_connected": True, "wifi_signal": 4, "last_mos": 2.9, "last_mos_age_s": 30}
        if tx is not None:
            snap["last_mos_ledger_tx"] = tx
        lvl, why = dh.classify_cordless(snap, TH)
        check(f"cordless: recent poor MOS the ledger does not support ({tx}) -> ok",
              lvl == "ok" and why == [])

    # STALE poor MOS (last call 2h ago) must NOT flag — an old bad call can't pin it degraded.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": True, "wifi_signal": 4, "last_mos": 2.9, "last_mos_age_s": 7200,
         "last_mos_ledger_tx": "impaired"}, TH)
    check("cordless: stale poor MOS -> ok (not latched)", lvl == "ok")

    # Poor MOS with unknown age -> conservatively NOT flagged.
    lvl, why = dh.classify_cordless(
        {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
         "wifi_connected": True, "wifi_signal": 4, "last_mos": 2.9,
         "last_mos_ledger_tx": "impaired"}, TH)
    check("cordless: poor MOS unknown age -> ok", lvl == "ok")

    # Answers TCP but API auth fails -> DEGRADED (can't read deep health), NOT critical.
    lvl, why = dh.classify_cordless({"reachable": True, "api_ok": False}, TH)
    check("cordless: reachable but API unreadable -> degraded", lvl == "degraded" and any("password" in r for r in why))


def test_classify_gateway():
    gw = ["11", "12", "13", "14", "15", "16", "17", "18"]
    check("gateway: none down -> ok", dh.classify_gateway([], gw)[0] == "ok")
    check("gateway: a non-gateway ext down (20) -> ok", dh.classify_gateway(["20"], gw)[0] == "ok")
    lvl, why = dh.classify_gateway(["13"], gw)
    check("gateway: one port down -> degraded", lvl == "degraded" and "1 of 8" in why[0])
    lvl, why = dh.classify_gateway(gw, gw)
    check("gateway: all ports down -> critical", lvl == "critical" and "GXW" in why[0])
    check("gateway: no gateway configured -> ok", dh.classify_gateway(["11"], [])[0] == "ok")


def test_health_transition():
    # Needs MIN_CYCLES consecutive unhealthy cycles before firing (rejects a blip).
    st = {}
    check("transition: 1st degraded cycle -> silent", dh.health_transition("degraded", st) == "")
    check("transition: 2nd degraded cycle -> fire 'degraded'", dh.health_transition("degraded", st) == "degraded")
    check("transition: 3rd degraded (already alerted) -> silent", dh.health_transition("degraded", st) == "")
    # Escalation degraded -> critical re-alerts (after its own cycles).
    dh.health_transition("critical", st)
    check("transition: critical escalation fires once", dh.health_transition("critical", st) == "critical")
    # Recovery fires once.
    check("transition: back to ok -> 'recovered'", dh.health_transition("ok", st) == "recovered")
    check("transition: staying ok -> silent", dh.health_transition("ok", st) == "")

    # A single degraded blip that clears next cycle never fires.
    st2 = {}
    dh.health_transition("degraded", st2)      # cycle 1
    check("transition: blip then ok -> never fired", dh.health_transition("ok", st2) == "" and not st2.get("alerted"))

    # A critical that persists 2 cycles fires 'critical' directly (no degraded first).
    st3 = {}
    dh.health_transition("critical", st3)
    check("transition: critical x2 -> fire critical", dh.health_transition("critical", st3) == "critical")


def test_last_call_mos():
    # Newest by stopTimeSecond wins (NOT the min) — record1 is the most recent call.
    rtp = {"record0": {"moscq": "4.4", "stopTimeSecond": "1000"},
           "record1": {"moscq": "3.1", "stopTimeSecond": "2000"},
           "record2": {"moscq": "bad", "stopTimeSecond": "3000"}}
    mos, age = _last_call_mos(rtp, now=2050)
    check("mos: picks the NEWEST call's moscq (not min)", mos == 3.1 and age == 50)
    check("mos: empty -> (None, None)", _last_call_mos({}) == (None, None))
    # An older good call doesn't get shadowed by an even-older bad one.
    mos2, _ = _last_call_mos({"a": {"moscq": "2.0", "stopTimeSecond": "10"},
                                "b": {"moscq": "4.5", "stopTimeSecond": "99"}}, now=100)
    check("mos: newest-good over older-bad", mos2 == 4.5)


def test_resolve_cordless_ip():
    # DHCP auto-follow: the probe IP comes from the cordless's live SIP registration
    # (rtpmon publishes contact_ip on sensor.switchboard_link_<ext>), with the static
    # cordless_ip as the fallback for every unavailable case.
    check("resolve: no cordless_ext -> static fallback (opt-out)",
          dh.resolve_cordless_ip("", "192.168.1.71") == "192.168.1.71")

    class _FakeHA:
        _state = None
        last = None
        @staticmethod
        def get_state(eid):
            _FakeHA.last = eid
            return _FakeHA._state
    sys.modules["ha_client"] = _FakeHA
    try:
        _FakeHA._state = {"state": "9.98", "attributes": {"contact_ip": "192.168.1.84", "registered": True}}
        check("resolve: follows the cordless's live registration IP",
              dh.resolve_cordless_ip("19", "192.168.1.71") == "192.168.1.84")
        check("resolve: reads the cordless's own link sensor",
              _FakeHA.last == "sensor.switchboard_link_19")
        _FakeHA._state = {"state": "offline", "attributes": {"registered": False}}
        check("resolve: cordless de-registered (no contact_ip) -> fallback",
              dh.resolve_cordless_ip("19", "192.168.1.71") == "192.168.1.71")
        _FakeHA._state = None  # rtpmon off / HA down / sensor not yet created
        check("resolve: sensor missing -> fallback",
              dh.resolve_cordless_ip("19", "192.168.1.71") == "192.168.1.71")
    finally:
        sys.modules.pop("ha_client", None)


def test_rollup_staleness_gate() -> None:
    """A pushed HA sensor never expires — if rtpmon dies while HA stays up, the
    link-health rollup freezes at its last reading and every consumer keeps
    treating it as current. Gateway health is DERIVED from that rollup, so a
    snapshot frozen mid-restart is republished as a live 'degraded' gateway
    (exactly what produced two false 4-minute alarms on 2026-08-11)."""
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)

    def stamped(age_s, interval=300):
        return {"measured_at": (now - _dt.timedelta(seconds=age_s)).isoformat(timespec="seconds"),
                "poll_interval_s": interval}

    check("stale: a just-published rollup is fresh", dh.rollup_is_stale(stamped(0)) is False)
    check("stale: 2 intervals old is still fresh (one missed poll is normal)",
          dh.rollup_is_stale(stamped(600)) is False)
    check("stale: beyond 2.5 intervals is stale", dh.rollup_is_stale(stamped(800)) is True)
    check("stale: hours old is stale", dh.rollup_is_stale(stamped(20000)) is True)
    # Judged against the rollup's OWN advertised interval, so changing
    # link_health_interval can't silently disable the gate.
    check("stale: honours a faster advertised interval",
          dh.rollup_is_stale(stamped(400, interval=60)) is True)
    check("stale: honours a slower advertised interval",
          dh.rollup_is_stale(stamped(400, interval=3600)) is False)
    # Backward/forward compatibility: never refuse to work with a rollup that
    # simply has no stamp (an older rtpmon), and never crash on a bad one.
    check("stale: unstamped rollup treated as fresh (old rtpmon)",
          dh.rollup_is_stale({}) is False)
    check("stale: unparseable stamp treated as fresh, not a crash",
          dh.rollup_is_stale({"measured_at": "not-a-date"}) is False)
    check("stale: bad poll_interval falls back to the default",
          dh.rollup_is_stale(stamped(800, interval="nonsense")) is True)


def test_a_rollup_measured_before_this_process_started_is_stale() -> None:
    """★ 2026-10-14: the sensor outlives an add-on restart. After the v0.110.1
    restart rtpmon's first cycle found AMI down and published nothing, so
    devhealth's first cycle read the previous instance's rollup, measured two
    minutes earlier and well inside the 750 s age limit, and published gateway
    health 'ok, 8 of 8' while all eight ports were down."""
    import datetime as _dt
    start = 1_760_000_000.4                 # part-way through a second, as a real start is

    def at(ts):
        return {"measured_at": _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
                .isoformat(timespec="seconds"), "poll_interval_s": 300}

    now = start + 2
    old = at(start - 125)
    check("restart: the previous instance's rollup passes the age test alone "
          "(the defect's precondition)", dh.rollup_is_stale(old, now=now) is False)
    check("restart: ...and is stale once it is known to predate this process",
          dh.rollup_is_stale(old, now=now, not_before=start) is True)
    check("restart: a rollup measured after the start is fresh",
          dh.rollup_is_stale(at(start + 1), now=now, not_before=start) is False)
    # rtpmon truncates measured_at to the second, so a measurement 0.3 s AFTER
    # the start carries the start's own second and reads 0.4 s before it.
    same = at(start + 0.3)
    check("restart: a same-second stamp really reads earlier than the start",
          _dt.datetime.fromisoformat(same["measured_at"]).timestamp() < start)
    check("restart: ...and gets the benefit of the doubt",
          dh.rollup_is_stale(same, now=now, not_before=start) is False)
    check("restart: a stamp whose whole second ended before the start is earlier",
          dh.rollup_is_stale(at(start - 1), now=now, not_before=start) is True)
    check("restart: an unstamped rollup is still treated as fresh (older rtpmon)",
          dh.rollup_is_stale({}, now=now, not_before=start) is False)
    check("restart: the age test still applies to a rollup from after the start",
          dh.rollup_is_stale(at(start + 10), now=start + 810, not_before=start) is True)


_GW = ["11", "12", "13", "14", "15", "16", "17", "18"]
# The host kernel's boot id as a run() reads it (BOOT_ID_PATH): one boot, and
# the next one after a host reboot. Synthetic values.
_BOOT_A = "11111111-1111-4111-8111-111111111111"
_BOOT_B = "22222222-2222-4222-8222-222222222222"


def _iso(ts):
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).isoformat(timespec="seconds")


class _Clock:
    """The loop's wall and monotonic clocks, moved only by its own sleep, so the
    start, each read and each rollup are different moments as they are live.
    `steps` lists (seconds after the start, jump): from that moment the wall
    clock reads `jump` seconds off, as after an NTP correction, and the
    monotonic clock does not. The start is part-way through a second, as a real
    one is."""

    def __init__(self, steps=(), wall=1_760_000_000.4, mono=50_000.0):
        self.start_wall, self.start_mono = wall, mono
        self.mono, self.steps = mono, list(steps)

    def wall_at(self, mono):
        since = mono - self.start_mono
        return self.start_wall + since + sum(j for at, j in self.steps if since >= at)

    def time(self):
        return self.wall_at(self.mono)

    def monotonic(self):
        return self.mono


def _drive_gateway(rollup_at, cycles, interval=30, clock=None):
    """Run the REAL poll loop with the cordless disabled, so only the gateway
    half runs: the rollup read, the staleness gate, classify, publish and the
    alert state machine. `rollup_at(cycle, clock)` gives the link-health
    attributes the fake HA holds on that cycle. The loop's time and datetime are
    a _Clock that each sleep advances by `interval`: rollup_is_stale() reads
    'now' from datetime, run() reads its start from time, and both must move
    together. Returns (gateway publishes, notifications)."""
    sets, notes = _drive_loop(rollup_at, cycles, interval=interval, clock=clock)
    gw = [(st, a) for e, st, a in sets if e == "sensor.switchboard_gateway_health"]
    return gw, notes


class _Killed(BaseException):
    """The add-on stopped here (v0.130.9): raised from a fake Home Assistant's
    answer. Not an Exception, so no handler in the poller sees it: nothing
    after it in that process runs, as in a real stop."""


def _drive_loop(rollup_at, cycles, interval=30, clock=None, env=None, probe=None,
                contact_at=None, timeline=None, mod=None, state_path=None, notify_ok=True,
                retry=None, boot=_BOOT_A, gateway_ports=_GW):
    """_drive_gateway's loop, returning every publish as (entity, state, attrs)
    plus the notifications. `env` is applied after the cordless is disabled
    (so CORDLESS_EXT can be set with no IP to probe), and `probe`, when given,
    replaces probe_cordless. `rollup_at` may return None for no rollup at all.
    `gateway_ports` is the GATEWAY_PORTS the run is given, by default the
    eight ports these tests' rollups use (_GW, as test_rtpmon's _WIRED8);
    None gives none, so run() falls back to its own default.
    `contact_at(cycle, clock)`, when given, is the contact_ip rtpmon publishes
    on the cordless's own link sensor (None: the attribute is absent, as for
    an unregistered handset). `timeline`, a list, also receives each
    notification as (cycle, title, message), the cycle counted from 0.

    `mod` is the poller to run (default `dh`; a restart runs a fresh copy,
    _process). `state_path` is its alert-latch file: by default each call gets
    a fresh one, so one test's alerts never reach the next test's run().
    `notify_ok(cycle, title)`, or a bool, is what Home Assistant answers each
    post (every post is recorded either way); None is a post sent and not
    answered, as ha_client gives it since v0.130.5. `retry`, a notify_retry module,
    is what the poller imports by that name for this run (False: no such
    module, so nothing is kept); without it the import resolves as it
    otherwise would. `boot` is the host's boot id the run reads (the content
    of its boot id file; None: no such file). The default is one boot for
    every run, so a restart is an add-on restart unless a run says
    otherwise. A `notify_ok` that raises _Killed stops the process there, its
    post recorded."""
    import datetime as _dt
    import tempfile
    import types
    dh = mod or globals()["dh"]
    clk = clock or _Clock()
    sets, notes = [], []
    n = {"c": 0}
    ha = types.ModuleType("ha_client")
    ha.set_state = lambda eid, state, attrs=None: sets.append((eid, state, dict(attrs or {}))) or True

    def _notify(msg, title=None, notification_id=None):
        notes.append((title or "", msg))
        if timeline is not None:
            timeline.append((n["c"], title or "", msg))
        ans = notify_ok(n["c"], title or "") if callable(notify_ok) else notify_ok
        return None if ans is None else bool(ans)      # None: sent, not answered
    ha.notify = _notify

    def _get(eid):
        if eid != "sensor.switchboard_link_health":
            if contact_at is None or not eid.startswith("sensor.switchboard_link_"):
                return None
            ip = contact_at(n["c"], clk)
            return {"state": "9.1", "attributes": {"contact_ip": ip} if ip else {}}
        attrs = rollup_at(n["c"], clk)
        return None if attrs is None else {"state": "2.5", "attributes": attrs}
    ha.get_state = _get

    class _Stop(Exception):
        pass

    def _sleep(s):
        n["c"] += 1
        if n["c"] >= cycles:
            raise _Stop()
        clk.mono += s

    class _Now(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return _dt.datetime.fromtimestamp(clk.time(), tz)

    real_time, real_datetime = dh.time, dh.datetime
    fake_time = types.ModuleType("time")
    fake_time.__dict__.update({k: v for k, v in vars(real_time).items() if not k.startswith("__")})
    fake_time.time, fake_time.monotonic, fake_time.sleep = clk.time, clk.monotonic, _sleep
    fake_datetime = types.SimpleNamespace(datetime=_Now, timezone=_dt.timezone)
    real_ha = sys.modules.get("ha_client")
    real_retry = sys.modules.get("notify_retry", "absent")
    real_env = dict(os.environ)
    real_probe = dh.probe_cordless
    real_boot_path = getattr(dh, "BOOT_ID_PATH", None)
    boot_path = os.path.join(tempfile.mkdtemp(prefix="sb-devhealth-boot-"), "boot_id")
    if boot is not None:
        with open(boot_path, "w", encoding="ascii") as fh:
            fh.write(boot + "\n")                  # as the kernel gives it
    try:
        dh.BOOT_ID_PATH = boot_path
        for k in ("CORDLESS_EXT", "GATEWAY_PORTS", "DEVICE_HEALTH_ALERTS"):
            os.environ.pop(k, None)
        os.environ.update({"CORDLESS_IP": "", "CORDLESS_PASSWORD": "",
                           "DEVICE_HEALTH_INTERVAL": str(interval),
                           "SWITCHBOARD_DEVHEALTH_ALERTS": state_path or os.path.join(
                               tempfile.mkdtemp(prefix="sb-devhealth-"), "devhealth-alerts.json")})
        if gateway_ports is not None:
            os.environ["GATEWAY_PORTS"] = ",".join(gateway_ports)
        os.environ.update(env or {})
        if probe is not None:
            dh.probe_cordless = probe
        sys.modules["ha_client"] = ha
        if retry is not None:
            sys.modules["notify_retry"] = retry or None
        dh.time, dh.datetime = fake_time, fake_datetime
        try:
            dh.run()
        except (_Stop, _Killed):
            pass
    finally:
        dh.time, dh.datetime = real_time, real_datetime
        dh.probe_cordless = real_probe
        if real_boot_path is None:
            del dh.BOOT_ID_PATH
        else:
            dh.BOOT_ID_PATH = real_boot_path
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha
        if retry is not None:
            if real_retry == "absent":
                sys.modules.pop("notify_retry", None)
            else:
                sys.modules["notify_retry"] = real_retry
        os.environ.clear()
        os.environ.update(real_env)
    return sets, notes


def test_the_gateway_sensor_says_when_its_sample_was_taken() -> None:
    """2026-12-21: the sensor read critical until 01:06:24 with a `measured_at` of
    that minute, though the last port was back at 01:01:22: the reading was
    rtpmon's sample of 01:01, published again each cycle. `measured_at` stays the
    publish (its age is how a dead add-on shows); `sampled_at` is the sample's own
    stamp, and null when no sample stands behind the state."""
    taken = {}

    def rollup(cycle, clk):
        if cycle == 0:                  # none since this process started
            return None
        if cycle in (1, 5):
            taken["at"] = _iso(clk.time() - 5)
        return {"poll_interval_s": 300, "offline_exts": [], "measured_at": taken["at"],
                "unreachable_exts": list(_GW) if cycle < 5 else []}
    gw, _notes = _drive_gateway(rollup, cycles=6, interval=60)
    check(f"sampled_at: precondition ({[s for s, _a in gw]})",
          len(gw) == 6 and gw[0][0] == "unknown" and gw[5][0] == "ok"
          and all(s not in ("ok", "unknown") for s, _a in gw[1:5]))
    first = gw[1][1]["sampled_at"]
    check("sampled_at: the sample's stamp, the same on every publish of it",
          first and [a["sampled_at"] for _s, a in gw[1:5]] == [first] * 4)
    check("sampled_at: while measured_at moves with each publish",
          len({a["measured_at"] for _s, a in gw}) == 6
          and all(a["measured_at"] > a["sampled_at"] for _s, a in gw[1:]))
    check("sampled_at: a new sample brings its own", gw[5][1]["sampled_at"] == taken["at"] > first)
    check("sampled_at: null on unknown, and the key is there",
          "sampled_at" in gw[0][1] and gw[0][1]["sampled_at"] is None)
    check("sampled_at: a stamp that cannot be read is not passed on",
          [a["sampled_at"] for _s, a in _drive_gateway(
              lambda c, clk: {"poll_interval_s": 300, "unreachable_exts": [],
                              "offline_exts": [], "measured_at": "yesterday"}, cycles=1)[0]]
          == [None])


def test_after_a_restart_the_previous_instances_rollup_reads_unknown_not_ok() -> None:
    """The 2026-10-14 restart through the real loop. Cycle 1 finds only the old
    instance's last rollup (all eight up, measured 125 s before this process
    started): that must read 'unknown', never 'ok, 8 of 8'. Cycle 2 has the new
    rtpmon's first rollup (all eight still re-registering) and cycle 3 its next
    (all back), each measured after the start and a few seconds before the read,
    and both are used as normal."""
    def rollup(cycle, clk):
        if cycle == 0:
            return {"measured_at": _iso(clk.start_wall - 125), "poll_interval_s": 300,
                    "unreachable_exts": [], "offline_exts": []}
        return {"measured_at": _iso(clk.time() - 5), "poll_interval_s": 300,
                "unreachable_exts": list(_GW) if cycle == 1 else [], "offline_exts": []}

    gw, notes = _drive_gateway(rollup, cycles=3)
    states = [st for st, _a in gw]
    check("restart: one gateway publish per cycle", len(states) == 3)
    check("restart: the previous instance's rollup reads unknown, not ok",
          states[0] == "unknown")
    check("restart: ...and claims no ports up", "ports_up" not in gw[0][1])
    check("restart: the new instance's all-down rollup is used, inside the startup grace",
          states[1] == "degraded" and "re-registers" in " ".join(gw[1][1].get("reasons") or []))
    check("restart: the next fresh rollup reads ok with every port up",
          states[2] == "ok" and gw[2][1].get("ports_up") == 8)
    check("restart: no notification from any of it", notes == [])


def test_a_fresh_rollup_still_drives_gateway_health_from_the_first_cycle() -> None:
    """The normal path the restart gate must not block: rollups rtpmon publishes
    after this process started are judged from the first cycle, the first one
    stamped just before the start in the start's own second (measured_at is
    truncated to the second), and a real partial outage still alerts on two
    distinct samples. Since v0.119.1 no reading inside the startup grace counts
    toward the alert, so the reads are 200 s apart and the alert comes from
    the two read past it (400 and 600 s); at 30 s apart all three were inside
    it."""
    def rollup(cycle, clk):
        at = clk.start_wall - 0.3 if cycle == 0 else clk.time() - 20
        return {"measured_at": _iso(at), "poll_interval_s": 300,
                "unreachable_exts": [] if cycle == 0 else ["13", "14"], "offline_exts": []}

    gw, notes = _drive_gateway(rollup, cycles=4, interval=200)
    states = [st for st, _a in gw]
    check("fresh: the first cycle reads ok, not unknown",
          states[0] == "ok" and gw[0][1].get("ports_up") == 8)
    check("fresh: a partial outage reads degraded", states[1:] == ["degraded"] * 3)
    check("fresh: ...and alerts once, on its second sample read after the startup grace",
          len(notes) == 1 and "degraded" in notes[0][0])


def test_steady_rollups_are_read_on_every_cycle_whatever_the_wall_clock_does() -> None:
    """The normal path at the production cadence: rtpmon publishes every 300 s
    and devhealth reads every 120 s, so the rollup it reads was measured after
    this process started and is anything up to 240 s old. No cycle may read
    'unknown'.

    The clocks have to move for this to mean anything. With both frozen at the
    start, `not_before=time.time()` (the moment of each read taken for the
    start) and a sign-flipped re-expression passed every test, and either holds
    the sensor at 'unknown' for good at this cadence. The wall clock also steps
    back an hour between the second and third cycles: a start captured once on
    the wall clock would then sit an hour after every new rollup and refuse
    them all, which is why run() re-expresses it from the monotonic clock on
    every cycle."""
    def rollup(cycle, clk):
        # rtpmon's newest publish by now, on ITS schedule: the first just before
        # this process started, inside the same second, then one every 300 s,
        # each stamped with the wall clock of its own moment.
        k = int((clk.mono - clk.start_mono + 0.3) // 300)
        published = clk.start_mono - 0.3 + 300 * k
        served.append(_iso(clk.wall_at(published)))
        return {"measured_at": served[-1], "poll_interval_s": 300,
                "unreachable_exts": [], "offline_exts": []}

    served = []
    clk = _Clock(steps=[(150, -3600)])
    gw, notes = _drive_gateway(rollup, cycles=12, interval=120, clock=clk)
    states = [st for st, _a in gw]
    check("steady: one gateway publish per cycle", len(states) == 12)
    check("steady: the run reads five rtpmon publishes and spans the wall-clock step",
          len(set(served)) == 5 and clk.time() < clk.start_wall)
    check("steady: every cycle reads ok with all eight ports up, none unknown",
          states == ["ok"] * 12 and all(a.get("ports_up") == 8 for _st, a in gw))
    check("steady: no notification", notes == [])


def test_blind_gateway_publishes_unknown_not_silence() -> None:
    """When the rollup is stale/absent the sensor must SAY unknown.

    v0.51.0 added the staleness check but then simply skipped the publish — and
    for a PUSHED Home Assistant sensor, not publishing means the last value
    stands. A monitor that has gone blind kept showing green, which is the exact
    fail-open shape the staleness check was written to close."""
    sets = []

    class _HA:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append((eid, state, attrs or {})); return True

    import sys as _sys
    _sys.modules["ha_client"] = _HA
    try:
        dh._publish_gateway_unknown("rollup stale", ["11", "12", "13"])
        check("blind: publishes exactly one state", len(sets) == 1)
        eid, state, attrs = sets[0]
        check("blind: to the gateway sensor", eid == "sensor.switchboard_gateway_health")
        check("blind: state is the literal 'unknown'", state == "unknown")
        check("blind: health attribute agrees", attrs.get("health") == "unknown")
        check("blind: carries the reason", "stale" in " ".join(attrs.get("reasons") or []))
        check("blind: does NOT claim ports are up", "ports_up" not in attrs)
        check("blind: keeps the port total for context", attrs.get("ports_total") == 3)
    finally:
        _sys.modules.pop("ha_client", None)


def test_blind_reset_keeps_the_alert_latch_so_recovery_still_fires() -> None:
    # Going blind must not silently clear an outstanding alert: if we paged
    # 'degraded' and then lost sight of the fleet, the eventual return to ok
    # still owes the user a 'recovered'.
    st = {"cycles": 0, "level": None, "alerted": None}
    for _ in range(2):
        dh.health_transition("degraded", st)
    check("latch: degraded alerted", st.get("alerted") == "degraded")
    st["level"] = None; st["cycles"] = 0          # what the blind branch does
    check("latch: survives the blind reset", st.get("alerted") == "degraded")
    check("latch: recovery still fires after blindness",
          dh.health_transition("ok", st) == "recovered")


# ── WP826 certificate pinning (v0.46.0) ──────────────────────────────────────

def test_normalize_pin_accepts_pasted_shapes() -> None:
    want = "ab" * 32
    for shape in (want, want.upper(), "sha256:" + want,
                  ":".join(want[i:i + 2] for i in range(0, 64, 2)),
                  " ".join(want[i:i + 2] for i in range(0, 64, 2)),
                  f"  {want}  "):
        assert dh.normalize_pin(shape) == want, shape
    assert dh.normalize_pin("") == ""
    assert dh.normalize_pin(None) == ""


def test_cert_fingerprint_is_sha256_of_der() -> None:
    import hashlib
    der = b"\x30\x82 not a real cert, but bytes are bytes"
    assert dh.cert_fingerprint(der) == hashlib.sha256(der).hexdigest()


def test_pin_matches() -> None:
    der = b"the-handset-certificate"
    good = dh.cert_fingerprint(der)
    assert dh.pin_matches(good, der)
    assert dh.pin_matches(good.upper(), der)                  # case-insensitive
    assert dh.pin_matches("sha256:" + good, der)              # prefixed
    assert dh.pin_matches(":".join(good[i:i+2] for i in range(0, 64, 2)), der)
    # A DIFFERENT certificate must not satisfy the pin — this is the whole point.
    assert not dh.pin_matches(good, b"an-impostor-certificate")
    assert not dh.pin_matches("0" * 64, der)
    # Pinning is opt-in: an empty pin keeps existing installs working.
    assert dh.pin_matches("", der)
    assert dh.pin_matches("   ", der)


def test_probe_cordless_refuses_wrong_cert_before_sending_password(monkeypatch) -> None:
    """The pin must be checked BEFORE the login body (which carries the admin
    password) is written — a mismatched handset must receive no credentials."""
    sent: list = []

    class FakeSock:
        def getpeercert(self, binary_form=False):
            return b"an-impostor-certificate"

    class FakeConn:
        def __init__(self, *a, **kw):
            self.sock = None

        def connect(self):
            self.sock = FakeSock()

        def request(self, method, path, body=None, headers=None):
            sent.append((path, body))          # must never run for a bad pin

        def getresponse(self):
            raise AssertionError("unreachable")

        def close(self):
            pass

    monkeypatch.setattr(dh.http.client, "HTTPSConnection", FakeConn)
    monkeypatch.setattr(dh, "_tcp_open", lambda ip, port: True)
    good_pin = dh.cert_fingerprint(b"the-real-certificate")
    snap = dh.probe_cordless("192.168.1.71", "hunter2", good_pin)
    assert snap["api_ok"] is False, "must not report a successful API session"
    assert sent == [], f"credentials were sent to an unpinned certificate: {sent}"


# ── v0.46.2: three defects found by live log analysis ────────────────────────

def test_last_call_mos_survives_a_string_rtpstatus() -> None:
    """The handset sometimes answers with rtpStatus as a plain STRING. That used
    to reach .values() and raise "'str' object has no attribute 'values'",
    aborting the whole cordless poll cycle (observed live 2026-08-03)."""
    assert _last_call_mos({}) == (None, None)
    assert _last_call_mos(None) == (None, None)
    # The regression itself: a non-empty string must not raise.
    for bad in ("none", "no records", "0"):
        assert _last_call_mos(bad) == (None, None), bad
    # A real mapping still works.
    got = _last_call_mos({"a": {"moscq": "4.3", "stopTimeSecond": "100"}}, now=160)
    assert got[0] == 4.3 and got[1] == 60


def test_gateway_all_down_is_not_critical_during_startup_grace() -> None:
    """After OUR restart the GXW re-registers on its own timer (~4.5 min), so
    'all ports down' is expected, not an outage. Claiming the gateway 'lost
    power' then is both wrong and alarm-fatiguing."""
    gw = ["11", "12", "13", "14", "15", "16", "17", "18"]
    lvl, why = dh.classify_gateway(gw, gw, uptime_s=30)
    assert lvl == "degraded", lvl
    assert "re-registers" in why[0]
    # Past the window the same reading IS critical.
    lvl, why = dh.classify_gateway(gw, gw, uptime_s=dh.GATEWAY_STARTUP_GRACE_S + 1)
    assert lvl == "critical" and "lost power" in why[0]
    # No uptime supplied (older callers / tests) keeps the strict behaviour.
    assert dh.classify_gateway(gw, gw)[0] == "critical"
    # A PARTIAL outage is never suppressed, even one second after start.
    lvl, why = dh.classify_gateway(["11", "12"], gw, uptime_s=1)
    assert lvl == "degraded" and "2 of 8" in why[0].replace("2/8", "2 of 8") or lvl == "degraded"
    # Healthy stays healthy.
    assert dh.classify_gateway([], gw, uptime_s=1)[0] == "ok"


def test_api_unreadable_reason_names_the_cert_pin_too() -> None:
    """Since v0.46.0 an unreadable admin API can also mean a certificate-pin
    mismatch, not only a wrong password — the message must not mis-diagnose."""
    snap = {"reachable": True, "api_ok": False}
    _, reasons = dh.classify_cordless(snap, {"battery_crit": 20, "battery_warn": 35,
                                             "wifi_min": 2, "mos_min": 3.4, "mos_window": 3600})
    joined = " ".join(reasons)
    assert "cordless_password" in joined and "cordless_cert_sha256" in joined, joined


# ── MOS sentinel + call-ledger gate + level-string state (live defects) ──────

def test_last_call_mos_skips_no_measurement_sentinel() -> None:
    """The WP826 emits moscq 0.0 as a no-measurement sentinel (real MOS floors
    at 1.0); it reached a live alert as "MOS 0.0" on 2026-08-05."""
    assert _last_call_mos({"a": {"moscq": "0.0", "stopTimeSecond": "100"}}, now=150) == (None, None)
    assert _last_call_mos({"a": {"moscq": "0.99", "stopTimeSecond": "100"}}, now=150) == (None, None)
    # Exactly 1.0 is the scale floor — a real (terrible) measurement.
    assert _last_call_mos({"a": {"moscq": "1.0", "stopTimeSecond": "100"}}, now=150) == (1.0, 50)
    # A sentinel NEWEST record is ignored as a candidate, so an older valid
    # record within the window is picked — it must neither win nor shadow.
    got = _last_call_mos({"old": {"moscq": "4.1", "stopTimeSecond": "100"},
                            "new": {"moscq": "0.0", "stopTimeSecond": "200"}}, now=260)
    assert got == (4.1, 160)
    # All records sentinel -> nothing at all.
    assert _last_call_mos({"a": {"moscq": "0.0", "stopTimeSecond": "100"},
                             "b": {"moscq": "0.0", "stopTimeSecond": "200"}}, now=260) == (None, None)


def test_last_call_mos_requires_a_ledger_matched_call() -> None:
    """HA announce playback legs leave low-MOS phone RTP records that are NOT
    calls (nowhere in the call ledger) — three false 'degraded' episodes fired
    2026-08-05/06. Only a ledger-confirmed record may drive health."""
    rtp = {"a": {"moscq": "2.5", "stopTimeSecond": "1000"}}
    # A leg within the window confirms the record (90 s inclusive).
    assert _last_call_mos(rtp, now=1100, ledger_ts=[1080]) == (2.5, 100)
    assert _last_call_mos(rtp, now=1100, ledger_ts=[1000 + dh.CALLQOS_MATCH_WINDOW_S]) == (2.5, 100)
    # No leg near it (announce playback) -> skipped entirely.
    assert _last_call_mos(rtp, now=1100, ledger_ts=[1091]) == (None, None)
    assert _last_call_mos(rtp, now=1100, ledger_ts=[2000]) == (None, None)
    # Ledger readable but empty -> NO record qualifies.
    assert _last_call_mos(rtp, now=1100, ledger_ts=[]) == (None, None)
    # ledger_ts=None keeps the legacy ungated behaviour.
    assert _last_call_mos(rtp, now=1100) == (2.5, 100)
    # An unconfirmed NEWER record (the announce leg) must not shadow the
    # confirmed real call before it.
    rtp2 = {"announce": {"moscq": "2.2", "stopTimeSecond": "2000"},
            "call": {"moscq": "4.0", "stopTimeSecond": "1000"}}
    assert _last_call_mos(rtp2, now=2100, ledger_ts=[1005]) == (4.0, 1100)


def test_load_callqos_legs(tmp_path) -> None:
    # Missing / unreadable ledger -> [] (and downstream, no MOS drives health).
    assert dh.load_callqos_legs(str(tmp_path / "nope.jsonl")) == []
    p = tmp_path / "callqos.jsonl"
    p.write_text('{"ts": 100, "ext": "19"}\n'
                 'not json at all\n'
                 '{"no_ts_field": true}\n'
                 '[1, 2]\n'
                 '{"ts": "wat"}\n'
                 '{"ts": 200.5}\n')
    assert [lg["ts"] for lg in dh.load_callqos_legs(str(p))] == [100.0, 200.5]
    # Only the tail is read (the ledger is append-only and unbounded): a leg
    # older than the tail window is not returned, the newest still is.
    big = tmp_path / "big.jsonl"
    filler = "".join('{"pad": "%s"}\n' % ("x" * 120) for _ in range(700))
    big.write_text('{"ts": 1}\n' + filler + '{"ts": 2}\n')
    got = [lg["ts"] for lg in dh.load_callqos_legs(str(big), max_bytes=65536)]
    assert 2.0 in got and 1.0 not in got


def test_publish_cordless_state_is_always_the_level_string() -> None:
    """The state used to be the battery % when the battery read succeeded and
    the level word otherwise, so a battery-driven 'critical' was invisible in
    the state itself (live 2026-08-03: 3% discharging showed state '3')."""
    class _FakeHA:
        calls: list = []
        @staticmethod
        def set_state(eid, state, attrs):
            _FakeHA.calls.append((eid, state, attrs))
    sys.modules["ha_client"] = _FakeHA
    try:
        # Battery readable: the state must STILL be the level word.
        dh._publish_cordless("ok", [], {"reachable": True, "api_ok": True,
                                        "battery_pct": 80, "charging": True})
        eid, state, attrs = _FakeHA.calls[-1]
        assert eid == "sensor.switchboard_cordless_health"
        assert state == "ok"
        assert attrs["battery_pct"] == 80 and attrs["health"] == "ok"
        # Battery unreadable: same shape, no phantom battery attribute.
        dh._publish_cordless("degraded", ["Wi-Fi disconnected"], {"reachable": True, "api_ok": True})
        _, state, attrs = _FakeHA.calls[-1]
        assert state == "degraded" and "battery_pct" not in attrs
        assert attrs["reasons"] == ["Wi-Fi disconnected"]
        # The regression end-to-end: 3% discharging on a live handset must SHOW
        # critical in the state BEFORE the handset dies.
        snap = {"reachable": True, "api_ok": True, "battery_pct": 3, "charging": False,
                "wifi_connected": True, "wifi_signal": 4}
        lvl, reasons = dh.classify_cordless(snap, TH)
        dh._publish_cordless(lvl, reasons, snap)
        _, state, attrs = _FakeHA.calls[-1]
        assert state == "critical"
        assert attrs["battery_pct"] == 3 and attrs["health"] == "critical"
    finally:
        sys.modules.pop("ha_client", None)


def test_every_published_sensor_carries_a_freshness_stamp() -> None:
    """Each pushed sensor must describe its own age.

    rollup_is_stale() above closes the case where ONE poller dies while another
    survives to notice and publish "unknown". Nothing inside the add-on can
    close the case where the ADD-ON ITSELF is gone: no code is left running to
    say anything, so every sensor freezes at its last value and keeps asserting
    it. Through the 60-minute whole-host outage of 2026-08-25 the PBX did not
    exist, yet cordless_health read "ok" for the entire hour -- HA history shows
    three rows, all "ok", with no 'unavailable' and no gap marker. Anything
    reading it during the outage got positive confirmation that a dead phone
    system was healthy.

    Only a consumer OUTSIDE the add-on can catch that, by subtracting this stamp
    from now -- so the stamp has to be present, parseable and timezone-aware on
    every sensor, including the explicit-unknown path."""
    import datetime as _d

    class _FakeHA:
        calls = []

        @staticmethod
        def set_state(eid, state, attrs=None):
            _FakeHA.calls.append((eid, state, attrs or {})); return True

    sys.modules["ha_client"] = _FakeHA
    try:
        _FakeHA.calls.clear()
        dh._publish_cordless("ok", [], {"reachable": True, "api_ok": True, "battery_pct": 80})
        dh._publish_gateway("ok", [], [], ["11", "12"])
        dh._publish_gateway_unknown("rollup stale", ["11", "12"])

        # Assert PER CALL, not via a dict keyed on entity id: _publish_gateway
        # and _publish_gateway_unknown both write sensor.switchboard_gateway_health,
        # so a dict silently overwrites and only the last call is ever checked.
        # Mutation testing caught exactly that -- dropping the stamp from
        # _publish_gateway left this test green.
        assert len(_FakeHA.calls) == 3, _FakeHA.calls
        seen = {eid for eid, _s, _a in _FakeHA.calls}
        assert seen == {
            "sensor.switchboard_cordless_health",
            "sensor.switchboard_gateway_health",
        }, seen

        for eid, _state, attrs in _FakeHA.calls:
            assert "measured_at" in attrs, f"{eid} has no measured_at"
            assert isinstance(attrs.get("poll_interval_s"), int), \
                f"{eid} has no integer poll_interval_s"
            # A cadence of 0 would make any staleness rule divide-by-zero or
            # treat the sensor as permanently overdue.
            assert attrs["poll_interval_s"] >= 30, f"{eid} interval too small"
            # The stamp is only useful if a consumer can subtract it from now.
            when = _d.datetime.fromisoformat(str(attrs["measured_at"]))
            assert when.tzinfo is not None, f"{eid} measured_at is naive"

        # The explicit-unknown path is the one that fires when the monitor has
        # gone blind, so it must be stamped too -- an unstamped "unknown" is
        # just as frozen as an unstamped "ok" once the add-on stops publishing.
        unknown = [a for e, s, a in _FakeHA.calls
                   if e == "sensor.switchboard_gateway_health" and s == "unknown"]
        assert len(unknown) == 1, _FakeHA.calls
        assert "measured_at" in unknown[0] and "poll_interval_s" in unknown[0]
    finally:
        sys.modules.pop("ha_client", None)


def test_playback_legs_never_confirm_a_call_for_last_call_mos(tmp_path) -> None:
    """The ledger gate must exclude PLAYBACK legs by TAG, not by luck.

    A phone-side RTP record is accepted only if its nearest ledger leg lands
    within CALLQOS_MATCH_WINDOW_S of it. That gate exists for exactly one reason:
    HA announce playback leaves phone-side records with moscq 2.2-2.9 that fired
    three false 'degraded' episodes on 2026-08-05/06.

    It originally worked because playback legs were simply ABSENT from the
    ledger. v0.55.0 then added the rtpqos hook to wakeup-deliver, page and
    announce -- so those legs ARE written now, and began confirming themselves.
    v0.57.0 filtered them out of the loaded list, which opened the next hole: a
    playback leg beside a real call was confirmed BY that call. So the legs are
    now kept, tagged, and a record whose nearest leg is playback is skipped."""
    import json as _json

    led = tmp_path / "callqos.jsonl"
    led.write_text(
        _json.dumps({"ts": 1000.0, "tag": "wakeup-deliver"}) + "\n" +
        _json.dumps({"ts": 2000.0, "tag": "page"}) + "\n" +
        _json.dumps({"ts": 3000.0, "tag": "announce"}) + "\n" +
        _json.dumps({"ts": 4000.0, "tag": "rooms"}) + "\n" +
        _json.dumps({"ts": 5000.0, "tag": ""}) + "\n",
        encoding="utf-8")

    legs = dh.load_callqos_legs(str(led))
    tags = {lg["ts"]: lg["tag"] for lg in legs}
    # Kept, with their tags -- dropping them is what let a neighbour vouch for them.
    assert tags == {1000.0: "wakeup-deliver", 2000.0: "page", 3000.0: "announce",
                    4000.0: "rooms", 5000.0: ""}, tags

    for stop, tag in (("1000", "wakeup-deliver"), ("2000", "page"), ("3000", "announce")):
        judged = dh.judge_rtp_records({"0": {"moscq": "2.2", "stopTimeSecond": stop}}, legs)
        assert judged[0]["match"] == "playback", (tag, judged)
        assert dh.newest_call(judged, now=float(stop) + 60) is None, \
            f"{tag} leg confirmed a 2.2 record"

    # ...while a real conversation at the same score is still reported, because
    # suppressing genuine bad audio would be the opposite failure. So is an
    # untagged legacy record.
    for stop in ("4000", "5000"):
        best = dh.newest_call(dh.judge_rtp_records(
            {"0": {"moscq": "2.2", "stopTimeSecond": stop}}, legs), now=float(stop) + 60)
        assert best is not None and best["mos"] == 2.2 and best["match"] == "call", best


def test_a_clear_driven_by_staleness_is_not_reported_as_recovery() -> None:
    """An alert that lapses because its evidence aged out is NOT a recovery.

    classify_cordless flags a poor call only while it is inside mos_window, so
    the level returns to 'ok' on its own once the bad call is old enough -- with
    nothing new observed. Reporting that as "recovered - back to normal" is an
    affirmative claim about the present made on no present evidence, and an
    operator who sees a recovery notification reasonably believes something was
    re-checked. Live on 2026-09-01: "cordless degraded: last call quality poor"
    was followed immediately by "cordless recovered: recovered" with no call in
    between.

    This is the frozen-sensor pattern wearing different clothes."""
    # Alert first: two consecutive unhealthy cycles arm it.
    st = {}
    dh.health_transition("degraded", st)
    check("transition: first unhealthy cycle is held by the gate",
          dh.health_transition("degraded", st) == "degraded")

    # Now ok WITHOUT new evidence -> must not claim recovery.
    st_stale = dict(st)
    check("transition: an aged-out clear reports stale-clear, not recovered",
          dh.health_transition("ok", st_stale, fresh_evidence=False) == "stale-clear")

    # And ok WITH new evidence -> a genuine recovery.
    st_fresh = dict(st)
    check("transition: a clear backed by a new measurement IS a recovery",
          dh.health_transition("ok", st_fresh, fresh_evidence=True) == "recovered")

    # Either way the alert latch clears, so neither repeats.
    check("transition: stale-clear clears the latch",
          dh.health_transition("ok", st_stale, fresh_evidence=False) == "")
    check("transition: recovered clears the latch",
          dh.health_transition("ok", st_fresh, fresh_evidence=True) == "")

    # Default stays backward-compatible for callers that cannot judge freshness.
    st2 = {}
    dh.health_transition("critical", st2)
    dh.health_transition("critical", st2)
    check("transition: the default is still 'recovered' (backward compatible)",
          dh.health_transition("ok", st2) == "recovered")


def test_stale_clear_notification_does_not_say_back_to_normal() -> None:
    """The wording is the whole point: a lapsed alert must not read as an
    all-clear, and must not be formatted as a degraded alert either."""
    sent = []

    class _FakeHA:
        @staticmethod
        def notify(msg, title=None, notification_id=None):
            sent.append((title or "", msg)); return True

    sys.modules["ha_client"] = _FakeHA
    try:
        dh._notify("cordless", "stale-clear", [])
        dh._notify("cordless", "recovered", [])
        dh._notify("cordless", "degraded", ["last call quality poor (MOS 2.2, 129s ago)"])
    finally:
        sys.modules.pop("ha_client", None)

    stale_title, stale_msg = sent[0]
    check("stale-clear: does NOT claim back to normal",
          "back to normal" not in stale_msg.lower())
    check("stale-clear: says nothing was measured",
          "nothing new was measured" in stale_msg.lower())
    check("stale-clear: tells the reader the state is unknown",
          "unknown" in stale_msg.lower())
    check("stale-clear: is not titled as a degraded alert",
          "degraded" not in stale_title.lower() and "critical" not in stale_title.lower())

    rec_title, rec_msg = sent[1]
    check("recovered: still says back to normal", "back to normal" in rec_msg.lower())
    check("recovered: is not confused with the lapse wording",
          "aged out" not in rec_msg.lower())

    deg_title, deg_msg = sent[2]
    check("degraded: still names the reason", "MOS 2.2" in deg_msg)
    check("degraded: is still titled as degraded", "degraded" in deg_title.lower())


def test_run_loop_judges_freshness_before_clearing_the_cordless_alert() -> None:
    """The run loop must WORK OUT whether anything was re-measured.

    health_transition() accepts fresh_evidence, but a caller that never supplies
    it silently reverts to always claiming recovery. Mutation testing showed
    exactly that: dropping the argument at the call site left the whole suite
    green, because the decision logic lives in run() and nothing drove run().
    That is the seventh call-site gap of this kind in this work, so the caller
    gets driven directly.

    Scenario: a poor call is measured, the alert arms, and then the SAME call
    simply ages out of mos_window. Nothing new is observed, so the clear must be
    reported as a lapse, not a recovery."""
    import time as _t
    events = []

    class _Stop(Exception):
        pass

    now = _t.time()
    # Cycle 1 and 2: the same poor call, 100 s old -> arms the alert.
    # Cycle 3: identical call, now 1000 s old -> outside mos_window (900) -> ok,
    # with NO newer measurement. The same call carries the same end stamp
    # (last_mos_end_ts, the handset's stopTimeSecond) on every cycle.
    end = float(int(now) - 100)
    snaps = [
        {"reachable": True, "api_ok": True, "battery_pct": 80, "wifi_connected": True,
         "wifi_signal": 4, "last_mos": 2.2, "last_mos_ledger_tx": "impaired", "last_mos_age_s": age,
         "last_mos_end_ts": end}
        for age in (100, 220, 1000)
    ]
    calls = {"n": 0, "sleeps": 0}

    def _probe(ip, pw, pin, cordless_ext="", **_kw):
        i = min(calls["n"], len(snaps) - 1)
        calls["n"] += 1
        return dict(snaps[i])

    def _sleep(_n):
        # The sleep cap is what turns a broken stub into a FAILURE rather than a
        # hang: run() catches every exception from the probe, so a stub whose
        # signature no longer matches the call site never counts a cycle, and a
        # stop keyed only on probe calls never came (it hung the suite once).
        calls["sleeps"] += 1
        if calls["n"] >= len(snaps) or calls["sleeps"] > 20:
            raise _Stop()

    saved = {k: getattr(dh, k) for k in
             ("probe_cordless", "resolve_cordless_ip", "_publish_cordless",
              "_publish_gateway", "read_rollup", "_notify")}
    real_sleep = dh.time.sleep
    real_env = dict(os.environ)
    import tempfile
    try:
        os.environ["CORDLESS_IP"] = "192.0.2.1"
        os.environ["CORDLESS_PASSWORD"] = "x"
        os.environ["DEVICE_HEALTH_INTERVAL"] = "30"
        # Its own alert-latch file: one shared with another run() driver
        # would restore that driver's alert here as one already out.
        os.environ["SWITCHBOARD_DEVHEALTH_ALERTS"] = os.path.join(
            tempfile.mkdtemp(prefix="sb-devhealth-"), "devhealth-alerts.json")
        dh.probe_cordless = _probe
        dh.resolve_cordless_ip = lambda ext, ip: ip
        dh._publish_cordless = lambda *a, **k: None
        dh._publish_gateway = lambda *a, **k: None
        dh.read_rollup = lambda not_before=None: None
        dh._notify = lambda device, event, reasons, **_kw: events.append((device, event))
        dh.time.sleep = _sleep
        try:
            dh.run()
        except _Stop:
            pass
    finally:
        for k, v in saved.items():
            setattr(dh, k, v)
        dh.time.sleep = real_sleep
        os.environ.clear(); os.environ.update(real_env)

    kinds = [e for d, e in events if d == "cordless"]
    check("run loop: the poor call armed a degraded alert", "degraded" in kinds)
    check("run loop: the aged-out clear is a LAPSE, not a recovery",
          "stale-clear" in kinds)
    check("run loop: it did NOT claim recovery on no new evidence",
          "recovered" not in kinds)


# ── 2026-09-14: a low handset score needs the ledger's agreement, and is kept ─
#
# The WP826 scored moscq 2.2 on an assistant leg (02:51:58Z) and two dial-42
# wake-up legs (12:42:31Z, 13:10:37Z). The handset's own receiver reports showed
# 0 % loss on all three and the ledger scored them MES 87.9-88.0 (that was
# mes_tx, the microphone stream; the judgement reads mes_rx since v0.116.0), and
# three 'degraded' episodes followed. The mechanism is unknown. These pin what
# the monitor does about it: no alert without corroboration, and a capture of
# every low score so the mechanism can be read off the data.

def test_the_corroboration_lines_are_pinned_and_judged_at_their_edges() -> None:
    # Literals, not the constants: a test that reads its bound from its subject
    # passes for any value of it.
    assert dh.CORROBORATE_LOSS_TX_PCT == 1.0
    assert dh.CORROBORATE_MES_RX == 78.0
    j = dh.ledger_tx_judgement
    # The shape of the live legs behind the false episodes: clean on loss and MES.
    for mes, jit in ((88.0, 2.38), (87.9, 5.88), (87.9, 6.5)):
        assert j({"loss_tx_pct": 0.0, "mes_rx": mes, "jitter_tx_last_ms": jit}) == "clean"
    assert j({"loss_tx_pct": 0.99, "mes_rx": 88.0}) == "clean"
    assert j({"loss_tx_pct": 1.0, "mes_rx": 88.0}) == "impaired"
    # The 2026-08-25 wake-up leg's 1.339 % (since rotated out of the ledger).
    # Its handset-bound MES was not kept; loss alone decides, so the MES here
    # is illustrative and deliberately above the line.
    assert j({"loss_tx_pct": 1.339, "mes_rx": 85.8}) == "impaired"
    assert j({"loss_tx_pct": 0.0, "mes_rx": 78.0}) == "clean"
    assert j({"loss_tx_pct": 0.0, "mes_rx": 77.9}) == "impaired"
    # Asterisk writes 0.0 for a direction no RTCP round scored: not a clean leg.
    assert j({"loss_tx_pct": 0.0, "mes_rx": 0.0}) == "unmeasured"
    assert j({"loss_tx_pct": None, "mes_rx": None}) == "unmeasured"
    # Loss is evidence on its own, measured MES or not.
    assert j({"loss_tx_pct": 2.5, "mes_rx": 0.0}) == "impaired"
    assert j({"loss_tx_pct": True, "mes_rx": True}) == "unmeasured"
    assert j({}) == "unmeasured"
    assert j(None) == "unmeasured"


def test_the_handset_score_is_judged_on_the_stream_the_handset_heard() -> None:
    """★ v0.116.0. ledger_tx_judgement read `mes_tx`, which is Asterisk's score
    for the stream it RECEIVES, the handset's microphone. The score for what the
    handset HEARD, built from the handset's own receiver reports, is `mes_rx`:
    in ast_rtp_get_stat() (Asterisk 20.11.1) rxmes is reported_mes, "RTP we sent
    and they received". The loss half was always right, since `loss_tx_pct` is
    the handset's reported loss of the PBX's stream.

    Each pair below disagrees on purpose, so only the right field can pass."""
    j = dh.ledger_tx_judgement
    # The stream the handset heard was bad and its microphone was fine.
    assert j({"loss_tx_pct": 0.0, "mes_rx": 70.0, "mes_tx": 88.0}) == "impaired"
    # The microphone stream was bad and what the handset heard was fine.
    assert j({"loss_tx_pct": 0.0, "mes_rx": 88.0, "mes_tx": 70.0}) == "clean"
    # Scored only in the microphone direction: nothing about what it heard.
    assert j({"loss_tx_pct": 0.0, "mes_rx": 0.0, "mes_tx": 88.0}) == "unmeasured"
    assert j({"loss_tx_pct": 0.0, "mes_tx": 88.0}) == "unmeasured"
    # The loss that counts is the handset's, not the PBX's receive loss.
    assert j({"loss_rx_pct": 5.0, "loss_tx_pct": 0.0, "mes_rx": 88.0}) == "clean"


def test_a_playback_leg_beside_a_real_call_cannot_borrow_its_confirmation() -> None:
    """The live precondition: a wakeup-deliver leg hung up at 13:00:19Z and an
    operator leg at 13:00:31Z. Dropping playback legs and accepting ANY leg
    within 90 s let the delivery's handset score ride in on the operator leg."""
    deliver, operator = 1789390819.0, 1789390831.0
    ledger = [{"ts": deliver, "tag": "wakeup-deliver", "loss_tx_pct": 0.0, "mes_rx": 88.1},
              {"ts": operator, "tag": "operator", "loss_tx_pct": 0.0, "mes_rx": 0.0}]
    assert abs(operator - deliver) <= dh.CALLQOS_MATCH_WINDOW_S   # the old rule's hole
    judged = dh.judge_rtp_records({"r": {"moscq": "2.2", "stopTimeSecond": str(int(deliver))}}, ledger)
    assert judged[0]["match"] == "playback" and judged[0]["leg"]["ts"] == deliver, judged
    assert dh.newest_call(judged, now=operator + 60) is None
    # A record nearest the operator leg IS the operator call.
    j2 = dh.judge_rtp_records({"r": {"moscq": "4.4", "stopTimeSecond": str(int(operator) + 2)}}, ledger)
    assert j2[0]["match"] == "call" and j2[0]["leg"]["tag"] == "operator", j2
    # An exact tie goes to playback, whichever order the ledger lists them in.
    pair = [{"ts": 2000.0, "tag": "rooms"}, {"ts": 2010.0, "tag": "announce"}]
    rec = {"r": {"moscq": "2.2", "stopTimeSecond": "2005"}}
    assert dh.judge_rtp_records(rec, pair)[0]["match"] == "playback"
    assert dh.judge_rtp_records(rec, list(reversed(pair)))[0]["match"] == "playback"
    # No leg near enough -> unmatched, skipped.
    far = dh.judge_rtp_records({"r": {"moscq": "2.2", "stopTimeSecond": "9000"}}, pair)
    assert far[0]["match"] == "unmatched" and dh.newest_call(far) is None


def _live_leg(ts, **over):
    """The 2026-09-14 12:42:31Z dial-42 wake-up leg, as the ledger wrote it."""
    leg = {"v": 3, "ts": ts, "source": "dialplan", "tag": "wakeup", "ext": "19", "dur": 18,
           "rxcount": 908, "txcount": 458, "loss_rx_pct": 0.0, "loss_tx_pct": 0.0,
           "jitter_rx_last_ms": 19.0, "jitter_tx_last_ms": 5.88, "mes_rx": 88.0,
           "mes_tx": 87.9, "rtt_ms": 5.64, "rtt_max_ms": 9.1, "rtt_samples": "multi",
           "quality": "excellent"}
    leg.update(over)
    return leg


def _handset(stop, mos):
    """A WP826 rtpStatus entry. Only moscq/stopTimeSecond are read; the rest is
    what the capture must keep verbatim."""
    return {"moscq": mos, "startTimeSecond": str(stop - 18), "stopTimeSecond": str(stop),
            "packetLost": "0", "jitter": "3", "codec": "PCMU"}


def _drive_cordless(tmp_path, legs, records, cycles=3, cordless_ext=None,
                    expected_plan=None, dial_plan=None, password="x", calls=None,
                    clock=None, interval=30, took=None, login_ok=None):
    """Run the REAL poll loop -- probe_cordless, the ledger read, the judgement,
    classify, publish, capture and the alert state machine -- against a fake
    handset API. Returns (cordless publishes, notifications, capture rows, path).

    `expected_plan`, when given, is the text of the run's device-dialplan.txt
    (None: no such file), or `expected_plan(cycle)` that text from that
    cycle's login on. `dial_plan(cycle)` is the handset's answer to the
    config_get read on that cycle (None: no answer), or raises; without it the
    read gets no answer. `calls`, a list, receives each request the fake
    handset gets as (cycle, "login") or (cycle, path). `login_ok(cycle)`
    says whether that cycle's login succeeds (default: every one does).
    `records` is the handset's rtpStatus, or `records(cycle)` that cycle's.

    `clock`, a _Clock, is the loop's time.time and time.monotonic, moved only
    by its sleep (`interval` seconds, the run's DEVICE_HEALTH_INTERVAL) and by
    `took(cycle, what)`: the seconds a request takes, `what` being "login" or
    the path for the handset, the entity id for a Home Assistant publish.
    Without a clock the loop reads the real one, and its sleep returns at
    once."""
    import types
    led = tmp_path / "callqos.jsonl"
    led.write_text("".join(json.dumps(lg) + "\n" for lg in legs))
    cap = tmp_path / "state" / "cordless-mos.jsonl"
    plan_file = tmp_path / "device-dialplan.txt"
    if expected_plan is not None and not callable(expected_plan):
        plan_file.write_text(expected_plan)
    sets, notes = [], []
    n = {"c": 0}
    log = calls if calls is not None else []
    assert took is None or clock is not None, "took needs a clock to move"

    def _took(what):
        s = took(n["c"], what) if took is not None else 0
        if s:
            clock.mono += s

    def _set_state(eid, state, attrs=None):
        _took(eid)
        sets.append((eid, state, dict(attrs or {})))
        return True
    ha = types.ModuleType("ha_client")
    ha.set_state = _set_state
    ha.notify = lambda msg, title=None, notification_id=None: notes.append((title or "", msg)) or True
    ha.get_state = lambda eid: None

    class _WP:
        def __init__(self, ip, password, user="admin", timeout=6.0, cert_pin=""):
            self.sid = None

        def login(self):
            log.append((n["c"], "login"))
            _took("login")
            if callable(expected_plan):
                text = expected_plan(n["c"])
                if text is None:
                    plan_file.unlink(missing_ok=True)
                else:
                    plan_file.write_text(text)
            if login_ok is not None and not login_ok(n["c"]):
                return False
            self.sid = "sid-sentinel-5f0c"
            return True

        def get(self, path):
            log.append((n["c"], path))
            _took(path)
            if path.startswith("/api-get_battery_status"):
                return {"battery": {"capacity": "100", "status": "Charging", "health": "Good"}}
            if path.startswith("/api-wifi_status_get"):
                return {"status": {"connected": True, "signal": 4, "connection": {"ssid": "test"}}}
            if path.startswith("/api-get_rtp_status"):
                return {"rtpStatus": records(n["c"]) if callable(records) else records}
            if path.startswith("/config_get") and dial_plan is not None:
                return dial_plan(n["c"])
            return None

    class _Stop(Exception):
        pass

    def _sleep(s):
        n["c"] += 1
        if n["c"] >= cycles:
            raise _Stop()
        if clock is not None:
            clock.mono += s

    saved = {k: getattr(dh, k) for k in ("_WP", "_tcp_open")}
    saved_seen = dict(dh._capture_seen)
    real_time = dh.time
    real_sleep, real_ha = real_time.sleep, sys.modules.get("ha_client")
    real_env = dict(os.environ)
    try:
        for k in ("CORDLESS_EXT", "DEVICE_HEALTH_ALERTS", "CORDLESS_MOS_MIN", "CORDLESS_MOS_WINDOW_S"):
            os.environ.pop(k, None)
        # Its own alert-latch file, as _drive_loop gives each run(): with the
        # session's shared one, an alert one test left out was restored by
        # the next test's run() as already out, and its own never fired.
        os.environ.update({"CORDLESS_IP": "192.0.2.1", "CORDLESS_PASSWORD": password,
                           "DEVICE_HEALTH_INTERVAL": str(interval),
                           "SWITCHBOARD_CALLQOS": str(led),
                           "SWITCHBOARD_CORDLESS_MOS_LOG": str(cap),
                           "SWITCHBOARD_DEVHEALTH_ALERTS": str(tmp_path / "devhealth-alerts.json"),
                           # Its own, so the host's file never reaches a test.
                           "SWITCHBOARD_DEVICE_DIALPLAN": str(plan_file)})
        if cordless_ext is not None:
            os.environ["CORDLESS_EXT"] = cordless_ext
        dh._capture_seen.update(path=None, keys=set())
        dh._WP = _WP
        dh._tcp_open = lambda ip, port, timeout=3.0: True
        sys.modules["ha_client"] = ha
        if clock is None:
            real_time.sleep = _sleep
        else:
            fake_time = types.ModuleType("time")
            fake_time.__dict__.update({k: v for k, v in vars(real_time).items()
                                       if not k.startswith("__")})
            fake_time.time, fake_time.monotonic = clock.time, clock.monotonic
            fake_time.sleep = _sleep
            dh.time = fake_time
        try:
            dh.run()
        except _Stop:
            pass
    finally:
        for k, v in saved.items():
            setattr(dh, k, v)
        dh._capture_seen.clear()
        dh._capture_seen.update(saved_seen)
        dh.time = real_time
        real_time.sleep = real_sleep
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha
        os.environ.clear()
        os.environ.update(real_env)
    cordless = [(st, a) for e, st, a in sets if e == "sensor.switchboard_cordless_health"]
    rows = [json.loads(ln) for ln in cap.read_text().splitlines()] if cap.exists() else []
    return cordless, notes, rows, cap


def test_the_live_false_degraded_shape_no_longer_degrades_and_is_captured(tmp_path) -> None:
    end = int(time.time()) - 100
    legs = [_live_leg(end - 1800, tag="operator"), _live_leg(end)]
    records = {"record0": _handset(end + 1, "2.2"), "record1": _handset(end - 1800, "4.4")}
    cordless, notes, rows, cap = _drive_cordless(tmp_path, legs, records)

    check("live shape: three cycles published", len(cordless) == 3)
    check("live shape: the state never left ok", all(st == "ok" for st, _ in cordless))
    check("live shape: no degraded alert was sent",
          not any("degraded" in title for title, _ in notes))
    attrs = cordless[-1][1]
    check("live shape: the handset's score is still shown", attrs.get("last_mos") == 2.2)
    check("live shape: ...and marked uncorroborated", attrs.get("last_mos_uncorroborated") is True)
    check("live shape: its age is published at last",
          isinstance(attrs.get("last_mos_age_s"), int) and 90 <= attrs["last_mos_age_s"] <= 400)

    check("capture: one row across three cycles of the same record", len(rows) == 1)
    r = rows[0] if rows else {}
    leg = r.get("leg") or {}
    rec = r.get("record") or {}
    check("capture: the verdict names why it did not count", r.get("verdict") == "uncorroborated")
    check("capture: the matched ledger leg's ts and tag",
          leg.get("ts") == end and leg.get("tag") == "wakeup")
    check("capture: the ledger's figures for both streams ride along",
          leg.get("mes_rx") == 88.0 and leg.get("mes_tx") == 87.9
          and leg.get("txcount") == 458)
    check("capture: the whole handset record, verbatim",
          rec.get("packetLost") == "0" and rec.get("moscq") == "2.2" and rec.get("codec") == "PCMU")
    check("capture: the clock offset between handset and ledger", r.get("leg_offset_s") == 1.0)
    check("capture: root-only, like the private state it sits beside",
          cap.exists() and stat.S_IMODE(os.stat(cap).st_mode) == 0o600)


def test_a_corroborated_low_score_still_degrades(tmp_path) -> None:
    """Suppressing a real problem would be the opposite failure."""
    end = int(time.time()) - 100
    cordless, notes, rows, _ = _drive_cordless(
        tmp_path, [_live_leg(end, loss_tx_pct=2.5)], {"record0": _handset(end + 1, "2.2")})
    check("corroborated: the state is degraded", any(st == "degraded" for st, _ in cordless))
    check("corroborated: the degraded alert fired",
          any("degraded" in title for title, _ in notes))
    check("corroborated: not marked uncorroborated",
          bool(cordless) and cordless[-1][1].get("last_mos_uncorroborated") is False)
    check("corroborated: captured with its verdict",
          [r["verdict"] for r in rows] == ["corroborated"])


def test_a_playback_score_beside_a_real_call_is_skipped_through_the_loop(tmp_path) -> None:
    deliver = int(time.time()) - 100
    legs = [_live_leg(deliver - 600, tag="rooms"),
            _live_leg(deliver, tag="wakeup-deliver"),
            _live_leg(deliver + 12, tag="operator", mes_tx=0.0, mes_rx=0.0)]
    records = {"record0": _handset(deliver, "2.2"), "record1": _handset(deliver - 600, "4.4")}
    cordless, notes, rows, _ = _drive_cordless(tmp_path, legs, records)
    attrs = cordless[-1][1] if cordless else {}
    check("playback: the delivery's 2.2 did not become the last call", attrs.get("last_mos") == 4.4)
    check("playback: a good score publishes uncorroborated as false, not absent",
          attrs.get("last_mos_uncorroborated") is False)
    check("playback: captured, and says it was skipped as playback",
          [(r["verdict"], r["leg"]["tag"]) for r in rows] == [("playback", "wakeup-deliver")])


def test_the_capture_is_private_capped_and_does_not_duplicate_across_a_restart(tmp_path) -> None:
    saved_env = os.environ.pop("SWITCHBOARD_CORDLESS_MOS_LOG", None)
    try:
        check("capture: defaults to the private state directory, never /share",
              dh._capture_path() == "/data/state/cordless-mos.jsonl")
    finally:
        if saved_env is not None:
            os.environ["SWITCHBOARD_CORDLESS_MOS_LOG"] = saved_env
    check("capture: the cap is pinned", dh.CAPTURE_MAX_BYTES == 512 * 1024)

    p = tmp_path / "c.jsonl"
    leg = {"ts": 5001.0, "tag": "wakeup", "loss_tx_pct": 0.0, "mes_rx": 88.0}
    judged = dh.judge_rtp_records(
        {"a": {"moscq": "2.2", "stopTimeSecond": "5000", "startTimeSecond": "4980"}}, [leg])
    saved = dict(dh._capture_seen)
    try:
        dh._capture_seen.update(path=None, keys=set())
        check("capture: first sighting is written",
              dh.capture_low_mos(judged, 3.4, now=5100, path=str(p)) == 1)
        check("capture: the next poll of the same record is not",
              dh.capture_low_mos(judged, 3.4, now=5220, path=str(p)) == 0)
        dh._capture_seen.update(path=None, keys=set())      # a new process
        check("capture: nor after a restart",
              dh.capture_low_mos(judged, 3.4, now=5340, path=str(p)) == 0)
        rejudged = [dict(judged[0], match="unmatched", leg=None, ledger_tx="unmeasured")]
        check("capture: a different judgement of the same record is a new finding",
              dh.capture_low_mos(rejudged, 3.4, now=5400, path=str(p)) == 1)
        at_line = dh.judge_rtp_records({"b": {"moscq": "3.4", "stopTimeSecond": "6000"}},
                                       [{"ts": 6000.0, "tag": "rooms"}])
        check("capture: a score at mos_min is not low",
              dh.capture_low_mos(at_line, 3.4, now=6100, path=str(p)) == 0)
        rows = [json.loads(ln) for ln in p.read_text().splitlines()]
        check("capture: rows in order with their verdicts",
              [r["verdict"] for r in rows] == ["uncorroborated", "unmatched"])

        # Past the cap the OLDEST rows go and the new one lands.
        big = tmp_path / "big.jsonl"
        with open(big, "w", encoding="utf-8") as fh:
            for i in range(700):
                fh.write(json.dumps({"dedupe": f"old{i}", "pad": "x" * 1000}) + "\n")
        assert big.stat().st_size > dh.CAPTURE_MAX_BYTES
        dh._capture_seen.update(path=None, keys=set())
        check("capture: writes past the cap",
              dh.capture_low_mos(judged, 3.4, now=5100, path=str(big)) == 1)
        check("capture: and the file is back under it", big.stat().st_size <= dh.CAPTURE_MAX_BYTES)
        tail = big.read_text().splitlines()
        check("capture: the newest row survives the trim",
              json.loads(tail[-1])["verdict"] == "uncorroborated")
        check("capture: the oldest rows do not", json.loads(tail[0])["dedupe"] != "old0")
    finally:
        dh._capture_seen.clear()
        dh._capture_seen.update(saved)


def test_an_unmeasured_leg_publishes_the_low_score_as_uncorroborated(tmp_path) -> None:
    """The 13:00:31Z operator leg's shape: Asterisk wrote a score of 0.0 because
    no RTCP round scored that direction. That is no support for a low score and no
    evidence the leg was clean either, and the flag must still say so."""
    end = int(time.time()) - 100
    cordless, notes, rows, _ = _drive_cordless(
        tmp_path, [_live_leg(end, tag="operator", mes_tx=0.0, mes_rx=0.0)],
        {"record0": _handset(end + 1, "2.2")})
    check("unmeasured: three cycles published", len(cordless) == 3)
    check("unmeasured: the state stays ok", all(st == "ok" for st, _ in cordless))
    check("unmeasured: no degraded alert", not any("degraded" in t for t, _ in notes))
    attrs = cordless[-1][1] if cordless else {}
    check("unmeasured: the score is shown", attrs.get("last_mos") == 2.2)
    check("unmeasured: and flagged uncorroborated", attrs.get("last_mos_uncorroborated") is True)
    check("unmeasured: captured with its verdict", [r["verdict"] for r in rows] == ["unmeasured"])


# ── Whose leg: a neighbour's figures must not judge the cordless's score ─────
#
# A ledger leg's `ext` is the channel that ran the context: the cordless for its
# own calls and for the playbacks aimed at it, the CALLER for a call made to it,
# the dialling phone for a page dialled from a handset. Matching on time alone
# let a wired phone's leg that hung
# up a second nearer decide the cordless's score with that phone's figures.

def test_the_cordless_is_judged_by_its_own_leg_not_a_neighbours() -> None:
    assert dh.CALLQOS_CLOCK_SLOP_S == 5          # a literal: see the slop edge below
    T = 50000

    def rec(stop, mos="2.2"):
        return {"r": {"moscq": mos, "stopTimeSecond": str(stop)}}
    own_bad = {"ts": float(T), "tag": "wakeup", "ext": "19", "loss_tx_pct": 2.5, "mes_rx": 85.0}
    wired_clean = {"ts": float(T + 3), "tag": "operator", "ext": "12",
                   "loss_tx_pct": 0.0, "mes_rx": 88.0}
    ledger = [own_bad, wired_clean]
    # Precondition: time alone picks the wired phone's leg, one second nearer.
    j0 = dh.judge_rtp_records(rec(T + 2), ledger)[0]
    assert (j0["leg"]["ext"], j0["ledger_tx"], j0["match_rule"]) == ("12", "clean", "nearest"), j0
    j = dh.judge_rtp_records(rec(T + 2), ledger, "19")[0]
    assert (j["match"], j["leg"]["ext"], j["match_rule"], j["ledger_tx"]) == (
        "call", "19", "own-ext", "impaired"), j
    assert dh.mos_verdict(j) == "corroborated"
    # ...and the reverse: a neighbour's loss cannot corroborate a clean own leg.
    j = dh.judge_rtp_records(rec(T + 2), [dict(own_bad, loss_tx_pct=0.0, mes_rx=88.0),
                                          dict(wired_clean, loss_tx_pct=4.0)], "19")[0]
    assert (j["leg"]["ext"], j["ledger_tx"]) == ("19", "clean"), j

    # The slop edge. Record at T+10, wired leg at T+10: an own leg 5 s away still
    # wins; 6 s away it is an earlier call, and the record is the nearer one's.
    edge = [dict(own_bad, ts=float(T + 5)), dict(wired_clean, ts=float(T + 10))]
    assert dh.judge_rtp_records(rec(T + 10), edge, "19")[0]["leg"]["ext"] == "19"
    past = [dict(own_bad, ts=float(T + 4)), dict(wired_clean, ts=float(T + 10))]
    jp = dh.judge_rtp_records(rec(T + 10), past, "19")[0]
    # A call made TO the cordless is logged under the caller.
    assert (jp["match"], jp["leg"]["ext"], jp["match_rule"]) == ("call", "12", "nearest"), jp
    # ...and the caller's transmit figures say nothing about what the cordless heard.
    assert jp["ledger_tx"] == "unmeasured" and dh.mos_verdict(jp) == "unmeasured", jp
    assert dh.judge_rtp_records(rec(T + 10), past)[0]["ledger_tx"] == "clean"   # time alone

    # Preferring the own leg must not reopen the playback gate. A page dialled
    # from a handset is logged under the DIALLER, so a nearest playback leg of any
    # extension still skips...
    page = [dict(own_bad, loss_tx_pct=0.0, mes_rx=88.0),
            {"ts": float(T + 3), "tag": "page", "ext": "12", "mes_rx": 88.0}]
    jg = dh.judge_rtp_records(rec(T + 3), page, "19")[0]
    assert (jg["match"], jg["leg"]["tag"]) == ("playback", "page"), jg
    # ...and an own playback leg within the slop skips even beside a nearer call.
    deliver = [{"ts": float(T), "tag": "wakeup-deliver", "ext": "19", "mes_rx": 88.1},
               {"ts": float(T + 3), "tag": "operator", "ext": "12", "mes_rx": 88.0}]
    jd = dh.judge_rtp_records(rec(T + 2), deliver, "19")[0]
    assert (jd["match"], jd["leg"]["tag"]) == ("playback", "wakeup-deliver"), jd
    assert dh.judge_rtp_records(rec(T + 2), deliver)[0]["match"] == "call"   # time alone let it in

    # No leg, no rule. A padded configured ext and a numeric ledger ext still match.
    assert dh.judge_rtp_records(rec(T + 2), None, "19")[0]["match_rule"] is None
    jn = dh.judge_rtp_records(rec(T + 2), [dict(own_bad, ext=19), wired_clean], " 19 ")[0]
    assert (jn["leg"]["ext"], jn["match_rule"]) == (19, "own-ext"), jn


def test_the_loop_judges_the_cordless_by_its_own_leg(tmp_path) -> None:
    """Through run(): CORDLESS_EXT has to reach the matcher. A wired phone's clean
    leg one second nearer must not clear the cordless's own impaired leg."""
    end = int(time.time()) - 100
    legs = [_live_leg(end, loss_tx_pct=2.5),                     # the cordless's own leg, impaired
            _live_leg(end + 3, tag="operator", ext="12")]        # a wired phone's leg, clean
    records = {"record0": _handset(end + 2, "2.2")}
    cordless, notes, rows, _ = _drive_cordless(tmp_path, legs, records, cordless_ext="19")
    check("own leg: the cordless's impaired leg corroborates its score",
          any(st == "degraded" for st, _ in cordless))
    check("own leg: the degraded alert fired", any("degraded" in t for t, _ in notes))
    check("own leg: the capture names the rule and the leg",
          [(r["verdict"], r["match_rule"], r["leg"]["ext"]) for r in rows]
          == [("corroborated", "own-ext", "19")])


def _misdial_leg(ts, ext="19"):
    """A 2026-09-15 misdial, as the ledger wrote it: ext 19 dialled a room number
    that does not exist, Congestion() rejected it, no channel was ever created.
    Three of these landed within twenty minutes (12:50:54Z, 13:11:49Z, 13:11:52Z).
    Zero duration, no RTP, no MES in either direction."""
    return {"v": 5, "ts": ts, "source": "dialplan", "tag": "rooms", "ext": ext,
            "dur": 0, "billsec_raw": None, "hcause": 34,
            "rxcount": None, "txcount": None,
            "loss_rx_pct": None, "loss_tx_pct": None,
            "mes_rx": None, "mes_tx": None, "mes_worst": None,
            "rtt_ms": None, "rtt_max_ms": None, "rtt_samples": "none",
            "quality": "unreachable", "notify": False,
            "reasons": ["channel could not be created"]}


def test_a_misdial_cannot_be_the_leg_that_judges_the_cordless() -> None:
    """★ 2026-09-15 — a call that never happened was suppressing a real degrade.

    A zero-duration misdial reaches the ledger like anything else, and the
    matcher only ever asked which leg hung up NEAREST. When one of these landed
    closer to a handset RTP record than the genuine call it belonged to, it won,
    `ledger_tx_judgement` had nothing to read, the verdict came back
    'unmeasured', and a low score that a real leg WOULD have corroborated was
    dropped in silence.

    It is not a hypothetical near-miss: all three live misdials were dialled BY
    THE CORDLESS, so the own-extension preference added the same day would have
    handed them the verdict even where distance did not.
    """
    assert dh.leg_carries_no_measurement(_misdial_leg(0.0)) is True
    T = 60000

    def rec(stop, mos="2.2"):
        return {"r": {"moscq": mos, "stopTimeSecond": str(stop)}}

    genuine = {"ts": float(T), "tag": "rooms", "ext": "19",
               "dur": 18, "loss_tx_pct": 0.0, "mes_rx": 70.0, "quality": "fair"}
    misdial = _misdial_leg(float(T + 10))

    # The record belongs to the genuine leg; the misdial hung up 10 s nearer.
    ledger = [genuine, misdial]
    j = dh.judge_rtp_records(rec(T + 12), ledger, "19")[0]
    check("misdial: the leg that carried audio is the one that judges",
          j["leg"]["ts"] == float(T) and j["leg"]["quality"] == "fair")
    check("misdial: so the low score is corroborated, not swallowed",
          j["ledger_tx"] == "impaired" and dh.mos_verdict(j) == "corroborated")
    check("misdial: ledger order cannot change the answer",
          dh.judge_rtp_records(rec(T + 12), list(reversed(ledger)), "19")[0]
          ["leg"]["ts"] == float(T))
    check("misdial: nor can matching on time alone, with no cordless_ext",
          dh.judge_rtp_records(rec(T + 12), ledger)[0]["leg"]["ts"] == float(T))

    # Without the filter the misdial is genuinely nearer — the precondition this
    # test would be vacuous without.
    check("misdial: ...and it really was the nearer leg",
          dh._nearest_leg(T + 12, ledger)["ts"] == float(T + 10))

    # BOTH halves of "carried no call" have to stand on their own, because the
    # live misdial satisfies both at once and would have hidden either one being
    # dead. `_bs = billsec or 0` in callqos means a leg reaches `unreachable`
    # with billsec ABSENT as readily as with billsec 0, and then `dur` is null.
    for name, variant in (("with no duration field at all", dict(misdial, dur=None)),
                          ("with no quality label", dict(misdial, quality="unknown"))):
        check(f"misdial: a misdial {name} carries nothing too",
              dh.leg_carries_no_measurement(variant) is True)
        check(f"misdial: ...and is filtered out {name}",
              dh.judge_rtp_records(rec(T + 12), [genuine, variant], "19")[0]
              ["leg"]["ts"] == float(T))

    # A misdial is still MATCHED when it is all there is: the record is honestly
    # unmeasured, which is a different claim from being dropped.
    lone = dh.judge_rtp_records(rec(T + 12), [misdial], "19")[0]
    check("misdial: alone, it still matches and reads unmeasured",
          lone["match"] == "call" and dh.mos_verdict(lone) == "unmeasured")

    # ...and the playback gate is untouched. A page is not a measurement of the
    # link, but it IS the reason a handset score must be skipped, so the filter
    # must never drop one in favour of a call further away.
    page = [{"ts": float(T + 10), "tag": "page", "ext": "12", "dur": 0,
             "mes_rx": None, "quality": "unreachable"},
            dict(genuine)]
    check("misdial: a playback leg is never filtered out of the way",
          dh.judge_rtp_records(rec(T + 12), page, "19")[0]["match"] == "playback")

    # The narrow edge that keeps the 13:00:31Z operator leg working: a REAL call
    # Asterisk could not score is a measurement that came back empty, not a call
    # that never happened. It stays eligible and stays 'unmeasured'.
    unscored = {"ts": float(T + 10), "tag": "operator", "ext": "19",
                "dur": 18, "loss_tx_pct": 0.0, "mes_rx": 0.0, "quality": "unknown"}
    check("misdial: an answered leg Asterisk could not score is still a leg",
          dh.leg_carries_no_measurement(unscored) is False)
    ju = dh.judge_rtp_records(rec(T + 12), [genuine, unscored], "19")[0]
    check("misdial: ...and it still wins on distance, as it always did",
          ju["leg"]["ts"] == float(T + 10) and dh.mos_verdict(ju) == "unmeasured")


# ── v0.119.0: the 2026-11-12 outage ──────────────────────────────────────────
#
# The host moved to a new address at 18:28 MST and every phone was unregistered
# from 18:31:04. cordless_health read 'ok' throughout: nothing in it reads SIP
# registration, and its LAN and admin API still answered. The gateway alert
# said the GXW "likely lost power or its uplink", with the cordless down too.

_HEALTHY_SNAP = {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
                 "wifi_connected": True, "wifi_signal": 4}
_PAST_GRACE = 360          # GATEWAY_STARTUP_GRACE_S, pinned as a literal


def test_an_unregistered_cordless_is_critical_after_the_startup_grace() -> None:
    check("B: the grace is the gateway's, 360 s", dh.GATEWAY_STARTUP_GRACE_S == _PAST_GRACE)
    snap = {**_HEALTHY_SNAP, "sip_registered": False}
    lvl, why = dh.classify_cordless(snap, TH, uptime_s=_PAST_GRACE)
    check("B: LAN and API fine but not registered -> critical", lvl == "critical")
    check("B: ...saying it cannot ring",
          why and "not registered with Switchboard" in why[0] and "cannot ring" in why[0])
    lvl, why = dh.classify_cordless(snap, TH, uptime_s=_PAST_GRACE - 1)
    check("B: inside the grace it is still re-registering -> nothing raised",
          lvl == "ok" and why == [])
    check("B: no uptime given keeps the strict reading",
          dh.classify_cordless(snap, TH)[0] == "critical")
    for reg in (True, None):
        lvl, why = dh.classify_cordless({**_HEALTHY_SNAP, "sip_registered": reg}, TH,
                                        uptime_s=_PAST_GRACE)
        check(f"B: registration {reg} -> ok (unknown never raises)", lvl == "ok" and why == [])
    lvl, why = dh.classify_cordless({**_HEALTHY_SNAP, "battery_pct": 25, "charging": False,
                                     "sip_registered": False}, TH, uptime_s=_PAST_GRACE)
    check("B: with a degraded reason beside it, still critical, both named",
          lvl == "critical" and len(why) == 2 and "low" in why[1])
    lvl, why = dh.classify_cordless({"reachable": False, "api_ok": False, "sip_registered": False},
                                    TH, uptime_s=_PAST_GRACE)
    check("B: unreachable AND unregistered names both, unreachable first",
          lvl == "critical" and "offline" in why[0] and "not registered" in why[1])


def test_a_cordless_that_was_not_probed_is_judged_on_registration_alone() -> None:
    """With cordless_ip blank (the default) and no contact_ip (an unregistered
    handset publishes none), there is nothing to probe. Its LAN state is then
    unknown, not 'unreachable'."""
    skipped = {"reachable": None, "api_ok": False}
    lvl, why = dh.classify_cordless({**skipped, "sip_registered": True}, TH, uptime_s=_PAST_GRACE)
    check("B: not probed, registered -> ok, no 'unreachable', no API reason",
          lvl == "ok" and why == [])
    lvl, why = dh.classify_cordless({**skipped, "sip_registered": False}, TH, uptime_s=_PAST_GRACE)
    check("B: not probed, unregistered -> critical on registration alone",
          lvl == "critical" and len(why) == 1 and "not registered" in why[0])
    check("B: a probed handset that answers nothing is still 'unreachable'",
          "offline" in dh.classify_cordless({"reachable": False, "api_ok": False}, TH)[1][0])


def test_the_cordless_registration_is_read_off_the_rollup() -> None:
    reg = dh.cordless_registration
    base = {"unreachable_exts": ["13", "19", "20"], "offline_exts": ["19", "20"],
            "never_registered_exts": ["20"], "other_rtt_ms": None}
    check("B: in offline_exts -> not registered", reg(base, "19") is False)
    check("B: unreachable but not offline -> registered (qualify failing)",
          reg({**base, "offline_exts": ["20"]}, "19") is True)
    check("B: reachable with an RTT -> registered",
          reg({"unreachable_exts": [], "offline_exts": [], "other_rtt_ms": {"19": 9.1}}, "19") is True)
    check("B: not mentioned at all -> unknown",
          reg({"unreachable_exts": [], "offline_exts": [], "other_rtt_ms": None}, "19") is None)
    check("B: a never-registered extension -> unknown, even though offline", reg(base, "20") is None)
    check("B: no rollup -> unknown", reg(None, "19") is None)
    check("B: no cordless_ext -> unknown", reg(base, "") is None)
    down = dh.cordless_down_in
    check("C: the cordless offline is down", down(base, "19") is True)
    check("C: unreachable but registered is down too", down({**base, "offline_exts": []}, "19"))
    check("C: a never-registered extension is not", down(base, "20") is False)
    check("C: up, or nothing to judge, is not",
          down({"unreachable_exts": [], "offline_exts": []}, "19") is False
          and down(None, "19") is False and down(base, "") is False)


def test_the_gateway_critical_names_the_host_when_the_cordless_dropped_too() -> None:
    gw = list(_GW)
    lvl, why = dh.classify_gateway(gw, gw, uptime_s=_PAST_GRACE, cordless_dropped_too=True)
    check("C: every port and the cordless down -> critical, naming the host or network",
          lvl == "critical" and "Switchboard host or the network" in why[0]
          and "not the GXW gateway" in why[0] and "lost power" not in why[0])
    lvl, why = dh.classify_gateway(gw, gw, uptime_s=_PAST_GRACE)
    check("C: every port down, cordless up -> the gateway wording",
          lvl == "critical" and "GXW" in why[0] and "lost power" in why[0])
    check("C: 'ports down', not 'unregistered' (the list holds unreachable ports too)",
          "8 gateway ports down" in why[0] and "unregistered" not in why[0])
    lvl, why = dh.classify_gateway(["11", "12"], gw, uptime_s=_PAST_GRACE, cordless_dropped_too=True)
    check("C: a partial outage is unchanged by the cordless",
          lvl == "degraded" and "2 of 8" in why[0])
    lvl, why = dh.classify_gateway(gw, gw, uptime_s=30, cordless_dropped_too=True)
    check("C: inside the grace it is still the re-registering wording",
          lvl == "degraded" and "re-registers" in why[0])


def test_only_a_poor_call_can_lapse_every_other_clear_is_a_recovery() -> None:
    fresh = dh.clear_is_fresh
    mos = [f"{dh.MOS_REASON} (MOS 2.2, 129s ago)"]
    check("B: a poor call that aged out, no newer call -> a lapse",
          fresh(mos, 1000.0, 1000.0) is False)
    check("B: a poor call followed by a newer call -> fresh", fresh(mos, 1500.0, 1000.0) is True)
    check("B: a poor call with no call end at all -> a lapse", fresh(mos, None, None) is False)
    for r in (dh.UNREGISTERED_REASON, "cordless unreachable (alarm/announce endpoint offline)",
              "battery 10% and discharging (below 15% — endpoint will drop)",
              "Wi-Fi disconnected", "Wi-Fi signal weak (1/5)"):
        check(f"B: a clear of {r[:24]!r} is fresh, with no call at all", fresh([r], None, None))
    check("B: a poor call beside a re-measured reason -> fresh",
          fresh(mos + ["Wi-Fi disconnected"], 1000.0, 1000.0) is True)
    check("B: the MOS reason the classifier gives starts with MOS_REASON",
          dh.classify_cordless({**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": 30,
                                "last_mos_ledger_tx": "impaired"}, TH)[1][0]
          .startswith(dh.MOS_REASON))


def test_the_cordless_sensor_carries_its_registration() -> None:
    calls = []

    class _FakeHA:
        @staticmethod
        def set_state(eid, state, attrs=None):
            calls.append((eid, state, attrs or {}))
            return True
    sys.modules["ha_client"] = _FakeHA
    try:
        dh._publish_cordless("critical", [dh.UNREGISTERED_REASON],
                             {"reachable": None, "api_ok": False, "sip_registered": False})
        dh._publish_cordless("ok", [], {**_HEALTHY_SNAP, "sip_registered": True})
        dh._publish_cordless("ok", [], dict(_HEALTHY_SNAP))
    finally:
        sys.modules.pop("ha_client", None)
    (_e1, _s1, a1), (_e2, _s2, a2), (_e3, _s3, a3) = calls
    check("B: sip_registered published as False", a1["sip_registered"] is False)
    check("B: not probed -> reachable is null, not False", a1["reachable"] is None)
    check("B: registered and probed", a2["sip_registered"] is True and a2["reachable"] is True)
    check("B: unknown registration is published as null", "sip_registered" in a3
          and a3["sip_registered"] is None)
    check("B: one sensor, no new entity",
          {e for e, _s, _a in calls} == {"sensor.switchboard_cordless_health"})


def _reg_rollup(offline_19, ports_down=False, stale=False):
    """A link-health rollup at each cycle: ext 19 offline or up, the gateway's
    ports up or all down, measured 5 s before the read but not before this
    process started (the first, in the start's own second), or long ago. Nine
    phones have ever registered, as on the live plant (ext 20 never has)."""
    def at(cycle, clk):
        off = offline_19(cycle) if callable(offline_19) else offline_19
        down = list(_GW) if (ports_down(cycle) if callable(ports_down) else ports_down) else []
        is_stale = stale(cycle) if callable(stale) else stale
        return {"measured_at": _iso(clk.time() - 5000 if is_stale
                                    else max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": 300,
                "unreachable_exts": down + (["19"] if off else []) + ["20"],
                "offline_exts": down + (["19"] if off else []) + ["20"],
                "never_registered_exts": ["20"], "expected": 9,
                "other_rtt_ms": None if off else {"19": 9.1}}
    return at


def test_the_real_loop_raises_and_clears_an_unregistered_cordless() -> None:
    """Through run(), with nothing to probe (cordless_ip blank, no contact_ip):
    the registration-only path publishes, alerts on the second unregistered
    sample read after the grace (each read here is a new sample), and reports
    the re-registration as a recovery, not a lapse."""
    sets, notes = _drive_loop(_reg_rollup(lambda c: c < 4), cycles=6, interval=200,
                              env={"CORDLESS_EXT": "19"})
    cl = [(st, a) for e, st, a in sets if e == "sensor.switchboard_cordless_health"]
    check("loop B: the cordless is published every cycle with nothing to probe", len(cl) == 6)
    check("loop B: inside the grace, ok; one sample past it, still ok; two, critical; back, ok",
          [st for st, _a in cl] == ["ok", "ok", "ok", "critical", "ok", "ok"])
    check("loop B: sip_registered tracks the rollup",
          [a.get("sip_registered") for _st, a in cl] == [False] * 4 + [True] * 2)
    check("loop B: LAN reachability is unknown, not False",
          all(a.get("reachable") is None for _st, a in cl))
    cordless_notes = [(t, m) for t, m in notes if "cordless" in t]
    check("loop B: one CRITICAL, then a recovery",
          [t for t, _m in cordless_notes] == ["Switchboard: cordless CRITICAL",
                                             "Switchboard: cordless OK"])
    check("loop B: the alert says it cannot ring",
          cordless_notes and "not registered with Switchboard" in cordless_notes[0][1])
    check("loop B: the recovery is 'back to normal', not 'alert lapsed'",
          len(cordless_notes) == 2 and "back to normal" in cordless_notes[1][1])


def test_the_real_loop_raises_nothing_for_the_cordless_without_a_rollup() -> None:
    sets, notes = _drive_loop(lambda c, clk: None, cycles=4, interval=200,
                              env={"CORDLESS_EXT": "19"})
    check("loop B: no rollup and nothing to probe -> no cordless publish",
          not any(e == "sensor.switchboard_cordless_health" for e, _s, _a in sets))
    stale_sets, stale_notes = _drive_loop(_reg_rollup(True, stale=True), cycles=4, interval=200,
                                          env={"CORDLESS_EXT": "19"})
    check("loop B: a stale rollup saying offline raises nothing",
          stale_notes == [] and notes == []
          and not any(e == "sensor.switchboard_cordless_health" for e, _s, _a in stale_sets))

    def malformed(cycle, clk):
        return {"measured_at": _iso(max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": 300, "unreachable_exts": [], "offline_exts": 5}
    bad_sets, bad_notes = _drive_loop(malformed, cycles=3, interval=200,
                                      env={"CORDLESS_EXT": "19"})
    gw = [st for e, st, _a in bad_sets if e == "sensor.switchboard_gateway_health"]
    check("loop B: a malformed rollup reads as none: the loop runs on, gateway unknown",
          gw == ["unknown"] * 3 and bad_notes == [])


def test_unknown_registration_neither_clears_nor_raises_a_registration_alert() -> None:
    """The LAN probe alone cannot say the cordless can ring again: while the
    rollup is unusable an outstanding registration alert is held."""
    def probe(ip, pw, pin, cordless_ext="", **_kw):
        return dict(_HEALTHY_SNAP)

    def drive(cycles):
        sets, notes = _drive_loop(_reg_rollup(lambda c: c < 4, stale=lambda c: c in (4, 5)),
                                  cycles=cycles, interval=200, probe=probe,
                                  env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
        cl = [(st, a) for e, st, a in sets if e == "sensor.switchboard_cordless_health"]
        return cl, notes, [t for t, _m in notes if "cordless" in t]
    # Cycles 2-3 unregistered past the grace, 4-5 no usable rollup, 6 registered.
    cl, _notes, blind = drive(6)
    check("hold: precondition — the probe ran every cycle", len(cl) == 6)
    check("hold: unknown registration publishes as null", cl[4][1].get("sip_registered") is None)
    check("hold: precondition — the LAN probe alone reads ok while blind",
          [st for st, _a in cl][4:] == ["ok", "ok"])
    check("hold: no recovery while registration is unknown",
          blind == ["Switchboard: cordless CRITICAL"])
    _cl, notes, titles = drive(7)
    check("hold: the recovery comes once the rollup shows it registered",
          titles == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"])
    ok_note = [m for t, m in notes if t == "Switchboard: cordless OK"]
    check("hold: the recovery is a recovery", ok_note and "back to normal" in ok_note[0])


def test_a_blind_cycle_neither_unlocks_a_false_all_clear_nor_counts_toward_an_alert() -> None:
    """The hold's own guard: a blind cycle whose LAN probe is unhealthy must
    not replace the registration reason it is holding, or the next blind,
    healthy cycle has nothing to hold and posts 'Cordless recovered — back to
    normal' while registration is still unknown."""
    env = {"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"}
    calls = {"n": 0}

    def probe(ip, pw, pin, cordless_ext="", **_kw):
        c = calls["n"]
        calls["n"] += 1
        return {"reachable": False, "api_ok": False} if c == 4 else dict(_HEALTHY_SNAP)
    # Cycles 2-3 unregistered past the grace (the CRITICAL); 4 blind with the
    # handset unreachable on the LAN; 5 blind and healthy.
    sets, notes = _drive_loop(_reg_rollup(lambda c: c < 4, stale=lambda c: c in (4, 5)),
                              cycles=6, interval=200, probe=probe, env=env)
    cl = [st for e, st, _a in sets if e == "sensor.switchboard_cordless_health"]
    check("hold: precondition — the blind cycle read critical on the LAN probe",
          cl[4] == "critical" and cl[5] == "ok")
    check("hold: no all-clear while registration is unknown",
          [t for t, _m in notes if "cordless" in t] == ["Switchboard: cordless CRITICAL"])
    # Unregistered in the samples of cycles 2 and 4 (past the grace) with a
    # blind cycle 3 between: two unregistered samples, but not consecutive ones.
    blind = _reg_rollup(lambda c: c in (2, 4), stale=lambda c: c == 3)
    _s, notes = _drive_loop(blind, cycles=5, interval=200,
                            probe=lambda *a, **k: dict(_HEALTHY_SNAP), env=env)
    check("hold: a blind cycle before the alert resets the count",
          [t for t, _m in notes if "cordless" in t] == [])
    _s, notes = _drive_loop(_reg_rollup(lambda c: c in (2, 4)), cycles=5, interval=200,
                            probe=lambda *a, **k: dict(_HEALTHY_SNAP), env=env)
    check("hold: a registered sample between resets it too",
          [t for t, _m in notes if "cordless" in t] == [])
    _s, notes = _drive_loop(_reg_rollup(lambda c: c in (2, 4, 5), stale=lambda c: c == 3),
                            cycles=6, interval=200,
                            probe=lambda *a, **k: dict(_HEALTHY_SNAP), env=env)
    check("hold: control — two fresh samples in a row after the blind cycle raise it",
          [t for t, _m in notes if "cordless" in t] == ["Switchboard: cordless CRITICAL"])


def test_the_registration_count_is_by_distinct_rollup_sample() -> None:
    note, MIN = dh.note_registration, dh.REGISTRATION_MIN_SAMPLES
    check("count: two samples", MIN == 2)
    st = {}
    check("count: the first unregistered sample counts one", note(st, False, 1000.0) == 1)
    check("count: the same sample read again does not count again",
          note(st, False, 1000.0) == 1 and note(st, False, 1000.0) == 1)
    check("count: the next sample counts two", note(st, False, 1300.0) == 2)
    check("count: a registered sample resets it", note(st, True, 1600.0) == 0)
    check("count: ...and a later loss starts again from one", note(st, False, 1900.0) == 1)
    check("count: unknown below the minimum resets it",
          note(st, None, None) == 0 and note(st, False, 2200.0) == 1)
    st = {}
    note(st, False, 1000.0)
    note(st, False, 1300.0)
    check("count: unknown at the minimum keeps it (the alert is held)",
          note(st, None, None) == 2 and note(st, False, 1300.0) == 2)
    check("count: the sample after the blind cycle counts on", note(st, False, 1600.0) == 3)
    st = {}
    check("count: a rollup with no stamp never counts",
          note(st, False, None) == 0 and note(st, False, None) == 0)
    st = {}
    check("count: ...nor after a stamped one",
          note(st, False, 1000.0) == 1 and note(st, False, None) == 1)
    snap = {**_HEALTHY_SNAP, "sip_registered": False}
    check("count: one sample is not enough for the critical",
          dh.classify_cordless({**snap, "sip_unregistered_samples": 1}, TH,
                               uptime_s=_PAST_GRACE) == ("ok", []))
    check("count: two are",
          dh.classify_cordless({**snap, "sip_unregistered_samples": 2}, TH,
                               uptime_s=_PAST_GRACE)[0] == "critical")
    check("count: one sample beside an unreachable LAN names only the LAN",
          dh.classify_cordless({"reachable": False, "api_ok": False, "sip_registered": False,
                                "sip_unregistered_samples": 1}, TH, uptime_s=_PAST_GRACE)
          == ("critical", ["cordless unreachable (alarm/announce endpoint offline)"]))


def _sampled_rollup(offline_in, period=300, stale=None):
    """rtpmon's rollup as Home Assistant holds it: sample k is measured `period`
    seconds after sample k - 1 (sample 0 in this process's start second) and
    stays until the next, so a 120 s poller reads most samples two or three
    times. `offline_in(k)`: ext 19 unregistered in sample k. `stale(cycle)`: no
    usable rollup on that read."""
    def at(cycle, clk):
        k = int((clk.time() - clk.start_wall) // period)
        off = offline_in(k)
        is_stale = stale(cycle) if stale else False
        return {"measured_at": _iso(clk.start_wall + period * k - (5000 if is_stale else 0)),
                "poll_interval_s": period,
                "unreachable_exts": (["19"] if off else []) + ["20"],
                "offline_exts": (["19"] if off else []) + ["20"],
                "never_registered_exts": ["20"], "expected": 9,
                "other_rtt_ms": None if off else {"19": 9.1}}
    return at


def _cordless_at_cadence(offline_in, cycles, stale=None, probed=False):
    """The real loop at the default 120 s against a 300 s rollup: the
    cordless's published states, its sip_registered attribute, and its
    notification titles and texts. `probed`: a handset with an IP whose LAN
    probe always reads healthy, so the cordless is published on a blind read."""
    env = {"CORDLESS_EXT": "19"}
    if probed:
        env["CORDLESS_IP"] = "192.0.2.1"
    sets, notes = _drive_loop(_sampled_rollup(offline_in, stale=stale), cycles=cycles,
                              interval=120, env=env,
                              probe=(lambda *a, **k: dict(_HEALTHY_SNAP)) if probed else None)
    cl = [(st, a) for e, st, a in sets if e == "sensor.switchboard_cordless_health"]
    return ([st for st, _a in cl], [a.get("sip_registered") for _st, a in cl],
            [(t, m) for t, m in notes if "cordless" in t])


def test_a_handset_rebooting_inside_one_sample_raises_nothing() -> None:
    """A WP826 firmware auto-upgrade reboots it at 01:00 for two to four
    minutes. One 300 s sample catches it; this poller reads that sample two or
    three times, and two of its own cycles used to make the CRITICAL."""
    # Reads at 0, 120, ... s; sample k covers [300k, 300k + 300). Sample 2 is
    # read at 600, 720 and 840 s, all past the 360 s grace.
    states, reg, notes = _cordless_at_cadence(lambda k: k == 2, cycles=10)
    check("reboot: precondition — the unregistered sample was read three times",
          reg.count(False) == 3)
    check("reboot: nothing is raised", notes == [])
    check("reboot: the sensor stays ok throughout, with the rollup's reading beside it",
          states == ["ok"] * 10 and reg[5:8] == [False, False, False])


def test_a_registration_lost_on_two_samples_is_critical_until_a_fresh_one_clears_it() -> None:
    states, _reg, notes = _cordless_at_cadence(lambda k: k in (2, 3), cycles=11)
    check("two samples: critical from the first read of the second sample (960 s), "
          "and back with the next sample (1200 s)",
          states == ["ok"] * 8 + ["critical", "critical", "ok"])
    check("two samples: one CRITICAL, then a recovery",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"])
    check("two samples: the recovery is a recovery",
          len(notes) == 2 and "back to normal" in notes[1][1])
    _s, _r, early = _cordless_at_cadence(lambda k: k in (2, 3), cycles=9)
    check("two samples: the CRITICAL goes out on that first read, not a cycle later",
          [t for t, _m in early] == ["Switchboard: cordless CRITICAL"])
    # Unregistered from the start: inside the 360 s grace nothing counts, so the
    # two samples are the ones read after it (300 s at 360 s, 600 s at 600 s).
    states, _reg, notes = _cordless_at_cadence(lambda k: True, cycles=7)
    check("grace: nothing counts inside it; the second sample read after it is critical",
          states == ["ok"] * 5 + ["critical", "critical"]
          and [t for t, _m in notes] == ["Switchboard: cordless CRITICAL"])
    # A blind read while the alert is out holds it, though the LAN probe alone
    # reads ok, and re-reading the sample that raised it does not clear it.
    states, reg, notes = _cordless_at_cadence(lambda k: k in (2, 3), cycles=11,
                                              stale=lambda c: c == 9, probed=True)
    check("hold: precondition — the blind read published ok off the LAN probe",
          reg[9] is None and states[9] == "ok")
    check("hold: a blind read neither clears nor repeats the alert",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"]
          and states[8] == "critical" and states[10] == "ok")
    states, _reg, notes = _cordless_at_cadence(lambda k: k in (2, 3, 4), cycles=11,
                                               stale=lambda c: c == 9, probed=True)
    check("hold: still unregistered after the blind read -> still critical, no recovery",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL"] and states[10] == "critical")


def test_only_a_registration_loss_skips_the_two_cycle_gate() -> None:
    """The registration CRITICAL has its own gate (two samples); every other
    reason still needs two consecutive cycles, as before."""
    def flaky(bad):
        calls = {"n": 0}

        def probe(ip, pw, pin, cordless_ext="", **_kw):
            c = calls["n"]
            calls["n"] += 1
            return {"reachable": False, "api_ok": False} if c in bad else dict(_HEALTHY_SNAP)
        return probe
    env = {"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"}
    for bad, want in (({6}, []), ({6, 7}, ["Switchboard: cordless CRITICAL",
                                            "Switchboard: cordless OK"])):
        _s, notes = _drive_loop(_sampled_rollup(lambda k: False), cycles=9, interval=120,
                                probe=flaky(bad), env=env)
        check(f"gate: unreachable on the LAN for {len(bad)} cycle(s) -> "
              f"{'an alert' if want else 'nothing'}",
              [t for t, _m in notes if "cordless" in t] == want)


def _gateway_critical(offline_19, ports_down, cycles, stale=False):
    """The real loop at 200 s a cycle (a fresh rollup each read, rtpmon's
    interval 300 s): the gateway CRITICAL texts, and the gateway sensor's
    reasons on the last cycle."""
    sets, notes = _drive_loop(_reg_rollup(offline_19, ports_down=ports_down, stale=stale),
                              cycles=cycles, interval=200, env={"CORDLESS_EXT": "19"})
    gw = [st_a for e, *st_a in sets if e == "sensor.switchboard_gateway_health"]
    return ([m for t, m in notes if t == "Switchboard: gxw gateway CRITICAL"],
            gw[-1][1].get("reasons") if gw else None)


def test_the_real_loop_names_the_host_when_the_ports_and_the_cordless_drop() -> None:
    gw, _r = _gateway_critical(lambda c: c >= 1, lambda c: c >= 1, cycles=5)
    check("loop C: one gateway CRITICAL", len(gw) == 1)
    check("loop C: it names the host or the network, not a gateway power loss",
          gw and "Switchboard host or the network" in gw[0] and "lost power" not in gw[0])
    gw2, _r = _gateway_critical(False, lambda c: c >= 1, cycles=5)
    check("loop C: the cordless up -> the gateway wording",
          len(gw2) == 1 and "GXW gateway likely lost power" in gw2[0])


def test_the_gateway_critical_names_the_host_only_for_a_cordless_that_dropped_with_the_ports() -> None:
    """The cordless merely down in the same rollup was enough: one asleep (or
    with a dead battery) half an hour before the gateway lost power made the
    gateway CRITICAL say "not the GXW gateway"."""
    host = lambda m: "Switchboard host or the network" in m and "not the GXW gateway" in m  # noqa: E731
    gw, _r = _gateway_critical(lambda c: c >= 1, lambda c: c >= 6, cycles=9)
    check("cause 10: a cordless down 1000 s before the ports -> the gateway wording",
          len(gw) == 1 and "GXW gateway likely lost power" in gw[0] and not host(gw[0]))
    gw, _r = _gateway_critical(lambda c: c >= 2, lambda c: c >= 1, cycles=5)
    check("cause: the cordless one rollup after the ports still dropped with them",
          len(gw) == 1 and host(gw[0]))
    gw, _r = _gateway_critical(True, True, cycles=5)
    check("cause: both already down at the first reading -> the gateway wording",
          len(gw) == 1 and not host(gw[0]))
    gw, _r = _gateway_critical(lambda c: c >= 2, lambda c: c >= 2, cycles=6,
                               stale=lambda c: c == 1)
    check("cause: both first seen down after a blind cycle -> the gateway wording",
          len(gw) == 1 and not host(gw[0]))
    gw, reasons = _gateway_critical(lambda c: c >= 6, lambda c: c >= 1, cycles=9)
    check("cause: a cordless that drops long after the ports leaves the alert as it was",
          len(gw) == 1 and not host(gw[0]))
    check("cause: ...and the sensor's reasons do not turn to the host later",
          reasons and "GXW gateway likely lost power" in reasons[0])
    # Two ports down for a while (handsets unplugged), then the rest of the
    # ports and the cordless at once: the ports' run starts when the LAST one
    # drops, which is when the gateway reads all-down.
    together = _reg_rollup(lambda c: c >= 5, ports_down=lambda c: c >= 5)

    def two_first(cycle, clk):
        attrs = together(cycle, clk)
        if 1 <= cycle < 5:
            for key in ("unreachable_exts", "offline_exts"):
                attrs[key] = ["11", "12"] + attrs[key]
        return attrs
    _sets, notes = _drive_loop(two_first, cycles=8, interval=200, env={"CORDLESS_EXT": "19"})
    gw = [m for t, m in notes if t == "Switchboard: gxw gateway CRITICAL"]
    check("cause: two ports down earlier, then the rest with the cordless -> the host",
          len(gw) == 1 and host(gw[0]))
    run, other = {}, {}
    dh.note_down_run(run, True, 1000.0)
    check("runs: a run in progress at the first reading has no start",
          run.get("since") is None)
    dh.note_down_run(run, False, 1300.0)
    dh.note_down_run(run, True, 1600.0)
    dh.note_down_run(run, True, 1900.0)
    check("runs: seen up, then down -> the first down rollup's time", run["since"] == 1600.0)
    dh.note_down_run(other, False, 1300.0)
    dh.note_down_run(other, True, 2050.0)
    # The ports' all-down run here is also the fleet outage's (the third run).
    check("runs: the cordless 450 s after the ports is one rollup (300 s) with jitter",
          dh.dropped_together(other, run, run, 300.0))
    check("runs: ...450 s before them is not", not dh.dropped_together(run, other, other, 300.0))
    dh.note_down_run(other, False, 2100.0)
    dh.note_down_run(other, True, 2200.0)
    check("runs: 600 s apart is two rollups", not dh.dropped_together(other, run, run, 300.0))
    blind = {}
    dh.note_down_run(blind, False, 1000.0)
    dh.note_down_run(blind, None, 0.0)
    dh.note_down_run(blind, True, 1600.0)
    check("runs: a blind cycle between up and down hides the start", blind.get("since") is None)
    check("runs: the rollup's stamp is read as an epoch",
          dh.rollup_measured_at({"measured_at": _iso(1_760_000_000)}) == 1_760_000_000.0
          and dh.rollup_measured_at({}) is None
          and dh.rollup_measured_at({"measured_at": "not a time"}) is None)


# --------------------------------------------------------------------------- #
# v0.119.0 review, round 2: no "recovered" off a cycle that cannot say the
# cordless can ring, and one cause rule for devhealth and rtpmon.
# --------------------------------------------------------------------------- #
_POOR_CALL = {**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": 30,
              "last_mos_ledger_tx": "impaired"}


def _phased_cordless(phases, interval=200, period=None, cycles=None):
    """The real loop with cordless_ip blank (the default) and ext 19's IP
    followed from the contact_ip rtpmon publishes for it, which an unregistered
    handset does not have. Each read is a fresh rollup sample, unless `period`
    (rtpmon's) is given: then sample k is measured `period` seconds after
    sample k - 1 and read by every cycle until the next, phases[k] is that
    sample's, and `cycles` cycles run. phases[c]:
      up       registered, LAN and API healthy;
      unreach  registered but failing its qualify (an 'Unavail' contact), and
               its LAN probe answers nothing;
      badcall  registered, a corroborated poor recent call;
      offline  unregistered: no contact_ip, so nothing to probe.
    Returns the cordless's (state, attrs) publishes per cycle (None for a
    cycle that published nothing) and its notifications."""
    clk = _Clock()
    cycles = cycles or len(phases)

    def sample():
        # The loop's clock moves only in its sleep, by `interval`.
        since = clk.mono - clk.start_mono
        return int(since // period) if period else int(round(since / interval))

    def phase():
        return phases[min(sample(), len(phases) - 1)]

    def rollup(_cycle, _clk):
        p = phase()
        down = p in ("offline", "unreach")
        return {"measured_at": _iso(clk.start_wall + period * sample() if period
                                    else max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": period or 300,
                "unreachable_exts": ["19"] if down else [],
                "offline_exts": ["19"] if p == "offline" else [],
                "never_registered_exts": [],
                "other_rtt_ms": {} if down else {"19": 9.1}}

    def probe(ip, pw, pin, cordless_ext="", **_kw):
        p = phase()
        if p == "unreach":
            return {"reachable": False, "api_ok": False}
        return dict(_POOR_CALL if p == "badcall" else _HEALTHY_SNAP)

    def contact(_cycle, _clk):
        return None if phase() == "offline" else "192.0.2.19"
    sets, notes = _drive_loop(rollup, cycles=cycles, interval=interval, clock=clk,
                              probe=probe, contact_at=contact,
                              env={"CORDLESS_EXT": "19"})
    # The gateway is published once at the end of every cycle, after the
    # cordless.
    per_cycle: list = [None] * cycles
    cycle = 0
    for e, st, a in sets:
        if e == "sensor.switchboard_cordless_health":
            per_cycle[cycle] = (st, a)
        elif e == "sensor.switchboard_gateway_health":
            cycle += 1
    return per_cycle, [(t, m) for t, m in notes if "cordless" in t]


def test_an_open_cordless_alert_is_not_cleared_by_a_cycle_with_nothing_probed() -> None:
    """cordless_ip blank, cordless_ext 19. The handset goes off the LAN (the
    probe of its last contact_ip fails twice: CRITICAL 'unreachable'), then
    unregisters. With no contact_ip there is nothing to probe, and one
    unregistered sample is below the registration gate, so the cycle read
    'ok' and posted "Cordless recovered — back to normal" between two
    CRITICALs for one continuous outage."""
    per, notes = _phased_cordless(["up", "up", "unreach", "unreach", "offline", "offline", "up"])
    check("nothing probed: precondition — the 'unreachable' CRITICAL at cycle 3",
          notes[:1] and notes[0][0] == "Switchboard: cordless CRITICAL"
          and "unreachable" in notes[0][1])
    check("nothing probed: one alert, then one recovery once it is registered again",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"])
    check("nothing probed: the cycle that probed nothing publishes the alert, not an 'ok'",
          _held(per[4], "critical", "unreachable"))
    check("nothing probed: the second unregistered sample reads critical, the return ok",
          per[5] and per[5][0] == "critical" and per[6] and per[6][0] == "ok")
    # A poor-call 'degraded' alert open when the handset unregisters: its
    # lapse is not reported off a cycle that measured nothing.
    per, notes = _phased_cordless(["up", "badcall", "badcall", "badcall", "offline", "offline",
                                   "up"])
    check("nothing probed: an open poor-call alert does not 'lapse', it escalates",
          [t for t, _m in notes] == ["Switchboard: cordless degraded",
                                     "Switchboard: cordless CRITICAL",
                                     "Switchboard: cordless OK"])
    check("nothing probed: ...to the registration reason", "not registered" in notes[1][1])
    check("nothing probed: the cycle between keeps the poor-call alert on the sensor",
          _held(per[4], "degraded", dh.MOS_REASON))
    # The registration CRITICAL, then a sample with the handset registered but
    # failing its qualify (the count restarts, the LAN keeps the alert open),
    # then unregistered again on one sample.
    per, notes = _phased_cordless(["up", "up", "offline", "offline", "unreach", "offline",
                                   "up"])
    check("nothing probed: an 'Unavail' sample between does not unlock a false recovery",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"]
          and _held(per[5], "critical", "unreachable") and per[6] and per[6][0] == "ok")
    # The 'unreachable' CRITICAL, then a cycle that reads only a poor call
    # (degraded, below the alert, so nothing is sent), then one unregistered
    # sample: the sensor keeps what it last read, not the alert's level.
    per, notes = _phased_cordless(["up", "unreach", "unreach", "badcall", "offline", "offline",
                                   "up"])
    check("nothing probed: precondition — one CRITICAL and its recovery",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"]
          and per[3] and per[3][0] == "degraded")
    check("nothing probed: the held cycle keeps the last unhealthy cycle's level and reason",
          _held(per[4], "degraded", dh.MOS_REASON))


def _held(published, level, reason):
    """A cycle that held an open alert with nothing to probe: the last judged
    level and reason stay on the sensor, beside that cycle's own readings, the
    handset unregistered and not probed."""
    if not published:
        return False
    state, attrs = published
    return (state == level and any(reason in r for r in attrs.get("reasons") or [])
            and attrs.get("sip_registered") is False and attrs.get("reachable") is None)


def test_a_held_cycle_with_nothing_probed_publishes_what_it_read() -> None:
    """A held cycle with nothing to probe published nothing, so for up to one
    sample the sensor kept sip_registered true, and reachable false from a
    probe of an address the unregistered handset no longer had, while the
    rollup had it offline. At the default cadence (120 s against a 300 s
    rollup): the handset fails its qualify and its probe on sample 2, which
    raises 'unreachable', and is unregistered from sample 3."""
    per, notes = _phased_cordless(["up", "up", "unreach", "offline"], interval=120,
                                  period=300, cycles=12)
    check("held: precondition — one CRITICAL, 'unreachable'",
          [t for t, _m in notes] == ["Switchboard: cordless CRITICAL"]
          and "unreachable" in notes[0][1])
    check("held: precondition — the CRITICAL was read registered and unreachable",
          per[7] and per[7][0] == "critical" and per[7][1].get("sip_registered") is True
          and per[7][1].get("reachable") is False)
    check("held: both reads of the first unregistered sample publish it, under the alert",
          _held(per[8], "critical", "unreachable") and _held(per[9], "critical", "unreachable"))
    check("held: ...each with a fresh stamp", per[9][1].get("measured_at")
          and per[9][1].get("measured_at") != per[8][1].get("measured_at"))
    check("held: the second sample reads critical on the registration reason",
          _held(per[10], "critical", "not registered"))


def test_an_open_cordless_alert_is_not_cleared_while_the_rollup_has_it_unregistered() -> None:
    """The 11-07 shape with the LAN probe: the handset's Wi-Fi rides a
    rebooting router, two failed probes raise 'unreachable', and the rollup
    sample in between shows it unregistered. The LAN answering again on the
    next cycle is no evidence that it can ring: the clear waits for a sample
    that shows it registered."""
    calls = {"n": 0}

    def probe(ip, pw, pin, cordless_ext="", **_kw):
        c = calls["n"]
        calls["n"] += 1
        return {"reachable": False, "api_ok": False} if c in (10, 11) else dict(_HEALTHY_SNAP)

    def drive(cycles):
        calls["n"] = 0
        _s, notes = _drive_loop(_sampled_rollup(lambda k: k in (4, 5)), cycles=cycles,
                                interval=120, probe=probe,
                                env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
        return [t for t, _m in notes if "cordless" in t]
    # Reads every 120 s against a 300 s rollup: sample 4 (unregistered) is read
    # by cycles 10-12, sample 5 by 13-14, sample 6 (registered) from cycle 15.
    check("LAN back, one unregistered sample: the CRITICAL stays out (no recovery yet)",
          drive(15) == ["Switchboard: cordless CRITICAL"])
    check("...and the recovery comes on the sample that shows it registered",
          drive(16) == ["Switchboard: cordless CRITICAL", "Switchboard: cordless OK"])


def test_devhealth_and_rtpmon_name_one_cause_for_one_outage() -> None:
    """The cordless left the Wi-Fi a sample before the GXW lost power: devhealth
    named the host (the cordless dropped "within one rollup" of the ports)
    while rtpmon's outage card and push named the gateway. Both components
    now use rtpmon's rule: the cordless was up, and a port still answered, in
    the last sample before the fleet outage began, and the cordless and every
    port were down by the outage's second sample."""
    import test_rtpmon as trt
    period = 300

    def verdicts(samples, cycles=14):
        pushes = []
        rt_notes = trt._drive_samples([(s, []) for s in samples],
                                      target=trt._TARGET, pushes=pushes)

        def rollup_at(cycle, clk):
            k = min(int((clk.time() - clk.start_wall) // period), len(samples) - 1)
            attrs = dict(trt._published(samples[k])["sensor.switchboard_link_health"][1])
            attrs["measured_at"] = _iso(clk.start_wall + period * k)
            attrs["poll_interval_s"] = period
            return attrs
        _sets, dh_notes = _drive_loop(rollup_at, cycles=cycles, interval=120,
                                      env={"CORDLESS_EXT": "19"})
        gw = [m for t, m in dh_notes if t == "Switchboard: gxw gateway CRITICAL"]
        out = [m for t, m in rt_notes if t == "Switchboard: phones unreachable"]
        push = [m for t, m, _kw in pushes if t == "Switchboard: phones down"]
        host = "Switchboard host or the network"
        return (len(gw), len(out), len(push),
                bool(gw) and host in gw[0], bool(out) and host in out[0],
                bool(push) and host in push[0])
    cordless_only = trt._sum(trt._WIRED8)
    early = verdicts([trt._S_UP] * 3 + [cordless_only] + [trt._S_ALL_DOWN] * 4)
    check("one cause: precondition — one alert from each", early[:3] == (1, 1, 1))
    check("one cause: the cordless down a sample before the ports -> the gateway, in both",
          early[3:] == (False, False, False))
    same = verdicts([trt._S_UP] * 4 + [trt._S_ALL_DOWN] * 4)
    check("one cause: the cordless and the ports in one sample -> the host, in both",
          same == (1, 1, 1, True, True, True))
    # The ports down across two samples, the cordless with the first wave:
    # four ports and the cordless are 5 of 9, already the fleet outage, and
    # rtpmon's sample before it has the cordless up. devhealth anchored on the
    # last port's drop, a sample later, and named the gateway.
    first_wave = trt._sum(trt._WIRED8[4:])
    check("one cause: precondition — the first wave is an outage with four ports up",
          trt.pm.is_mass_outage(first_wave) and first_wave["wired_reachable"] == 4)
    check("one cause: the cordless with the first wave of ports -> the host, in both",
          verdicts([trt._S_UP] * 3 + [first_wave] + [trt._S_ALL_DOWN] * 4)
          == (1, 1, 1, True, True, True))
    # A first wave below the threshold (two ports and the cordless, 3 of 9):
    # the outage begins with the other ports, and the cordless was down in the
    # sample before it.
    small = trt._sum(trt._WIRED8[2:])
    check("one cause: precondition — a smaller first wave is not an outage",
          not trt.pm.is_mass_outage(small))
    check("one cause: the cordless with a first wave below the threshold -> the gateway, in both",
          verdicts([trt._S_UP] * 3 + [small] + [trt._S_ALL_DOWN] * 4)
          == (1, 1, 1, False, False, False))
    # The last port down on the outage's third sample: rtpmon's alert fires on
    # the second, where that port still answers.
    one_port = trt._sum(trt._WIRED8[7:])
    check("one cause: the last port down a sample after the alert's -> the gateway, in both",
          verdicts([trt._S_UP] * 3 + [first_wave, one_port] + [trt._S_ALL_DOWN] * 4, cycles=17)
          == (1, 1, 1, False, False, False))
    gw, _r = _gateway_critical(lambda c: c >= 1, lambda c: c >= 2, cycles=6)
    check("one cause: devhealth alone, the cordless one sample early -> the gateway wording",
          len(gw) == 1 and "GXW gateway likely lost power" in gw[0])
    # In rollup time at rtpmon's 300 s, with the fleet outage from 1600.
    fleet = {"since": 1600.0}

    def together(c, p, m=fleet):
        return dh.dropped_together({"since": c}, {"since": p}, m, 300.0)
    check("runs: the cordless and every port down on the outage's first sample",
          together(1600.0, 1600.0))
    check("runs: ...or by its second, either of them",
          together(1900.0, 1600.0) and together(1600.0, 1900.0) and together(1900.0, 1900.0))
    check("runs: the cordless down a sample before the outage began is not together",
          not together(1300.0, 1600.0) and not together(1300.0, 1900.0))
    check("runs: nor every port down before it began (fewer ports than the threshold)",
          not together(1600.0, 1300.0))
    check("runs: nor the cordless or the last port down on its third sample",
          not together(2200.0, 1600.0) and not together(1600.0, 2200.0))
    check("runs: nor an outage whose start was not seen",
          not together(1600.0, 1600.0, {}) and not together(1600.0, 1600.0, {"since": None}))
    run = {}
    dh.note_down_run(run, False, 1000.0)
    dh.note_down_run(run, True, 1300.0)
    check("runs: ...nor a cordless or ports run whose start was not seen",
          not dh.dropped_together({}, run, run, 300.0)
          and not dh.dropped_together(run, {}, run, 300.0))


def test_devhealth_reads_a_fleet_outage_off_the_rollup_as_rtpmon_does() -> None:
    """The gateway alert's cause rests on when the fleet outage began, which
    rtpmon decides (is_mass_outage) and devhealth reads off the rollup rtpmon
    publishes. Every combination of the nine phones up and down, with every
    phone, eight, or three of them ever registered, through rtpmon's own
    summary and publish."""
    import itertools
    import test_rtpmon as trt
    differ = []
    for ever in (trt._EVER9, trt._EVER9 - {"19"}, set(trt._WIRED8[:3])):
        for n in range(len(trt._ALL9) + 1):
            for up in itertools.combinations(trt._ALL9, n):
                summ = trt._sum(up, ever=ever)
                attrs = trt._published(summ)["sensor.switchboard_link_health"][1]
                if dh.fleet_outage_in(attrs) is not trt.pm.is_mass_outage(summ):
                    differ.append((sorted(ever), up))
    check(f"fleet: devhealth and rtpmon agree on every sample ({differ[:3]})", not differ)
    check("fleet: a rollup that does not say how many have registered -> unknown",
          dh.fleet_outage_in({"unreachable_exts": ["11", "12", "13"], "offline_exts": []}) is None
          and dh.fleet_outage_in(None) is None)
    check("fleet: one that says none has registered is no outage, whatever it lists",
          dh.fleet_outage_in({"expected": 0, "unreachable_exts": ["11", "12", "13"]}) is False)


def test_no_served_text_says_a_reboot_inside_one_sample_raises_nothing() -> None:
    """With an IP to probe, a WP826 reboot of three to four minutes still fails
    two LAN probes 120 s apart and raises 'unreachable'. Only the registration
    alert waits for two samples."""
    root = _SRC.parents[5]
    served = [root / "CHANGELOG.md", root.parent / "README.md",
              root / "docs" / "reference" / "wp826-cordless.md",
              root / "docs" / "reference" / "health-monitoring.md"]
    for path in served:
        text = " ".join(path.read_text(encoding="utf-8").split())
        check(f"reboot claim: {path.name} does not say a reboot inside one sample raises nothing",
              "inside one sample raises nothing" not in text
              and "inside one sample, or a rollup that cannot say, raises nothing" not in text)
    doc = " ".join((dh.classify_cordless.__doc__ or "").split())
    check("reboot claim: nor does classify_cordless's docstring",
          "inside one sample raises nothing" not in doc)


# --------------------------------------------------------------------------- #
# v0.119.1: the gateway alert counts rtpmon samples, not this poller's cycles.
# The gateway is derived from the link-health rollup every 120 s and the rollup
# is published every 300 s, so two of these cycles usually read ONE sample. A
# GXW reboot caught by one sample (a firmware auto-install at 01:00, the weekly
# reboot) raised "all 8 gateway ports down — the GXW gateway likely lost power
# or its uplink", and "GXW gateway recovered" a few minutes later.
# --------------------------------------------------------------------------- #
_GW_CRIT = "Switchboard: gxw gateway CRITICAL"
_GW_DEG = "Switchboard: gxw gateway degraded"
_GW_OK = "Switchboard: gxw gateway OK"


def _gw_sampled(ports_in, period=300, offset=0.0, stale=None, stamped=True,
                cordless_in=None, pending=None):
    """rtpmon's rollup as Home Assistant holds it, gateway ports included:
    sample k is measured `offset + period * k` seconds after this process
    started and stays until the next. Before sample 0 the previous instance's
    last rollup is still there, measured before the start (so it reads
    unknown). `ports_in(k)`: the gateway ports down in sample k, True for all
    eight. `cordless_in(k)`: ext 19 unregistered in sample k. `pending(k)`: the
    ports Asterisk has not checked yet in sample k. `stale(cycle)`: no usable
    rollup on that read. `stamped=False`: no `measured_at`, as an
    older rtpmon published it."""
    def at(cycle, clk):
        k = int((clk.time() - clk.start_wall - offset) // period)
        d = ports_in(k) if k >= 0 else False
        ports = list(_GW) if d is True else list(d or [])
        off = k >= 0 and bool(cordless_in and cordless_in(k))
        down = ports + (["19"] if off else [])
        attrs = {"poll_interval_s": period,
                 "unreachable_exts": down + ["20"], "offline_exts": down + ["20"],
                 "never_registered_exts": ["20"], "expected": 9,
                 "other_rtt_ms": None if off else {"19": 9.1}}
        if pending:
            attrs["pending_exts"] = list(pending(k) or []) if k >= 0 else []
        if stamped:
            when = clk.start_wall + offset + period * k
            attrs["measured_at"] = _iso(when - (5000 if stale and stale(cycle) else 0))
        return attrs
    return at


def _gw_at_cadence(ports_in, cycles, interval=120, **rollup):
    """The real loop at the default 120 s against rtpmon's 300 s rollup
    (_gw_sampled), cordless_ext 19 with nothing to probe. Returns the
    gateway's published states and reasons, one per cycle, and its
    notifications as (cycle, title, message); cycle c reads at 120c s."""
    timeline: list = []
    sets, _notes = _drive_loop(_gw_sampled(ports_in, **rollup), cycles=cycles,
                               interval=interval, env={"CORDLESS_EXT": "19"},
                               timeline=timeline)
    gw = [(st, a) for e, st, a in sets if e == "sensor.switchboard_gateway_health"]
    return ([st for st, _a in gw], [a.get("reasons") or [] for _st, a in gw],
            [(c, t, m) for c, t, m in timeline if "gxw gateway" in t])


def _when(notes):
    return [(c, t) for c, t, _m in notes]


def test_a_gateway_reboot_inside_one_sample_raises_nothing() -> None:
    """Reads at 0, 120, 240 ... s; sample k covers [300k, 300k + 300). Sample 2
    is read three times (600, 720, 840 s) and sample 3 twice (960, 1080 s),
    all past the 360 s grace. Two cycles reading one sample used to make the
    CRITICAL."""
    for k, reads in ((2, 3), (3, 2)):
        states, reasons, notes = _gw_at_cadence(lambda s, k=k: s == k, cycles=12)
        check(f"gw reboot: precondition — sample {k}, every port down, was read {reads} "
              "times and published critical each time",
              states.count("critical") == reads and states.count("ok") == 12 - reads)
        check("gw reboot: ...with the gateway wording",
              all("GXW gateway likely lost power" in r[0]
                  for st, r in zip(states, reasons) if st == "critical"))
        check(f"gw reboot: one sample read {reads} times raises nothing", notes == [])


def test_a_gateway_down_on_two_samples_alerts_on_the_first_read_of_the_second() -> None:
    states, _r, notes = _gw_at_cadence(lambda k: k in (2, 3), cycles=11)
    check("gw two samples: precondition — critical on all five reads of samples 2 and 3",
          states == ["ok"] * 5 + ["critical"] * 5 + ["ok"])
    check("gw two samples: one CRITICAL, on the first read of sample 3 (960 s), and the "
          "recovery on the first read of sample 4 (1200 s)",
          _when(notes) == [(8, _GW_CRIT), (10, _GW_OK)])
    check("gw two samples: the CRITICAL names the gateway",
          notes and "all 8 gateway ports down — the GXW gateway likely lost power" in notes[0][2])
    check("gw two samples: the recovery is a recovery",
          len(notes) == 2 and "back to normal" in notes[1][2])


def test_a_rollup_with_no_stamp_keeps_the_per_cycle_gate() -> None:
    """An older rtpmon published no `measured_at` (rollup_is_stale reads such
    a rollup as fresh), so its samples cannot be told apart. The alert then
    advances on every cycle, as it did before, rather than never."""
    _s, _r, notes = _gw_at_cadence(lambda k: k == 2, cycles=10, stamped=False)
    check("stampless: all down on two cycles past the grace -> CRITICAL on the second, "
          "cleared by the next cycle that reads ok",
          _when(notes) == [(6, _GW_CRIT), (8, _GW_OK)])
    _s, _r, notes = _gw_at_cadence(lambda k: k == 5, cycles=8, stamped=False, period=120)
    check("stampless: all down on one cycle -> nothing", notes == [])
    states, _r, notes = _gw_at_cadence(lambda k: True, cycles=6, stamped=False)
    check("stampless: nothing counts inside the grace either: CRITICAL on the second "
          "cycle after it (480 s)",
          states[:3] == ["degraded"] * 3 and _when(notes) == [(4, _GW_CRIT)])


def test_a_gateway_down_from_the_start_alerts_on_two_samples_read_after_the_grace() -> None:
    """After a restart the ports may still be re-registering, so an all-down
    reading inside GATEWAY_STARTUP_GRACE_S is published as 'degraded' with that
    reason. The reason was also raised as a card ("normal while the GXW
    re-registers"), a claim about what another device was doing. As for the
    cordless's registration, no reading inside the grace counts: the two
    samples behind an alert are both read after it."""
    states, reasons, notes = _gw_at_cadence(lambda k: True, cycles=8)
    check("gw from start: the grace reads are still published, degraded, with their reason",
          states[:3] == ["degraded"] * 3 and all("re-registers" in r[0] for r in reasons[:3]))
    check("gw from start: past the grace the reading is critical", states[3:] == ["critical"] * 5)
    check("gw from start: no grace card; one CRITICAL on the second sample read after the "
          "grace (sample 1 first read at 360 s, sample 2 at 600 s)",
          _when(notes) == [(5, _GW_CRIT)])
    _s, _r, early = _gw_at_cadence(lambda k: True, cycles=5)
    check("gw from start: ...and nothing before it", early == [])
    states, reasons, notes = _gw_at_cadence(lambda k: ["11", "12"], cycles=8)
    check("gw from start: a partial outage is published from the first read",
          states == ["degraded"] * 8 and "2 of 8 gateway ports down" in reasons[0][0])
    check("gw from start: ...and alerts on the same two samples read after the grace",
          _when(notes) == [(5, _GW_DEG)])


def test_served_text_times_a_gateway_down_from_the_start_from_the_start() -> None:
    """A gateway already down when this monitor starts alerts on two samples
    read after the 360 s grace: at the default cadences 480 to 720 s after the
    START, by the phase of rtpmon's samples. The 0.119.1 changelog entry said
    "480 to 720 s after it" right after naming the grace, which reads as 840 to
    1080 s after the start."""
    import re
    first = {}
    for offset in range(0, 300, 20):
        _s, _r, notes = _gw_at_cadence(lambda k: True, cycles=8, offset=float(offset))
        crit = [c * 120 for c, t in _when(notes) if t == _GW_CRIT]
        first[offset] = crit[0] if crit else None
    check(f"from-start timing: precondition — every phase alerts, 480 to 720 s after the "
          f"start ({first})",
          None not in first.values() and (min(first.values()), max(first.values())) == (480, 720))
    root = _SRC.parents[5]
    flat = lambda *paths: " ".join(" ".join(p.read_text(encoding="utf-8").split()) for p in paths)
    texts = {"changelog": flat(root / "CHANGELOG.md", root / "CHANGELOG-ARCHIVE.md"),
             "health-monitoring.md": flat(root / "docs" / "reference" / "health-monitoring.md")}
    for name, text in texts.items():
        spans = re.findall(r"480 to 720 s after [^.,;]*", text)
        check(f"from-start timing: the {name} states it ({spans})", bool(spans))
        check(f"from-start timing: the {name} counts it from the start ({spans})",
              all(s.startswith("480 to 720 s after the start") for s in spans))


def test_the_gateway_alert_is_fed_once_per_rollup_sample() -> None:
    tr, past = dh.gateway_transition, _PAST_GRACE
    st: dict = {}
    check("feed: the first all-down sample counts one", tr("critical", st, 1000.0, past) == "")
    check("feed: the same sample read again adds nothing",
          tr("critical", st, 1000.0, past + 120) == "" and tr("critical", st, 1000.0, past + 240) == "")
    check("feed: the next sample fires", tr("critical", st, 1300.0, past + 300) == "critical")
    check("feed: reading the sample that fired again adds nothing",
          tr("critical", st, 1300.0, past + 420) == "")
    check("feed: the first new sample that reads ok clears it",
          tr("ok", st, 1600.0, past + 600) == "recovered")
    st = {}
    check("feed: with no stamp every cycle counts",
          tr("critical", st, None, past) == "" and tr("critical", st, None, past) == "critical")
    st = {}
    check("feed: a reading inside the grace counts for nothing, and is not remembered",
          tr("critical", st, 1000.0, past - 0.5) == "" and st == {})
    check("feed: the same sample read once the grace is over counts",
          tr("critical", st, 1000.0, past) == "" and st.get("cycles") == 1)
    check("feed: ...and the next fires", tr("critical", st, 1300.0, past + 300) == "critical")
    st = {}
    check("feed: no uptime (direct callers) is past the grace",
          tr("critical", st, 1000.0) == "" and tr("critical", st, 1300.0) == "critical")
    st = {}
    check("feed: a new sample stamped before the last one (the wall clock stepped back) "
          "counts: samples are told apart by their stamp, not ordered by it",
          tr("critical", st, 1300.0, past) == "" and tr("critical", st, 700.0, past + 300) == "critical")


def test_a_wall_clock_stepped_back_does_not_hide_the_gateway_samples_after_it() -> None:
    """rtpmon stamps `measured_at` from its wall clock, so after a correction
    that steps it back 900 s, each new sample is stamped before the last one
    fed. Ordered by stamp (newer than the last fed), samples 4, 5 and 6 were
    skipped and the alert came three samples late, or not in this run."""
    def rollup(cycle, clk):
        k = int((clk.mono - clk.start_mono) // 300)
        down = list(_GW) if k >= 4 else []
        stamps.setdefault(k, clk.wall_at(clk.start_mono + 300 * k))
        return {"poll_interval_s": 300, "measured_at": _iso(stamps[k]),
                "unreachable_exts": down + ["20"], "offline_exts": down + ["20"],
                "never_registered_exts": ["20"], "expected": 9, "other_rtt_ms": {"19": 9.1}}

    stamps: dict = {}
    timeline: list = []
    sets, _n = _drive_loop(rollup, cycles=20, interval=120, clock=_Clock(steps=[(1150, -900)]),
                           env={"CORDLESS_EXT": "19"}, timeline=timeline)
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("clock back: precondition — samples 4 to 6, every port down, are stamped no later "
          "than sample 3",
          all(stamps[k] <= stamps[3] for k in (4, 5, 6)))
    check("clock back: precondition — every read from sample 4 on is fresh and critical",
          states[10:] == ["critical"] * 10)
    check("clock back: one CRITICAL, on the first read of sample 5 (1560 s)",
          [(c, t) for c, t, _m in timeline if "gxw gateway" in t] == [(13, _GW_CRIT)])


def test_a_blind_read_breaks_the_gateway_count_and_holds_an_alert_already_out() -> None:
    _s, _r, notes = _gw_at_cadence(lambda k: k in (2, 3), cycles=11, stale=lambda c: c == 8)
    check("gw blind: all down in samples 2 and 3 with a blind read between them -> not "
          "consecutive, nothing raised", notes == [])
    _s, _r, notes = _gw_at_cadence(lambda k: k in (2, 3), cycles=11, stale=lambda c: c == 6)
    check("gw blind: sample 2 read again after the blind read counts as the first sample "
          "after it, so sample 3 raises the alert",
          _when(notes) == [(8, _GW_CRIT), (10, _GW_OK)])
    states, _r, notes = _gw_at_cadence(lambda k: k in (2, 3, 4), cycles=14,
                                       stale=lambda c: c == 9)
    check("gw blind: precondition — the blind read publishes unknown", states[9] == "unknown")
    check("gw blind: an alert already out is neither repeated nor cleared through it; the "
          "next sample that reads ok clears it",
          _when(notes) == [(8, _GW_CRIT), (13, _GW_OK)])
    _s, _r, notes = _gw_at_cadence(lambda k: k in (2, 3), cycles=12, stale=lambda c: c == 10)
    check("gw blind: ...also when that sample is first read after the blind read",
          _when(notes) == [(8, _GW_CRIT), (11, _GW_OK)])


def test_a_partial_gateway_outage_escalates_on_distinct_samples() -> None:
    two = ["11", "12"]
    _s, _r, notes = _gw_at_cadence(lambda k: two if k in (2, 3) else k in (4, 5), cycles=16)
    check("gw escalation: degraded on the first read of sample 3 (960 s), CRITICAL on the "
          "first read of sample 5 (1560 s), recovered on sample 6 (1800 s)",
          _when(notes) == [(8, _GW_DEG), (13, _GW_CRIT), (15, _GW_OK)])
    _s, _r, notes = _gw_at_cadence(lambda k: two if k in (2, 3, 5) else k == 4, cycles=16)
    check("gw escalation: every port down on one sample between partial ones does not "
          "escalate", _when(notes) == [(8, _GW_DEG), (15, _GW_OK)])


def test_the_host_move_shape_names_the_host_at_the_real_cadence() -> None:
    """2026-11-12: every phone dropped at once when the host moved to a new
    address. Also the shape where the cordless, on Wi-Fi, drops one sample
    after the ports: rtpmon's outage alert fires on the outage's second
    sample, with the cordless down, and names the host. This alert fired on
    the first all-down sample read twice, before the cordless dropped, and
    named the gateway."""
    host = "Switchboard host or the network"
    for lag in (0, 1):
        _s, _r, notes = _gw_at_cadence(lambda k: k >= 3, cycles=12,
                                       cordless_in=lambda k, lag=lag: k >= 3 + lag)
        check(f"gw host: the cordless {lag} sample(s) after the ports -> one CRITICAL, on "
              "the first read of sample 4 (1200 s), naming the host",
              _when(notes) == [(10, _GW_CRIT)] and host in notes[0][2]
              and "lost power" not in notes[0][2])


def _both_causes(samples, offset=0.0, period=300, interval=120):
    """One outage through both real loops: rtpmon's run() over `samples`
    (summaries from its own summarize(), sample 0 its warm-up), and this
    poller's run() at `interval` against the rollups rtpmon's _publish() makes
    of them, sample k measured `offset + period * k` s after this poller
    started and read until the next. Returns (this poller's gateway CRITICAL
    texts, rtpmon's outage card texts)."""
    import test_rtpmon as trt
    rt_notes = trt._drive_samples([(s, []) for s in samples], target=trt._TARGET, pushes=[])
    attrs = [dict(trt._published(s)["sensor.switchboard_link_health"][1]) for s in samples]

    def rollup_at(cycle, clk):
        k = int((clk.time() - clk.start_wall - offset) // period)
        a = dict(attrs[min(max(k, 0), len(samples) - 1)])
        a["measured_at"] = _iso(clk.start_wall + offset + period * k)
        a["poll_interval_s"] = period
        return a
    cycles = int((offset + period * len(samples)) // interval) + 1
    _sets, notes = _drive_loop(rollup_at, cycles=cycles, interval=interval,
                               env={"CORDLESS_EXT": "19"})
    return ([m for t, m in notes if t == _GW_CRIT],
            [m for t, m in rt_notes if t == "Switchboard: phones unreachable"])


def _monotone_outages(n, seed=20261115):
    """`n` monotone outages on the live plant's nine phones (each phone, once
    down, stays down), ten rtpmon samples each: the eight gateway ports drop
    in one to three waves at samples 2-7, the cordless on a sample 1-9 of its
    own or never, and this poller's reads fall at a random phase against
    rtpmon's samples. Returns (drop sample per extension, samples, phase)."""
    import random
    import test_rtpmon as trt
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        waves = [rng.randint(2, 7) for _ in range(rng.randint(1, 3))]
        drop = {p: rng.choice(waves) for p in _GW}
        drop["19"] = rng.choice([None, None] + list(range(1, 10)))
        samples = [trt._sum([e for e in trt._ALL9 if drop[e] is None or drop[e] > k])
                   for k in range(10)]
        out.append((drop, samples, rng.uniform(0.0, 300.0)))
    return out


def test_devhealth_and_rtpmon_agree_on_the_cause_of_random_monotone_outages() -> None:
    """Both alerts decide the cause when they fire. rtpmon's fires on the
    fleet outage's second sample; this one fired on the first all-down
    sample read twice, so a cordless dropping on the next sample, with the
    outage beginning on the ports' sample, read as the host there and the
    gateway here. It now fires on the second distinct all-down sample."""
    import test_rtpmon as trt
    host = "Switchboard host or the network"
    cases = _monotone_outages(150)
    missing, disagree, lagged = [], [], 0
    for drop, samples, offset in cases:
        ports = max(drop[p] for p in _GW)
        outage = next(k for k, s in enumerate(samples) if trt.pm.is_mass_outage(s))
        lagged += outage == ports and drop["19"] == ports + 1
        gw, out = _both_causes(samples, offset)
        if len(gw) != 1 or len(out) != 1:
            missing.append((drop, round(offset), len(gw), len(out)))
        elif (host in gw[0]) != (host in out[0]):
            disagree.append((drop, round(offset)))
    check(f"agree: precondition — each outage raised one alert from each ({missing[:2]})",
          not missing)
    check("agree: precondition — the cases include the cordless one sample after the "
          f"ports, the outage beginning with them ({lagged})", lagged >= 5)
    check(f"agree: both name the same cause for every outage ({disagree[:2]})", not disagree)


# --------------------------------------------------------------------------- #
# v0.119.1: the gateway and cordless alert latches survive a restart. They were
# kept in run()'s memory only, so a card the previous process raised was never
# closed when the device recovered before the new process raised an alert of
# its own: its first 'ok' found nothing alerted and posted no recovery. The
# gateway's startup grace (no reading inside it counts) widened that window.
# --------------------------------------------------------------------------- #
_CL_CRIT = "Switchboard: cordless CRITICAL"
_CL_DEG = "Switchboard: cordless degraded"
_CL_OK = "Switchboard: cordless OK"
_CL_LAPSED = "Switchboard: cordless alert lapsed"
_processes = {"n": 0}


def _process():
    """A fresh copy of the poller, module state and all: what a restarted
    add-on runs. Loaded under its own name and not left in sys.modules, and
    the webui path its import adds is taken back out."""
    _processes["n"] += 1
    name = f"devhealth_poller_process_{_processes['n']}"
    path_before = list(sys.path)
    try:
        return SourceFileLoader(name, str(_SRC)).load_module()
    finally:
        sys.path[:] = path_before
        sys.modules.pop(name, None)


def _state_file():
    import tempfile
    return os.path.join(tempfile.mkdtemp(prefix="sb-devhealth-"), "devhealth-alerts.json")


def _lives(*runs, state=None, gap=60.0):
    """The real loop through restarts. Each run is a dict of _drive_loop
    arguments (`rollup`, `cycles`, and any others; `interval` defaults to the
    real 120 s). Each runs a fresh poller (_process) on its own clock, started
    `gap` s after the previous run's last read, against ONE alert-latch file,
    on one host boot unless a run gives its own `boot` (a host reboot).
    A notify_retry module a later run is given (`retry`) is emptied before it:
    the queue dies with the process. Returns ([(publishes, timeline of (cycle,
    title, message), the latch file's content after that run or None) per
    run], the latch file)."""
    state = state or _state_file()
    out, clk = [], None
    for r in runs:
        r = dict(r)
        r.setdefault("interval", 120)
        if out and r.get("retry"):
            r["retry"].clear()
        clk = _Clock() if clk is None else _Clock(wall=clk.time() + gap, mono=clk.mono + gap)
        tl: list = []
        sets, _n = _drive_loop(r.pop("rollup"), r.pop("cycles"), clock=clk, timeline=tl,
                               mod=_process(), state_path=state, **r)
        out.append((sets, tl, _saved(state) if os.path.exists(state) else None))
    return out, state


def _run(ports_in, cycles, **kw):
    """A run for _lives over rtpmon's 300 s rollup (_gw_sampled), cordless_ext
    19 with nothing to probe unless `env`/`probe` say otherwise."""
    rollup_kw = {k: kw.pop(k) for k in ("offset", "stale", "stamped", "cordless_in", "period",
                                               "pending")
                 if k in kw}
    env = {"CORDLESS_EXT": "19", **kw.pop("env", {})}
    return dict(rollup=_gw_sampled(ports_in, **rollup_kw), cycles=cycles, env=env, **kw)


def _gw_of(life):
    return [(c, t) for c, t, _m in life[1] if "gxw gateway" in t]


def _cl_of(life):
    return [(c, t) for c, t, _m in life[1] if "cordless" in t]


def _saved(state):
    with open(state, encoding="utf-8") as fh:
        return json.load(fh)


def test_a_restored_gateway_alert_is_closed_by_its_recovery_after_the_grace() -> None:
    """The GXW is down from sample 2: CRITICAL on the first read of sample 3
    (960 s). The add-on restarts with the alert out and the gateway back. No
    reading inside the 360 s grace counts, and the first one after it (360 s,
    a new sample) reads ok: that closes the card. Before, nothing did."""
    (r1, r2), state = _lives(_run(lambda k: k >= 2, cycles=9), _run(lambda k: False, cycles=6))
    check("restored gw: precondition — run 1 leaves one CRITICAL out", _gw_of(r1) == [(8, _GW_CRIT)])
    gw = (r1[2] or {}).get("gateway") or {}
    check(f"restored gw: on disk, critical, shown, dated, with its reasons ({gw})",
          gw.get("alerted") == "critical" and gw.get("announced") is True
          and isinstance(gw.get("at"), int)
          and any("all 8 gateway ports down" in r for r in gw.get("reasons") or []))
    check("restored gw: nothing inside the grace, then one recovery on the first read after it",
          _gw_of(r2) == [(3, _GW_OK)])
    check("restored gw: the recovery is a recovery",
          [m for _c, t, m in r2[1] if t == _GW_OK] == ["GXW gateway recovered — back to normal."])
    check("restored gw: the latch on disk is cleared", _saved(state)["gateway"]["alerted"] is None)
    states = [st for e, st, _a in r2[0] if e == "sensor.switchboard_gateway_health"]
    check("restored gw: the sensor is published every cycle, ok", states == ["ok"] * 6)


def test_run_dates_a_saved_alert_by_the_wall_clock() -> None:
    """The 7-day bound, through run(): the add-on starts 8 days after the
    previous process's last read. The monotonic clock counts from the host's
    boot, so dated by it every latch would read as new. 6 days old, the alert
    is restored as already out: its recovery closes the card (360 s), and a
    gateway still down raises no second one. 8 days old, its recovery closes
    the card too (v0.130.10), but one still down is raised again on the second
    sample read after the grace (600 s)."""
    day = 86400
    for gap, life_2, want in ((8 * day, _run(lambda k: False, cycles=6), [(3, _GW_OK)]),
                              (8 * day, _run(lambda k: True, cycles=6), [(5, _GW_CRIT)]),
                              (6 * day, _run(lambda k: False, cycles=6), [(3, _GW_OK)]),
                              (6 * day, _run(lambda k: True, cycles=6), [])):
        (r1, r2), _s = _lives(_run(lambda k: k >= 2, cycles=9), life_2, gap=gap)
        check(f"aged {gap // day} d: precondition — run 1 leaves one CRITICAL out",
              _gw_of(r1) == [(8, _GW_CRIT)])
        check(f"aged {gap // day} d: after the restart -> {want} ({_gw_of(r2)})", _gw_of(r2) == want)


def test_after_a_host_reboot_an_alert_still_out_is_raised_again() -> None:
    """Home Assistant keeps notifications in memory, so a host reboot empties
    its drawer: the card the previous process showed is gone. Each latch is
    saved with the host's boot id, and one raised on an earlier boot is not
    restored. A device still down after the reboot is raised again as one
    down at the start, once: the gateway, or the cordless's registration, on
    the second sample read after the grace (600 s). A device already back
    posts nothing, as no card is left to close. Before, the restored latch took
    the condition for an alert already out, and no card came for as long as
    the device stayed down."""
    import io
    cases = (("gateway", _run(lambda k: k >= 2, cycles=9),
              _run(lambda k: True, cycles=30, boot=_BOOT_B),
              _run(lambda k: False, cycles=8, boot=_BOOT_B), _GW_CRIT, _gw_of),
             ("cordless", _run(lambda k: False, cycles=9, cordless_in=lambda k: k >= 2),
              _run(lambda k: False, cycles=30, cordless_in=lambda k: True, boot=_BOOT_B),
              _run(lambda k: False, cycles=8, boot=_BOOT_B), _CL_CRIT, _cl_of))
    for device, life_1, still_down, back, crit, of in cases:
        err, real_err = io.StringIO(), sys.stderr
        try:
            sys.stderr = err
            (r1, r2), _s = _lives(life_1, still_down)
        finally:
            sys.stderr = real_err
        saved_1 = (r1[2] or {}).get(device) or {}
        check(f"host reboot {device}: precondition — one CRITICAL out, saved as shown on the "
              f"first boot ({saved_1})",
              of(r1) == [(8, crit)] and saved_1.get("announced") is True
              and saved_1.get("boot") == _BOOT_A)
        check(f"host reboot {device}: still down -> raised again, once, on the second sample "
              f"read after the grace ({of(r2)})", of(r2) == [(5, crit)])
        saved_2 = (r2[2] or {}).get(device) or {}
        check(f"host reboot {device}: the new card is saved on the new boot ({saved_2})",
              saved_2.get("announced") is True and saved_2.get("boot") == _BOOT_B)
        log = err.getvalue()
        check(f"host reboot {device}: one line says why it was not restored, with no value "
              f"({log!r})",
              log.count("\n") == 1 and f"saved {device} alert" in log and "host reboot" in log
              and _BOOT_A not in log and _BOOT_B not in log)
        (r1, r2), _s = _lives(life_1, back)
        check(f"host reboot {device}: already back -> nothing; no recovery for a card that is "
              f"gone ({of(r2)})", of(r2) == [])
    root = _SRC.parents[5]
    flat = lambda p: " ".join(p.read_text(encoding="utf-8").split())  # noqa: E731
    page = flat(root / "docs" / "reference" / "health-monitoring.md")
    check("host reboot: the health monitoring page says such an alert is not restored, and "
          "no longer that a reboot's recovery replaces nothing",
          "Not restored: an alert raised before a host reboot" in page
          and "replaces nothing" not in page)
    # The release that says so may have been rotated into the archive.
    check("host reboot: so does the changelog",
          any("or raised before a host reboot" in flat(root / n)
              for n in ("CHANGELOG.md", "CHANGELOG-ARCHIVE.md")))


def test_with_no_boot_id_to_read_a_restart_restores_the_alert_as_before() -> None:
    """Where the boot id cannot be read (no such file here), at the restart or
    when the alert was saved, a host reboot cannot be told from an add-on
    restart, and a shown alert is restored as before: its recovery closes the
    card, and the same condition raises no second card."""
    import contextlib
    import io
    for b1, b2 in ((None, None), (None, _BOOT_B), (_BOOT_A, None), (_BOOT_A, _BOOT_A)):
        life_1 = _run(lambda k: k >= 2, cycles=9, boot=b1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            (r1, r2), _s = _lives(life_1, _run(lambda k: False, cycles=6, boot=b2))
        said = out.getvalue().count("boot id cannot be read")
        check(f"boot {b1} -> {b2}: each start without one says so, once ({said})",
              said == (b1 is None) + (b2 is None))
        if b1 is not None and b2 is not None:
            continue                               # the control: one boot, read both times
        saved = (r1[2] or {}).get("gateway") or {}
        check(f"boot {b1} -> {b2}: precondition — one CRITICAL out, saved with the boot read "
              f"({saved})", _gw_of(r1) == [(8, _GW_CRIT)] and saved.get("boot") == b1
              and "boot" in saved)
        check(f"boot {b1} -> {b2}: restored, and closed by its recovery ({_gw_of(r2)})",
              _gw_of(r2) == [(3, _GW_OK)])
        (r1, r2), _s = _lives(life_1, _run(lambda k: True, cycles=8, boot=b2))
        check(f"boot {b1} -> {b2}: still down, no second card ({_gw_of(r2)})", _gw_of(r2) == [])


def test_a_restart_while_the_gateway_is_still_down_raises_no_second_card() -> None:
    """Still down after the restart: the two post-grace samples (360 s and
    600 s) read critical again, and the alert already out is not raised a
    second time. Sample 3 reads ok: one recovery (960 s). A third run after
    that starts clean: a new outage alerts as usual."""
    (r1, r2, r3), _s = _lives(_run(lambda k: k >= 2, cycles=9),
                              _run(lambda k: k < 3, cycles=11),
                              _run(lambda k: k >= 2, cycles=9))
    check("still down: precondition — run 1 leaves one CRITICAL out", _gw_of(r1) == [(8, _GW_CRIT)])
    check("still down: no second CRITICAL after the restart, and the recovery comes",
          _gw_of(r2) == [(8, _GW_OK)])
    check("still down: after the recovery a new outage alerts again", _gw_of(r3) == [(8, _GW_CRIT)])


def test_a_restored_degraded_gateway_alert_is_quiet_for_the_same_ports_and_not_for_all() -> None:
    """A partial outage's 'degraded' is out at the restart. The same two ports
    still down raise no second 'degraded'; every port down on two samples
    (3 and 4) is a worsening and raises one CRITICAL, on the first read of
    sample 4 (1200 s)."""
    two = ["11", "12"]
    (r1, r2), _s = _lives(_run(lambda k: two if k >= 2 else [], cycles=9),
                          _run(lambda k: two if k < 3 else True, cycles=11))
    check("worsening: precondition — run 1 leaves one 'degraded' out", _gw_of(r1) == [(8, _GW_DEG)])
    check("worsening: no second 'degraded'; one CRITICAL for the worsening",
          _gw_of(r2) == [(10, _GW_CRIT)])


def test_a_restored_cordless_registration_alert_is_closed_when_it_re_registers() -> None:
    """The cordless is unregistered from sample 2: CRITICAL on the first read
    of sample 3 (960 s). After the restart the previous rtpmon's rollup is
    still there for 200 s (measured before the start, so unknown, and the
    alert is held); the first new sample shows it registered and closes the
    card on the first read of it (240 s)."""
    (r1, r2), state = _lives(_run(lambda k: False, cycles=9, cordless_in=lambda k: k >= 2),
                             _run(lambda k: False, cycles=5, offset=200.0,
                                  cordless_in=lambda k: False))
    check("restored cordless: precondition — run 1 leaves one CRITICAL out",
          _cl_of(r1) == [(8, _CL_CRIT)])
    cl = (r1[2] or {}).get("cordless") or {}
    check(f"restored cordless: on disk with the registration reason ({cl})",
          cl.get("alerted") == "critical" and cl.get("announced") is True
          and cl.get("reasons") == [dh.UNREGISTERED_REASON])
    check("restored cordless: one recovery, on the first read of a sample showing it registered",
          _cl_of(r2) == [(2, _CL_OK)])
    check("restored cordless: the recovery is a recovery",
          [m for _c, t, m in r2[1] if t == _CL_OK] == ["Cordless recovered — back to normal."])
    # Else a restart days later restores the cleared alert, and a new outage
    # at the same level raises no card.
    check("restored cordless: the latch on disk is cleared", _saved(state)["cordless"]["alerted"] is None)
    # Still unregistered after the restart (samples 0-2), registered from 3:
    # no second CRITICAL from the two post-grace samples (360 s, 600 s).
    (r1, r2), _s = _lives(_run(lambda k: False, cycles=9, cordless_in=lambda k: k >= 2),
                          _run(lambda k: False, cycles=9, cordless_in=lambda k: k < 3))
    check("restored cordless: still unregistered -> no second CRITICAL; the recovery on sample 3",
          _cl_of(r2) == [(8, _CL_OK)])
    held = [(st, a) for e, st, a in r2[0] if e == "sensor.switchboard_cordless_health"]
    check("restored cordless: with nothing to probe, each cycle below the registration gate "
          "publishes the restored alert's level and reason, not an unmeasured 'ok'",
          len(held) == 9 and all(_held(h, "critical", "not registered") for h in held[:8])
          and held[8][0] == "ok")


def test_the_cordless_hold_works_from_a_restored_alert() -> None:
    """A handset with an IP whose LAN probe reads healthy throughout. The
    registration CRITICAL is out at the restart. A blind read (no usable
    rollup) cannot say it can ring, and a sample still showing it unregistered
    holds the alert too, though inside the grace it counts for nothing and the
    level reads ok: both rules work from the restored reasons. The recovery
    comes on the first read of a sample that shows it registered (360 s)."""
    lan = {"env": {"CORDLESS_IP": "192.0.2.1"}, "probe": lambda *a, **k: dict(_HEALTHY_SNAP)}
    (r1, r2), _s = _lives(_run(lambda k: False, cycles=9, cordless_in=lambda k: k >= 2, **lan),
                          _run(lambda k: False, cycles=5, cordless_in=lambda k: k == 0,
                               stale=lambda c: c == 0, **lan))
    check("hold: precondition — run 1 leaves the registration CRITICAL out",
          _cl_of(r1) == [(8, _CL_CRIT)] and "not registered" in r1[1][-1][2])
    regs = [a.get("sip_registered") for e, _st, a in r2[0] if e == "sensor.switchboard_cordless_health"]
    check(f"hold: precondition — blind, then unregistered twice, then registered ({regs})",
          regs == [None, False, False, True, True])
    check("hold: neither the blind read nor the unregistered sample clears it; the registered "
          "sample does", _cl_of(r2) == [(3, _CL_OK)])


def _nr_copy(name):
    nr = SourceFileLoader(name, str(_SRC.parents[1] / "webui" / "notify_retry.py")).load_module()
    sys.modules.pop(name, None)
    nr.clear()
    return nr


def test_a_refused_card_posted_by_its_retry_counts_as_shown_across_a_restart() -> None:
    """Home Assistant refused the alert card; notify_retry kept it and the
    next cycle's flush posted it, so the reader has it. The latch then says it
    was shown, and the restarted process closes it."""
    nr = _nr_copy("notify_retry_devhealth_latch")
    # The gateway's recovery waits out the grace (360 s); the cordless's comes
    # on the first read of a sample showing it registered (sample 0, at 0 s).
    for device, life_1, life_2, crit, ok, closed in (
            ("gateway", _run(lambda k: k >= 2, cycles=10), _run(lambda k: False, cycles=5),
             _GW_CRIT, _GW_OK, 3),
            ("cordless", _run(lambda k: False, cycles=10, cordless_in=lambda k: k >= 2),
             _run(lambda k: False, cycles=5), _CL_CRIT, _CL_OK, 0)):
        nr.clear()
        life_1 = {**life_1, "retry": nr,
                  "notify_ok": lambda c, t, crit=crit: not (c == 8 and t == crit)}
        (r1, r2), _state = _lives(life_1, {**life_2, "retry": nr})
        mine = [(c, t) for c, t, _m in r1[1] if t == crit]
        check(f"late card {device}: precondition — refused at 960 s, posted late by the next "
              "cycle's flush", mine == [(8, crit), (9, crit)] and "Sent late" in r1[1][-1][2])
        check(f"late card {device}: once posted, the latch says it was shown",
              (r1[2] or {}).get(device, {}).get("announced") is True)
        got = [(c, t) for c, t, _m in r2[1] if t in (crit, ok)]
        check(f"late card {device}: after the restart the recovery closes it ({got})",
              got == [(closed, ok)])
        # Refused again by the next cycle's retry (still kept), posted by the
        # one after: shown from then.
        nr.clear()
        life_1 = {**life_1, "cycles": 11,
                  "notify_ok": lambda c, t, crit=crit: not (c in (8, 9) and t == crit)}
        (r1, r2), _state = _lives(life_1, {**life_2, "retry": nr})
        check(f"late card {device}: precondition — refused at 960 and 1080 s, posted at 1200 s",
              [(c, t) for c, t, _m in r1[1] if t == crit] == [(8, crit), (9, crit), (10, crit)])
        check(f"late card {device}: a retry refused first, then posted, counts as shown",
              (r1[2] or {}).get(device, {}).get("announced") is True
              and [(c, t) for c, t, _m in r2[1] if t in (crit, ok)] == [(closed, ok)])
        nr.clear()


def test_a_card_the_retry_gave_up_on_is_raised_again_after_a_restart() -> None:
    """A card notify_retry gave up on was never shown: the latch says so, a
    restart does not take it for an alert already out, and the condition, if
    it persists, is raised again (600 s). A gateway already back posts no
    recovery for a card nobody saw."""
    nr = _nr_copy("notify_retry_devhealth_dropped")
    real_window = nr.RETRY_FOR
    try:
        nr.RETRY_FOR = -1                          # the first refused retry drops it
        life_1 = _run(lambda k: k >= 2, cycles=10, retry=nr, notify_ok=False)
        for life_2, want in ((_run(lambda k: True, cycles=6), [(5, _GW_CRIT)]),
                             (_run(lambda k: False, cycles=6), [])):
            nr.clear()
            (r1, r2), _state = _lives(life_1, {**life_2, "retry": nr})
            check("dropped: precondition — refused at 960 s, given up on at 1080 s",
                  _gw_of(r1) == [(8, _GW_CRIT), (9, _GW_CRIT)])
            check("dropped: the latch says it was not shown",
                  (r1[2] or {}).get("gateway", {}).get("announced") is False)
            check(f"dropped: after the restart -> {want}", _gw_of(r2) == want)
    finally:
        nr.RETRY_FOR = real_window
        nr.clear()
    # Refused with no notify_retry to keep it: lost at once, and still not
    # shown on the cycles after.
    (r1, r2), _state = _lives(_run(lambda k: k >= 2, cycles=11, retry=False, notify_ok=False),
                              _run(lambda k: True, cycles=6, retry=False))
    check("no retry module: precondition — refused once at 960 s, never posted again",
          _gw_of(r1) == [(8, _GW_CRIT)])
    check("no retry module: the latch says it was not shown, and it is raised again",
          (r1[2] or {}).get("gateway", {}).get("announced") is False
          and _gw_of(r2) == [(5, _GW_CRIT)])
    # Still waiting for its retry when the process ends: not shown either.
    (r1,), _state = _lives(_run(lambda k: k >= 2, cycles=10, retry=nr, notify_ok=False))
    check("dropped: control — a card still kept at the end is unshown on disk",
          nr.status("switchboard_gateway_health") == "pending"
          and (r1[2] or {}).get("gateway", {}).get("alerted") == "critical"
          and r1[2]["gateway"].get("announced") is False)
    nr.clear()


def test_an_unconfirmed_alert_is_closed_after_a_restart_when_the_device_is_back() -> None:
    """v0.130.6. The CRITICAL is sent at 960 s and Home Assistant never answers
    it, nor any retry: the card may be in the drawer, or not. The latch says
    so (unconfirmed, not shown). After a restart with the gateway back, the
    first read after the grace closes it, as for an alert that was shown, and
    the card says the alert may not have been shown. Before, the latch was
    ignored as never shown, and a card that had landed stayed up."""
    nr = _nr_copy("notify_retry_devhealth_unconfirmed")
    try:
        (r1, r2), state = _lives(_run(lambda k: k >= 2, cycles=9, retry=nr, notify_ok=None),
                                 _run(lambda k: False, cycles=6, retry=nr))
        gw = (r1[2] or {}).get("gateway") or {}
        check(f"unconfirmed: precondition — the CRITICAL was sent at 960 s ({_gw_of(r1)})",
              _gw_of(r1)[:1] == [(8, _GW_CRIT)])
        check(f"unconfirmed: on disk, not shown but unconfirmed ({gw})",
              gw.get("alerted") == "critical" and gw.get("announced") is False
              and gw.get("unconfirmed") is True)
        check(f"unconfirmed: one recovery on the first read after the grace ({_gw_of(r2)})",
              _gw_of(r2) == [(3, _GW_OK)])
        msgs = [m for _c, t, m in r2[1] if t == _GW_OK]
        check(f"unconfirmed: the recovery says the alert may not have been shown ({msgs})",
              msgs == ["GXW gateway recovered — back to normal. The latest alert is not "
                       "recorded as shown, so it may not have been."])
        check("unconfirmed: the latch on disk is cleared",
              _saved(state)["gateway"]["alerted"] is None)
    finally:
        nr.clear()


def test_an_unconfirmed_alert_still_out_after_a_restart_is_raised_again() -> None:
    """The same unconfirmed CRITICAL, the gateway still down after the
    restart: it may never have been shown, so it is raised again, as a latch
    never sent would be (600 s), not taken for an alert already out. Its
    second card is the alert's own wording, with no note."""
    nr = _nr_copy("notify_retry_devhealth_unconfirmed_down")
    try:
        (r1, r2), state = _lives(_run(lambda k: k >= 2, cycles=9, retry=nr, notify_ok=None),
                                 _run(lambda k: True, cycles=6, retry=nr))
        check(f"unconfirmed down: raised again after the restart ({_gw_of(r2)})",
              _gw_of(r2) == [(5, _GW_CRIT)])
        check("unconfirmed down: its card is the alert's own",
              all("not recorded as shown" not in m for _c, _t, m in r2[1]))
        gw = _saved(state)["gateway"]
        check(f"unconfirmed down: now shown on disk, no unconfirmed key ({gw})",
              gw.get("alerted") == "critical" and gw.get("announced") is True
              and "unconfirmed" not in gw)
    finally:
        nr.clear()


def test_a_card_refused_then_unanswered_on_retry_is_closed_after_a_restart() -> None:
    """Refused at 960 s (kept, not shown), then its retry at 1080 s is sent and
    not answered: from then a card may be in the drawer, and the latch says
    unconfirmed. Restarted with the gateway back, the alert is closed. A card
    refused on every post is not (the control): nothing of it can be shown."""
    nr = _nr_copy("notify_retry_devhealth_retry_unanswered")
    try:
        first = _run(lambda k: k >= 2, cycles=10, retry=nr,
                     notify_ok=lambda c, t: False if c == 8 else None)
        (r1, r2), _state = _lives(first, _run(lambda k: False, cycles=6, retry=nr))
        gw = (r1[2] or {}).get("gateway") or {}
        check(f"retry unanswered: precondition — refused, then re-posted ({_gw_of(r1)})",
              _gw_of(r1)[:2] == [(8, _GW_CRIT), (9, _GW_CRIT)])
        check(f"retry unanswered: the latch says unconfirmed ({gw})",
              gw.get("announced") is False and gw.get("unconfirmed") is True)
        check(f"retry unanswered: closed after the restart ({_gw_of(r2)})",
              _gw_of(r2) == [(3, _GW_OK)])
        nr.clear()
        (r1, r2), _state = _lives(_run(lambda k: k >= 2, cycles=10, retry=nr, notify_ok=False),
                                  _run(lambda k: False, cycles=6, retry=nr))
        check("retry unanswered: control — refused every time, no unconfirmed key, no recovery",
              "unconfirmed" not in ((r1[2] or {}).get("gateway") or {}) and _gw_of(r2) == [])
    finally:
        nr.clear()


def test_a_refused_escalation_over_an_unanswered_card_is_closed_after_a_restart() -> None:
    """The degraded card (two ports down) is sent and never answered; the
    CRITICAL that replaces it by id is refused. The degraded card may still
    be in the drawer, so the CRITICAL's latch says unconfirmed, and a restart
    with the gateway back closes it."""
    nr = _nr_copy("notify_retry_devhealth_escalation")
    try:
        ports = lambda k: ["11", "12"] if k in (2, 3) else (k >= 4)  # noqa: E731
        (r1, r2), _state = _lives(
            _run(ports, cycles=14, retry=nr,
                 notify_ok=lambda c, t: None if t == _GW_DEG else False),
            _run(lambda k: False, cycles=6, retry=nr))
        gw = (r1[2] or {}).get("gateway") or {}
        check(f"escalation: precondition — degraded, then the CRITICAL at 13 ({_gw_of(r1)})",
              _gw_of(r1)[0] == (8, _GW_DEG) and _gw_of(r1)[-1] == (13, _GW_CRIT))
        check(f"escalation: the CRITICAL's latch says unconfirmed ({gw})",
              gw.get("alerted") == "critical" and gw.get("unconfirmed") is True)
        check(f"escalation: closed after the restart ({_gw_of(r2)})", _gw_of(r2) == [(3, _GW_OK)])
    finally:
        nr.clear()


def test_an_unconfirmed_alert_raised_again_and_refused_is_still_closed_after_a_second_restart() -> None:
    """Review round 1 (v0.130.6). The CRITICAL got no answer (life 1). After a
    restart the gateway is still down: it is raised again, and Home Assistant
    refuses that post and every retry (life 2). Life 1's card may still be in
    the drawer, so the latch stays unconfirmed, and a second restart with the
    gateway back closes it (life 3). Before, the refused re-raise was saved as
    never shown and life 3 posted nothing. Life 2 with alerts off (nothing
    sent) keeps it the same way."""
    nr = _nr_copy("notify_retry_devhealth_second_restart")
    for label, life_2 in (("refused", {"notify_ok": False}),
                          ("alerts off", {"env": {"DEVICE_HEALTH_ALERTS": "false"}})):
        try:
            (_r1, r2, r3), _state = _lives(
                _run(lambda k: k >= 2, cycles=9, retry=nr, notify_ok=None),
                _run(lambda k: True, cycles=8, retry=nr, **life_2),
                _run(lambda k: False, cycles=6, retry=nr))
            gw = (r2[2] or {}).get("gateway") or {}
            check(f"second restart ({label}): life 2's latch is still unconfirmed ({gw})",
                  gw.get("alerted") == "critical" and gw.get("announced") is False
                  and gw.get("unconfirmed") is True)
            check(f"second restart ({label}): life 3 closes it ({_gw_of(r3)})",
                  _gw_of(r3) == [(3, _GW_OK)])
        finally:
            nr.clear()


def test_a_refused_escalation_over_an_accepted_card_is_closed_after_a_restart() -> None:
    """Review round 1: the degraded card was ACCEPTED, so it is in the drawer;
    the CRITICAL that replaces it by id is refused. Saved as never shown
    (before v0.130.6), a restart with the gateway back left the degraded card
    up. It is saved unconfirmed, and closed."""
    nr = _nr_copy("notify_retry_devhealth_escalation_accepted")
    try:
        ports = lambda k: ["11", "12"] if k in (2, 3) else (k >= 4)  # noqa: E731
        (r1, r2), _state = _lives(
            _run(ports, cycles=14, retry=nr, notify_ok=lambda c, t: t == _GW_DEG),
            _run(lambda k: False, cycles=6, retry=nr))
        gw = (r1[2] or {}).get("gateway") or {}
        check(f"escalation over accepted: precondition ({_gw_of(r1)})",
              _gw_of(r1)[0] == (8, _GW_DEG) and _gw_of(r1)[-1][1] == _GW_CRIT)
        check(f"escalation over accepted: the CRITICAL is saved unconfirmed ({gw})",
              gw.get("announced") is False and gw.get("unconfirmed") is True)
        check(f"escalation over accepted: closed after the restart ({_gw_of(r2)})",
              _gw_of(r2) == [(3, _GW_OK)])
        msgs = [m for _c, t, m in r2[1] if t == _GW_OK]
        check(f"escalation over accepted: the note claims no unanswered post ({msgs})",
              len(msgs) == 1 and msgs[0].endswith(
                  " The latest alert is not recorded as shown, so it may not have been."))
    finally:
        nr.clear()


def test_an_accepted_recovery_ends_what_a_later_refused_alert_inherits() -> None:
    """The control for the two above: the first CRITICAL and its recovery are
    accepted (a recovery refused once and posted by its retry counts the same),
    so nothing of the first episode is in the drawer. A second CRITICAL that
    is refused on every post is saved as never shown, and a restart with the
    gateway back posts nothing for a card nobody has."""
    nr = _nr_copy("notify_retry_devhealth_episode_ended")
    ports = lambda k: (2 <= k <= 3) or k >= 6  # noqa: E731
    for label, ok in (("accepted", lambda c, t: c < 14),
                      ("posted by its retry", lambda c, t: c < 14 and c != 10)):
        try:
            (r1, r2), _state = _lives(_run(ports, cycles=22, retry=nr, notify_ok=ok),
                                      _run(lambda k: False, cycles=6, retry=nr))
            gw = (r1[2] or {}).get("gateway") or {}
            check(f"episode ended ({label}): precondition ({_gw_of(r1)})",
                  _gw_of(r1)[:2] == [(8, _GW_CRIT), (10, _GW_OK)]
                  and (18, _GW_CRIT) in _gw_of(r1))
            check(f"episode ended ({label}): the second CRITICAL is never shown ({gw})",
                  gw.get("announced") is False and "unconfirmed" not in gw)
            check(f"episode ended ({label}): no recovery after the restart ({_gw_of(r2)})",
                  _gw_of(r2) == [])
        finally:
            nr.clear()


def test_an_unanswered_card_dropped_long_ago_still_marks_a_refused_escalation() -> None:
    """The degraded card got no answer, and its retry gave up; more than
    LOST_KEEP later the CRITICAL that replaces it is refused. notify_retry no
    longer names the dropped card in a note, but it may still be in the
    drawer: the CRITICAL is saved unconfirmed and closed after a restart."""
    nr = _nr_copy("notify_retry_devhealth_lost_keep")
    real = nr.RETRY_FOR, nr.LOST_KEEP
    try:
        nr.RETRY_FOR, nr.LOST_KEEP = -1, -1
        ports = lambda k: ["11", "12"] if k in (2, 3) else (k >= 4)  # noqa: E731
        (r1, r2), _state = _lives(
            _run(ports, cycles=14, retry=nr,
                 notify_ok=lambda c, t: None if t == _GW_DEG else False),
            _run(lambda k: False, cycles=6, retry=nr))
        gw = (r1[2] or {}).get("gateway") or {}
        check(f"lost keep: saved unconfirmed ({gw})", gw.get("unconfirmed") is True)
        check(f"lost keep: closed after the restart ({_gw_of(r2)})", _gw_of(r2) == [(3, _GW_OK)])
    finally:
        nr.RETRY_FOR, nr.LOST_KEEP = real
        nr.clear()


def test_an_unconfirmed_alert_with_no_retry_module_is_still_closed_after_a_restart() -> None:
    """With no notify_retry the card is posted once (_send's fallback), and its
    None still reaches the latch: unconfirmed, closed after the restart."""
    (r1, r2), _state = _lives(_run(lambda k: k >= 2, cycles=9, retry=False, notify_ok=None),
                              _run(lambda k: False, cycles=6, retry=False))
    gw = (r1[2] or {}).get("gateway") or {}
    check(f"no retry module: unconfirmed on disk ({gw})", gw.get("unconfirmed") is True)
    check(f"no retry module: closed after the restart ({_gw_of(r2)})", _gw_of(r2) == [(3, _GW_OK)])


def test_an_unconfirmed_alert_from_another_boot_is_not_closed() -> None:
    """A host reboot restarts Home Assistant, which empties the drawer: an
    unconfirmed latch from the previous boot is ignored like a shown one, so
    a gateway already back posts nothing, and one still down is raised."""
    for life_2, want in ((_run(lambda k: False, cycles=6, boot="b" * 32), []),
                         (_run(lambda k: True, cycles=6, boot="b" * 32), [(5, _GW_CRIT)])):
        (_r1, r2), _state = _lives(_run(lambda k: k >= 2, cycles=9, retry=False, notify_ok=None),
                                   life_2)
        check(f"other boot: unconfirmed latch ignored -> {want} ({_gw_of(r2)})",
              _gw_of(r2) == want)


def test_health_transition_raises_a_restored_unconfirmed_alert_again_or_closes_it() -> None:
    """The state machine: restored unconfirmed, the same level is raised again
    (it may never have been shown), and 'ok' closes it, flagging the close."""
    st = {"alerted": "degraded", "level": "degraded", "restored_unconfirmed": True}
    check("transition: first unhealthy cycle, nothing yet", dh.health_transition("degraded", st) == "")
    check("transition: the same level is raised again after min_cycles",
          dh.health_transition("degraded", st) == "degraded"
          and "restored_unconfirmed" not in st)
    check("transition: once raised, the same level stays quiet",
          dh.health_transition("degraded", st) == "")
    st = {"alerted": "critical", "level": "critical", "restored_unconfirmed": True}
    check("transition: ok closes it, flagged",
          dh.health_transition("ok", st) == "recovered" and st.get("closing_unconfirmed") is True)
    st = {"alerted": "critical", "level": "critical", "restored_unconfirmed": True}
    check("transition: a lapse closes it too, flagged",
          dh.health_transition("ok", st, fresh_evidence=False) == "stale-clear"
          and st.get("closing_unconfirmed") is True)
    st = {"alerted": "critical", "level": "critical"}
    check("transition: control — a shown alert's close is not flagged",
          dh.health_transition("ok", st) == "recovered" and "closing_unconfirmed" not in st)


def test_the_latch_round_trips_an_unconfirmed_alert() -> None:
    """latch_record writes `unconfirmed` only for an alert not shown while a card
    of it may be in the drawer (st["unconfirmed"], set by _raise), so every
    other record is the one earlier versions wrote;
    a shown or unconfirmed latch is trusted, a refused one is not, and the
    restore marks an unconfirmed one."""
    now = 1_800_000_000.0
    base = {"alerted": "critical", "reasons": ["x"], "at": now - 60}
    rec = dh.latch_record({**base, "announced": False, "unconfirmed": True})
    check(f"round trip: unconfirmed written ({rec})", rec.get("unconfirmed") is True)
    check("round trip: shown wins over unconfirmed",
          "unconfirmed" not in dh.latch_record({**base, "announced": True, "unconfirmed": True}))
    check("round trip: refused has no key",
          "unconfirmed" not in dh.latch_record({**base, "announced": False}))
    check("round trip: an unconfirmed latch is trusted", dh._latch_trusted(rec, now))
    check("round trip: a refused one is not",
          not dh._latch_trusted({**rec, "unconfirmed": False}, now))
    check("round trip: unconfirmed must be exactly true",
          not dh._latch_trusted({**rec, "unconfirmed": 1}, now))
    st: dict = {}
    dh.restore_latch(st, rec, now)
    check(f"round trip: restored, out, marked ({st})",
          st.get("alerted") == "critical" and st.get("restored_unconfirmed") is True
          and st.get("announced") is False and st.get("unconfirmed") is True)
    st = {}
    dh.restore_latch(st, {**rec, "announced": True}, now)
    check("round trip: a shown latch is restored unmarked",
          "restored_unconfirmed" not in st and st.get("announced") is True)


def test_an_alert_raised_with_alerts_off_is_raised_after_a_restart() -> None:
    """device_health_alerts off: the latch is kept but not shown, also after
    the cycles that follow (two here). Turning the option on takes a restart,
    and then the condition is raised, not taken for an alert already out; a
    device already back posts nothing."""
    off = {"env": {"DEVICE_HEALTH_ALERTS": "false"}}
    for life_2, want in ((_run(lambda k: True, cycles=6), [(5, _GW_CRIT)]),
                         (_run(lambda k: False, cycles=6), [])):
        (r1, r2), _state = _lives(_run(lambda k: k >= 2, cycles=11, **off), life_2)
        check("muted: precondition — nothing shown", r1[1] == [])
        check("muted: the latch is kept, and says it was not shown",
              (r1[2] or {}).get("gateway", {}).get("alerted") == "critical"
              and r1[2]["gateway"].get("announced") is False)
        check(f"muted: after the restart with alerts on -> {want}", _gw_of(r2) == want)


def test_a_poor_call_alert_that_lapses_after_a_restart_says_it_lapsed() -> None:
    """Only a poor-call reason clears with nothing new measured: the call ages
    out of the 15-minute window. The poor call ends at 150 s and raises
    'degraded' at 360 s; the add-on restarts 100 s after the read at 960 s,
    so the call is 910 s old at the restarted process's first read, out of
    the window. The call the alert rests on is kept with the latch, so that
    clear is still titled 'alert lapsed'; a newer good call that ended during
    the restart is still a recovery."""
    def lives(newer_at=None):
        state, clk1 = _state_file(), _Clock()
        stop = clk1.start_wall + 150

        def probe(*a, **k):
            now = clk.time()
            if now < stop:
                return dict(_HEALTHY_SNAP)
            newer = newer_at is not None and now >= clk1.start_wall + newer_at
            end = clk1.start_wall + newer_at if newer else stop
            return {**_HEALTHY_SNAP, "last_mos": 4.4 if newer else 2.2,
                    "last_mos_age_s": int(now - end), "last_mos_end_ts": end,
                    "last_mos_ledger_tx": "impaired"}
        env = {"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"}
        tl1, tl2 = [], []
        clk = clk1
        _drive_loop(_reg_rollup(False), 9, interval=120, clock=clk1, env=env, timeline=tl1,
                    probe=probe, mod=_process(), state_path=state)
        saved = _saved(state)["cordless"]
        clk = _Clock(wall=clk1.time() + 100, mono=clk1.mono + 100)
        _drive_loop(_reg_rollup(False), 2, interval=120, clock=clk, env=env, timeline=tl2,
                    probe=probe, mod=_process(), state_path=state)
        cl = lambda tl: [(c, t) for c, t, _m in tl if "cordless" in t]  # noqa: E731
        return cl(tl1), saved, cl(tl2), stop
    first, saved, second, stop = lives()
    check("lapse: precondition — run 1 raises the poor-call 'degraded' and leaves it out",
          first == [(3, _CL_DEG)])
    check(f"lapse: the call it rests on is saved with it, by its own end stamp ({saved})",
          isinstance(saved.get("call_end"), (int, float)) and saved["call_end"] == stop)
    check(f"lapse: the restarted process's first read finds it aged out: 'alert lapsed', not "
          f"'recovered' ({second})", second == [(0, _CL_LAPSED)])
    _f, _s, second, _stop = lives(newer_at=1000)
    check(f"lapse: control — a newer good call that ended during the restart is a recovery "
          f"({second})", second == [(0, _CL_OK)])


def test_the_alert_latches_round_trip_and_degrade_safely() -> None:
    import io
    import tempfile
    d = tempfile.mkdtemp(prefix="sb-devhealth-")
    p = os.path.join(d, "sub", "devhealth-alerts.json")
    now = 1794103912.0
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        missing = dh.load_alert_latches(p, now)
    finally:
        sys.stderr = real_err
    check("latch file: a missing file is no latch, silently", missing == {} and err.getvalue() == "")
    gw = {"alerted": "critical", "reasons": ["all 8 gateway ports down — the GXW gateway likely "
                                             "lost power or its uplink"],
          "at": int(now) - 60, "announced": True, "call_end": None}
    cl = {"alerted": "degraded", "reasons": [f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"],
          "at": int(now) - 60, "announced": True, "call_end": now - 90}
    check("latch file: written, nested directory created",
          dh.save_alert_latches({"gateway": gw, "cordless": cl}, p) is True)
    check("latch file: no temporary file left beside it", os.listdir(os.path.dirname(p))
          == ["devhealth-alerts.json"])
    check("latch file: read back, both devices", dh.load_alert_latches(p, now)
          == {"gateway": gw, "cordless": cl})
    check("latch file: the bound is 7 days", dh.ALERT_STATE_MAX_AGE_S == 7 * 86400)
    check("latch file: one just inside 7 days is trusted",
          dh.save_alert_latches({"gateway": {**gw, "at": int(now) - 7 * 86400 + 60}}, p)
          and "gateway" in dh.load_alert_latches(p, now))
    check("latch file: one exactly 7 days old is still trusted",
          dh.save_alert_latches({"gateway": {**gw, "at": int(now) - 7 * 86400}}, p)
          and "gateway" in dh.load_alert_latches(p, int(now)))
    # A save that fails part-way (json writes as it encodes, and a set cannot
    # be encoded) leaves the previous file whole: it is written beside it and
    # moved into place.
    dh.save_alert_latches({"gateway": gw}, p)
    check("latch file: a save that fails part-way returns False...",
          dh.save_alert_latches({"gateway": {**gw, "reasons": {"not", "json"}}}, p) is False)
    check("latch file: ...and the latch saved before it still reads back",
          dh.load_alert_latches(p, now) == {"gateway": gw})
    # Each junk record is otherwise trusted, so only the check it is named for
    # can reject it, and the gateway beside it is still restored.
    junk = {"not a level": {"alerted": "yes"}, "ok is not an alert": {"alerted": "ok"},
            "not shown": {"announced": False}, "shown as a string": {"announced": "yes"},
            "shown missing": {"announced": None}, "undated": {"at": None},
            "dated by a string": {"at": "x"}, "dated by a bool": {"at": True},
            "older than 7 days": {"at": int(now) - 7 * 86400 - 1},
            "reasons not a list": {"reasons": "x"}, "a reason not text": {"reasons": [1]},
            "call end not a number": {"call_end": "x"}, "call end a bool": {"call_end": True},
            "boot not text": {"boot": 1}}
    for why, bad in junk.items():
        err = io.StringIO()
        try:
            sys.stderr = err
            dh.save_alert_latches({"gateway": gw, "cordless": {**cl, **bad}}, p)
            got = dh.load_alert_latches(p, now)
        finally:
            sys.stderr = real_err
        log = err.getvalue()
        check(f"latch file: a cordless latch {why} is not trusted, the gateway's is",
              got == {"gateway": gw})
        check(f"latch file: ...logged once, naming the device and no value ({log!r})",
              log.count("\n") == 1 and "cordless" in log and "MOS" not in log
              and str(int(now) - 60) not in log)
    for text in ("not json", "[1, 2]", '"a string"', ""):
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        err = io.StringIO()
        try:
            sys.stderr = err
            got = dh.load_alert_latches(p, now)
        finally:
            sys.stderr = real_err
        check(f"latch file: {text!r} reads as no latch, logged once",
              got == {} and err.getvalue().count("\n") == 1)
    err = io.StringIO()
    try:
        sys.stderr = err
        dh.save_alert_latches({"gateway": dh.latch_record({}), "cordless": dh.latch_record({})}, p)
        cleared = dh.load_alert_latches(p, now)
    finally:
        sys.stderr = real_err
    check("latch file: a cleared latch is no latch, silently", cleared == {} and err.getvalue() == "")
    check("latch file: an unwritable path returns False, never raises",
          dh.save_alert_latches({"gateway": gw}, os.path.join(p, "under-a-file", "x.json")) is False)
    # What is saved: the alert, its reasons, when, whether shown, and for a
    # poor call alone the call it rests on. No counters.
    st = {"alerted": "critical", "level": "critical", "cycles": 3, "sample": 1000.0,
          "reasons": [dh.UNREGISTERED_REASON], "at": now - 5.5, "announced": True,
          "mos_call_end": now - 400}
    rec = dh.latch_record(st)
    check(f"record: exactly the latch, no counters ({rec})",
          rec == {"alerted": "critical", "reasons": [dh.UNREGISTERED_REASON],
                  "at": int(now - 5.5), "announced": True, "call_end": None, "boot": None})
    mos = dh.latch_record({**st, "alerted": "degraded",
                           "reasons": [f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"]})
    check("record: a poor call alone keeps the call it rests on", mos["call_end"] == now - 400)
    check("record: no alert out is the cleared latch",
          dh.latch_record({"alerted": None, "level": "degraded", "reasons": ["x"], "at": now,
                           "announced": True})
          == {"alerted": None, "reasons": [], "at": None, "announced": False, "call_end": None})
    restored = {}
    dh.restore_latch(restored, cl, now)
    check(f"restore: alerted, level, reasons and the call; counting starts over ({restored})",
          restored.get("alerted") == restored.get("level") == "degraded"
          and restored.get("cycles", 0) == 0 and restored.get("reasons") == cl["reasons"]
          and restored.get("mos_call_end") == cl["call_end"]
          and restored.get("announced") is True and restored.get("at") == cl["at"]
          and "sample" not in restored)
    check("restore: run() loads the latches at its start",
          "load_alert_latches(" in __import__("inspect").getsource(dh.run))


def test_the_boot_id_is_read_safely_and_a_latch_is_restored_only_on_its_own_boot(tmp_path) -> None:
    import io
    check("boot id: the kernel's", dh.BOOT_ID_PATH == "/proc/sys/kernel/random/boot_id")
    f = tmp_path / "boot_id"
    f.write_text(_BOOT_A + "\n", encoding="ascii")
    check("boot id: the file's id, without its newline", dh.read_boot_id(str(f)) == _BOOT_A)
    for text in ("", "\n", "  \n"):
        f.write_text(text, encoding="ascii")
        check(f"boot id: {text!r} is unknown", dh.read_boot_id(str(f)) is None)
    f.write_bytes(b"\xff\xfe\n")
    check("boot id: undecodable is unknown, never raises", dh.read_boot_id(str(f)) is None)
    check("boot id: no such file is unknown, never raises",
          dh.read_boot_id(str(tmp_path / "missing")) is None)
    check("boot id: a directory is unknown, never raises", dh.read_boot_id(str(tmp_path)) is None)
    now = 1794103912.0
    p = str(tmp_path / "devhealth-alerts.json")
    gw = {"alerted": "critical", "reasons": ["all 8 gateway ports down"], "at": int(now) - 60,
          "announced": True, "call_end": None, "boot": _BOOT_A}
    cl = {**gw, "reasons": [dh.UNREGISTERED_REASON], "boot": _BOOT_B}
    dh.save_alert_latches({"gateway": gw, "cordless": cl}, p)
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        got = dh.load_alert_latches(p, now, boot=_BOOT_A)
    finally:
        sys.stderr = real_err
    log = err.getvalue()
    check(f"boot: raised on this boot, restored; on another, not ({got})", got == {"gateway": gw})
    check(f"boot: ...logged once, naming the device and no boot id ({log!r})",
          log.count("\n") == 1 and "saved cordless alert" in log and "host reboot" in log
          and _BOOT_A not in log and _BOOT_B not in log)
    check("boot: no boot id now -> both restored, as before",
          dh.load_alert_latches(p, now, boot=None) == {"gateway": gw, "cordless": cl})
    dh.save_alert_latches({"gateway": {**gw, "boot": None}}, p)
    check("boot: one saved with no boot id is restored on any boot",
          dh.load_alert_latches(p, now, boot=_BOOT_B) == {"gateway": {**gw, "boot": None}})
    st = {"alerted": "critical", "level": "critical", "reasons": ["x"], "at": now,
          "announced": True}
    check("record: an alert is saved with the boot it was raised on",
          dh.latch_record(st, _BOOT_A)["boot"] == _BOOT_A)
    check("record: no alert out is the cleared latch, with no boot",
          dh.latch_record({}, _BOOT_A)
          == {"alerted": None, "reasons": [], "at": None, "announced": False, "call_end": None})


def test_keeping_the_latches_saves_changes_and_logs_each_run_of_failures_once() -> None:
    import io
    answers, saves = [], []
    real_save = dh.save_alert_latches

    def scripted(latches, path=None):
        saves.append(latches["gateway"]["alerted"])
        return answers.pop(0)
    err, real_err = io.StringIO(), sys.stderr
    written: dict = {"latches": {"cordless": dh.latch_record({}), "gateway": dh.latch_record({})}}
    cst, gst = {}, {}
    try:
        sys.stderr, dh.save_alert_latches = err, scripted
        dh.keep_alert_latches(written, cst, gst)
        check("keep: nothing changed, nothing saved", saves == [])
        gst.update(alerted="critical", reasons=["x"], at=1000.0, announced=True)
        answers[:] = [False, False, True, False]
        for _ in range(3):
            dh.keep_alert_latches(written, cst, gst)
        check("keep: a failed save is tried again each cycle until it succeeds",
              saves == ["critical"] * 3 and written["latches"]["gateway"]["alerted"] == "critical")
        dh.keep_alert_latches(written, cst, gst)
        check("keep: once saved, an unchanged latch is not saved again", len(saves) == 3)
        gst["alerted"] = None
        dh.keep_alert_latches(written, cst, gst)
        lines = err.getvalue().count("could not save")
        check(f"keep: one line per run of failures: the first two, then the one after a "
              f"success ({lines})", lines == 2 and len(saves) == 4)
        gst.update(alerted="critical", at=float("inf"))       # int() of it raises
        err.truncate(0), err.seek(0)
        written["failing"] = False
        dh.keep_alert_latches(written, cst, gst)
        check("keep: a latch that cannot even be built is a failure, logged, never raised",
              err.getvalue().count("could not save") == 1)
    finally:
        sys.stderr, dh.save_alert_latches = real_err, real_save


def test_a_failed_latch_write_is_logged_once_and_the_loop_runs_on() -> None:
    import io
    import tempfile
    blocker = os.path.join(tempfile.mkdtemp(prefix="sb-devhealth-"), "a-file")
    with open(blocker, "w", encoding="utf-8") as fh:
        fh.write("x")
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        tl: list = []
        sets, _n = _drive_loop(_gw_sampled(lambda k: k in (2, 3)), 11, interval=120,
                               env={"CORDLESS_EXT": "19"}, timeline=tl, mod=_process(),
                               state_path=os.path.join(blocker, "devhealth-alerts.json"))
    finally:
        sys.stderr = real_err
    log = err.getvalue()
    check("write failure: the alert and its recovery still go out, every cycle runs",
          [(c, t) for c, t, _m in tl] == [(8, _GW_CRIT), (10, _GW_OK)]
          and len([e for e, _s, _a in sets if e == "sensor.switchboard_gateway_health"]) == 11)
    # Two lines in all: the start could not read that path either (a file
    # stands where its directory should be), and the saves, tried on every
    # cycle from the first (it writes over a file it could not read), failed
    # as one run of failures.
    check(f"write failure: logged once for the run of failures, with no path or value ({log!r})",
          log.count("could not save") == 1 and log.count("unreadable") == 1
          and log.count("\n") == 2 and blocker not in log)


def test_the_latch_file_is_written_on_each_change_and_only_then() -> None:
    mod, state, writes = _process(), _state_file(), []
    real_save = mod.save_alert_latches

    def counting(latches, path=None):
        writes.append(json.loads(json.dumps(latches)))
        return real_save(latches, path)
    mod.save_alert_latches = counting
    tl: list = []
    _drive_loop(_gw_sampled(lambda k: k in (2, 3)), 12, interval=120, env={"CORDLESS_EXT": "19"},
                timeline=tl, mod=mod, state_path=state)
    check("writes: precondition — one CRITICAL and its recovery",
          [(c, t) for c, t, _m in tl] == [(8, _GW_CRIT), (10, _GW_OK)])
    # Each written before its card is posted, and again with what became of it
    # (v0.130.9).
    check(f"writes: four writes in twelve cycles, the alert's two and its clearing's ({writes})",
          [(w["gateway"]["alerted"], w["gateway"]["announced"], w["gateway"].get("unconfirmed"),
            "owed" in w["gateway"]) for w in writes]
          == [("critical", False, True, False), ("critical", True, None, False),
              (None, False, None, True), (None, False, None, False)])
    # A restart that restores the alert takes it as already saved: nothing is
    # written while the gateway stays down, then its recovery's two writes.
    clk = _Clock()
    _drive_loop(_gw_sampled(lambda k: k >= 2), 9, interval=120, clock=clk,
                env={"CORDLESS_EXT": "19"}, mod=_process(), state_path=state)
    mod, writes, tl = _process(), [], []
    real_save = mod.save_alert_latches             # counting reads both names afresh
    mod.save_alert_latches = counting
    _drive_loop(_gw_sampled(lambda k: k < 3), 11, interval=120, env={"CORDLESS_EXT": "19"},
                clock=_Clock(wall=clk.time() + 60, mono=clk.mono + 60), timeline=tl, mod=mod,
                state_path=state)
    check("writes: precondition — restored while still down, then one recovery",
          [(c, t) for c, t, _m in tl] == [(8, _GW_OK)])
    check(f"writes: after the restart, the clearing's two alone ({writes})",
          [(w["gateway"]["alerted"], "owed" in w["gateway"]) for w in writes]
          == [(None, True), (None, False)])


def test_a_restored_alert_closes_at_the_first_reading_that_can_clear_it_at_every_phase() -> None:
    """The measurement the docs state. Both alerts are out at the restart and
    both devices are back. rtpmon's first new sample lands at a phase of up to
    a whole 300 s interval after the start (the previous instance's rollup
    reads unknown until then). The gateway's card closes on the first read
    after the 360 s grace, 360 s after the start, at every phase; the
    cordless's on the first read of that new sample, so at most 360 s after
    the start."""
    import math
    gw_at, cl_at = {}, {}
    for offset in range(0, 300, 20):
        (r1, r2), _s = _lives(_run(lambda k: k >= 2, cycles=9, cordless_in=lambda k: k >= 2),
                              _run(lambda k: False, cycles=5, offset=float(offset)))
        check(f"phase {offset}: precondition — both alerts out at the restart",
              _gw_of(r1) == [(8, _GW_CRIT)] and _cl_of(r1) == [(8, _CL_CRIT)])
        gw_at[offset] = [c * 120 for c, t in _gw_of(r2) if t == _GW_OK]
        cl_at[offset] = [c * 120 for c, t in _cl_of(r2) if t == _CL_OK]
    check(f"phases: the gateway's card closes 360 s after the start at every phase ({gw_at})",
          all(v == [360] for v in gw_at.values()))
    check(f"phases: the cordless's on the first read of the first new sample ({cl_at})",
          all(v == [120 * math.ceil(o / 120)] for o, v in cl_at.items()))
    check("phases: ...so 0 to 360 s after the start",
          (min(v[0] for v in cl_at.values()), max(v[0] for v in cl_at.values())) == (0, 360))
    root = _SRC.parents[5]
    flat = lambda p: " ".join(p.read_text(encoding="utf-8").split())  # noqa: E731
    page = flat(root / "docs" / "reference" / "health-monitoring.md")
    # The release that states it may have been rotated into the archive.
    log = flat(root / "CHANGELOG.md") + " " + flat(root / "CHANGELOG-ARCHIVE.md")
    check("phases: the health monitoring page states both, counted from the start",
          "a restored gateway alert clears 360 s after the start" in page
          and "0 to 360 s after the start, by that sample's phase" in page)
    check("phases: the changelog states the gateway's, counted from the start",
          "clears on the first sample read after the grace, 360 s after the start" in log)


# --------------------------------------------------------------------------- #
# v0.119.1, the latch file hardened. /data/state is writable by the asterisk
# user and devhealth runs as root, so whatever the file holds must never stop
# the loop, and a save must never write through a name planted beside it.
# --------------------------------------------------------------------------- #
_START = int(_Clock().start_wall)          # the start of _lives' first run
_HUGE = "9" * 400                          # a JSON integer too large for a float
# JSON nested too deep for json.load, which raises RecursionError (not a
# ValueError) on it: at the recursion limit, or, from Python 3.14, once the C
# stack runs short.
_DEEP = "[" * 10 ** 6 + "]" * 10 ** 6


def _planted(text):
    """A latch file holding `text`, as anything that can write /data/state
    could leave it."""
    state = _state_file()
    with open(state, "w", encoding="utf-8") as fh:
        fh.write(text)
    return state


def _gw_latch(**kw):
    """A gateway latch that _lives' first run would restore: shown, raised 10
    minutes before its start, on its boot."""
    return {"alerted": "critical", "reasons": ["all 8 gateway ports down"], "at": _START - 600,
            "announced": True, "call_end": None, "boot": _BOOT_A, **kw}


def _with(rec_json, token):
    """`rec_json` with its "@" placeholder replaced by a raw JSON token."""
    return rec_json.replace('"@"', token)


def test_no_saved_alert_file_can_stop_the_loop() -> None:
    """A parseable latch dated 1e400 (infinity) passed the 7-day check, since
    now minus infinity is below any bound, and was restored; run()'s start
    then raised OverflowError saving it back as an integer. devhealth died at
    every start and s6 restarted it into the same file, so device health was
    gone until the file was removed. A date or a poor call's end too large for
    a float, and a file nested too deep to parse, stopped it the same way.
    Each is now ignored with one line and no value, and a gateway still down
    is raised as at a start with no latch, on the second sample read after the
    grace (600 s)."""
    import io
    mos = f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"
    gw_at = json.dumps({"gateway": _gw_latch(at="@")})
    cl_end = json.dumps({"cordless": _gw_latch(alerted="degraded", reasons=[mos], call_end="@")})
    files = {"dated by infinity": _with(gw_at, "1e400"),
             "dated by a number too large for a float": _with(gw_at, _HUGE),
             "a poor call ending at a number too large for a float": _with(cl_end, _HUGE),
             "nested too deep to parse": _DEEP}
    for why, text in files.items():
        err, real_err = io.StringIO(), sys.stderr
        try:
            sys.stderr = err
            (r1,), _s = _lives(_run(lambda k: True, cycles=6), state=_planted(text))
        finally:
            sys.stderr = real_err
        log = err.getvalue()
        states = [st for e, st, _a in r1[0] if e == "sensor.switchboard_gateway_health"]
        check(f"{why}: the loop runs every cycle ({len(states)})", len(states) == 6)
        check(f"{why}: nothing restored; the gateway still down is raised afresh ({_gw_of(r1)})",
              _gw_of(r1) == [(5, _GW_CRIT)])
        check(f"{why}: one line, naming no value ({log!r})",
              log.count("\n") == 1 and "saved" in log and _HUGE not in log
              and "1e400" not in log and "MOS" not in log)


def test_a_saved_alert_dated_after_the_start_is_not_restored() -> None:
    """An alert is dated when it is raised, so a latch dated after the start
    of the process reading it was not left by the one before. It passed the
    7-day bound all the same (now minus a later time is negative), and a
    gateway still down raised no card. It is ignored now and the condition is
    raised afresh (600 s); a latch dated before the start is still restored."""
    for ahead, want in ((60, [(5, _GW_CRIT)]), (3600, [(5, _GW_CRIT)]),
                        (400 * 86400, [(5, _GW_CRIT)]), (-600, [])):
        state = _planted(json.dumps({"gateway": _gw_latch(at=_START + ahead, ports=_GW)}))
        (r1,), _s = _lives(_run(lambda k: True, cycles=6), state=state)
        check(f"dated {ahead:+} s from the start: still down -> {want} ({_gw_of(r1)})",
              _gw_of(r1) == want)


def test_a_saved_latch_needs_finite_times() -> None:
    """The load's own checks: a date that is not a finite number up to now, or
    a poor call's end that is not a finite number, is not trusted,
    and the check never raises. Each record is otherwise trusted, so only the
    time named can reject it, and the gateway beside it is still restored."""
    import io
    import tempfile
    p = os.path.join(tempfile.mkdtemp(prefix="sb-devhealth-"), "devhealth-alerts.json")
    now = 1794103912.0
    gw = {"alerted": "critical", "reasons": ["all 8 gateway ports down"], "at": int(now) - 60,
          "announced": True, "call_end": None, "boot": None}
    cl = {"alerted": "degraded", "reasons": [f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"],
          "at": int(now) - 60, "announced": True, "call_end": now - 90, "boot": None}
    check("finite: precondition — both trusted",
          dh.save_alert_latches({"gateway": gw, "cordless": cl}, p)
          and dh.load_alert_latches(p, now) == {"gateway": gw, "cordless": cl})
    bad = {"dated NaN": {"at": float("nan")}, "dated infinity": {"at": float("inf")},
           "dated minus infinity": {"at": float("-inf")},
           "dated by an integer too large for a float": {"at": 10 ** 400},
           "dated a second after now": {"at": int(now) + 1},
           "dated a year after now": {"at": int(now) + 365 * 86400},
           "a call end of NaN": {"call_end": float("nan")},
           "a call end of infinity": {"call_end": float("inf")},
           "a call end too large for a float": {"call_end": 10 ** 400}}
    real_err = sys.stderr
    for why, change in bad.items():
        err = io.StringIO()
        try:
            sys.stderr = err
            dh.save_alert_latches({"gateway": gw, "cordless": {**cl, **change}}, p)
            got = dh.load_alert_latches(p, now)
        except Exception as e:  # noqa: BLE001 — the point is that it never raises
            got = e
        finally:
            sys.stderr = real_err
        check(f"finite: a cordless latch {why} is not trusted, the gateway's is ({got!r})",
              got == {"gateway": gw})
        check(f"finite: ...logged once, naming the device ({err.getvalue()!r})",
              err.getvalue().count("\n") == 1 and "cordless" in err.getvalue())
    check("finite: a latch dated exactly now is trusted",
          dh.save_alert_latches({"gateway": {**gw, "at": int(now)}}, p)
          and "gateway" in dh.load_alert_latches(p, int(now)))


def test_a_saved_alert_that_is_ignored_is_cleared_from_the_file() -> None:
    """The first cycle compared against the state run() starts with, which is
    cleared when nothing was restored. So a latch ignored at the start was
    never written over: it stayed in the file, and its line was logged again
    at every later start. The first cycle now rewrites the file whenever it
    holds anything else, as when one device's latch is restored and the
    other's ignored; a file holding no latch, or the one restored, is not
    written (test_the_latch_file_is_written_on_each_change_and_only_then)."""
    import io
    cleared = {"cordless": dh.latch_record({}), "gateway": dh.latch_record({})}
    files = {"not shown": json.dumps({"gateway": _gw_latch(announced=False)}),
             "over 7 days old, its boot not saved":
                 json.dumps({"gateway": _gw_latch(at=_START - 8 * 86400, boot=None)}),
             "over 7 days old, raised before a host reboot":
                 json.dumps({"gateway": _gw_latch(at=_START - 8 * 86400, boot=_BOOT_B)}),
             "raised before a host reboot": json.dumps({"gateway": _gw_latch(boot=_BOOT_B)}),
             "dated after the start": json.dumps({"gateway": _gw_latch(at=_START + 3600)}),
             "dated by infinity": _with(json.dumps({"gateway": _gw_latch(at="@")}), "1e400"),
             "not JSON": "not json",
             "a device record that is not an object": json.dumps({"gateway": [1, 2]})}
    # (the file, whether the gateway is down, what the file holds after a start)
    cases = {why: (text, False, cleared) for why, text in files.items()}
    # The gateway's latch restored, its ports still down, beside a cordless
    # latch that is ignored (not shown): the cordless's is cleared, and the
    # gateway's kept as it was.
    unshown = _gw_latch(reasons=[dh.UNREGISTERED_REASON], announced=False)
    cases["the cordless's not shown, beside the gateway's restored"] = (
        json.dumps({"gateway": _gw_latch(), "cordless": unshown}), True,
        {"cordless": dh.latch_record({}), "gateway": _gw_latch()})
    real_err = sys.stderr
    for why, (text, down, want) in cases.items():
        state, logs = _planted(text), []
        for _start in range(2):
            err = io.StringIO()
            try:
                sys.stderr = err
                _lives(_run(lambda k, down=down: down, cycles=2), state=state)
            finally:
                sys.stderr = real_err
            logs.append(err.getvalue())
            with open(state, encoding="utf-8") as fh:
                held = fh.read()
            check(f"{why}: after start {_start + 1}, the file holds no ignored latch "
                  f"({held[:80]!r})", json.loads(held) == want)
        check(f"{why}: the first start says why, once ({logs[0]!r})", logs[0].count("\n") == 1)
        check(f"{why}: the next start says nothing ({logs[1]!r})", logs[1] == "")


_AGED_AT = _START - 8 * 86400
_NOTE = " The latest alert is not recorded as shown, so it may not have been."


def _of_device(life, device):
    label = "gxw gateway" if device == "gateway" else "cordless"
    return [(c, t, m) for c, t, m in life[1] if label in t]


def test_a_device_alert_of_over_a_week_is_closed_after_the_restart_that_ended_it() -> None:
    """v0.130.10. An alert out for 8 days (a wrong cordless_password, a gateway
    off), ended by the restart that corrected it. The saved latch was ignored
    for its age, and the card stayed up for good. Raised on this very host
    boot, it is restored: the recovery closes it, with the note only when the
    alert is not recorded as shown, and the next start posts nothing. The
    start says which it is."""
    probed = {"env": {"CORDLESS_IP": "192.0.2.1"}, "probe": lambda *a, **k: dict(_HEALTHY_SNAP)}
    cases = (("gateway", _gw_latch(at=_AGED_AT), {}, (3, _GW_OK)),
             ("cordless", _gw_latch(at=_AGED_AT, reasons=[dh.UNREGISTERED_REASON]), {}, (0, _CL_OK)),
             ("cordless", _gw_latch(at=_AGED_AT, alerted="degraded", reasons=[dh.API_REASON]),
              probed, (0, _CL_OK)),
             ("cordless", _gw_latch(at=_AGED_AT, alerted="degraded", call_end=_AGED_AT - 100,
                                    reasons=[f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"]),
              probed, (0, _CL_LAPSED)))
    for device, latch, how, want in cases:
        for name, rec, note in (("shown", latch, False),
                                ("not shown", {**latch, "announced": False, "unconfirmed": True},
                                 True)):
            why = f"8 days, {device} ({latch['reasons'][0][:20]}), {name}"
            ((r1, r2), _s), log = _logged(lambda rec=rec, how=how, device=device: _lives(
                _run(lambda k: False, cycles=6, **how), _run(lambda k: False, cycles=6, **how),
                state=_planted(json.dumps({device: rec}))))
            got = _of_device(r1, device)
            check(f"{why}: closed, once ({got})", [(c, t) for c, t, _m in got] == [want])
            check(f"{why}: the note only if it was not shown ({got[0][2]!r})",
                  got[0][2].endswith(_NOTE) is note)
            check(f"{why}: cleared, and nothing at the next start ({r1[2]}, {r2[1]})",
                  r1[2][device] == dh.latch_record({}) and r2[1] == [])
            check(f"{why}: the start says which it is, and ignores nothing ({log!r})",
                  log.count(f"restored the {device} {latch['alerted']} alert raised before the "
                            "restart, " + ("not recorded as shown" if note else
                                           "more than 7 days ago") + ": with device health "
                            "alerts on") == 1 and "ignoring" not in log)


def test_a_device_still_unhealthy_a_week_on_is_raised_again_after_a_restart() -> None:
    """The other half of the 7 days: an alert that old holds nothing back, shown
    or not, at its own level or a milder one. It is raised again over its card,
    once, and dated then, so the restart after it takes it for one already
    out."""
    for name, change in (("shown", {}), ("not shown", {"announced": False, "unconfirmed": True})):
        for what, down, want in (("still down", lambda k: True, _GW_CRIT),
                                 ("a port still down", lambda k: ["11"], _GW_DEG)):
            (r1, r2, r3), _s = _lives(
                _run(down, cycles=9), _run(down, cycles=9), _run(lambda k: False, cycles=6),
                state=_planted(json.dumps({"gateway": _gw_latch(at=_AGED_AT, **change)})))
            check(f"8 days on, {name}, {what}: raised again, once ({_gw_of(r1)})",
                  _gw_of(r1) == [(5, want)])
            saved = r1[2]["gateway"]
            check(f"8 days on, {name}, {what}: saved as shown, dated now ({saved})",
                  saved["announced"] is True and saved["at"] > _START)
            check(f"8 days on, {name}, {what}: held at the next start, then closed "
                  f"({_gw_of(r2)}, {_gw_of(r3)})",
                  _gw_of(r2) == [] and _gw_of(r3) == [(3, _GW_OK)])
        # Raised again and refused, with nothing to retry it: its earlier card may
        # still be up, so the recovery after the next restart closes it.
        (r1, r2), _s = _lives(
            _run(lambda k: True, cycles=9, notify_ok=False, retry=False),
            _run(lambda k: False, cycles=6),
            state=_planted(json.dumps({"gateway": _gw_latch(at=_AGED_AT, **change)})))
        check(f"8 days on, {name}, refused: may still be up ({r1[2]['gateway']})",
              r1[2]["gateway"]["announced"] is False
              and r1[2]["gateway"].get("unconfirmed") is True)
        check(f"8 days on, {name}, refused: closed, with the note ({r2[1]})",
              _gw_of(r2) == [(3, _GW_OK)] and r2[1][0][2].endswith(_NOTE))


def test_an_aged_device_alert_waits_unwritten_and_its_recovery_is_owed() -> None:
    """Inside the startup grace nothing is judged, so the latch stays as it was
    and a second restart restores it again. A recovery refused, or not sent
    with alerts off, is owed like any other, its 7 days counted from the
    clear: the next start posts the late close."""
    rec = _gw_latch(at=_AGED_AT)
    (r1, r2), _s = _lives(_run(lambda k: False, cycles=2), _run(lambda k: False, cycles=6),
                          state=_planted(json.dumps({"gateway": rec,
                                                     "cordless": dh.latch_record({})})))
    check(f"8 days, stopped in the grace: the latch as it was ({r1[2]})",
          r1[1] == [] and r1[2]["gateway"] == rec)
    check(f"8 days, stopped in the grace: closed after the next start ({_gw_of(r2)})",
          _gw_of(r2) == [(3, _GW_OK)])
    for name, change, note in (("shown", {}, False),
                               ("not shown", {"announced": False, "unconfirmed": True}, True)):
        for why, how in (("refused", {"notify_ok": False, "retry": False}),
                         ("not sent", {"env": {"DEVICE_HEALTH_ALERTS": "false"}})):
            (r1, r2, r3), _s = _lives(
                _run(lambda k: False, cycles=6, **how), _run(lambda k: False, cycles=6),
                _run(lambda k: False, cycles=6),
                state=_planted(json.dumps({"gateway": _gw_latch(at=_AGED_AT, **change)})))
            owed = _owed(r1) or {}
            check(f"8 days, {name}, recovery {why}: owed, dated by the clear ({owed})",
                  owed.get("unconfirmed") is note and owed["cleared"] > _START)
            check(f"8 days, {name}, recovery {why}: the late close, once ({r2[1]}, {r3[1]})",
                  _gw_of(r2) == [(0, _GW_CLEARED)] and r3[1] == []
                  and r2[1][0][2].endswith(_NOTE) is note)


def _probe_seq(*snaps):
    """A probe that reads `snaps` in turn, then the last one."""
    left = list(snaps)
    return lambda *a, **k: dict(left.pop(0) if len(left) > 1 else left[0])


_REFUSED = {"reachable": True, "api_ok": False, "api_error": "refused", "api_error_detail": None}
_GONE = {"reachable": False, "api_ok": False}


def test_a_restored_registration_alert_does_not_silence_a_cordless_that_cannot_be_judged() -> None:
    """v0.130.10 review. An alert that rests on the registration is held while
    that is unknown, and nothing else was judged then. Restored where it
    stays unknown (link health off, no cordless_ext), one held every later
    alert of the cordless back at each start. One restored to hold nothing
    back is held against an 'ok' alone: two unhealthy readings in a row raise
    the cordless again, and a healthy probe closes nothing."""
    low = {**_HEALTHY_SNAP, "battery_pct": 5, "charging": False}
    cases = (("8 days old, shown", {"at": _AGED_AT}),
             ("8 days old, not shown", {"at": _AGED_AT, "announced": False, "unconfirmed": True}),
             ("10 minutes old, not shown", {"announced": False, "unconfirmed": True}))
    blind = (("link health off", {"stale": lambda c: True}, "19"), ("no cordless_ext", {}, ""))
    for name, change in cases:
        rec = _gw_latch(reasons=[dh.UNREGISTERED_REASON], **change)

        def life(*snaps, cycles=5, **how):
            env = {"CORDLESS_IP": "192.0.2.1", "CORDLESS_EXT": how.pop("ext")}
            (r1,), _s = _lives(_run(lambda k: False, cycles=cycles, env=env,
                                    probe=_probe_seq(*snaps), **how),
                               state=_planted(json.dumps({"cordless": rec})))  # noqa: B023
            return r1
        for why, how, ext in blind:
            for what, snap in (("unreachable", _GONE), ("battery 5%", low)):
                r1 = life(snap, ext=ext, **how)
                check(f"{name}, {why}, {what}: raised on the second reading ({_cl_of(r1)})",
                      _cl_of(r1) == [(1, _CL_CRIT)] and r1[2]["cordless"]["at"] >= _START
                      and r1[2]["cordless"]["reasons"] != [dh.UNREGISTERED_REASON])
            r1 = life(_HEALTHY_SNAP, ext=ext, **how)
            check(f"{name}, {why}, healthy on the LAN: neither closed nor raised, the latch as "
                  f"it was ({_cl_of(r1)})", _cl_of(r1) == [] and r1[2]["cordless"] == rec)
            r1 = life(_GONE, _HEALTHY_SNAP, _GONE, _HEALTHY_SNAP, _GONE, _HEALTHY_SNAP, cycles=6,
                      ext=ext, **how)
            check(f"{name}, {why}, one failed probe at a time: nothing ({_cl_of(r1)})",
                  _cl_of(r1) == [])
            r1 = life(low, _NO_BATTERY, low, ext=ext, **how)
            check(f"{name}, {why}, the battery unread between two low readings: raised "
                  f"({_cl_of(r1)})", _cl_of(r1) == [(2, _CL_CRIT)])
            weak = {**_HEALTHY_SNAP, "battery_pct": 25, "charging": False}
            r1 = life(_GONE, weak, _NO_BATTERY, weak, cycles=4, ext=ext, **how)
            check(f"{name}, {why}, unreachable first, then the same with a weaker battery: the "
                  f"count rests on the latest reading ({_cl_of(r1)})", _cl_of(r1) == [(3, _CL_DEG)])
        r1 = life(_HEALTHY_SNAP, ext="19", cycles=3)
        check(f"{name}, registered: closed ({_cl_of(r1)})", _cl_of(r1) == [(0, _CL_OK)])


# An alert restored after a restart, by whether its card was shown and its age:
# the three that hold nothing back, and the one that does.
_HOLDS_NOTHING = (("8 days old, shown", {"at": _AGED_AT}),
                  ("8 days old, not shown", {"at": _AGED_AT, "announced": False,
                                             "unconfirmed": True}),
                  ("10 minutes old, not shown", {"announced": False, "unconfirmed": True}))
_HOLDS = ("10 minutes old, shown", {})
_ON_LAN = {"CORDLESS_IP": "192.0.2.1", "CORDLESS_EXT": "19"}
_WEAK = {**_HEALTHY_SNAP, "battery_pct": 25, "charging": False}
_DYING = {**_HEALTHY_SNAP, "battery_pct": 5, "charging": False}


def _cl_life(reasons, change, *snaps, cycles, alerted="critical", env=_ON_LAN, **how):
    """One life from a saved cordless latch, the handset read as `snaps`: the
    cards, the sensor's (state, reasons) by cycle, and the life."""
    rec = _gw_latch(alerted=alerted, reasons=reasons, **change)
    (r1,), _s = _lives(_run(how.pop("ports", lambda k: False), cycles=cycles, env=env,
                            probe=_probe_seq(*snaps), **how),
                       state=_planted(json.dumps({"cordless": rec})))
    return (_cl_of(r1), [(st, a["reasons"]) for e, st, a in r1[0]
                         if e == "sensor.switchboard_cordless_health"], r1)


def test_a_registration_alert_held_through_a_blind_read_keeps_its_level_on_the_sensor() -> None:
    """Inside the startup grace a cycle with nothing to probe shows what the
    alert restored after a restart rests on, so one blind read of a weak
    battery must not turn the "not registered" critical into a degraded one.
    The battery stays on beside it until it is read again."""
    unreg = ("critical", [dh.UNREGISTERED_REASON])
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        cards, sensor, _r = _cl_life(
            [dh.UNREGISTERED_REASON], change, _WEAK, cycles=7, cordless_in=lambda k: True,
            stale=lambda c: c == 0, env={"CORDLESS_EXT": "19"},
            contact_at=lambda c, _clk: "192.0.2.1" if c == 0 else None)
        check(f"{name}: precondition, the blind read showed the battery alone ({sensor})",
              sensor[0][0] == "degraded" and len(sensor[0][1]) == 1
              and sensor[0][1][0].startswith(dh.BATTERY_REASON))
        check(f"{name}: then the alert's own level and reason, the battery beside it ({sensor})",
              sensor[1:] == [("critical", unreg[1] + sensor[0][1])] * 4 + [unreg] * 2)
        check(f"{name}: the cards ({cards})",
              cards == ([] if (name, change) == _HOLDS else [(5, _CL_CRIT)]))


def test_a_cordless_still_unregistered_a_week_on_is_raised_again() -> None:
    """On the second sample read after the grace, as for one unregistered at the
    start with no alert saved."""
    for name, change in _HOLDS_NOTHING:
        cards, sensor, r1 = _cl_life([dh.UNREGISTERED_REASON], change, _HEALTHY_SNAP, cycles=9,
                                     cordless_in=lambda k: True, env={"CORDLESS_EXT": "19"})
        check(f"{name}: saved with its reason once ({r1[2]['cordless']})",
              r1[2]["cordless"]["reasons"] == [dh.UNREGISTERED_REASON])
        check(f"{name}: raised once, on its own gate ({cards})", cards == [(5, _CL_CRIT)])
        check(f"{name}: the sensor says so throughout ({sensor})",
              sensor == [("critical", [dh.UNREGISTERED_REASON])] * 9)


def test_a_registration_alert_is_not_closed_by_a_blind_read_after_another_problem() -> None:
    """v0.130.10 review. Inside the startup grace an unregistered sample is no
    reason of its own. A login refused (or a poor call) read beside it replaced
    the registration on the restored alert, and the next cycle, its rollup
    missing and the login working, posted "Cordless recovered" (or "alert
    lapsed") with the cordless unregistered all along."""
    call = {**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": 800,
            "last_mos_end_ts": _START - 800, "last_mos_ledger_tx": "impaired"}
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        want = [] if (name, change) == _HOLDS else [(5, _CL_CRIT)]
        for why, first in (("a refused login", _REFUSED), ("a poor call", call),
                           ("a weak battery", _WEAK)):
            cards, _sn, r1 = _cl_life([dh.UNREGISTERED_REASON], change, first, _HEALTHY_SNAP,
                                      cycles=8, cordless_in=lambda k: True,
                                      stale=lambda c: c == 1)
            check(f"{name}, {why} first: not closed ({cards})", cards == want)
            check(f"{name}, {why} first: the latch still rests on the registration",
                  dh.UNREGISTERED_REASON in r1[2]["cordless"]["reasons"])
        # A sample that shows it registered is what closes it.
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _REFUSED, _HEALTHY_SNAP,
                                  cycles=6, cordless_in=lambda k: k == 0,
                                  stale=lambda c: c == 1)
        check(f"{name}: closed by the first sample that shows it registered ({cards})",
              cards == [(3, _CL_OK)])


def test_a_reading_missed_while_a_restored_alert_is_held_is_not_a_good_one() -> None:
    """v0.130.10 review. With the registration unknown, a dying battery was read
    but kept only for the count. The next cycle, registered and the battery not
    read, closed the alert as recovered and started the count over."""
    for name, change in _HOLDS_NOTHING:
        blind0 = {"stale": lambda c: c == 0}
        cards, sensor, r1 = _cl_life([dh.UNREGISTERED_REASON], change, _DYING, _NO_BATTERY,
                                     cycles=2, **blind0)
        battery = r1[2]["cordless"]["reasons"]
        check(f"{name}, low then unread: nothing closed, the battery on the sensor ({cards}, "
              f"{sensor})", cards == [] and sensor[1][0] == "critical"
              and sensor[1][1][0].startswith(dh.BATTERY_REASON) and len(sensor[1][1]) == 1)
        check(f"{name}, low then unread: registered again, so the latch rests on the battery "
              f"({battery})", battery == sensor[1][1])
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _DYING, _NO_BATTERY, _DYING,
                                  cycles=5, **blind0)
        check(f"{name}, low, unread, low: raised on the third ({cards})", cards == [(2, _CL_CRIT)])
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _DYING, *[_NO_BATTERY] * 8,
                                  _DYING, _HEALTHY_SNAP, cycles=12, **blind0)
        check(f"{name}, low, unread for 8 cycles, low: raised, then closed ({cards})",
              cards == [(9, _CL_CRIT), (10, _CL_OK)])
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _DYING, _NO_BATTERY,
                                  _HEALTHY_SNAP, cycles=5, **blind0)
        check(f"{name}, low, unread, then read well: closed by that reading ({cards})",
              cards == [(2, _CL_OK)])
        # Nothing here is consecutive: each problem read well in between.
        both = {**_WEAK, "wifi_signal": 1}
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, both, _NO_BATTERY, _NO_WIFI,
                                  _WEAK, _HEALTHY_SNAP, cycles=7, stale=lambda c: True)
        check(f"{name}, battery and Wi-Fi each read well, then one weak battery: nothing "
              f"({cards})", cards == [])


def test_an_alert_keeps_what_was_read_while_its_registration_was_unknown() -> None:
    """v0.130.10 review, any "not registered" alert, shown or not, restored or
    not. While it was held on an unknown registration, what the handset read was
    not recorded on it, so a battery read at 5% and then not read again let the
    first sample that showed the cordless registered close it as recovered."""
    unreg = [dh.UNREGISTERED_REASON]
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        for why, first in (("a refused login", _REFUSED), ("unreachable", _GONE),
                           ("a weak battery", _WEAK)):
            how = {"cordless_in": lambda k: k == 0, "stale": lambda c: c == 1}
            cards, sensor, r1 = _cl_life(unreg, change, first, _DYING, _NO_BATTERY, cycles=6, **how)
            late = [(t, m) for c, t, m in r1[1] if c >= 2 and t == _CL_OK]
            check(f"{name}, {why}, then 5% blind, then unread: not closed ({cards})", late == [])
            check(f"{name}, {why}, then 5% blind, then unread: the 5% stays on the sensor "
                  f"({sensor})", all(st == "critical" and any(
                      x.startswith(f"{dh.BATTERY_REASON}5%") for x in rs) and not any(
                      x.startswith(f"{dh.BATTERY_REASON}25%") for x in rs)
                      for st, rs in sensor[1:]))
        # The 5% read blind, a login refused with the cordless back, then unread.
        cards, _sn, _r = _cl_life(unreg, change, _DYING, _REFUSED, _NO_BATTERY, cycles=6,
                                  stale=lambda c: c == 0)
        check(f"{name}, 5% blind, refused, unread: not closed ({cards})",
              _CL_OK not in [t for _c, t in cards])
        # Read well while still blind, it holds nothing: registered closes it.
        cards, sensor, _r = _cl_life(unreg, change, _DYING, _HEALTHY_SNAP, _NO_BATTERY, cycles=4,
                                     stale=lambda c: c <= 1)
        check(f"{name}, 5% then 80% blind, then unread: closed when registered ({cards}, "
              f"{sensor})", cards == [(2, _CL_OK)] and sensor[2] == ("ok", []))
    # In one process: unregistered from sample 2 (critical at 960 s, cycle 8), the
    # battery at 5% on a blind cycle 9, registered and the battery unread after it.
    (r1,), _s = _lives(_run(lambda k: False, cycles=14, env=_ON_LAN,
                            cordless_in=lambda k: k in (2, 3), stale=lambda c: c == 9,
                            probe=_probe_seq(*[_HEALTHY_SNAP] * 9, _DYING, _NO_BATTERY,
                                             _NO_BATTERY, _NO_BATTERY, _HEALTHY_SNAP)))
    check(f"live: closed only once the battery is read well ({_cl_of(r1)})",
          _cl_of(r1) == [(8, _CL_CRIT), (13, _CL_OK)])


def test_the_sensor_keeps_every_reason_a_restored_alert_rests_on() -> None:
    """v0.130.10 review. With the alert waiting for a battery not read since the
    restart and the count for a weak Wi-Fi, the sensor showed the count's alone:
    degraded, for an alert resting on a battery about to die."""
    dying = f"{dh.BATTERY_REASON}5% and discharging (below 10% — endpoint will drop)"
    neither = {k: v for k, v in _HEALTHY_SNAP.items()
               if k not in ("battery_pct", "charging", "wifi_connected", "wifi_signal")}
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        for why, how in (("probed", {}),
                         ("nothing to probe", {"env": {"CORDLESS_EXT": "19"},
                                               "cordless_in": lambda k: True,
                                               "contact_at": lambda c, _clk: "192.0.2.1"
                                               if c == 0 else None})):
            cards, sensor, _r = _cl_life([dying], change, {**_NO_BATTERY, "wifi_signal": 1},
                                         neither, cycles=4, **how)
            check(f"{name}, {why}: the battery and the Wi-Fi, critical ({sensor})",
                  all(st == "critical" and rs[0] == dying and len(rs) == 2
                      and rs[1].startswith(dh.WIFI_WEAK_REASON) for st, rs in sensor[1:]))
            check(f"{name}, {why}: no card ({cards})", cards == [])


def test_an_alert_raised_over_a_restored_one_is_closed_by_its_own_reasons() -> None:
    """A second refused login raises that over the "not registered" card, and the
    login that works again closes it, as with no alert saved: the registration
    raises its own two samples later. The one shown and recent stays."""
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _REFUSED, _REFUSED,
                                  _HEALTHY_SNAP, cycles=8, cordless_in=lambda k: True,
                                  stale=lambda c: c == 2)
        check(f"{name}: ({cards})", cards == (
            [] if (name, change) == _HOLDS else [(1, _CL_DEG), (2, _CL_OK), (5, _CL_CRIT)]))


def test_a_restored_battery_alert_that_holds_nothing_back_counts_like_a_fresh_one() -> None:
    for name, change in _HOLDS_NOTHING:
        for what, snaps, want in (
                ("weak, unread, weak", (_WEAK, _NO_BATTERY, _WEAK), [(2, _CL_DEG)]),
                ("refused and unread in turn", (_REFUSED, _NO_BATTERY) * 3, []),
                ("never read", (_NO_BATTERY,), []),
                ("read well at once", (_HEALTHY_SNAP,), [(0, _CL_OK)])):
            cards, sensor, _r = _cl_life([f"{dh.BATTERY_REASON}25%"], change, *snaps, cycles=6,
                                         alerted="degraded")
            check(f"{name}, {what}: {want} ({cards})", cards == want)
            if what == "never read":
                check(f"{name}, never read: the sensor keeps the battery ({sensor})",
                      sensor == [("degraded", [f"{dh.BATTERY_REASON}25%"])] * 6)
        # One failed probe at a time, the cordless known to be unregistered.
        cards, _sn, _r = _cl_life([dh.UNREGISTERED_REASON], change, _GONE, _HEALTHY_SNAP, _GONE,
                                  _HEALTHY_SNAP, cycles=4, cordless_in=lambda k: True)
        check(f"{name}, unregistered, one failed probe at a time: nothing ({cards})", cards == [])


def test_a_good_reading_counts_while_the_cordless_reads_unregistered() -> None:
    """v0.130.11. An 'ok' closes no alert while the newest sample has the
    cordless unregistered, and that everything the alert rests on had been read
    well was not noted: a 5% battery since read at 80% was critical again on
    the sensor, and held the close, on the next cycle that could not read it."""
    battery = f"{dh.BATTERY_REASON}5% and discharging"
    gone = {"env": {"CORDLESS_EXT": "19"}, "contact_at": lambda c, _k: "192.0.2.1" if c == 0 else None}
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        for what, reasons, level, snaps, how in (
                ("battery", [battery], "critical", (_HEALTHY_SNAP,) * 3 + (_NO_BATTERY,), {}),
                ("Wi-Fi", [dh.WIFI_LOST_REASON], "degraded",
                 (_HEALTHY_SNAP,) * 3 + (_NO_WIFI,), {}),
                ("both, read in turn", [battery, dh.WIFI_LOST_REASON], "critical",
                 (_NO_WIFI, _NO_BATTERY, _NO_WIFI, _NO_BATTERY), {}),
                ("battery, then nothing to probe", [battery], "critical", (_HEALTHY_SNAP,), gone),
                ("unreachable, then nothing to probe", [dh.UNREACHABLE_REASON], "critical",
                 (_HEALTHY_SNAP,), gone),
                ("login, then nothing to probe", [dh.API_REASON], "degraded", (_HEALTHY_SNAP,),
                 gone)):
            cards, sensor, _r = _cl_life(reasons, change, *snaps, cycles=6, alerted=level,
                                         cordless_in=lambda k: k == 0, **how)
            check(f"{name}, {what}: closed on the first sample that shows it registered ({cards})",
                  cards == [(3, _CL_OK)])
            first = 1 if what.startswith("both") else 0
            check(f"{name}, {what}: 'ok' on the sensor from the good reading on ({sensor})",
                  sensor[first:] == [("ok", [])] * (6 - first))
            if first:
                check(f"{name}, {what}: the one not read yet stays ({sensor[0]})",
                      sensor[0] == ("degraded", [dh.WIFI_LOST_REASON]))


def test_a_good_reading_is_outdated_by_the_next_bad_one() -> None:
    """The note that all was read well ends at the next unhealthy cycle, and
    what was read before it does not come back with that cycle."""
    def unregistered_first(k):
        return k == 0
    battery = f"{dh.BATTERY_REASON}5% and discharging"
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        # Weak again, then unread: that reading holds the close.
        cards, sensor, r1 = _cl_life([battery], change, _HEALTHY_SNAP, _WEAK, _NO_BATTERY, cycles=6,
                                     cordless_in=unregistered_first)
        check(f"{name}, weak again: not closed ({cards})", cards == [])
        check(f"{name}, weak again: only the new reading is out ({sensor})",
              sensor[0] == ("ok", []) and len(sensor[1][1]) == 1
              and sensor[1][0] == "degraded" and sensor[2:] == [sensor[1]] * 4)
        check(f"{name}, weak again: and in the latch ({r1[2]['cordless']})",
              r1[2]["cordless"]["reasons"] == sensor[1][1])
        # A refused login then says nothing about the battery, nor about a poor
        # call that was out with it.
        for what, reasons in (("refused", [battery]),
                              ("refused, a poor call too", [battery, f"{dh.MOS_REASON} (MOS 2.2)"])):
            cards, sensor, _r = _cl_life(reasons, change, _HEALTHY_SNAP, _REFUSED, _NO_BATTERY,
                                         cycles=6, cordless_in=unregistered_first)
            check(f"{name}, {what}: closed on the first registered sample ({cards})",
                  cards == [(3, _CL_OK)])
            check(f"{name}, {what}: the old battery stays off the sensor ({sensor})",
                  not any(r.startswith(dh.BATTERY_REASON) for _st, rs in sensor for r in rs))


def test_a_good_reading_closes_nothing_while_the_registration_is_unknown() -> None:
    """v0.130.11 review. The battery read well with the cordless unregistered,
    then a cycle with no usable rollup that could not read it: closing there
    said "recovered" with neither read. One that reads it well closes it."""
    battery = f"{dh.BATTERY_REASON}5% and discharging"
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        cards, sensor, _r = _cl_life([battery], change, _HEALTHY_SNAP, _NO_BATTERY, cycles=6,
                                     cordless_in=lambda k: k == 0, stale=lambda c: c in (1, 2))
        check(f"{name}, unread: held until a sample shows it registered ({cards})",
              cards == [(3, _CL_OK)])
        check(f"{name}, unread: 'ok' on the sensor throughout ({sensor})",
              sensor == [("ok", [])] * 6)
        cards, _sn, _r = _cl_life([battery], change, _HEALTHY_SNAP, _NO_BATTERY, cycles=8,
                                  cordless_in=lambda k: True, stale=lambda c: c == 1)
        check(f"{name}, unread, unregistered all along: no recovery ({cards})",
              cards == ([] if (name, change) == _HOLDS else [(5, _CL_CRIT)]))
        cards, _sn, _r = _cl_life([battery], change, _HEALTHY_SNAP, cycles=6,
                                  cordless_in=lambda k: k == 0, stale=lambda c: c in (1, 2))
        check(f"{name}, read well again: closed there ({cards})", cards == [(1, _CL_OK)])


def test_a_good_reading_is_not_saved_over_a_restart() -> None:
    """v0.130.11 review. The latch keeps the reasons: after a restart the
    battery is held until it is read again, and then the alert closes."""
    battery = f"{dh.BATTERY_REASON}5% and discharging"
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        rec = _gw_latch(alerted="critical", reasons=[battery], **change)
        (r1, r2, r3), _s = _lives(
            _run(lambda k: False, cycles=2, env=_ON_LAN, probe=_probe_seq(_HEALTHY_SNAP),
                 cordless_in=lambda k: True),
            _run(lambda k: False, cycles=4, env=_ON_LAN, probe=_probe_seq(_NO_BATTERY),
                 cordless_in=lambda k: False),
            _run(lambda k: False, cycles=2, env=_ON_LAN, probe=_probe_seq(_HEALTHY_SNAP),
                 cordless_in=lambda k: False),
            state=_planted(json.dumps({"cordless": rec})))
        check(f"{name}: the latch keeps the battery ({r1[2]['cordless']})",
              r1[2]["cordless"]["reasons"] == [battery] and "well" not in r1[2]["cordless"])
        check(f"{name}: held after the restart, then closed by the battery read well "
              f"({_cl_of(r1)}, {_cl_of(r2)}, {_cl_of(r3)})",
              _cl_of(r1) == [] and _cl_of(r2) == [] and _cl_of(r3) == [(0, _CL_OK)])
        sensor = [a["reasons"] for e, _st, a in r2[0] if e == "sensor.switchboard_cordless_health"]
        check(f"{name}: the sensor shows the battery again after the restart ({sensor})",
              sensor == [[battery]] * 4)


def test_a_good_reading_does_not_outlive_the_alert_it_closed() -> None:
    """The next alert, raised in the same life, is held through a cycle that
    cannot read its battery."""
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        cards, _sn, _r = _cl_life([f"{dh.BATTERY_REASON}5% and discharging"], change,
                                  *(_HEALTHY_SNAP,) * 4, _WEAK, _WEAK, _NO_BATTERY, cycles=9,
                                  cordless_in=lambda k: k == 0)
        check(f"{name}: closed, raised again, then held ({cards})",
              cards == [(3, _CL_OK), (5, _CL_DEG)])


def test_a_poor_call_that_aged_out_is_still_told_from_a_recovery() -> None:
    """A poor call clears by ageing. With that noted as read well, a failed
    login must not turn "alert lapsed" into "recovered": no call was measured."""
    call = f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        cards, _sn, _r = _cl_life([call], change, _HEALTHY_SNAP, _REFUSED, _HEALTHY_SNAP, cycles=6,
                                  alerted="degraded", cordless_in=lambda k: k == 0)
        check(f"{name}: lapsed ({cards})", [c for c, _t in cards] == [3] and "lapsed" in cards[0][1])


def test_nothing_probed_is_no_good_reading() -> None:
    """With nothing to probe an 'ok' measured the registration alone: a login
    that was refused is not noted as working again."""
    for name, change in (*_HOLDS_NOTHING, _HOLDS):
        _c, sensor, _r = _cl_life([dh.API_REASON], change, _HEALTHY_SNAP, cycles=6,
                                  alerted="degraded", cordless_in=lambda k: True,
                                  env={"CORDLESS_EXT": "19"})
        check(f"{name}: the reason stays on the sensor through the grace ({sensor})",
              sensor[:3] == [("degraded", [dh.API_REASON])] * 3)


def test_a_restored_gateway_alert_does_not_put_off_the_next_one() -> None:
    """v0.130.10 review. A port not checked yet makes a sample blind while a
    gateway alert is out, which also reset the count toward the next one: an
    alert restored to hold nothing back put it off by ten minutes, or for as
    long as every second sample had such a port. An 'ok' is still none."""
    for name, change in _HOLDS_NOTHING:
        for level in ("critical", "degraded"):
            state = json.dumps({"gateway": _gw_latch(alerted=level, **change)})
            for what, pending in (("in one sample", lambda k: ["13"] if k == 2 else []),
                                  ("in every second", lambda k: ["13"] if k % 2 == 0 else [])):
                (r1,), _s = _lives(_run(lambda k: ["11", "12"], cycles=12, pending=pending),
                                   state=_planted(state))
                check(f"{name}, {level}, a port unchecked {what}: raised on the second sample "
                      f"({_gw_of(r1)})", _gw_of(r1) == [(5, _GW_DEG)])
            # The dead ports themselves unchecked, the others answering: no recovery.
            (r1,), _s = _lives(_run(lambda k: [] if k <= 2 else ["11", "12"], cycles=12,
                                    pending=lambda k: ["11", "12"] if k <= 2 else []),
                               state=_planted(state))
            check(f"{name}, {level}, the dead ports unchecked: not closed, then raised "
                  f"({_gw_of(r1)})", _gw_of(r1) == [(10, _GW_DEG)])
    # One out and shown is held as before: the sample is blind.
    (r1,), _s = _lives(_run(lambda k: ["11", "12"], cycles=12,
                            pending=lambda k: ["13"] if k == 2 else []),
                       state=_planted(json.dumps({"gateway": _gw_latch(
                           alerted="degraded", ports=["11", "12"])})))
    gw = [st for e, st, _a in r1[0] if e == "sensor.switchboard_gateway_health"]
    check(f"shown: held, and the sample with an unchecked port reads unknown ({gw})",
          _gw_of(r1) == [] and gw[5:7] == ["unknown", "unknown"] and gw[8] == "degraded")


def test_a_cordless_alert_raised_again_rests_on_what_was_read_then() -> None:
    """v0.130.10 review. A restored alert raised again over another condition
    kept the reasons it was restored with. A login refused after a week-old
    poor call was closed as "alert lapsed ... nothing new was measured" by the
    login that worked again, and one after a low battery stayed up until the
    battery was read."""
    ext = {"env": {"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"}}
    mos = f"{dh.MOS_REASON} (MOS 2.2, 30s ago)"
    for name, change in (("8 days old, shown", {"at": _AGED_AT}),
                         ("10 minutes old, not shown", {"announced": False, "unconfirmed": True})):
        for why, reason, back, how in (
                ("a poor call", mos, _HEALTHY_SNAP, {}),
                ("a low battery", f"{dh.BATTERY_REASON}25%", _NO_BATTERY, {})):
            rec = _gw_latch(alerted="degraded", reasons=[reason],
                            call_end=_AGED_AT - 100 if reason == mos else None, **change)
            (r1,), _s = _lives(_run(lambda k: False, cycles=6, **ext, **how,
                                    probe=_probe_seq(_REFUSED, _REFUSED, _REFUSED, back)),
                               state=_planted(json.dumps({"cordless": rec})))
            check(f"{name}, {why}, then a login refused: raised, then recovered ({r1[1]})",
                  _cl_of(r1) == [(1, _CL_DEG), (3, _CL_OK)]
                  and "it refused the login" in r1[1][0][2]
                  and r1[1][1][2] == "Cordless recovered — back to normal.")
        # A poor call raised over it is remembered by its end, so it still lapses.
        def call(age):
            return {**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": age,
                    "last_mos_end_ts": _START - 100, "last_mos_ledger_tx": "impaired"}
        rec = _gw_latch(reasons=[dh.UNREGISTERED_REASON], **change)
        (r1,), _s = _lives(_run(lambda k: False, cycles=4, **ext, stale=lambda c: True,
                                probe=_probe_seq(call(100), call(220), call(5000))),
                           state=_planted(json.dumps({"cordless": rec})))
        check(f"{name}, then a poor call that ages out: raised, then lapsed ({r1[1]})",
              _cl_of(r1) == [(1, _CL_DEG), (2, _CL_LAPSED)])
        # A poor call with no end of its own does not take over the old one's.
        cards, _sn, r1 = _cl_life([mos], {**change, "call_end": _AGED_AT - 100},
                                  {**call(100), "last_mos_end_ts": None}, cycles=3,
                                  alerted="degraded")
        check(f"{name}, raised again over a poor call with no end: none is saved "
              f"({cards}, {r1[2]['cordless']})",
              cards == [(1, _CL_DEG)] and r1[2]["cordless"]["call_end"] is None)


def test_an_aged_device_alert_from_another_or_an_unknown_boot_is_ignored() -> None:
    """A host reboot empties the drawer, and where the boot cannot be told one may
    have happened in 8 days: nothing to close, one line. Exactly 7 days old, an
    alert is still taken for one already out."""
    for name, saved, boot in (("another boot", _BOOT_B, _BOOT_A), ("a boot not saved", None, _BOOT_A),
                              ("a boot that cannot be read", _BOOT_A, None),
                              ("neither boot known", None, None)):
        for down, want in ((False, []), (True, [(5, _GW_CRIT)])):
            ((r1,), _s), log = _logged(lambda saved=saved, boot=boot, down=down: _lives(
                _run(lambda k: down, cycles=6, boot=boot),
                state=_planted(json.dumps({"gateway": _gw_latch(at=_AGED_AT, boot=saved)}))))
            check(f"8 days, {name}: ignored, one line ({_gw_of(r1)}, {log!r})",
                  _gw_of(r1) == want and log.count("ignoring the saved gateway alert") == 1
                  and "restored the" not in log)
    now = float(_START)
    check("dated minus infinity, on this boot: ignored", _logged(lambda: dh.load_alert_latches(
        _planted(json.dumps({"gateway": _gw_latch(at=float("-inf"))})), now, _BOOT_A))[0] == {})
    for age, held in ((7 * 86400, True), (7 * 86400 + 1, False), (400 * 86400, False)):
        rec = _gw_latch(at=_START - age)
        check(f"{age} s old, on this boot: trusted",
              dh.load_alert_latches(_planted(json.dumps({"gateway": rec})), now, _BOOT_A)
              == {"gateway": rec})
        st: dict = {}
        dh.restore_latch(st, rec, now)
        check(f"{age} s old: {'held as already out' if held else 'holds nothing back'} ({st})",
              st.get("restored_unconfirmed", False) is not held and st["announced"] is True
              and st["card_out"] is True and st["unconfirmed"] is False)


def test_the_header_lists_as_bridged_only_what_the_run_script_exports() -> None:
    """The module docstring listed SWITCHBOARD_DEVHEALTH_ALERTS under "Env
    (bridged by the s6 run script from config.yaml)". No option sets it: like
    SWITCHBOARD_CORDLESS_MOS_LOG and rtpmon's SWITCHBOARD_LINK_OUTAGE it is a
    path a test (or a manual run) points elsewhere. CORDLESS_MOS_MIN was listed
    there too and is not exported either."""
    import re
    doc = dh.__doc__
    head = "Env (bridged by the s6 run script from config.yaml):"
    check("header: precondition — the bridged list is there", head in doc)
    listed = doc.split(head, 1)[1].split("\n\n", 1)[0]
    names = re.findall(r"(?m)^  ([A-Z][A-Z0-9_]+)\s", listed)
    run = (_SRC.parents[4] / "etc" / "s6-overlay" / "s6-rc.d" / "devhealth" / "run").read_text(
        encoding="utf-8")
    exported = set(re.findall(r"(?m)^\s*export ([A-Z][A-Z0-9_]*)=", run))
    check(f"header: every name listed as bridged is exported by the run script "
          f"({sorted(set(names) - exported)})", len(names) >= 10 and set(names) <= exported)
    check("header: the latch file's variable is still described, outside that list",
          "SWITCHBOARD_DEVHEALTH_ALERTS" in doc and "SWITCHBOARD_DEVHEALTH_ALERTS" not in names)


def test_the_header_lists_every_variable_the_poller_reads() -> None:
    """The second list, "Env read but not bridged (no option sets them; tests
    do)", named CORDLESS_MOS_MIN, which no test sets, and left out three the
    poller reads: CORDLESS_MOS_WINDOW_S and the SWITCHBOARD_CALLQOS and
    SWITCHBOARD_CORDLESS_MOS_LOG paths. Each variable the poller reads is now
    in one list or the other, as the run script exports it or not, and the
    second heading claims only what holds for every name under it."""
    import re
    doc = dh.__doc__
    bridged = "Env (bridged by the s6 run script from config.yaml):"
    other = "Env read but not bridged (no add-on option sets them):"
    check("header: the second heading claims only what holds for each name under it",
          bridged in doc and other in doc and "tests do" not in doc)

    def listed(head):
        under = doc.split(head, 1)[1].split("\n\n", 1)[0] if head in doc else ""
        return set(re.findall(r"(?m)^  ([A-Z][A-Z0-9_]+)\s", under))
    src = _SRC.read_text(encoding="utf-8")
    read = set(re.findall(r'(?:environ\.get\(|environ\[|getenv\(|_env_int\()\s*"([A-Z][A-Z0-9_]*)"',
                          src))
    run = (_SRC.parents[4] / "etc" / "s6-overlay" / "s6-rc.d" / "devhealth" / "run").read_text(
        encoding="utf-8")
    exported = set(re.findall(r"(?m)^\s*export ([A-Z][A-Z0-9_]*)=", run))
    check(f"header: precondition — the poller's reads are found ({sorted(read)})",
          len(read) >= 15 and "CORDLESS_MOS_WINDOW_S" in read)
    check(f"header: every variable read and exported is listed as bridged "
          f"({sorted((read & exported) - listed(bridged))})", read & exported <= listed(bridged))
    check(f"header: the variables read and not exported are listed as not bridged, and only "
          f"they ({sorted(read - exported)} vs {sorted(listed(other))})",
          listed(other) == read - exported)


def test_a_saved_device_record_that_is_not_an_object_is_no_latch() -> None:
    import io
    import tempfile
    p = os.path.join(tempfile.mkdtemp(prefix="sb-devhealth-"), "devhealth-alerts.json")
    real_err = sys.stderr
    for bad in ([1, 2], "critical", 7, True, False):
        dh.save_alert_latches({"gateway": bad, "cordless": bad}, p)
        err = io.StringIO()
        try:
            sys.stderr = err
            got = dh.load_alert_latches(p, 1794103912.0)
        finally:
            sys.stderr = real_err
        log = err.getvalue()
        check(f"record {bad!r}: no latch, never raises ({got})", got == {})
        check(f"record {bad!r}: one line per device, naming it and no value ({log!r})",
              log.count("\n") == 2 and "saved gateway alert" in log and "saved cordless alert" in log
              and "critical" not in log)


def test_the_latch_file_defaults_to_the_add_on_state_directory() -> None:
    real = os.environ.pop("SWITCHBOARD_DEVHEALTH_ALERTS", None)
    try:
        check("default: /data/state/devhealth-alerts.json",
              dh._alert_state_path() == "/data/state/devhealth-alerts.json")
        os.environ["SWITCHBOARD_DEVHEALTH_ALERTS"] = "/elsewhere/devhealth-alerts.json"
        check("default: the variable, when set, points it elsewhere",
              dh._alert_state_path() == "/elsewhere/devhealth-alerts.json")
    finally:
        os.environ.pop("SWITCHBOARD_DEVHEALTH_ALERTS", None)
        if real is not None:
            os.environ["SWITCHBOARD_DEVHEALTH_ALERTS"] = real


def _across_mounts(system_tmp, save):
    """save() as on the add-on container's mounts: its /tmp is on the overlay
    root and /data a bind mount of its own, and rename(2) refuses to move a
    file between two mounts (EXDEV). Modelled: the system temporary directory
    moved to `system_tmp`, and os.replace refusing, with EXDEV, to move a file
    between two directories. Returns save()'s result and the directories
    os.replace was asked to move a file from. (test_rtpmon has the same.)"""
    import errno
    import tempfile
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


def test_a_save_never_writes_through_a_name_planted_beside_the_file(tmp_path) -> None:
    """devhealth runs as root and /data/state is writable by the asterisk
    user. The save wrote `<file>.tmp`, a fixed name, with open(): a link
    planted at that name sent root's write wherever it pointed, and os.replace
    then put the link itself in the latch file's place. The temporary file is
    now mkstemp's (a new name, created exclusively), as rtpmon's link-health
    ledger does, and none is left behind when a save fails."""
    victim = tmp_path / "victim"
    victim.write_text("not devhealth's", encoding="utf-8")
    p = tmp_path / "devhealth-alerts.json"
    os.symlink(victim, str(p) + ".tmp")
    latches = {"cordless": dh.latch_record({}), "gateway": _gw_latch()}
    check("planted: the save succeeds", dh.save_alert_latches(latches, str(p)) is True)
    check("planted: the file the link points at is untouched",
          victim.read_text(encoding="utf-8") == "not devhealth's")
    check("planted: the latch file is a regular file of its own, holding the latches",
          p.is_file() and not p.is_symlink() and _saved(str(p)) == latches)
    check(f"planted: readable by root alone, its only reader ({oct(os.stat(p).st_mode)})",
          stat.S_IMODE(os.stat(p).st_mode) == 0o600)
    # A temporary file made in the system temporary directory, not beside the
    # latch file, could never be moved into /data/state in the container, and
    # no latch would ever be saved.
    on_data = tmp_path / "state" / "devhealth-alerts.json"
    saved, moved = _across_mounts(tmp_path / "system-tmp",
                                  lambda: dh.save_alert_latches(latches, str(on_data)))
    check(f"beside: the save succeeds, the system temporary directory on another mount ({saved})",
          saved is True and _saved(str(on_data)) == latches)
    check(f"beside: its temporary file was made in the latch file's directory ({moved})",
          moved == [str(on_data.parent)])
    before = sorted(os.listdir(tmp_path))
    check("failed save: a latch json cannot encode is refused",
          dh.save_alert_latches({"gateway": {**_gw_latch(), "reasons": {"x"}}}, str(p)) is False)
    check("failed save: ...leaving no temporary file", sorted(os.listdir(tmp_path)) == before)
    blocked = tmp_path / "blocked"
    (blocked / "devhealth-alerts.json").mkdir(parents=True)
    check("failed move: a directory at the file's name refuses the save",
          dh.save_alert_latches(latches, str(blocked / "devhealth-alerts.json")) is False)
    check("failed move: ...leaving no temporary file",
          os.listdir(blocked) == ["devhealth-alerts.json"])
    real_unlink = os.unlink

    def gone(p, *a, **k):
        raise FileNotFoundError(p)                 # removed by another before the clean-up
    try:
        os.unlink = gone
        refused = dh.save_alert_latches(latches, str(blocked / "devhealth-alerts.json"))
    except Exception as e:  # noqa: BLE001 — the point is that it never raises
        refused = e
    finally:
        os.unlink = real_unlink
    check(f"failed clean-up: still refused, never raised ({refused!r})", refused is False)


# --------------------------------------------------------------------------- #
# v0.130.0: the reference numbering puts the eight GXW ports on 71-78, the
# cordless on 79 and the softphone on 80, and the cordless's Account 1 dial
# plan (P290) is compared with the plan that numbering needs.
# --------------------------------------------------------------------------- #
def test_the_default_gateway_ports_are_71_to_78() -> None:
    """With no GATEWAY_PORTS in the environment, run() derives gateway health
    from 71-78. The old ports 11-18, the cordless 79 and the softphone 80
    are not gateway ports: down in every rollup, they change nothing."""
    import contextlib
    import io

    def rollup(cycle, clk):
        down = [str(e) for e in range(11, 19)] + ["79", "80"] + (["71", "72"] if cycle else [])
        at = clk.start_wall - 0.3 if cycle == 0 else clk.time() - 20
        return {"measured_at": _iso(at), "poll_interval_s": 300,
                "unreachable_exts": down, "offline_exts": list(down)}

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        sets, notes = _drive_loop(rollup, cycles=4, interval=200, gateway_ports=None)
    gw = [(st, a) for e, st, a in sets if e == "sensor.switchboard_gateway_health"]
    check("default ports: the start line names 71-78",
          "gateway_ports=71,72,73,74,75,76,77,78 every" in out.getvalue())
    check("default ports: eight ports, all up while only 11-18, 79 and 80 are down",
          len(gw) == 4 and gw[0][0] == "ok" and gw[0][1].get("ports_total") == 8
          and gw[0][1].get("ports_up") == 8)
    check("default ports: 71 and 72 down is two of the eight",
          [st for st, _a in gw[1:]] == ["degraded"] * 3
          and all(a.get("down_exts") == ["71", "72"] for _st, a in gw[1:])
          and gw[1][1].get("reasons") == ["2 of 8 gateway ports down (exts 71, 72)"])
    check("default ports: ...and alerts once, on its second sample read after the grace",
          len(notes) == 1 and "degraded" in notes[0][0])


# The plan the reference numbering needs (direct dial), and Grandstream's
# factory plan, whose `x+` makes every number wait for the no-key-entry timer.
_PLAN = ("{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx "
         "| [256]xxxxxxxxx | \\+x+ | *x+ | *xx*x+ }")
_FACTORY = "{ x+ | \\+x+ | *x+ | *xx*x+ }"
_DIAL_WARNING = "[devhealth] WARNING: cordless dial plan (Account 1, P290) differs"


def _p290(value, pvalue="290"):
    """The handset's config_get answer for P290."""
    return {"configs": [{"pvalue": pvalue, "value": value}]}


class _PlanSession:
    """A logged-in handset session for read_device_dial_plan: every get is
    answered with `answer`, or raises it when it is an exception. Keeps the
    paths asked."""

    def __init__(self, answer):
        self.answer, self.paths = answer, []

    def get(self, path):
        self.paths.append(path)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def test_the_dial_plan_verdict_compares_whitespace_normalised() -> None:
    norm, v = dh.normalize_dial_plan, dh.dial_plan_verdict
    check("verdict: whitespace carries no meaning",
          norm(" { 0 |\t7[1-9] |\n80 }\n") == "{0|7[1-9]|80}")
    want = norm(_PLAN)
    check("verdict: the same plan in other whitespace matches",
          v(want, _PLAN) == "matches" and v(want, _PLAN.replace(" ", "")) == "matches")
    check("verdict: the factory plan differs", v(want, _FACTORY) == "differs")
    check("verdict: one rule more differs", v(want, _PLAN[:-1] + "| 9x+ }") == "differs")
    check("verdict: an empty plan on the handset differs", v(want, "") == "differs")
    check("verdict: no expected plan is unknown, whatever the handset has",
          v(None, _FACTORY) == "unknown" and v("", _FACTORY) == "unknown")
    check("verdict: no handset plan is unknown",
          v(want, None) == "unknown" and v(want, 290) == "unknown")
    check("verdict: three words", dh.DIAL_PLAN_VERDICTS == ("matches", "differs", "unknown"))
    snap = {"reachable": True, "api_ok": True, "battery_pct": 80, "charging": True,
            "wifi_connected": True, "wifi_signal": 4}
    check("verdict: never judged — the health level is the same whatever it is",
          all(dh.classify_cordless({**snap, "dial_plan": d}, TH) == ("ok", [])
              for d in dh.DIAL_PLAN_VERDICTS))


def test_the_expected_dial_plan_file_is_read_safely(tmp_path) -> None:
    r = dh.read_expected_dial_plan
    p = tmp_path / "device-dialplan.txt"
    check("expected: no file -> None", r(str(p)) is None)
    p.write_text(_PLAN + "\n")
    check("expected: read whole and normalised", r(str(p)) == dh.normalize_dial_plan(_PLAN))
    p.write_text(" \n\t\n")
    check("expected: a blank file -> None", r(str(p)) is None)
    p.write_bytes(b"{ 0 | \xff }")
    check("expected: not UTF-8 -> None", r(str(p)) is None)
    long_plan = "{ " + " | ".join(["7%d" % i for i in range(400)]) + " }"
    p.write_text(long_plan + "\n")
    check("expected: a plan over the cordless's 1024 characters is still read",
          len(long_plan) > 1024 and r(str(p)) == dh.normalize_dial_plan(long_plan))
    p.write_text("{" + "x|" * 40000 + "x}")
    check("expected: a file past DIAL_PLAN_MAX_BYTES is not read",
          os.path.getsize(p) > dh.DIAL_PLAN_MAX_BYTES and r(str(p)) is None)
    p.write_text(_PLAN)
    link = tmp_path / "link.txt"
    link.symlink_to(p)
    check("expected: a link is not followed", r(str(link)) is None)
    folder = tmp_path / "folder.txt"
    folder.mkdir()
    check("expected: a directory -> None", r(str(folder)) is None)
    fifo = tmp_path / "fifo.txt"
    os.mkfifo(fifo)
    check("expected: a FIFO neither blocks nor reads", r(str(fifo)) is None)
    real = os.environ.get("SWITCHBOARD_DEVICE_DIALPLAN")
    try:
        os.environ["SWITCHBOARD_DEVICE_DIALPLAN"] = str(p)
        check("expected: the environment names the file", r() == dh.normalize_dial_plan(_PLAN))
    finally:
        if real is None:
            os.environ.pop("SWITCHBOARD_DEVICE_DIALPLAN", None)
        else:
            os.environ["SWITCHBOARD_DEVICE_DIALPLAN"] = real
    check("expected: the default path",
          dh.DEVICE_DIALPLAN_PATH == "/run/switchboard/device-dialplan.txt")


def test_the_handset_dial_plan_is_read_from_p290_and_an_odd_answer_is_none() -> None:
    wp = _PlanSession(_p290(_FACTORY))
    check("P290: the plan as the handset reports it", dh.read_device_dial_plan(wp) == _FACTORY)
    check("P290: one config_get for P290 alone, as tools/wp826.mjs reads it",
          wp.paths == ["/config_get?pvalues=290&update_session=false"])
    check("P290: a numeric pvalue is the same code",
          dh.read_device_dial_plan(_PlanSession(_p290(_PLAN, 290))) == _PLAN)
    check("P290: found among other codes",
          dh.read_device_dial_plan(_PlanSession({"configs": [
              {"pvalue": "330", "value": "1"}, {"pvalue": "290", "value": _PLAN}]})) == _PLAN)
    for name, answer in (("no answer", None), ("not an object", ["290"]),
                         ("no configs", {}), ("configs not a list", {"configs": "290"}),
                         ("another code only", _p290(_PLAN, "291")),
                         ("a null value", _p290(None)), ("a number", _p290(7)),
                         ("an entry that is no object", {"configs": ["290"]}),
                         ("a read that raises", RuntimeError("reset"))):
        check(f"P290: {name} -> None", dh.read_device_dial_plan(_PlanSession(answer)) is None)


def test_with_no_expected_plan_the_handset_is_not_asked(tmp_path) -> None:
    wp = _PlanSession(_p290(_FACTORY))
    check("no file: unknown",
          dh.cordless_dial_plan(wp, str(tmp_path / "none.txt")) == "unknown")
    check("no file: ...and the handset was not asked", wp.paths == [])
    p = tmp_path / "device-dialplan.txt"
    p.write_text(_PLAN + "\n")
    check("file: the factory plan differs", dh.cordless_dial_plan(wp, str(p)) == "differs")
    check("file: the needed plan matches",
          dh.cordless_dial_plan(_PlanSession(_p290(_PLAN.replace(" ", ""))), str(p)) == "matches")
    check("file: a failed read is unknown",
          dh.cordless_dial_plan(_PlanSession(OSError("reset")), str(p)) == "unknown")


def test_the_dial_plan_warning_is_logged_once_per_difference() -> None:
    def warns(seq):
        st: dict = {}
        return [dh.dial_plan_warn(v, st) for v in seq]
    check("warn: the first differs logs", warns(["differs"]) == [True])
    check("warn: a difference that stays logs once",
          warns(["differs"] * 4) == [True, False, False, False])
    check("warn: an unknown between does not re-arm it",
          warns(["differs", "unknown", "differs", None, "differs"]) == [True] + [False] * 4)
    check("warn: a match re-arms it", warns(["differs", "matches", "differs"]) == [True, False, True])
    check("warn: matches and unknown never log",
          warns(["matches", "unknown", None, "matches"]) == [False] * 4)
    check("warn: unknown first, then differs logs", warns(["unknown", "differs"]) == [False, True])


def _drive_plan(tmp_path, answers, expected=_PLAN + "\n", password="x", **kw):
    """_drive_cordless for len(answers) cycles, the handset's P290 answer on
    cycle c being answers[c] (raised when it is an exception), with no calls
    on the handset. `expected` is _drive_cordless's expected_plan, and `kw`
    the rest of its arguments (a clock, its interval, login_ok). Returns
    (cordless publishes, notifications, the requests the handset got,
    stdout)."""
    import contextlib
    import io
    tmp_path.mkdir(parents=True, exist_ok=True)

    def dial_plan(c):
        a = answers[min(c, len(answers) - 1)]
        if isinstance(a, BaseException):
            raise a
        return a
    calls: list = []
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cordless, notes, _rows, _cap = _drive_cordless(
            tmp_path, [], {}, cycles=len(answers), expected_plan=expected,
            dial_plan=dial_plan, password=password, calls=calls, **kw)
    return cordless, notes, calls, out.getvalue()


def _p290_reads(calls):
    """The cycles on which the handset was asked for P290."""
    return [c for c, what in calls if what.startswith("/config_get")]


def _plans(cordless):
    return [a.get("dial_plan") for _st, a in cordless]


def _health(cordless):
    return [(st, a.get("reasons"), a.get("reachable")) for st, a in cordless]


def test_a_cordless_on_the_needed_plan_reads_matches(tmp_path) -> None:
    cordless, notes, calls, out = _drive_plan(tmp_path, [_p290(_PLAN.replace(" ", ""))] * 3)
    check("matches: published on every cycle", _plans(cordless) == ["matches"] * 3)
    check("matches: no warning", "WARNING" not in out)
    check("matches: the health is untouched",
          _health(cordless) == [("ok", [], True)] * 3 and notes == [])
    reads = [(c, what) for c, what in calls if what.startswith("/config_get")]
    check("matches: one login per poll, and the P290 read on the first poll's own session "
          f"({reads})", [c for c, what in calls if what == "login"] == [0, 1, 2]
          and [what for c, what in calls if c == 0][:2]
          == ["login", "/config_get?pvalues=290&update_session=false"])
    check("matches: ...whose 'matches' the next two polls reuse, inside the hour",
          reads == [(0, "/config_get?pvalues=290&update_session=false")])


def test_a_cordless_on_another_plan_reads_differs_and_is_logged_once(tmp_path) -> None:
    good, _n, _c, _o = _drive_plan(tmp_path / "needed", [_p290(_PLAN)] * 4)
    cordless, notes, calls, out = _drive_plan(tmp_path / "factory", [_p290(_FACTORY)] * 4)
    check("differs: published on every cycle", _plans(cordless) == ["differs"] * 4)
    check(f"differs: read again on every poll, never reused ({_p290_reads(calls)})",
          _p290_reads(calls) == [0, 1, 2, 3])
    check(f"differs: one warning for four polls ({out.count(_DIAL_WARNING)})",
          out.count(_DIAL_WARNING) == 1)
    check("differs: it says what it costs and where to look",
          "every number may wait for the no-key-entry timer; see the device dial plan "
          "line in the start log" in out)
    check("differs: the health is the one the needed plan gets",
          _health(cordless) == _health(good) == [("ok", [], True)] * 4)
    check("differs: no alert", notes == [])


def test_the_warning_comes_back_only_after_the_plan_matched(tmp_path) -> None:
    """An hour a poll, so every poll reads P290 (a 'matches' is reused only
    inside the hour)."""
    f, m = _p290(_FACTORY), _p290(_PLAN)
    cordless, notes, calls, out = _drive_plan(
        tmp_path, [f, None, RuntimeError("reset"), f, m, f, f], clock=_Clock(), interval=3600)
    check("again: precondition — every poll read P290", _p290_reads(calls) == list(range(7)))
    check("again: the verdicts",
          _plans(cordless) == ["differs", "unknown", "unknown", "differs", "matches",
                               "differs", "differs"])
    check(f"again: two warnings, the first difference and the one after the match "
          f"({out.count(_DIAL_WARNING)})", out.count(_DIAL_WARNING) == 2)
    check("again: no read changed the health",
          _health(cordless) == [("ok", [], True)] * 7 and notes == [])


def test_an_unknown_dial_plan_never_warns_or_judges(tmp_path) -> None:
    base, _n, _c, _o = _drive_plan(tmp_path / "base", [_p290(_PLAN)] * 3)
    cordless, notes, calls, out = _drive_plan(tmp_path / "nofile", [_p290(_FACTORY)] * 3,
                                              expected=None)
    check("no file: unknown on every cycle", _plans(cordless) == ["unknown"] * 3)
    check("no file: the handset is not asked",
          not any(what.startswith("/config_get") for _c, what in calls))
    check("no file: no warning, no alert", "WARNING" not in out and notes == [])
    for name, answer in (("no-answer", None), ("no-p290", {"configs": []}),
                         ("null-plan", _p290(None)), ("raises", OSError("reset"))):
        cordless, notes, _calls, out = _drive_plan(tmp_path / name, [answer] * 3)
        check(f"read error ({name}): unknown", _plans(cordless) == ["unknown"] * 3)
        check(f"read error ({name}): the health is the one a good read gets",
              _health(cordless) == _health(base) and notes == [])
        check(f"read error ({name}): no warning", "WARNING" not in out)


def test_the_sensor_carries_the_verdict_and_nothing_else_new(tmp_path) -> None:
    secret = "pw-sentinel-c4a9"
    cordless, _n, _c, out = _drive_plan(tmp_path, [_p290(_FACTORY)] * 2, password=secret)
    attrs = cordless[-1][1]
    check(f"attrs: the keys published before, and dial_plan ({sorted(attrs)})",
          set(attrs) == {"friendly_name", "icon", "reasons", "reachable", "sip_registered",
                         "health", "battery_pct", "charging", "battery_health",
                         "wifi_connected", "wifi_signal", "wifi_ssid", "measured_at",
                         "poll_interval_s", "dial_plan"})
    blob = json.dumps([a for _st, a in cordless])
    for name, text in (("the password", secret), ("the session id", "sid-sentinel-5f0c"),
                       ("the handset's plan", "x+ |"), ("its star rule", "*xx*x+"),
                       ("the expected plan", "7[1-9]"), ("its long-distance rule", "1[2-9]xx")):
        check(f"secrets: {name} is not published", text not in blob)
        check(f"secrets: {name} is not logged", text not in out)
    sets = []

    class _HA:
        @staticmethod
        def set_state(eid, state, attrs=None):
            sets.append(dict(attrs or {}))
            return True
    real_ha = sys.modules.get("ha_client")
    sys.modules["ha_client"] = _HA
    try:
        for snap, want in (({"reachable": True, "api_ok": False}, "unknown"),
                           ({"reachable": None, "api_ok": False}, "unknown"),
                           ({"reachable": True, "api_ok": True, "dial_plan": "matches"}, "matches"),
                           ({"reachable": True, "api_ok": True, "dial_plan": "differs"}, "differs"),
                           ({"reachable": True, "api_ok": True, "dial_plan": _FACTORY}, "unknown"),
                           ({"reachable": True, "api_ok": True, "dial_plan": {"v": 1}}, "unknown")):
            dh._publish_cordless("ok", [], snap)
            check(f"attrs: {snap.get('dial_plan')!r} publishes {want}",
                  sets[-1].get("dial_plan") == want)
    finally:
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha


def test_the_p290_read_goes_through_the_polls_own_session(monkeypatch, tmp_path) -> None:
    """Through the real _WP and its request layer: one /access and one
    /dologin per poll, then the reads, the P290 read first, on the same sid and
    cookie, with the Referer and Origin the handset requires. First, so a slow
    P290 read (up to the session's 6 s timeout) is over before the RTP read
    and the newest call's age: it cannot sit between that age and anything
    the loop does with it."""
    sent: list = []

    class FakeResp:
        status = 200

        def __init__(self, body):
            self._body = json.dumps(body).encode()

        def getheaders(self):
            return [("Set-Cookie", "session=abc; path=/")]

        def read(self):
            return self._body

    class FakeConn:
        def __init__(self, *a, **kw):
            self.sock, self.path = None, None

        def connect(self):
            self.sock = object()

        def request(self, method, path, body=None, headers=None):
            self.path = path
            sent.append((method, path, dict(headers or {})))

        def getresponse(self):
            p = self.path
            if p == "/cgi-bin/access":
                return FakeResp({"response": "success", "body": "salt-1"})
            if p == "/cgi-bin/dologin":
                return FakeResp({"response": "success", "body": {"sid": "S1", "role": "admin"}})
            if p.startswith("/cgi-bin/config_get"):
                return FakeResp(_p290(_PLAN))
            return FakeResp({})

        def close(self):
            pass

    monkeypatch.setattr(dh.http.client, "HTTPSConnection", FakeConn)
    monkeypatch.setattr(dh, "_tcp_open", lambda ip, port: True)
    plan = tmp_path / "device-dialplan.txt"
    plan.write_text(_PLAN + "\n")
    monkeypatch.setenv("SWITCHBOARD_DEVICE_DIALPLAN", str(plan))
    monkeypatch.setenv("SWITCHBOARD_CALLQOS", str(tmp_path / "no-ledger.jsonl"))
    snap = dh.probe_cordless("192.0.2.1", "hunter2")
    paths = [p for _m, p, _h in sent]
    check("session: the API was read", snap.get("api_ok") is True)
    check("session: the handset's plan matches", snap.get("dial_plan") == "matches")
    check("session: one login",
          paths.count("/cgi-bin/access") == 1 and paths.count("/cgi-bin/dologin") == 1)
    plan_read = "/cgi-bin/config_get?pvalues=290&update_session=false&sid=S1"
    check(f"session: the P290 read once, on the login's sid ({paths})",
          [p for p in paths if p.startswith("/cgi-bin/config_get")] == [plan_read])
    rtp_read = [i for i, p in enumerate(paths) if p.startswith("/cgi-bin/api-get_rtp_status")]
    check(f"session: ...first after the login, before the battery, Wi-Fi and RTP reads ({paths})",
          paths.index(plan_read) == paths.index("/cgi-bin/dologin") + 1
          and rtp_read and paths.index(plan_read) < rtp_read[0]
          and all(p.startswith("/cgi-bin/api-") for p in paths[paths.index(plan_read) + 1:]))
    method, _p, headers = sent[paths.index(plan_read)]
    check("session: a GET with the Referer, Origin and cookie the handset requires",
          method == "GET" and headers.get("Referer") == "https://192.0.2.1/"
          and headers.get("Origin") == "https://192.0.2.1"
          and headers.get("Cookie") == "session=abc")
    check("session: the plan text is not kept in the snapshot",
          all(v != _PLAN for v in snap.values()))



# --------------------------------------------------------------------------- #
# v0.130.0 review: a lapse is told from a recovery by the newest call's own end
# stamp, and the P290 read is throttled. run() rebuilt the call's end as
# time.time() - last_mos_age_s, a second clock read taken after the probe; a
# P290 read after the age, or a slow Home Assistant publish, moved that end
# more than a second later than the same call's end on the cycle before, and
# a poor call that merely aged out was reported as "recovered".
# --------------------------------------------------------------------------- #
def _poor_call_lapse(tmp_path, took=None, expected=None, answer=None, newer=False, cycles=3):
    """A corroborated poor call through the real loop (_drive_cordless) on a
    _Clock, 30 s a cycle. The handset's record says it ended 850 s before the
    first read (stopTimeSecond, a whole second, as the handset gives it), so
    cycles 0 and 1 read it inside mos_window (900 s) and raise 'degraded',
    and cycle 2 reads it 910 s old: nothing new was measured, so that clear
    is a lapse. With `newer`, a good call that ended 10 s before cycle 2 is on
    the handset from cycle 2, and that clear is a recovery. `took` and
    `expected` are _drive_cordless's, and `answer` the handset's P290 answer
    on every cycle. Returns (cordless publishes, notification titles, the
    handset's requests, the poor call's end stamp, the alert-latch file)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    clk = _Clock()
    stop = int(clk.start_wall) - 850
    good = stop + 900
    legs = [_live_leg(stop - 1, loss_tx_pct=2.5)] + ([_live_leg(good - 1)] if newer else [])

    def records(c):
        recs = {"record0": _handset(stop, "2.2")}
        if newer and c >= 2:
            recs["record1"] = _handset(good, "4.4")
        return recs
    calls: list = []
    cordless, notes, _rows, _cap = _drive_cordless(
        tmp_path, legs, records, cycles=cycles, clock=clk, took=took, expected_plan=expected,
        dial_plan=(lambda _c: answer) if answer is not None else None, calls=calls)
    return cordless, [t for t, _m in notes], calls, stop, tmp_path / "devhealth-alerts.json"


def test_a_poor_call_that_ages_out_is_a_lapse_however_slow_the_p290_read(tmp_path) -> None:
    """The handset's plan differs, so P290 is read on every poll, and on the
    clearing cycle the read takes longer than on the cycle before."""
    plan = _PLAN + "\n"
    cordless, titles, calls, _stop, _latch = _poor_call_lapse(
        tmp_path / "fast", expected=plan, answer=_p290(_FACTORY))
    check(f"P290 slow: precondition — with every read as fast, the alert lapses ({titles})",
          titles == [_CL_DEG, _CL_LAPSED])
    check("P290 slow: precondition — the poor call is published on the alert's cycles, "
          "then ages out", [st for st, _a in cordless] == ["degraded", "degraded", "ok"])
    for slow in (1.5, 2.5, 6.0):
        cordless, titles, calls, _stop, _latch = _poor_call_lapse(
            tmp_path / f"slow-{slow}", expected=plan, answer=_p290(_FACTORY),
            took=lambda c, what, s=slow: s if c == 2 and what.startswith("/config_get") else 0)
        check(f"P290 slow ({slow} s): precondition — read on the clearing cycle",
              _p290_reads(calls) == [0, 1, 2])
        check(f"P290 slow ({slow} s): the clear is still 'alert lapsed', not 'recovered' "
              f"({titles})", titles == [_CL_DEG, _CL_LAPSED])
    cordless, titles, _calls, _stop, _latch = _poor_call_lapse(
        tmp_path / "newer", expected=plan, answer=_p290(_FACTORY), newer=True,
        took=lambda c, what: 6.0 if c == 2 and what.startswith("/config_get") else 0)
    check(f"P290 slow: control — a newer good call is still a recovery ({titles})",
          titles == [_CL_DEG, _CL_OK])


def test_a_poor_call_that_ages_out_is_a_lapse_however_slow_the_publish(tmp_path) -> None:
    """No plan file, so P290 is never read; the cordless's Home Assistant
    publish, which comes before the alert state machine, is the slow step."""
    def slow_publish(s):
        return lambda c, what: s if c == 2 and what == "sensor.switchboard_cordless_health" else 0
    for slow in (1.5, 2.5, 10.0):
        cordless, titles, calls, _stop, _latch = _poor_call_lapse(
            tmp_path / f"slow-{slow}", took=slow_publish(slow))
        check(f"publish slow ({slow} s): precondition — no P290 read",
              _p290_reads(calls) == [])
        check(f"publish slow ({slow} s): the clear is still 'alert lapsed' ({titles})",
              titles == [_CL_DEG, _CL_LAPSED])
    _c, titles, _calls, _stop, _latch = _poor_call_lapse(
        tmp_path / "newer", took=slow_publish(10.0), newer=True)
    check(f"publish slow: control — a newer good call is still a recovery ({titles})",
          titles == [_CL_DEG, _CL_OK])


def test_the_alert_rests_on_the_calls_own_end_stamp_which_is_never_published(tmp_path) -> None:
    cordless, titles, _calls, stop, latch = _poor_call_lapse(
        tmp_path, cycles=2, took=lambda c, what: 3.0 if what == "sensor.switchboard_cordless_health" else 0)
    check(f"end stamp: precondition — the alert is out ({titles})", titles == [_CL_DEG])
    saved = _saved(latch)["cordless"]
    check(f"end stamp: the latch keeps the handset's own stamp for the call ({saved}, {stop})",
          saved.get("call_end") == float(stop))
    check("end stamp: last_mos_age_s is still published, as before",
          [a.get("last_mos_age_s") for _st, a in cordless] == [850, 883])
    check("end stamp: the stamp itself is not published",
          not any("last_mos_end_ts" in a for _st, a in cordless))


def test_the_snapshot_carries_the_newest_calls_end_beside_its_age(monkeypatch, tmp_path) -> None:
    """probe_cordless gives last_mos_end_ts, the newest call's stopTimeSecond,
    exactly when it gives that call's age."""
    handset = {"records": {}}

    class _WP:
        def __init__(self, *a, **k):
            pass

        def login(self):
            return True

        def get(self, path):
            if path.startswith("/api-get_rtp_status"):
                return {"rtpStatus": handset["records"]}
            return None
    led = tmp_path / "callqos.jsonl"
    stop = int(time.time()) - 200
    led.write_text("".join(json.dumps(lg) + "\n" for lg in (_live_leg(stop - 1), _live_leg(30))))
    monkeypatch.setattr(dh, "_WP", _WP)
    monkeypatch.setattr(dh, "_tcp_open", lambda ip, port, timeout=3.0: True)
    monkeypatch.setenv("SWITCHBOARD_CALLQOS", str(led))
    monkeypatch.setenv("SWITCHBOARD_DEVICE_DIALPLAN", str(tmp_path / "no-plan.txt"))
    handset["records"] = {"r": _handset(stop, "4.4")}
    before = time.time()
    snap = dh.probe_cordless("192.0.2.1", "x")
    after = time.time()
    check(f"snapshot: the call's end, as the handset stamped it ({snap.get('last_mos_end_ts')})",
          snap.get("last_mos_end_ts") == float(stop)
          and isinstance(snap.get("last_mos_end_ts"), float))
    check("snapshot: ...beside its age",
          int(before - stop) <= snap.get("last_mos_age_s", -1) <= int(after - stop))
    handset["records"] = {}
    snap = dh.probe_cordless("192.0.2.1", "x")
    check("snapshot: no call yet — neither",
          "last_mos_end_ts" not in snap and "last_mos_age_s" not in snap)
    handset["records"] = {"r": {"moscq": "4.4"}}
    snap = dh.probe_cordless("192.0.2.1", "x")
    check("snapshot: a call with no stop time — its score, and neither",
          snap.get("last_mos") == 4.4 and "last_mos_end_ts" not in snap
          and "last_mos_age_s" not in snap)


def test_the_dial_plan_cache_holds_only_a_matches_read_and_only_for_an_hour(tmp_path) -> None:
    p = tmp_path / "device-dialplan.txt"
    p.write_text(_PLAN + "\n")
    cdp, st = dh.cordless_dial_plan, {}
    check("cache: an hour", dh.DIAL_PLAN_REREAD_S == 3600)
    wp = _PlanSession(_p290(_PLAN))
    check("cache: the first call reads", cdp(wp, str(p), st, now=100.0) == "matches"
          and len(wp.paths) == 1)
    check(f"cache: ...and keeps the plan it compared and when ({st})",
          st == {"expected": dh.normalize_dial_plan(_PLAN), "at": 100.0})
    check("cache: reused just inside the hour, the handset not asked",
          cdp(wp, str(p), st, now=100.0 + 3599.9) == "matches" and len(wp.paths) == 1
          and st["at"] == 100.0)
    check("cache: read again at the hour", cdp(wp, str(p), st, now=3700.0) == "matches"
          and len(wp.paths) == 2 and st["at"] == 3700.0)
    p.write_text(_PLAN.replace(" ", "") + "\n")
    check("cache: whitespace alone in the plan file is the same plan",
          cdp(wp, str(p), st, now=3701.0) == "matches" and len(wp.paths) == 2)
    p.write_text(_FACTORY + "\n")
    check("cache: another plan in the file is read at once, and what differs is not kept",
          cdp(wp, str(p), st, now=3702.0) == "differs" and len(wp.paths) == 3 and st == {})
    p.write_text(_PLAN + "\n")
    check("cache: a failed read is unknown and keeps nothing",
          cdp(_PlanSession(OSError("reset")), str(p), st, now=3703.0) == "unknown" and st == {})
    st.update(expected=dh.normalize_dial_plan(_PLAN), at=3704.0)
    wp = _PlanSession(_p290(_PLAN))
    check("cache: no plan file is unknown, the handset not asked, the cache emptied",
          cdp(wp, str(tmp_path / "none.txt"), st, now=3705.0) == "unknown"
          and wp.paths == [] and st == {})
    wp = _PlanSession(_p290(_PLAN))
    check("cache: without one, every call reads",
          [cdp(wp, str(p)) for _i in range(3)] == ["matches"] * 3 and len(wp.paths) == 3)


def test_a_matching_dial_plan_is_reused_for_an_hour_then_read_again(tmp_path) -> None:
    """At the default 120 s a poll, a handset that matches is asked for P290
    once an hour, not on every poll."""
    m, f = _p290(_PLAN), _p290(_FACTORY)
    cordless, notes, calls, out = _drive_plan(tmp_path / "steady", [m] * 32,
                                              clock=_Clock(), interval=120)
    check("hourly: matches on every poll", _plans(cordless) == ["matches"] * 32)
    check("hourly: a login on every poll",
          [c for c, what in calls if what == "login"] == list(range(32)))
    check(f"hourly: P290 read at the start and again 3600 s later ({_p290_reads(calls)})",
          _p290_reads(calls) == [0, 30])
    check("hourly: no warning, health untouched",
          "WARNING" not in out and notes == [] and _health(cordless) == [("ok", [], True)] * 32)
    # The handset's plan is changed after it matched: the hourly read finds it.
    cordless, notes, calls, out = _drive_plan(tmp_path / "changed", [m, f, f, f, f],
                                              clock=_Clock(), interval=1200)
    check("hourly: a plan changed on the handset reads matches until the hourly read",
          _plans(cordless) == ["matches", "matches", "matches", "differs", "differs"])
    check(f"hourly: ...read at 0 s and 3600 s, then every poll while it differs "
          f"({_p290_reads(calls)})", _p290_reads(calls) == [0, 3, 4])
    check(f"hourly: ...and warned once ({out.count(_DIAL_WARNING)})",
          out.count(_DIAL_WARNING) == 1 and notes == [])


def test_the_dial_plan_is_read_again_at_once_when_the_needed_plan_changes(tmp_path) -> None:
    spaced = _PLAN.replace(" | ", "|\n")             # the same plan, other whitespace
    other = _PLAN.replace("| 80 ", "| 80 | 81 ")    # another numbering's plan
    check("plan change: precondition — the same plan, and another",
          dh.normalize_dial_plan(spaced) == dh.normalize_dial_plan(_PLAN)
          and dh.normalize_dial_plan(other) != dh.normalize_dial_plan(_PLAN))
    plans = [_PLAN, _PLAN, spaced, other, other]
    cordless, notes, calls, out = _drive_plan(
        tmp_path, [_p290(_PLAN)] * 5, expected=lambda c: plans[c] + "\n",
        clock=_Clock(), interval=120)
    check("plan change: the handset keeps the old plan, which no longer matches",
          _plans(cordless) == ["matches", "matches", "matches", "differs", "differs"])
    check(f"plan change: whitespace alone is no change; another plan is read at once "
          f"({_p290_reads(calls)})", _p290_reads(calls) == [0, 3, 4])
    check("plan change: one warning", out.count(_DIAL_WARNING) == 1 and notes == [])


def test_a_dial_plan_that_did_not_match_is_read_again_on_the_next_poll(tmp_path) -> None:
    m = _p290(_PLAN)
    cordless, _n, calls, out = _drive_plan(tmp_path / "unknown", [None, RuntimeError("reset"), m, m],
                                           clock=_Clock(), interval=120)
    check("not matched: no answer and an error are read again on the next poll",
          _plans(cordless) == ["unknown", "unknown", "matches", "matches"]
          and _p290_reads(calls) == [0, 1, 2])
    cordless, _n, calls, out = _drive_plan(tmp_path / "failed", [m, m, RuntimeError("reset"), m, m],
                                           clock=_Clock(), interval=1800)
    check(f"not matched: a failed hourly read is 'unknown', not the old 'matches', and is "
          f"read again on the next poll ({_plans(cordless)}, {_p290_reads(calls)})",
          _plans(cordless) == ["matches", "matches", "unknown", "matches", "matches"]
          and _p290_reads(calls) == [0, 2, 3])
    cordless, _n, calls, out = _drive_plan(tmp_path / "login", [m] * 4, clock=_Clock(),
                                           interval=120, login_ok=lambda c: c != 1)
    check(f"not matched: after a poll that could not log in, the next login reads P290 "
          f"({_plans(cordless)}, {_p290_reads(calls)})",
          _plans(cordless) == ["matches", "unknown", "matches", "matches"]
          and _p290_reads(calls) == [0, 2])
    check("not matched: no warning from any of it", "WARNING" not in out)


def test_the_dial_plan_cache_is_timed_on_the_monotonic_clock(tmp_path) -> None:
    """The hour is counted on time.monotonic(). A wall clock corrected part-way
    through it neither ends the hour early (a step ahead) nor stretches it (a
    step back): timed on the wall clock, two hours ahead read P290 again at
    once, and two hours back not for three hours."""
    m = _p290(_PLAN)
    for why, jump in (("two hours ahead", 7200), ("two hours back", -7200),
                      ("half an hour ahead", 1800), ("half an hour back", -1800)):
        clk = _Clock(steps=[(300, jump)])
        cordless, _n, calls, _out = _drive_plan(tmp_path / why.replace(" ", "-"), [m] * 62,
                                                clock=clk, interval=120)
        check(f"monotonic, {why}: precondition — the wall clock was stepped during the run",
              clk.time() == clk.start_wall + 61 * 120 + jump)
        check(f"monotonic, {why}: P290 is still read every 3600 s ({_p290_reads(calls)})",
              _p290_reads(calls) == [0, 30, 60] and _plans(cordless) == ["matches"] * 62)


# --------------------------------------------------------------------------- #
# v0.130.1: a poll that could not log in does not replace the poor call an alert
# rests on. run() kept the last unhealthy cycle's reasons whatever they were,
# and judged the clear by them. One failed login just before a poor call left
# mos_window made them "admin API is unreadable", which is measured every cycle,
# so a poor call that merely aged out was reported as "recovered".
# --------------------------------------------------------------------------- #
_API_REASON = "admin API is unreadable"


def _aging_poor_call(tmp_path, cycles, failed=(), newer_from=None, age=820, after=None):
    """A corroborated poor call (MOS 2.2) through the real loop
    (_drive_cordless), 30 s a cycle. It ended `age` s before cycle 0: at the
    default 820 s, cycles 0 to 2 read it 820, 850 and 880 s old, inside
    mos_window (900 s), and cycle 3 at 910 s, outside it. The login fails on
    the cycles in `failed`. With `newer_from`, a good call that ended 10 s
    before that cycle is on the handset from it.

    `after`, an earlier call's return value, is that run's restart: the next
    cycle of the same schedule, 30 s on, with the same poor call and the same
    alert-latch file. Returns {"states", "reasons" (per cycle), "notes"
    ((title, message)...), "titles", "latch" (what the file then holds for the
    cordless, None with no file), "clock", "stop" (the poor call's end)}."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    clk = _Clock() if after is None else _Clock(wall=after["clock"].time() + 30,
                                                mono=after["clock"].mono + 30)
    stop = int(clk.start_wall) - age if after is None else after["stop"]
    legs = [_live_leg(stop - 1, loss_tx_pct=2.5)]
    good = None if newer_from is None else int(clk.start_wall) + 30 * newer_from - 10
    if good is not None:
        legs.append(_live_leg(good - 1))

    def records(c):
        recs = {"record0": _handset(stop, "2.2")}
        if good is not None and c >= newer_from:
            recs["record1"] = _handset(good, "4.4")
        return recs
    cordless, notes, _rows, _cap = _drive_cordless(
        tmp_path, legs, records, cycles=cycles, clock=clk, login_ok=lambda c: c not in failed)
    path = tmp_path / "devhealth-alerts.json"
    return {"states": [st for st, _a in cordless],
            "reasons": [a.get("reasons") or [] for _st, a in cordless],
            "notes": notes, "titles": [t for t, _m in notes],
            "latch": _saved(str(path))["cordless"] if path.exists() else None,
            "clock": clk, "stop": stop}


def test_a_failed_login_before_a_poor_call_ages_out_is_still_a_lapse(tmp_path) -> None:
    r = _aging_poor_call(tmp_path / "steady", 4)
    check(f"login: precondition — with every login good, the alert lapses ({r['titles']})",
          r["titles"] == [_CL_DEG, _CL_LAPSED])
    check("login: precondition — it was raised on the poor call alone",
          len(r["reasons"][1]) == 1 and r["reasons"][1][0].startswith(dh.MOS_REASON))
    for why, failed, cycles in (("the last cycle in the window", (2,), 4),
                                ("the cycle the call leaves the window on", (3,), 5),
                                ("both", (2, 3), 5), ("six of them", range(2, 8), 9)):
        r = _aging_poor_call(tmp_path / why.replace(" ", "-"), cycles, failed=failed)
        bad = [c for c, rs in enumerate(r["reasons"]) if any(_API_REASON in x for x in rs)]
        check(f"login fails on {why}: precondition — 'degraded' on the API alone there ({bad})",
              bad == list(failed) and all(len(r["reasons"][c]) == 1 for c in failed)
              and r["states"] == ["degraded"] * (cycles - 1) + ["ok"])
        check(f"login fails on {why}: one alert, and its clear is 'alert lapsed', not "
              f"'recovered' ({r['titles']})", r["titles"] == [_CL_DEG, _CL_LAPSED])
        check(f"login fails on {why}: ...saying nothing new was measured",
              "nothing new was measured" in r["notes"][1][1])
    # A newer good call is the poor one measured again.
    for why, newer, cycles in (("on the clearing cycle", 3, 4), ("on the failed cycle", 2, 4)):
        r = _aging_poor_call(tmp_path / f"newer-{newer}", cycles, failed=(2,), newer_from=newer)
        check(f"login: control — a newer good call, ended before {why[3:]}, is a recovery "
              f"({r['titles']})", r["titles"] == [_CL_DEG, _CL_OK])
    # The API itself out, with a poor call too old to count on the handset.
    r = _aging_poor_call(tmp_path / "outage", 4, failed=(0, 1, 2), age=2000)
    check(f"login: control — an alert raised on the API is a recovery when the login works "
          f"({r['titles']})", r["titles"] == [_CL_DEG, _CL_OK] and _API_REASON in r["notes"][0][1])
    # ...and with the poor call still counting on the cycle before the alert.
    r = _aging_poor_call(tmp_path / "outage-2", 4, failed=(1, 2), age=820)
    check(f"login: control — the API out on the cycle that raises the alert, though the cycle "
          f"before read a poor call: a recovery ({r['titles']})",
          r["titles"] == [_CL_DEG, _CL_OK] and _API_REASON in r["notes"][0][1])


def test_a_failed_login_across_a_restart_is_still_a_lapse(tmp_path) -> None:
    """The latch saves the reasons the alert rests on, so a restart after the
    failed login, or a failed login after the restart, is no recovery either."""
    def check_lapse(why, r1, r2):
        check(f"{why}: precondition — the first run leaves the alert out ({r1['titles']})",
              r1["titles"] == [_CL_DEG])
        check(f"{why}: the restarted run's clear is 'alert lapsed' ({r2['titles']})",
              r2["titles"] == [_CL_LAPSED])
        check(f"{why}: the latch on disk is cleared", r2["latch"]["alerted"] is None)

    d = tmp_path / "before"
    r1 = _aging_poor_call(d, 3, failed=(2,))
    check(f"login, then restart: the latch keeps the poor call and its end ({r1['latch']})",
          r1["latch"]["reasons"] == r1["reasons"][1]
          and r1["latch"]["call_end"] == float(r1["stop"]))
    check_lapse("login, then restart", r1, _aging_poor_call(d, 1, after=r1))

    d = tmp_path / "after"
    r1 = _aging_poor_call(d, 2)
    check_lapse("restart, then login", r1, _aging_poor_call(d, 2, failed=(0,), after=r1))

    d = tmp_path / "newer"
    r1 = _aging_poor_call(d, 3, failed=(2,))
    r2 = _aging_poor_call(d, 1, newer_from=0, after=r1)
    check(f"restart: control — a newer good call is a recovery ({r2['titles']})",
          r1["titles"] == [_CL_DEG] and r2["titles"] == [_CL_OK])
    d = tmp_path / "outage"
    r1 = _aging_poor_call(d, 3, failed=(0, 1, 2), age=2000)
    r2 = _aging_poor_call(d, 1, after=r1)
    check(f"restart: control — an alert raised on the API is a recovery ({r2['titles']})",
          r1["titles"] == [_CL_DEG] and r2["titles"] == [_CL_OK]
          and r1["latch"]["call_end"] is None)


def test_only_a_failed_login_leaves_the_poor_call_in_place() -> None:
    """Each cycle's snapshot given, through the real loop: a condition that was
    measured (Wi-Fi, battery, reachability) still replaces the poor call, so
    its clearing is the recovery it was on 0.130.0."""
    def poor(end, **kw):
        return {**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": 100, "last_mos_end_ts": end,
                "last_mos_ledger_tx": "impaired", **kw}
    p, aged = poor(1000.0), poor(1000.0, last_mos_age_s=1000)
    good = {**poor(1300.0), "last_mos": 4.4, "last_mos_ledger_tx": "clean"}
    weak, low = {"wifi_signal": 1}, {"battery_pct": 25, "charging": False}
    dead = {**_HEALTHY_SNAP, "battery_pct": 10, "charging": False}
    api = {"reachable": True, "api_ok": False}
    gone = {"reachable": False, "api_ok": False}

    def titles(*snaps):
        left = list(snaps)
        _s, notes = _drive_loop(_reg_rollup(False), len(snaps), interval=120,
                                probe=lambda *a, **k: dict(left.pop(0)),
                                env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
        check("cycles: precondition — every snapshot was read", left == [])
        return [t for t, _m in notes if "cordless" in t]
    for why, snaps, want in (
            ("nothing else", (p, p, aged), [_CL_DEG, _CL_LAPSED]),
            ("a failed login", (p, p, api, aged), [_CL_DEG, _CL_LAPSED]),
            ("failed logins and the same call between", (p, p, api, p, api, aged),
             [_CL_DEG, _CL_LAPSED]),
            ("a newer poor call, then a failed login",
             (p, p, poor(1300.0), api, poor(1300.0, last_mos_age_s=1000)), [_CL_DEG, _CL_LAPSED]),
            ("a failed login, then a newer good call", (p, p, api, good), [_CL_DEG, _CL_OK]),
            ("weak Wi-Fi measured back to normal", (p, p, {**aged, **weak}, aged),
             [_CL_DEG, _CL_OK]),
            ("a low battery, then charging", (p, p, {**aged, **low}, aged), [_CL_DEG, _CL_OK]),
            ("weak Wi-Fi, then a failed login", (p, p, {**aged, **weak}, api, aged),
             [_CL_DEG, _CL_OK]),
            ("unreachable on two cycles", (p, p, gone, gone, aged), [_CL_DEG, _CL_CRIT, _CL_OK]),
            # ...and no login after the poor call that a critical alert came down to.
            ("a dead battery first, then a failed login", (dead, dead, p, api, aged),
             [_CL_CRIT, _CL_LAPSED])):
        got = titles(*snaps)
        check(f"poor call, then {why}: {want} ({got})", got == want)
    # Alerts that never rested on the poor call alone, as before.
    w, wp = {**_HEALTHY_SNAP, **weak}, poor(1000.0, **weak)
    for why, snaps, want in (
            ("weak Wi-Fi alone", (w, w, _HEALTHY_SNAP), _CL_OK),
            ("weak Wi-Fi and a poor call, then a failed login", (wp, wp, api, aged), _CL_OK),
            ("the API, then again after a poor call", (api, api, aged, p, api, api, aged), _CL_OK)):
        got = titles(*snaps)
        check(f"raised on {why}: 'recovered' ({got})", got[-1] == want and _CL_LAPSED not in got)


def test_the_reasons_kept_after_a_failed_login() -> None:
    after = dh.reasons_after
    mos, api = [f"{dh.MOS_REASON} (MOS 2.2, 850s ago)"], [dh.API_REASON]
    out = {"alerted": "degraded", "reasons": mos}
    check("kept: a failed login leaves the poor call", after(out, api) == mos)
    check("kept: ...but not where no alert is out",
          after({"alerted": None, "reasons": mos}, api) == api and after({"reasons": mos}, api) == api)
    check("kept: ...nor where the alert rests on something else, or on nothing known",
          after({**out, "reasons": ["weak"]}, api) == api
          and after({**out, "reasons": mos + ["weak"]}, api) == api
          and after({**out, "reasons": []}, api) == api and after({"alerted": "degraded"}, api) == api)
    for rs in (["weak"], mos + ["weak"], [dh.UNREGISTERED_REASON] + api,
               [f"{dh.MOS_REASON} (MOS 1.9, 30s ago)"]):
        check(f"kept: any other reading replaces it ({rs})", after(out, rs) == rs)
    check("kept: a copy, so the state and the cycle never share a list",
          after(out, api) is not mos and after(out, api) is not api)
    check("kept: classify_cordless gives that very reason for a failed login",
          dh.classify_cordless({"reachable": True, "api_ok": False},
                               {"mos_min": 3.0, "mos_window": 900, "battery_warn": 30,
                                "battery_crit": 15, "wifi_min": 2}) == ("degraded", api))


# --------------------------------------------------------------------------- #
# v0.130.2: why a login failed. Every failure gave one reason, "wrong
# cordless_password, or a cordless_cert_sha256 mismatch", so a handset slow to
# answer (two polls on 2026-12-09, at 00:47 and 01:43) was reported as a wrong
# password that the next poll, two minutes later, logged in with.
# --------------------------------------------------------------------------- #
_SALT = (200, json.dumps({"response": "success", "body": "salt-1"}))
_SID = (200, json.dumps({"response": "success", "body": {"sid": "s-1"}}))


def _login(*answers):
    """A _WP that has tried to log in, its requests answered in turn by `answers`
    (an exception is raised). Returns (logged in, the _WP)."""
    left = list(answers)

    def _req(method, path, body=None):
        a = left.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a
    wp = dh._WP("192.0.2.1", "secret-pw")
    wp._req = _req
    return wp.login(), wp


def test_a_failed_login_says_why() -> None:
    import http.client
    import ssl
    ok, wp = _login(_SALT, _SID)
    check("login: works, and nothing is wrong",
          ok is True and wp.sid == "s-1" and wp.login_error is None and wp.login_detail is None)
    refused = (200, json.dumps({"response": "error", "body": "x"}))
    for why, answers, error, detail in (
            ("a timeout", (TimeoutError("timed out"),), "no-answer", "TimeoutError"),
            ("a timeout on the second request", (_SALT, TimeoutError()), "no-answer", "TimeoutError"),
            ("a reset", (ConnectionResetError(54, "reset"),), "no-answer", "ConnectionResetError"),
            ("a TLS failure", (ssl.SSLError("handshake"),), "no-answer", "SSLError"),
            ("a cut-off answer", (http.client.RemoteDisconnected("gone"),), "no-answer",
             "RemoteDisconnected"),
            ("an HTML page", ((503, "<html>busy</html>"),), "no-answer", "JSONDecodeError"),
            ("no salt", ((200, "{}"),), "no-answer", None),
            ("an empty object", ((200, "null"),), "no-answer", None),
            ("an answer that is not an object", (_SALT, (200, "[]")), "no-answer", "AttributeError"),
            ("an answer with no verdict", (_SALT, (200, "{}")), "no-answer", None),
            ("a success with no session", (_SALT, (200, json.dumps({"response": "success"}))),
             "no-answer", "KeyError"),
            ("a refusal", (_SALT, refused), "refused", None),
            ("a certificate that is not the pinned one",
             (ssl.SSLCertVerificationError("WP826 certificate does not match"),), "certificate",
             "SSLCertVerificationError")):
        ok, wp = _login(*answers)
        check(f"login: {why} -> {error} ({wp.login_error}, {wp.login_detail})",
              ok is False and (wp.login_error, wp.login_detail) == (error, detail)
              and wp.sid is None)
    # A later login that works forgets the failure.
    ok, wp = _login(TimeoutError(), _SALT, _SID)
    check("login: then one that works", wp.login() is True and wp.login_error is None
          and wp.login_detail is None)


def test_the_pin_check_reports_itself() -> None:
    """The pin's own refusal, from the real _req."""
    class FakeSock:
        def getpeercert(self, binary_form=False):
            return b"an-impostor-certificate"

    class FakeConn:
        def __init__(self, *a, **kw):
            self.sock = None

        def connect(self):
            self.sock = FakeSock()

        def close(self):
            pass
    real = dh.http.client.HTTPSConnection
    dh.http.client.HTTPSConnection = FakeConn
    try:
        wp = dh._WP("192.0.2.1", "pw", cert_pin="ab" * 32)
        check("pin: the login fails on the certificate",
              wp.login() is False and wp.login_error == "certificate")
    finally:
        dh.http.client.HTTPSConnection = real


def test_the_api_reason_names_the_cause_it_found() -> None:
    def reasons(error):
        snap = {"reachable": True, "api_ok": False}
        if error is not None:
            snap["api_error"] = error
        lvl, why = dh.classify_cordless(snap, TH)
        check(f"api reason: {error}: degraded, one reason", lvl == "degraded" and len(why) == 1)
        check(f"api reason: {error}: says the API is unreadable",
              why[0].startswith(dh.API_UNREADABLE))
        return why[0]
    slow, refused, cert = reasons("no-answer"), reasons("refused"), reasons("certificate")
    check("api reason: no answer blames neither the password nor the certificate",
          "password" not in slow and "cert" not in slow and "no usable reply" in slow)
    check("api reason: a refusal names the password alone",
          "cordless_password" in refused and "cert" not in refused)
    check("api reason: a mismatch names the certificate, and that nothing was sent",
          "cordless_cert_sha256" in cert and "no password was sent" in cert
          and "cordless_password" not in cert)
    for error in (None, "something new"):
        check(f"api reason: {error}: both, as before", reasons(error) == dh.API_REASON)
    check("api reason: every one is known to reasons_after by its start",
          all(r.startswith(dh.API_UNREADABLE) for r in (*dh.API_REASONS.values(), dh.API_REASON)))


def test_the_snapshot_carries_why_the_login_failed(monkeypatch) -> None:
    class _WP:
        login_error, login_detail = "no-answer", "TimeoutError"

        def __init__(self, *a, **k):
            pass

        def login(self):
            return False
    monkeypatch.setattr(dh, "_WP", _WP)
    monkeypatch.setattr(dh, "_tcp_open", lambda ip, port, timeout=3.0: True)
    snap = dh.probe_cordless("192.0.2.1", "x")
    check("snapshot: why", snap == {"reachable": True, "api_ok": False, "api_error": "no-answer",
                                    "api_error_detail": "TimeoutError"})
    check("snapshot: no password, no login to fail",
          dh.probe_cordless("192.0.2.1", "") == {"reachable": True, "api_ok": False})


def _cordless_cycles(*snaps):
    """Each snapshot through the real loop, one a cycle. Returns
    (cordless publishes as (state, attrs), notifications)."""
    left = list(snaps)
    sets, notes = _drive_loop(_reg_rollup(False), len(snaps), interval=120,
                              probe=lambda *a, **k: dict(left.pop(0)),
                              env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
    check("cycles: precondition — every snapshot was read", left == [])
    return ([(st, a) for eid, st, a in sets if eid == "sensor.switchboard_cordless_health"],
            [(t, m) for t, m in notes if "cordless" in t.lower()])


def test_a_failed_login_is_logged_once_with_why(capsys) -> None:
    slow = {"reachable": True, "api_ok": False, "api_error": "no-answer",
            "api_error_detail": "TimeoutError"}
    bad = {"reachable": True, "api_ok": False, "api_error": "refused", "api_error_detail": None}
    gone = {"reachable": False, "api_ok": False, "api_error": "no-answer",
            "api_error_detail": "TimeoutError"}
    none = {"reachable": True, "api_ok": False}

    def lines(*snaps):
        capsys.readouterr()
        _cordless_cycles(*snaps)
        return [ln.split("[devhealth] ", 1)[1] for ln in capsys.readouterr().out.splitlines()
                if "login failed" in ln]
    s, r = "cordless login failed: no-answer (TimeoutError)", "cordless login failed: refused"
    for why, snaps, want in (
            ("a login that works", (_HEALTHY_SNAP, _HEALTHY_SNAP), []),
            ("one slow poll", (_HEALTHY_SNAP, slow, _HEALTHY_SNAP), [s]),
            ("an outage", (slow, slow, slow), [s]),
            ("two slow polls apart", (slow, _HEALTHY_SNAP, slow), [s, s]),
            ("another cause", (slow, bad, bad), [s, r]),
            ("an unreachable handset", (gone, gone), []),
            ("...and back", (slow, gone, slow), [s]),
            ("no password set", (none, none), [])):
        got = lines(*snaps)
        check(f"login log: {why}: {want} ({got})", got == want)


# --------------------------------------------------------------------------- #
# v0.130.2: a battery or Wi-Fi reading that could not be taken is not a good one.
# Each is a request of its own after the login. One that failed left its value
# out of the snapshot, classify_cordless read nothing wrong, and an alert out on
# a nearly dead battery was answered with "Cordless recovered - back to normal",
# then raised again two polls later.
# --------------------------------------------------------------------------- #
_LOW = {**_HEALTHY_SNAP, "battery_pct": 10, "charging": False}
_NO_BATTERY = {k: v for k, v in _HEALTHY_SNAP.items() if k not in ("battery_pct", "charging")}
_NO_WIFI = {k: v for k, v in _HEALTHY_SNAP.items() if not k.startswith("wifi")}
_SLOW = {"reachable": True, "api_ok": False, "api_error": "no-answer"}


def test_a_missing_battery_reading_does_not_clear_a_battery_alert() -> None:
    weak, lost = {**_HEALTHY_SNAP, "wifi_signal": 1}, {**_HEALTHY_SNAP, "wifi_connected": False}
    no_signal = {k: v for k, v in _HEALTHY_SNAP.items() if k != "wifi_signal"}
    gone = {"reachable": False, "api_ok": False}
    low = {**_LOW, "battery_pct": 22}
    for why, snaps, states, titles in (
            ("battery, unread once", (_LOW, _LOW, _NO_BATTERY, _LOW), ["critical"] * 4, [_CL_CRIT]),
            ("battery, unread for long, then charged", (_LOW, _LOW, *[_NO_BATTERY] * 5, _HEALTHY_SNAP),
             ["critical"] * 7 + ["ok"], [_CL_CRIT, _CL_OK]),
            ("battery, the login failing too", (_LOW, _LOW, _SLOW, _NO_BATTERY, _HEALTHY_SNAP),
             ["critical", "critical", "degraded", "critical", "ok"], [_CL_CRIT, _CL_OK]),
            ("low battery, the handset gone (worse) and back",
             (low, low, gone, gone, _NO_BATTERY, low, _HEALTHY_SNAP),
             ["degraded"] * 2 + ["critical"] * 2 + ["degraded"] * 2 + ["ok"],
             [_CL_DEG, _CL_CRIT, _CL_OK]),
            ("low battery, gone (worse), the login failing, and back",
             (low, low, gone, gone, _SLOW, _NO_BATTERY, _HEALTHY_SNAP),
             ["degraded"] * 2 + ["critical"] * 2 + ["degraded"] * 2 + ["ok"],
             [_CL_DEG, _CL_CRIT, _CL_OK]),
            ("battery, the handset gone and back", (_LOW, _LOW, gone, _NO_BATTERY, _HEALTHY_SNAP),
             ["critical"] * 4 + ["ok"], [_CL_CRIT, _CL_OK]),
            ("weak Wi-Fi", (weak, weak, _NO_WIFI, _HEALTHY_SNAP), ["degraded"] * 3 + ["ok"],
             [_CL_DEG, _CL_OK]),
            ("weak Wi-Fi, connected but no signal read", (weak, weak, no_signal, _HEALTHY_SNAP),
             ["degraded"] * 3 + ["ok"], [_CL_DEG, _CL_OK]),
            ("lost Wi-Fi", (lost, lost, _NO_WIFI, _HEALTHY_SNAP), ["degraded"] * 3 + ["ok"],
             [_CL_DEG, _CL_OK]),
            # Controls: a reading that says it is over, and one of the other kind.
            ("lost Wi-Fi, connected but no signal read", (lost, lost, no_signal), ["degraded"] * 2 + ["ok"],
             [_CL_DEG, _CL_OK]),
            ("battery, Wi-Fi unread", (_LOW, _LOW, _NO_WIFI), ["critical"] * 2 + ["ok"],
             [_CL_CRIT, _CL_OK]),
            ("weak Wi-Fi, battery unread", (weak, weak, _NO_BATTERY), ["degraded"] * 2 + ["ok"],
             [_CL_DEG, _CL_OK]),
            ("battery, read charged", (_LOW, _LOW, _HEALTHY_SNAP), ["critical"] * 2 + ["ok"],
             [_CL_CRIT, _CL_OK]),
            ("battery, recovered, then unread", (_LOW, _LOW, _HEALTHY_SNAP, _NO_BATTERY),
             ["critical"] * 2 + ["ok"] * 2, [_CL_CRIT, _CL_OK]),
            ("nothing wrong, nothing read", (_HEALTHY_SNAP, _NO_BATTERY, _NO_WIFI), ["ok"] * 3, []),
            # Two things wrong, and the one that clears is not the one unread.
            ("battery unread while the Wi-Fi is weak, then neither",
             (_LOW, _LOW, {**_NO_BATTERY, "wifi_signal": 1}, _NO_BATTERY, _HEALTHY_SNAP),
             ["critical", "critical", "degraded", "critical", "ok"], [_CL_CRIT, _CL_OK])):
        pubs, notes = _cordless_cycles(*snaps)
        check(f"unread: {why}: states {states} ({[st for st, _a in pubs]})",
              [st for st, _a in pubs] == states)
        check(f"unread: {why}: {titles} ({[t for t, _m in notes]})", [t for t, _m in notes] == titles)


def test_the_sensor_keeps_the_reason_while_its_reading_is_missing() -> None:
    pubs, _notes = _cordless_cycles(_LOW, _LOW, _NO_BATTERY)
    st, a = pubs[2]
    check(f"unread: the reason stays on the sensor ({a['reasons']})",
          st == a["health"] == "critical" and a["reasons"] == pubs[1][1]["reasons"]
          and a["reasons"][0].startswith("battery 10%"))
    check("unread: ...but not the battery figure, which this cycle did not read",
          "battery_pct" not in a and pubs[1][1]["battery_pct"] == 10)
    check("unread: ...and what it did read is there", a["wifi_signal"] == 4 and a["reachable"] is True)
    # What it did read is no longer a reason: not beside a reading that says otherwise.
    low, gone = {**_LOW, "battery_pct": 22}, {"reachable": False, "api_ok": False}
    for why, snaps in (("the handset unreachable", (low, low, gone, _NO_BATTERY, _NO_BATTERY)),
                       ("weak Wi-Fi", ({**low, "wifi_signal": 1},) * 2 + (_NO_BATTERY,)),
                       ("a failed login", (low, low, _SLOW, _NO_BATTERY))):
        pubs, _notes = _cordless_cycles(*snaps)
        st, a = pubs[-1]
        check(f"unread: after {why}, the battery alone ({st}, {a['reasons']})",
              st == a["health"] == "degraded" and a["reasons"] == ["battery 22% and discharging (low)"])
    pubs, _notes = _cordless_cycles(_LOW, _LOW, _HEALTHY_SNAP, _NO_BATTERY)
    check("unread: after a recovery, nothing is kept", pubs[3][0] == "ok" and pubs[3][1]["reasons"] == [])


def test_the_registration_reason_goes_when_it_registers_with_the_battery_unread() -> None:
    """The battery holds the alert; "it cannot ring" does not stay beside
    sip_registered true."""
    off = [False] * 4 + [True] * 8 + [False] * 4
    snaps = [_LOW] * 4 + [_NO_BATTERY] * 12
    left = list(snaps)
    sets, notes = _drive_loop(_reg_rollup(lambda c: off[min(c, len(off) - 1)]), len(snaps),
                              interval=300, probe=lambda *a, **k: dict(left.pop(0)),
                              env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
    pubs = [(st, a) for eid, st, a in sets if eid == "sensor.switchboard_cordless_health"]
    check("registration: precondition — it was the reason while it lasted",
          any(dh.UNREGISTERED_REASON in a["reasons"] for _st, a in pubs[4:12]))
    check("registration: never beside sip_registered true",
          not any(dh.UNREGISTERED_REASON in a["reasons"] for _st, a in pubs
                  if a["sip_registered"] is True))
    st, a = pubs[-1]
    check(f"registration: the battery is what is left ({st}, {a['reasons']})",
          st == "critical" and len(a["reasons"]) == 1 and a["reasons"][0].startswith("battery 10%"))
    check("registration: no recovery for a battery not read", _CL_OK not in [t for t, _m in notes])
    # ...and it stays while registration is unknown: no recovery until that is read.
    left = [_LOW] * 7 + [_NO_BATTERY] + [_HEALTHY_SNAP] * 4
    unregistered = _reg_rollup(True)
    _sets, notes = _drive_loop(lambda c, clk: unregistered(c, clk) if c < 7 else None, len(left),
                               interval=300, probe=lambda *a, **k: dict(left.pop(0)),
                               env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
    titles = [t for t, _m in notes]
    check(f"registration: unknown is no recovery ({titles})",
          _CL_CRIT in titles and _CL_OK not in titles)


def test_an_unreachable_cordless_stays_critical_when_there_is_nothing_to_probe() -> None:
    """cordless_ip blank: a weak or dying cordless drops off the LAN, then loses
    its registration, and with it the address to probe. That cycle reads no
    battery, no Wi-Fi and no reachability, so it disproves nothing."""
    gone = {"reachable": False, "api_ok": False}
    for why, first in (("low battery", {**_LOW, "battery_pct": 22}),
                       ("weak Wi-Fi", {**_HEALTHY_SNAP, "wifi_signal": 1})):
        left = [first] * 2 + [gone] * 2
        sets, notes = _drive_loop(_reg_rollup(lambda c: c >= 10), 11, interval=120,
                                  probe=lambda *a, **k: dict(left.pop(0)),
                                  contact_at=lambda c, clk: "192.0.2.1" if c < 4 else None,
                                  env={"CORDLESS_EXT": "19"})
        pubs = [(st, a) for eid, st, a in sets if eid == "sensor.switchboard_cordless_health"]
        check(f"{why}, gone: precondition — the last cycles probed nothing",
              left == [] and all(a["reachable"] is None for _st, a in pubs[4:]))
        check(f"{why}, gone: critical ever since ({[st for st, _a in pubs]})",
              len(pubs) > 5 and all(st == "critical" for st, _a in pubs[2:]))
        check(f"{why}, gone: and unreachable",
              all(dh.UNREACHABLE_REASON in a["reasons"] for _st, a in pubs[2:-1]))
        check(f"{why}, gone: no recovery ({notes})", _CL_OK not in [t for t, _m in notes])


def test_a_missing_reading_does_not_restart_the_count() -> None:
    """No alert is out yet: the unread cycle counts neither way, so the second low
    reading still raises it."""
    pubs, notes = _cordless_cycles(_LOW, _NO_BATTERY, _LOW)
    check(f"unread: counted across ({[st for st, _a in pubs]}, {notes})",
          [st for st, _a in pubs] == ["critical"] * 3 and [t for t, _m in notes] == [_CL_CRIT])
    pubs, notes = _cordless_cycles(_LOW, _NO_BATTERY, _NO_BATTERY)
    check("unread: an unread cycle never raises one", notes == [])
    pubs, notes = _cordless_cycles(_LOW, _NO_BATTERY, _HEALTHY_SNAP, _LOW)
    check("unread: ...and a good reading still starts the count over",
          [st for st, _a in pubs] == ["critical", "critical", "ok", "critical"] and notes == [])


def test_a_missing_reading_holds_the_alert_across_a_restart(tmp_path) -> None:
    latch, at = tmp_path / "latch.json", {"wall": _Clock().start_wall}

    def run(*snaps):
        left = list(snaps)
        clk = _Clock(wall=at["wall"])
        at["wall"] += 3600
        _s, notes = _drive_loop(_reg_rollup(False), len(snaps), interval=120, mod=_process(),
                                clock=clk, state_path=str(latch), probe=lambda *a, **k: dict(left.pop(0)),
                                env={"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"})
        return [t for t, _m in notes if "cordless" in t.lower()]
    check("restart: the alert is raised", run(_LOW, _LOW) == [_CL_CRIT])
    check("restart: an unread battery says nothing", run(_NO_BATTERY, _NO_BATTERY) == [])
    check("restart: a failed login, then an unread battery, say nothing",
          run(_SLOW, _NO_BATTERY) == [])
    check("restart: the battery read charged is the recovery", run(_HEALTHY_SNAP) == [_CL_OK])


def test_which_reasons_a_cycle_could_not_read() -> None:
    f = dh.unread_reasons
    bat, weak, lost = "battery 10% and discharging (low)", "Wi-Fi signal weak (1/5)", "Wi-Fi disconnected"
    mos = f"{dh.MOS_REASON} (MOS 2.2, 10s ago)"
    every = [bat, weak, lost, mos, dh.API_REASON, dh.UNREGISTERED_REASON]
    check("unread: nothing to ask", f(None, {}) == [] and f([], {}) == [])
    check("unread: no reading at all", f(every, {}) == [bat, weak, lost])
    check("unread: every reading", f(every, _HEALTHY_SNAP) == [])
    check("unread: a battery known to be charging is read",
          f([bat], {"charging": True}) == [] and f([bat], {"charging": False}) == [bat])
    check("unread: a battery at 0 % is read", f([bat], {"battery_pct": 0}) == [])
    check("unread: no signal is a reading of lost Wi-Fi, not of weak",
          f([weak, lost], {"wifi_connected": True}) == [weak])
    check("unread: a signal of 0 is a reading", f([weak], {"wifi_connected": True, "wifi_signal": 0}) == [])
    check("unread: no Wi-Fi at all is one of both", f([weak, lost], {"wifi_connected": False}) == [])
    check("unread: the reasons classify_cordless gives are the ones it knows",
          all(f(dh.classify_cordless(s, TH)[1], {}) for s in (
              _LOW, {**_LOW, "battery_pct": 25}, {**_HEALTHY_SNAP, "wifi_signal": 1},
              {**_HEALTHY_SNAP, "wifi_connected": False})))


def test_the_reasons_kept_while_a_reading_is_missing() -> None:
    after = dh.reasons_after
    bat, weak = "battery 10% and discharging (low)", "Wi-Fi signal weak (1/5)"
    mos, slow = f"{dh.MOS_REASON} (MOS 2.2, 850s ago)", dh.API_REASONS["no-answer"]
    out = {"alerted": "critical", "reasons": [bat]}
    check("kept: any failed login leaves the battery, the Wi-Fi and the poor call",
          all(after({**out, "reasons": rs}, [r]) == rs for rs in ([bat], [weak], [mos], [bat, mos])
              for r in (*dh.API_REASONS.values(), dh.API_REASON)))
    check("kept: an unread battery stays beside what was read",
          after(out, [weak], {"wifi_connected": True, "wifi_signal": 1}) == [bat, weak])
    check("kept: ...and beside an unreachable handset's reason",
          after(out, ["cordless unreachable"], {"reachable": False}) == [bat, "cordless unreachable"])
    check("kept: a battery read again is not kept",
          after(out, [weak], {**_HEALTHY_SNAP, "wifi_signal": 1}) == [weak])
    check("kept: with no alert out, what was read",
          after({"alerted": None, "reasons": [bat]}, [slow]) == [slow])


def test_a_pending_phone_is_no_reading_for_a_down_run() -> None:
    """v0.130.3: rtpmon counts a phone it has not checked yet (pending_exts)
    with the reachable ones, so it is not reported down. Here it is no reading:
    right after a restart every phone is pending, on contacts saved before it."""
    gw = [str(e) for e in _GW]
    base = {"unreachable_exts": ["20"], "offline_exts": ["20"],
            "never_registered_exts": ["20"], "expected": 9}
    r = dh.down_run_readings({**base, "pending_exts": gw + ["19"]}, "19", gw)
    check("pending: all pending -> no reading for any run",
          r == {"cordless": None, "ports": None, "fleet": None})
    r = dh.down_run_readings({**base, "pending_exts": ["19"]}, "19", gw)
    check("pending: the cordless pending, the ports up -> only the cordless unread",
          r == {"cordless": None, "ports": False, "fleet": None})
    down = {**base, "unreachable_exts": gw + ["20"], "offline_exts": gw + ["20"],
            "pending_exts": ["19"]}
    r = dh.down_run_readings(down, "19", gw)
    check("pending: ports the sample shows down stay down, and so does the fleet",
          r == {"cordless": None, "ports": True, "fleet": True})
    r = dh.down_run_readings(base, "19", gw)
    check("pending: none pending -> as before",
          r == {"cordless": False, "ports": False, "fleet": False})


def test_a_restart_into_a_gateway_outage_keeps_the_gateway_wording() -> None:
    """The first rollup after a restart has every phone pending and nothing
    down; read as up, it made the ports and the cordless look seen up, so their
    down runs started together on the next rollup and the CRITICAL named the
    host. It is the case of both already down at the first reading."""
    base = _reg_rollup(lambda c: c >= 1, ports_down=lambda c: c >= 1)

    def restart(cycle, clk):
        attrs = base(cycle, clk)
        if cycle == 0:
            attrs["pending_exts"] = [str(e) for e in _GW] + ["19"]
            attrs["other_rtt_ms"] = None
        return attrs
    _sets, notes = _drive_loop(restart, cycles=5, interval=200, env={"CORDLESS_EXT": "19"})
    gw = [m for t, m in notes if t == "Switchboard: gxw gateway CRITICAL"]
    check("restart: one gateway CRITICAL with the gateway wording",
          len(gw) == 1 and "GXW gateway likely lost power" in gw[0])


def _dead_gateway_rollup(pending_at, pending):
    """A GXW that is down from the start, read every 120 s against an rtpmon
    sample every 300 s; sample `pending_at` lists `pending` (all nine, as after
    an Asterisk restart, unless given) as not yet checked, with nothing down."""
    def at(_cycle, clk):
        k = int((clk.time() - clk.start_wall) // 300)
        base = {"measured_at": _iso(clk.start_wall + k * 300 + 5),
                "poll_interval_s": 300, "expected": 9,
                "never_registered_exts": [], "offline_exts": []}
        if k == pending_at:
            down = [e for e in _GW if e not in pending]
            return dict(base, unreachable_exts=down, pending_exts=list(pending))
        return dict(base, unreachable_exts=list(_GW), pending_exts=[])
    return at


def test_an_unchecked_gateway_is_not_a_recovery() -> None:
    """★ Round two of the review. A pending port is in neither down list, so
    the sample after an Asterisk restart read the dead gateway as "8 of 8 up":
    it sent the recovery, then a second CRITICAL. Pending ports that could
    change the level make the sample a blind one."""
    tl = []
    sets, _notes = _drive_loop(_dead_gateway_rollup(4, [str(e) for e in _GW] + ["19"]),
                               cycles=18, interval=120, timeline=tl)
    gw = [t for _c, t, _m in tl if "gateway" in t]
    check("unchecked gateway: one CRITICAL, no recovery",
          gw == ["Switchboard: gxw gateway CRITICAL"])
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("unchecked gateway: reads unknown for that sample, never ok",
          "unknown" in states and "ok" not in states[states.index("critical"):])
    why = [a.get("reasons") or [] for e, st, a in sets
           if e == "sensor.switchboard_gateway_health" and st == "unknown"]
    check("unchecked gateway: the unknown says why",
          any("not yet checked by Asterisk" in r for rs in why for r in rs))


def test_one_unchecked_port_on_a_dead_gateway_keeps_it_critical() -> None:
    """Seven ports down and one pending: counted either way the gateway is not
    up, so the pending port is a blind sample only if it could lift the level;
    all seven down plus one unread is still CRITICAL with no recovery."""
    tl = []
    _drive_loop(_dead_gateway_rollup(4, [str(_GW[0])]), cycles=18, interval=120, timeline=tl)
    gw = [t for _c, t, _m in tl if "gateway" in t]
    check("one unchecked port on a dead gateway: no recovery",
          "Switchboard: gxw gateway OK" not in gw and gw.count("Switchboard: gxw gateway CRITICAL") == 1)


def test_one_port_registering_afresh_on_a_working_gateway_is_judged() -> None:
    """A port that has just registered again is pending for a sample; past the
    start-up grace, with no alert out and the other seven answering, the
    gateway is judged as usual, not blind."""
    def at(cycle, clk):
        return {"measured_at": _iso(max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": 300, "expected": 9, "never_registered_exts": [],
                "offline_exts": [], "unreachable_exts": [],
                "pending_exts": [str(_GW[0])] if cycle >= 2 else []}
    sets, notes = _drive_loop(at, cycles=6, interval=200)
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("one port registering afresh: ok every cycle", states == ["ok"] * 6)
    check("one port registering afresh: no gateway notification",
          not [t for t, _m in notes if "gateway" in t])


def _restart_rollup(after_down: bool):
    """The rollups an add-on restart produces, one per devhealth read (every
    120 s, so devhealth starts inside its own 360 s grace): the first lists
    every phone as not yet checked by Asterisk with nothing down, as rtpmon's
    restart sample does; the later ones have the gateway's ports up, or all
    down when `after_down`."""
    def at(cycle, clk):
        base = {"measured_at": _iso(max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": 300, "expected": 9,
                "never_registered_exts": [], "offline_exts": []}
        if cycle == 0:
            return dict(base, unreachable_exts=[],
                        pending_exts=[str(e) for e in _GW] + ["19"])
        down = list(_GW) if after_down else []
        return dict(base, unreachable_exts=down, pending_exts=[])
    return at


def test_a_restart_reads_unknown_until_asterisk_checks_the_ports() -> None:
    """★ The 2026-12-13 log check. On an add-on restart devhealth is inside its
    start-up grace, where all ports down is only 'degraded'; the v0.130.3 rule
    ("the unchecked ports would make it critical") could not fire there, so the
    restart sample was published as 'ok, 8 of 8 up' from ports nobody had
    checked (live: 04:02:50Z, ports checked at 04:02:52)."""
    sets, notes = _drive_loop(_restart_rollup(after_down=False), cycles=5, interval=120)
    gw = [(st, a) for e, st, a in sets if e == "sensor.switchboard_gateway_health"]
    check("restart: the first reading is unknown, then ok",
          [st for st, _a in gw] == ["unknown", "ok", "ok", "ok", "ok"])
    check("restart: the unknown says the ports are not checked yet",
          any("not yet checked by Asterisk" in r for r in gw[0][1].get("reasons") or []))
    check("restart: no gateway notification", not [t for t, _m in notes if "gateway" in t])


def test_a_restart_into_a_dead_gateway_never_reads_ok() -> None:
    """The case the gap would have hidden: the gateway is already down when the
    add-on restarts. Nothing reads 'ok' at any point, and the alert waits for
    the grace and two samples, as before."""
    sets, notes = _drive_loop(_restart_rollup(after_down=True), cycles=8, interval=120)
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("restart into a dead gateway: never ok", "ok" not in states)
    check("restart into a dead gateway: unknown, then degraded in the grace, then critical",
          states[0] == "unknown" and states[1] == "degraded" and states[-1] == "critical")
    gw = [t for t, _m in notes if "gateway" in t]
    check("restart into a dead gateway: one CRITICAL, no recovery",
          gw == ["Switchboard: gxw gateway CRITICAL"])


def _sampled(shape):
    """Rollups read every 120 s against an rtpmon sample every 300 s;
    `shape(k)` gives sample k's (unreachable, pending) gateway ports."""
    def at(_cycle, clk):
        k = int((clk.time() - clk.start_wall) // 300)
        down, pending = shape(k)
        return {"measured_at": _iso(clk.start_wall + k * 300 + 5),
                "poll_interval_s": 300, "expected": 9, "never_registered_exts": [],
                "offline_exts": [], "unreachable_exts": list(down),
                "pending_exts": list(pending)}
    return at


def test_a_mixed_sample_just_after_a_restart_is_no_reading() -> None:
    """Right after an add-on restart the contacts are the ones saved before it:
    an unchecked port beside ports that answer may be dead. The first reading
    is unknown, not 'ok, 8 of 8 up'."""
    def at(cycle, clk):
        return {"measured_at": _iso(max(clk.time() - 5, clk.start_wall)),
                "poll_interval_s": 300, "expected": 9, "never_registered_exts": [],
                "offline_exts": [], "unreachable_exts": [],
                "pending_exts": [str(_GW[0]), str(_GW[1])] if cycle == 0 else []}
    sets, notes = _drive_loop(at, cycles=4, interval=120)
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("mixed restart sample: unknown, then ok", states == ["unknown", "ok", "ok", "ok"])
    check("mixed restart sample: no gateway notification",
          not [t for t, _m in notes if "gateway" in t])


def test_an_alert_on_unchecked_ports_is_not_recovered_by_them() -> None:
    """★ The v0.130.4 review. Ports 11-15 down raise DEGRADED; then a sample has
    them unchecked and 16-18 answering, as after an Asterisk restart where the
    working ports qualify first. Counted up, it read 'ok', sent a recovery, and
    raised the same alert again two samples later."""
    gw5 = [str(e) for e in _GW[:5]]
    def shape(k):
        if k in (2, 3) or k >= 5:
            return gw5, []
        if k == 4:
            return [], gw5
        return [], []
    tl = []
    sets, _notes = _drive_loop(_sampled(shape), cycles=18, interval=120, timeline=tl)
    gw = [t for _c, t, _m in tl if "gateway" in t]
    check("alert on unchecked ports: one alert, no recovery",
          len(gw) == 1 and "OK" not in gw[0])
    states = [st for e, st, _a in sets if e == "sensor.switchboard_gateway_health"]
    check("alert on unchecked ports: that sample reads unknown, never ok after the alert",
          "unknown" in states and "ok" not in states[states.index("degraded", 3):])


def test_a_gateway_that_comes_back_recovers_once_checked() -> None:
    """While a CRITICAL is out, a GXW that comes back registers every port
    afresh: that sample is no reading, and the recovery goes out on the next
    one, once Asterisk has checked them."""
    gw = [str(e) for e in _GW]
    def shape(k):
        if k < 4:
            return gw, []
        if k == 4:
            return [], gw
        return [], []
    tl = []
    sets, _notes = _drive_loop(_sampled(shape), cycles=16, interval=120, timeline=tl)
    seq = [(c, t) for c, t, _m in tl if "gateway" in t]
    check("comes back: CRITICAL, then one OK",
          [t for _c, t in seq] == ["Switchboard: gxw gateway CRITICAL", "Switchboard: gxw gateway OK"])
    check("comes back: the OK waits for the checked sample (k=5, from 1500 s)",
          seq[-1][0] * 120 >= 1500)


def test_gateway_unread() -> None:
    gw = ["11", "12", "13"]
    check("unread: just after a restart, an unchecked port beside answering ones",
          dh.gateway_unread({"pending_exts": ["11"]}, gw, [], settled=False) == ["11"])
    check("unread: not settled, nothing unchecked",
          dh.gateway_unread({}, gw, [], settled=False) == [])
    check("unread: every port unchecked", dh.gateway_unread(
        {"pending_exts": gw}, gw, []) == gw)
    check("unread: the rest down", dh.gateway_unread(
        {"pending_exts": ["11"]}, gw, ["12", "13"]) == ["11"])
    check("unread: one port answering is judged", dh.gateway_unread(
        {"pending_exts": ["11", "12"]}, gw, []) == [])
    check("unread: nothing unchecked", dh.gateway_unread({}, gw, gw) == [])
    check("unread: no gateway ports", dh.gateway_unread({"pending_exts": ["19"]}, [], []) == [])
    check("unread: numbers as ints too", dh.gateway_unread(
        {"pending_exts": [11, 12]}, [11, 12, 13], [13]) == ["11", "12"])


def test_unread_gateway_ports() -> None:
    attrs = {"pending_exts": ["12", "19", "11"]}
    check("unread ports: gateway ports only, in port order, not those down",
          dh.unread_gateway_ports(attrs, ["11", "12", "13"], ["12"]) == ["11"])
    check("unread ports: none listed", dh.unread_gateway_ports({}, ["11"], []) == [])


# ── v0.130.7: an alert's close is owed until it lands ──────────────────────────

_GW_CLEARED = "Switchboard: gxw gateway alert cleared"
_CL_CLEARED = "Switchboard: cordless alert cleared"
_DATED_RE = (r"\d\d:\d\d on (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{1,2} "
             r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)")


def _owed(life, device="gateway"):
    saved = life[2] or {}
    return (saved.get(device) or {}).get("owed")


def _logged(fn):
    """fn()'s result and everything it printed (stdout and stderr)."""
    import contextlib
    import io
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn()
    return result, out.getvalue() + err.getvalue()


def _fake_clocked(nr, clk):
    """notify_retry `nr` on the loop's own fake clock, so its hour and its
    longer window pass as the loop's cycles do."""
    import types
    nr.time = types.SimpleNamespace(time=clk.time, monotonic=clk.monotonic,
                                    localtime=time.localtime, strftime=time.strftime)
    return nr


def test_a_recovery_refused_and_lost_to_a_restart_is_closed_after_it() -> None:
    """v0.130.7. The GXW is down from sample 2 to 3: CRITICAL at 960 s,
    accepted, and the recovery at 1200 s is refused, and refused again on its
    retry. The add-on restarts. Before, the latch had been cleared when the
    recovery fired, the queue died with the process, and the CRITICAL card
    stayed in the drawer for good. The cleared latch now carries the close
    owed (one a v0.130.6 reader skips: alerted is null), and the restarted
    process posts it at once, in the past tense, dated, making no claim about
    the gateway now. Once it is accepted, the latch says nothing is owed."""
    import re
    nr = _nr_copy("notify_retry_devhealth_owed")
    (r1, r2), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12, retry=nr,
                               notify_ok=lambda c, t: "OK" not in t),
                          _run(lambda k: False, cycles=6, retry=nr))
    check(f"owed: precondition — CRITICAL shown, its recovery refused ({_gw_of(r1)})",
          _gw_of(r1)[:2] == [(8, _GW_CRIT), (10, _GW_OK)])
    owed, rec = _owed(r1), (r1[2] or {}).get("gateway") or {}
    check(f"owed: the cleared latch carries the close owed ({rec})",
          rec.get("alerted") is None and rec.get("reasons") == [] and rec.get("at") is None
          and isinstance(owed, dict) and owed.get("level") == "critical"
          and owed.get("event") == "recovered" and owed.get("unconfirmed") is False
          and owed.get("boot") == _BOOT_A and isinstance(owed.get("cleared"), int)
          and _START + 1200 <= owed["cleared"] <= _START + 1260)
    check(f"owed: the restarted process posts the close at once ({_gw_of(r2)})",
          _gw_of(r2) == [(0, _GW_CLEARED)])
    msg = [m for _c, t, m in r2[1] if t == _GW_CLEARED][0]
    check(f"owed: past tense, dated, no claim about now ({msg!r})",
          re.fullmatch(r"The GXW gateway critical alert cleared at " + _DATED_RE
                       + r": the gateway read healthy again\. No card saying so is "
                       r"recorded as shown\.", msg) is not None)
    check(f"owed: once accepted, nothing is owed ({r2[2]})",
          _owed(r2) is None and (r2[2] or {}).get("gateway", {}).get("alerted") is None)


def test_a_recovery_accepted_at_once_owes_nothing() -> None:
    """The control: a recovery card accepted on its first post closes the
    alert card, by id, and the cleared latch is the record earlier versions
    wrote, with no "owed" key."""
    (r1,), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12))
    check(f"accepted: CRITICAL then OK ({_gw_of(r1)})",
          _gw_of(r1) == [(8, _GW_CRIT), (10, _GW_OK)])
    check(f"accepted: the cleared record, exactly as before ({r1[2]})",
          r1[2]["gateway"] == {"alerted": None, "reasons": [], "at": None,
                               "announced": False, "call_end": None})


def test_a_recovery_sent_while_alerts_are_off_is_closed_once_they_are_on() -> None:
    """The CRITICAL card is shown; the add-on restarts with device health
    alerts off (turning them back on takes another restart), and the gateway
    recovers: nothing is sent. Before, the latch was cleared all the same, and
    once alerts were on the CRITICAL card stayed. The close is owed: a restart
    still off says so and posts nothing, and the first with alerts on posts
    it."""
    off = {"CORDLESS_EXT": "19", "DEVICE_HEALTH_ALERTS": "false"}
    ((r1, r2, r3, r4), _s), log = _logged(lambda: _lives(
        _run(lambda k: k >= 2, cycles=10), _run(lambda k: False, cycles=8, env=off),
        _run(lambda k: False, cycles=3, env=off), _run(lambda k: False, cycles=3)))
    check(f"muted: precondition — CRITICAL shown, then nothing sent ({_gw_of(r1)}, {_gw_of(r2)})",
          _gw_of(r1) == [(8, _GW_CRIT)] and _gw_of(r2) == [])
    check(f"muted: the close is owed ({_owed(r2)})",
          (_owed(r2) or {}).get("level") == "critical")
    check(f"muted: still off -> nothing posted, still owed ({_gw_of(r3)}, {_owed(r3)})",
          _gw_of(r3) == [] and _owed(r3) == _owed(r2))
    check("muted: ...and the log says nothing is posted until alerts are on",
          "device health alerts are off, so nothing is posted until they are on" in log)
    check(f"muted: alerts on -> the close is posted, and nothing is owed ({_gw_of(r4)})",
          _gw_of(r4) == [(0, _GW_CLEARED)] and _owed(r4) is None)
    check("muted: ...and the log says so",
          "with no card saying so recorded as shown: its close is posted now" in log)


def test_an_alert_not_confirmed_as_shown_says_so_in_its_late_close() -> None:
    """The CRITICAL card gets no answer (v0.130.5: it may have landed), and no
    retry module keeps it. Its recovery is refused. The restarted process's
    close says the alert itself may not have been shown, as v0.130.6's
    recovery of an alert restored unconfirmed does."""
    (r1, r2), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12, retry=False,
                               notify_ok=lambda c, t: None if "CRITICAL" in t else False),
                          _run(lambda k: False, cycles=3, retry=False))
    check(f"unconfirmed: owed, the alert not shown ({_owed(r1)})",
          (_owed(r1) or {}).get("unconfirmed") is True)
    msg = [m for _c, t, m in r2[1] if t == _GW_CLEARED]
    check(f"unconfirmed: the close carries the note ({msg})",
          len(msg) == 1 and msg[0].endswith("No card saying so is recorded as shown."
                                            + dh.UNCONFIRMED_NOTE))


def test_the_late_close_texts_are_true_for_each_way_an_alert_clears() -> None:
    """_notify's "closed" card, posted straight to Home Assistant (no retry
    module): a recovery and a lapse, each dated, in the past tense, with the
    note only for an alert not confirmed as shown."""
    import re
    import types
    posts = []
    ha = types.ModuleType("ha_client")
    ha.notify = lambda msg, title=None, notification_id=None: posts.append(
        (title, msg, notification_id)) or True
    real_ha, real_nr = sys.modules.get("ha_client"), sys.modules.get("notify_retry", "absent")
    sys.modules["ha_client"], sys.modules["notify_retry"] = ha, None
    real_env = dict(os.environ)
    try:
        os.environ.pop("DEVICE_HEALTH_ALERTS", None)
        cleared = time.time() - 3 * 86400
        for device, owed, title, text in (
                ("gateway", {"level": "critical", "cleared": cleared, "event": "recovered",
                             "unconfirmed": False}, _GW_CLEARED,
                 r"The GXW gateway critical alert cleared at " + _DATED_RE
                 + r": the gateway read healthy again\. No card saying so is recorded "
                 r"as shown\."),
                ("cordless", {"level": "degraded", "cleared": cleared, "event": "stale-clear",
                              "unconfirmed": True}, _CL_LAPSED,
                 r"The cordless degraded alert lapsed at " + _DATED_RE
                 + r": its evidence aged out, and nothing new was measured\. No card saying "
                 r"so is recorded as shown\. The latest alert is not recorded as shown, "
                 r"so it may not have been\.")):
            posts.clear()
            shown = dh._notify(device, "closed", [], owed=owed)
            check(f"closed text: {device} {owed['event']} posted once ({posts})",
                  shown is True and len(posts) == 1
                  and posts[0][0] == title and posts[0][2] == f"switchboard_{device}_health")
            check(f"closed text: {device} {owed['event']} reads true ({posts[0][1]!r})",
                  re.fullmatch(text, posts[0][1]) is not None)
        os.environ["DEVICE_HEALTH_ALERTS"] = "false"
        posts.clear()
        check("closed text: alerts off -> nothing posted",
              dh._notify("gateway", "closed", [], owed={"level": "critical", "cleared": cleared,
                                                         "event": "recovered"}) is False
              and posts == [])
    finally:
        os.environ.clear(); os.environ.update(real_env)
        if real_ha is None:
            sys.modules.pop("ha_client", None)
        else:
            sys.modules["ha_client"] = real_ha
        if real_nr == "absent":
            sys.modules.pop("notify_retry", None)
        else:
            sys.modules["notify_retry"] = real_nr


def test_a_recovery_refused_for_hours_is_kept_until_it_lands() -> None:
    """Home Assistant refuses the recovery for hours, with the add-on up.
    Before, notify_retry dropped it after an hour and the CRITICAL card stayed
    for good. It is now kept for up to 7 days after the clear: retried each
    cycle for the hour, then hourly, as ONE card, so the card that lands says
    once that it was sent late and lists no copy of itself as an alert never
    delivered. Never accepted, it is given up on after 7 days, with one line,
    and the latch stops carrying it."""
    for accept_from, cycles in ((200, 260), (None, 5100)):
        nr = _nr_copy("notify_retry_devhealth_window")
        clk = _Clock()
        _fake_clocked(nr, clk)
        state, tl = _state_file(), []
        _r, log = _logged(lambda: _drive_loop(
            _gw_sampled(lambda k: 2 <= k <= 3), cycles, interval=120, clock=clk, timeline=tl,
            retry=nr, env={"CORDLESS_EXT": "19"}, state_path=state,
            notify_ok=lambda c, t: not ("OK" in t and (accept_from is None or c < accept_from)))[0])
        oks = [c for c, t, _m in tl if t == _GW_OK]
        gaps = sorted({b - a for a, b in zip(oks, oks[1:])})
        check(f"window {accept_from}: each cycle for the hour, then hourly ({oks[:3]}…, {gaps})",
              oks[:31] == list(range(10, 41)) and gaps == [1, 30])
        saved = _saved(state)["gateway"]
        if accept_from is not None:
            last = [m for c, t, m in tl if t == _GW_OK][-1]
            check(f"window: lands at the first hourly retry after HA accepts ({oks[-1]})",
                  oks[-1] == 221)
            check(f"window: ONE late note, no copy of itself listed ({last!r})",
                  last.count("Sent late") == 1 and "Not delivered" not in last
                  and last.startswith("GXW gateway recovered — back to normal."))
            check(f"window: once posted, nothing is owed ({saved})", "owed" not in saved)
        else:
            # The recovery is raised at cycle 10; its window ends 5,040
            # cycles (7 days) later. The last hourly retry inside it is the
            # last post: none lands after it.
            check(f"window: no post after 7 days from the clear ({oks[-1]})",
                  10 + 5040 - 30 < oks[-1] <= 10 + 5040 and len(oks) < 220)
            check("window: one give-up line, saying the card may still be there",
                  log.count("close owed since") == 1
                  and "its alert card may still be in Home Assistant's notifications" in log)
            check("window: no 'giving up' line before then",
                  log.count("giving up") == 1)
            check(f"window: the latch stops carrying it ({saved})", "owed" not in saved)


def test_a_new_alert_ends_a_close_owed() -> None:
    """A new alert's card replaces the one in the drawer, by id, so it ends a
    close owed, in-process and after a restart. The latch cannot show it
    (with an alert out it carries no close either way); what shows it is the
    end of the close's 7 days: with the new alert still out, no line gives
    up on a close that is no longer owed and says the old card may still be
    up. After a restart with the gateway still down, the late close is posted
    first (true: the alert did clear then), and the new CRITICAL replaces it
    once it is raised; refused at a restart near the end of its window and
    still pending, it is replaced the same way."""
    nr = _nr_copy("notify_retry_devhealth_new_alert")
    # The recovery is refused at 1,200 s; 5,100 cycles at 120 s read until
    # 98 min past the end of the 7 days after it.
    ((r1,), _s), log = _logged(lambda: _lives(_run(
        lambda k: k in (2, 3) or k >= 6, cycles=5100, retry=nr,
        notify_ok=lambda c, t: "OK" not in t)))
    check(f"new alert: CRITICAL, recovery refused, CRITICAL again ({_gw_of(r1)[:3]}…)",
          [t for _c, t in _gw_of(r1)][:2] == [_GW_CRIT, _GW_OK] and _gw_of(r1)[-1][1] == _GW_CRIT)
    check(f"new alert: still out 7 days on, and no line gives up on the close it ended "
          f"({r1[2]['gateway']['alerted']}, {log.count('close owed since')})",
          r1[2]["gateway"]["alerted"] == "critical" and "close owed since" not in log)
    nr.clear()
    (r1, r2), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12, retry=nr,
                               notify_ok=lambda c, t: "OK" not in t),
                          _run(lambda k: True, cycles=7, retry=nr))
    check(f"new alert after a restart: the late close, then CRITICAL ({_gw_of(r2)})",
          _gw_of(r2) == [(0, _GW_CLEARED), (5, _GW_CRIT)])
    check(f"new alert after a restart: the alert is out ({r2[2]['gateway']})",
          r2[2]["gateway"]["alerted"] == "critical")
    nr.clear()
    # Restarted 28 min before the close's window ends; the CRITICAL comes
    # at 600 s, and the last of 30 cycles reads 30 min past the window's end.
    ((r1, r2), _s), log = _logged(lambda: _lives(
        _run(lambda k: 2 <= k <= 3, cycles=12, retry=nr, notify_ok=lambda c, t: "OK" not in t),
        _run(lambda k: True, cycles=30, retry=nr, notify_ok=lambda c, t: t != _GW_CLEARED),
        gap=7 * 86400 - 1800))
    check(f"new alert over a pending late close: refused each cycle until the CRITICAL "
          f"({_gw_of(r2)})",
          _gw_of(r2) == [(c, _GW_CLEARED) for c in range(6)] + [(5, _GW_CRIT)])
    check(f"new alert over a pending late close: still out past the window, and no line "
          f"gives up on the close ({r2[2]['gateway']['alerted']}, "
          f"{log.count('close owed since')})",
          r2[2]["gateway"]["alerted"] == "critical" and "close owed since" not in log)


def test_a_close_owed_from_before_a_host_reboot_is_not_posted() -> None:
    """A host reboot restarts Home Assistant Core, which empties the drawer:
    the alert card is gone, and its close is not posted. One line says why,
    naming no value, and the first cycle writes over it."""
    nr = _nr_copy("notify_retry_devhealth_reboot")
    ((r1, r2), _s), log = _logged(lambda: _lives(
        _run(lambda k: 2 <= k <= 3, cycles=12, retry=nr, notify_ok=lambda c, t: "OK" not in t),
        _run(lambda k: False, cycles=3, retry=nr, boot=_BOOT_B)))
    check(f"reboot: owed before ({_owed(r1)}), nothing posted after ({_gw_of(r2)})",
          _owed(r1) is not None and _gw_of(r2) == [] and _owed(r2) is None)
    check(f"reboot: one line, naming no boot id ({log!r})",
          log.count("ignoring the saved gateway close") == 1 and "host reboot" in log
          and _BOOT_A not in log and _BOOT_B not in log)


def test_no_saved_close_owed_can_stop_the_loop() -> None:
    """The close owed is read from a file the asterisk user can write. Each
    malformed one is ignored with one line and no value, nothing is posted,
    the loop runs every cycle, and the first cycle writes over it. An alert
    out beside one wins, as v0.130.6 restores it."""
    import io
    good = {"level": "critical", "cleared": _START - 600, "event": "recovered",
            "unconfirmed": False, "boot": _BOOT_A}
    cleared = {"alerted": None, "reasons": [], "at": None, "announced": False, "call_end": None}
    bad = {"cleared infinity": ("cleared", "1e400"), "cleared too large": ("cleared", _HUGE),
           "cleared NaN": ("cleared", "NaN"), "cleared a string": ("cleared", '"1760000000"'),
           "cleared true": ("cleared", "true"), "cleared an hour ahead": ("cleared", str(_START + 3600)),
           "cleared a year ahead": ("cleared", str(_START + 366 * 86400)),
           # Far back: before the bound, its give-up line raised at every start.
           "cleared far back (OverflowError)": ("cleared", "-1e300"),
           "cleared far back (OSError)": ("cleared", "-1e17"),
           "cleared far back, an integer": ("cleared", "-10000000000000000000"),
           "cleared at 0": ("cleared", "0"),
           "cleared over a year ago": ("cleared", str(_START - 366 * 86400)),
           "level fatal": ("level", '"fatal"'), "level a list": ("level", "[1]"),
           "event unknown": ("event", '"lapsed"'), "unconfirmed a string": ("unconfirmed", '"yes"'),
           "boot a number": ("boot", "7")}
    files = {why: json.dumps({"gateway": {**cleared, "owed": {**good, key: "@"}}}).replace(
        '"@"', token) for why, (key, token) in bad.items()}
    for why, owed in (("a list", "[]"), ("a string", '"x"'), ("null", "null")):
        files[f"owed {why}"] = json.dumps({"gateway": {**cleared, "owed": "@"}}).replace('"@"', owed)
    for why, text in files.items():
        err, real_err = io.StringIO(), sys.stderr
        try:
            sys.stderr = err
            (r1,), _s = _lives(_run(lambda k: False, cycles=3), state=_planted(text))
        finally:
            sys.stderr = real_err
        log = err.getvalue()
        states = [st for e, st, _a in r1[0] if e == "sensor.switchboard_gateway_health"]
        check(f"{why}: the loop runs every cycle, nothing posted ({len(states)}, {_gw_of(r1)})",
              len(states) == 3 and _gw_of(r1) == [])
        check(f"{why}: one line, naming no value ({log!r})",
              log.count("\n") == 1 and "ignoring the saved gateway close" in log
              and _HUGE not in log and "1e400" not in log and "1760000000" not in log)
        check(f"{why}: written over ({r1[2]})", r1[2]["gateway"] == cleared)
    err, real_err = io.StringIO(), sys.stderr
    try:
        sys.stderr = err
        (r1,), _s = _lives(_run(lambda k: False, cycles=3), state=_planted(json.dumps(
            {"gateway": {**cleared, "owed": {**good, "cleared": _START - 8 * 86400}}})))
    finally:
        sys.stderr = real_err
    check(f"cleared 8 days ago: given up on, with the line saying the card may still be "
          f"up ({err.getvalue()!r})",
          _gw_of(r1) == [] and err.getvalue().count("\n") == 1
          and f"close owed since {dh._dated(_START - 8 * 86400)} is not recorded" in err.getvalue()
          and "its alert card may still be in Home Assistant's notifications" in err.getvalue()
          and r1[2]["gateway"] == cleared)
    for ts in (-1e300, -1e17, float("nan")):
        check(f"_dated({ts}) does not raise ({dh._dated(ts)!r})", dh._dated(ts) == "an unknown time")
    for name, owed in (("the good record", good), ("unknown keys too", {**good, "later": 1})):
        (r1,), _s = _lives(_run(lambda k: False, cycles=2),
                           state=_planted(json.dumps({"gateway": {**cleared, "owed": owed}})))
        check(f"{name}: restored and posted ({_gw_of(r1)})", _gw_of(r1) == [(0, _GW_CLEARED)])
    (r1,), _s = _lives(_run(lambda k: True, cycles=3), state=_planted(json.dumps(
        {"gateway": {**_gw_latch(), "owed": good}})))
    check(f"an alert out beside a close owed wins: restored, nothing posted ({_gw_of(r1)})",
          _gw_of(r1) == [] and r1[2]["gateway"]["alerted"] == "critical"
          and "owed" not in r1[2]["gateway"])
    check("owed_trusted never raises, and normalises",
          dh.owed_trusted({**good, "cleared": _START - 600}, _START)
          == {"level": "critical", "cleared": float(_START - 600), "event": "recovered",
              "unconfirmed": False, "boot": _BOOT_A}
          and dh.owed_trusted({**good, "cleared": 10 ** 400}, _START) is None
          and dh.owed_trusted({**good, "unconfirmed": None}, _START) is None)


def test_an_alert_raised_ends_the_close_owed_in_memory() -> None:
    """_raise for an alert drops the close owed (its card replaces the one in
    the drawer, by id); a recovery accepted at once owes none; one refused
    while a card may be out owes one, at the level it closes."""
    real = dh._notify
    try:
        for answer, ev, st, want in (
                (True, "critical", {"owed": {"level": "degraded", "cleared": 1.0,
                                              "event": "recovered"}, "card_out": True}, None),
                (True, "recovered", {"card_out": True, "cleared_level": "critical",
                                     "announced": True}, None),
                (False, "recovered", {"card_out": True, "cleared_level": "critical",
                                      "announced": True}, "critical"),
                (False, "recovered", {"card_out": False, "cleared_level": "critical"}, None)):
            dh._notify = lambda device, event, reasons, _a=answer, **_kw: _a
            dh._raise("gateway", ev, [], st, {})
            check(f"_raise {ev} answered {answer}: owed {want} ({st.get('owed')})",
                  (st.get("owed") or {}).get("level") == want)
    finally:
        dh._notify = real


def test_a_late_close_refused_at_the_restart_is_tracked_until_it_lands() -> None:
    """The close posted after a restart is refused, kept by notify_retry, and
    posted by its retry: the latch then says nothing is owed, so the next
    restart posts no second close. While it is still pending, the device goes
    down and its CRITICAL is refused too: the old card may still be in the
    drawer, so the CRITICAL is saved as unconfirmed, and the next restart
    closes it."""
    nr = _nr_copy("notify_retry_devhealth_late_close")
    first = _run(lambda k: 2 <= k <= 3, cycles=12, retry=nr, notify_ok=lambda c, t: "OK" not in t)
    (_r1, r2, r3), _s = _lives(
        first, _run(lambda k: False, cycles=4, retry=nr,
                    notify_ok=lambda c, t: not (c == 0 and t == _GW_CLEARED)),
        _run(lambda k: False, cycles=3, retry=nr))
    check(f"late close: refused, then posted by its retry ({_gw_of(r2)})",
          _gw_of(r2) == [(0, _GW_CLEARED), (1, _GW_CLEARED)])
    check(f"late close: once posted, nothing owed, and no second close ({r2[2]}, {_gw_of(r3)})",
          _owed(r2) is None and _gw_of(r3) == [])
    (_r1, r2, r3), _s = _lives(
        first, _run(lambda k: True, cycles=7, retry=nr, notify_ok=False),
        _run(lambda k: False, cycles=6, retry=nr))
    check(f"late close: CRITICAL refused while the close is pending -> unconfirmed ({r2[2]})",
          r2[2]["gateway"].get("alerted") == "critical"
          and r2[2]["gateway"].get("unconfirmed") is True)
    check(f"late close: the next restart closes it ({_gw_of(r3)})",
          [t for _c, t in _gw_of(r3)] == [_GW_OK])


def _clocked_lives(nr, *runs, gap=60.0):
    """_lives, with notify_retry `nr` kept by every run on that run's own
    clock (_fake_clocked), emptied before it, so a window that ends days
    after a restart ends as that run's cycles pass. Returns _lives' runs and
    the clock of each."""
    state, out, clocks, clk = _state_file(), [], [], None
    for r in runs:
        r = {"interval": 120, **r}
        clk = _Clock() if clk is None else _Clock(wall=clk.time() + gap, mono=clk.mono + gap)
        nr.clear()                              # the queue dies with the process
        tl: list = []
        sets, _n = _drive_loop(r.pop("rollup"), r.pop("cycles"), clock=clk, timeline=tl,
                               mod=_process(), state_path=state,
                               retry=_fake_clocked(nr, clk), **r)
        out.append((sets, tl, _saved(state) if os.path.exists(state) else None))
        clocks.append(clk)
    return out, clocks


def test_a_recovery_sent_and_not_answered_is_closed_after_a_restart() -> None:
    """v0.130.7. The CRITICAL card is shown; its recovery is sent and not
    answered (v0.130.5: it may have landed, or not), with no retry module to
    keep it, and with one whose every retry goes unanswered too; the add-on
    restarts. Unanswered is not accepted: the CRITICAL card may still be in
    the drawer, so the cleared latch carries the close owed, and the
    restarted process posts it."""
    for retry in (False, _nr_copy("notify_retry_devhealth_unanswered")):
        name = "no retry" if retry is False else "notify_retry"
        (r1, r2), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12, retry=retry,
                                   notify_ok=lambda c, t: None if "OK" in t else True),
                              _run(lambda k: False, cycles=3, retry=retry))
        oks = [c for c, t in _gw_of(r1) if t == _GW_OK]
        check(f"unanswered, {name}: precondition — CRITICAL shown, its recovery sent at "
              f"1,200 s ({_gw_of(r1)})", _gw_of(r1)[0] == (8, _GW_CRIT) and oks[:1] == [10])
        owed = _owed(r1) or {}
        check(f"unanswered, {name}: the cleared latch carries the close owed ({_owed(r1)})",
              (r1[2] or {}).get("gateway", {}).get("alerted", "?") is None
              and owed.get("level") == "critical" and owed.get("event") == "recovered")
        check(f"unanswered, {name}: the restarted process posts it, and nothing is owed "
              f"({_gw_of(r2)}, {_owed(r2)})",
              _gw_of(r2) == [(0, _GW_CLEARED)] and _owed(r2) is None)


def test_a_late_close_not_answered_is_posted_again_at_the_next_restart() -> None:
    """The close posted after a restart is sent and not answered, on its first
    post and on every retry (none with no retry module): it may not have
    landed, so it is still owed, the latch still carries it, and the next
    restart posts it again."""
    for retry in (False, _nr_copy("notify_retry_devhealth_late_unanswered")):
        name = "no retry" if retry is False else "notify_retry"
        (r1, r2, r3), _s = _lives(
            _run(lambda k: 2 <= k <= 3, cycles=12, retry=retry,
                 notify_ok=lambda c, t: "OK" not in t),
            _run(lambda k: False, cycles=4, retry=retry,
                 notify_ok=lambda c, t: None if t == _GW_CLEARED else True),
            _run(lambda k: False, cycles=3, retry=retry))
        posts = [c for c, t in _gw_of(r2) if t == _GW_CLEARED]
        check(f"late unanswered, {name}: precondition — owed, the close sent at the restart "
              f"({_owed(r1)}, {_gw_of(r2)})",
              _owed(r1) is not None and posts[:1] == [0] and len(posts) == len(_gw_of(r2))
              and len(posts) == (1 if retry is False else 4))
        check(f"late unanswered, {name}: the latch still carries it ({_owed(r2)})",
              _owed(r2) is not None and _owed(r2) == _owed(r1))
        check(f"late unanswered, {name}: the next restart posts it again "
              f"({_gw_of(r3)}, {_owed(r3)})",
              _gw_of(r3) == [(0, _GW_CLEARED)] and _owed(r3) is None)


def test_a_poor_call_alert_that_lapsed_before_a_restart_is_closed_as_lapsed() -> None:
    """The poor call ends at 150 s and raises 'degraded' at 360 s, shown. At
    1,080 s the call is out of the 15-minute window and the alert lapses;
    Home Assistant refuses the 'alert lapsed' card, and notify_retry keeps it,
    until the add-on restarts. The close owed is saved as a lapse, so the
    restarted process says the alert lapsed, dated, because its evidence aged
    out, and makes no claim that the cordless read healthy; its log says it
    lapsed too."""
    nr = _nr_copy("notify_retry_devhealth_lapse_owed")
    state, clk1 = _state_file(), _Clock()
    stop = clk1.start_wall + 150
    clock = {"now": clk1}

    def probe(*a, **k):
        now = clock["now"].time()
        if now < stop:
            return dict(_HEALTHY_SNAP)
        return {**_HEALTHY_SNAP, "last_mos": 2.2, "last_mos_age_s": int(now - stop),
                "last_mos_end_ts": stop, "last_mos_ledger_tx": "impaired"}
    env = {"CORDLESS_EXT": "19", "CORDLESS_IP": "192.0.2.1"}
    tl1, tl2 = [], []

    def lives():
        _drive_loop(_reg_rollup(False), 12, interval=120, clock=clk1, env=env, timeline=tl1,
                    probe=probe, mod=_process(), state_path=state, retry=nr,
                    notify_ok=lambda c, t: t != _CL_LAPSED)
        saved = _saved(state)["cordless"]
        nr.clear()                              # the queue dies with the process
        clock["now"] = _Clock(wall=clk1.time() + 60, mono=clk1.mono + 60)
        _drive_loop(_reg_rollup(False), 3, interval=120, clock=clock["now"], env=env,
                    timeline=tl2, probe=probe, mod=_process(), state_path=state, retry=nr)
        return saved
    saved, log = _logged(lives)
    first = [(c, t) for c, t, _m in tl1 if "cordless" in t]
    check(f"lapse owed: precondition — 'degraded' shown, then 'alert lapsed' refused on every "
          f"post ({first})", first == [(3, _CL_DEG)] + [(c, _CL_LAPSED) for c in (9, 10, 11)])
    owed = saved.get("owed") or {}
    check(f"lapse owed: the latch carries the close, as a lapse ({saved})",
          saved.get("alerted", "?") is None and owed.get("level") == "degraded"
          and owed.get("event") == "stale-clear")
    second = [(c, t, m) for c, t, m in tl2 if "cordless" in t]
    check(f"lapse owed: the restarted process posts 'alert lapsed' ({[s[:2] for s in second]})",
          [s[:2] for s in second] == [(0, _CL_LAPSED)])
    msg = second[0][2] if second else ""
    dated = dh._dated(owed.get("cleared", 0))
    check(f"lapse owed: it lapsed, dated, its evidence aged out ({msg!r})",
          f"The cordless degraded alert lapsed at {dated}: its evidence aged out" in msg
          and "healthy" not in msg)
    check("lapse owed: the log says it lapsed, dated",
          f"[devhealth] the cordless degraded alert lapsed at {dated} with no card saying so "
          "recorded as shown: its close is posted now" in log)


def test_a_late_close_is_kept_for_what_is_left_of_its_window() -> None:
    """The close posted after a restart is kept by notify_retry for what is
    left of the 7 days after its alert cleared: not for notify_retry's hour,
    and not for 7 days from the restart. Restarted minutes after the clear
    and refused for hours, it is retried each cycle for the hour, then
    hourly, and is still owed. Restarted 6 days after the clear and never
    accepted, it is retried until the last hour of the window and not after
    it; one line gives it up, saying the alert card may still be in Home
    Assistant's notifications, and the latch stops carrying it."""
    refuse = lambda c, t: t != _GW_CLEARED  # noqa: E731
    for gap, cycles in ((60.0, 100), (6 * 86400.0, 800)):
        nr = _nr_copy("notify_retry_devhealth_late_window")
        ((r1, r2), (_c1, c2)), log = _logged(lambda: _clocked_lives(
            nr, _run(lambda k: 2 <= k <= 3, cycles=12, notify_ok=lambda c, t: "OK" not in t),
            _run(lambda k: False, cycles=cycles, notify_ok=refuse), gap=gap))
        days = f"{gap / 86400:.0f} d"
        cleared = (_owed(r1) or {}).get("cleared", 0)
        end = cleared + dh.ALERT_STATE_MAX_AGE_S
        posts = [c for c, t in _gw_of(r2) if t == _GW_CLEARED]
        gaps = sorted({b - a for a, b in zip(posts, posts[1:])})
        check(f"late window {days}: precondition — owed, refused from the restart "
              f"({_owed(r1)}, {posts[:2]}…{posts[-2:]})",
              _owed(r1) is not None and posts[:1] == [0] and len(posts) == len(_gw_of(r2)))
        check(f"late window {days}: each cycle for the hour, then hourly ({gaps})",
              posts[:31] == list(range(31)) and gaps == [1, 30])
        if gap < 86400:
            check(f"late window {days}: still retried 3 h after the restart ({posts[-1]})",
                  posts[-1] >= 90)
            check(f"late window {days}: still owed ({_owed(r2)})",
                  _owed(r2) is not None and _owed(r2) == _owed(r1))
            check(f"late window {days}: no line gives it up ({log.count('close owed since')})",
                  "close owed since" not in log)
        else:
            last = c2.start_wall + 120 * posts[-1]
            check(f"late window {days}: precondition — read until 2 h past the window's end "
                  f"({(c2.start_wall + 120 * (cycles - 1) - end) / 3600:.1f} h)",
                  c2.start_wall + 120 * (cycles - 1) > end + 7200)
            check(f"late window {days}: the last post in the window's last hour, none after it "
                  f"({(last - end) / 60:+.0f} min)", end - 3600 < last <= end)
            check(f"late window {days}: one line gives it up, saying the card may still be up "
                  f"({log.count('[devhealth] the gateway close owed since')})",
                  log.count("[devhealth] the gateway close owed since") == 1
                  and "its alert card may still be in Home Assistant's notifications" in log)
            check(f"late window {days}: the latch stops carrying it ({_owed(r2)})",
                  _owed(r2) is None)


def test_a_late_close_is_dated_when_its_alert_cleared() -> None:
    """The close posted a day and more after its alert cleared gives the
    clear's date and time, from the latch, not the restart's; and local
    time, as the reader's clock shows it (run under a zone off UTC, a UTC
    time is told apart). The add-on log carries no dates."""
    import datetime as _dt
    (r1, r2), _s = _lives(_run(lambda k: 2 <= k <= 3, cycles=12, retry=False,
                               notify_ok=lambda c, t: "OK" not in t),
                          _run(lambda k: False, cycles=2, retry=False), gap=86400 + 7200)
    cleared = (_owed(r1) or {}).get("cleared", 0)
    d = _dt.datetime.fromtimestamp(cleared)               # local time
    day = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[d.weekday()]
    month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
             "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[d.month - 1]
    local = f"{d.hour:02d}:{d.minute:02d} on {day} {d.day} {month}"
    check(f"dated: precondition — owed, cleared at 1,200 s ({_owed(r1)})",
          _owed(r1) is not None and cleared == _START + 1200)
    check(f"dated: _dated gives local time ({dh._dated(cleared)!r}, local {local!r})",
          dh._dated(cleared) == local)
    msg = [m for _c, t, m in r2[1] if t == _GW_CLEARED]
    check(f"dated: the late close gives the clear's time ({msg})",
          len(msg) == 1 and f"cleared at {dh._dated(cleared)}: " in msg[0])


def test_an_accepted_late_close_empties_the_drawer() -> None:
    """The close posted after a restart is accepted: it replaced the alert
    card, by id, so no card of the gateway is out. The gateway then goes down
    and its CRITICAL is refused on every post: nothing is in the drawer, so
    it is saved as not shown, not as unconfirmed, and the next restart, with
    the gateway back, has nothing to close and posts nothing."""
    nr = _nr_copy("notify_retry_devhealth_late_accepted")
    (r1, r2, r3), _s = _lives(
        _run(lambda k: 2 <= k <= 3, cycles=12, retry=nr, notify_ok=lambda c, t: "OK" not in t),
        _run(lambda k: True, cycles=7, retry=nr, notify_ok=lambda c, t: t != _GW_CRIT),
        _run(lambda k: False, cycles=6, retry=nr))
    check(f"accepted close: precondition — owed, the close accepted, the CRITICAL refused "
          f"({_owed(r1)}, {_gw_of(r2)})",
          _owed(r1) is not None and _gw_of(r2) == [(0, _GW_CLEARED), (5, _GW_CRIT), (6, _GW_CRIT)])
    gw = (r2[2] or {}).get("gateway") or {}
    check(f"accepted close: the CRITICAL is saved not shown, not unconfirmed ({gw})",
          gw.get("alerted") == "critical" and gw.get("announced") is False
          and "unconfirmed" not in gw)
    check(f"accepted close: the next restart posts nothing ({_gw_of(r3)})", _gw_of(r3) == [])


def test_a_new_alert_names_a_pending_late_close_by_its_clear_time() -> None:
    """Restarted two days after its alert cleared, the close is refused and
    still pending when the gateway goes down. The CRITICAL replaces it, by
    id, and its note names it as not delivered at the time the alert
    cleared, dated, since that is an earlier day. Named by the time it was
    written, the restart, the note gave a false time for the clear."""
    nr = _nr_copy("notify_retry_devhealth_late_named")
    (r1, r2), (_c1, c2) = _clocked_lives(
        nr, _run(lambda k: 2 <= k <= 3, cycles=12, notify_ok=lambda c, t: "OK" not in t),
        _run(lambda k: True, cycles=7, notify_ok=lambda c, t: t != _GW_CLEARED), gap=2 * 86400)
    cleared = (_owed(r1) or {}).get("cleared", 0)
    check(f"named: precondition — owed, the close refused each cycle until the CRITICAL "
          f"({_gw_of(r2)})",
          _owed(r1) is not None
          and _gw_of(r2) == [(c, _GW_CLEARED) for c in range(6)] + [(5, _GW_CRIT)])
    crit = [(c, m) for c, t, m in r2[1] if t == _GW_CRIT]
    when = nr._when(cleared, c2.start_wall + 120 * crit[0][0]) if crit else ""
    check(f"named: the clear is on an earlier day than the CRITICAL ({when!r})",
          " on " in when)
    check(f"named: the CRITICAL's note names the close at the clear time ({crit})",
          len(crit) == 1
          and f"Not delivered at the time: gxw gateway alert cleared at {when}." in crit[0][1])


def test_a_close_owed_while_alerts_are_off_is_given_up_after_its_window() -> None:
    """With device health alerts off, the gateway recovers while its CRITICAL
    card is out: nothing is sent, and the close is owed. Nothing retries it,
    so once the 7 days after the clear have passed it is given up on, with
    one line saying the alert card may still be in Home Assistant's
    notifications; the latch stops carrying it, and a restart with alerts on
    posts nothing."""
    off = {"DEVICE_HEALTH_ALERTS": "false"}
    # The recovery comes at 360 s, past the grace; 5,100 cycles at 120 s read
    # until 112 min past the end of the 7 days after it.
    ((r1, r2, r3), _s), log = _logged(lambda: _lives(
        _run(lambda k: k >= 2, cycles=10, retry=False),
        _run(lambda k: False, cycles=5100, retry=False, env=off),
        _run(lambda k: False, cycles=3, retry=False)))
    check(f"muted window: precondition — CRITICAL shown, then nothing sent ({_gw_of(r1)}, "
          f"{r2[1][:2]})", _gw_of(r1) == [(8, _GW_CRIT)] and r2[1] == [])
    check(f"muted window: one line gives it up, saying the card may still be up "
          f"({log.count('[devhealth] the gateway close owed since')})",
          log.count("[devhealth] the gateway close owed since") == 1
          and "its alert card may still be in Home Assistant's notifications" in log)
    check(f"muted window: the latch stops carrying it ({_owed(r2)})", _owed(r2) is None)
    check(f"muted window: a restart with alerts on posts nothing ({_gw_of(r3)})", _gw_of(r3) == [])


def test_a_close_pushed_out_of_a_full_queue_is_given_up_at_once() -> None:
    """notify_retry drops a kept card before its window ends only when its
    queue is full. A recovery whose close is owed, dropped that way, is
    given up on then, with the line saying the alert card may still be up,
    not held silently until its 7 days end; card_out stays, since that card
    may still be in the drawer. Posted by its retry, the close ends what is
    owed and the drawer holds no alert card; still pending, nothing changes."""
    real = dh._card_status, dh._card_unanswered
    owed = {"level": "critical", "cleared": time.time() - 3600, "event": "recovered",
            "unconfirmed": False}
    try:
        dh._card_unanswered = lambda device: False
        for fate, want_owed, want_out, want_line in (("dropped", False, True, True),
                                                     ("", False, False, False),
                                                     ("pending", True, True, False)):
            dh._card_status = lambda device, _f=fate: _f
            st, kept = {"owed": dict(owed), "card_out": True}, {"gateway": "recovered"}
            log = _logged(lambda: dh._note_posted("gateway", st, kept))[1]
            check(f"full queue, fate {fate!r}: owed {want_owed}, card out {want_out}, "
                  f"give-up line {want_line} ({st}, {log!r})",
                  ("owed" in st) == want_owed and st.get("card_out") == want_out
                  and ("close owed since" in log
                       and "may still be in Home Assistant's notifications" in log) == want_line)
    finally:
        dh._card_status, dh._card_unanswered = real


def test_a_late_close_at_the_end_of_its_window_is_kept_a_second() -> None:
    """The start-up line says a restored close is posted now, so it is, even
    when its window ended in the moments since the load. It is kept for at
    least a second, so a refusal is dropped at the next flush. Kept for 0, it
    got notify_retry's hour instead, and was retried past the 7 days."""
    real = dh._notify, dh._card_status
    got: list = []
    try:
        dh._notify = lambda device, event, reasons, **kw: got.append((event, kw)) or False
        dh._card_status = lambda device: "pending"
        for past in (-60.0, 0.0, 150.0):
            st = {"owed": {"level": "critical", "event": "recovered", "unconfirmed": False,
                           "cleared": time.time() - dh.ALERT_STATE_MAX_AGE_S - past},
                  "card_out": True}
            kept: dict = {}
            dh._post_owed_close("gateway", st, kept)
            event, kw = got[-1]
            want = (lambda k: 1.0 <= k <= 1.5) if past >= 0 else (lambda k: 55 <= k <= 61)
            check(f"{past:+.0f} s past the window: posted, kept {kw.get('keep_for')} s, "
                  f"still owed while kept ({kept}, {st})",
                  event == "closed" and want(kw.get("keep_for", 0))
                  and kept["gateway"] == "closed" and "owed" in st)
    finally:
        dh._notify, dh._card_status = real


# --------------------------------------------------------------------------- #
# v0.130.9: a stop between a post and the save that records it. The latches
# were saved at the end of a cycle, after its cards and its probes.
# --------------------------------------------------------------------------- #
def _stop_at(n, ok=True):
    """A `notify_ok`: the process stops at post `n` (from 1), which has landed
    (the harness records each post before it is answered). The posts before it
    are answered `ok`."""
    seen = {"n": 0}

    def answer(_cycle, _title):
        seen["n"] += 1
        if seen["n"] == n:
            raise _Killed
        return ok
    return answer


def test_an_alert_whose_card_landed_as_the_add_on_stopped_is_closed_after_the_restart() -> None:
    """The gateway's CRITICAL card lands and the add-on stops before the cycle
    ends. Nothing had been saved, so the restarted process knew of no alert,
    and with the gateway back the card stayed for good. The latch is now saved
    first, not confirmed as shown: back, it is closed with the note; still
    down, it is raised again. The cordless is the same."""
    both = lambda k: k >= 2  # noqa: E731
    for device, cards, crit, ok, kw in (
            ("gateway", _gw_of, _GW_CRIT, _GW_OK, {}),
            ("cordless", _cl_of, _CL_CRIT, _CL_OK, {"cordless_in": both})):
        ports = (lambda k: False) if device == "cordless" else both
        first = lambda: _run(ports, cycles=12, notify_ok=_stop_at(1), **kw)  # noqa: E731
        (r1, r2), _s = _lives(first(), _run(lambda k: False, cycles=8))
        check(f"{device} stopped: precondition — the CRITICAL card landed ({r1[1]})",
              [t for _c, t in cards(r1)] == [crit] and len(r1[1]) == 1)
        rec = (r1[2] or {}).get(device) or {}
        check(f"{device} stopped: saved before the post, not confirmed as shown ({rec})",
              rec.get("alerted") == "critical" and rec.get("announced") is False
              and rec.get("unconfirmed") is True and rec.get("reasons"))
        check(f"{device} stopped: closed after the restart ({cards(r2)})",
              [t for _c, t in cards(r2)] == [ok])
        msg = [m for _c, t, m in r2[1] if t == ok]
        check(f"{device} stopped: with the note ({msg})", msg[0].endswith(dh.UNCONFIRMED_NOTE))
        still = {"cordless_in": lambda k: True} if device == "cordless" else {}
        (_r1, r2), _s = _lives(first(), _run(lambda k: device == "gateway", cycles=8, **still))
        check(f"{device} stopped: still down, raised again ({cards(r2)}, {r2[2]})",
              [t for _c, t in cards(r2)] == [crit]
              and r2[2][device].get("announced") is True)


def test_a_recovery_whose_card_landed_as_the_add_on_stopped_does_not_silence_the_next() -> None:
    """The recovery card lands and the add-on stops. The latch still said
    CRITICAL and shown, so a gateway down again after the restart was held as
    one already announced, behind a card saying it was OK. The latch is now
    cleared first, its close owed."""
    first = lambda: _run(lambda k: 2 <= k <= 3, cycles=12, notify_ok=_stop_at(2))  # noqa: E731
    (r1, r2), _s = _lives(first(), _run(lambda k: True, cycles=8))
    check(f"recovery stopped: precondition ({_gw_of(r1)})",
          [t for _c, t in _gw_of(r1)] == [_GW_CRIT, _GW_OK])
    check(f"recovery stopped: cleared before the post, its close owed ({r1[2]})",
          r1[2]["gateway"].get("alerted") is None and (_owed(r1) or {}).get("level") == "critical"
          and _owed(r1).get("unconfirmed") is False)
    check(f"recovery stopped: the next CRITICAL is raised ({_gw_of(r2)})",
          [t for _c, t in _gw_of(r2)] == [_GW_CLEARED, _GW_CRIT])
    (_r1, r2), _s = _lives(first(), _run(lambda k: False, cycles=8))
    check(f"recovery stopped: still healthy, the dated close alone ({_gw_of(r2)}, {_owed(r2)})",
          _gw_of(r2) == [(0, _GW_CLEARED)] and _owed(r2) is None)


def test_a_refused_alert_whose_retry_landed_as_the_add_on_stopped_is_closed() -> None:
    """notify_retry posts a refused alert card again at the top of the next
    cycle. The latch says before that post that the card may be out, and says
    again that it is not once it is refused again."""
    nr = _nr_copy("notify_retry_devhealth_stopped")
    (r1, r2), _s = _lives(_run(lambda k: k >= 2, cycles=12, retry=nr,
                               notify_ok=_stop_at(2, ok=False)),
                          _run(lambda k: False, cycles=8, retry=nr))
    check(f"retry stopped: precondition — refused at 8, its retry landed at 9 ({_gw_of(r1)})",
          _gw_of(r1) == [(8, _GW_CRIT), (9, _GW_CRIT)])
    check(f"retry stopped: the latch says the card may be out ({r1[2]['gateway']})",
          r1[2]["gateway"].get("alerted") == "critical"
          and r1[2]["gateway"].get("unconfirmed") is True)
    check(f"retry stopped: closed after the restart ({_gw_of(r2)})",
          [t for _c, t in _gw_of(r2)] == [_GW_OK])
    (r1,), _s = _lives(_run(lambda k: k >= 2, cycles=12, retry=nr, notify_ok=False))
    check(f"refused again: the latch does not go on saying so ({r1[2]['gateway']})",
          len(_gw_of(r1)) > 2 and "unconfirmed" not in r1[2]["gateway"])


def test_a_stop_around_a_late_close_or_a_recoverys_retry_leaves_no_card_up() -> None:
    """The gateway's recovery is refused. Stopped at its retry, or as the late
    close is posted after the restart, it is still owed and the next process
    posts it. Stopped once the late close has been accepted, as the same cycle
    reads its first rollup, it is not posted again."""
    nr = _nr_copy("notify_retry_devhealth_owed_stops")
    seen = {"n": 0}

    def alert_only(_cycle, title):
        return title == _GW_CRIT

    def stop_at_the_retry(_cycle, title):
        seen["n"] += title == _GW_OK
        if seen["n"] == 2:
            raise _Killed
        return title == _GW_CRIT
    healthy = lambda **kw: _run(lambda k: False, cycles=2, **kw)  # noqa: E731
    down_then_ok = lambda ok: _run(lambda k: 2 <= k <= 3, cycles=12, retry=nr,  # noqa: E731
                                   notify_ok=ok)
    (r1, r2), _s = _lives(down_then_ok(stop_at_the_retry), healthy(retry=nr))
    check(f"retry of the recovery: precondition ({_gw_of(r1)})",
          [t for _c, t in _gw_of(r1)] == [_GW_CRIT, _GW_OK, _GW_OK])
    check(f"retry of the recovery stopped: still owed, and closed ({_owed(r1)}, {_gw_of(r2)})",
          (_owed(r1) or {}).get("level") == "critical" and _gw_of(r2) == [(0, _GW_CLEARED)])

    def stopped(cycle, clk):                    # the first cycle's rollup read
        raise _Killed
    (_r1, r2, r3, r4), _s = _lives(
        down_then_ok(alert_only), healthy(retry=nr, notify_ok=_stop_at(1)),
        {**healthy(retry=nr), "rollup": stopped}, healthy(retry=nr))
    check(f"late close stopped: still owed ({_gw_of(r2)}, {_owed(r2)})",
          _gw_of(r2) == [(0, _GW_CLEARED)] and _owed(r2) is not None)
    check(f"late close accepted, then stopped: saved, not posted again "
          f"({_gw_of(r3)}, {_owed(r3)}, {_gw_of(r4)})",
          _gw_of(r3) == [(0, _GW_CLEARED)] and _owed(r3) is None and _gw_of(r4) == [])


def _raise_saves(ev, st, shown, alerts=True):
    """dh._raise of the gateway's `ev` on alert state `st`: what the latch
    would say at each save, and "post" where the card is posted (its answer is
    `shown`; with alerts off, _notify posts nothing and says False)."""
    real, seen = (dh._notify, dh._card_status, dh._alerts_on), []
    try:
        dh._notify = lambda *a, **k: (seen.append("post"), shown)[1]
        dh._card_status, dh._alerts_on = (lambda _d: ""), (lambda: alerts)
        dh._raise("gateway", ev, [], st, {}, lambda: seen.append(dh.latch_record(st, "b")))
    finally:
        dh._notify, dh._card_status, dh._alerts_on = real
    return [x if x == "post" else (x["alerted"], x["announced"], x.get("unconfirmed"),
                                   "owed" in x) for x in seen]


def test_each_post_is_saved_before_it_and_what_became_of_it_right_after() -> None:
    """Whatever the card's answer, and whatever the alert before it left behind
    (`announced` stays true after a recovery), the save before a post never
    says shown, and the save after it says what became of it."""
    fresh = lambda **kw: {"alerted": "critical", "reasons": ["r"], **kw}  # noqa: E731
    before = ("critical", False, True, False)
    for name, st, shown, after in (
            ("accepted", fresh(), True, ("critical", True, None, False)),
            ("not answered", fresh(), None, ("critical", False, True, False)),
            ("refused", fresh(), False, ("critical", False, None, False)),
            ("refused, an earlier one shown", fresh(announced=True, card_out=False), False,
             ("critical", False, None, False)),
            ("refused over a card that is up", fresh(announced=True, card_out=True), False,
             ("critical", False, True, False))):
        got = _raise_saves("critical", st, shown)
        check(f"alert {name}: {got}", got == [before, "post", after])
    cleared = lambda: {"alerted": None, "announced": True, "card_out": True,  # noqa: E731
                       "cleared_level": "critical"}
    for name, shown, owed in (("accepted", True, False), ("not answered", None, True),
                              ("refused", False, True)):
        got = _raise_saves("recovered", cleared(), shown)
        check(f"recovery {name}: {got}", got == [(None, False, None, True), "post",
                                                 (None, False, None, owed)])
    # Alerts off: nothing is posted, so nothing is saved as perhaps posted.
    got = _raise_saves("critical", fresh(), False, alerts=False)
    check(f"alerts off: {got}", got == ["post", ("critical", False, None, False)])


def test_only_a_card_about_to_be_retried_is_saved_as_perhaps_posted() -> None:
    """Both devices' alerts were refused, and only the gateway's card is still
    kept: at the retry, the latch says that one alone may be out."""
    real, seen = (dh._flush_notifications, dh._note_posted), []
    try:
        cst, gst = ({"alerted": "critical", "reasons": ["r"], "announced": False}
                    for _ in range(2))
        save = lambda: seen.append([dh.latch_record(s, "b").get("unconfirmed")  # noqa: E731
                                    for s in (cst, gst)])
        dh._flush_notifications = lambda: seen.append("flush")
        dh._note_posted = lambda device, st, kept: None
        dh._retry_kept({"cordless": cst, "gateway": gst},
                       {"cordless": False, "gateway": "critical"}, save)
    finally:
        dh._flush_notifications, dh._note_posted = real
    check(f"retry: {seen}", seen == [[None, True], "flush", [None, None]])


def test_the_start_line_of_a_restored_unconfirmed_alert_is_true_with_alerts_off() -> None:
    """It said "raised again if it is still out, closed if not", and with
    device_health_alerts off neither is posted."""
    import contextlib
    import io
    for env, cards in (({}, [_GW_OK]), ({"DEVICE_HEALTH_ALERTS": "false"}, [])):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            (_r1, r2), _s = _lives(_run(lambda k: k >= 2, cycles=12, notify_ok=_stop_at(1)),
                                   _run(lambda k: False, cycles=8, env=env))
        check(f"start line, {env or 'alerts on'}: {_gw_of(r2)}",
              [t for _c, t in _gw_of(r2)] == cards)
        check(f"start line, {env or 'alerts on'}: conditional on them ({out.getvalue()[-900:]!r})",
              "restored the gateway critical alert raised before the restart, not recorded as "
              "shown: with device health alerts on, it is raised again if a check finds it "
              "still out and closed if one finds it over" in out.getvalue())


def test_the_latch_is_saved_with_what_became_of_a_card_before_the_next_probe() -> None:
    """An accepted card is saved as shown as soon as Home Assistant has taken
    it, not at the end of the cycle: an add-on stopped later in the same cycle
    restarts knowing it was shown, and does not raise it again. Here the
    cordless and the gateway go CRITICAL in one cycle, and the add-on stops at
    the second card."""
    both = lambda k: k >= 2  # noqa: E731
    (r1, r2), _s = _lives(_run(both, cycles=12, cordless_in=both, notify_ok=_stop_at(2)),
                          _run(lambda k: True, cycles=8, cordless_in=lambda k: True))
    titles = [t for _c, t, _m in r1[1]]
    check(f"two cards: precondition — both in one cycle ({r1[1]})",
          sorted(titles) == sorted([_CL_CRIT, _GW_CRIT]) and len({c for c, _t, _m in r1[1]}) == 1)
    shown = "cordless" if titles[0] == _CL_CRIT else "gateway"
    other = "gateway" if shown == "cordless" else "cordless"
    check(f"two cards: the first is saved as shown, the second as not confirmed ({r1[2]})",
          r1[2][shown].get("announced") is True and r1[2][other].get("announced") is False
          and r1[2][other].get("unconfirmed") is True)
    check(f"two cards: only the second is raised again ({[t for _c, t, _m in r2[1]]})",
          [t for _c, t, _m in r2[1]] == [titles[1]])


# ── v0.131.2: another port down while an alert is out ──────────────────────────

def _exts(message):
    """The ports a 'degraded' card names."""
    import re
    found = re.search(r"\(exts ([\d, ]+)\)", message)
    return found.group(1).split(", ") if found else None


def test_a_second_dead_phone_is_announced_while_the_first_ones_alert_is_out() -> None:
    """★ One port down and two are both 'degraded', so with the first phone's
    alert out nothing said a second had died, up to the eighth. Sample k is
    first read at 300k s, rounded up to a 120 s cycle."""
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else ["11"] if k < 5 else ["11", "14"] if k < 8 else [], cycles=22)
    check(f"second phone: an alert for each, then one recovery ({_when(notes)})",
          _when(notes) == [(8, _GW_DEG), (15, _GW_DEG), (20, _GW_OK)])
    check(f"second phone: the second card names both ({notes[1][2]!r})",
          _exts(notes[0][2]) == ["11"] and _exts(notes[1][2]) == ["11", "14"]
          and "2 of 8 gateway ports down" in notes[1][2])
    check("second phone: the recovery is a recovery",
          notes[2][2] == "GXW gateway recovered — back to normal.")
    # And a third, and two at once.
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else ["11"] if k < 5 else ["11", "14"] if k < 8
        else ["11", "14", "16", "17"], cycles=30)
    check(f"third and fourth: named too, once ({[m for _c, _t, m in notes]})",
          [_exts(m) for _c, _t, m in notes] == [["11"], ["11", "14"], ["11", "14", "16", "17"]])


def test_a_second_port_down_on_one_sample_raises_nothing() -> None:
    """The gate that spares a rebooting gateway an alert holds for each port:
    two samples in a row, counted by sample and not by read."""
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else ["11", "14"] if k in (5, 7) else ["11"], cycles=26)
    check(f"one sample: nothing beyond the first alert ({_when(notes)})",
          _when(notes) == [(8, _GW_DEG)])
    # A read with no usable rollup, or a sample with a port Asterisk has not
    # checked, between the two breaks the row.
    grow = lambda k: [] if k < 2 else ["11"] if k < 5 else ["11", "14"]  # noqa: E731
    _s, _r, notes = _gw_at_cadence(grow, cycles=15, stale=lambda c: c == 14)
    check("blind between: precondition — one sample of the second port, then a blind read",
          _when(notes) == [(8, _GW_DEG)])
    _s, _r, notes = _gw_at_cadence(grow, cycles=22, stale=lambda c: c == 14)
    check(f"blind between: counted afresh, so on the sample after the next ({_when(notes)})",
          _when(notes) == [(8, _GW_DEG), (18, _GW_DEG)])
    _s, _r, notes = _gw_at_cadence(grow, cycles=24, pending=lambda k: ["18"] if k == 6 else [])
    check(f"unchecked between: the same ({_when(notes)})",
          _when(notes) == [(8, _GW_DEG), (20, _GW_DEG)])


def test_a_port_that_takes_the_place_of_the_alerted_one_is_announced() -> None:
    """The first phone back in the very sample that loses the second: the
    number down never changes, and no sample reads 'ok' between them."""
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else ["11"] if k < 5 else ["14"], cycles=22)
    check(f"swap: the second is announced by name ({notes})",
          [(c, _exts(m)) for c, _t, m in notes] == [(8, ["11"]), (15, ["14"])])
    # The first one is named no more by the second card, so it is news again,
    # though it was up on one sample only, the one that raised that card.
    down = {2: ["11"], 3: ["11"], 4: ["11"], 5: ["11", "14"], 6: ["14"]}
    _s, _r, notes = _gw_at_cadence(
        lambda k: down.get(k, ["11", "14"] if k > 6 else []), cycles=24)
    check(f"swap, then the first again: ({notes})",
          [(c, _exts(m)) for c, _t, m in notes] == [(8, ["11"]), (15, ["14"]), (20, ["11", "14"])])


def test_a_port_that_comes_back_sends_nothing_and_is_news_when_it_drops_again() -> None:
    base = {2: ["11", "14"], 3: ["11", "14"], 4: ["11"], 5: ["11"]}
    _s, _r, notes = _gw_at_cadence(lambda k: base.get(k, ["11"] if k > 5 else []), cycles=24)
    check(f"one back: no second card for a milder outage ({_when(notes)})",
          _when(notes) == [(8, _GW_DEG)])
    _s, _r, notes = _gw_at_cadence(
        lambda k: base.get(k, ["11", "14"] if k > 5 else []), cycles=24)
    check(f"one back, then down again: announced on its second sample ({notes})",
          [(c, _exts(m)) for c, _t, m in notes] == [(8, ["11", "14"]), (18, ["11", "14"])])
    # After every port was down: the CRITICAL holds while one stays down, and
    # another port that drops then is announced as what it is.
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else True if k < 4 else ["11"] if k < 7 else ["11", "14"],
        cycles=28)
    check(f"after a CRITICAL: ({_when(notes)})",
          _when(notes) == [(8, _GW_CRIT), (20, _GW_DEG)] and _exts(notes[1][2]) == ["11", "14"])
    # ...and every port down again is a second CRITICAL.
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else True if k < 4 else ["11"] if k < 7 else True, cycles=28)
    check(f"after a CRITICAL, all down again: ({_when(notes)})",
          _when(notes) == [(8, _GW_CRIT), (20, _GW_CRIT)])
    # The alert out is then the 'degraded' one, on disk too.
    (r1,), _s = _lives(_run(lambda k: [] if k < 2 else True if k < 4 else ["11"] if k < 7
                            else ["11", "14"], cycles=22))
    gw = r1[2]["gateway"]
    check(f"after a CRITICAL: saved as what was announced last ({gw})",
          gw["alerted"] == "degraded" and gw["ports"] == ["11", "14"]
          and "2 of 8 gateway ports down" in gw["reasons"][0])


def test_a_port_named_on_its_first_sample_is_not_announced_again() -> None:
    """The card names every port down when it goes out, also one that has been
    down for that sample alone."""
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else ["11"] if k < 5 else ["11", "14"] if k == 5
        else ["11", "14", "15"], cycles=26)
    check(f"named early: two cards, the second with all three ({notes})",
          [(c, _exts(m)) for c, _t, m in notes] == [(8, ["11"]), (15, ["11", "14", "15"])])


def test_an_alert_restored_unconfirmed_is_raised_once_whatever_its_ports() -> None:
    """It holds nothing back and is raised again on two samples of one level,
    as a first alert is. A port down on both an all-down sample and the partial
    one after it does not raise it a sample early, and then again."""
    for name, change in _HOLDS_NOTHING:
        for ports in ({}, {"ports": ["11"]}):
            state = json.dumps({"gateway": _gw_latch(alerted="degraded", **change, **ports)})
            (r1,), _s = _lives(_run(lambda k: True if k < 2 else ["11", "14"], cycles=16),
                               state=_planted(state))
            check(f"{name}, {ports or 'no ports'}: once ({_gw_of(r1)})",
                  _gw_of(r1) == [(8, _GW_DEG)])


def test_every_port_down_on_one_sample_is_never_called_a_loss_of_power() -> None:
    """With an alert out, some ports can reach their second sample on the first
    that shows every port down. That card would say the gateway likely lost
    power on one reading; it waits for the next sample, whichever way that is."""
    few = ["11", "14", "15"]
    for last, want in ((True, _GW_CRIT), (few, _GW_DEG)):
        _s, _r, notes = _gw_at_cadence(
            lambda k, last=last: [] if k < 2 else ["11"] if k < 5 else few if k == 5
            else True if k == 6 else last, cycles=24)
        check(f"all down once, then {last}: ({_when(notes)})",
              _when(notes) == [(8, _GW_DEG), (18, want)])
    # The same with a CRITICAL out, whose other ports had come back.
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k < 2 else True if k < 4 else ["11"] if k < 6 else few if k == 6
        else True if k == 7 else few, cycles=24)
    check(f"CRITICAL out, all down once: 'degraded', on the sample after ({_when(notes)})",
          _when(notes) == [(8, _GW_CRIT), (20, _GW_DEG)] and _exts(notes[1][2]) == few)


_HOST = "the Switchboard host or the network"


def _causes(notes):
    """(cycle, whether it names the host) of each CRITICAL among `notes`."""
    out = []
    for c, t, m in notes:
        if t == _GW_CRIT:
            assert (_HOST in m) != ("the GXW gateway likely lost power" in m), m
            out.append((c, _HOST in m))
    return out


def test_an_outage_that_named_the_host_never_turns_on_the_gateway() -> None:
    """v0.131.2 review. Every phone drops at once and the card names the host.
    One port that answered for a sample and dropped again restarted the ports'
    run, too late for dropped_together, and the card for that port said the
    gateway likely lost power, with the cordless still down."""
    rest = _GW[1:]
    out = lambda k: k >= 2  # noqa: E731
    for what, ports, want in (
            ("one sample", lambda k: rest if k == 4 else out(k), [(8, True), (15, True)]),
            ("two samples", lambda k: rest if k in (4, 5) else out(k), [(8, True), (18, True)]),
            # Three ports back, one of them down again ('degraded'), then all.
            ("by way of 'degraded'", lambda k: _GW[:5] if k in (4, 5) else _GW[:6] if k in (6, 7)
             else out(k), [(8, True), (23, True)])):
        states, reasons, notes = _gw_at_cadence(ports, cycles=26, cordless_in=out)
        check(f"host, a port back for {what}: ({_causes(notes)})", _causes(notes) == want)
        check(f"host, a port back for {what}: nor does the sensor",
              all(_HOST in r[0] for st, r in zip(states, reasons) if st == "critical"))
    # The cordless back too, for the same sample: still that outage.
    _s, _r, notes = _gw_at_cadence(lambda k: rest if k == 4 else out(k), cycles=17,
                                   cordless_in=lambda k: out(k) and k != 4)
    check(f"host, the cordless and a port back for a sample: ({_causes(notes)})",
          _causes(notes) == [(8, True), (15, True)])
    # An Asterisk restart in the middle leaves every phone unchecked for a
    # sample, which does not say that the outage is over.
    _s, _r, notes = _gw_at_cadence(
        lambda k: [] if k == 4 else rest if k == 5 else out(k), cycles=20,
        cordless_in=lambda k: out(k) and k != 4,
        pending=lambda k: [*_GW, "19"] if k == 4 else [])
    check(f"host, every phone unchecked for a sample: ({_causes(notes)})",
          _causes(notes) == [(8, True), (18, True)])


def test_an_unchecked_cordless_has_not_come_back() -> None:
    """The cordless unchecked on the very sample that raises the card is no
    reading, as for dropped_together, and leaves the cause as it was."""
    _s, _r, notes = _gw_at_cadence(
        lambda k: _GW[1:] if k == 4 else k >= 2, cycles=20,
        cordless_in=lambda k: k >= 2 and k != 6, pending=lambda k: ["19"] if k == 6 else [])
    check(f"host, the cordless unchecked as the card goes out: ({_causes(notes)})",
          _causes(notes) == [(8, True), (15, True)])


def test_the_host_is_not_named_beyond_its_outage() -> None:
    rest = _GW[1:]
    out = lambda k: k >= 2  # noqa: E731
    # Before a card has named a cause, the outage's second sample decides it: a
    # port still answered there, so it is the gateway, as rtpmon's card says.
    _s, _r, notes = _gw_at_cadence(lambda k: rest if k == 3 else out(k), cycles=17,
                                   cordless_in=out)
    check(f"a port answering on the second sample: the gateway ({_causes(notes)})",
          _causes(notes) == [(13, False)])
    # The cordless is back for good and the ports are not: it is not said to
    # be down.
    states, reasons, notes = _gw_at_cadence(lambda k: rest if k == 4 else out(k), cycles=17,
                                            cordless_in=lambda k: k in (2, 3))
    check(f"cordless back: the gateway ({_causes(notes)})",
          _causes(notes) == [(8, True), (15, False)] and "lost power" in reasons[-1][0])
    # ...nor, once a card has named the gateway, when it goes off again.
    _s, _r, notes = _gw_at_cadence(lambda k: rest if k in (5, 9) else out(k), cycles=30,
                                   cordless_in=lambda k: out(k) and k not in (4, 5, 6, 7))
    check(f"cordless back, then off: still the gateway ({_causes(notes)})",
          _causes(notes) == [(8, True), (18, False), (28, False)])
    # Fewer than half the phones down ends the outage: two ports and the
    # cordless were down before the next one began.
    _s, _r, notes = _gw_at_cadence(lambda k: _GW[:2] if k in (4, 5) else out(k), cycles=20,
                                   cordless_in=out)
    check(f"another outage, the cordless down before it: the gateway ({_causes(notes)})",
          _causes(notes) == [(8, True), (18, False)])
    # Recovered while a phone is unchecked, which leaves the fleet unread: the
    # cordless itself, or another with the cordless still down.
    for ext, cordless in (("19", lambda k: out(k) and k != 4), ("20", out)):
        _s, _r, notes = _gw_at_cadence(
            lambda k: k in (2, 3) or k >= 5, cycles=20, cordless_in=cordless,
            pending=lambda k, ext=ext: [ext] if k == 4 else [])
        check(f"recovered, {ext} unchecked: a new outage, a new cause ({_when(notes)}, "
              f"{_causes(notes)})",
              _when(notes) == [(8, _GW_CRIT), (10, _GW_OK), (15, _GW_CRIT)]
              and _causes(notes) == [(8, True), (15, False)])


def test_the_cause_an_alert_names_survives_a_restart() -> None:
    """The restarted monitor did not see the outage begin, so dropped_together
    cannot say. The cause is saved, and not read back from the reasons."""
    out = lambda k: k >= 2  # noqa: E731
    back = lambda k: _GW[1:] if k == 2 else True  # noqa: E731
    always = lambda k: True  # noqa: E731
    (r1, r2), _s = _lives(_run(out, cycles=9, cordless_in=out),
                          _run(back, cycles=12, cordless_in=always))
    check(f"cause, restart: ({_causes(r1[1])}, {_causes(r2[1])})",
          _causes(r1[1]) == [(8, True)] and _causes(r2[1]) == [(10, True)])
    (r1, r2), _s = _lives(_run(out, cycles=9), _run(back, cycles=12, cordless_in=always))
    check(f"cause, restart, the gateway named: ({_causes(r1[1])}, {_causes(r2[1])})",
          _causes(r1[1]) == [(8, False)] and _causes(r2[1]) == [(10, False)])
    # A 'degraded' card in the middle of the outage does not name the cause.
    (r1, r2), _s = _lives(
        _run(lambda k: _GW[:5] if k in (4, 5) else _GW[:6] if k in (6, 7) else out(k),
             cycles=20, cordless_in=out), _run(always, cycles=8, cordless_in=always))
    check(f"cause, restart after a 'degraded': ({_gw_of(r1)}, {_causes(r2[1])})",
          _gw_of(r1) == [(8, _GW_CRIT), (18, _GW_DEG)] and _causes(r2[1]) == [(5, True)])
    # One port left down keeps the reasons, and not the outage. The next one is
    # another, also with every phone unchecked in the restart's first sample.
    ended = _run(lambda k: k in (2, 3, 4) or (["11"] if k > 4 else []), cycles=24,
                 cordless_in=lambda k: k in (2, 3, 4) or k >= 7)
    for first in (False, True):
        (r1, r2), _s = _lives(ended, _run(
            lambda k, f=first: not (f and k == 0), cycles=8,
            cordless_in=lambda k, f=first: not (f and k == 0),
            pending=lambda k, f=first: [*_GW, "19"] if f and k == 0 else []))
        gw = r1[2]["gateway"]
        check(f"cause, restart after the outage: precondition — still in the reasons ({gw})",
              _causes(r1[1]) == [(8, True)] and _HOST in gw["reasons"][0] and "host" not in gw)
        check(f"cause, restart after the outage, unchecked first {first}: ({_causes(r2[1])})",
              _causes(r2[1]) == [(5, False)])
    # An alert an earlier version saved has neither key. It is raised once more,
    # on the cause its reasons give, unless the outage has ended since.
    for reasons, want in (([f"... and the cordless too — likely {_HOST} ..."], True),
                          (["all 8 gateway ports down"], False)):
        for back, cards in ((False, [(5, want)]), (True, [(10, False)])):
            state = _planted(json.dumps({"gateway": _gw_latch(reasons=reasons)}))
            (r1,), _s = _lives(_run(lambda k, b=back: ["11"] if b and k < 3 else True, cycles=11,
                                    cordless_in=always), state=state)
            check(f"cause, saved by an earlier version, {want}, outage over {back}: "
                  f"({_causes(r1[1])})", _causes(r1[1]) == cards)
    # An alert raised again as not shown, or as too old, is of the same outage.
    why = f"all 8 gateway ports down, and the cordless too — likely {_HOST}"
    for name, change in _HOLDS_NOTHING:
        for saved, want in (({"host": True}, True), ({}, False), ({"host": "yes"}, False)):
            state = _planted(json.dumps({"gateway": _gw_latch(
                reasons=[why], ports=_GW, **saved, **change)}))
            (r1,), _s = _lives(_run(always, cycles=8, cordless_in=always), state=state)
            check(f"cause, restart, {name}, {saved or 'none saved'}: ({_causes(r1[1])})",
                  _causes(r1[1]) == [(5, want)])


def test_the_ports_an_alert_names_survive_a_restart() -> None:
    """Saved with the latch: after a restart the same ports down raise nothing,
    and one that died while the add-on was away is announced on the second
    sample read after the grace (600 s)."""
    first = _run(lambda k: ["11"] if k >= 2 else [], cycles=9)
    (r1, r2, r3), _s = _lives(first, _run(lambda k: ["11"], cycles=8),
                              _run(lambda k: ["11", "14"], cycles=8))
    check(f"restart: saved ({r1[2]['gateway']})", r1[2]["gateway"].get("ports") == ["11"])
    check(f"restart: the same port, no second card ({_gw_of(r2)})", _gw_of(r2) == [])
    check(f"restart: a second port is announced ({_gw_of(r3)})", _gw_of(r3) == [(5, _GW_DEG)])
    check(f"restart: ...and both are saved ({r3[2]['gateway']})",
          r3[2]["gateway"].get("ports") == ["11", "14"])
    # The named port up again on one sample, another just down: neither is
    # named any more, and after the restart the other is announced.
    (r1, r2), _s = _lives(_run(lambda k: [] if k < 2 else ["11"] if k < 5 else ["14"], cycles=14),
                          _run(lambda k: ["14"], cycles=8))
    check(f"swap across a restart: precondition — one card, no port named ({r1[2]['gateway']})",
          _gw_of(r1) == [(8, _GW_DEG)] and r1[2]["gateway"].get("ports") == [])
    check(f"swap across a restart: announced ({_gw_of(r2)})", _gw_of(r2) == [(5, _GW_DEG)])
    # A recovery clears them, and the same port is announced again later.
    (r1, r2), _s = _lives(_run(lambda k: ["11"] if k in (2, 3) else [], cycles=12),
                          _run(lambda k: ["11"], cycles=8))
    check(f"recovered: no ports are saved ({r1[2]['gateway']})",
          _gw_of(r1) == [(8, _GW_DEG), (10, _GW_OK)] and "ports" not in r1[2]["gateway"])
    check(f"recovered: a new outage of the same port alerts ({_gw_of(r2)})",
          _gw_of(r2) == [(5, _GW_DEG)])


def test_a_second_phones_card_that_was_refused_is_raised_after_a_restart() -> None:
    """The first card is in the drawer and the second was refused: saved as not
    confirmed, so a restart raises it again."""
    grow = lambda k: [] if k < 2 else ["11"] if k < 5 else ["11", "14"]  # noqa: E731
    (r1, r2), _s = _lives(_run(grow, cycles=16, notify_ok=lambda c, _t: c < 15, retry=False),
                          _run(lambda k: ["11", "14"], cycles=8, retry=False))
    gw = r1[2]["gateway"]
    check(f"refused: precondition — both posted, the second refused ({_gw_of(r1)}, {gw})",
          _gw_of(r1) == [(8, _GW_DEG), (15, _GW_DEG)] and gw.get("unconfirmed") is True)
    check(f"refused: raised again ({_gw_of(r2)})", _gw_of(r2) == [(5, _GW_DEG)])


def test_an_alert_saved_without_its_ports_is_raised_once_more() -> None:
    """One an earlier version left out names no ports, and a phone may have
    died after it unannounced: it is raised once if it is still out, with
    every port down then, and closed as before if it is not. So is one whose
    ports are damaged; no value stops the loop."""
    for what, rec in (("none", {}), ("a string", {"ports": "11"}), ("null", {"ports": None}),
                      ("a number", {"ports": 5}), ("an object", {"ports": {"11": 1, "14": 1}}),
                      ("no text in it", {"ports": [11, 14, None, ["11"], {}]})):
        for level, down, title in (("degraded", ["11", "14"], _GW_DEG),
                                   ("critical", True, _GW_CRIT)):
            planted = json.dumps({"gateway": _gw_latch(alerted=level, **rec)})
            (r1, r2), _s = _lives(_run(lambda k, d=down: d, cycles=20),
                                  _run(lambda k, d=down: d, cycles=8), state=_planted(planted))
            check(f"ports {what}, {level}: once, and not after the next restart "
                  f"({_gw_of(r1)}, {_gw_of(r2)})",
                  _gw_of(r1) == [(5, title)] and _gw_of(r2) == [])
        (r1,), _s = _lives(_run(lambda k: [], cycles=8),
                           state=_planted(json.dumps({"gateway": _gw_latch(**rec)})))
        check(f"ports {what}, well again: closed ({_gw_of(r1)})", _gw_of(r1) == [(3, _GW_OK)])


def test_only_the_gateways_latch_has_ports() -> None:
    now = 1_800_000_000.0
    base = {"alerted": "degraded", "reasons": ["x"], "at": now - 60, "announced": True}
    check("ports: a cordless alert has no such key", "ports" not in dh.latch_record(base))
    check("ports: an alert that names none any more says so",
          dh.latch_record({**base, "ports": []}).get("ports") == [])
    st: dict = {}
    dh.restore_latch(st, dh.latch_record({**base, "ports": ["11"]}), now)
    check(f"ports: restored, with no count ({st})",
          st.get("ports") == ["11"] and "port_runs" not in st)


def test_the_gateway_alert_against_its_rules_on_every_short_history() -> None:
    """Every history of five samples over three ports, and samples with no
    reading between them: 59,049. While an alert is out, every port down on two
    samples in a row is named by it, unless every port is down for the first
    time; and no card goes out without a reason."""
    import itertools
    gw = ["11", "12", "13"]
    shapes = [[e for i, e in enumerate(gw) if n >> i & 1] for n in range(8)] + [None]
    wrong: list = []
    events = 0
    for history in itertools.product(shapes, repeat=5):
        st: dict = {}
        old: dict = {}
        before = [None, None]
        for i, down in enumerate(history):
            if down is None:                            # run()'s blind cycle
                for s in (st, old):
                    s.update({"level": None, "cycles": 0, "sample": None})
                st["port_runs"] = {}
                before = [None, None]
                continue
            named = set(st.get("ports") or []) & set(down)
            level = dh.classify_gateway(down, gw)[0]
            ev = dh.gateway_transition(level, st, 1000.0 + i, None, down)
            was = dh.gateway_transition(level, old, 1000.0 + i)
            twice = set(down) & set(before[-1] or [])
            all_twice = len(down) == 3 and before[-1] is not None and len(before[-1]) == 3
            ok = (
                # With an alert out, nobody down twice goes unnamed, but for a
                # first all-down sample.
                (not st.get("alerted") or twice <= set(st["ports"])
                 or (level == "critical" and not all_twice))
                # A loss of power is said on two all-down samples, no fewer.
                and (ev != "critical" or all_twice)
                # A recovery comes where it came before.
                and ((ev == "recovered") == (was == "recovered"))
                # An alert the level alone makes is still made, or was out.
                and (was not in dh.ALERT_LEVELS or ev == was or st.get("alerted") == was)
                # Any other is for a port down twice that was not named.
                and (ev not in dh.ALERT_LEVELS or ev == was or bool(twice - named)))
            events += ev in dh.ALERT_LEVELS
            if not ok:
                wrong.append((history, i, ev, was, dict(st)))
            before = [before[-1], down]
    check(f"every history: precondition — alerts went out ({events})", events > 10_000)
    check(f"every history: {len(wrong)} break a rule, first {wrong[:1]}", not wrong)


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
