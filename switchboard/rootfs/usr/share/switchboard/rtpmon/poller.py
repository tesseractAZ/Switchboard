"""Idle link-health poller — tracks each phone's qualify round-trip time and
reachability BETWEEN calls, so a degrading link (e.g. the WiFi cordless's Wi-Fi
getting congested) is visible on a Home Assistant trend graph without waiting for
someone to place a call.

Complements the per-call telemetry (switchboard-callqos), which can only measure a
link while a call is up. Here we poll Asterisk's PJSIP endpoints + qualify (the
OPTIONS keepalive it already sends every ~30-60 s) via AMI — the same read the
dashboard uses — and publish:

  * ``sensor.switchboard_link_<ext>`` — that phone's qualify RTT in ms (graphable),
    with status + name as attributes. ``offline`` when a configured phone is
    de-registered (e.g. the WiFi cordless asleep), ``unavailable`` when registered
    but its qualify is failing.
  * ``sensor.switchboard_link_health`` — a rollup: worst reachable RTT as state
    (``unavailable`` when no phone that has ever registered is reachable), the
    reachable / unreachable / offline split + per-phone detail as attributes.
  * ``/data/state/linkhealth.jsonl`` — a capped history for offline analysis.

The roster is the set of CONFIGURED endpoints (PJSIPShowEndpoints), not just live
contacts, so a phone that drops its registration shows as ``offline`` — an
alertable state — instead of silently vanishing.

Why this and not ``pjsip show channelstats`` for a call's far leg: on this system
that command returns "not valid"/empty rows for bridged calls, and the initiating
phone's per-call record already carries BOTH directions of that phone's own link
(the answering phone's link is not measured per call at all) — so idle qualify
RTT is the genuinely-additive signal a poller can provide.

Pure helpers (rtt/status parsing, per-phone + rollup shaping) are import-safe and
unit-tested; only run()'s loop does AMI/HA I/O.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import stat
import sys
import tempfile
import time

sys.path.insert(0, "/usr/share/switchboard/webui")

# ContactList Status wire values that mean a qualified phone is answering its
# OPTIONS keepalive. Anything else (Unavail / Removed / Unknown) is not reachable.
#
# ★ 2026-12-12 — NonQualified IS "created", AND QUALIFIED PHONES DO REPORT IT.
# This set always meant to count a just-created contact as reachable, but it
# named the state by Asterisk's enum ("created") while ContactList prints its
# label, "NonQualified" (short form "NonQual"). The comment here said a
# qualified phone never reports it; every add-on restart contradicts that. A
# contact is NonQualified until its first OPTIONS comes back, and the first
# sample after each restart caught all nine that way: each link sensor and both
# rollups read 'unavailable' for about 16 seconds, and the rollup named the
# whole fleet unreachable.
#
# ★ PENDING IS "NOT CHECKED YET", NOT "ANSWERED" (v0.130.3 review). After a
# restart those contacts are the registrations Asterisk restored from before it
# (astdb, since v0.112.0): a phone that went away in the meantime looks exactly
# the same until its first qualify fails. So a pending phone is counted with the
# reachable ones only so that it is not reported DOWN on no evidence. Its
# sensor reads 'unknown', warm-up waits for it (warmup_holdouts), a sample that
# holds one is a gap for the outage cause (outage_transition), and the rollup
# names it in `pending_exts` so devhealth can treat it as no reading. The qualify-off trunk reports the same label forever, and is
# filtered out of phone health by name.
_PENDING = {"created", "nonqual", "nonqualified"}
_REACHABLE = {"avail", "reachable", "updated"} | _PENDING

STATE_PATH = os.environ.get("SWITCHBOARD_LINKHEALTH", "/data/state/linkhealth.jsonl")
OPTIONS_PATH = os.environ.get("SWITCHBOARD_OPTIONS", "/data/options.json")
MAX_RECORDS = 2000

# Startup warm-up: right after an add-on restart the poller can run its first cycle
# while the phones are still re-registering with Asterisk — publishing a misleading
# "all offline" snapshot that would then sit there for a whole interval. So poll on a
# short cadence until a phone actually registers (or a bounded cap elapses), then
# settle to the steady interval.
WARMUP_DELAY = 15          # seconds between warm-up polls
WARMUP_MAX_POLLS = 8       # ~2 min cap, so a genuinely all-down fleet still settles


def rtt_ms(raw) -> float | None:
    """A ContactList RoundtripUsec (microseconds, as a string) -> milliseconds.
    '' / 'nan' / non-numeric / negative -> None (qualify not yet measured / off)."""
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in ("", "nan", "unavailable", "unknown"):
        return None
    try:
        us = float(s)
    except ValueError:
        return None
    if us != us or us < 0 or us in (float("inf"), float("-inf")):
        return None
    return round(us / 1000.0, 2)


def is_reachable(status: str) -> bool:
    return str(status or "").strip().lower() in _REACHABLE


def is_pending(status: str) -> bool:
    """A contact Asterisk has not checked yet (NonQualified): counted reachable so
    it is not reported down on no evidence, but with no RTT and no verdict."""
    return str(status or "").strip().lower() in _PENDING


def room_names(opts: dict) -> dict:
    """ext -> friendly name, from the add-on options (best-effort labels)."""
    out = {}
    for r in (opts.get("rooms") or []):
        ext = str(r.get("ext", "")).strip()
        if ext:
            out[ext] = str(r.get("name", "") or ext).strip()
    return out


_IPV4 = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def ip_from_uri(uri) -> str | None:
    """The IPv4 host of a PJSIP contact URI, e.g. 'sip:19@192.168.1.84:18357' ->
    '192.168.1.84'. Published so the device-health monitor can auto-follow a
    DHCP-moved phone to its current IP. IPv4 only (the HTTP probe path is IPv4); a
    non-IPv4 / hostname contact returns None and the caller falls back to the
    configured static IP."""
    m = _IPV4.search(str(uri or ""))
    return m.group(1) if m else None


def build_phone_health(endpoints: list, contacts: dict, names: dict) -> list:
    """One row per CONFIGURED phone: {ext, name, status, rtt_ms, reachable, registered}.

    The roster is the set of configured PJSIP endpoints (from PJSIPShowEndpoints),
    NOT just the live contacts — so a phone that has DE-REGISTERED (e.g. the WiFi
    cordless dropping off Wi-Fi when idle) shows as ``offline`` instead of silently
    vanishing. Registration + RTT come from the contact (absent contact == not
    registered). The SIP trunk (a static, qualify-off "trunk" endpoint) is excluded
    by the digit-only filter — it isn't a phone link and its hyphenated AOR isn't a
    valid HA entity id."""
    rows = []
    seen = set()
    for ep in (endpoints or []):
        ext = str(ep.get("name", "")).strip()
        if not ext.isdigit() or ext in seen:  # digit-only == real phone; dedupe
            continue
        seen.add(ext)
        c = (contacts or {}).get(ext)
        registered = bool(c)
        if registered:
            status = c.get("status", "Unknown")
            rtt = rtt_ms(c.get("rtt"))
            reachable = is_reachable(status)
            pending = is_pending(status)
            contact_ip = ip_from_uri(c.get("uri"))
        else:
            status = "Unregistered"  # configured but no contact -> offline
            rtt = None
            reachable = False
            pending = False
            contact_ip = None
        rows.append({
            "ext": ext,
            "name": names.get(ext, ext),
            "status": status,
            "rtt_ms": rtt,
            "reachable": reachable,
            "pending": pending,      # contact not checked yet (NonQualified)
            "registered": registered,
            "contact_ip": contact_ip,  # current registered IP (auto-follows DHCP)
        })
    return sorted(rows, key=lambda r: r["ext"])


def _median(vals: list):
    """Median of a list of numbers, or None. Median, not mean: one handset waking
    from Wi-Fi power-save produces a single huge sample that would drag a mean."""
    xs = sorted(v for v in vals if v is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else round((xs[mid - 1] + xs[mid]) / 2.0, 2)


def _sample_is_partial(reachable: list, phones: list,
                       measured_before: set | None,
                       ever_registered: set | None = None) -> bool:
    """True when a phone we HAVE measured is missing from the RTT sample.

    The distinction that matters is "dropped" vs "never there". v0.52.0 used
    `unreachable > 0`, which conflated them: ext 20 is a configured softphone
    that never registers BY DESIGN, so it is permanently unreachable and the
    flag was True in 100% of samples — informationally dead, and it pinned the
    rollup's icon to "disconnected" on a perfectly healthy fleet.

    `measured_before` is the set of extensions this process has actually seen
    answer a qualify. A phone that has never answered cannot have "dropped out"
    of the sample, so it can never raise the flag; the cordless, which does
    answer, still raises it the moment it disappears — which is the whole point,
    since losing the slowest phone makes worst_rtt_ms IMPROVE.

    Falling back (measured_before=None) to "any REGISTERED phone missing" keeps
    a sensible answer for a caller with no history to offer.

    ★ `ever_registered` (the durable set, see summarize) joins the expectation
    when the caller has it. `measured_before` is per-process and starts EMPTY,
    so after a restart it could not name the phone that had not come back yet.
    Live on 2026-09-14: at 03:09:57Z no phone answered, at 03:10:12Z the eight
    wired ports had and ext 19 had not, and link_health read 4.64 ms with
    unreachable_exts [19, 20] and worst_rtt_is_partial FALSE — the fallback
    below cannot see a de-registered phone. On the cycle after, measured_before
    held only the eight wired ports, so it still could not. The durable set
    already knows 19 belongs in the sample and 20 never has."""
    contributing = {p["ext"] for p in reachable if p["rtt_ms"] is not None}
    expected = set(measured_before or ())
    if ever_registered is not None:
        # Iterating `phones`, so a decommissioned extension still in the
        # durable file cannot hold the flag up; registered-right-now counts
        # for the same reason summarize() unions it in.
        ever = set(ever_registered)
        expected |= {p["ext"] for p in phones
                     if p["ext"] in ever or p.get("registered")}
    # An EMPTY set falls back too, not just None. If the caller's wiring ever
    # stops feeding this (the loop that maintains it is not unit-testable), an
    # empty expectation would make the flag silently False FOREVER — the same
    # inert-but-green failure this fix exists to remove. The heuristic is
    # strictly weaker, not equivalent: it catches a REGISTERED phone that
    # stopped answering, but a phone that de-registered entirely looks exactly
    # like one that never registered, so only the measured-before or durable
    # set separates the cordless dropping off from the softphone that was never
    # there.
    if not expected:
        expected = {p["ext"] for p in phones if p.get("registered")}
    return bool(expected - contributing)


def summarize(phones: list, wired_exts: list | None = None,
              measured_before: set | None = None,
              ever_registered: set | None = None) -> dict:
    """Rollup for the summary sensor: reachable/unreachable/offline split + worst RTT.
    'offline' (configured but de-registered) is called out separately from merely
    'unreachable' (registered but its qualify is failing) — a dropped cordless is
    the actionable case.

    `worst_rtt_ms` (the sensor's state) is a WORST-CASE across the whole fleet, so
    the slowest handset dominates it — in practice the Wi-Fi cordless, whose idle
    RTT is both higher and far more variable than the wired ports'. When this
    split was introduced the cordless idled around 250 ms under Wi-Fi power save
    (its CALLS ran 7-18 ms); since it started living on its charger it idles
    around 9 ms with an occasional spike, so the gap is smaller than it was —
    but the SHAPE is unchanged and so is the argument: one handset's variance
    still sets the number, and it MASKS the wired fleet, which could degrade
    from 2 ms to 40 ms without moving a state pinned by the cordless.

    NOTE `worst_rtt_ms` is a max over REACHABLE phones only, so it is not
    monotonic in fleet health — see `worst_rtt_is_partial` below.

    So the wired ports (`wired_exts`, i.e. the gateway_ports option) are also
    summarised on their own: median + max + count. The median is the number worth
    graphing."""
    reachable = [p for p in phones if p["reachable"]]
    unreachable = [p for p in phones if not p["reachable"]]
    offline = [p for p in phones if not p["registered"]]
    rtts = [(p["rtt_ms"], p) for p in reachable if p["rtt_ms"] is not None]
    worst = max(rtts, key=lambda t: t[0]) if rtts else None

    wired_set = {str(e).strip() for e in (wired_exts or []) if str(e).strip()}
    wired_rtts = [p["rtt_ms"] for p in reachable
                  if p["rtt_ms"] is not None and str(p["ext"]) in wired_set]
    other_rtts = [(str(p["ext"]), p["rtt_ms"]) for p in reachable
                  if p["rtt_ms"] is not None and str(p["ext"]) not in wired_set]
    # ★★★ v0.95.0 — `never_registered` IS A DURABLE FACT, NOT A PER-PROCESS ONE.
    #
    # THE DEFECT THIS REPLACES. `seen_before` was `measured_before`, which is
    # in-memory and starts empty on every restart. So after a restart any
    # endpoint that had not yet re-registered was "not registered AND not seen
    # before" -> never_registered -> filtered out of `down` (see the writer) AND
    # subtracted from `expected`. The denominator shrank to match the numerator.
    #
    # Measured over the field: `reachable == expected` in 1316 of 1316 rows
    # carrying the field, and `down == []` in all 1316. The two numbers a reader
    # would compare to spot an outage COULD NOT DISAGREE. Two whole-fleet
    # blackouts (2026-08-19 22:53 and 2026-09-07 18:39, every extension AND the
    # trunk unreachable) were recorded as "9 reachable, down: []".
    #
    # `ever_registered` is persisted, so "never registered" means what it says:
    # no registration has EVER been seen for this AOR. On this plant that is ext
    # 20, the softphone, and only ext 20. Everything else stays in the
    # denominator across a restart, which is the whole point -- a phone that is
    # not back yet is DOWN, not absent.
    #
    # NOTE this is deliberately NOT `measured_before` persisted. That set is
    # about RTT measurement and starts empty on purpose (poller.run's comment:
    # a restart should not trust stale history); it also feeds
    # `worst_rtt_is_partial`, which is left exactly as it was.
    configured = {p["ext"] for p in phones}
    if ever_registered is None:
        # Unknown (a direct caller that did not supply it): preserve the old
        # reading rather than silently inventing a stronger claim.
        seen_before = measured_before or set()
        expected_exts = {p["ext"] for p in phones if p.get("registered")} | {
            p["ext"] for p in phones if p["ext"] in seen_before}
        never_registered = {p["ext"] for p in phones
                            if not p.get("registered") and p["ext"] not in seen_before}
    else:
        # ★ THE UNION IS LOAD-BEARING, AND v0.95.0 SHIPPED WITHOUT IT.
        #
        # On the first boot after that release the durable file did not exist,
        # so the set loaded EMPTY, `configured - set()` declared the whole roster
        # never-registered, and the record read `reachable: 1, expected: 0` — a
        # denominator below its own numerator, which is worse than the defect it
        # replaced. Observed live at 2026-09-11T00:30:03Z.
        #
        # An endpoint registered RIGHT NOW has self-evidently registered,
        # whatever the durable set has caught up with. That alone restores the
        # invariant `expected >= reachable` on a cold start, and the set fills in
        # over the first cycles so every later boot gets the full fix.
        ever = set(ever_registered) | {p["ext"] for p in phones if p.get("registered")}
        never_registered = configured - ever
        expected_exts = configured - never_registered
    # v0.119.0 — the phones that SHOULD be up and are not, split by path: the
    # gateway's wired ports, and everything else (in practice the Wi-Fi
    # cordless). Never-registered extensions are left out, as from `expected`.
    # The outage alert's cause sentence reads this split together with the
    # sample taken before the outage began (see outage_cause_is_host).
    # `unreachable` already holds `offline`.
    down_expected = [p["ext"] for p in unreachable if p["ext"] not in never_registered]
    # The wired fleet's own counts, so the wired sensor can key "no gateway port
    # is up" on reachability rather than on an RTT that is merely not measured.
    wired_expected = [p for p in phones
                      if str(p["ext"]) in wired_set and p["ext"] not in never_registered]
    return {
        "wired_median_rtt_ms": _median(wired_rtts),
        "wired_max_rtt_ms": max(wired_rtts) if wired_rtts else None,
        "wired_count": len(wired_rtts),
        # Everything not on the gateway — in practice the Wi-Fi cordless.
        "other_rtt_ms": {e: v for e, v in other_rtts} or None,
        "total": len(phones),
        # v0.72.0 — `expected` is the denominator a HUMAN should read. `total` is
        # every configured room, which on this plant is 10 and includes an ext
        # that has never registered in the lifetime of the system: a perfectly
        # healthy fleet therefore reported "9 of 10" forever, and a reader had no
        # way to tell that steady 9/10 from a genuine one-phone outage.
        #
        # Registered-OR-ever-measured, deliberately: a cordless that drops off
        # WiFi must stay in the denominator (8 of 9, actionable), or a vanishing
        # phone would quietly shrink the target it is measured against and the
        # outage would read as full health.
        "expected": len(expected_exts),
        "never_registered_exts": sorted(never_registered),
        "reachable": len(reachable),
        "unreachable": len(unreachable),
        "unreachable_exts": [p["ext"] for p in unreachable],
        "offline": len(offline),
        "offline_exts": [p["ext"] for p in offline],
        # Counted reachable but not checked yet (NonQualified): warm-up waits
        # for these (warmup_holdouts) and their sensors read 'unknown'.
        "pending_exts": [p["ext"] for p in phones if p.get("pending")],
        "down_wired_exts": [e for e in down_expected if str(e) in wired_set],
        "down_other_exts": [e for e in down_expected if str(e) not in wired_set],
        "wired_expected": len(wired_expected),
        "wired_expected_exts": [p["ext"] for p in wired_expected],
        "wired_reachable": len([p for p in wired_expected if p["reachable"]]),
        "worst_rtt_ms": worst[0] if worst else None,
        "worst_ext": worst[1]["ext"] if worst else None,
        # worst_rtt_ms is a max over REACHABLE phones only, so it is NOT monotonic
        # in fleet health: when the slowest phone (in practice the Wi-Fi cordless)
        # drops off entirely, it leaves the sample and the number IMPROVES even
        # though the fleet just got worse — the sensor's all-time minimum can be
        # its worst moment. The state is left as-is so its recorder history keeps
        # one meaning, and this flag is published so an automation can refuse to
        # threshold on a partial sample. For latency use wired_link_health; for
        # availability use unreachable_exts.
        "worst_rtt_is_partial": _sample_is_partial(reachable, phones, measured_before,
                                                   ever_registered),
    }


# --------------------------------------------------------------------------- #
# Fleet-outage availability alert.
#
# The link-health poller RECORDED an ~11h outage where all 8 wired GXW FXS ports
# (a single gateway) lost registration together — but nothing ALERTED, because the
# WiFi cordless and the inbound DID (which routes to the cordless) kept working, so
# it went unnoticed. When a large fraction of the fleet is unreachable at once (a
# shared gateway dropping, not one handset asleep) this posts ONE drawer card (a
# Home Assistant persistent notification, which is silent) and, since v0.119.0, a
# phone push to `wakeup_push_target` when one is set; a recovery card and push
# follow when it clears. A consecutive-cycle gate rejects the single-sample "all
# Unregistered" collector blips that AMI occasionally emits. The latch is kept in
# /data/state, so an add-on restart neither repeats a 'down' that was already
# shown nor loses the 'up' that closes it (see load_outage_alerted).
#
# Only phones that have ever registered count, on both sides of the fraction:
# a configured extension that never has (ext 20 on this plant) is absent by
# nature, not down. Counting it let four real phones down out of nine trip the
# point-sample alert while the between-samples detector needed five.
#
# ★ THE ALERT CLEARS BELOW WHERE IT FIRES (v0.119.0). It used to clear on the
# first settled sample under the entry threshold T, so a fleet hovering AT T
# alternated. Replayed through run(), four GXW ports dead and a fifth
# re-registering every 15 minutes gave four 'phones down' and four 'phones
# back' pushes in 100 minutes, and every 'phones back' said "5 of 9 phones are
# reachable again" while four could not ring. So the latch clears only once at
# most T - OUTAGE_CLEAR_MARGIN phones are down, on OUTAGE_CLEAR_CYCLES
# consecutive settled samples: the same two samples the 'down' needs. Between
# the two levels a latched alert stays out and an unlatched one stays quiet,
# whichever way the count moves.
# --------------------------------------------------------------------------- #
OUTAGE_MIN_PORTS = 3       # at least this many phones down ...
OUTAGE_MIN_CYCLES = 2      # ... for this many consecutive cycles before alerting
OUTAGE_CLEAR_MARGIN = 2    # clear only at T - 2 down (T: outage_threshold) ...
OUTAGE_CLEAR_CYCLES = 2    # ... on this many consecutive settled samples


def _expected_of(summ: dict | None) -> int:
    """The fleet size a human reads: phones that have ever registered
    (`expected`), or every configured phone for a summary without the field."""
    s = summ or {}
    return s.get("expected", s.get("total", 0))


def _down_expected_exts(summ: dict | None) -> list:
    """The sample's unreachable phones, less the never-registered ones."""
    never = set((summ or {}).get("never_registered_exts") or [])
    return [e for e in ((summ or {}).get("unreachable_exts") or []) if e not in never]


def _down_expected_count(summ: dict | None) -> int:
    """How many of the sample's unreachable phones have ever registered. A
    summary without `never_registered_exts` (a direct caller) counts them all."""
    s = summ or {}
    down = s.get("unreachable", 0)
    never = set(s.get("never_registered_exts") or [])
    if never:
        exts = s.get("unreachable_exts")
        down -= len(never & set(exts)) if exts is not None else len(never)
    return max(0, down)


def outage_threshold(summ: dict | None) -> int:
    """T, the down count that is a fleet outage: half the phones that have ever
    registered, rounded up, and never fewer than OUTAGE_MIN_PORTS."""
    return max(OUTAGE_MIN_PORTS, (_expected_of(summ) + 1) // 2)


def is_mass_outage(summ: dict) -> bool:
    """A fleet-level outage: at least half the phones (and >= OUTAGE_MIN_PORTS)
    unreachable at once — i.e. a shared gateway dropped, not one handset asleep or a
    lone unconfigured port. One cordless napping (+ an empty port) never qualifies.
    Both sides of the fraction leave out the never-registered extensions."""
    expected = _expected_of(summ)
    return expected > 0 and _down_expected_count(summ) >= outage_threshold(summ)


def outage_is_clear(summ: dict) -> bool:
    """Few enough phones down for a latched outage alert to clear: at most
    T - OUTAGE_CLEAR_MARGIN (3 of 9 on this plant, where T is 5). A sample
    between that and T is neither an outage nor a recovery."""
    return _down_expected_count(summ) <= max(0, outage_threshold(summ) - OUTAGE_CLEAR_MARGIN)


# The cause sentences. Every gateway port and a phone OFF the gateway dropping
# together are unlikely to be the gateway's doing: what they share is the
# Switchboard host and the network between it and them. That was the 2026-11-12
# shape (the host moved to a new address, and all nine phones, the Wi-Fi
# cordless with them, dropped from 18:31:04 MST) and the 2026-11-07 router
# reboot's. Otherwise the gateway wording stands.
#
# ★ "DOWN IN ONE SAMPLE" IS NOT "DROPPED TOGETHER". The first version named the
# host whenever any one port and any off-gateway phone were down in the same
# sample. Three shapes made that false: half the ports down with the other half
# answering (through the same host and network); a cordless asleep for half an
# hour before the gateway lost power; and the weekly GXW reboot in the same
# window as the cordless's contact swap, which logs an Unreachable/Reachable
# pair for a phone that never went away. So the host is named only when EVERY
# port that has ever registered is down, and an off-gateway phone that was up
# before the drop went down with them (outage_cause_is_host, _card_host_side).
#
# The card phrase is kept short: a mass-drop card must stay within 400
# characters (notify_retry's late note goes inside a 500 limit), and the
# update card naming every phone is the longest. The outage card and push keep
# the parenthetical.
_CAUSE_GATEWAY = "the gateway or its uplink"
_CAUSE_HOST = "the Switchboard host or the network"
_OUTAGE_CAUSE_GATEWAY = ("If these are the wired gateway ports, the GXW gateway likely "
                         "dropped its SIP registrations — check the gateway's power/uplink.")
_OUTAGE_CAUSE_HOST = ("Every gateway port and a phone off the gateway dropped together, so "
                      "the likely cause is the Switchboard host or the network (a router "
                      "or switch restart, an address change), not the gateway.")


def _every_port_down(summ: dict | None) -> bool:
    """Every gateway port that has ever registered is down in this sample. One
    port still answering reaches Switchboard through the same host and the same
    network, so neither can be the whole cause."""
    s = summ or {}
    return s.get("wired_expected", 0) > 0 and s.get("wired_reachable", 0) == 0


def outage_cause_is_host(summ: dict, st: dict) -> bool:
    """Whether the outage alert's cause names the Switchboard host or the
    network rather than the gateway. All three must hold:

      * every gateway port that has ever registered is down in this sample;
      * the sample taken before the outage began (st["before_outage"], kept by
        outage_transition) was taken by this process, with no AMI-down cycle
        since, and did not already have every port down;
      * a phone off the gateway that was up in that sample is down now.

    So a cordless that was already asleep when the gateway lost power, and an
    outage this process found already in progress (a restart), keep the
    gateway wording: nothing measured says they dropped together."""
    if not _every_port_down(summ):
        return False
    before = st.get("before_outage")
    if not before or before.get("ports_down"):
        return False
    return bool(set(summ.get("down_other_exts") or [])
                - set(before.get("other_down") or []))


def _card_host_side(card: dict, summ: dict | None, wired_set: set) -> bool:
    """The between-samples card's version: every gateway port that has ever
    registered dropped in the window, and a phone off the gateway dropped with
    them and was still down at the card's first check (card["down"]).

    An off-gateway phone's Unreachable line alone is not enough. The cordless
    logs an Unreachable/Reachable pair when it swaps its contact, so a GXW
    reboot in the same window would read as a host or network event. A drop
    that had healed by its check (the 'briefly' card) has no phone seen down,
    and keeps the gateway wording."""
    if not wired_set:
        return False
    s = summ or {}
    never = {str(e) for e in (s.get("never_registered_exts") or [])}
    ports = s.get("wired_expected_exts")
    ports = ({str(e) for e in ports} if ports is not None
             else {e for e in wired_set if e not in never})
    exts = {str(e) for e in (card.get("exts") or [])}
    if not ports or not ports <= exts:
        return False
    seen_down = {str(e) for e in (card.get("down") or [])}
    return any(e not in wired_set and e not in never for e in exts & seen_down)


def is_mass_drop(went_unreachable: list, summ: dict | None) -> bool:
    """The same fleet-outage threshold, applied to what happened BETWEEN samples.

    `is_mass_outage` above reads a POINT SAMPLE and cannot see an outage that
    began and ended between two of them. The one this system has actually had
    did exactly that: on 2026-09-01 at 01:00:07 all eight wired FXS ports went
    Unreachable within fifty seconds and every one was back by 01:02:06 — 119
    seconds, entirely inside a single 300 s poll gap. Both surrounding samples
    read 9 of 10 reachable, so every monitor in the system reported healthy
    across a total loss of every antique phone in the house.

    Asterisk's own log is the authority on transitions; the poller's sample is
    only the authority on "now". `endpoint_transitions()` has been harvesting
    those log lines since v0.65.0 and writing `went_unreachable` into the
    heartbeat, where NOTHING read it — the detector was built, shipped, and
    wired to no consumer, which is indistinguishable from not having built it.

    The denominator is `expected`, as in is_mass_outage. The numerator needs no
    filter: a phone that has never registered never logs going Unreachable.
    """
    expected = _expected_of(summ)
    n = len(went_unreachable or [])
    return expected > 0 and n >= outage_threshold(summ)


def _down_now(summ: dict) -> set:
    """The phones this sample shows as not reachable (failing or de-registered)."""
    return set(summ.get("unreachable_exts") or []) | set(summ.get("offline_exts") or [])


def mass_drop_reports(went: list, summ: dict | None, st: dict, settled: bool,
                      now: float) -> list:
    """The between-samples detector's cards for this cycle, as dicts:
    {"kind", "nid", "exts", "down", "at", "still"}.

      healed  every phone that dropped is reachable in this sample;
      down    some of them are not: they are named, and the card is kept open
              in st["drop_card"] so the next sample can update it;
      update  the next sample's verdict on an open card, posted under the SAME
              notification_id so Home Assistant replaces it: who was back, and
              who (if anyone) still was not.

    ★ THE CARD WAS FALSE. It said the phones "came back before the next health
    check ... are up now ... not a current outage" whenever enough phones had
    gone Unreachable since the last sample, without looking at the sample.
    Twice that sample showed them down: 2026-11-02 01:01 MST (08:01 UTC), the
    weekly GXW reboot caught mid-reboot (8 wired ports down), and 2026-11-07
    19:06 MST (02:06 UTC on 11-08), a router reboot (all 9 phones down). Both
    fleets were back by the next sample. A per-FLEET check is not enough: ports
    re-register one at a time (qualify every 60 s), so a sample can show one to
    three of the dropped phones still down with the fleet below the outage
    threshold. Every claim on the card is therefore judged per PHONE against
    this sample.

    The open card is not a hold: it is posted at once, so nothing waits in
    memory for an add-on restart to lose; the restart only loses the update.
    If the point-sample outage alert fires meanwhile (st["alerted"]), the open
    card is left as posted: its text allows for that alert taking over. A cycle
    with no sample (summ None, AMI down) judges nothing and keeps the open
    cards. While the outage alert is out no card is raised: its own card and
    push cover the fleet, and since v0.119.0 it stays out until the fleet has
    cleared on two samples (see OUTAGE_CLEAR_MARGIN), so a drop in the first
    of those two windows is the alert's too. The cycle in which the outage
    alert clears is judged like any other: phones recovering from an outage
    log only Reachable lines (the 11-07 recovery window: nine Reachable, no
    Unreachable), so a mass drop counted there is a real second drop, and
    excluding the outage's phones from it lost true reports."""
    if summ is None:
        return []
    down_now = _down_now(summ)
    out = []
    # A LIST: a second drop can arrive while an earlier card is still open (held
    # through a fleet-outage sample), and each card must get its own update.
    open_cards = st.get("drop_card") or []
    if open_cards:
        if st.get("alerted"):
            del st["drop_card"]
        elif not is_mass_outage(summ):
            del st["drop_card"]
            out += [{**c, "kind": "update", "still": sorted(set(c["exts"]) & down_now)}
                    for c in open_cards]
    fresh = sorted(went)
    if is_mass_drop(fresh, summ) and settled and not st.get("alerted"):
        still = sorted(set(fresh) & down_now)
        registered = summ.get("total", 0) - len(summ.get("never_registered_exts") or [])
        card = {"nid": f"switchboard_mass_drop_{int(now)}", "exts": fresh,
                "down": still, "at": now, "still": still,
                "all": registered > 0 and len(fresh) >= registered}
        if still:
            st.setdefault("drop_card", []).append(card)
            out.append({**card, "kind": "down"})
        else:
            out.append({**card, "kind": "healed"})
    return out


def mass_drop_card(card: dict, summ: dict, now: float,
                   wired: list | None = None) -> tuple[str, str]:
    """(title, message) for a mass_drop_reports card. Every sentence is true at
    the moment it is posted, about each phone it names.

    `wired` is the gateway's port list. When every port and a phone off the
    gateway dropped together (_card_host_side), the warning names the host or
    the network rather than the gateway; without the list it names the gateway.
    Only the healed and update cards carry that warning: the 'down' card says
    what is down now and what follows."""
    hhmm = lambda ts: time.strftime("%H:%M", time.localtime(ts))  # noqa: E731
    were = lambda n: "was" if n == 1 else "were"  # noqa: E731
    exts, down = card["exts"], card["down"]
    names = lambda xs: ", ".join(xs)  # noqa: E731
    stakes = "an incoming call, a wake-up or a 911 dial would have failed"
    wired_set = {str(e) for e in (wired or [])}
    cause = _CAUSE_HOST if _card_host_side(card, summ, wired_set) else _CAUSE_GATEWAY
    if card["kind"] == "healed":
        # "All" and "nothing was reachable" only when every registered phone is
        # in the drop: the threshold is half the fleet, and a phone that stayed
        # up (often the cordless, which the outside line rings) kept working.
        # "Not a current outage" only when this sample is not one.
        tail = (f"this is a warning about {cause}"
                + ("" if is_mass_outage(summ) else ", not a current outage") + ".")
        if card.get("all"):
            return ("Switchboard: all phones dropped briefly",
                    f"All {len(exts)} phones dropped their SIP registration at once "
                    f"and came back before the next health check (exts "
                    f"{names(exts)}). Nothing was reachable while it lasted — "
                    f"{stakes}. The phones are up now; {tail}")
        return ("Switchboard: phones dropped briefly",
                f"{len(exts)} phones dropped their SIP registration at once and came "
                f"back before the next health check (exts {names(exts)}). While they "
                f"were down, an incoming call, a wake-up or a 911 dial on them would "
                f"have failed. They are up now; {tail}")
    head = f"{len(exts)} phones dropped their SIP registration at once (exts {names(exts)})"
    at1 = (f"all were still unreachable at the {hhmm(card['at'])} health check"
           if down == exts else
           f"{len(down)} of them {were(len(down))} still unreachable at the "
           f"{hhmm(card['at'])} health check (exts {names(down)})")
    if card["kind"] == "down":
        return ("Switchboard: phones dropped",
                f"{head}; {at1}. While they are down, an incoming call, a wake-up "
                f"or a 911 dial on them fails. "
                + ("If they stay down, a 'phones unreachable' alert follows instead; "
                   "otherwise this card is updated at the next check."
                   if is_mass_outage(summ) else
                   "This card is updated at a later check, unless a 'phones "
                   "unreachable' alert takes over."))
    still = card["still"]
    if not still:
        # Everyone is back, so which of them the first check still found down
        # is history: the count stays and the list goes, which keeps the card
        # inside its 400 characters with ten phones and the host cause.
        if down != exts:
            at1 = (f"{len(down)} of them {were(len(down))} still unreachable at the "
                   f"{hhmm(card['at'])} health check")
        return ("Switchboard: phones dropped",
                f"{head}; {at1}. By the {hhmm(now)} check all were reachable again. "
                f"While they were down, {stakes}. This is a warning about {cause}, "
                f"not a current outage.")
    return ("Switchboard: phones dropped",
            f"{head}; {at1}. At the {hhmm(now)} check {len(still)} {were(len(still))} "
            f"still unreachable (exts {names(still)}); calls to and from them fail until "
            f"they re-register. This is a warning about {cause}.")


_retry_missing_logged = False


def _send(ha_client, message: str, title: str, nid: str,
          episodic: bool = False, keep_for: float = 0,
          at: float | None = None) -> bool | None:
    """Every alert this poller raises goes through here. Each is raised once, on a
    transition, so one Home Assistant refusal used to lose it for good
    (2026-11-07: the all-phones-dropped alert got a 502 while Core restarted
    after a host reboot). notify_retry keeps a refused alert and run() re-posts
    it each cycle. `keep_for`: how long to keep it, in place of notify_retry's
    hour (a close that is owed, see run()). `at`: when the event it reports
    happened, if not now (a close posted after a restart), by which a later
    card names it."""
    global _retry_missing_logged
    try:
        import notify_retry
    except ImportError as e:
        if not _retry_missing_logged:
            _retry_missing_logged = True
            sys.stderr.write(f"switchboard-rtpmon: notify_retry unavailable ({e}); "
                             "alerts are sent once, with no retry\n")
        result = ha_client.notify(message, title=title, notification_id=nid)
        return None if result is None else bool(result)
    # Each keyword only when it is needed.
    kw: dict = {"keep_for": keep_for} if keep_for else {}
    if at is not None:
        kw["at"] = at
    return notify_retry.send(ha_client, message, title, nid, tag="switchboard-rtpmon",
                             episodic=episodic, **kw)


def _flush_notifications() -> None:
    """Re-post the alerts Home Assistant refused earlier (see _send)."""
    try:
        import ha_client
        import notify_retry
    except ImportError:
        return
    try:
        notify_retry.flush(ha_client, tag="switchboard-rtpmon")
    except Exception as e:  # noqa: BLE001 — never let a retry stop the poll
        sys.stderr.write(f"switchboard-rtpmon: notification retry error: {e}\n")


def _notify_mass_drop(card: dict, summ: dict, now: float | None = None,
                      wired: list | None = None) -> None:
    """Post a mass_drop_reports card.

    A drawer card only, never a phone push: this is a diagnostic about a drop
    that happened between samples, and by the time it is posted the phones may
    be back. A drop still in effect at two consecutive samples is the
    point-sample outage alert's to report (_notify_outage), and that one also
    pushes to the phone when `wakeup_push_target` is set. Each event gets its
    own notification_id (it carries the event's time), so a second event days
    later does not overwrite the first one nobody has read yet; the update for
    an event reuses its id, so it REPLACES that event's card.
    """
    try:
        import ha_client
    except Exception:
        return
    title, msg = mass_drop_card(card, summ, time.time() if now is None else now, wired)
    try:
        _send(ha_client, msg, title, card["nid"], episodic=True)
    except Exception:
        pass


def outage_transition(summ: dict, st: dict, settled: bool = True) -> str:
    """Pure state machine for the availability alert. `st` carries
    {'cycles', 'alerted', 'clear'} across calls. Returns 'down' (fire the outage
    alert, once, after OUTAGE_MIN_CYCLES consecutive mass-outage samples), 'up'
    (fire recovery, once, after having alerted, when OUTAGE_CLEAR_CYCLES
    consecutive settled samples are outage_is_clear), or '' (nothing to do).

    The two levels differ (see OUTAGE_CLEAR_MARGIN): a sample at or above T
    counts toward 'down', one at or below T - 2 toward 'up', and one between
    them resets the 'up' count and raises nothing. A latched alert therefore
    stays out while the count wanders inside that band, and only an outage
    sample counts toward a new 'down' once it has cleared. "Consecutive" counts
    samples, as for the 'down': a cycle with no sample (AMI down) never reaches
    this function and neither advances nor resets either count.

    `settled=False` (startup warm-up) must NOT count outage cycles: warm-up polls
    run every WARMUP_DELAY=15 s, so the "consecutive cycles" gate — sized for the
    300 s steady cadence — would otherwise be satisfiable ~30 s after any restart,
    turning a GXW that takes a minute to re-register into a false fleet-outage
    alarm.

    Nor does a warm-up sample count toward clearing the latch: 'up' waits for
    settled ones. Warm-up samples are taken while the fleet is still converging
    after a restart, so neither direction is judged on them. In one process the
    latch cannot be set during warm-up (it takes two settled cycles), so this
    governs only a latch restored from disk after a restart
    (load_outage_alerted): the recovery card and push it owes come from the
    restarted process's own two settled clear samples. The count of clear
    samples is not saved, and the restarted process's first settled sample
    comes one interval after its warm-up, so a restart between the two clear
    samples delays the 'up' by one to two sample intervals plus the warm-up
    (591 s at the default 300 s for a restart just before the second sample)
    but neither loses nor repeats it: the latch on disk is cleared only when
    the 'up' fires.

    It also keeps, for outage_cause_is_host, what the last sample that was not
    an outage showed (st["last_clear"]), and freezes that as
    st["before_outage"] when an outage's first cycle is counted. The caller
    drops st["last_clear"] on a cycle with no sample (AMI down), so a sample
    from before a gap is never taken for the one before the outage.

    ★ A 'DOWN' RESTORED UNCONFIRMED (st["unconfirmed_out"], v0.130.6): not
    recorded as shown before a restart, while on each channel listed it may
    have reached the reader: a post there got no answer, the process stopped
    before what became of it was saved (v0.130.9), or, for the card, an earlier
    outage card was shown or may have been and is still in the drawer. It is
    not `alerted`: an outage still there raises the 'down' again, as a fresh
    one would, and the mass-drop cards are not held for it;
    st["reraised_unconfirmed"] hands its channels to run(), which keeps
    listing them unless the new 'down' is shown (refused, unanswered or not
    sent, it is not). But two settled clear samples close it with an 'up', on those
    channels only, and st["closing_unconfirmed"] tells run() which they are,
    so its card says the 'down' may not have been shown. A 'down' more than
    7 days old is restored the same way (v0.130.10), but run() closes one
    that was shown as any shown one is, with no such note."""
    if is_mass_outage(summ):
        if not settled:
            return ""
        if not st.get("cycles"):
            st["before_outage"] = st.get("last_clear")
        st["cycles"] = st.get("cycles", 0) + 1
        st["clear"] = 0
        if st["cycles"] >= OUTAGE_MIN_CYCLES and not st.get("alerted"):
            restored = st.pop("unconfirmed_out", None)  # raised afresh, on every channel
            if restored:
                st["reraised_unconfirmed"] = list(restored)
            st["alerted"] = True
            return "down"
        return ""
    st["cycles"] = 0
    # ★ A sample with phones still unchecked is a GAP, like a cycle with no
    # sample at all (v0.130.3 review). After a restart every phone is pending,
    # so that first sample has nothing down in it; kept here, an outage that
    # was already there read as all nine dropping TOGETHER, and the alert
    # blamed the host. Nor may the sample before it stand in: it can be older
    # than something the pending sample would have shown down. So the cause of
    # an outage that follows gets the gateway wording, as devhealth gives it
    # for the same sample (down_run_readings), and the two monitors agree.
    if summ.get("pending_exts"):
        st.pop("last_clear", None)
    else:
        st["last_clear"] = {"other_down": list(summ.get("down_other_exts") or []),
                            "ports_down": _every_port_down(summ)}
    if not (st.get("alerted") or st.get("unconfirmed_out")) or not settled:
        return ""
    if not outage_is_clear(summ):
        st["clear"] = 0
        return ""
    st["clear"] = st.get("clear", 0) + 1
    if st["clear"] < OUTAGE_CLEAR_CYCLES:
        return ""
    st["alerted"] = False
    channels = st.pop("unconfirmed_out", None)
    if channels:
        st["closing_unconfirmed"] = list(channels)
    return "up"


def _outage_texts(event: str, summ: dict,
                  host: bool = False) -> tuple[str, str, str, str]:
    """(card title, card message, push title, push message) for an outage event.
    Counts and names only phones that have ever registered ("9 of 9"). `host`
    is outage_cause_is_host's verdict; the gateway wording is the default.

    The recovery can come with phones still down (up to T - 2 of them, see
    outage_is_clear), and then it names them: a bare "6 of 9 are reachable
    again" reads as all clear to anyone who does not do the subtraction."""
    expected = _expected_of(summ)
    if event == "down":
        exts = ", ".join(_down_expected_exts(summ))
        n = _down_expected_count(summ)
        cause = _OUTAGE_CAUSE_HOST if host else _OUTAGE_CAUSE_GATEWAY
        return ("Switchboard: phones unreachable",
                f"{n} of {expected} phones are unreachable (exts {exts}). {cause}",
                "Switchboard: phones down",
                f"{n} of {expected} phones can't ring (exts {exts}). {cause}")
    up = summ.get("reachable", 0)
    still = _down_expected_exts(summ)
    tail = (f"; still down: {'ext' if len(still) == 1 else 'exts'} {', '.join(still)}"
            if still else "")
    return ("Switchboard: phones recovered",
            f"Phones recovered — {up} of {expected} reachable{tail}.",
            "Switchboard: phones back",
            (f"All {expected} phones are reachable again." if up >= expected
             else f"{up} of {expected} phones are reachable again{tail}."))


# One id both ways, so the recovery REPLACES the outage card.
OUTAGE_NOTIFICATION_ID = "switchboard_link_outage"


def _card_status(nid: str) -> str:
    """notify_retry's status for the card `nid`: "pending" while a refused
    card waits for its retry, "dropped" once the retry gave up, "" otherwise
    (posted, never kept, or no notify_retry to keep it)."""
    try:
        import notify_retry
        return str(notify_retry.status(nid) or "")
    except Exception:  # noqa: BLE001 — an older or absent module keeps nothing
        return ""


# The closing card of a latch restored unconfirmed (see outage_transition).
# True of each way the card is listed: its 'down' card got no answer, it was
# refused or not sent while an earlier outage card was shown or may have been
# (card_out in run()), or the process stopped before what became of its post
# was saved, when Home Assistant may even have accepted it (v0.130.9). So it
# says what is recorded, not what was confirmed. At most 7 characters longer
# than this, or the late close's card with the longest list passes
# notify_retry's 500 (_OWED_DOWN_CHARS).
OUTAGE_UNCONFIRMED_NOTE = (" The latest outage alert is not recorded as shown, so it may "
                           "not have been.")
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _dated(ts: float) -> str:
    """'20:30 on Mon 14 Dec', local time. Always dated: a close owed can be up
    to OUTAGE_STATE_MAX_AGE_S old, and the add-on log carries no dates. Names
    from fixed lists, so the locale cannot change them. devhealth's _dated is
    the same: the two pollers share no module for such helpers. Never raises:
    a time the platform cannot convert reads "an unknown time" (the loader
    bounds what reaches here; this is the backstop)."""
    try:
        t = time.localtime(ts)
    except (OverflowError, OSError, ValueError):
        return "an unknown time"
    return (f"{t.tm_hour:02d}:{t.tm_min:02d} on {_DAYS[t.tm_wday]} {t.tm_mday} "
            f"{_MONTHS[t.tm_mon - 1]}")


def _notify_outage_closed(owed: dict, keep_for: float = 0) -> bool | None:
    """The close owed `owed` (v0.130.7, see run()) that a restarted process
    posts: the outage card's recovery, in the past tense, card only (a push
    is never sent late). True accepted, None sent and not answered, False
    refused or not sent. It makes no claim about the phones now. The 'up' can
    fire with phones still down (outage_is_clear): those it saw are named
    (`down`), as its own card names them, and with no list saved it says only
    that enough came back."""
    try:
        import ha_client
    except Exception:
        return False
    still = owed.get("down")
    if still is None:
        back = "enough phones came back to end it"
    elif still:
        back = (f"the phones came back, except {'ext' if len(still) == 1 else 'exts'} "
                f"{', '.join(still)}")
    else:
        back = "the phones came back"
    msg = (f"The phone outage alert cleared at {_dated(owed['cleared'])}: {back}. No card "
           "saying so is recorded as shown."
           f"{OUTAGE_UNCONFIRMED_NOTE if owed.get('unconfirmed') else ''}")
    try:
        return _send(ha_client, msg, "Switchboard: phone outage cleared",
                     OUTAGE_NOTIFICATION_ID, keep_for=keep_for, at=owed["cleared"])
    except Exception:
        return False


def _card_unanswered(nid: str) -> bool:
    """notify_retry's word on the card `nid` it keeps or dropped: a post of it
    (or of an earlier card it replaced) was sent and not answered, so a card
    may be in the drawer though none was accepted. False with no notify_retry
    or an older one."""
    try:
        import notify_retry
        return bool(getattr(notify_retry, "unanswered", lambda _nid: False)(nid))
    except Exception:  # noqa: BLE001 — an older or absent module keeps nothing
        return False


def _notify_outage(event: str, summ: dict, push_target: str = "",
                   host: bool = False, outcome: dict | None = None,
                   only: list[str] | None = None, push: bool = True,
                   keep_for: float = 0) -> bool:
    """The outage card, and with a `push_target` a phone push beside it.
    Returns True when the alert was SHOWN: Home Assistant accepted the card on
    this call, or the push was delivered. A card refused and kept by
    notify_retry is not shown yet, and is lost if the add-on restarts first;
    run() records the answer with the latch (see load_outage_alerted), and
    marks it shown once a retry posts the kept 'down' card.

    The push is not critical, so it does not sound through Do Not Disturb:
    ha_client.push reserves that for a delivery that genuinely failed. It is
    not retried either: an audible alert must not sound late, and the card,
    which notify_retry does keep, carries the same news.

    `outcome`, a dict, gets each channel's own answer ("card", "push": True,
    None for sent and not answered, False), which run() saves with the latch
    (v0.130.6). `only`: the 'up' that closes a 'down' restored unconfirmed
    goes on the channels listed alone ("card", "push": those on which the
    'down' may have reached the reader), and its card says it may not have
    been shown: there, a recovery on a channel whose 'down' was refused would close
    an alert its reader never had. Every other 'up' card goes out, and its
    push only with `push` (v0.130.7): run() passes whether a 'down' push may
    be on the phone, so a "phones back" never follows a "phones down" that
    was refused. `keep_for`: see _send (a close owed)."""
    if event not in ("down", "up"):
        return False
    try:
        import ha_client
    except Exception:
        return False
    title, msg, push_title, push_msg = _outage_texts(event, summ, host=host)
    if only is not None:
        msg += OUTAGE_UNCONFIRMED_NOTE
    out = outcome if outcome is not None else {}
    carded = False
    if only is None or "card" in only:
        # Same notification_id both ways so the recovery REPLACES the outage in
        # the bell menu (no stale "unreachable" left behind).
        try:
            card = _send(ha_client, msg, title, OUTAGE_NOTIFICATION_ID, keep_for=keep_for)
        except Exception:
            card = False
        out["card"] = None if card is None else bool(card)
        carded = bool(card)
    if not push_target or not push or (only is not None and "push" not in only):
        return carded
    try:
        result = ha_client.push(push_msg, title=push_title, target=push_target,
                                critical=False)
    except Exception:
        result = False
    out["push"] = None if result is None else bool(result)
    pushed = bool(result)
    if result is None:
        # Sent, not answered in time (v0.130.5): it may well have reached the phone.
        sys.stderr.write(f"switchboard-rtpmon: the phone push for the outage alert "
                         f"({event}) was sent; Home Assistant did not confirm it\n")
    elif not pushed:
        sys.stderr.write(f"switchboard-rtpmon: the phone push for the outage alert "
                         f"({event}) was not delivered\n")
    return carded or pushed


# --------------------------------------------------------------------------- #
# Trunk registration watchdog.
#
# Found live 2026-08-09: a 75-minute WAN outage exhausted Asterisk's default
# max_retries and Asterisk gave the trunk registration up —
# inbound calling was dead for 24 hours and NOTHING alerted, because this poller
# deliberately tracks only the digit-named phone endpoints and no other component
# watches registrations at all. Two defenses now exist: switchboard-config sets
# max_retries=10000 (so that state ~never arises), and this watchdog
# publishes the status as a sensor, sends a re-register (PJSIPRegister) for a
# "Rejected" registration unless Asterisk is known to be about to retry and for
# one that stays "Unregistered", and notifies if it stays down.
#
# ★ "Rejected" IS NOT "GIVEN UP", NOR "REFUSED" (v0.131.0). This block and
# _trunk_check called it a terminal state. Asterisk reports it after ANY failed
# attempt, with the next one scheduled or not, and whether the provider refused
# the registration or never answered: on 2026-12-20 a provider silent for about
# three minutes was published as "Rejected", and sent a re-register while
# Asterisk was retrying every 60 s. webui/trunk_reason.py reads which it was from
# Asterisk's own log line. The state published is still AMI's word, which
# automations may match; `detail` and `retrying` say what it stands for.
#
# ★ "Unregistered" CAN BE FOR GOOD (v0.131.1). It is what AMI says of a
# registration object just made, whose first REGISTER goes out 1 to 10 s later,
# and of one that un-registered: a re-register does that first, then registers 1
# to 10 s later. A provider that answers the un-register after that has the
# REGISTER dropped (pjproject refuses a second request while one is open, and
# Asterisk ignores the refusal), and nothing is scheduled in its place. The
# watchdog skipped the state, so inbound calls stayed dead until a restart. No
# reading tells the two apart, but the first lasts seconds: a line that reads
# "Unregistered" at two checks in a row is sent a re-register.
#
# ★ "Registered" DOES NOT MEAN A CALL CAN COME IN (v0.131.1). The provider then
# knows where to send calls, and Asterisk accepts them only from the addresses
# in [trunk-identify], whose host name it looks up once, at start. On 2026-12-23
# the host's network came up 40 s after the add-on: that lookup failed, Asterisk
# dropped the section, and the registration recovered by itself. Every call from
# the provider was refused, with nothing said anywhere, until the module was
# reloaded by hand. The watchdog now checks for the section, and reloads the
# module when it is missing at two checks in a row (_trunk_matched). Not at the
# first, which may come before Asterisk's start is complete: a reload asked for
# then is made part of the start, and the phones wait for it.
# --------------------------------------------------------------------------- #
TRUNK_REG_NAME = "trunk-reg"
TRUNK_ENDPOINT = "trunk"
_REGISTERED = "Registered"
TRUNK_MIN_CYCLES = 2       # consecutive bad settled cycles before notifying
# Settled checks in a row that read "Unregistered" before a re-register is sent.
TRUNK_UNREGISTERED_CYCLES = 2
# Checks in a row, settled or not, that found no [trunk-identify] before its
# module is reloaded.
TRUNK_UNMATCHED_CYCLES = 2
# How far off Asterisk's next attempt may be and still be left to it: the longest
# wait switchboard-config sets (forbidden_retry_interval). A provider can ask for
# any wait in a Retry-After, which Asterisk obeys before its own settings: an hour
# would hold the line down for that hour, however soon the provider is back.
TRUNK_RETRY_MAX_S = 300


def _positive_int(v):
    """A positive int, or None. AMI reports NextReg as "0" when no refresh is
    scheduled/counting; publishing that 0 reads like "due now" on a dashboard."""
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def trunk_configured(opts: dict) -> bool:
    """True when there is an outside line, registered or not."""
    t = opts.get("trunk")
    return isinstance(t, dict) and bool(t.get("enabled"))


def trunk_enabled(opts: dict) -> bool:
    """True only when there IS an outbound registration to watch.

    `registns: false` is a documented, supported setup (a trunk authenticated
    per-INVITE with no REGISTER). switchboard-config emits no [trunk-reg]
    section for it, so AMI reports no registration object — which this watchdog
    read as "the outside line is down", publishing `unknown` forever and firing
    a persistent, never-clearing "outside line down" notification on a perfectly
    healthy trunk. Gate on registns too: no registration to watch, none to alarm
    on. Whether its calls are matched is watched all the same (trunk_configured)."""
    return trunk_configured(opts) and bool(opts["trunk"].get("registns", True))


def trunk_transition(status: str, st: dict, settled: bool = True,
                     matched: bool | None = True) -> str:
    """Pure state machine for the trunk-registration alert. `status` is the
    OutboundRegistrationDetail status (Registered / Unregistered / Rejected)
    or '' when AMI had no registration to report. Only 'Registered'
    counts as healthy; '' is treated as bad (a trunk configured to register that
    reports NO registration object is exactly the silent-death shape). Mirrors
    outage_transition's discipline: warm-up cycles never count toward the alert,
    recovery always clears promptly.

    `matched` is _trunk_matched's: a registered line whose calls match nothing
    (False) is as bad as one not registered. None, not read, says nothing: it
    does not count, and does not close an alert over the last reading, st["matched"].

    ★ A 'DOWN' RESTORED UNCONFIRMED, or more than 7 days old
    (st["unconfirmed_out"], v0.130.9; see _trunk_restore) is not `alerted`: a
    line still down raises it again, and one that is well closes it, with
    st["closing_unconfirmed"] for its card if it was not recorded as shown."""
    registered = (status or "").strip().lower() == "registered"
    if registered and matched is None and st.get("matched") is False:
        return ""
    if registered and matched is not False:
        st["cycles"] = 0
        unconfirmed = st.pop("unconfirmed_out", False)
        if st.get("alerted") or unconfirmed:
            st["alerted"] = False
            if unconfirmed and not st.get("announced"):
                st["closing_unconfirmed"] = True
            return "up"
        return ""
    if not settled:
        return ""
    st["cycles"] = st.get("cycles", 0) + 1
    if st["cycles"] >= TRUNK_MIN_CYCLES and not st.get("alerted"):
        st.pop("unconfirmed_out", None)
        st["alerted"] = True
        return "down"
    return ""


# ★ THE OUTSIDE LINE'S ALERT SURVIVES A RESTART (v0.130.9). Its state was in
# run()'s memory only, and its recovery card was kept for notify_retry's hour.
# A line that came back while the add-on restarted got no recovery (nothing
# was alerted), and one refused for longer than the hour was given up on:
# either way "outside line down" stayed in the drawer. It is latched as the
# fleet outage is (see the notes above OUTAGE_STATE_PATH), in a file of its own
# with the same loader and writer, and by the same rules: whether its card was
# shown or may have been, the host boot, 7 days, and a close owed until its
# card lands. It has one channel, the card.
#
# One rule differs. The recovery of an alert not recorded as shown is written
# ahead too, its close owed if its card may be up (_trunk_event): there is no
# push for it to lose.
#
# The state (`st`, from _trunk_restore) is trunk_transition's plus: "at" and
# "announced" (the latest 'down': when, and whether its card was accepted),
# "card_out" (a 'down' card is in the drawer or may be), "owed" (the close
# owed), "kept" (the event whose card notify_retry holds: "down", "up" or
# "closed", or None).
TRUNK_NOTIFICATION_ID = "switchboard_trunk_registration"
TRUNK_STATE_PATH = os.environ.get("SWITCHBOARD_TRUNK_ALERT",
                                  "/data/state/trunk-alert.json")
TRUNK_UNCONFIRMED_NOTE = (" The latest outside-line alert is not recorded as shown, so it "
                          "may not have been.")


def _trunk_restore(boot: str | None, now: float | None = None) -> dict:
    """The outside-line alert's state at start, from its latch. Never raises.
    A latch ignored with a line is written over, so the line is not logged at
    every start. Any other that is not restored (an alert no card can be up
    for, or a file that is no latch) reads as none, and stays as it is until
    the next 'down'."""
    rec = load_outage_record(TRUNK_STATE_PATH, now, boot, what="outside-line",
                             channels=("card",))
    st = {"cycles": 0, "alerted": rec["alerted"], "announced": rec["shown"],
          "at": rec["down_at"], "owed": rec["owed"], "owed_due": bool(rec["owed"]),
          "card_out": bool(rec["alerted"] or rec["unconfirmed"] or rec["owed"]),
          "kept": None, "path": TRUNK_STATE_PATH, "boot": boot}
    if rec["alerted"] or rec["unconfirmed"]:
        # The latch does not say what the alert was for. Until a check has read
        # that the calls are matched, it may have been for that.
        st["matched"] = False
    if rec["unconfirmed"]:
        st["unconfirmed_out"] = True
        why = "more than 7 days ago" if rec["shown"] else "not recorded as shown"
        sys.stderr.write("switchboard-rtpmon: restored the outside-line alert raised before "
                         f"the restart, {why}: with link health alerts on, it is raised again "
                         "if a check finds the line still down and closed if one finds it "
                         "well\n")
    # What was last written, so nothing is while `st` says the same: nothing yet
    # for a latch ignored with a line, nor for one restored unconfirmed.
    st["saved"] = None if rec["ignored"] or rec["unconfirmed"] else _trunk_record(st)
    _trunk_save(st)
    return st


def _trunk_record(st: dict, posting: bool = False) -> dict:
    """What the latch says of `st`, as save_outage_state's arguments, and
    nothing it would not write. `posting`: a post of the 'down' card is about
    to be made, so it may be in the drawer whatever is known of it yet."""
    if not st.get("alerted"):
        return {"alerted": False, "at": 0, "owed": dict(st["owed"]) if st.get("owed") else None}
    shown = bool(st.get("announced"))
    return {"alerted": True, "at": st.get("at"), "announced": shown,
            "unconfirmed": ["card"] if not shown and (posting or st.get("card_out")) else []}


def _trunk_save(st: dict, posting: bool = False) -> None:
    """Write the latch when it differs from what was last written; run() also
    calls it each cycle, so a save that failed is tried again, and logged once
    until one succeeds. Never while an alert restored unconfirmed is neither
    raised again nor closed: the file still says all there is to say of it. A
    state not made by _trunk_restore has no file."""
    if not st.get("path") or st.get("unconfirmed_out"):
        return
    rec = _trunk_record(st, posting)
    if rec == st.get("saved"):
        return
    if save_outage_state(path=st["path"], boot=st["boot"], **rec):
        st["saved"], st["failing"] = rec, False
    elif not st.get("failing"):
        st["failing"] = True
        sys.stderr.write(_save_failed("outside-line"))


def _trunk_send(message: str, title: str, **kw) -> bool | None:
    """The outside line's card (see _send). One id for all of them, so each
    replaces the one before."""
    try:
        import ha_client
        return _send(ha_client, message, title, TRUNK_NOTIFICATION_ID, **kw)
    except Exception:  # noqa: BLE001 — never let a card stop the poll
        return False


def _trunk_left_to_asterisk(reason) -> bool:
    """Asterisk is known to have its next attempt scheduled, and soon."""
    return bool(reason and reason.retrying and reason.left_s <= TRUNK_RETRY_MAX_S)


def _trunk_down_text(status: str, reason=None, kicked: bool = False) -> str:
    """The 'down' card. `reason` (trunk_reason.Reason) is why the registration
    fails, or None when Asterisk's log does not say: then the card gives AMI's
    status and claims no cause. `kicked`: a re-register was sent on this check.
    A line that is registered is down because its calls match nothing. The card
    is posted once: it names what was wrong then, whatever is wrong later."""
    if status.lower() == "registered":
        return ("Asterisk has no address for the outside line's provider, so it does not "
                "recognise the provider's calls — inbound calls will fail until it recovers. "
                "Asterisk is told to look the address up again at each check; if this alert "
                "does not clear within a few minutes, check the network's DNS, then restart "
                "the add-on.")
    if reason is None:
        what = f"The outside line's SIP registration is {status or 'missing'}"
    else:
        what = "The outside line is not registered" + {
            "no answer": ": the provider has not answered",
            "refused": f": the provider refused the registration (SIP {reason.code})",
            "provider error": f": the provider answered with an error (SIP {reason.code})",
        }.get(reason.what, "")
        if not reason.retrying:
            what += ", and Asterisk has stopped trying"
    if kicked:
        then = "An automatic re-register has been sent; if"
    elif _trunk_left_to_asterisk(reason):
        then = "Asterisk keeps trying by itself; if"
    else:
        then = "If"
    check = ("the trunk's username and password"
             if reason is not None and reason.what == "refused" else "the WAN link")
    return (f"{what} — inbound calls will fail until it recovers. {then} this alert does "
            f"not clear within a few minutes, check {check} and the VoIP.ms portal.")


def _trunk_event(event: str, status: str, st: dict, alerts_on: bool,
                 kicked: bool = False, reason=None) -> None:
    """Post the 'down' or 'up' of trunk_transition and note what became of it.
    `kicked` and `reason` are for the 'down' card's words (_trunk_down_text).

    The latch is written BEFORE the post (see the note on write order above
    OUTAGE_STATE_PATH): a 'down' as not shown and unconfirmed, an 'up' as
    cleared, its close owed if a 'down' card may be up. run() writes it again
    right after (_trunk_save)."""
    closing = st.pop("closing_unconfirmed", False)
    result: bool | None = False
    if event == "down":
        st.update(at=time.time(), announced=False, owed=None)
        if alerts_on:
            _trunk_save(st, posting=True)
            result = _trunk_send(_trunk_down_text(status, reason, kicked),
                                 "Switchboard: outside line down")
        st["announced"] = bool(result)
        st["card_out"] = bool(st.get("card_out")) or result is not False
    else:
        if st.get("card_out"):
            st["owed"] = {"cleared": time.time(), "unconfirmed": not st.get("announced")}
        if alerts_on:
            _trunk_save(st)
            result = _trunk_send(
                "The outside line has recovered — inbound calling is back."
                f"{TRUNK_UNCONFIRMED_NOTE if closing else ''}",
                "Switchboard: outside line recovered",
                keep_for=OUTAGE_STATE_MAX_AGE_S if st.get("owed") else 0)
        if result:
            st["card_out"], st["owed"] = False, None
    st["kept"] = (event if alerts_on and not result
                  and _card_status(TRUNK_NOTIFICATION_ID) == "pending" else None)


def _trunk_before_retry(st: dict) -> None:
    """Before a flush: a 'down' card notify_retry holds is about to be posted
    again, so the latch says it may be in the drawer."""
    if st.get("kept") == "down":
        _trunk_save(st, posting=True)


def _trunk_after_retry(st: dict) -> None:
    """After a flush: what became of the card notify_retry held for the line."""
    kept = st.get("kept")
    if not kept:
        return
    down = kept == "down"
    if down and _card_unanswered(TRUNK_NOTIFICATION_ID):
        st["card_out"] = True
    fate = _card_status(TRUNK_NOTIFICATION_ID)
    if fate == "":                              # posted
        st["card_out"] = down
        if down:
            st["announced"] = True
        else:
            st["owed"] = None
    if fate != "pending":                       # posted, or no longer retried
        st["kept"] = None
    _trunk_save(st)


def _trunk_owed(st: dict, alerts_on: bool) -> None:
    """The close owed: one restored is posted in the first cycle, in the past
    tense, once alerts are on; one that nothing retries is given up on when its
    window ends. Saved here: the cycle's checks and other cards come next, and
    a stop among them would post an accepted close again."""
    owed = st.get("owed")
    if owed and st.get("owed_due"):
        sys.stderr.write(f"switchboard-rtpmon: the outside-line alert cleared at "
                         f"{_dated(owed['cleared'])} with no card saying so recorded as "
                         "shown: " + ("its close is posted now\n" if alerts_on else
                                      "link health alerts are off, so nothing is posted "
                                      "until they are on\n"))
        if alerts_on:
            left = OUTAGE_STATE_MAX_AGE_S - (time.time() - owed["cleared"])
            result = _trunk_send(
                f"The outside-line alert cleared at {_dated(owed['cleared'])}: the line "
                "had recovered. No card saying so is recorded as shown."
                f"{TRUNK_UNCONFIRMED_NOTE if owed.get('unconfirmed') else ''}",
                "Switchboard: outside line alert cleared",
                keep_for=max(1.0, left), at=owed["cleared"])
            if result:
                st["card_out"], st["owed"] = False, None
            elif _card_status(TRUNK_NOTIFICATION_ID) == "pending":
                st["kept"] = "closed"
    st["owed_due"] = False
    owed = st.get("owed")
    if (owed and not st.get("kept")
            and time.time() - owed["cleared"] > OUTAGE_STATE_MAX_AGE_S):
        sys.stderr.write("switchboard-rtpmon: "
                         f"{_owed_given_up(owed, 'outside-line', 'outside line')}\n")
        st["owed"] = None
    _trunk_save(st)


def _trunk_matched(st: dict) -> bool | None:
    """Whether Asterisk can match the provider's calls to the outside line. When
    it cannot at two checks in a row, the module that matches them is reloaded,
    at that check and each one after it, and the answer is read back.

    None when it could not be read. st["matched"] keeps the last reading, and
    st["unmatched"] how many in a row said no."""
    matched = None
    try:
        import ami
        matched = ami.calls_matched(TRUNK_ENDPOINT)
        if matched is False:
            st["matched"], st["unmatched"] = False, st.get("unmatched", 0) + 1
            if st["unmatched"] == TRUNK_UNMATCHED_CYCLES:
                sys.stderr.write("switchboard-rtpmon: Asterisk has no address to recognise "
                                 "the outside line's calls by, so it refuses them: having it "
                                 "look the address up again, at each check until it has one\n")
            if st["unmatched"] >= TRUNK_UNMATCHED_CYCLES and ami.reload_identifies():
                matched = ami.calls_matched(TRUNK_ENDPOINT)
    except Exception:  # noqa: BLE001 — not read, which is not "no"
        matched = None
    if matched:
        if st.get("unmatched", 0) >= TRUNK_UNMATCHED_CYCLES:
            sys.stderr.write("switchboard-rtpmon: Asterisk recognises the outside line's "
                             "calls again\n")
        st["matched"], st["unmatched"] = True, 0
    return matched


def _trunk_check(st: dict, settled: bool, alerts_on: bool,
                 registers: bool = True) -> str | None:
    """One watchdog cycle: read status, have Asterisk look the provider up again if
    it cannot match its calls, re-register if Asterisk may have given up or was
    left with no attempt to make, publish, notify.
    Every step best-effort — the link-health loop must never die on trunk work.

    `registers` False is a line set not to register (`registns: false`): whether
    its calls are matched is all there is to check, and no sensor is published.

    Returns the registration status string (or None when AMI could not answer),
    so the caller can put the outside line's state into the heartbeat record —
    the trunk previously had no timestamped health history on any surface."""
    try:
        import ami
        regs = ami.get_registrations_or_none()
    except Exception:
        return None  # AMI down this cycle: skip entirely (don't blank the sensor)
    if regs is None:
        # AMI unreachable — NOT the same as "the trunk has no registration".
        # Publishing here would blank the sensor to "unknown" (observed on 6/6
        # restarts before this distinction existed) and, once settled, would
        # count toward the down-alert and fire a false "outside line down".
        #
        # Asterisk may be starting, too, so its two checks in a row begin after
        # that. A restart of Asterisk alone that falls between two checks is not
        # seen: a reload can then still be sent before its start is complete.
        st["unmatched"] = 0
        if st.get("alerted") or st.get("unconfirmed_out"):
            st["matched"] = False      # read again before the alert is closed (_trunk_restore)
        return None
    # Only once the registrations could be read. The module that answers for them
    # loads after the one that matches calls, whose lookup can take 40 s to fail:
    # until then no section is loaded, and nothing is wrong yet.
    matched = _trunk_matched(st)
    if not registers:
        event = trunk_transition(_REGISTERED, st, settled, matched)
        if event:
            _trunk_event(event, _REGISTERED, st, alerts_on)
        return None
    reg = regs.get(TRUNK_REG_NAME) or {}
    status = (reg.get("status") or "").strip()
    # Read before any re-register, whose own failure would be the newest line.
    try:
        import trunk_reason
        reason = trunk_reason.explain(status)
    except Exception:  # noqa: BLE001 — a cause nobody could read is an unknown one
        reason = None
    kicked = False
    given_up = (status.lower() in ("rejected", "stopped")
                and not _trunk_left_to_asterisk(reason))
    st["unregistered"] = (st.get("unregistered", 0) + 1
                          if settled and status.lower() == "unregistered" else 0)
    if given_up or st["unregistered"] >= TRUNK_UNREGISTERED_CYCLES:
        # Asterisk has given up, or will wait long, or its log does not say, or it
        # has nothing scheduled. Kick, then let next cycle's status read tell us
        # whether it worked.
        #
        # Never while it is retrying. PJSIPRegister cancels the retry already
        # scheduled, un-registers, and registers 1 to 10 s later. If the provider
        # has not answered the un-register by then, pjproject drops the
        # REGISTER (PJSIP_EBUSY) and schedules nothing, and an answer that
        # arrives after that leaves the line "Unregistered" with no attempt to come.
        #
        # So a provider that is always that slow can leave this kick's line
        # "Unregistered" again. It is then sent the next one, at every check and
        # never more often: each may be the one that gets through, and a line
        # given up on would stay dead until a restart. One sent while an attempt
        # is already open (checks can be 30 s apart) does no harm: that attempt
        # goes on, and schedules the next itself.
        try:
            import ami
            kicked = bool(ami.send_register(TRUNK_REG_NAME))
        except Exception:
            kicked = False
        st["kicks"] = st.get("kicks", 0) + (1 if kicked else 0)
    try:
        import ha_client
        ha_client.set_state(
            "sensor.switchboard_trunk_health",
            status if status else "unknown",
            {"friendly_name": "Switchboard trunk registration",
             "icon": "mdi:phone-voip" if status.lower() == "registered"
                     and matched is not False else "mdi:phone-alert",
             # Whether Asterisk can match the provider's calls to this line:
             # False = it refuses them all, whatever the state says. None = not
             # read on this check.
             "inbound_matched": matched,
             # Why it is failing, in words, and whether Asterisk has another
             # attempt scheduled: None when registered, or when its log does
             # not say (see trunk_reason).
             "detail": reason.detail if reason else None,
             "retrying": reason.retrying if reason else None,
             # AMI's NextReg, when it is a real countdown. Asterisk 20 registers
             # with pjproject's automatic refresh off, for which pjproject always
             # reports 0, so this has been None on every version so far. Kept
             # because consumers may read the key.
             "next_reg_s": _positive_int(reg.get("next_reg")),
             "auto_reregister_attempts": st.get("kicks", 0),
             "last_kick_sent": kicked or None,
             # Freshness stamp. A pushed HA sensor never expires, so if the
             # WHOLE add-on dies this sensor keeps saying "Registered" forever —
             # which is exactly what happened through the 60-minute outage of
             # 2026-08-25: the PBX did not exist and trunk_health read
             # "Registered" for the entire hour, with no 'unavailable' and no
             # gap marker. rollup_is_stale() in devhealth covers one poller
             # dying while another survives to notice; nothing INSIDE the add-on
             # can cover the add-on itself being gone. Only a consumer comparing
             # this stamp against now can, so publish it on every sensor a human
             # or automation actually trusts.
             "measured_at": _now_iso(),
             "poll_interval_s": _poll_interval()})
    except Exception:
        pass
    event = trunk_transition(status, st, settled, matched)
    if event:
        _trunk_event(event, status, st, alerts_on, kicked, reason)
    return status or "unknown"


def _load_options() -> dict:
    # Post-overlay snapshot first, then the raw options as a fallback so a
    # missing snapshot degrades to the saved config rather than to {}.
    for path in (OPTIONS_PATH, "/data/options.json"):
        try:
            with open(path) as f:
                d = json.load(f)
            if isinstance(d, dict) and d:
                return d
        except Exception:
            continue
    return {}


def _append_history(phones: list) -> None:
    rec = {"ts": int(time.time()),
           "phones": {p["ext"]: {"rtt_ms": p["rtt_ms"], "reachable": p["reachable"],
                                 "registered": p["registered"], "status": p["status"]}
                      for p in phones}}
    # Rewrite ATOMICALLY (temp file + os.replace), the same idiom
    # switchboard-callqos.append_record() uses on its ledger. This function used
    # to truncate STATE_PATH in place and rewrite ~1.6 MB every poll: a crash,
    # a full disk, or a container stop landing inside that window would leave a
    # half-written file, and a read error midway silently dropped every record
    # it had not reached yet. os.replace() is atomic on the same filesystem, so
    # a reader sees either the old file or the new one, never a partial one.
    #
    # ★ /data/state IS WRITABLE BY THE ASTERISK USER, and this runs as root.
    # The directory is theirs and not sticky, so any name in it can be swapped
    # for a symlink at any moment. Two steps here went through the name:
    #   * the read. A link planted in place of the ledger had root copy its
    #     target's lines (/data/options.json, say) into the new ledger, which
    #     the asterisk group reads. It is now read through a no-follow fd on a
    #     regular file, so a link reads as no history, and the replace below
    #     puts a regular file back in its place.
    #   * the chmod, which ran by name AFTER the replace: a link swapped into
    #     the ledger's place in between took the chmod onto its target. The
    #     mode is now set on the temporary file's fd, before anyone can see it.
    try:
        d = os.path.dirname(STATE_PATH) or "."
        os.makedirs(d, exist_ok=True)
        lines = []
        try:
            with os.fdopen(_open_no_follow(STATE_PATH, os.O_RDONLY)) as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except OSError:
            lines = []
        lines.append(json.dumps(rec, separators=(",", ":")))
        lines = lines[-MAX_RECORDS:]
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".linkhealth-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                try:
                    # mkstemp creates 0600 owned by THIS process (root), and
                    # os.replace keeps the TEMP file's mode/owner — not the
                    # destination's. v0.52.0 copied callqos's atomic idiom but
                    # dropped this chmod, silently turning an asterisk-readable
                    # ledger into 0600 root-only. /data/state is the asterisk-owned
                    # directory (setgid) precisely so non-root components can read.
                    # 0640, NOT the 0664 the sibling ledger uses — the requirements
                    # genuinely differ. callqos.jsonl is WRITTEN by asterisk-user
                    # AGIs, so it needs group write; THIS ledger has exactly one
                    # writer (rtpmon, as root) and only ever needs to be READ by
                    # group asterisk. So root writes, group reads, world gets
                    # nothing. CodeQL flagged both the world bit and the group-write
                    # bit (py/overly-permissive-file, sev 7.8) and was right twice.
                    os.fchmod(f.fileno(), 0o640)
                except OSError:
                    pass
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, STATE_PATH)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass


def _poll_interval() -> int:
    try:
        return max(30, int(os.environ.get("LINK_HEALTH_INTERVAL", "300") or "300"))
    except ValueError:
        return 300


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# The forensic Asterisk log carries every endpoint reachability TRANSITION at
# VERBOSE level, e.g.
#   [Sep  1 01:00:49] VERBOSE[308] res_pjsip/pjsip_configuration.c: Endpoint 16 is now Unreachable
# (since v0.107.0 the stamp reads `[2026-10-01 01:00:17.289 -0700]`; the reader
# keys on the message, never on the date, so either form counts the same).
#
# ★ v0.94.7 — READS THE PRIVATE LOG, NOT THE SHARED ONE. These transitions are
# VERBOSE-class, and so is the full dialplan trace, which quotes dialled and
# calling numbers verbatim. Asterisk's per-channel level specifier does NOT
# separate them: /data carried `verbose(2)` from v0.84.0 and still logged 208
# `pbx.c: Executing` lines on 2026-09-09, so a cap cannot be the answer. The
# only way to keep telephone numbers out of the world-readable /share copy is to
# stop sending `verbose` there at all — which means this reader has to come here
# instead. It runs as root inside the container, where /data is readable; /data
# is add-on-private (container shell blocked, backups encrypted, add-on API 403).
ENDPOINT_LOG_PATH = os.environ.get("SWITCHBOARD_ASTERISK_LOG",
                                   "/data/state/asterisk.log")

# Extensions that have EVER been seen registered. Durable, because "has this AOR
# ever registered?" is a fact about the plant, not about this process -- see the
# long note in summarize(). Grows only; an extension removed from the `rooms`
# option simply stops appearing in `phones` and drops out of every set derived
# from it, so a decommissioned phone does not linger.
EVER_REGISTERED_PATH = os.environ.get("SWITCHBOARD_EVER_REGISTERED",
                                      "/data/state/ever-registered.json")


# The JSON state files here are a few hundred bytes. Anything past this is not
# one of them, and is not read at all.
STATE_JSON_MAX_BYTES = 64 * 1024


def _read_state_json(path: str):
    """The JSON value in the small state file at `path`. Raises OSError (absent;
    a link, a FIFO or a directory; past STATE_JSON_MAX_BYTES), ValueError (not
    UTF-8 JSON) or RecursionError (nested too deep to parse).

    /data/state is writable by the asterisk user, and this runs as root. By
    name, open() followed a link, blocked on a FIFO (the poller stopped at its
    start) and read a file of any size whole (a large or sparse one raised
    MemoryError). The fd is no-follow on a regular file (see _open_no_follow),
    and at most one byte past the bound is read."""
    with os.fdopen(_open_no_follow(path, os.O_RDONLY), "rb") as fh:
        raw = fh.read(STATE_JSON_MAX_BYTES + 1)
    if len(raw) > STATE_JSON_MAX_BYTES:
        raise OSError(f"{path}: larger than {STATE_JSON_MAX_BYTES} bytes")
    return json.loads(raw.decode("utf-8"))


def load_ever_registered(path: str = None) -> set:
    """The durable set, or an empty one. Never raises: a missing or corrupt file
    must degrade to the old per-process reading, not stop the poller.

    Read by _read_state_json: a link, a FIFO, a directory or an oversized file
    at the name reads as no set, and the next save puts a regular file back. A
    file nested too deep to parse raised RecursionError out of this, and an
    `exts` that is not a list (a number, null, true) raised TypeError, both at
    rtpmon's start, where nothing catches them: s6 restarted it into the same
    file, and the only rewrite is in the loop it never reached."""
    try:
        data = _read_state_json(path or EVER_REGISTERED_PATH)
    except (OSError, ValueError, RecursionError):
        return set()
    exts = data.get("exts") if isinstance(data, dict) else None
    return {str(e) for e in exts} if isinstance(exts, list) else set()


def save_ever_registered(exts: set, path: str = None) -> bool:
    """Write the set. Returns True only if it reached the disk — a silent
    failure here would quietly restore the defect this file exists to fix.

    /data/state is writable by the asterisk user and this runs as root. The
    temporary file was the fixed name `<file>.tmp`, opened with open(): a link
    planted at that name sent root's write (a truncation, then this JSON) to
    wherever it pointed, and os.replace then put the link in the set's place.
    mkstemp now creates a new name, exclusively, as save_outage_state does.
    mkstemp's 0600 is kept: rtpmon, running as root, is the file's only reader.
    A save that fails leaves no temporary file behind."""
    target = path or EVER_REGISTERED_PATH
    try:
        d = os.path.dirname(target) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".ever-registered-", suffix=".tmp")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"exts": sorted(exts)}, fh)
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:                            # already gone: removed by another
            pass
        return False


# The fleet-outage alert's latch, durable for the same reason. It lived only in
# run()'s memory, so an add-on restart during an outage lost it: the 'up' that
# closes the alert could never fire, and an outage still in progress raised
# 'down' a second time once warm-up was over. With the phone push (v0.119.0)
# that second 'down' would sound. Written on each 'down' and 'up', muted or not.
#
# ★ THE LATCH SAYS WHETHER THE 'DOWN' WAS SHOWN. Its first version wrote
# `alerted` alone, on the transition, so a restart trusted a 'down' nobody had
# received: one raised with link_health_alerts off (turning them on takes a
# restart), or one Home Assistant refused whose retry, kept in memory, died with
# the process. That outage was then never announced, and its recovery was.
# `announced` is true only when the card was accepted or the push delivered;
# a latch without it is not "already out", and the 'down' is raised again once
# the restarted process has two settled outage cycles. A refused card that
# notify_retry posts on a later cycle has been shown from then, and run()
# rewrites the latch to say so (_card_status): left unannounced, a
# restart raised and pushed that 'down' a second time, or, with the phones
# back, never sent the recovery that closes the card.
#
# ★ NOR IS ONE SENT AND NEVER CONFIRMED FORGOTTEN (v0.130.6). A post that got
# no answer may have landed (v0.130.5), so a 'down' whose card or push went
# unanswered is not "shown", yet its card may be in the drawer. Forgotten at
# a restart like a refused one, it left a card that had landed saying the
# phones were unreachable after they all came back. The latch lists each
# channel on which such a 'down' may have reached the reader (`unconfirmed`):
# a post there got no answer, or, for the card, an earlier outage card was
# shown or may have been and no 'up' card has been accepted since (card_out
# in run()). Restored, that 'down' is raised again if the phones are still
# down, and closed on those channels if they are back (outage_transition).
#
# ★ NOR WHICH CHANNEL SHOWED IT (v0.130.7). A latch saved as shown did not
# say whether the card or the push had, so a restart took it for both: a
# "phones back" push followed a "phones down" push that was refused, and a
# card that never landed counted as one the next 'down' might leave in the
# drawer. A shown latch lists the channels the 'down' may be out on (`out`)
# when that is fewer than both; one without the list, as earlier versions
# wrote it, counts as both.
#
# ★ NOR A CLOSE THAT HAS NOT LANDED (v0.130.7). The latch was cleared when
# the 'up' fired, whatever became of its card, so an 'up' card refused or
# unanswered and lost with the process, given up on by notify_retry after
# its hour, or not sent while link_health_alerts was off, left the outage
# card in the drawer for good. While an outage card may be in the drawer
# (card_out in run()) and no 'up' card has been accepted, the close is owed:
# its card is kept for up to OUTAGE_STATE_MAX_AGE_S after the clear, and the
# cleared latch carries it (`owed`: when it cleared, whether the 'down' was
# shown, the boot). A restarted process posts it in the past tense
# (_notify_outage_closed), once alerts are on.
#
# ★ THE LATCH IS WRITTEN BEFORE EACH POST AS WELL AS AFTER IT (v0.130.9). It
# was written once the card and the push had been answered, up to 10 s with a
# Home Assistant that does not answer, and an add-on stopped in between (an
# update, a restart, a crash) left a latch that did not know of them. A 'down'
# card that had landed stayed up if the phones were back by the next start. An
# 'up' that had landed left the latch alerted, so an outage that began before
# the restarted process had seen the phones clear was held as one already
# announced. So first the latch says what may be true during the post, then
# what became of it. A 'down' is not shown, and unconfirmed on each channel
# about to be used. A retry of its card adds the card to the channels it may
# be out on: unconfirmed ones, or those of a 'down' its push already showed.
# An 'up' that ends a 'down' shown is cleared, its close owed while the post is
# out, even if only the push showed the 'down'. Stopped inside that 'up', the
# late close replaces its card and its push may be lost: a push is never sent
# late. An 'up' that ends a 'down' not shown is not written ahead: that latch
# holds no later 'down' back, and the 'up' is sent again on the channels it
# lists (none for a 'down' refused on every post, which left nothing to close).
#
# ★ AND A SAVE THAT FAILS IS TRIED AGAIN (v0.130.9). It was tried once. A disk
# full or read-only for a moment as a 'down' was shown left no latch to close
# its card with after a restart; as an 'up' was, one that said the 'down' was
# still out, so an outage that began before a restarted process had seen the
# phones clear was held as one already announced. run() keeps the latest save that failed (`unsaved`) and tries it every cycle.
#
# ★ NOR IS ONE RAISED BEFORE A HOST REBOOT (v0.119.1). Home Assistant Core
# keeps persistent notifications in memory and restarts with the host, so a
# host reboot empties the drawer. Restored, the latch took a fleet still down
# for an alert already out: no card and no push while every phone was down. A
# fleet already back got a recovery for a card nobody held. The kernel's boot
# id (a container shares the host kernel's) is saved with the latch, and one
# from another boot is not trusted, so the 'down' is raised again once the
# restarted process has two settled outage samples. Where the boot id cannot
# be read, now or when the latch was saved (a v0.119.0 file has none), a
# reboot cannot be told from an add-on restart, and the latch is judged as
# before. devhealth keeps its alert latches the same way.
#
# ★ BUT ONE MORE THAN 7 DAYS OLD IS NOT FORGOTTEN (v0.130.10). It was, so that
# it held no new 'down' back. Correcting an option that kept the phones off (a
# room's secret or extension) takes a restart, so the first start after the 7
# days can be the one that finds them back: nothing closed the card, and it
# could stay until it was dismissed or Home Assistant restarted. Raised on
# this very boot, such an alert is now restored as an unconfirmed one is,
# holding nothing back, on the channels it may be out on: two settled clear
# samples close it, and an outage still there is raised again over its own
# card. One that was shown is closed as any shown one is: no note on its card,
# and a "phones back" push if its 'down' push may be out (this process's own
# samples found the phones back, so that push is not late). From another boot,
# or where either boot id is unknown, it is ignored as before: the drawer may
# have been emptied since.
#
# ★ AND NO VALUE IN THE FILE CAN STOP THE LOOP. /data/state is
# writable by the asterisk user, and this runs as root. A 'down' time too large
# for a float, or a file nested too deep to parse, raised out of the load and
# killed rtpmon at every start; one of infinity, NaN or later than now passed
# the age check and held an outage unannounced. The save never writes through a
# name planted in the directory (see save_outage_state), and the read never
# reads through one: a link, a FIFO or a file past STATE_JSON_MAX_BYTES reads
# as no latch (see _read_state_json), as at rtpmon's other reads from
# /data/state.
OUTAGE_STATE_PATH = os.environ.get("SWITCHBOARD_LINK_OUTAGE",
                                   "/data/state/link-outage.json")
# A latch older than this holds nothing back: an alert raised a week ago is not
# "already out" in any sense a reader would recognise, and holding it would
# suppress a new 'down' indefinitely. Its card can still be up (see the notes
# above).
OUTAGE_STATE_MAX_AGE_S = 7 * 86400
# A close owed past its window is given up on at a start, with a dated line,
# only when it cleared within this long: within a year, a day and month name
# one date, and a time far back (a corrupt file) is not passed to localtime.
OWED_AGED_MAX_S = 365 * 86400
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def read_boot_id(path: str | None = None) -> str | None:
    """The host's boot id (BOOT_ID_PATH; a container shares the host kernel's),
    or None when it cannot be read. Never raises. The same read as devhealth's
    read_boot_id: the two pollers share no module for such helpers."""
    try:
        with open(path or BOOT_ID_PATH, encoding="ascii") as fh:
            return fh.read().strip() or None
    except (OSError, ValueError):
        return None


# The channels an outage alert goes out on (_notify_outage).
OUTAGE_CHANNELS = ("card", "push")


def load_outage_alerted(path: str = None, now: float | None = None,
                        boot: str | None = None) -> bool:
    """True when the outage alert a previous process raised is still out: the
    file says alerted AND announced (the 'down' was shown), with a 'down' time
    between OUTAGE_STATE_MAX_AGE_S ago and `now`, raised on host boot `boot`
    (the current one; None, or none saved: not compared). Never raises; a
    missing or corrupt file reads as not alerted, and so does one whose 'down'
    was never shown. A latch ignored for its time or its boot is logged, with
    no value. See load_outage_latch for a 'down' not shown that may have
    reached the reader."""
    return load_outage_latch(path, now, boot)[0]


def load_outage_latch(path: str = None, now: float | None = None,
                      boot: str | None = None) -> tuple[bool, list[str]]:
    """(alerted, unconfirmed) for the saved latch, judged as load_outage_alerted
    says: (True, []) for a 'down' that was shown; (False, channels) for one
    that was not, but may have reached the reader on `channels` ("card",
    "push"; v0.130.6: restored as st["unconfirmed_out"], see
    outage_transition), and for one more than 7 days old raised on boot `boot`
    (v0.130.10); (False, []) otherwise. Never raises. The first two
    fields of load_outage_record."""
    rec = load_outage_record(path, now, boot)
    return rec["alerted"], rec["unconfirmed"]


def _real(v) -> bool:
    """A finite number: not a bool, a string, NaN, an infinity, nor an integer
    too large for a float."""
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


# An extension as a close owed may name it (`down`): what AMI reports, never text.
_EXT_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
# ...and at most this many characters of them joined, so the late close's card
# keeps its last sentence even when notify_retry posts it on a later day: 500
# characters, less its longest note ("Sent late: written at ...", 98), less
# the close's own text with two-digit days and the not-recorded note (205),
# leaves 197. A longer list is not saved: the close then says only that
# enough phones came back, which is true of any list.
_OWED_DOWN_CHARS = 190


def _down_fits(down) -> bool:
    """`down` is a list of extensions a close owed can name in full."""
    return (isinstance(down, list)
            and all(isinstance(e, str) and _EXT_RE.fullmatch(e) for e in down)
            and len(", ".join(down)) <= _OWED_DOWN_CHARS)


def _owed_trusted(owed, now: float, max_age: float = OUTAGE_STATE_MAX_AGE_S) -> dict | None:
    """A saved close owed, normalised, or None when it is not one: a finite
    clear time between `max_age` ago and `now` (dated when the 'up' fired,
    never later), whether the 'down' was shown (a bool), a boot id or none.
    `down`, the phones the 'up' saw still down, is kept only as a list of
    extensions; anything else is no list (the close then names none).
    Unknown keys are ignored. Never raises."""
    if not isinstance(owed, dict):
        return None
    cleared, unconfirmed, b = owed.get("cleared"), owed.get("unconfirmed", False), owed.get("boot")
    if not (_real(cleared) and 0 <= now - cleared <= max_age
            and isinstance(unconfirmed, bool) and (b is None or isinstance(b, str))):
        return None
    down = owed.get("down")
    if not _down_fits(down):
        down = None
    return {"cleared": float(cleared), "unconfirmed": unconfirmed, "boot": b,
            "down": None if down is None else list(down)}


def load_outage_record(path: str = None, now: float | None = None,
                       boot: str | None = None, what: str = "fleet-outage",
                       channels: tuple = OUTAGE_CHANNELS) -> dict:
    """The saved latch, judged as load_outage_alerted says, in ONE read
    (`what` names the alert in its lines and `channels` are those it goes out
    on: the outside line's latch is read here too, see _trunk_restore):
    {"alerted", "unconfirmed" (as load_outage_latch), "out" (the channels a
    'down' shown may be out on: all unless the latch lists fewer, v0.130.7),
    "shown" (the latch says the 'down' was shown), "down_at" (its 'down' time,
    or None), "owed" (a close owed, normalised by _owed_trusted, or None),
    "ignored" (a latch was there and is not restored, and a line says why:
    the caller writes over it, so the line is not logged at every start)}.
    Never raises. An alert more than 7 days old is not ignored if it was
    raised on this very boot (v0.130.10, see the notes above
    OUTAGE_STATE_PATH): it is not "alerted" but "unconfirmed", on the channels
    it may be out on, and "shown" tells one that was shown from one that was
    not. A malformed `out` counts as every channel, with
    one stderr line: it never costs a 'down' shown its recovery. A close owed
    is read only from a cleared latch, judged by the same boots and by the
    time it cleared; one well formed and past its window is given up on, with
    the line run() logs for one given up in-process."""
    none = {"alerted": False, "unconfirmed": [], "out": list(channels), "shown": False,
            "down_at": None, "owed": None, "ignored": False}
    ignored = {**none, "ignored": True}
    try:
        data = _read_state_json(path or OUTAGE_STATE_PATH)
    except (OSError, ValueError, RecursionError):
        return none
    if not isinstance(data, dict):
        return none
    now = time.time() if now is None else now
    if data.get("alerted") is False and "owed" in data:
        owed = _owed_trusted(data["owed"], now)
        aged = owed or _owed_trusted(data["owed"], now, max_age=OWED_AGED_MAX_S)
        if aged is None:
            sys.stderr.write(f"switchboard-rtpmon: ignoring a saved {what} close not "
                             "recorded as shown: undated, dated after now or more than a "
                             "year ago, or malformed\n")
            return ignored
        if boot is not None and aged["boot"] not in (None, boot):
            sys.stderr.write(f"switchboard-rtpmon: ignoring a saved {what} close not "
                             "recorded as shown: its alert was raised before a host "
                             "reboot, which cleared its card\n")
            return ignored
        if owed is None:
            card = "outage" if what == "fleet-outage" else "outside line"
            sys.stderr.write(f"switchboard-rtpmon: {_owed_given_up(aged, what, card)}\n")
            return ignored
        return {**none, "owed": owed}
    if data.get("alerted") is not True:
        return none
    unconfirmed: list[str] = []
    if data.get("announced") is not True:
        raw = data.get("unconfirmed")
        if not (isinstance(raw, list) and raw
                and all(isinstance(c, str) and c in channels for c in raw)):
            return none
        unconfirmed = sorted(set(raw))
    try:
        down_at = float(data.get("down_at"))
    except (TypeError, ValueError, OverflowError):
        down_at = None
    saved_boot = data.get("boot")
    aged = (_real(down_at) and now - down_at > OUTAGE_STATE_MAX_AGE_S
            and boot is not None and saved_boot == boot)
    # NaN and the infinities fail the range too.
    if not aged and (down_at is None or not 0 <= now - down_at <= OUTAGE_STATE_MAX_AGE_S):
        sys.stderr.write(f"switchboard-rtpmon: ignoring a saved {what} alert "
                         "with no 'down' time, one after now or one more than 7 days old\n")
        return ignored
    if not (saved_boot is None or isinstance(saved_boot, str)):
        sys.stderr.write(f"switchboard-rtpmon: ignoring a saved {what} alert "
                         "with a malformed boot id\n")
        return ignored
    if boot is not None and saved_boot not in (None, boot):
        sys.stderr.write(f"switchboard-rtpmon: ignoring a saved {what} alert raised "
                         "before a host reboot, which cleared its card\n")
        return ignored
    out = list(channels)
    if not unconfirmed and "out" in data and len(channels) > 1:
        raw = data["out"]
        if (isinstance(raw, list) and raw
                and all(isinstance(c, str) and c in channels for c in raw)):
            out = sorted(set(raw))
        else:
            sys.stderr.write(f"switchboard-rtpmon: the saved {what} alert lists its "
                             "channels malformed; counted as out on both\n")
    shown = not unconfirmed
    return {"alerted": shown and not aged, "unconfirmed": out if shown and aged else unconfirmed,
            "out": out, "shown": shown, "down_at": down_at, "owed": None, "ignored": False}


def _owed_given_up(owed: dict, what: str = "fleet-outage", card: str = "outage") -> str:
    """The line for a close owed that is no longer posted: not accepted by the
    end of its window (OUTAGE_STATE_MAX_AGE_S after the clear), or pushed out
    of notify_retry's full queue. The alert's card may still be up."""
    return (f"the {what} close owed since {_dated(owed['cleared'])} is not recorded "
            f"as shown; it is no longer posted, and the {card} card may still be in Home "
            "Assistant's notifications")


def _save_failed(what: str) -> str:
    """The line for a latch that could not be saved, logged once until a save
    succeeds."""
    return (f"switchboard-rtpmon: could not save the {what} alert's state; trying again "
            "each cycle\n")


def save_outage_state(alerted: bool, at: float, path: str = None,
                      announced: bool = False, boot: str | None = None,
                      unconfirmed: list[str] | None = None,
                      out: list[str] | None = None, owed: dict | None = None) -> bool:
    """Write the latch, atomically. Returns True only if it reached the disk.
    `announced`: the 'down' was shown (see _notify_outage), and `boot`: the
    host boot it was raised on (None: unknown); both are recorded only with
    `alerted`. v0.119.0 reads the file and ignores `boot`. `unconfirmed`: the
    channels on which a 'down' not shown may have reached the reader
    (v0.130.6; see the latch notes above OUTAGE_STATE_PATH), recorded only for
    such a 'down', so every other latch is written as before. `out` (v0.130.7):
    the channels a 'down' shown may be out on, recorded only when fewer than
    both. `owed`: a close owed ({"cleared", "unconfirmed", "down"}), recorded
    only on a cleared latch, with `boot`. A value that cannot be written (a time too
    large for an integer, or not a number) is a save that fails, before any
    temporary file is made.

    /data/state is writable by the asterisk user and this runs as root, so the
    temporary file is never a fixed name a link could be planted at: mkstemp
    creates a new one, exclusively, as _append_history does. mkstemp's 0600
    is kept: rtpmon, running as root, is the file's only reader. A save that
    fails leaves no temporary file behind."""
    target = path or OUTAGE_STATE_PATH
    try:
        rec = {"alerted": bool(alerted),
               "down_at": int(at) if alerted else None,
               "announced": bool(alerted and announced),
               "boot": boot if alerted else None}
        channels = sorted({c for c in unconfirmed or () if c in OUTAGE_CHANNELS})
        if alerted and not announced and channels:
            rec["unconfirmed"] = channels
        shown_on = sorted({c for c in out or () if c in OUTAGE_CHANNELS})
        if alerted and announced and shown_on and len(shown_on) < len(OUTAGE_CHANNELS):
            rec["out"] = shown_on
        if not alerted and owed:
            rec["owed"] = {"cleared": int(owed["cleared"]),
                           "unconfirmed": owed.get("unconfirmed") is True, "boot": boot}
            down = owed.get("down")
            if isinstance(down, list) and _down_fits([str(e) for e in down]):
                rec["owed"]["down"] = [str(e) for e in down]
        payload = json.dumps(rec)
    except (TypeError, ValueError, OverflowError, KeyError):
        return False
    try:
        d = os.path.dirname(target) or "."
        os.makedirs(d, exist_ok=True)
        stem = os.path.splitext(os.path.basename(target))[0]
        fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{stem}-", suffix=".tmp")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:                            # already gone: removed by another
            pass
        return False


_TRANSITION_RE = re.compile(r"Endpoint (\S+) is now (Unreachable|Reachable)")
# Bound a single read so a huge backlog cannot balloon the poller's memory.
_TRANSITION_MAX_READ = 512 * 1024
# Byte watermark, PER PROCESS. Starts at the file's CURRENT size so a fresh
# process does not replay history as if it just happened. The restart itself is
# visible as the row with `since_prev_s: null` and `poller_started: true` (not
# necessarily `reachable: null`: whether AMI answers that first cycle is a race).
# The cost is a blind gap: anything logged between the old process's last row and
# the new one's first cycle is never harvested. On 2026-10-14 the outside line's
# boot-time "is now Reachable" fell into that gap on one of two restarts. The
# forensic log still holds it.
_transition_offset = None


def endpoint_transitions() -> list:
    """Reachability transitions Asterisk logged SINCE THE LAST CALL.

    A 300 s poll cannot see an outage that begins and ends between two samples.
    That is not hypothetical: on 2026-09-01 all eight wired extensions went
    Unreachable 01:00:07 -> 01:02:06 MST, and the heartbeat records at 07:58:47Z
    and 08:03:47Z bracket it reading `reachable: 9` on BOTH sides. The surface
    built to catch exactly that published an unbroken all-clear across it.

    Poller liveness is not fleet coverage -- a 300 s point-sample has a duty
    cycle near 0.3%. But Asterisk WROTE every transition down as it happened, so
    the poller does not need to have been awake; it only needs to read what it
    slept through. A byte watermark over the forensic log turns 299 seconds of
    blindness per cycle into a complete record, without an AMI event
    subscription or any change to how often anything is polled.

    Complete WITHIN ONE PROCESS. The first call of a process only sets the
    watermark, so the first heartbeat row after a restart starts fresh (see
    _transition_offset). And a transition is a log line, not an outage: with
    `remove_existing = yes` a phone re-registering from a new contact logs
    "Unreachable" and then "Reachable" a few milliseconds apart (2 ms and 8 ms
    for ext 19 on 2026-10-14) while the old contact is swapped out. An entry
    carries no time, so that pair reads exactly like a real drop of up to one
    interval; the forensic log has the timestamps.

    Best-effort: any error yields [] and the poll continues."""
    global _transition_offset
    try:
        size = os.path.getsize(ENDPOINT_LOG_PATH)
    except OSError:
        return []
    if _transition_offset is None:          # first cycle: start at "now"
        _transition_offset = size
        return []
    if size < _transition_offset:           # log was trimmed at its cap
        _transition_offset = 0
    if size == _transition_offset:
        return []
    start = max(_transition_offset, size - _TRANSITION_MAX_READ)
    try:
        # No-follow on a regular file (see _open_no_follow): the log is in
        # /data/state, and a FIFO swapped in after the size check above
        # blocked this open, and with it the whole poll loop. The read is
        # bounded too: the size above was taken by name, before the open, and a
        # file grown or swapped since was read to its end (a large or sparse
        # one raised MemoryError, which nothing here or in run() catches).
        # Read as bytes and decoded after: in text mode read(n) counts
        # characters, so the cap let up to four times as many bytes through,
        # and `start` above already counts this constant in bytes.
        with os.fdopen(_open_no_follow(ENDPOINT_LOG_PATH, os.O_RDONLY), "rb") as fh:
            fh.seek(start)
            chunk = fh.read(_TRANSITION_MAX_READ).decode("utf-8", errors="replace")
    except OSError:
        return []
    _transition_offset = size
    out = []
    for line in chunk.splitlines():
        m = _TRANSITION_RE.search(line)
        if m:
            out.append({"ext": m.group(1), "state": m.group(2)})
    return out


HEARTBEAT_PATH = os.environ.get("SWITCHBOARD_HEARTBEAT",
                                "/share/switchboard/heartbeat.jsonl")
HEARTBEAT_MAX_BYTES = 4 * 1024 * 1024


def _open_no_follow(path: str, flags: int) -> int:
    """An fd for the REGULAR file at `path`, never through a symlink. Raises OSError.

    ★ A LEDGER IN A DIRECTORY OTHERS CAN WRITE (2026-09-14). /share/switchboard
    is owned by `asterisk` and group-writable, and whatever can write the shared
    folder from the host can add entries to it as well. This poller runs as
    root, and appends and trims heartbeat.jsonl there every cycle. /data/state
    is the same: owned by `asterisk`, group-writable and not sticky, so the
    link-health ledger and the ever-registered set are read through this too.

    By name, an append, a trim or a chmod follows a symlink planted in place of
    the ledger and lands on its target. O_NOFOLLOW makes a link fail to open;
    the fstat refuses a FIFO, a device or a directory; O_NONBLOCK keeps a planted
    FIFO from hanging the open. Everything after goes through the fd, so a name
    swapped after the check cannot redirect it. switchboard-config's
    open_share_file() applies the same rule to the boot pass.
    """
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o664)  # intentional: root services AND the asterisk-user AGIs share these ledgers; group write, never world
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _rotate_tail(path: str, max_bytes: int, keep_frac: float = 0.5) -> None:
    """Trim an append-only ledger to its newest records. Best-effort.

    v0.77.0 — this used to be `open(path, "w")` followed by `pass`, which
    truncates the file to ZERO BYTES. The comment above it read "Truncating keeps
    the newest records, which are the ones a reader wants" — the exact opposite
    of what the code did. At the cap the entire forensic history disappeared, and
    silently: an empty ledger and a quiet system look identical, which is the
    failure mode this whole file exists to prevent.

    Keeps the last `keep_frac` of the cap, cut at a line boundary so the first
    surviving record is not half a JSON object. Rewrites in place rather than
    renaming, so a reader holding the path keeps reading the same inode.

    ★ BY FD, NEVER THROUGH A SYMLINK (2026-09-14). This opened the path twice by
    name, and both opens follow a link: a link planted in place of the ledger
    turned the trim into a rewrite of whatever it pointed at. See
    _open_no_follow(). The bytes it leaves are unchanged, and
    test_ledger_rotation still holds every copy to the same output.
    """
    try:
        fd = _open_no_follow(path, os.O_RDWR)
    except OSError:
        return                            # absent, a link, or not a file: nothing to trim
    try:
        with os.fdopen(fd, "r+b") as fh:
            if os.fstat(fh.fileno()).st_size <= max_bytes:
                return
            keep = max(1, int(max_bytes * keep_frac))
            fh.seek(-keep, os.SEEK_END)
            tail = fh.read()
            # Everything before the first newline is half a record. Drop it: a
            # reader must never have to guess whether the first line is complete.
            nl = tail.find(b"\n")
            tail = tail[nl + 1:] if nl != -1 else b""
            # Written first and cut after, so the file is never empty.
            fh.seek(0)
            fh.write(tail)
            fh.truncate()
    except OSError:
        pass                              # a trim must never break the write


_last_heartbeat_mono: float | None = None


def _heartbeat(summ: dict | None, trunk_status: str | None,
               wired_down: list | None = None, settled: bool = True,
               first: bool = False,
               transitions: list | None = None,
               next_sleep_s: int | None = None) -> None:
    """Append one liveness record to /share, readable from OUTSIDE the container.

    Two problems, one file.

    (1) The forensic log cannot tell idle from dead. It went 19 h 42 m with no
    entry on 2026-08-30/31 while the PBX was perfectly healthy -- steady-state
    contact refreshes do not log, only initial registration does, so a quiet
    system and a wedged Asterisk produce byte-identical output: none. Reading
    that log alone, those two cases are indistinguishable.

    (2) The outside line had no timestamped health history on ANY surface. Its
    state lived only in a pushed HA sensor, which has no history a log reader can
    consult and which freezes at its last value if the add-on dies. The trunk is
    the outside line. (It is not the emergency path: 911 and 933 are answered by
    a spoken notice whether or not a trunk is configured.)

    A dated record every poll cycle fixes both: silence in THIS file means the
    poller stopped, and the trunk's state is on the record with a timestamp. It
    lives beside the forensic log precisely because /data cannot be read.

    Best-effort throughout -- a liveness record must never break the poll that
    produces it."""
    # v0.72.0 — the record now describes THE CYCLE IT RAN IN, not a configured
    # constant. `interval_s` used to report the steady-state poll interval on
    # every row including warm-up ones, where the loop actually sleeps
    # WARMUP_DELAY. A reader reconstructing a timeline from this file was told
    # 300 s while the rows were 15 s apart, which is how restart convergence
    # reads as an outage.
    global _last_heartbeat_mono
    now_mono = time.monotonic()
    rec = {
        "ts": _now_iso(),
        "poller": "rtpmon",
        "interval_s": WARMUP_DELAY if not settled else _poll_interval(),
        "settled": bool(settled),
        "phase": "steady" if settled else "warmup",
        # Measured, not assumed. `interval_s` is what the loop INTENDS; this is
        # what actually elapsed, from the monotonic clock so a wall-clock step
        # (NTP, DST) cannot produce a negative gap. None on the first record of
        # a process, which is itself the signal that the poller restarted.
        "since_prev_s": (None if _last_heartbeat_mono is None
                         else round(now_mono - _last_heartbeat_mono)),
        # ★ The sleep that FOLLOWS this row, as the loop is about to take it.
        # `interval_s`/`settled`/`phase` describe the cycle this row ran in, so
        # the row that ends warm-up says `interval_s: 15, settled: false` and is
        # followed by a full-interval gap that nothing announced: 51 of 51
        # warm-up-to-steady transitions in the 2026-09-14 capture read that way,
        # and an auditor's first pass took the 300 s hole for a missed cycle.
        # Always present; null only for a direct caller that did not say.
        "next_sleep_s": next_sleep_s,
        "trunk": trunk_status or "unknown",
    }
    _last_heartbeat_mono = now_mono
    if first:
        # The poller's OWN first cycle, so a reader no longer has to join
        # timestamps by hand to tell convergence from a fault. Often, not always,
        # the row that carries `ami: unreachable` after a restart: whether AMI
        # answers this first poll is a race (on 2026-10-14 one restart's first
        # cycle reached it and the next restart's did not).
        rec["poller_started"] = True
    if summ:
        # Key names must match summarize() EXACTLY. The first shipped version of
        # this used "expected" and "worst_rtt", neither of which summarize()
        # produces, so both fields wrote null on every cycle -- and the unit test
        # passed a hand-made dict with the same wrong keys, so it confirmed the
        # mistake instead of catching it. The live file exposed it in one cycle.
        rec["reachable"] = summ.get("reachable")
        # BOTH denominators, permanently. `expected` is what a human should read
        # ("9 of 9"); `total` is every configured room. A reader needs both to
        # tell a converging fleet from a healthy one, so neither may be dropped
        # as a cleanup.
        rec["expected"] = summ.get("expected")
        rec["total"] = summ.get("total")
        # v0.72.0 — EVERY endpoint counted as down, not just the wired ones.
        # `wired_down` below omits the cordless, so the four 8/10 rows in the
        # live file carried `wired_down: []` and named nothing at all: the record
        # said one phone was missing and refused to say which.
        # Phones that SHOULD be up and are not. Deliberately excludes the
        # never-registered ext 20 — it is absent by nature, not down, and folding
        # it in would make `reachable + down` overshoot `expected` on every
        # healthy cycle and train the reader to ignore the field.
        _never = set(summ.get("never_registered_exts") or [])
        rec["down"] = [e for e in (summ.get("unreachable_exts") or []) if e not in _never]
        if summ.get("never_registered_exts"):
            rec["never_registered"] = summ["never_registered_exts"]
        rec["worst_rtt_ms"] = summ.get("worst_rtt_ms")
        rec["worst_ext"] = summ.get("worst_ext")
        # The rollup's worst_rtt_ms is a fleet max, which on this plant is almost
        # always the WiFi cordless in power-save (~266 ms idle) and tells you
        # nothing about the eight wired ports. Carry the wired figures too.
        rec["wired_median_rtt_ms"] = summ.get("wired_median_rtt_ms")
        rec["wired_max_rtt_ms"] = summ.get("wired_max_rtt_ms")
        rec["wired_count"] = summ.get("wired_count")
    else:
        # AMI unreachable this cycle: say so rather than omitting the fields,
        # so a reader can tell "no data" from "zero phones up". `down` is null
        # for the same reason as `wired_down` below: nobody looked.
        rec["reachable"] = None
        rec["ami"] = "unreachable"
        rec["down"] = None
    # ★ v0.95.0 — ALWAYS emitted, even empty.
    #
    # This was `if wired_down:`, so the one field that names which gateway ports
    # are missing was ABSENT from 2653 of 2765 live rows. A consumer could not
    # key on it unconditionally; it had to infer meaning from a missing key, and
    # "absent" read identically to "not measured". An empty list is a positive
    # statement — nothing is down — and is worth the eighteen bytes.
    #
    # ★ ...SO IT MUST NOT BE MADE ON A CYCLE THAT MEASURED NOTHING (2026-10-14).
    # This line was `list(wired_down or [])` and run() passed `phones or []`, so
    # an AMI-down cycle wrote `wired_down: []` twice over. The first row after
    # that day's second restart read `ami: unreachable, reachable: null,
    # wired_down: []`, and the rows 15 s and 30 s later named all eight ports
    # down. The key is still on every row; it is null when nothing was
    # measured, like `reachable`, or when a direct caller (the tests) passed a
    # summary without saying. run() always passes the list, or None on a cycle
    # with no summary.
    rec["wired_down"] = list(wired_down) if summ and wired_down is not None else None
    # What Asterisk logged while this poller was asleep: every reachability
    # line since the previous row OF THIS PROCESS. The first row after a
    # restart starts fresh, and a remove_existing contact swap shows up as an
    # Unreachable/Reachable pair milliseconds apart; see endpoint_transitions().
    # A quiet cycle omits the keys, which says more than a point-sample that
    # merely found everything up at one instant.
    # Exactly ONE call per cycle: endpoint_transitions() advances a byte
    # watermark over asterisk.log, so a second call in the same cycle returns
    # nothing. run() passes the list it already harvested; a direct caller (the
    # tests) gets the old self-serve behaviour.
    trans = endpoint_transitions() if transitions is None else transitions
    if trans:
        rec["transitions"] = trans
        rec["went_unreachable"] = sorted({t["ext"] for t in trans
                                          if t["state"] == "Unreachable"})
    try:
        os.makedirs(os.path.dirname(HEARTBEAT_PATH), exist_ok=True)
        # Cap: this file is append-only and unbounded otherwise. Keep the tail.
        _rotate_tail(HEARTBEAT_PATH, HEARTBEAT_MAX_BYTES)
        # By fd, never through a symlink: root, in a directory `asterisk` can
        # write. A link fails the append and is logged below.
        with os.fdopen(_open_no_follow(HEARTBEAT_PATH,
                                       os.O_WRONLY | os.O_APPEND | os.O_CREAT),
                       "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as exc:
        sys.stderr.write(f"[switchboard-rtpmon] heartbeat: {exc}\n")


def _publish(phones: list, summ: dict) -> None:
    try:
        import ha_client
    except Exception:
        return
    for p in phones:
        eid = f"sensor.switchboard_link_{p['ext']}"
        if not p["registered"]:
            state = "offline"           # configured but de-registered (e.g. cordless asleep)
        elif p["reachable"] and p["rtt_ms"] is not None:
            state = p["rtt_ms"]         # graphable RTT
        elif p.get("pending"):
            state = "unknown"           # just registered; first qualify not back yet
        else:
            state = "unavailable"       # registered but qualify failing
        numeric = not isinstance(state, str)
        attrs = {
            "friendly_name": f"Switchboard link — {p['name']} ({p['ext']})",
            "unit_of_measurement": "ms" if numeric else None,
            "icon": "mdi:phone-in-talk" if p["reachable"] else "mdi:phone-off",
            "status": p["status"], "extension": p["ext"], "name": p["name"],
            "reachable": p["reachable"], "registered": p["registered"],
            "contact_ip": p.get("contact_ip"),  # for devhealth DHCP auto-follow
        }
        try:
            ha_client.set_state(eid, state, {k: v for k, v in attrs.items() if v is not None})
        except Exception:
            pass
    # ★ v0.119.0 — A WHOLE-FLEET OUTAGE READS `unavailable`, NOT `unknown`.
    # Both rollups fell back to 'unknown' when no RTT was measured, which is
    # also what they say for a reachable phone whose first qualify has not come
    # back yet; on 2026-11-12, with all nine phones down from 18:31:04 MST, both
    # read 'unknown' throughout. The failure is keyed on the reachable COUNT,
    # never on the RTT being None. `unavailable` is Home Assistant's own failure
    # state, and like 'unknown' it is skipped by the statistics compile. The unit
    # and the wired sensor's state_class stay the same on every cycle, so no
    # cycle changes what the recorder's statistics are keyed on.
    expected = _expected_of(summ)
    none_up = summ["reachable"] == 0 and expected > 0
    if none_up:
        health_state = "unavailable"
    elif summ["worst_rtt_ms"] is not None:
        health_state = summ["worst_rtt_ms"]
    else:
        health_state = "unknown"        # phones reachable, no RTT measured yet
    try:
        ha_client.set_state(
            "sensor.switchboard_link_health",
            health_state,
            {"friendly_name": "Switchboard link health",
             "unit_of_measurement": "ms",
             # Same conflation as the flag: keyed on `unreachable` this showed
             # "disconnected" forever, because ext 20 never registers by design.
             "icon": ("mdi:lan-disconnect" if none_up or summ["worst_rtt_is_partial"]
                      else "mdi:lan-connect"),
             "reachable": summ["reachable"], "unreachable": summ["unreachable"],
             "unreachable_exts": summ["unreachable_exts"],
             "offline": summ["offline"], "offline_exts": summ["offline_exts"],
             # Counted in `reachable` but not checked yet (NonQualified): right
             # after a restart, every phone. devhealth reads these as no reading.
             "pending_exts": summ.get("pending_exts", []),
             # The denominator a human reads, and the configured extensions that
             # have never registered (absent by nature, not down). Both are
             # already in the heartbeat; `unreachable_exts` above still lists
             # them, unchanged, for automations keyed on it.
             "expected": expected,
             "never_registered_exts": summ.get("never_registered_exts", []),
             "worst_ext": summ["worst_ext"], "total_phones": summ["total"],
             # True when any phone is missing from the sample the state was
             # computed over — see summarize(). Without this, a consumer cannot
             # tell an improving fleet from a shrinking one.
             "worst_rtt_is_partial": summ.get("worst_rtt_is_partial", False),
             # The wired fleet, apart from the cordless — see the sensor below.
             "wired_median_rtt_ms": summ.get("wired_median_rtt_ms"),
             "wired_max_rtt_ms": summ.get("wired_max_rtt_ms"),
             "wired_count": summ.get("wired_count"),
             "other_rtt_ms": summ.get("other_rtt_ms"),
             # A pushed sensor has NO expiry: if this poller dies while Home
             # Assistant stays up, every value below freezes at its last good
             # reading and the fleet reads healthy forever. Stamp each publish
             # so a consumer can tell "measured just now" from "frozen since".
             # devhealth uses this to refuse to derive gateway health from a
             # stale rollup; a template alert can use it the same way.
             "measured_at": _now_iso(),
             "poll_interval_s": _poll_interval()})
    except Exception:
        pass
    # Dedicated wired sensor. The rollup above is a fleet WORST CASE, which the
    # Wi-Fi cordless pins with its far larger latency variance — so a wired
    # gateway degrading from 2 ms to 40 ms would never move it. This is the
    # number to graph and alert on for the 8 analog ports.
    try:
        wm = summ.get("wired_median_rtt_ms")
        # No gateway port up, with ports configured that have registered: the
        # same failure state as the rollup above, keyed the same way.
        wired_none_up = (summ.get("wired_expected", 0) > 0
                         and summ.get("wired_reachable", 0) == 0)
        ha_client.set_state(
            "sensor.switchboard_wired_link_health",
            "unavailable" if wired_none_up else (wm if wm is not None else "unknown"),
            {"friendly_name": "Switchboard wired link health",
             "unit_of_measurement": "ms",
             "icon": "mdi:lan-disconnect" if wired_none_up else "mdi:lan-connect",
             "state_class": "measurement",
             "median_rtt_ms": wm,
             "max_rtt_ms": summ.get("wired_max_rtt_ms"),
             "ports_measured": summ.get("wired_count"),
             # DOCS designates THIS sensor as the one to graph and alert on, so
             # it needs the same self-describing freshness the rollup got in
             # v0.51.0 — a pushed sensor never expires, and an alert built on a
             # frozen value is worse than no alert.
             "measured_at": _now_iso(),
             "poll_interval_s": _poll_interval(),
             "excludes": "Wi-Fi cordless and any non-gateway extension"})
    except Exception:
        pass


def wired_exts(opts: dict) -> list:
    """The gateway's FXS-port extensions, from the `gateway_ports` option — the
    same list devhealth derives gateway health from. These are the WIRED phones,
    summarised apart from the Wi-Fi cordless (see summarize)."""
    raw = str(opts.get("gateway_ports", "") or "")
    return [e.strip() for e in raw.split(",") if e.strip()]


def poll_once(names: dict, wired: list | None = None,
              measured_before: set | None = None,
              ever_registered: set | None = None) -> tuple:
    """One measurement cycle. Returns (phones, summary) or (None, None) if AMI is
    down this cycle (caller just skips — no publish, no crash)."""
    import ami
    try:
        endpoints, contacts, _channels = ami.get_status_bundle()
    except Exception:
        return None, None
    if not endpoints:
        return None, None  # AMI up but no roster -> skip (don't blank the sensors)
    phones = build_phone_health(endpoints, contacts, names)
    return phones, summarize(phones, wired, measured_before, ever_registered)


def warmup_holdouts(summ: dict, wired: list | None,
                    ever_registered: set | None = None) -> list:
    """The extensions warm-up is still waiting for: every WIRED gateway port that
    is not reachable, plus every OTHER extension that has ever registered and is
    not back yet. Sorted, so a caller can log it.

    ★ THE CORDLESS HOLDS IT NOW (2026-09-14). This used to count the wired ports
    only, on the grounds that "the cordless is often asleep". That stopped being
    true: ext 19 was Reachable on all 363 steady rows of the audit window, and
    with a 120 s registration expiry it re-registers 38-53 s after Asterisk is
    ready. On the last three restarts (2026-09-12 01:57:48Z, 2026-09-13
    16:07:29Z, 2026-09-14 03:10:12Z) warm-up settled with `down: ["19"]` and
    slept 300 s. After the 09-14 one link_19 read offline for 5 m 15 s — 4 m 38 s
    of it after the phone was back, because the next sample was a full interval
    away.

    `ever_registered` is the durable set, so the never-registered softphone
    (ext 20) cannot hold warm-up open; nothing can, past WARMUP_MAX_POLLS. With
    no durable set (None or empty: a first boot) only the wired ports count,
    exactly as before."""
    if not summ:
        return []
    down = {str(e) for e in (summ.get("unreachable_exts") or [])}
    down |= {str(e) for e in (summ.get("offline_exts") or [])}
    wait_for = {str(e) for e in (wired or [])} | {str(e) for e in (ever_registered or ())}
    # ★ A phone registered but not yet qualified holds warm-up whoever it is: it
    # is plainly on its way, and settling now would leave its sensor 'unknown'
    # for a whole steady interval. WARMUP_MAX_POLLS still caps the wait.
    pending = {str(e) for e in (summ.get("pending_exts") or [])}
    return sorted((wait_for & down) | pending)


def warmup_done(settled: bool, prev_reachable: int, reachable: int, polls: int,
                holdouts: int | None = None) -> bool:
    """True once the poller should switch from the startup fast cadence to the steady
    interval. Settling on the FIRST reachable phone would freeze stragglers still
    re-registering after a restart as 'offline' for a whole interval — e.g. one GXW
    FXS port lagging its siblings. Latches once true.

    `holdouts` (how many of warmup_holdouts() are still not reachable) is the
    PRECISE gate: stay in warm-up until every one is back. The old heuristic —
    settle as soon as the reachable COUNT stops growing — mistook a plateau for
    stability: on 2026-08-11 the count sat flat at 6 across two 15 s polls while
    exts 15/17/18 were still re-registering, so the poller settled early and then
    froze that stale down-list for a full 300 s interval. devhealth reads this
    rollup, so the GXW falsely read "degraded" for ~4 minutes, twice.
    WARMUP_MAX_POLLS still caps the wait, so a genuinely dead port — or a
    cordless that really is asleep — cannot hold warm-up open forever.

    `holdouts=None` keeps the old count-plateau heuristic, for a cycle with no
    summary to check against."""
    if settled or polls >= WARMUP_MAX_POLLS:
        return True
    if holdouts is not None:
        return holdouts == 0
    return reachable > 0 and reachable <= prev_reachable


# The READABLE copy of the Asterisk log, host-mounted in /share. This process
# reads nothing from it; it keeps it clean. webui/logscrub.py says why a pass at
# boot alone was not enough.
SHARE_LOG_PATH = os.environ.get("SWITCHBOARD_SHARE_LOG", "/share/switchboard/asterisk.log")
SCRUB_ONLY_INTERVAL = 300


def _scrub_share_log(st: dict) -> None:
    """One incremental scrub pass over the readable log.

    `st` carries the byte watermark between cycles ("to") and the last problem
    reported ("problem"): a persistent failure is logged once rather than every
    cycle, and a recovery re-arms the warning. Nothing here may stop the
    link-health loop, so a scrub that raises is reported and skipped.
    """
    try:
        import logscrub
        # ★ NO `writer_stopped`. Asterisk is appending to this file while the
        # poller runs, so the pass must be the in-place, same-length one: it
        # never truncates and never writes past what it read, so an append
        # cannot be cut. v0.100.6 ran the byte-shifting rewrite here, and a line
        # appended between its size re-check and its truncate() was lost from
        # the readable copy.
        r = logscrub.scrub(SHARE_LOG_PATH, st.get("to", 0))
    except Exception as exc:  # noqa: BLE001
        problem = f"error: {exc}"
    else:
        st["to"] = r.clean_to
        problem = r.deferred
        if not r.deferred and (r.dropped or r.redacted):
            sys.stderr.write(
                f"switchboard-rtpmon: scrubbed {SHARE_LOG_PATH} in place: blanked "
                f"{r.dropped} verbose line(s), masked {r.redacted} line(s)\n")
    if problem and problem != st.get("problem"):
        sys.stderr.write(f"switchboard-rtpmon: WARN readable log not scrubbed "
                         f"({problem}); retrying next cycle\n")
    st["problem"] = problem


def run_scrub_only() -> int:
    """`link_health_enabled: false` — keep only the readable-log scrub.

    That option used to idle this service outright. The scrub rides this loop,
    so switching off a health graph would quietly have turned a privacy
    guarantee back into a boot-only one.
    """
    sys.stderr.write(f"switchboard-rtpmon: link health disabled; scrubbing the "
                     f"readable log only (every {SCRUB_ONLY_INTERVAL}s)\n")
    st = {"to": 0, "problem": ""}
    while True:
        _scrub_share_log(st)
        time.sleep(SCRUB_ONLY_INTERVAL)


def run() -> int:
    try:
        interval = int(os.environ.get("LINK_HEALTH_INTERVAL", "300") or "300")
    except ValueError:
        interval = 300
    interval = max(30, interval)  # floor: never hammer AMI
    sys.stderr.write(f"switchboard-rtpmon: idle link-health poller up (every {interval}s)\n")
    settled = False
    polls = 0
    prev_reachable = -1
    # The latch survives an add-on restart (see load_outage_alerted): a 'down'
    # already shown is not raised again, and the 'up' that closes it still
    # fires. Not a host reboot, which cleared the card: the host's boot id is
    # read once and saved with the latch.
    boot = read_boot_id()
    if boot is None:
        # Said once, so a host on which the reboot check cannot work shows it.
        sys.stderr.write("switchboard-rtpmon: the host's boot id cannot be read; a saved "
                         "outage alert up to 7 days old is restored whether or not the "
                         "host rebooted\n")
    # The latch's latest save that failed, as save_outage_state's arguments (see
    # the note on failed saves above OUTAGE_STATE_PATH): each save says all there
    # is to say, so the latest alone is tried again.
    unsaved: dict | None = None

    def _save(alerted: bool, at: float, **rec) -> None:
        nonlocal unsaved
        rec = {"alerted": alerted, "at": at, **rec}
        if save_outage_state(boot=boot, **rec):
            unsaved = None
            return
        if unsaved is None:
            sys.stderr.write(_save_failed("fleet-outage"))
        unsaved = rec
    latch = load_outage_record(boot=boot)
    if latch["ignored"]:
        _save(False, time.time())           # logged once, not at every start
    alerted, unconfirmed_out = latch["alerted"], latch["unconfirmed"]
    outage_st = {"cycles": 0, "clear": 0, "alerted": alerted}
    if unconfirmed_out:
        outage_st["unconfirmed_out"] = unconfirmed_out
        which = " and ".join("phone push" if c == "push" else c for c in unconfirmed_out)
        why = "more than 7 days ago" if latch["shown"] else f"not recorded as shown on its {which}"
        sys.stderr.write(f"switchboard-rtpmon: restored the fleet-outage alert raised before "
                         f"the restart, {why}: with link "
                         "health alerts on, it is raised again if a check finds the phones "
                         "still down and closed if one finds them back\n")
    trunk_st = _trunk_restore(boot)
    # The outage card notify_retry keeps, refused or unanswered: {"event",
    # "at" (the 'down' time), "announced" (the latch says shown)}. A kept
    # 'down' posted by a retry has been shown from then, and the latch is
    # rewritten to say so, with its original 'down' time. Until then, a retry
    # sent and not answered may have put the card in the drawer, and the
    # latch is rewritten to list the card as unconfirmed (kept_unconfirmed:
    # the channels the latch lists). A kept 'up', once posted, has replaced
    # the 'down' card.
    kept = None
    kept_unconfirmed: list[str] = []
    # ★ An outage card may be in the drawer (v0.130.6): a 'down' card was
    # accepted or sent and not answered, or a restored latch says so, and no
    # 'up' card has been accepted since. A later 'down' whose card is not
    # shown is then saved with the card unconfirmed, so a restart still
    # closes the earlier one (as _raise does in devhealth). A latch restored
    # as shown counts when it lists the card as out (`out`, v0.130.7; one
    # without the list counts as both channels).
    # ★ push_out (v0.130.7): likewise for the phone push: the latest 'down'
    # push was delivered or sent and not answered (set at each 'down'), or the
    # process stopped before what became of it was saved (v0.130.9). Its 'up'
    # push goes only then: a push is never sent late, so none is owed.
    # ★ owed (v0.130.7): an 'up' while card_out holds owes the close until its
    # card is accepted or posted by its retry, kept for up to
    # OUTAGE_STATE_MAX_AGE_S after the clear and saved with the cleared
    # latch ({"cleared", "unconfirmed": the 'down' was not shown, "down": the
    # phones the 'up' saw still down}). A new 'down' replaces the card, by id,
    # and ends it. Restored, it is posted in the past tense in the first cycle
    # (owed_due), once alerts are on, and named by a later card at its clear
    # time. Nothing retrying it (alerts off, no notify_retry), it is given up
    # on when its window ends, as notify_retry gives up on one it keeps.
    card_out = (alerted and "card" in latch["out"]) or "card" in unconfirmed_out
    push_out = (alerted and "push" in latch["out"]) or "push" in unconfirmed_out
    owed = latch["owed"]
    owed_due = bool(owed)
    card_out = card_out or owed_due
    # Whether the latest 'down' was shown, however old it is.
    down_shown = latch["shown"]

    def _out() -> list[str]:
        return [c for c, on in (("card", card_out), ("push", push_out)) if on]

    def _give_up() -> None:
        sys.stderr.write(f"switchboard-rtpmon: {_owed_given_up(owed)}\n")
    scrub_st = {"to": 0, "problem": ""}
    # Extensions this process has actually seen answer a qualify. A phone that
    # has never answered cannot have "dropped out" of the RTT sample, so it must
    # not raise worst_rtt_is_partial — see _sample_is_partial. Grows only; a
    # restart deliberately starts empty rather than trusting stale history.
    measured_before: set = set()
    # ...and the DURABLE counterpart, which survives the restart that
    # measured_before deliberately does not. See summarize().
    ever_registered: set = load_ever_registered()
    while True:
        # First, whatever Home Assistant refused on an earlier cycle, with a
        # latch that says a 'down' card about to be retried may be out (`ahead`:
        # it did not say so yet).
        ahead = kept if (kept is not None and kept["event"] == "down" and not card_out
                         and outage_st.get("alerted")) else None
        if ahead:
            _save(True, ahead["at"], announced=ahead["announced"],
                  unconfirmed=[*kept_unconfirmed, "card"], out=[*_out(), "card"])
        _trunk_before_retry(trunk_st)
        _flush_notifications()
        _trunk_after_retry(trunk_st)
        if kept is not None:
            down = kept["event"] == "down"
            if down and _card_unanswered(OUTAGE_NOTIFICATION_ID):
                was_out, card_out = card_out, True
                if (not kept["announced"] and "card" not in kept_unconfirmed
                        and outage_st.get("alerted")):
                    kept_unconfirmed = sorted(set(kept_unconfirmed) | {"card"})
                    _save(True, kept["at"], announced=False, unconfirmed=kept_unconfirmed)
                elif kept["announced"] and not was_out and outage_st.get("alerted"):
                    # Shown by its push; the card may now be out too.
                    _save(True, kept["at"], announced=True, out=_out())
            fate = _card_status(OUTAGE_NOTIFICATION_ID)
            if fate != "pending":
                # Posted (""), or given up on ("dropped": never shown).
                if fate == "":
                    card_out = down
                    if down and outage_st.get("alerted"):
                        down_shown = True
                        _save(True, kept["at"], announced=True, out=_out())
                    elif not down and owed:
                        owed = None             # the close landed
                        _save(False, time.time())
                elif not down and owed:
                    _give_up()                  # kept past its window
                    owed = None
                    _save(False, time.time())
                kept = None
            if ahead and not card_out:          # refused again: it is not out
                _save(True, ahead["at"], announced=ahead["announced"],
                      unconfirmed=kept_unconfirmed, out=_out())
        opts = _load_options()
        _trunk_owed(trunk_st, opts.get("link_health_alerts", True))
        if owed_due:
            # A close owed from before the restart (see card_out above).
            owed_due = False
            on = opts.get("link_health_alerts", True)
            sys.stderr.write(f"switchboard-rtpmon: the fleet-outage alert cleared at "
                             f"{_dated(owed['cleared'])} with no card saying so recorded "
                             "as shown: " + ("its close is posted now\n" if on else
                                             "link health alerts are off, so nothing is "
                                             "posted until they are on\n"))
            if on:
                # At least a second: see devhealth's _post_owed_close.
                shown = _notify_outage_closed(owed, max(1.0, OUTAGE_STATE_MAX_AGE_S
                                                        - (time.time() - owed["cleared"])))
                if shown:
                    card_out, owed = False, None
                    _save(False, time.time())
                elif _card_status(OUTAGE_NOTIFICATION_ID) == "pending":
                    kept = {"event": "closed", "at": time.time(), "announced": False}
        if (owed and kept is None and not owed_due
                and time.time() - owed["cleared"] > OUTAGE_STATE_MAX_AGE_S):
            _give_up()
            owed = None
            _save(False, time.time())
        names = room_names(opts)
        wired = wired_exts(opts)
        # ★ THE BETWEEN-SAMPLES DETECTOR's harvest comes BEFORE the sample, so
        # every drop it counts was logged before the sample that judges it. After
        # the sample, a dozen sensor pushes can take seconds each, and a phone
        # dropping then would count as dropped yet read as reachable in a sample
        # taken before it: the "healed" card would be wrong about it. Harvested
        # once per cycle, so both the heartbeat record and the cards read the
        # same list -- endpoint_transitions() advances a byte watermark, so
        # whoever calls it first is the only caller that sees anything.
        trans = endpoint_transitions()
        phones, summ = poll_once(names, wired, measured_before, ever_registered)
        sampled_at = time.time()  # the "HH:MM health check" the cards cite
        if phones:
            measured_before |= {p["ext"] for p in phones
                                if p["reachable"] and p["rtt_ms"] is not None}
            # Registration, not reachability: an endpoint with a contact has
            # registered, even if its qualify is currently failing.
            newly = {p["ext"] for p in phones if p.get("registered")} - ever_registered
            if newly:
                ever_registered |= newly
                save_ever_registered(ever_registered)
        reachable = summ.get("reachable", 0) if summ else 0
        if phones is not None:
            _append_history(phones)
            _publish(phones, summ)
            # Fleet-outage alert. Advance the state machine every cycle (so the
            # consecutive-cycle gate and one-shot latch stay correct even when
            # alerts are muted); only the notification itself honors the opt-out.
            event = outage_transition(summ, outage_st, settled)
            # The channels of a 'down' restored unconfirmed that this 'up'
            # closes, or that this 'down' raises again.
            only = outage_st.pop("closing_unconfirmed", None)
            if down_shown:
                only = None         # more than 7 days old, and shown: closed as any other
            reraised = outage_st.pop("reraised_unconfirmed", None) or []
            announced = False
            outcome: dict = {}
            sent = bool(event) and opts.get("link_health_alerts", True)
            # An 'up' while an outage card may be in the drawer owes its close
            # until its card lands (see card_out above).
            if event == "up" and card_out and (only is None or "card" in only):
                owed = owed or {"cleared": sampled_at, "unconfirmed": not down_shown,
                                "down": _down_expected_exts(summ)}
            if sent:
                # The phone push goes to the wake-up's push target: the one
                # option naming the phone that should hear the phone system.
                target = str(opts.get("wakeup_push_target") or "").strip()
                # The latch BEFORE the post (see the note on write order above
                # OUTAGE_STATE_PATH). An 'up' that ends a 'down' not shown needs
                # none: what the latch says of that holds no later 'down' back.
                if event == "down":
                    _save(True, sampled_at, unconfirmed=[
                        "card", *(["push"] if target or "push" in reraised else [])])
                elif down_shown:
                    _save(False, sampled_at, owed=owed or {
                        "cleared": sampled_at, "unconfirmed": False,
                        "down": _down_expected_exts(summ)})
                announced = _notify_outage(
                    event, summ,
                    push_target=target,
                    host=event == "down" and outage_cause_is_host(summ, outage_st),
                    outcome=outcome, only=only, push=event == "down" or push_out,
                    keep_for=(max(0.0, OUTAGE_STATE_MAX_AGE_S - (sampled_at - owed["cleared"]))
                              if event == "up" and owed else 0))
            if event:
                # A 'down' not shown, on a channel that may hold one anyway:
                # this post was sent and not answered; a 'down' restored
                # unconfirmed there is raised again and this post does not
                # confirm it; or, for the card, an earlier one may be in the
                # drawer (card_out). See the latch notes above
                # OUTAGE_STATE_PATH. Muted, nothing is sent, and what was
                # there stays listed.
                unconfirmed = [] if announced or event != "down" else [
                    c for c in OUTAGE_CHANNELS
                    if (c in outcome and outcome[c] is None)
                    or (c in reraised and outcome.get(c) is not True)
                    or (c == "card" and card_out)]
                # Out on each channel BEFORE the save, which records it.
                if event == "down":
                    owed = None                 # this card replaces the close, by id
                    card_out = (card_out or "card" in unconfirmed or "card" in reraised
                                or outcome.get("card", False) is not False)
                    push_out = outcome.get("push", False) is not False or "push" in reraised
                    down_shown = bool(announced)
                else:
                    if outcome.get("card") is True:
                        card_out, owed = False, None    # the 'up' replaced it, by id
                _save(outage_st["alerted"], sampled_at, announced=announced,
                      unconfirmed=unconfirmed, out=_out(), owed=owed)
                kept = ({"event": event, "at": sampled_at, "announced": announced}
                        if sent and "card" in outcome and outcome["card"] is not True
                        and _card_status(OUTAGE_NOTIFICATION_ID) == "pending" else None)
                kept_unconfirmed = unconfirmed
        else:
            # No sample (AMI down): the next one cannot tell what dropped when.
            outage_st.pop("last_clear", None)
        # ★ THE BETWEEN-SAMPLES DETECTOR (`trans` was harvested before the sample).
        # ★ PHONES ONLY. `trans` also carries the outside line — the rows after a
        # restart can open with {"ext": "trunk", "state": "Reachable"} (one of two
        # restarts on 2026-10-14; the other logged it before this process's first
        # cycle set the watermark) — and is_mass_drop
        # compares this list against a threshold computed from the PHONE count
        # (summ["total"] is the configured extensions, trunk filtered out). A
        # trunk dropping alongside four phones would count as the fifth of ten
        # and complete a "half the fleet" verdict half the fleet had not earned.
        # (Not seen live: the 2026-09-14 capture holds no trunk Unreachable line,
        # only the Reachable one that opens all 56 restarts.) The heartbeat still
        # receives `trans` whole, trunk included.
        fleet = {p["ext"] for p in (phones or [])}
        went = sorted({t["ext"] for t in trans
                       if t["state"] == "Unreachable" and t["ext"] in fleet})
        # Judged per phone against this sample (see mass_drop_reports);
        # outage_transition() above has already advanced outage_st.
        for card in mass_drop_reports(went, summ if phones is not None else None,
                                      outage_st, settled, sampled_at):
            what = {"healed": "between samples and recovered",
                    "down": "and are still down at this sample: "
                            + ", ".join(card["down"]),
                    "update": "earlier; still down now: "
                              + (", ".join(card["still"]) or "none")}[card["kind"]]
            sys.stderr.write(f"switchboard-rtpmon: PHONES DROPPED {what} — exts "
                             f"{', '.join(card['exts'])}\n")
            if opts.get("link_health_alerts", True):
                _notify_mass_drop(card, summ, now=sampled_at, wired=wired)
        trunk_status = None
        registers = trunk_enabled(opts)
        if registers or trunk_configured(opts):
            trunk_status = _trunk_check(trunk_st, settled,
                                        opts.get("link_health_alerts", True), registers)
        # What became of its card, or a save that failed before.
        _trunk_save(trunk_st)
        if unsaved is not None:
            _save(**unsaved)
        # The readable log, EVERY cycle and whatever AMI is doing: Asterisk writes
        # to it whether or not this poller can reach the manager interface.
        _scrub_share_log(scrub_st)
        polls += 1
        # A cycle where AMI was down (summ is None) tells us nothing about the
        # fleet — don't let it end warm-up on a phantom "all wired ports up".
        holdouts = warmup_holdouts(summ, wired, ever_registered) if summ else None
        next_settled = warmup_done(settled, prev_reachable, reachable, polls,
                                   len(holdouts) if holdouts is not None else None)
        # Decided BEFORE the heartbeat so the row can record it, and ONE value
        # feeds both the record and the sleep, so the two cannot disagree.
        next_sleep = interval if next_settled else WARMUP_DELAY
        # Liveness record, EVERY cycle -- including cycles where AMI was down and
        # nothing else was published. Silence in the heartbeat file is the only
        # signal that separates "the PBX is idle" from "the poller stopped": the
        # forensic log went 19 h 42 m with no entry while perfectly healthy,
        # because steady-state contact refreshes do not log.
        # `wired_down` is None, not [], on a cycle that measured nothing: an
        # empty list would tell the row that no gateway port is down.
        _heartbeat(summ, trunk_status,
                   wired_down=(None if phones is None else
                               [p["ext"] for p in phones
                                if p.get("ext") in set(wired) and not p.get("reachable")]),
                   settled=settled, first=(polls == 1), transitions=trans,
                   next_sleep_s=next_sleep)
        settled = next_settled
        prev_reachable = reachable
        time.sleep(next_sleep)


if __name__ == "__main__":
    sys.exit(run_scrub_only() if "--scrub-only" in sys.argv[1:] else run())
