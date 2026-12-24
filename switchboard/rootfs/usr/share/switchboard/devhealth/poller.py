#!/usr/bin/env python3
"""Proactive device-health monitor for the phone fleet's two "smart" devices —
the WP826 cordless (the alarm/announce endpoint) and the GXW4216 FXS gateway.

WHY this exists (the gap it fills): switchboard-rtpmon already watches SIP
registration + qualify RTT for every extension and fires a FLEET-outage alert
when >= half the fleet drops. But two blind spots remain:

  1. The cordless is a battery + Wi-Fi device that is ALSO where power alarms are
     announced. Its battery dying, its Wi-Fi weakening, or its per-call audio
     quality degrading are invisible to Asterisk (when another phone calls it,
     the leg the PBX scores is the caller's, not the cordless's) — yet they
     directly threaten alarm delivery.
     The WP826's own HTTP API reports all three (battery %, Wi-Fi RSSI, per-call
     MOS/jitter/loss). We poll it.
  2. A SINGLE critical device going offline (the cordless alone; the whole GXW)
     never trips the half-the-fleet fleet-outage gate. We add a per-device alert.

Design mirrors rtpmon (the foundation): pure classify/transition functions
(unit-tested), ha_client.set_state() pushed sensors for graphing, and a
consecutive-cycle one-shot notify() on unhealthy transitions (copied idiom from
rtpmon.outage_transition so an alert + its recovery collapse to one bell entry).
Gateway registration health is DERIVED from rtpmon's rollup sensor (the reliable,
already-gathered signal) rather than re-probed — the GXW blocks ICMP/HTTP off its
subnet, so an independent ping would false-alarm on a healthy gateway.

Env (bridged by the s6 run script from config.yaml):
  DEVICE_HEALTH_INTERVAL   poll seconds (default 120, floor 30)
  CORDLESS_IP              WP826 IP (default 192.168.1.71); '' disables the LAN/API probe
                           when the handset publishes no contact_ip either
  CORDLESS_EXT             the cordless's extension: its live contact_ip is probed, and
                           its SIP registration is read off rtpmon's rollup
  CORDLESS_PASSWORD        WP826 admin password; '' -> cordless API checks skipped
  CORDLESS_CERT_SHA256     SHA-256 fingerprint the WP826's certificate must match;
                           '' -> unverified (previous behaviour)
                           (reachability + registration still covered by rtpmon)
  GATEWAY_PORTS            comma ext range for the GXW ports (default '71,72,...,78')
  CORDLESS_BATTERY_CRIT    battery %% considered critical when discharging (default 15)
  CORDLESS_BATTERY_WARN    battery %% considered low when discharging (default 30)
  CORDLESS_WIFI_MIN        min acceptable Wi-Fi signal 0-5 (default 2)
  DEVICE_HEALTH_ALERTS     'false'/'0' -> publish sensors but never notify()

Env read but not bridged (no add-on option sets them):
  CORDLESS_MOS_MIN         min acceptable recent-call MOS (default 3.4)
  CORDLESS_MOS_WINDOW_S    how recent, in seconds, a poor call must be to count
                           (default 900)
  SWITCHBOARD_CALLQOS      the call-quality ledger switchboard-callqos writes (default
                           /data/state/callqos.jsonl; see load_callqos_legs)
  SWITCHBOARD_CORDLESS_MOS_LOG  the low-MOS capture (default
                           /data/state/cordless-mos.jsonl)
  SWITCHBOARD_DEVHEALTH_ALERTS  the alert-latch file (default
                           /data/state/devhealth-alerts.json; see load_alert_latches)
  SWITCHBOARD_DEVICE_DIALPLAN  the dial plan the numbering needs (default
                           /run/switchboard/device-dialplan.txt; see
                           read_expected_dial_plan)
The last four are path overrides, as SWITCHBOARD_LINK_OUTAGE is in rtpmon.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import http.client
import json
import math
import os
import socket
import ssl
import stat
import sys
import tempfile
import time

sys.path.insert(0, "/usr/share/switchboard/webui")  # ha_client lives with the webui

# --------------------------------------------------------------------------- #
# WP826 HTTP API client (pure-stdlib; mirrors tools/wp826.mjs).
# Auth: POST /cgi-bin/access {access:sha256(user)} -> salt; POST /cgi-bin/dologin
#   {username, password:sha256(pw+salt)} -> {sid}; sid + cookie gate the reads.
#   REQUIRES Referer/Origin headers or the phone 403s. TLS is the device's own
#   self-signed cert -> unverified context (LAN, no CA).
# --------------------------------------------------------------------------- #
_SHA = lambda s: hashlib.sha256(s.encode()).hexdigest()  # noqa: E731


def _ctx() -> ssl.SSLContext:
    # The handset serves its OWN self-signed certificate and offers no way to
    # install one signed by a CA, so chain/hostname validation cannot succeed.
    # Trust is established instead by pinning the certificate's fingerprint —
    # see _check_pin, which runs BEFORE any credential is sent.
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def cert_fingerprint(der: bytes) -> str:
    """Lower-case hex SHA-256 of a DER certificate (what we pin on)."""
    return hashlib.sha256(der).hexdigest()


def normalize_pin(pin: str) -> str:
    """Accept the fingerprint in any of the shapes a human might paste:
    colon- or space-separated, upper or lower case, optional 'sha256:' prefix."""
    p = str(pin or "").strip().lower()
    if p.startswith("sha256:"):
        p = p[7:]
    return "".join(ch for ch in p if ch in "0123456789abcdef")


def pin_matches(expected: str, actual_der: bytes) -> bool:
    """Constant-time compare of a configured pin against the presented cert.
    An EMPTY pin returns True: pinning is opt-in, and an install that has not
    set one keeps working exactly as before (documented in SECURITY.md)."""
    want = normalize_pin(expected)
    if not want:
        return True
    return hmac.compare_digest(want, cert_fingerprint(actual_der))


class _WP:
    def __init__(self, ip: str, password: str, user: str = "admin", timeout: float = 6.0,
                 cert_pin: str = ""):
        self.ip, self.pw, self.user, self.timeout = ip, password, user, timeout
        self.cert_pin = cert_pin
        self.cookies: dict[str, str] = {}
        self.sid = None
        # Why the last login failed (see login): None before one, or after one
        # that worked.
        self.login_error: str | None = None
        self.login_detail: str | None = None

    def _req(self, method: str, path: str, body: str | None = None):
        conn = http.client.HTTPSConnection(self.ip, 443, timeout=self.timeout, context=_ctx())
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://{self.ip}/",
            "Origin": f"https://{self.ip}",
        }
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            # Establish TLS first and check the pin BEFORE writing the request:
            # the login body carries the admin password, so it must never reach
            # a peer whose certificate we did not expect.
            conn.connect()
            if self.cert_pin:
                der = conn.sock.getpeercert(True) if conn.sock else None
                if der is None or not pin_matches(self.cert_pin, der):
                    got = cert_fingerprint(der) if der else "(none)"
                    raise ssl.SSLCertVerificationError(
                        f"WP826 certificate does not match cordless_cert_sha256 "
                        f"(got {got[:16]}...); refusing to send credentials")
            conn.request(method, "/cgi-bin" + path, body, headers)
            resp = conn.getresponse()
            for k, v in resp.getheaders():
                if k.lower() == "set-cookie":
                    kv = v.split(";", 1)[0]
                    if "=" in kv:
                        ck, cvv = kv.split("=", 1)
                        self.cookies[ck.strip()] = cvv.strip()
            data = resp.read().decode(errors="replace")
            return resp.status, data
        finally:
            conn.close()

    def login(self) -> bool:
        """Log in: True, or False with why in `login_error`, one of API_REASONS'
        keys, and in `login_detail` the class of the exception behind it, if
        any. Never raises. The exception's own text is not kept: it can name
        the handset's address."""
        self.login_error, self.login_detail = "no-answer", None
        try:
            _st, a = self._req("POST", "/access", f"access={_SHA(self.user)}")
            salt = (json.loads(a) or {}).get("body")
            if not salt:
                return False
            _st, d = self._req("POST", "/dologin", f"username={self.user}&password={_SHA(self.pw + salt)}")
            dj = json.loads(d)
            answer = dj.get("response")
            if answer != "success":
                if isinstance(answer, str):
                    self.login_error = "refused"
                return False
            self.sid = dj["body"]["sid"]
            self.login_error = None
            return True
        except ssl.SSLCertVerificationError as e:
            # Only _req's pin check raises it: _ctx() verifies nothing.
            self.login_error, self.login_detail = "certificate", type(e).__name__
            return False
        except Exception as e:  # noqa: BLE001 — any failure is a failed login
            self.login_detail = type(e).__name__
            return False

    def get(self, path: str):
        sep = "&" if "?" in path else "?"
        try:
            st, d = self._req("GET", f"{path}{sep}sid={self.sid}")
            return json.loads(d) if st == 200 else None
        except Exception:
            return None


def probe_cordless(ip: str, password: str, cert_pin: str = "",
                   cordless_ext: str = "", dial_plan_cache: dict | None = None) -> dict:
    """Return a raw device-health snapshot for the WP826, best-effort. Keys:
    reachable(bool: TCP:443 open), api_ok(bool: logged in + read), api_error and
    api_error_detail (why the login failed, _WP.login's), and — when api_ok —
    battery_pct/charging/battery_health, wifi_connected/wifi_signal/wifi_ssid,
    last_mos/last_mos_age_s/last_mos_end_ts/last_mos_ledger_tx, rtp_judged
    (every scored record, see judge_rtp_records) and dial_plan
    (cordless_dial_plan's verdict). last_mos_end_ts, the newest call's own
    end stamp (its stopTimeSecond, a float), is there exactly when
    last_mos_age_s is, and is never published. `cordless_ext` lets the
    matcher tell the handset's own ledger legs from other phones'.
    `dial_plan_cache` is run()'s, for cordless_dial_plan (None: P290 is read
    on every call)."""
    out = {"reachable": _tcp_open(ip, 443), "api_ok": False}
    if not password:
        return out
    wp = _WP(ip, password, cert_pin=cert_pin)
    if not wp.login():
        out["api_error"] = getattr(wp, "login_error", None)
        out["api_error_detail"] = getattr(wp, "login_detail", None)
        return out
    out["api_ok"] = True
    # The handset's Account 1 dial plan against the one the numbering needs, on
    # this poll's session (no second login). Only the verdict is kept; a failed
    # read is 'unknown' and judges nothing (see cordless_dial_plan). Read first,
    # so a slow read (up to the session's timeout) is over before the newest
    # call's age is measured below, never between that age and its use.
    out["dial_plan"] = cordless_dial_plan(wp, st=dial_plan_cache)
    bat = wp.get("/api-get_battery_status") or {}
    b = bat.get("battery") or {}
    if b:
        out["battery_pct"] = _int(b.get("capacity"))
        out["charging"] = str(b.get("status", "")).lower() == "charging"
        out["battery_health"] = b.get("health")
    wifi = (wp.get("/api-wifi_status_get") or {}).get("status") or {}
    if wifi:
        out["wifi_connected"] = bool(wifi.get("connected"))
        out["wifi_signal"] = _int(wifi.get("signal"))
        out["wifi_ssid"] = (wifi.get("connection") or {}).get("ssid")
    # `or {}` alone is not enough: it catches None/"" but NOT a non-empty
    # string, and the handset does sometimes answer with rtpStatus as a plain
    # string. That reached last_call_mos().values() (the reader
    # judge_rtp_records has since replaced) and raised
    # "'str' object has no attribute 'values'", aborting the WHOLE cordless poll
    # cycle (seen live 2026-08-03) — so battery/Wi-Fi went unpublished until the
    # next cycle. Accept only a mapping.
    _rtp_raw = (wp.get("/api-get_rtp_status") or {}).get("rtpStatus")
    rtp = _rtp_raw if isinstance(_rtp_raw, dict) else {}
    # Ledger-gated: an RTP record may drive health only when its NEAREST ledger
    # leg is a real dialplan call — HA "announce" playback legs leave low-MOS
    # records that are not calls — and even then a low score counts only if that
    # leg's own transmit figures agree (see judge_rtp_records). The extension
    # decides whose leg that is: another phone's figures never judge this one.
    judged = judge_rtp_records(rtp, load_callqos_legs(), cordless_ext)
    out["rtp_judged"] = judged           # every scored record, for capture_low_mos
    last = newest_call(judged, now=time.time())
    if last is not None:
        out["last_mos"] = last["mos"]    # the phone's own conversational MOS for its leg
        if last["age_s"] is not None:
            out["last_mos_age_s"] = last["age_s"]  # seconds since that call ended (for a recency gate)
            # ...and when, by the handset's own stamp: run() tells one call
            # from the next by it (see its call_end), not by the age against
            # a later clock read.
            out["last_mos_end_ts"] = float(last["stop_ts"])
        # What the PBX measured on that SAME leg, in the direction the score is about.
        out["last_mos_ledger_tx"] = last["ledger_tx"]
    return out


# A ledger leg's `ts` (hangup epoch, PBX clock) and the phone's stopTimeSecond
# (handset clock) describe the same hangup; 90 s absorbs their skew plus the
# ledger's write latency without letting a neighbouring call match instead.
CALLQOS_MATCH_WINDOW_S = 90

# How far apart the two clocks put the SAME hangup, in practice. The three
# 2026-09-14 'degraded' notices, read as notice time minus their "Ns ago", place
# the handset's stopTimeSecond at most 0.7, 0.8 and 1.8 s after the ledger `ts`
# of its leg (both clocks count whole seconds, and the notice prints after the
# probe). Two legs whose distances from one record differ by no more than this
# cannot be told apart by time, so the cordless's OWN leg wins (judge_rtp_records).
# 5 s is the largest measured offset plus rounding on both clocks plus margin.
CALLQOS_CLOCK_SLOP_S = 5


# Legs the PBX originates to play something AT a phone. Mirrors PLAYBACK_TAGS in
# switchboard-callqos; kept as a literal because devhealth is a separate process
# that must not import from /usr/bin.
PLAYBACK_TAGS = frozenset({"wakeup-deliver", "page", "announce"})

# The ledger fields a handset score is judged against, plus the ones the capture
# keeps beside it for studying the score. The handset's moscq is about the audio
# going PBX -> handset, and two ledger fields describe that stream from the
# handset's OWN RTCP receiver reports: `loss_tx_pct` and `mes_rx`. The names
# point opposite ways because Asterisk names its loss counters after the
# direction of travel and its MES after the report it was built from: rxmes is
# the score for the stream Asterisk SENDS (ast_rtp_get_stat(), Asterisk
# 20.11.1). `mes_tx` and `jitter_tx_last_ms` are the PBX's own view of the
# handset's MICROPHONE. Everything else here is kept for the record, not for
# judging.
LEG_FIELDS = ("ts", "tag", "ext", "dur", "rxcount", "txcount",
              "loss_rx_pct", "loss_tx_pct", "jitter_rx_last_ms", "jitter_tx_last_ms",
              "mes_rx", "mes_tx", "rtt_ms", "rtt_max_ms", "rtt_samples", "quality")


def load_callqos_legs(path: str | None = None, max_bytes: int = 65536) -> list[dict]:
    """Recent call-ledger legs — EVERY leg, playback included — for matching the
    phone's RTP records to the leg each one describes (see judge_rtp_records).
    Each leg is LEG_FIELDS with `ts` a float and `tag` a string. Reads only the
    file's tail; the partial first line a mid-file seek can produce is dropped by
    the malformed-line skip. Missing/unreadable ledger -> [] (nothing can be
    confirmed).

    ★ THE LEDGER IS NEITHER APPEND-ONLY NOR UNBOUNDED, whatever this said until
    v0.103.1. switchboard-callqos caps it at MAX_RECORDS = 300 legs and enforces
    that by rewriting the WHOLE file and os.replace()-ing it into position on
    every write. Live on 2026-09-15 the file was sitting at exactly 300 rows and
    rolling, its oldest 2026-07-27. Two things follow, and both matter here:

      * the tail read is still correct, but it is not an optimisation over an
        ever-growing file — the whole ledger is about 300 lines, and max_bytes is
        what decides how much of that we look at;
      * the file is REPLACED, not extended, so its inode changes under any reader
        holding it open. Opening by path per call (as this does) is the only safe
        way to read it, and any future "seek where we left off" scheme would
        quietly read a file that no longer exists.

    A reader who believed the old comment would also believe the ledger holds
    every leg the system has ever recorded. It holds 300, which at this house's
    call volume reached back to 2026-07-27 — about seven weeks — and that window
    shortens as the phones get busier. Any analysis run against this file can
    only speak for whatever window the newest 300 legs happen to cover.

    ★ PLAYBACK LEGS ARE KEPT, AND TAGGED, ON PURPOSE (2026-09-14). v0.57.0
    dropped them here, so the matcher only ever saw the legs that remained — and
    it accepted a handset record within 90 s of ANY of them. A playback leg that
    ended beside a real call was therefore confirmed BY THAT CALL. The live
    shape: a wakeup-deliver leg hung up at 13:00:19Z and an operator leg twelve
    seconds later at 13:00:31Z, so the handset's score for the delivery could
    ride in on the operator leg. Removing the playback leg removed the only
    thing that could tell the two apart. Matching now keeps it, finds the
    NEAREST leg, and skips the record when that leg is playback."""
    p = path or os.environ.get("SWITCHBOARD_CALLQOS") or "/data/state/callqos.jsonl"
    try:
        # No-follow on a regular file (see _open_no_follow): the asterisk user
        # writes this ledger, and a FIFO in its place blocked this open, and with
        # it every cycle after.
        with os.fdopen(_open_no_follow(p, os.O_RDONLY), "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    out: list[dict] = []
    for line in data.splitlines():
        # AttributeError: a syntactically-valid line that isn't an object
        # (e.g. a bare number) has no .get — skipped like any malformed line.
        try:
            rec = json.loads(line)
            ts = float(rec.get("ts"))
        except (AttributeError, TypeError, ValueError):
            continue
        leg = {k: rec.get(k) for k in LEG_FIELDS}
        leg["ts"] = ts
        leg["tag"] = str(rec.get("tag") or "")
        out.append(leg)
    return out


# ★★ WHEN A LOW HANDSET SCORE COUNTS (2026-09-14).
#
# The WP826 scored moscq 2.2 on three legs in eleven hours — an assistant leg at
# 02:51:58Z and two dial-42 wake-up legs at 12:42:31Z and 13:10:37Z — and each
# raised a 'degraded' episode on the alarm handset. For those same legs the PBX
# ledger recorded loss_tx_pct 0.0 from the handset's OWN RTCP receiver reports,
# and mes_tx 87.9-88.0 and jitter_tx 2.4-6.5 ms. (Corrected in v0.116.0: mes_tx
# and jitter_tx are the PBX's view of the handset's microphone, not of what the
# handset heard; see LEG_FIELDS. Replayed on mes_rx, the score for what it
# heard, all 42 low scores captured from 2026-09-15 to 10-28 get the verdict
# they got on mes_tx; the two scores differ by at most 5.6 points there.) Same-shaped wake-up
# legs that morning scored 4.4. WHY the handset says 2.2 is NOT known: an earlier
# theory (a playback leg) does not cover these, and a tempting `rxmes/40` rule
# was refuted in August. Nothing here claims a mechanism. What it does is refuse
# to raise an alert that NO measurement of the same leg supports, and capture
# every low score (capture_low_mos), whole, so each one can be studied instead of
# guessed at. Only low scores are kept. The handset's record of a 4.4 call is
# not, so the two can be compared on the PBX ledger's figures (callqos.jsonl
# keeps every leg within its rolling window, the last 300) but not on the
# handset's own fields.
#
# The thresholds come from callqos, checked against the ledger. MES 78 is
# classify()'s floor for "good". 1.0 % is NOT one of classify()'s cut-offs (it
# labels at 0.5, 1.5 and 4 % and alerts at 1.5 %); it is the bound classify()'s
# own docstring gives for loss that is inaudible on G.711. The figures below are
# from the 300 legs of 2026-09-25..10-28, measured on mes_rx. (The original
# calibration, 2026-07-18..09-14, was measured on mes_tx, the wrong stream,
# and those legs have since rotated out of the ledger.) The lowest credible
# mes_rx on the 125 scored non-playback legs is 80.0, a leg that also lost
# 2.62 % on the way to the handset. No leg under 1 % loss scored below 78. Four
# legs reached 1 % loss to the handset, every one of them a wake-up or a
# wake-up delivery on the cordless. So:
#   - loss >= 1.0 % is where G.711 loss stops being inaudible;
#   - mes < 78 is below callqos's floor for "good" and below every credible
#     score for the handset-bound stream on a leg without that loss.
# A handset score under mos_min (3.4, roughly MES 68) caused by lost packets or
# a long round trip would have to show in the handset's own receiver reports
# well before either line. One caused by JITTER would not: Asterisk's MES gives
# jitter almost no weight (it multiplies it in seconds), and packets the
# handset's jitter buffer discards as late are not counted as lost in its
# receiver reports. So these two lines cannot corroborate a jitter-caused low
# score; that case stays uncorroborated by design. When neither line is
# crossed, the low score is published as last_mos_uncorroborated and does not
# degrade the sensor.
CORROBORATE_LOSS_TX_PCT = 1.0
CORROBORATE_MES_RX = 78.0


def _leg_num(v):
    """A ledger number, or None. A bool is not a measurement."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def ledger_tx_judgement(leg: dict | None) -> str:
    """What the PBX measured on a leg in the direction a handset score is about:
    'impaired', 'clean' or 'unmeasured'.

    Both figures describe the PBX -> handset stream, taken from the handset's
    own RTCP receiver reports: `loss_tx_pct` and `mes_rx` (see LEG_FIELDS for
    why the names disagree). Through v0.115.0 this read `mes_tx`, the PBX's
    score for the handset's microphone.

    Loss at or above CORROBORATE_LOSS_TX_PCT is positive evidence whatever the
    MES says. Otherwise the MES decides — but Asterisk writes mes 0.0 for a
    direction it could not score (no receiver report arrived), and a missing
    field is an older record, so neither can vouch for a clean leg:
    'unmeasured'."""
    if not isinstance(leg, dict):
        return "unmeasured"
    loss, mes = _leg_num(leg.get("loss_tx_pct")), _leg_num(leg.get("mes_rx"))
    if loss is not None and loss >= CORROBORATE_LOSS_TX_PCT:
        return "impaired"
    if mes is None or mes <= 0:
        return "unmeasured"
    return "impaired" if mes < CORROBORATE_MES_RX else "clean"


def leg_carries_no_measurement(leg: dict | None) -> bool:
    """True for a ledger leg that CANNOT corroborate anything, ever.

    ★ A MISDIAL MUST NOT GET TO JUDGE THE CORDLESS (2026-09-15). A leg that was
    never connected still lands in the ledger, and the matcher below was happy to
    pick one as the nearest leg to a handset RTP record. When it did, the verdict
    read 'unmeasured' and a genuinely degraded score was quietly dropped —
    suppressed by a call that never happened.

    Live shape: ext 19 dialled an invalid room three times on 2026-09-15
    (12:50:54Z, 13:11:49Z, 13:11:52Z). Each was written `quality: "unreachable"`,
    `hcause: 34`, `billsec: 0`, and every score null — Congestion() rejected the
    dial, no channel was ever created, no RTP flowed. There is nothing in such a
    record for `ledger_tx_judgement` to read and there never will be.

    The test is DELIBERATELY NARROW: the leg must both be unable to have carried
    audio (zero duration, or `unreachable`) AND have no transmit figure. An
    ordinary answered call that Asterisk simply could not score — the 13:00:31Z
    operator leg scored 0.0 on 18 seconds of real audio — is a leg, is still
    matched, and still reads 'unmeasured'. (That 0.0 was its `mes_tx`; since
    v0.116.0 the judgement reads `mes_rx`, which Asterisk likewise leaves at 0.0
    until the handset's first receiver report arrives.) That is a measurement that came back
    empty, which is a different fact from a call that never took place, and the
    matcher must not conflate the two."""
    if not isinstance(leg, dict):
        return True
    dur = _leg_num(leg.get("dur"))
    zero_length = dur is not None and dur <= 0
    unreachable = str(leg.get("quality") or "").strip() == "unreachable"
    if not (zero_length or unreachable):
        return False
    return ledger_tx_judgement(leg) == "unmeasured"


def _nearest_leg(ts: int, legs: list[dict]) -> dict:
    """The leg that hung up nearest `ts`. The key is (distance, is-a-call):
    False sorts first, so an exact tie goes to the playback leg."""
    return min(legs, key=lambda lg: (abs(ts - lg["ts"]), lg["tag"] not in PLAYBACK_TAGS))


def judge_rtp_records(rtp_status: dict, ledger: list[dict] | None,
                      cordless_ext: str = "") -> list[dict]:
    """Every retained handset RTP record that carries a real MOS, each matched to
    the ledger leg it describes. One dict per record:

      key, record   the rtpStatus entry as the handset sent it
      mos, stop_ts  its moscq and stopTimeSecond
      match         'call' (the matched leg is a dialplan call), 'playback'
                    (the nearest leg, or the cordless's own leg preferred over
                    it, is a playback leg: skipped), or 'unmatched' (no leg
                    within CALLQOS_MATCH_WINDOW_S: skipped)
      leg           the matched leg (LEG_FIELDS), or None
      match_rule    'own-ext' (the leg is the cordless's own), 'nearest' (another
                    extension's leg, or no cordless_ext to tell), None (no leg)
      ledger_tx     ledger_tx_judgement(leg); 'unmeasured' for another
                    extension's leg

    HA "announce" playback to the handset leaves phone-side RTP records with low
    moscq (2.2-2.9 observed) — three false 'degraded' episodes fired
    2026-08-05/06 — so a record may drive health only when its NEAREST leg is a
    call. Nearest, not merely near: see load_callqos_legs for the playback leg a
    neighbouring call used to confirm. An exact tie goes to the playback leg,
    because when the ledger cannot say which leg a score belongs to the MOS is
    SKIPPED: a false 'degraded' costs alert trust, and genuinely poor real calls
    already notify separately via the callqos path.

    ★ WHOSE LEG IT IS (2026-09-14 review). A leg's `ext` is the channel that ran
    the context: the cordless for everything it dials and for the wake-up
    deliveries, announcements and HA pages played AT it, but the CALLER for a
    call made to it, and the DIALLING phone for a page dialled from a handset
    (that one Page()s every room from the dialler's own channel). Matching on
    time alone let another phone's leg that hung up a second nearer judge the
    cordless's score with THAT phone's transmit figures — clearing a real
    problem or corroborating a phantom one.
    So, when `cordless_ext` is known:
      - the cordless's own leg is preferred unless another leg hung up more than
        CALLQOS_CLOCK_SLOP_S nearer. Beyond that the own leg is an earlier call,
        and the record belongs to the nearer one (a call made to the cordless);
      - a record is still skipped when the NEAREST leg of any extension is
        playback — a dialled page is logged under the dialler, so preferring the
        own leg must not reopen the playback gate — and when the own leg it
        prefers is;
      - another extension's leg never judges the score: its `*_tx` figures are
        about a different phone, so it reads 'unmeasured' and cannot degrade.
    Not seen live: no leg of another extension hung up within 90 s of a cordless
    leg anywhere in the 2026-07-18..09-14 ledger. `cordless_ext=""` matches on
    time alone and judges whatever leg that finds, as before.

    ★ AND A LEG THAT NEVER CONNECTED IS NOT A CANDIDATE (2026-09-15). A
    zero-duration misdial is in the ledger like anything else, and being nearest
    used to be enough to make it the judge — after which the verdict read
    'unmeasured' and a real degrade was suppressed by a call that never happened.
    Such legs are filtered out before the nearest is chosen, unless every
    candidate is one. See leg_carries_no_measurement().

    `ledger=None` means no gating (every record is a 'call' with no leg); `[]`
    means the ledger was readable and empty, so nothing matches."""
    out: list[dict] = []
    ext = str(cordless_ext or "").strip()
    # Defence in depth beside the caller's isinstance check: the handset can
    # answer with rtpStatus as a plain STRING, and `or {}` does not catch a
    # non-empty one. Reaching .values() with a str raised
    # "'str' object has no attribute 'values'" and killed the whole poll cycle.
    if not isinstance(rtp_status, dict):
        return out
    for key, rec in rtp_status.items():
        if not isinstance(rec, dict):
            continue
        try:
            m = float(rec.get("moscq"))
        except (TypeError, ValueError):
            continue
        # The WP826 emits moscq 0.0 as a NO-MEASUREMENT sentinel — the real MOS
        # scale floors at 1.0 — and one reached a live alert as "MOS 0.0"
        # (2026-08-05). Below-scale is not a measurement: the record is ignored
        # as a candidate (an older valid record may still win), exactly like an
        # unparseable moscq.
        if m < 1.0:
            continue
        try:
            ts = int(rec.get("stopTimeSecond"))
        except (TypeError, ValueError):
            ts = 0
        leg, match = None, "call"
        if ledger is not None:
            near = [lg for lg in ledger if abs(ts - lg["ts"]) <= CALLQOS_MATCH_WINDOW_S]
            if not near:
                match = "unmatched"
            else:
                # A leg that carried no call cannot judge one. Drop the misdials
                # (see leg_carries_no_measurement) BEFORE anything picks a
                # nearest, so they cannot win on distance and cannot come back
                # through the own-extension preference below — the live misdials
                # were the cordless's OWN dials, so filtering only at the end
                # would have left them in. Playback legs are never dropped here,
                # whatever they carry: their job is to SKIP the record, and this
                # filter must not reopen that gate. When every candidate is a
                # misdial there is nothing better to pick, so they are all kept
                # and the record reads 'unmeasured' exactly as before.
                usable = [lg for lg in near if lg["tag"] in PLAYBACK_TAGS
                          or not leg_carries_no_measurement(lg)]
                near = usable or near
                leg = _nearest_leg(ts, near)
                own = [lg for lg in near
                       if ext and str(lg.get("ext") or "").strip() == ext
                       and abs(ts - lg["ts"]) <= abs(ts - leg["ts"]) + CALLQOS_CLOCK_SLOP_S]
                # A nearest playback leg skips the record whoever it was logged under.
                if leg["tag"] not in PLAYBACK_TAGS and own:
                    leg = _nearest_leg(ts, own)
                match = "playback" if leg["tag"] in PLAYBACK_TAGS else "call"
        rule, tx = None, ledger_tx_judgement(leg)
        if leg is not None:
            if ext and str(leg.get("ext") or "").strip() == ext:
                rule = "own-ext"
            else:
                rule = "nearest"
                if ext:
                    tx = "unmeasured"     # another phone's transmit figures, not this one's
        out.append({"key": str(key), "record": rec, "mos": m, "stop_ts": ts,
                    "match": match, "leg": leg, "match_rule": rule, "ledger_tx": tx})
    return out


def newest_call(judged: list[dict], now: float | None = None) -> dict | None:
    """The MOST RECENT 'call' among judged records — NOT the min across history
    (an old bad call must not pin the sensor 'degraded' forever). Picked by the
    latest stopTimeSecond; a copy with `age_s`, the seconds since that call ended
    (None if `now` is not given or the record has no timestamp). None when no
    record matched a call. moscq is the phone's own conversational MOS for its
    leg. On a call made TO the cordless it is the only per-call score of the
    cordless's link, because the leg the PBX scores is the caller's."""
    best = None
    for j in judged or []:
        if j.get("match") != "call":
            continue
        if best is None or j["stop_ts"] > best["stop_ts"]:
            best = j
    if best is None:
        return None
    age = int(now - best["stop_ts"]) if (now is not None and best["stop_ts"]) else None
    return {**best, "age_s": age}


def mos_verdict(judged: dict) -> str:
    """One word for how a scored record was treated. 'unmatched' and 'playback'
    were skipped outright. A 'call' is 'corroborated' (its leg's transmit side was
    impaired: a low score counts toward degraded), 'uncorroborated' (the ledger
    measured that direction clean) or 'unmeasured' (no credible figure for this
    handset: Asterisk could not score it, or the leg is another phone's)."""
    if judged.get("match") != "call":
        return str(judged.get("match") or "unmatched")
    return {"impaired": "corroborated",
            "clean": "uncorroborated"}.get(judged.get("ledger_tx"), "unmeasured")


# --------------------------------------------------------------------------- #
# Low-MOS capture. PRIVATE: /data/state is add-on-only (container shell blocked,
# backups encrypted, add-on API 403). The handset's record can name the far end
# and carry LAN ports, so this is never mirrored to /share. Inside the container
# the directory is the asterisk user's, so every open here is by no-follow fd.
# --------------------------------------------------------------------------- #
CAPTURE_MAX_BYTES = 512 * 1024
_CAPTURE_TAIL_BYTES = 65536
# Dedupe keys already on disk, per path. The handset keeps a record for hours
# and is polled every two minutes, so without this one call would be written
# ~100 times. Keyed on the path so a test (or a moved file) reloads cleanly.
_capture_seen: dict = {"path": None, "keys": set()}


def _capture_path() -> str:
    return os.environ.get("SWITCHBOARD_CORDLESS_MOS_LOG") or "/data/state/cordless-mos.jsonl"


def _capture_key(j: dict) -> str:
    """One row per distinct JUDGEMENT of a record. The verdict is part of the
    key: a record first seen before its ledger leg was written ('unmatched')
    and judged again once it was is two findings, and both are worth keeping."""
    rec = j.get("record") if isinstance(j.get("record"), dict) else {}
    return "|".join(str(x) for x in (j.get("stop_ts"), rec.get("startTimeSecond"),
                                     j.get("mos"), mos_verdict(j)))


def _open_no_follow(path: str, flags: int) -> int:
    """An fd for the REGULAR file at `path`, never through a symlink. Raises OSError.

    rtpmon/poller.py's helper, with one difference: a file this creates is 0600,
    not 0664, because the only file devhealth creates this way is its own
    private capture (the call ledger and the alert latches are only read
    through it). /data/state is owned by `asterisk`, group-writable and not
    sticky, and this poller runs as root, so any name in it may be a link
    planted in place of the ledger. By name, the append, the trim and the chmod
    followed such a link onto its target. O_NOFOLLOW makes a link fail to open; the
    fstat refuses a FIFO, a device or a directory; O_NONBLOCK keeps a planted
    FIFO from hanging the open. Everything after goes through the fd.
    """
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _load_capture_keys(path: str) -> set:
    try:
        with os.fdopen(_open_no_follow(path, os.O_RDONLY), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _CAPTURE_TAIL_BYTES))
            data = f.read()
    except OSError:
        return set()
    keys = set()
    for line in data.splitlines():
        try:
            keys.add(str(json.loads(line)["dedupe"]))
        except (KeyError, TypeError, ValueError):
            continue
    return keys


def _clip(v):
    """A handset value as a bounded JSON scalar — a misbehaving handset must not
    be able to bloat the ledger or break the write."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    return str(v)[:256]


def capture_low_mos(judged: list[dict], mos_min: float, now: float | None = None,
                    path: str | None = None) -> int:
    """Append every NOT-YET-CAPTURED handset record scoring below `mos_min` to a
    private, capped JSONL ledger, whatever happened to it — skipped as playback,
    unmatched, corroborated or not. Returns the number of rows written.

    This exists because the 2.2 on the alarm handset has had two explanations:
    one (`rxmes/40`) was refuted, and the other (playback legs) does not cover
    the legs that raised the 2026-09-14 alerts. Each row keeps the whole
    rtpStatus record as received, the
    ledger leg it matched (ts, tag and the quality fields), the offset between
    the two clocks and the verdict, so every low score can be read off the data
    rather than guessed at.

    NO COMPARISON SET IS KEPT. A record at or above `mos_min` is skipped, so the
    handset's own fields for a good call are written neither here nor to any
    other ledger. A 2.2 leg can still be set beside a 4.4 leg of the same shape
    on the PBX ledger's figures, which callqos.jsonl keeps for every leg within
    its rolling window (the last 300), but not on the handset's.

    Best-effort: a failed write is reported and retried next cycle, and never
    stops the poll."""
    p = path or _capture_path()
    if _capture_seen["path"] != p:
        _capture_seen["path"] = p
        _capture_seen["keys"] = _load_capture_keys(p)
    seen = _capture_seen["keys"]
    now = time.time() if now is None else now
    rows = []
    for j in judged or []:
        try:
            if not float(j.get("mos")) < float(mos_min):
                continue
        except (TypeError, ValueError):
            continue
        key = _capture_key(j)
        if key in seen or any(k == key for k, _ in rows):
            continue
        rec = j.get("record") if isinstance(j.get("record"), dict) else {}
        leg = j.get("leg") if isinstance(j.get("leg"), dict) else None
        stop = j.get("stop_ts") or 0
        rows.append((key, {
            "ts": _now_iso(),
            "verdict": mos_verdict(j),
            "moscq": j.get("mos"),
            "mos_min": mos_min,
            "stop_ts": stop,
            "age_s": int(now - stop) if stop else None,
            "record_key": j.get("key"),
            "record": {str(k)[:64]: _clip(v) for k, v in list(rec.items())[:64]},
            "leg": {k: leg.get(k) for k in LEG_FIELDS} if leg else None,
            # Why THAT leg: the cordless's own, or the nearest of any extension.
            "match_rule": j.get("match_rule"),
            # handset stop minus ledger hangup: the two clocks' disagreement.
            "leg_offset_s": round(stop - leg["ts"], 1) if leg else None,
            "dedupe": key,
        }))
    if not rows:
        return 0
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        _rotate_tail(p, CAPTURE_MAX_BYTES)
        # By fd, never through a symlink (see _open_no_follow): this append and
        # the chmod after it went by name, so a link planted in place of the
        # ledger took root's rows, and then mode 0600, onto its target.
        with os.fdopen(_open_no_follow(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT),
                       "a", encoding="utf-8") as fh:
            # Root writes, nobody else reads. Tighter than linkhealth.jsonl's 0640:
            # nothing running as `asterisk` needs this file, and a handset record
            # can carry the far end's name or number.
            os.fchmod(fh.fileno(), 0o600)
            # And root owns it. From v0.102.0 until v0.109.0 the boot pass handed
            # every file in /data/state to the asterisk user, this one included,
            # and nothing took it back, so on an install from that time the
            # 0600 file was the asterisk user's to read.
            if os.geteuid() == 0 and os.fstat(fh.fileno()).st_uid != 0:
                os.fchown(fh.fileno(), 0, -1)
            for _key, row in rows:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except (OSError, TypeError, ValueError) as e:
        print(f"[devhealth] low-MOS capture not written ({e}); retrying next cycle", flush=True)
        return 0
    for key, row in rows:
        seen.add(key)
        print(f"[devhealth] captured handset MOS {row['moscq']:.1f} "
              f"({row['verdict']}) to {p}", flush=True)
    return len(rows)


def _rotate_tail(path: str, max_bytes: int, keep_frac: float = 0.5) -> None:
    """Trim an append-only ledger to its newest records. Best-effort.

    A copy of rtpmon/poller.py's helper (see its docstring for the v0.77.0
    zero-byte truncation it replaced), by fd and never through a symlink;
    tests/test_ledger_rotation.py runs every copy over one input and requires
    identical bytes, so the copies cannot drift. This copy opened the path twice
    by name, so a link planted in place of the ledger turned the trim into a
    rewrite of whatever it pointed at; rtpmon's copy stopped doing that in
    2026-09, for /share, and this one had been missed because /data/state was
    taken to be private.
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


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _tcp_open(ip: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# The cordless's dial plan (Account 1, P290).
# --------------------------------------------------------------------------- #
# A Grandstream device sends the dialled digits as soon as they fully match a
# fixed-length rule of its dial plan that no other rule could still extend; a
# rule such as the factory `x+` matches every number and can always be
# extended, so with it every number waits for the no-key-entry timer. The
# handset registers on Account 1, whose dial plan is P290. switchboard-config
# writes the plan the configured numbering needs to DEVICE_DIALPLAN_PATH, and
# this compares the handset's plan with it. The result is a sensor attribute
# and one log line; it never changes the health level or raises an alert.
DEVICE_DIALPLAN_PATH = "/run/switchboard/device-dialplan.txt"
DIAL_PLAN_PCODE = "290"
# The cordless's dial plan setting holds at most 1024 characters, and
# switchboard-config writes a longer plan all the same (with a WARNING), so the
# bound sits well above that: a file larger than this is not read.
DIAL_PLAN_MAX_BYTES = 64 * 1024
DIAL_PLAN_VERDICTS = ("matches", "differs", "unknown")
# Each P290 read is one more HTTPS request to the handset, a TLS handshake of
# its own: read on every poll, 720 a day at 120 s. A 'matches' is therefore
# read again only after this long, or at once when the plan the numbering
# needs changes; a 'differs' or an 'unknown' is read again on the next poll
# (cordless_dial_plan).
DIAL_PLAN_REREAD_S = 3600
DIAL_PLAN_DIFFERS = ("cordless dial plan (Account 1, P290) differs from the one this "
                     "numbering needs — every number may wait for the no-key-entry "
                     "timer; see the device dial plan line in the start log")


def normalize_dial_plan(plan: str) -> str:
    """`plan` with every whitespace character removed. Whitespace carries no
    meaning in Grandstream's dial-plan syntax, so `{ 0 | 7[1-9] }` and
    `{0|7[1-9]}` are the same plan."""
    return "".join(str(plan).split())


def read_expected_dial_plan(path: str | None = None) -> str | None:
    """The plan the numbering needs, normalised (normalize_dial_plan), from
    `path` (default: $SWITCHBOARD_DEVICE_DIALPLAN, else DEVICE_DIALPLAN_PATH).
    None when there is no such file, or it is not a regular file, larger than
    DIAL_PLAN_MAX_BYTES, not UTF-8 or blank. Never raises. Read by no-follow fd
    (see _open_no_follow), so a link or a FIFO in its place reads as no file."""
    p = path or os.environ.get("SWITCHBOARD_DEVICE_DIALPLAN") or DEVICE_DIALPLAN_PATH
    try:
        with os.fdopen(_open_no_follow(p, os.O_RDONLY), "rb") as fh:
            raw = fh.read(DIAL_PLAN_MAX_BYTES + 1)
        if len(raw) > DIAL_PLAN_MAX_BYTES:
            return None
        return normalize_dial_plan(raw.decode("utf-8")) or None
    except (OSError, ValueError):
        return None


def read_device_dial_plan(wp) -> str | None:
    """The Account 1 dial plan (P290) the handset reports, as it reports it,
    read on `wp`'s logged-in session with the config_get call tools/wp826.mjs
    makes. None when the read fails or its answer carries no P290 string.
    Never raises."""
    try:
        got = wp.get(f"/config_get?pvalues={DIAL_PLAN_PCODE}&update_session=false")
        configs = got.get("configs") if isinstance(got, dict) else None
        for c in configs if isinstance(configs, list) else []:
            if isinstance(c, dict) and str(c.get("pvalue")) == DIAL_PLAN_PCODE:
                v = c.get("value")
                return v if isinstance(v, str) else None
    except Exception:  # noqa: BLE001 — this read must never cost the poll its cycle
        return None
    return None


def dial_plan_verdict(expected: str | None, actual: str | None) -> str:
    """'matches' or 'differs' when both plans are known (compared
    whitespace-normalised), else 'unknown'. `expected` is already normalised
    (read_expected_dial_plan)."""
    if not expected or not isinstance(actual, str):
        return "unknown"
    return "matches" if normalize_dial_plan(actual) == expected else "differs"


def cordless_dial_plan(wp, path: str | None = None, st: dict | None = None,
                       now: float | None = None) -> str:
    """dial_plan_verdict for the handset on `wp`'s session. With no expected
    plan to compare with, the handset is not asked. Never raises.

    `st` (None: P290 is read every time) holds the last 'matches' read,
    {'expected', 'at'}: the normalised plan it was compared with and when, in
    time.monotonic() seconds (`now`, default the current one). Against the
    same plan and less than DIAL_PLAN_REREAD_S after it, 'matches' is given
    again without asking the handset. Any other verdict, 'unknown' included,
    leaves `st` empty, so the next call reads P290 again; run() empties it too
    after a poll that read no 'matches' (no login, nothing probed)."""
    try:
        expected = read_expected_dial_plan(path)
        t = time.monotonic() if now is None else now
        at = st.get("at") if st else None
        if (at is not None and expected is not None and st.get("expected") == expected
                and t - at < DIAL_PLAN_REREAD_S):
            return "matches"
        if st is not None:
            st.clear()
        if expected is None:
            return "unknown"
        verdict = dial_plan_verdict(expected, read_device_dial_plan(wp))
        if st is not None and verdict == "matches":
            st.update(expected=expected, at=t)
        return verdict
    except Exception:  # noqa: BLE001 — as read_device_dial_plan
        return "unknown"


def dial_plan_warn(verdict: str | None, st: dict) -> bool:
    """True when `verdict` should log the DIAL_PLAN_DIFFERS warning: the
    first 'differs', and the first again only after a 'matches'. 'unknown'
    (a failed read, no expected plan, no probe) neither logs nor re-arms, so
    a handset that keeps the wrong plan is reported once however its reads
    go. `st` carries {'warned'}."""
    if verdict == "differs":
        if st.get("warned"):
            return False
        st["warned"] = True
        return True
    if verdict == "matches":
        st["warned"] = False
    return False


# --------------------------------------------------------------------------- #
# Pure classification (unit-tested — no I/O).
# --------------------------------------------------------------------------- #
# The reason classify_cordless gives a poor recent call. It is the only reason
# that can clear WITHOUT a new measurement (the call ages out of mos_window), so
# run() tells a recovery from a lapse by it (see clear_is_fresh).
MOS_REASON = "last call quality poor"
# The reasons classify_cordless gives when the handset answers but the login
# fails, each starting with API_UNREADABLE. Such a cycle read nothing else off
# it (see reasons_after). API_REASONS says why, by _WP.login's `login_error`;
# API_REASON is for a login whose failure is not known. Through v0.130.1 it was
# the only one, so a login that merely timed out blamed the password and the
# certificate.
API_UNREADABLE = "cordless answers on the network but its admin API is unreadable"
API_REASON = f"{API_UNREADABLE} (wrong cordless_password, or a cordless_cert_sha256 mismatch)"
API_REASONS = {
    "no-answer": f"{API_UNREADABLE} (no usable reply to the login; it may be asleep or busy)",
    "refused": f"{API_UNREADABLE} (it refused the login; check cordless_password)",
    "certificate": f"{API_UNREADABLE} (its certificate does not match cordless_cert_sha256, "
                   "so no password was sent)",
}
# How the battery and Wi-Fi reasons begin (see unread_reasons).
BATTERY_REASON = "battery "
WIFI_LOST_REASON = "Wi-Fi disconnected"
WIFI_WEAK_REASON = "Wi-Fi signal weak"
UNREGISTERED_REASON = ("not registered with Switchboard — it cannot ring "
                       "(alarm/announce endpoint offline)")
UNREACHABLE_REASON = "cordless unreachable (alarm/announce endpoint offline)"
# The registration critical needs the cordless unregistered in this many
# consecutive rtpmon SAMPLES, told apart by their `measured_at`
# (note_registration), all read after the startup grace. Counting this
# poller's own cycles was not the same thing: by default it runs every 120 s
# against a rollup published every 300 s, so its two cycles usually read one
# sample twice. A WP826 firmware auto-upgrade reboots the handset at 01:00 for
# about two to four minutes, which one sample can catch and two cannot, since
# two samples are 300 s apart.
REGISTRATION_MIN_SAMPLES = 2


def classify_cordless(snap: dict, th: dict,
                      uptime_s: float | None = None) -> tuple[str, list[str]]:
    """(level, reasons) for the cordless. level ∈ {'ok','degraded','critical'}.
    CRITICAL = the alarm endpoint is offline, not registered, or its battery is
    about to die (discharging under the critical %%). DEGRADED = a quality/robustness risk that
    doesn't yet threaten delivery (weak/lost Wi-Fi, low battery while discharging,
    recent poor call MOS, or API unreadable while the device still answers TCP).

    `snap["sip_registered"]` is its SIP registration as rtpmon's rollup last saw
    it: True, False, or None when that is not known, which never raises
    anything. Before v0.119.0 nothing here read registration at all: on
    2026-11-12 every phone was unregistered from 18:31:04 MST and the cordless
    read 'ok' throughout, because its LAN and admin API still answered.
    `snap["sip_unregistered_samples"]` is how many consecutive distinct rollup
    samples have shown it unregistered (note_registration): False counts only
    from the REGISTRATION_MIN_SAMPLES-th, so a handset rebooting inside one
    sample raises no registration critical (its LAN probe, when it has an IP,
    can still read unreachable). Absent (direct callers), False counts at once.
    `uptime_s` is this service's age: inside GATEWAY_STARTUP_GRACE_S an
    unregistered cordless may still be re-registering after a restart (38-53 s
    after Asterisk is ready, and the rollup has shown it offline for over five
    minutes after one) and counts for nothing. No uptime (direct callers) keeps
    the strict reading.

    `snap["reachable"]` None means the handset was not probed at all (no IP to
    probe): its LAN reachability and API are unknown, not 'unreachable'."""
    reasons: list[str] = []
    unregistered = (snap.get("sip_registered") is False
                    and snap.get("sip_unregistered_samples", REGISTRATION_MIN_SAMPLES)
                    >= REGISTRATION_MIN_SAMPLES
                    and (uptime_s is None or uptime_s >= GATEWAY_STARTUP_GRACE_S))
    if (snap.get("reachable") is not None and not snap.get("reachable")
            and not snap.get("api_ok")):
        reasons = [UNREACHABLE_REASON] + ([UNREGISTERED_REASON] if unregistered else [])
        return reasons_level(reasons), reasons

    bp, charging = snap.get("battery_pct"), snap.get("charging")
    if bp is not None and not charging:
        if bp <= th["battery_crit"]:
            reasons.append(f"{BATTERY_REASON}{bp}% and discharging (below {th['battery_crit']}% — endpoint will drop)")
        elif bp <= th["battery_warn"]:
            reasons.append(f"{BATTERY_REASON}{bp}% and discharging (low)")
        # else fine

    if snap.get("api_ok"):
        if snap.get("wifi_connected") is False:
            reasons.append(WIFI_LOST_REASON)
        elif snap.get("wifi_signal") is not None and snap["wifi_signal"] < th["wifi_min"]:
            reasons.append(f"{WIFI_WEAK_REASON} ({snap['wifi_signal']}/5)")
        # Call quality: only flag when the phone's LAST call was BOTH poor AND recent
        # (within mos_window). The phone retains a few historical RTP records, so a bad
        # call hours ago must not pin this sensor 'degraded' — and callqos already owns
        # per-call alerting; here it's a supporting, current-state signal only.
        # ...and only when the PBX's own measurement of that leg agrees. Three
        # 'degraded' episodes on 2026-09-14 rested on a handset 2.2 for legs on
        # which the handset's own receiver reports showed 0 % loss and the
        # ledger scored MES 88 (see CORROBORATE_* for which MES that was). A
        # missing judgement counts as no support.
        m, age = snap.get("last_mos"), snap.get("last_mos_age_s")
        if (m is not None and m < th["mos_min"] and age is not None
                and age <= th["mos_window"]
                and snap.get("last_mos_ledger_tx") == "impaired"):
            reasons.append(f"{MOS_REASON} (MOS {m:.1f}, {age}s ago)")
    elif snap.get("reachable"):
        reasons.append(API_REASONS.get(snap.get("api_error"), API_REASON))

    if unregistered:
        reasons = [UNREGISTERED_REASON] + reasons
    return reasons_level(reasons), reasons


def reasons_level(reasons: list[str]) -> str:
    """The level `reasons` make: critical for a cordless that is unreachable or
    not registered or a battery about to die, degraded for any other, ok for
    none."""
    if UNREACHABLE_REASON in reasons or UNREGISTERED_REASON in reasons or any(
            "battery" in r and "will drop" in r for r in reasons):
        return "critical"
    return "degraded" if reasons else "ok"


# When THIS add-on starts with no usable registrations, the GXW re-REGISTERs its
# ports on its own timer, and during that window "all ports down" is the
# expected state, not an outage, so the all-down CRITICAL is held back until it
# passes. Since v0.112.0 that is the exception: astdb lives in /data/state, so a
# restart restores the contacts and qualifies them within max_initial_qualify_time
# (9/9 reachable 4 s after Asterisk started, measured 2026-10-17). The window
# still opens on the first start of a new astdb, after an outage longer than a
# registration (120 s), or whenever a restored contact fails its qualify. Since
# v0.119.1 no gateway reading inside the window counts toward an alert, partial
# or whole (gateway_transition): each is still published, a PARTIAL outage as
# itself, and anything still down afterwards alerts on two samples read after
# it. Without this, every add-on restart fired "the GXW gateway
# likely lost power or its uplink" (observed repeatedly on 2026-08-03) — an alarm
# that names the wrong component and trains the reader to ignore it.
#
# ★ THE "~4.5 MINUTES" THIS COMMENT USED TO CLAIM IS REFUTED. Measured off the
# timestamped forensic log on 2026-08-30: "Asterisk Ready." 20:31:27 -> 8/8
# Reachable 20:32:17 = 50 SECONDS (contacts at +1, +2, +2, +9, +12, +13, +23,
# +47, +50 s). A second boot bounds it at <= 67 s. The old figure was folklore
# and it mattered: it made a 50-second delivery-loss window look like a
# 4.5-minute one, and it would have hidden a genuinely slow re-registration
# inside "normal".
#
# The VALUE deliberately stays at 360 s anyway. The measurement is n=2, and the
# asymmetry is stark: too long merely delays a CRITICAL for a gateway that is
# already down, while too short resurrects the false-alarm storm this grace was
# written to stop. 360 s is now a documented 5.4x margin over the slowest
# observed convergence, not a guess. The right long-term fix is to END the grace
# early once all ports have been seen up at least once, which removes the blind
# window entirely instead of tuning it.
GATEWAY_STARTUP_GRACE_S = 360


def classify_gateway(down_exts: list[str], gw_exts: list[str],
                     uptime_s: float | None = None,
                     cordless_dropped_too: bool = False) -> tuple[str, list[str]]:
    """(level, reasons) for the GXW, DERIVED from which of its FXS-port extensions
    are currently down per rtpmon's rollup. All ports down = the gateway itself
    dropped (critical); some down = degraded (a handset unplugged or a partial
    fault); none = ok.

    `uptime_s` is this service's own age. Inside GATEWAY_STARTUP_GRACE_S an
    all-down reading is reported as 'degraded' (still visible, still published)
    rather than a critical "the gateway lost power" claim. It is not raised as
    an alert: run() feeds no reading inside the grace to the alert
    (gateway_transition).

    `cordless_dropped_too`: the cordless, which is on Wi-Fi and not on the
    gateway, went down with the ports, by rtpmon's outage rule
    (dropped_together, host_outage). Then the critical names the Switchboard
    host or the network, not the gateway (2026-11-12: the host moved to a new address,
    every phone dropped, and this said the GXW "likely lost power or its
    uplink"). A cordless merely down in the same rollup is not enough: one
    asleep half an hour before the gateway lost power, or gone a sample
    before the outage began, did not drop with it. "Down", not "unregistered":
    the rollup's list also holds ports that are still registered but fail
    their qualify."""
    if not gw_exts:
        return "ok", []
    down = [e for e in gw_exts if e in set(down_exts or [])]
    if not down:
        return "ok", []
    if len(down) >= len(gw_exts):
        if uptime_s is not None and uptime_s < GATEWAY_STARTUP_GRACE_S:
            return "degraded", [
                f"all {len(gw_exts)} gateway ports still unregistered "
                f"{int(uptime_s)}s after start — normal while the GXW re-registers"]
        if cordless_dropped_too:
            return "critical", [
                f"all {len(gw_exts)} gateway ports down, and the cordless too — likely "
                "the Switchboard host or the network (a router or switch restart, an "
                "address change), not the GXW gateway"]
        return "critical", [f"all {len(gw_exts)} gateway ports down — the GXW gateway likely lost power or its uplink"]
    return "degraded", [f"{len(down)} of {len(gw_exts)} gateway ports down (exts {', '.join(down)})"]


_RANK = {"ok": 0, "degraded": 1, "critical": 2}


def health_transition(level: str, st: dict, min_cycles: int = 2,
                      fresh_evidence: bool = True) -> str:
    """One-shot, hysteretic device-alert state machine (mirrors rtpmon.outage_transition
    but for a 3-level single device). `st` carries {'cycles','level','alerted'}.
    Returns an event to notify on:
      'critical' / 'degraded' — fire once, after `min_cycles` consecutive unhealthy
        cycles at a level AT OR ABOVE the last alerted one (a worsening re-alerts);
      'recovered' — fire once when it returns to ok after having alerted AND a
        genuinely new measurement cleared it;
      'stale-clear' — same transition, but nothing was re-measured: the alert
        lapsed only because its evidence aged out of the judging window;
      '' — nothing.

    The recovered/stale-clear split matters more than it looks. classify_cordless
    flags a poor call only while it is INSIDE mos_window, so the level returns to
    'ok' on its own once the bad call is old enough — with nothing new observed.
    Reporting that as "recovered — back to normal" is an affirmative claim about
    the present made on no present evidence, and an operator who sees a recovery
    notification reasonably believes something was re-checked. Live on
    2026-09-01, a "cordless degraded: last call quality poor" was followed
    immediately by "cordless recovered: recovered" with no call in between.
    Silence would have been more honest; saying which of the two happened is
    better still.
    The consecutive-cycle gate rejects a single flaky poll (one dropped Wi-Fi frame,
    a transient API timeout).

    ★ AN ALERT RESTORED UNCONFIRMED (st["restored_unconfirmed"], v0.130.6) is one
    not shown before a restart while a card of it, or an earlier alert card of
    the device, may be in the drawer (_raise): its own card got no answer, or it
    was refused or not sent over a card that was shown or may have been. It is
    out, so a recovery closes it (and
    st["closing_unconfirmed"] tells _raise to say the alert may not have been
    shown); but the same level does not count as already announced, so an
    unhealthy device raises it again, as a fresh one would. One more than 7
    days old is restored the same way (v0.130.10, restore_latch), and if it was
    shown (st["announced"]) its recovery does not say it may not have been."""
    if level == "ok":
        st["cycles"] = 0
        st["level"] = "ok"
        if st.get("alerted"):
            # The level this recovery closes, for a close that is owed (_raise).
            st["cleared_level"] = st["alerted"]
            st["alerted"] = None
            if st.pop("restored_unconfirmed", False) and not st.get("announced"):
                st["closing_unconfirmed"] = True
            return "recovered" if fresh_evidence else "stale-clear"
        return ""
    # unhealthy (degraded/critical)
    if level == st.get("level"):
        st["cycles"] = st.get("cycles", 0) + 1
    else:
        st["cycles"] = 1
        st["level"] = level
    if st["cycles"] < min_cycles:
        return ""
    # A restored unconfirmed alert counts as not yet raised (see above).
    prev = None if st.pop("restored_unconfirmed", False) else st.get("alerted")
    # fire when we haven't alerted yet, or the situation escalated above what we alerted
    if prev is None or _RANK[level] > _RANK[prev]:
        st["alerted"] = level
        return level
    return ""


# How many distinct samples in a row must show the gateway unhealthy, or one of
# its ports down, for an alert.
GATEWAY_MIN_SAMPLES = 2


def another_port_down(event: str, level: str, st: dict, down: list[str]) -> str:
    """The event for a sample with the gateway ports `down`, of which the level
    alone made `event`: that one, or `level` again for a port the alert out does
    not name.

    ★ THE LEVEL ALONE HID THE SECOND DEAD PHONE (v0.131.2). One port down and
    seven down are both 'degraded', and health_transition fires again only when
    the level rises. With one port's alert out, nothing said that another had
    gone down until every port had, or rtpmon's fleet outage fired (5 of 9
    phones), and one port left down kept that alert out for as long.

    st["ports"] is the ports the alert out names, less those a later sample
    showed up: one that comes back and drops again is news. It is saved with the
    latch. st["port_runs"] counts, for each port down, the consecutive samples
    that show it so. A port the alert does not name fires at
    GATEWAY_MIN_SAMPLES of its own, whatever the level did meanwhile, and the
    new card names every port down then. A port that comes back while others
    stay down sends nothing, and a milder level alone still sends nothing.

    A first all-down sample waits for the next: "the GXW gateway likely lost
    power" is not said on one sample, however long some of the ports have been
    down. So does an alert restored to hold nothing back, which
    health_transition raises again itself. An alert saved by an earlier version
    names no ports, so it is raised once more if it is still out."""
    runs = st.get("port_runs") or {}
    runs = st["port_runs"] = {e: runs.get(e, 0) + 1 for e in down}
    named = [e for e in st.get("ports") or [] if e in runs]
    if (st.get("alerted") and not st.get("restored_unconfirmed")
            and not (level == "critical" and st["cycles"] < GATEWAY_MIN_SAMPLES)
            and any(n >= GATEWAY_MIN_SAMPLES and e not in named for e, n in runs.items())):
        event = st["alerted"] = level
    if event in ALERT_LEVELS:
        named = list(down)
    st["ports"] = named
    return event


def gateway_transition(level: str, st: dict, measured_at: float | None,
                       uptime_s: float | None = None, down: list[str] | None = None) -> str:
    """health_transition for the gateway, fed once per rtpmon sample.

    The gateway is judged on rtpmon's rollup, published every
    `poll_interval_s` (300 s by default), and this poller runs every 120 s, so
    two of its cycles usually read ONE sample. Counting cycles let a GXW
    reboot caught by a single sample (a firmware auto-install at 01:00, the
    weekly reboot) raise "all 8 gateway ports down" and its recovery a few
    minutes later. So the state advances only on a sample it has not been fed,
    told apart by `measured_at` (kept as st["sample"]): 'degraded' and
    'critical' need two consecutive distinct samples, and a recovery comes on
    the first new sample that reads 'ok'. A rollup with no `measured_at` (an
    older rtpmon) cannot be told apart, and advances the state every cycle, as
    before. The cordless's registration is counted by sample too
    (note_registration).

    `uptime_s` is this poller's age. Inside GATEWAY_STARTUP_GRACE_S no reading
    advances the state, and none is remembered, so the two samples behind an
    alert are both read after it, as for the cordless's registration. The
    grace's own 'degraded' reading is published, never raised. No uptime
    (direct callers) is past the grace.

    `down`: the gateway ports this sample shows down. One that the alert out
    does not name raises it again (another_port_down). None (direct callers)
    judges the level alone."""
    if uptime_s is not None and uptime_s < GATEWAY_STARTUP_GRACE_S:
        return ""
    if measured_at is not None and measured_at == st.get("sample"):
        return ""
    st["sample"] = measured_at
    event = health_transition(level, st, min_cycles=GATEWAY_MIN_SAMPLES)
    return event if down is None else another_port_down(event, level, st, down)


def clear_is_fresh(last_reasons: list[str] | None, call_end: float | None,
                   prev_end: float | None) -> bool:
    """Whether the cordless's return to 'ok' rests on a new measurement, given
    the reasons of its last unhealthy cycle.

    Only the call-quality reason can lapse: it holds while the poor call is
    inside mos_window and then clears on its own. Every other reason
    (registration, reachability, battery, Wi-Fi, the API) clears only on a new
    measurement (unread_reasons), so its clearing IS new evidence: a cordless
    that re-registers has recovered. Before v0.119.0 freshness was judged from the call end alone,
    so a clear of any of those with no newer call came out as "alert lapsed ...
    nothing new was measured". A poor call clears with fresh evidence only when
    a newer call was scored (`call_end` later than `prev_end`)."""
    if any(not r.startswith(MOS_REASON) for r in (last_reasons or [])):
        return True
    return call_end is not None and (prev_end is None or call_end > prev_end + 1)


def unread_reasons(reasons: list[str] | None, snap: dict) -> list[str]:
    """Those of `reasons` that the handset gave no new reading for in `snap`.

    Only the battery and the Wi-Fi are read one by one, each by a request of its
    own after the login, so either can be missing from a cycle that logged in. A
    missing reading is not a good one: through v0.130.1 it counted as one, and a
    cycle that could not read a nearly dead battery posted "Cordless recovered -
    back to normal". A poor call is not among them: it clears by ageing
    (clear_is_fresh)."""
    battery = snap.get("battery_pct") is not None or bool(snap.get("charging"))
    lost = snap.get("wifi_connected") is not None
    weak = snap.get("wifi_connected") is False or snap.get("wifi_signal") is not None
    return [r for r in reasons or []
            if (r.startswith(BATTERY_REASON) and not battery)
            or (r.startswith(WIFI_LOST_REASON) and not lost)
            or (r.startswith(WIFI_WEAK_REASON) and not weak)]


def reasons_after(st: dict, reasons: list[str], snap: dict | None = None) -> list[str]:
    """The reasons to keep on the cordless's alert state `st` after an unhealthy
    cycle that read `reasons` off `snap`: those, and with them what an alert out
    rests on and this cycle could not read.

    A cycle that could not log in and found nothing else wrong measured neither
    the call, the battery nor the Wi-Fi, so it replaces none of them. Through
    v0.130.0 it replaced a poor call, so one failed login on the poll before the
    call left mos_window made clear_is_fresh read the clear as "recovered",
    though no call had been measured again; through v0.130.1 it replaced the
    other two. On any other cycle a battery or Wi-Fi reason stays
    until it is read again (unread_reasons), and the registration until a
    sample shows the cordless registered (v0.130.10). Inside the startup grace
    an unregistered sample is no reason of its own, so a login refused there
    replaced it on a restored alert, and one blind read later the alert was
    closed as recovered with the cordless still off.

    Reasons all read well since (st["well"], still_unread) are not kept. A poor
    call alone is: clear_is_fresh tells its lapse from a recovery by it."""
    last = st.get("reasons") or []
    if st.pop("well", False) and any(not r.startswith(MOS_REASON) for r in last):
        last = []
    if not st.get("alerted"):
        return list(reasons)
    readings = (MOS_REASON, BATTERY_REASON, WIFI_LOST_REASON, WIFI_WEAK_REASON)
    if (len(reasons) == 1 and reasons[0].startswith(API_UNREADABLE)
            and last and all(r.startswith(readings) for r in last)):
        return list(last)
    off = [r for r in last if r == UNREGISTERED_REASON and r not in reasons
           and snap is not None and snap.get("sip_registered") is not True]
    return off + unread_reasons(last, snap or {}) + list(reasons)


def still_unread(st: dict, level: str, snap: dict, probed: bool) -> bool:
    """Whether this cycle's 'ok' is no reading for the state `st`, whose last
    unhealthy cycle rests on a battery or Wi-Fi reading that `snap` lacks
    (unread_reasons). What the cycle did read is then dropped from
    st["reasons"], and so it is while the registration stays among them; with
    nothing `probed` that is the registration alone.

    ★ With none of them missing the 'ok' closes the alert, unless run() holds
    it for the registration. That every reason was read well is then noted, as
    st["well"] (v0.130.11): it was not, so a 5% battery since read at 80% was
    critical again on the sensor, and held the close, on the next cycle that
    could not read it. The reasons themselves stay, for clear_is_fresh and the
    latch, and the next unhealthy cycle ends the note (reasons_after). It is
    not saved: after a restart they are read again. It stands for a missing
    reading only on a sample that shows the cordless registered: a cycle with
    no usable rollup would else close the alert having read neither."""
    if level != "ok" or st.get("level") not in ALERT_LEVELS:
        return False
    noted = st.get("well") and snap.get("sip_registered") is True
    missing = [] if noted else unread_reasons(st.get("reasons"), snap)
    left = [r for r in st.get("reasons") or []
            if (snap.get("sip_registered") is not True if r == UNREGISTERED_REASON
                else r in missing or not probed)]
    if missing or UNREGISTERED_REASON in left:
        st["reasons"] = left
    elif probed:
        st["well"] = True
    return bool(missing)


def login_note(snap: dict, st: dict) -> str | None:
    """The line to log about this cycle's login, or None. One line when a
    handset that answers stops letting the poller in, and another if why
    changes; `st` carries it from cycle to cycle. An unreachable handset has
    its own reason, and one not probed has no login."""
    if snap.get("api_ok"):
        st.clear()
        return None
    why = snap.get("api_error") if snap.get("reachable") else None
    if why is None or why == st.get("why"):
        return None
    st["why"] = why
    detail = snap.get("api_error_detail")
    return f"cordless login failed: {why}" + (f" ({detail})" if detail else "")


# --------------------------------------------------------------------------- #
# I/O helpers.
# --------------------------------------------------------------------------- #
def rollup_is_stale(attrs: dict, now: float | None = None,
                    tolerance: float = 2.5,
                    not_before: float | None = None) -> bool:
    """True when rtpmon's rollup is too old to derive gateway health from, or
    was measured before `not_before` (this poller's start).

    A pushed Home Assistant sensor never expires: if rtpmon dies (or its AMI
    wedges) while HA stays up, `sensor.switchboard_link_health` keeps its last
    good attributes forever. Deriving gateway health from that frozen snapshot
    reports whatever the fleet looked like when the poller stopped — green if it
    was green, and permanently 'degraded' if it stopped mid-restart, which is
    how a transient warm-up snapshot became a 4-minute false 'degraded' twice on
    2026-08-11.

    Staleness is judged against the rollup's OWN advertised poll interval
    (`poll_interval_s`), so changing link_health_interval cannot silently break
    this. A rollup with no timestamp is treated as fresh: an older rtpmon did
    not stamp it, and refusing to work with it would be a regression rather
    than a safety net.

    ★ AGE ALONE CANNOT SEE A RESTART (2026-10-14). The sensor outlives an add-on
    restart too, so the first rollup a new devhealth reads can be the PREVIOUS
    rtpmon's last one: young enough to pass the age test, and a picture of the
    plant from before the restart. After the v0.110.1 restart rtpmon's first
    cycle found AMI down and published nothing, so devhealth's first cycle read
    the rollup measured at 02:39:36Z, two minutes before the restart, and
    published gateway health 'ok, 8 of 8' while all eight ports were down
    (02:41:54Z and 02:42:09Z). Had AMI stayed down, that picture would have
    been trusted until 2.5 intervals (750 s) past its measurement. A rollup
    measured before `not_before` therefore counts as stale until rtpmon
    publishes again, and the caller says 'unknown'. That only ever replaces a
    reading with 'unknown', which resets the alert counter rather than
    advancing it, so it cannot raise an alert. `measured_at` is stamped to the
    whole second, truncated, so a stamp counts as earlier only when its whole
    second ended before `not_before`; one in the same second gets the benefit
    of the doubt.

    This poller's start stands in for "measured by a different rtpmon", and the
    stand-in has two edges. Both read 'unknown', so neither can raise an alert.
    rtpmon and devhealth start in parallel (each depends only on
    init-switchboard), so the NEW rtpmon's first rollup can also predate this
    process by more than that second. It reads 'unknown' until rtpmon publishes
    again, one warm-up poll (15 s) later while the fleet is still converging,
    which delays by one cycle the alert for a gateway that really is down. And
    when devhealth alone restarts (s6 bringing back this service by itself)
    while rtpmon keeps running, rtpmon's current rollup reads 'unknown' the
    same way until its next publish, at most one link_health_interval."""
    stamped = attrs.get("measured_at")
    if not stamped:
        return False
    try:
        when = datetime.datetime.fromisoformat(str(stamped))
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    if not_before is not None and when.timestamp() + 1.0 <= not_before:
        return True
    try:
        interval = float(attrs.get("poll_interval_s") or 300)
    except (TypeError, ValueError):
        interval = 300.0
    now_ts = now if now is not None else datetime.datetime.now(
        datetime.timezone.utc).timestamp()
    return (now_ts - when.timestamp()) > max(60.0, interval * tolerance)


def read_rollup(not_before: float | None = None) -> dict | None:
    """rtpmon's rollup sensor's attributes (the reliable, already-gathered
    registration signal), or None if unavailable (HA down / rtpmon off) OR if the
    rollup is stale — a frozen snapshot is worse than no reading, because the
    caller republishes it as current health. `not_before` is passed to
    rollup_is_stale(): run() gives its own start, so a rollup the previous
    instance measured is not read as this one's.

    run() reads it ONCE per cycle, so the cordless's registration and the
    gateway's ports are judged on the same rtpmon sample."""
    try:
        import ha_client
        s = ha_client.get_state("sensor.switchboard_link_health")
    except Exception:
        return None
    if not s:
        return None
    a = s.get("attributes", {}) if isinstance(s, dict) else {}
    if not isinstance(a, dict):
        return None
    if rollup_is_stale(a, not_before=not_before):
        # Say which test it failed: "stale" alone reads oddly beside a stamp
        # two minutes old.
        why = "too old" if rollup_is_stale(a) else "measured before this poller started"
        sys.stderr.write("[switchboard-devhealth] link-health rollup is stale "
                         f"(measured_at={a.get('measured_at')}, {why}); skipping gateway "
                         "and cordless registration health this cycle\n")
        return None
    return a


def rollup_down_exts(attrs: dict) -> list[str]:
    """The rollup's currently-down extensions: unreachable (registered but failing
    its qualify, or unregistered) plus offline (unregistered), de-duplicated."""
    exts = list(attrs.get("unreachable_exts", []) or []) + list(attrs.get("offline_exts", []) or [])
    return [str(e) for e in dict.fromkeys(exts)]  # de-dup, stringify


def _ext_set(attrs: dict, key: str) -> set:
    return {str(e) for e in (attrs.get(key) or [])}


def cordless_registration(attrs: dict | None, ext: str) -> bool | None:
    """The cordless's SIP registration per the rollup: False when `ext` is in
    offline_exts, True when the rollup shows it registered (unreachable but not
    offline, or reachable with a measured RTT in other_rtt_ms), and None when
    that is not known: no usable rollup, no cordless_ext, an extension that has
    never registered, or one the rollup does not mention (such as a reachable
    phone whose first RTT is not in yet). None never raises an alert."""
    ext = str(ext or "").strip()
    if not ext or not isinstance(attrs, dict):
        return None
    if ext in _ext_set(attrs, "never_registered_exts"):
        return None
    if ext in _ext_set(attrs, "offline_exts"):
        return False
    other = attrs.get("other_rtt_ms")
    if ext in _ext_set(attrs, "unreachable_exts") or (
            isinstance(other, dict) and ext in {str(k) for k in other}):
        return True
    return None


def cordless_down_in(attrs: dict | None, ext: str) -> bool:
    """True when the rollup has the cordless down (unreachable or offline), the
    same union the gateway's ports are judged on. A never-registered extension
    is not down."""
    ext = str(ext or "").strip()
    if not ext or not isinstance(attrs, dict):
        return False
    return (ext not in _ext_set(attrs, "never_registered_exts")
            and ext in set(rollup_down_exts(attrs)))


def rollup_measured_at(attrs: dict | None) -> float | None:
    """The rollup's `measured_at` as an epoch, or None without a usable stamp."""
    stamped = (attrs or {}).get("measured_at")
    if not stamped:
        return None
    try:
        when = datetime.datetime.fromisoformat(str(stamped))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.timestamp()


def note_registration(st: dict, registered: bool | None,
                      measured_at: float | None) -> int:
    """Count the consecutive distinct rollup samples that show the cordless
    unregistered, and return the count (see REGISTRATION_MIN_SAMPLES).

    `st` carries {"n": the count, "at": the `measured_at` of the newest sample
    counted}. A sample is told from the last one by its `measured_at`, so a
    rollup read again on a later cycle counts once; one with no stamp never
    advances the count. A sample showing it registered resets the count: that
    is the recovery, and it is always a fresh sample. Unknown registration (no
    usable rollup) resets a count that has not yet reached the minimum, so the
    samples on either side of a blind cycle are not taken for consecutive
    ones; a count at the minimum is kept, and run() holds the alert it raised
    until a fresh sample says either way."""
    n = st.get("n", 0)
    if registered is None:
        if n < REGISTRATION_MIN_SAMPLES:
            st["n"], st["at"] = 0, None
        return st.get("n", 0)
    if registered:
        st["n"], st["at"] = 0, measured_at
        return 0
    if measured_at is not None and measured_at != st.get("at"):
        st["n"], st["at"] = n + 1, measured_at
    return st.get("n", 0)


def note_down_run(run: dict, down: bool | None, at: float) -> None:
    """Keep when a device's current down run began, by rollup time.

    run["since"] is the `measured_at` of the run's first rollup, or None: while
    the device is up, and also when the run's start was not seen, because it was
    already down at this process's first reading or was first seen down after a
    cycle with no usable rollup. `down` None is such a cycle. A run whose start
    was not seen can never be called simultaneous with another."""
    if down is None:
        if run.get("since") is None:
            run["seen_up"] = False
        return
    if not down:
        run["seen_up"], run["since"] = True, None
    elif run.get("since") is None and run.get("seen_up"):
        run["since"] = at


def down_run_readings(attrs: dict, cordless_ext: str, gw_exts: list) -> dict:
    """What one rollup sample says for each down run (note_down_run): True down,
    False up, None no reading.

    ★ A phone rtpmon has not checked yet (`pending_exts`) is no reading, not "up"
    (v0.130.3). Right after a restart every phone is pending, and the contacts
    Asterisk holds then are the ones it saved before the restart: read as up, a
    device that was already down would count as seen up, and its down run as one
    seen to start. A device the sample already shows down stays down."""
    pending = _ext_set(attrs, "pending_exts")
    down = set(rollup_down_exts(attrs))
    gw = {str(e) for e in gw_exts}
    cordless = cordless_down_in(attrs, cordless_ext)
    if not cordless and cordless_ext and str(cordless_ext).strip() in pending:
        cordless = None
    ports = bool(gw) and gw <= down
    if not ports and gw & pending:
        ports = None
    fleet = fleet_outage_in(attrs)
    if not fleet and pending:
        fleet = None
    return {"cordless": cordless, "ports": ports, "fleet": fleet}


def unread_gateway_ports(attrs: dict, gw_exts: list, down: list) -> list:
    """The gateway ports the rollup lists as not yet checked by Asterisk
    (`pending_exts`) and does not already show down, in gw_exts order."""
    pending = _ext_set(attrs, "pending_exts")
    shown = {str(e) for e in down}
    return [str(e) for e in gw_exts if str(e) in pending and str(e) not in shown]


def gateway_unread(attrs: dict, gw_exts: list, down: list,
                   settled: bool = True) -> list:
    """The gateway ports not yet checked by Asterisk when they leave the sample
    blind, else []. Such a port counts as up only in steady state, where it is
    a phone that has just registered again, which is a sign of life: `settled`
    (this poller past its start-up grace, and no gateway alert out, except one
    restored to hold nothing back when the sample is unhealthy) and beside a
    port that answers. Otherwise the sample cannot tell what the unchecked
    ports are: every port down or unchecked; just after a restart, when the
    contacts are the ones saved before it; or with an alert out, which may rest
    on exactly those ports.

    Through v0.130.3 the rule was "counting them down would make the level
    critical". Inside the grace all ports down is only 'degraded', so the first
    sample after an add-on restart (every port unchecked) was published 'ok, 8
    of 8 up'; and with a 'degraded' alert out, its dead ports unchecked and the
    others answering, the sample read 'ok' and sent a recovery, then the same
    alert again (v0.130.4 review)."""
    pending = unread_gateway_ports(attrs, gw_exts, down)
    covered = {str(e) for e in down} | set(pending)
    answering = any(str(e) not in covered for e in gw_exts)
    return [] if settled and answering else pending


# rtpmon's fleet-outage threshold (rtpmon/poller.py OUTAGE_MIN_PORTS and
# outage_threshold): half the phones that have ever registered, rounded up, and
# never fewer than this. test_devhealth holds fleet_outage_in to rtpmon's
# is_mass_outage on every combination of the nine phones.
OUTAGE_MIN_PORTS = 3


def fleet_outage_in(attrs: dict | None) -> bool | None:
    """Whether the rollup sample is a fleet outage by rtpmon's rule
    (is_mass_outage): at least half the phones that have ever registered
    (`expected`), and at least OUTAGE_MIN_PORTS, are down, never-registered
    extensions left out. None when the rollup does not say how many have
    registered."""
    if not isinstance(attrs, dict):
        return None
    expected = attrs.get("expected")
    if not isinstance(expected, int):
        return None
    never = _ext_set(attrs, "never_registered_exts")
    down = {e for e in rollup_down_exts(attrs) if e not in never}
    return expected > 0 and len(down) >= max(OUTAGE_MIN_PORTS, (expected + 1) // 2)


def dropped_together(cordless_run: dict, ports_run: dict, fleet_run: dict,
                     interval_s: float) -> bool:
    """rtpmon's outage_cause_is_host, in rollup time: the fleet outage
    (`fleet_run`, fleet_outage_in) began on a sample in which the cordless was
    up and a port still answered, and the cordless and every port were down by
    its second sample, the one rtpmon's alert fires on (`interval_s`, rtpmon's
    poll interval, with half an interval for jitter). That is what a router
    restart or a host address change does to both paths at once. All three
    starts must have been seen. Runs that began on one sample carry its one
    `measured_at`.

    Anchored on the outage's start, as rtpmon's rule is (the sample before the
    outage), not on the last port's drop. Anchored on that drop, the cordless
    dropping with a first wave of ports that was already an outage (four ports
    and the cordless, 5 of 9) read as a sample early, and this alert named the
    gateway while rtpmon's card and push named the host. Before that, a window
    of a rollup either way had a cordless that left the Wi-Fi a sample before
    the gateway lost power name the host here and the gateway in rtpmon."""
    c, p, m = (r.get("since") for r in (cordless_run, ports_run, fleet_run))
    if c is None or p is None or m is None:
        return False
    late = m + 1.5 * interval_s
    return m <= c <= late and m <= p <= late


def host_outage(st: dict, readings: dict, runs: dict, interval_s: float) -> bool:
    """Whether an all-down sample names the Switchboard host or the network:
    dropped_together, or the latest CRITICAL of this same fleet outage named
    them (st["host"], saved with the latch) and this sample does not show the
    cordless up. One not checked yet is no reading, as in down_run_readings.

    ★ THE CAUSE ANNOUNCED STANDS FOR ITS OUTAGE (v0.131.2), as rtpmon's does.
    One port that answers for a sample and drops again starts the ports' run
    afresh, later than dropped_together allows. The sensor then blamed the
    gateway, and so would the card another_port_down raises for that port, in
    place of the one that had the cause right."""
    if readings["fleet"] is False:
        st.pop("host", None)
    return (dropped_together(runs["cordless"], runs["ports"], runs["fleet"], interval_s)
            or bool(st.get("host") and readings["cordless"] is not False))


def resolve_cordless_ip(cordless_ext: str, fallback_ip: str) -> str:
    """The cordless's CURRENT IP, taken from its live SIP registration so a
    DHCP-moved handset is auto-followed without editing cordless_ip. rtpmon
    publishes the registered contact IP as ``contact_ip`` on
    sensor.switchboard_link_<ext>; use it when present, otherwise fall back to the
    configured static IP (also covers: no cordless_ext set, HA down, rtpmon off,
    or the cordless de-registered)."""
    if not cordless_ext:
        return fallback_ip
    try:
        import ha_client
        s = ha_client.get_state(f"sensor.switchboard_link_{cordless_ext}")
    except Exception:
        return fallback_ip
    ip = (s.get("attributes", {}) or {}).get("contact_ip") if isinstance(s, dict) else None
    return str(ip).strip() if ip else fallback_ip


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _poll_interval() -> int:
    """This poller's own cadence — the same floor run() applies."""
    return max(30, _env_int("DEVICE_HEALTH_INTERVAL", 120))


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _freshness() -> dict:
    """Freshness stamp for every sensor this poller pushes.

    A pushed Home Assistant sensor never expires. rollup_is_stale() above closes
    the case where ONE poller dies while another survives to notice and say
    "unknown" out loud — but nothing inside the add-on can close the case where
    the ADD-ON ITSELF is gone: no code is left running to publish anything, so
    every sensor simply freezes at its last value and keeps asserting it.

    That is not hypothetical. Through the 60-minute whole-host outage of
    2026-08-25 the PBX did not exist, yet `cordless_health` read "ok" and
    `trunk_health` read "Registered" for the entire hour — no 'unavailable', no
    'unknown', no gap marker. Anything reading those sensors during the outage
    got positive confirmation that a dead phone system was healthy.

    Only a consumer OUTSIDE the add-on can detect that, by comparing this stamp
    against now. `link_health` already carried it; the categorical health
    sensors — the ones a human or an automation actually trusts — did not.
    """
    return {"measured_at": _now_iso(), "poll_interval_s": _poll_interval()}


def _thresholds() -> dict:
    return {
        "battery_crit": _env_int("CORDLESS_BATTERY_CRIT", 15),
        "battery_warn": _env_int("CORDLESS_BATTERY_WARN", 30),
        "wifi_min": _env_int("CORDLESS_WIFI_MIN", 2),
        "mos_min": float(os.environ.get("CORDLESS_MOS_MIN", "3.4") or 3.4),
        "mos_window": _env_int("CORDLESS_MOS_WINDOW_S", 900),  # only a call within 15 min counts
    }


def _publish_cordless(level: str, reasons: list[str], snap: dict,
                      th: dict | None = None) -> None:
    try:
        import ha_client
    except Exception:
        return
    attrs = {
        "friendly_name": "Cordless health",
        "icon": "mdi:phone-in-talk" if level == "ok" else ("mdi:phone-alert" if level == "critical" else "mdi:phone-cog"),
        "reasons": reasons,
        # On the LAN (TCP 443 or the admin API), not SIP. None when the handset
        # was not probed at all (no IP to probe), which is unknown, not down.
        "reachable": (None if snap.get("reachable") is None and not snap.get("api_ok")
                      else bool(snap.get("reachable") or snap.get("api_ok"))),
        # Registered with Switchboard, per rtpmon's rollup (v0.119.0): True,
        # False, or None when the rollup cannot say. A distinct name, because
        # `reachable` above already means the LAN.
        "sip_registered": snap.get("sip_registered"),
        # kept even though it now equals the state: consumers keyed on
        # attributes.health while the state was the battery %.
        "health": level,
        # The handset's Account 1 dial plan against the one the numbering
        # needs (cordless_dial_plan): matches, differs or unknown. Always
        # present; the plan text itself is never published.
        "dial_plan": (snap.get("dial_plan") if snap.get("dial_plan") in DIAL_PLAN_VERDICTS
                      else "unknown"),
    }
    # last_mos_age_s was measured every cycle and never published: on
    # 2026-09-14 the sensor read 'ok' beside last_mos 2.2 with nothing to say
    # whether that call was two minutes or two hours old.
    for k in ("battery_pct", "charging", "battery_health", "wifi_connected", "wifi_signal",
              "wifi_ssid", "last_mos", "last_mos_age_s"):
        if snap.get(k) is not None:
            attrs[k] = snap[k]
    # A low score the ledger does not support is SHOWN, not hidden — it simply
    # does not degrade the state (classify_cordless). Always a bool beside
    # last_mos, so "false" is a statement rather than a missing key.
    if th is not None and snap.get("last_mos") is not None:
        attrs["last_mos_uncorroborated"] = bool(
            snap["last_mos"] < th["mos_min"]
            and snap.get("last_mos_ledger_tx") != "impaired")
    # The state is ALWAYS the level word. It used to be the battery % whenever
    # the battery read succeeded, which made a battery-driven 'critical'
    # invisible in the state itself (live 2026-08-03: battery 3% discharging
    # still showed state '3'; 'critical' only appeared once the handset died
    # and the read failed). The % remains as the battery_pct attribute; no
    # unit_of_measurement, since the state is no longer numeric.
    attrs.update(_freshness())
    ha_client.set_state("sensor.switchboard_cordless_health", level, attrs)


def _publish_gateway(level: str, reasons: list[str], down: list[str], gw_exts: list[str],
                     sampled_at: str | None = None) -> None:
    """`sampled_at`: the link-health sample's own `measured_at`, the reading this
    level rests on. `measured_at` beside it is this publish, whose age says
    whether the add-on is alive; the sample can be 750 s older. On 2026-12-21 the
    sensor read critical until 01:06:24 with a current stamp, five minutes after
    the last port was back, because no newer sample had been taken."""
    try:
        import ha_client
    except Exception:
        return
    ha_client.set_state("sensor.switchboard_gateway_health", level, {
        "friendly_name": "GXW gateway health",
        "icon": "mdi:router-network" if level == "ok" else "mdi:router-network-wireless",
        "ports_total": len(gw_exts),
        "ports_up": len(gw_exts) - len([e for e in gw_exts if e in set(down or [])]),
        "down_exts": [e for e in gw_exts if e in set(down or [])],
        "reasons": reasons,
        "health": level,
        "sampled_at": sampled_at,
        **_freshness(),
    })


def _publish_gateway_unknown(reason: str, gw_exts: list[str]) -> None:
    """Publish gateway health as an explicit ``unknown``.

    A pushed Home Assistant sensor never expires, so simply NOT publishing keeps
    the last value on the dashboard — green stays green while the monitor has
    gone blind. v0.51.0 added the staleness check but then just skipped the
    cycle, which is the same fail-open shape the check was written to close.
    Saying "unknown" out loud is the whole point."""
    try:
        import ha_client
    except Exception:
        return
    ha_client.set_state("sensor.switchboard_gateway_health", "unknown", {
        "friendly_name": "GXW gateway health",
        "icon": "mdi:router-network-off",
        "ports_total": len(gw_exts),
        "reasons": [reason],
        "health": "unknown",
        "sampled_at": None,      # no sample stands behind this
        **_freshness(),
    })


_retry_missing_logged = False


def _send(ha_client, message: str, title: str, nid: str, keep_for: float = 0,
          at: float | None = None) -> bool | None:
    """Every alert this poller raises goes through here. The alert is raised once,
    on a transition, so one Home Assistant refusal used to lose it for good
    (2026-11-07: three alerts got a 502 while Core restarted after a host reboot).
    notify_retry keeps a refused alert and run() re-posts it each cycle.
    `keep_for`: how long to keep it, in place of notify_retry's hour (a close
    that is owed, see _raise). `at`: when the event it reports happened, if
    not now (a close posted after a restart), by which a later card names it."""
    global _retry_missing_logged
    try:
        import notify_retry
    except ImportError as e:
        if not _retry_missing_logged:
            _retry_missing_logged = True
            print(f"[devhealth] notify_retry unavailable ({e}); alerts are sent "
                  "once, with no retry", flush=True)
        result = ha_client.notify(message, title=title, notification_id=nid)
        return None if result is None else bool(result)
    # Each keyword only when it is needed.
    kw: dict = {"keep_for": keep_for} if keep_for else {}
    if at is not None:
        kw["at"] = at
    return notify_retry.send(ha_client, message, title, nid, tag="devhealth", **kw)


def _flush_notifications() -> None:
    """Re-post the alerts Home Assistant refused earlier (see _send)."""
    try:
        import ha_client
        import notify_retry
    except ImportError:
        return
    try:
        notify_retry.flush(ha_client, tag="devhealth")
    except Exception as e:  # noqa: BLE001 — never let a retry stop the poll
        print(f"[devhealth] notification retry error: {e}", flush=True)


# The closing card of an alert restored unconfirmed (see health_transition).
# True of each way a latch is saved unconfirmed (_raise): the alert's own card
# got no answer, it was refused or not sent while an earlier alert card of the
# device was shown or may have been, or the process stopped before what became
# of its post was saved, when Home Assistant may even have accepted it
# (v0.130.9). So it says what is recorded, not what was confirmed.
UNCONFIRMED_NOTE = " The latest alert is not recorded as shown, so it may not have been."
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _dated(ts: float) -> str:
    """'20:30 on Mon 14 Dec', local time. Always dated: a close owed can be up to
    ALERT_STATE_MAX_AGE_S old, and the add-on log carries no dates. Names
    from fixed lists, so the locale cannot change them. Never raises: a time
    the platform cannot convert reads "an unknown time" (the loaders bound
    what reaches here; this is the backstop)."""
    try:
        t = time.localtime(ts)
    except (OverflowError, OSError, ValueError):
        return "an unknown time"
    return (f"{t.tm_hour:02d}:{t.tm_min:02d} on {_DAYS[t.tm_wday]} {t.tm_mday} "
            f"{_MONTHS[t.tm_mon - 1]}")


def _alerts_on() -> bool:
    return os.environ.get("DEVICE_HEALTH_ALERTS", "true").lower() not in ("false", "0", "no")


def _notify(device: str, event: str, reasons: list[str],
            earlier_unconfirmed: bool = False, keep_for: float = 0,
            owed: dict | None = None) -> bool | None:
    """Post a device's card. True when Home Assistant accepted it on this call
    (the latch records it as shown); None when it was sent and not answered
    (it may exist: the latch records it as unconfirmed); False when alerts are
    off, or the card was refused, whether or not notify_retry kept it.
    `earlier_unconfirmed`: a recovery that closes an alert restored
    unconfirmed, whose card may never have been shown. `keep_for`: see _send.
    Event "closed" (v0.130.7) is the close owed `owed` posted after a restart
    (see _raise): it says when the alert cleared, in the past tense, and makes
    no claim about the device now."""
    note = UNCONFIRMED_NOTE if earlier_unconfirmed else ""
    if not _alerts_on():
        return False
    try:
        import ha_client
    except Exception:
        return False
    nid = f"switchboard_{device}_health"
    label = "Cordless" if device == "cordless" else "GXW gateway"
    if event == "closed":
        o = owed or {}
        lapsed = o.get("event") == "stale-clear"
        what = ("lapsed", "its evidence aged out, and nothing new was measured") if lapsed \
            else ("cleared", f"the {device} read healthy again")
        name = "cordless" if device == "cordless" else label     # mid-sentence
        return _send(ha_client,
                     f"The {name} {o.get('level')} alert {what[0]} at "
                     f"{_dated(o.get('cleared', 0))}: {what[1]}. No card saying so is "
                     "recorded as shown."
                     f"{UNCONFIRMED_NOTE if o.get('unconfirmed') else ''}",
                     f"Switchboard: {label.lower()} alert {what[0]}", nid, keep_for,
                     at=o.get("cleared"))
    if event == "recovered":
        return _send(ha_client, f"{label} recovered — back to normal.{note}",
                     f"Switchboard: {label.lower()} OK", nid, keep_for)
    if event == "stale-clear":
        # NOT "back to normal" -- nothing was re-measured. Say what actually
        # happened so the reader does not infer a fresh all-clear.
        return _send(ha_client,
                     f"The {label.lower()} alert cleared because its evidence aged out — "
                     "nothing new was measured. Treat the current state as unknown until "
                     f"the next call.{note}",
                     f"Switchboard: {label.lower()} alert lapsed", nid, keep_for)
    why = "; ".join(reasons) or event
    title = f"Switchboard: {label.lower()} {'CRITICAL' if event == 'critical' else 'degraded'}"
    return _send(ha_client, f"{label} {event}: {why}", title, nid)


# --------------------------------------------------------------------------- #
# The alert latches, kept across a restart (v0.119.1).
# --------------------------------------------------------------------------- #
# ★ A CARD THE PREVIOUS PROCESS RAISED WAS NEVER CLOSED. The gateway's and the
# cordless's alert states (gst, cst) lived in run()'s memory only. After an
# add-on restart, a device that recovered before the new process raised an
# alert of its own got no recovery: the first 'ok' found nothing alerted, and
# the card ("GXW gateway critical: ...") stayed in the drawer. The gateway's
# startup grace, in which no reading counts, widened that window. rtpmon keeps
# its fleet-outage latch the same way (link-outage.json, load_outage_alerted).
#
# Saved per device: the level alerted, its reasons (the cordless's hold rules
# and clear_is_fresh read them), the ports a gateway alert names and whether its
# outage was put down to the host (v0.131.2, another_port_down and
# host_outage), when it was raised, whether its card was
# SHOWN, the host boot it was raised on, and, for a poor call alone, the end
# of the call it rests on (clear_is_fresh tells a lapse from a recovery by
# it). A latch is restored as shown when its card was shown: Home Assistant
# accepted it, or notify_retry posted it later (run() asks notify_retry.status
# after each flush). One raised with device_health_alerts off, refused and
# lost with the process before its retry, or given up on by the retry, is not
# "already out": the restarted process raises the condition again if it
# persists. No counter is saved (cycles, the gateway's last sample fed, the
# registration count, the down runs), so counting starts over.
#
# ★ v0.130.6: ONE NOT SHOWN WHILE A CARD MAY BE IN THE DRAWER IS RESTORED TOO,
# as unconfirmed: its own card got no answer (v0.130.5: it may have landed),
# or it was refused or not sent while an earlier alert card of the device was
# shown or may have been (st["card_out"], see _raise). Forgotten, it left a
# card that had landed in the drawer after the device recovered.
# restore_latch marks it: a recovery closes it, and a device still unhealthy
# raises it again.
#
# ★ v0.130.7: NOR IS A CLOSE THAT HAS NOT LANDED. The latch was cleared when
# the recovery fired, whatever became of its card. A recovery card refused or
# unanswered and lost with the process, one given up on by notify_retry after
# its hour, or one not sent while alerts were off, left the alert card in the
# drawer for good. While an alert card may be in the drawer (st["card_out"])
# and no recovery card has been accepted, the close is OWED (st["owed"]: the
# level it closes, when, how, and whether the alert itself was shown). Its
# recovery card is kept by notify_retry for up to ALERT_STATE_MAX_AGE_S after
# the clear; the cleared latch carries it ("owed"), and a restarted process
# posts it in the past tense ("closed", see _notify), once alerts are on. It
# is given up on, with a line saying the alert card may still be up, when
# that window ends: by notify_retry, by _owed_expired for one nothing
# retries, or at a start (load_alert_latches). Posted after a restart, it is
# named by a later card at its clear time, not its write time (`at`).
#
# ★ v0.130.9: THE LATCHES ARE SAVED BEFORE EACH POST AS WELL AS AFTER IT. They
# were saved at the end of a cycle, after its cards had been posted and its
# devices probed. An add-on stopped in between (an update, a restart, a
# crash) left latches that did not know of a card that had landed: an alert's
# stayed up if the device was well again by the next start, and a recovery's
# left the alert latched, so one that began before the restarted process had
# seen the device well was held as already announced. So first the latch says
# what may be true during the post (st["posting"]: an alert, or a retry of its
# card, not shown and unconfirmed; a recovery, cleared, its close owed if an
# alert card may be up), then what became of it.
#
# ★ v0.130.10: NOR IS AN ALERT MORE THAN 7 DAYS OLD FORGOTTEN. It was, so that
# it held no new alert back. Correcting what kept the device unhealthy (a wrong
# cordless_password or address in the options) takes a restart, so the first
# start after the 7 days can be the one that finds it healthy: nothing closed
# the card, and it could stay until it was dismissed or Home Assistant
# restarted. Raised on this very boot, such an alert is now restored as an
# unconfirmed one is (restore_latch): a recovery closes it, and a device still
# unhealthy raises it again, at any level. From another boot, or where either
# boot id is unknown, it is ignored as before: the drawer may have been emptied
# since.
#
# ★ ONE RAISED BEFORE A HOST REBOOT IS NOT RESTORED. Home Assistant Core keeps
# persistent notifications in memory, and it restarted with the host, so the
# card is gone. Restored, the latch took a device still down for an alert
# already out and no card came for as long as it stayed down; one already
# back got a recovery for a card nobody held. The kernel's boot id
# (BOOT_ID_PATH; a container shares the host kernel's) is saved with each
# alert, and a latch from another boot is not restored. Where it cannot be
# read, now or when the alert was saved, a reboot cannot be told from an
# add-on restart, and the latch is judged as before.
#
# ★ NO VALUE IN THE FILE CAN STOP THE LOOP. /data/state is writable
# by the asterisk user, and this runs as root. A latch dated 1e400 (infinity)
# passed the age check (now minus infinity is below any bound), was restored,
# and run()'s start raised OverflowError saving it back as an integer: devhealth
# died at every start, and s6 restarted it into the same file. A time too large
# for a float and a file nested too deep to parse stopped it too. So a time is
# trusted only as a finite number, and a date only between 7 days ago (any time
# ago on this very boot) and now (an alert is dated when it is raised, never
# later); anything else is a latch ignored, and the first cycle writes over it.
# The save never writes through a name planted in the directory (see
# save_alert_latches), and the read never reads through one: a link, a FIFO or
# a file past ALERT_STATE_MAX_BYTES is a file that cannot be read (see
# read_alert_latches), as at devhealth's other reads from /data/state.
ALERT_STATE_MAX_AGE_S = 7 * 86400
# A close owed past its window is given up on at a start, with a dated line,
# only when it cleared within this long: within a year, a day and month name
# one date, and a time far back (a corrupt file) is not passed to localtime.
OWED_AGED_MAX_S = 365 * 86400
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
ALERT_LEVELS = ("degraded", "critical")
_LATCH_DEVICES = ("cordless", "gateway")


def _alert_state_path() -> str:
    return os.environ.get("SWITCHBOARD_DEVHEALTH_ALERTS") or "/data/state/devhealth-alerts.json"


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _finite(v) -> bool:
    """A number that is a finite float: not a bool, NaN or an infinity, nor
    an integer too large for a float."""
    try:
        return _number(v) and math.isfinite(v)
    except OverflowError:
        return False


def read_boot_id(path: str | None = None) -> str | None:
    """The host's boot id (BOOT_ID_PATH), or None when it cannot be read.
    Never raises."""
    try:
        with open(path or BOOT_ID_PATH, encoding="ascii") as fh:
            return fh.read().strip() or None
    except (OSError, ValueError):
        return None


def latch_record(st: dict, boot: str | None = None) -> dict:
    """What is saved for one device's alert state `st` (see above), raised on
    host boot `boot` (None: unknown): the cleared latch when no alert is
    out."""
    alerted = st.get("alerted")
    if alerted not in ALERT_LEVELS:
        rec = {"alerted": None, "reasons": [], "at": None, "announced": False, "call_end": None}
        # A close owed (v0.130.7; see _raise). Written only then, so every
        # other cleared record is the one earlier versions wrote; they skip a
        # cleared record, so one going back to them ignores it.
        owed = st.get("owed")
        if (isinstance(owed, dict) and owed.get("level") in ALERT_LEVELS
                and _finite(owed.get("cleared"))):
            rec["owed"] = {"level": owed["level"], "cleared": int(owed["cleared"]),
                           "event": "stale-clear" if owed.get("event") == "stale-clear"
                           else "recovered",
                           "unconfirmed": owed.get("unconfirmed") is True, "boot": boot}
        return rec
    reasons = [str(r) for r in st.get("reasons") or []]
    at, end = st.get("at"), st.get("mos_call_end")
    # clear_is_fresh reads the call's end only when no other reason is out.
    mos_only = all(r.startswith(MOS_REASON) for r in reasons)
    announced = bool(st.get("announced"))
    rec = {"alerted": alerted, "reasons": reasons, "at": int(at) if _number(at) else None,
           "announced": announced,
           "call_end": end if mos_only and _number(end) else None, "boot": boot}
    # Not shown while a card may be in the drawer (v0.130.6; see _raise and
    # restore_latch), or while its card is being posted (v0.130.9). Written
    # only when true.
    if not announced and (st.get("unconfirmed") or st.get("posting")):
        rec["unconfirmed"] = True
    # The gateway ports the alert names (v0.131.2; see another_port_down). The
    # cordless has none, and earlier versions pass over the key.
    if "ports" in st:
        rec["ports"] = list(st["ports"])
    # The cause its fleet outage was given (v0.131.2; see host_outage), not
    # read back from the reasons: they outlive the outage while one port stays
    # down, and a 'degraded' card within it does not name the cause.
    if st.get("host"):
        rec["host"] = True
    return rec


def _latch_trusted(rec: dict, now: float, boot: str | None = None) -> bool:
    """Shown, or not shown while a card of it may be in the drawer (v0.130.6:
    restored unconfirmed, see restore_latch and _raise); either way well
    formed and dated within the bound, or raised on this very host boot
    `boot`, however long ago (v0.130.10). Any other is not trusted: no card
    of it is known to be in the drawer, and the alert is raised afresh if it is
    still out."""
    reasons, at, end = rec.get("reasons"), rec.get("at"), rec.get("call_end")
    shown = rec.get("announced") is True or rec.get("unconfirmed") is True
    return (rec.get("alerted") in ALERT_LEVELS and shown
            and _finite(at) and 0 <= now - at
            and (now - at <= ALERT_STATE_MAX_AGE_S
                 or (boot is not None and rec.get("boot") == boot))
            and isinstance(reasons, list) and all(isinstance(r, str) for r in reasons)
            and (end is None or _finite(end))
            and (rec.get("boot") is None or isinstance(rec.get("boot"), str)))


def owed_trusted(owed, now: float, max_age: float = ALERT_STATE_MAX_AGE_S) -> dict | None:
    """A saved close owed (latch_record), normalised, or None when it is not
    one: a level, a finite clear time between `max_age` ago and `now` (a
    close is dated when its alert clears, never later), how it cleared,
    whether the alert was shown, and a boot id or none. Unknown keys are
    ignored. Never raises."""
    if not isinstance(owed, dict):
        return None
    cleared, unconfirmed, b = owed.get("cleared"), owed.get("unconfirmed", False), owed.get("boot")
    if not (owed.get("level") in ALERT_LEVELS and owed.get("event") in ("recovered", "stale-clear")
            and _finite(cleared) and 0 <= now - cleared <= max_age
            and isinstance(unconfirmed, bool) and (b is None or isinstance(b, str))):
        return None
    return {"level": owed["level"], "cleared": float(cleared), "event": owed["event"],
            "unconfirmed": unconfirmed, "boot": b}


# The latch file is a few hundred bytes. Anything past this is not one, and is
# not read at all.
ALERT_STATE_MAX_BYTES = 64 * 1024


def read_alert_latches(path: str | None = None) -> dict | None:
    """What the latch file holds: {} when there is no file, None when it
    cannot be read or holds no JSON object. Never raises.

    By name, open() followed a link, blocked on a FIFO (devhealth stopped at its
    start) and read a file of any size whole (a large or sparse one raised
    MemoryError). The fd is no-follow on a regular file (see _open_no_follow),
    and at most one byte past ALERT_STATE_MAX_BYTES is read: a link, a FIFO,
    a directory or a larger file is a file that cannot be read."""
    try:
        fd = _open_no_follow(path or _alert_state_path(), os.O_RDONLY)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(ALERT_STATE_MAX_BYTES + 1)
        if len(raw) > ALERT_STATE_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def load_alert_latches(path: str | None = None, now: float | None = None,
                       boot: str | None = None) -> dict:
    """{device: saved latch} for each device whose alert a previous process
    left out and that can be trusted: alerted at a level, its card shown, or
    not shown while a card of it may be in the drawer (see restore_latch),
    raised between ALERT_STATE_MAX_AGE_S ago and `now`, and not on a host
    boot other than `boot` (the current one; None, or none saved: not
    compared), or longer ago and on that very boot (v0.130.10). Never raises.
    A missing file, or a device with no alert out, is no latch, silently; a
    corrupt file or an untrusted latch is none either, with one stderr line
    and no values. A device with no alert out and a close owed (v0.130.7) is
    {"alerted": None, "owed": owed_trusted}, judged by the same boots and by
    the time it cleared; an alert out wins over one."""
    data = read_alert_latches(path)
    if data is None:
        sys.stderr.write("[switchboard-devhealth] the saved alert state is unreadable; "
                         "starting with no alert out\n")
        return {}
    now = time.time() if now is None else now
    out = {}
    for device in _LATCH_DEVICES:
        rec = data.get(device)
        if rec is None:
            continue
        if isinstance(rec, dict) and rec.get("alerted") is None:
            if "owed" not in rec:
                continue
            owed = owed_trusted(rec["owed"], now)
            # Well formed and past its window: given up on, as in-process.
            aged = owed or owed_trusted(rec["owed"], now, max_age=OWED_AGED_MAX_S)
            if aged is None:
                sys.stderr.write(f"[switchboard-devhealth] ignoring the saved {device} close "
                                 "not recorded as shown: undated, dated after now or more "
                                 "than a year ago, or malformed\n")
            elif boot is not None and aged["boot"] not in (None, boot):
                sys.stderr.write(f"[switchboard-devhealth] ignoring the saved {device} close "
                                 "not recorded as shown: its alert was raised before a host "
                                 "reboot, which cleared its card\n")
            elif owed is None:
                sys.stderr.write(f"[switchboard-devhealth] {_owed_given_up(device, aged)}\n")
            else:
                out[device] = {"alerted": None, "owed": owed}
            continue
        if not (isinstance(rec, dict) and _latch_trusted(rec, now, boot)):
            sys.stderr.write(f"[switchboard-devhealth] ignoring the saved {device} alert: "
                             "not shown, undated, dated after now, malformed or more "
                             "than 7 days old\n")
        elif boot is not None and rec.get("boot") not in (None, boot):
            sys.stderr.write(f"[switchboard-devhealth] ignoring the saved {device} alert: "
                             "raised before a host reboot, which cleared its card\n")
        else:
            out[device] = rec
    return out


def save_alert_latches(latches: dict, path: str | None = None) -> bool:
    """Write the latches atomically (a temporary file, then os.replace).
    True only if they reached the disk; never raises.

    /data/state is writable by the asterisk user and this runs as root, so the
    temporary file is never a fixed name a link could be planted at: mkstemp
    creates a new one, exclusively (rtpmon's _append_history does the same).
    mkstemp's 0600 is kept: devhealth, running as root, is the file's only
    reader. A save that fails leaves no temporary file behind."""
    target = path or _alert_state_path()
    try:
        d = os.path.dirname(target) or "."
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".devhealth-alerts-", suffix=".tmp")
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(latches, fh)
        os.replace(tmp, target)
        return True
    except (OSError, TypeError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:                            # already gone: removed by another
            pass
        return False


def restore_latch(st: dict, rec: dict, now: float) -> None:
    """Put a trusted saved latch back on a fresh device alert state: alerted,
    and level, at the saved level, its reasons, when it was raised, whether it
    was shown, and card_out (a card of it is in the drawer, or may be). No
    count is restored, so the cycle count starts over at 0.

    ★ A latch not shown while a card may be in the drawer (v0.130.6: saved
    unconfirmed by _raise) is restored too, but marked restored_unconfirmed: a
    card may be in the drawer, so a
    recovery must close it, yet it may never have landed, so an unhealthy
    device raises it again (health_transition). Not restored, a CRITICAL card
    that had landed stayed in the drawer after the device recovered across a
    restart. One raised more than ALERT_STATE_MAX_AGE_S before `now` is marked
    too, shown or not (v0.130.10): it holds no new alert back."""
    unconfirmed = rec.get("announced") is not True
    aged = now - rec["at"] > ALERT_STATE_MAX_AGE_S
    st.update({"alerted": rec["alerted"], "level": rec["alerted"],
               "reasons": list(rec["reasons"]), "at": rec["at"],
               "announced": not unconfirmed, "unconfirmed": unconfirmed,
               "card_out": True})
    if unconfirmed or aged:
        st["restored_unconfirmed"] = True
    if rec.get("call_end") is not None:
        st["mos_call_end"] = float(rec["call_end"])
    # The ports the gateway's alert names. None saved, by an earlier version or
    # in a damaged file, is none named: it is raised once more if still out.
    if isinstance(rec.get("ports"), list):
        st["ports"] = [e for e in rec["ports"] if isinstance(e, str)]
    # The cause of its outage. An earlier version saved neither key, and the
    # reasons it saved are all that says so: raised once more, that alert would
    # otherwise put the gateway in place of the host.
    if rec.get("host") is True or ("ports" not in rec and any(
            "the Switchboard host or the network" in r for r in rec["reasons"])):
        st["host"] = True


def keep_alert_latches(written: dict, cst: dict, gst: dict, boot: str | None = None) -> None:
    """Save the latches, on host boot `boot`, when they differ from those last
    saved (written["latches"], updated in place). A failed save is tried again
    the next cycle, and logged once until one succeeds; it never stops the
    loop."""
    try:
        latches = {"cordless": latch_record(cst, boot), "gateway": latch_record(gst, boot)}
        if latches == written.get("latches"):
            return
        ok = save_alert_latches(latches)
    except Exception:  # noqa: BLE001 — a latch must never cost the poll its cycle
        ok = False
    if ok:
        written["latches"], written["failing"] = latches, False
    elif not written.get("failing"):
        written["failing"] = True
        sys.stderr.write("[switchboard-devhealth] could not save the alert state; "
                         "trying again each cycle\n")


def _card_status(device: str) -> str:
    """notify_retry's status for a device's card: "pending" while a refused
    card waits for its retry, "dropped" once the retry gave up, "" otherwise
    (posted, never kept, or no notify_retry to keep it)."""
    try:
        import notify_retry
        return str(notify_retry.status(f"switchboard_{device}_health") or "")
    except Exception:  # noqa: BLE001 — an older or absent module keeps nothing
        return ""


def _card_unanswered(device: str) -> bool:
    """notify_retry's word on the card it keeps or dropped for a device: a post
    of it (or of an earlier card it replaced) was sent and not answered, so a
    card may be in the drawer though none was accepted. False with no
    notify_retry or an older one."""
    try:
        import notify_retry
        return bool(getattr(notify_retry, "unanswered", lambda _nid: False)(
            f"switchboard_{device}_health"))
    except Exception:  # noqa: BLE001 — an older or absent module keeps nothing
        return False


def _raise(device: str, ev: str, reasons: list[str], st: dict, kept: dict,
           save=lambda: None) -> None:
    """Post a device's event and note on its alert state what the latch
    saves: for an alert, when it was raised and whether its card was shown.
    Its reasons are run()'s to keep: the cordless's can rest on more than this
    card says (reasons_after), and through v0.130.1 the card's replaced them.
    `kept[device]` is the event whose card notify_retry holds, refused or
    unanswered (a card accepted at once is never held), or False. A held
    recovery marks `announced` once posted, which no latch reads while no
    alert is out, and the next event sets both afresh.

    ★ st["card_out"] (v0.130.6): an alert card of this device may be in the
    drawer: one was accepted or sent and not answered, or a restored latch
    says so, and no recovery card has been accepted since. An alert whose own
    card is not shown (refused, unanswered, or alerts off) is saved as
    unconfirmed while it holds: before, a refused CRITICAL over an accepted
    'degraded', or a refused re-raise of an alert restored unconfirmed, was
    saved as never shown, so the next restart left the earlier card up.

    ★ st["owed"] (v0.130.7): a recovery while card_out holds owes a close
    until its card is accepted, or posted by its retry (_note_posted); its
    card is kept for up to ALERT_STATE_MAX_AGE_S, and the latch carries the
    close across a restart (see the latch notes). A recovery not sent (alerts
    off) owes it too. A new alert replaces the card, by id, and ends it.

    `save` writes the latches: called before the post, and after what became of
    it is on `st` (v0.130.9, see the latch notes)."""
    recovery = ev in ("recovered", "stale-clear")
    closing = recovery and st.pop("closing_unconfirmed", False)
    level = st.pop("cleared_level", None)
    # Each keyword only when it is needed: a three-argument _notify keeps working.
    kw: dict = {"earlier_unconfirmed": True} if closing else {}
    if recovery and st.get("card_out") and level in ALERT_LEVELS:
        st["owed"] = {"level": level, "cleared": time.time(), "event": ev,
                      "unconfirmed": not st.get("announced")}
        kw["keep_for"] = ALERT_STATE_MAX_AGE_S
    if ev in ALERT_LEVELS:
        st.pop("owed", None)
        st["at"], st["announced"] = time.time(), False
    if _alerts_on():
        st["posting"] = True
        save()
    try:
        shown = _notify(device, ev, reasons, **kw)
    finally:
        st.pop("posting", None)
    if ev in ALERT_LEVELS:
        st["announced"] = bool(shown)
        # Not shown, but a card may be in the drawer: this one was sent and
        # not answered, or an earlier one was shown or may have been (a kept
        # card whose retry went unanswered counts: _note_posted).
        st["unconfirmed"] = not shown and (shown is None or bool(st.get("card_out")))
        st["card_out"] = bool(shown) or shown is None or st["unconfirmed"]
    elif shown:
        st["card_out"] = False          # the recovery replaced it, by id
        st.pop("owed", None)
    kept[device] = ev if _card_status(device) == "pending" else False
    save()


def _retry_kept(states: dict, kept: dict, save) -> None:
    """Re-post what Home Assistant refused earlier (_flush_notifications), and
    note what became of each device's card (_note_posted). The latches are saved
    before, saying that an alert card about to be posted again may be in the
    drawer, and after (v0.130.9, see the latch notes). `states`: {device: st}."""
    for device, st in states.items():
        if kept.get(device) in ALERT_LEVELS:
            st["posting"] = True
    save()
    _flush_notifications()
    for device, st in states.items():
        st.pop("posting", None)
        _note_posted(device, st, kept)
    save()


def _post_owed_close(device: str, st: dict, kept: dict) -> None:
    """Post the close owed that a restarted process restored (see the latch
    notes), in the past tense, kept for what is left of its window."""
    owed = st["owed"]
    # At least a second: the loader found it in its window moments ago, and
    # the start-up line said it is posted now. Refused, it is dropped then.
    left = ALERT_STATE_MAX_AGE_S - (time.time() - owed["cleared"])
    if _notify(device, "closed", [], keep_for=max(1.0, left), owed=owed):
        st["card_out"] = False
        st.pop("owed", None)
    kept[device] = "closed" if _card_status(device) == "pending" else False


def _owed_given_up(device: str, owed: dict) -> str:
    """The line for a close owed that is no longer posted: not accepted by the
    end of its window (ALERT_STATE_MAX_AGE_S after the clear), or pushed out
    of notify_retry's full queue. Its alert card may still be up."""
    return (f"the {device} close owed since {_dated(owed['cleared'])} is not recorded "
            "as shown; it is no longer posted, and its alert card may still be in Home "
            "Assistant's notifications")


def _owed_expired(device: str, st: dict, kept: dict, now: float) -> None:
    """A close owed that nothing is retrying (alerts off, no notify_retry, or
    not yet posted) is given up on once its window has ended, as notify_retry
    gives up on one it keeps; the latch then no longer carries it."""
    owed = st.get("owed")
    if owed and not kept.get(device) and now - owed["cleared"] > ALERT_STATE_MAX_AGE_S:
        st.pop("owed")
        print(f"[devhealth] {_owed_given_up(device, owed)}", flush=True)


def _note_posted(device: str, st: dict, kept: dict) -> None:
    """After a flush: the alert card notify_retry kept for a device (set by
    _raise for its latest event) has been shown once it is no longer pending
    and the retry did not give up on it. A retry of an alert card sent and not
    answered may have put it in the drawer, so until then the latch says
    unconfirmed. A held recovery, once posted, has replaced the alert card
    (st["card_out"], see _raise)."""
    ev = kept.get(device)
    if not ev:
        return
    alert = ev in ALERT_LEVELS
    if alert and _card_unanswered(device):
        st["unconfirmed"] = st["card_out"] = True
    fate = _card_status(device)
    if fate == "pending":
        return
    if fate == "":
        st["announced"] = True
        st["card_out"] = alert
        if not alert:
            st.pop("owed", None)
    elif not alert and st.get("owed"):
        # Kept past its window (or pushed out of a full queue): given up on.
        print(f"[devhealth] {_owed_given_up(device, st.pop('owed'))}", flush=True)
    kept[device] = False


def run() -> None:
    interval = max(30, _env_int("DEVICE_HEALTH_INTERVAL", 120))
    cordless_ip = os.environ.get("CORDLESS_IP", "192.168.1.71").strip()
    cordless_ext = os.environ.get("CORDLESS_EXT", "").strip()
    # This service's own start, used to hold back the gateway alert while the
    # GXW may still be re-registering after our restart (see
    # GATEWAY_STARTUP_GRACE_S), and to refuse a rollup measured before it.
    # monotonic: immune to wall-clock/NTP steps.
    _started = time.monotonic()
    cordless_pw = os.environ.get("CORDLESS_PASSWORD", "")
    cordless_cert_pin = os.environ.get("CORDLESS_CERT_SHA256", "")
    if cordless_pw and not normalize_pin(cordless_cert_pin):
        print("[devhealth] NOTE: cordless_cert_sha256 is unset — the WP826's "
              "self-signed certificate is not verified. Set it (see 'Pinning the "
              "cordless certificate' in docs/reference/wp826-cordless.md) so "
              "a LAN impostor cannot capture the salted login hash, from which the admin "
              "password can be recovered offline.", flush=True)
    gw_exts = [e.strip() for e in os.environ.get("GATEWAY_PORTS", "71,72,73,74,75,76,77,78").split(",") if e.strip()]
    th = _thresholds()
    cst: dict = {}
    gst: dict = {}
    # Consecutive distinct rollup samples showing the cordless unregistered
    # (note_registration).
    reg_st: dict = {}
    # When the cordless's down run, the ports' all-down run and the fleet
    # outage began, by rollup time, for the gateway alert's cause (see
    # dropped_together).
    runs: dict = {"cordless": {}, "ports": {}, "fleet": {}}
    # Whether the dial-plan warning is out (dial_plan_warn), and the last
    # 'matches' read of P290, reused for up to DIAL_PLAN_REREAD_S
    # (cordless_dial_plan).
    dial_st: dict = {}
    dial_read: dict = {}
    # Why the cordless's login last failed, for the log (login_note).
    login_st: dict = {}
    last_ip = None
    follow = f"auto-follow ext {cordless_ext}" if cordless_ext else "static"
    print(f"[devhealth] up: cordless={cordless_ip or '(disabled)'} ({follow}) "
          f"api={'yes' if cordless_pw else 'no-password'} "
          f"gateway_ports={','.join(gw_exts)} every {interval}s", flush=True)
    # An alert a previous process left out on this host boot, its card shown,
    # is restored (see load_alert_latches): its recovery still closes the
    # card, and the same condition, or a milder one, is not raised again (a
    # gateway port the alert does not name is another condition). One
    # not shown while a card of it may be in the drawer, or more than 7 days
    # old, is restored too, and raised again if it is still out (restore_latch).
    boot = read_boot_id()
    if boot is None:
        # Said once, so a host on which the reboot check cannot work shows it.
        print("[devhealth] the host's boot id cannot be read; a saved alert up to 7 days "
              "old is restored whether or not the host rebooted", flush=True)
    now = time.time()
    restored = load_alert_latches(now=now, boot=boot)
    # A close owed (see _raise) is posted in the first cycle, in the past
    # tense; the device's state starts fresh beside it.
    owed_due = []
    for device, st in (("cordless", cst), ("gateway", gst)):
        if device in restored and restored[device].get("alerted") is None:
            owed = st["owed"] = dict(restored[device]["owed"])
            st["card_out"] = True
            how = "lapsed" if owed["event"] == "stale-clear" else "cleared"
            if _alerts_on():
                owed_due.append((device, st))
                then = "its close is posted now"
            else:
                then = "device health alerts are off, so nothing is posted until they are on"
            print(f"[devhealth] the {device} {owed['level']} alert {how} at "
                  f"{_dated(owed['cleared'])} with no card saying so recorded as shown: "
                  f"{then}", flush=True)
        elif device in restored:
            restore_latch(st, restored[device], now)
            if st.get("restored_unconfirmed"):
                why = "more than 7 days ago" if st["announced"] else "not recorded as shown"
                print(f"[devhealth] restored the {device} {st['alerted']} alert raised before "
                      f"the restart, {why}: with device health alerts on, "
                      "it is raised again if a check finds it still out and closed if one "
                      "finds it over", flush=True)
            else:
                print(f"[devhealth] restored the {device} {st['alerted']} alert raised before "
                      "the restart", flush=True)
    # The latches as last saved, and the devices whose refused card
    # notify_retry holds. A file holding anything but no latch or the state
    # restored from it (a latch ignored above, a corrupt file) is written over
    # on the first cycle, so what was ignored is not logged again at every
    # later start.
    current = {"cordless": latch_record(cst, boot), "gateway": latch_record(gst, boot)}
    written = {"latches": current if read_alert_latches() in ({}, current) else None}
    kept: dict = {}

    def save() -> None:
        keep_alert_latches(written, cst, gst, boot)
    while True:
        # First, whatever Home Assistant refused on an earlier cycle. An alert
        # card it posts has been shown from then, and the latch says so.
        _retry_kept({"cordless": cst, "gateway": gst}, kept, save)
        while owed_due:
            try:
                _post_owed_close(*owed_due.pop(0), kept)
            except Exception as e:  # noqa: BLE001 — never let a close stop the poll
                print(f"[devhealth] owed close error: {e}", flush=True)
            # Now, not once the devices have been probed: a stop there would
            # post an accepted close again.
            save()
        _owed_expired("cordless", cst, kept, time.time())
        _owed_expired("gateway", gst, kept, time.time())
        # ONE read of rtpmon's rollup per cycle, so the cordless's registration
        # and the gateway's ports are judged on the same sample. A rollup
        # measured before this process started describes the plant before the
        # restart (see rollup_is_stale). The start is re-expressed on the
        # CURRENT wall clock each cycle, from the monotonic one, so a
        # wall-clock step after start cannot make every fresh rollup look
        # older than this process and hold the sensor at 'unknown'.
        try:
            rollup = read_rollup(not_before=time.time() - (time.monotonic() - _started))
            registered = cordless_registration(rollup, cordless_ext)
        except Exception as e:  # a malformed rollup reads as no rollup
            print(f"[devhealth] link-health rollup error: {e}", flush=True)
            rollup, registered = None, None
        # Inside the startup grace a reading counts for nothing, so the samples
        # behind a registration CRITICAL are all read after it.
        in_grace = time.monotonic() - _started < GATEWAY_STARTUP_GRACE_S
        unregistered_samples = note_registration(
            reg_st, None if in_grace else registered, rollup_measured_at(rollup))
        # --- cordless (IP auto-followed from its live SIP registration) ---
        probe_ip = resolve_cordless_ip(cordless_ext, cordless_ip)
        if probe_ip != last_ip:
            if last_ip is not None:
                print(f"[devhealth] cordless IP now {probe_ip} (was {last_ip}) — following DHCP", flush=True)
            last_ip = probe_ip
        # Registration alone is enough to judge it. With no IP to probe (the
        # default cordless_ip is blank, and an unregistered handset publishes no
        # contact_ip) this block used to be skipped whole, so the sensor froze
        # at its last value exactly when the cordless had dropped off.
        if probe_ip or registered is not None:
            try:
                snap = (probe_cordless(probe_ip, cordless_pw, cordless_cert_pin, cordless_ext,
                                       dial_plan_cache=dial_read)
                        if probe_ip else {"reachable": None, "api_ok": False})
                snap["sip_registered"] = registered
                snap["sip_unregistered_samples"] = unregistered_samples
                # A poll that read no 'matches' (no login, nothing probed, a
                # failed read) leaves nothing to reuse: the next poll that
                # logs in reads P290 again.
                if snap.get("dial_plan") != "matches":
                    dial_read.clear()
                # Logged, never judged: classify_cordless does not read it.
                if dial_plan_warn(snap.get("dial_plan"), dial_st):
                    print(f"[devhealth] WARNING: {DIAL_PLAN_DIFFERS}", flush=True)
                note = login_note(snap, login_st)
                if note:
                    print(f"[devhealth] {note}", flush=True)
                level, reasons = classify_cordless(snap, th, time.monotonic() - _started)
                # An outstanding alert is neither raised nor cleared while
                # registration is unknown (no usable rollup) and the alert
                # rests on it: the LAN probe alone cannot say the cordless can
                # ring again. Nor is any alert cleared while this cycle's
                # rollup has the cordless unregistered: 'ok' then means only
                # that one sample is below the registration gate (or inside the
                # startup grace), and a second would make it critical again.
                # An 'ok' is none either while the last unhealthy cycle rests on
                # a battery or Wi-Fi reading this cycle could not take, alert out
                # or not: it neither clears the alert nor restarts the count
                # toward one (unread_reasons), unless all were read well since
                # and this cycle's sample shows the cordless registered
                # (still_unread).
                #
                # ★ An alert restored to hold nothing back (restored_unconfirmed)
                # is out only for the recovery that closes it (v0.130.10).
                # Whether the cordless is raised again is counted apart, on
                # `count`, a state with no alert out: kept on one state, a
                # registration alert restored where the registration stays
                # unknown (link health off, no cordless_ext) held every later
                # alert of the cordless back, at each start until the host
                # rebooted.
                restored_out = bool(cst.get("restored_unconfirmed"))
                count = cst.setdefault("count", {}) if restored_out else cst
                count_unread = restored_out and still_unread(count, level, snap, bool(probe_ip))
                unread = still_unread(cst, level, snap, bool(probe_ip))
                unsure = bool(cst.get("alerted")) and (
                    (registered is None and UNREGISTERED_REASON in (cst.get("reasons") or []))
                    or (level == "ok" and registered is False))
                held = unread or unsure
                # With nothing probed such a cycle measured only the
                # registration, so its 'ok' is not published over the alert
                # either. The alert's reasons, and the level they make, stay on
                # the sensor, beside what this cycle did read, sip_registered
                # false and reachable null, with a fresh stamp. Publishing
                # nothing left the previous cycle's sip_registered true, and
                # reachable false from a probe of an address the unregistered
                # handset no longer had. For a missing reading, its own reason
                # and level are what stays. Once the reasons have all been read
                # well (still_unread) none of them does.
                shown = (list(cst["reasons"]) if not cst.get("well")
                         and (unread or (unsure and not probe_ip)) else [])
                if shown:
                    _publish_cordless(reasons_level(shown), shown, snap, th)
                else:
                    _publish_cordless(level, reasons, snap, th)
                # Every low handset score goes on the record, judged or skipped.
                # Its own guard: a capture failure must never cost the alert
                # state machine below its cycle.
                try:
                    capture_low_mos(snap.get("rtp_judged") or [], th["mos_min"])
                except Exception as e:
                    print(f"[devhealth] low-MOS capture error: {e}", flush=True)
                # Identify the call the MOS verdict rests on by its END time, so
                # a clear can be attributed: the SAME call keeps the same end
                # every cycle while its age grows, so a later end tells "a newer
                # call was measured" from "the same old call finally aged out of
                # mos_window". The end is the handset's own stamp
                # (last_mos_end_ts), never time.time() - last_mos_age_s: that
                # second clock read came after the age was measured and after
                # any request between (a P290 read placed after it, the
                # publish, the low-MOS capture), so the same call's end moved
                # later by however long those took, and one more second than on
                # the cycle before read as a newer call: "recovered" for an
                # alert that had only lapsed.
                _end = snap.get("last_mos_end_ts")
                call_end = float(_end) if _finite(_end) else None
                prev_end = cst.get("mos_call_end")
                # Judged on the reasons of the last unhealthy cycle: only a poor
                # call can lapse without a new measurement (clear_is_fresh).
                fresh = clear_is_fresh(cst.get("reasons"), call_end, prev_end)
                if level != "ok":
                    # On the alert even while it is held (v0.130.10): a battery
                    # read as dying with the registration unknown was dropped,
                    # and the first sample that showed the cordless registered
                    # closed the alert with the battery not read again.
                    for st in (cst, count) if restored_out else (cst,):
                        st["reasons"] = reasons_after(st, reasons, snap)
                        if call_end is not None:
                            st["mos_call_end"] = call_end
                # A registration loss has already passed its own gate, two
                # distinct rollup samples, so it is not made to wait for a
                # second cycle here as well: that cycle usually re-reads the
                # same sample, which adds no evidence.
                need = 1 if UNREGISTERED_REASON in reasons else 2
                ev = ""
                if restored_out:
                    if not count_unread:
                        ev = health_transition(level, count, min_cycles=need)
                    if ev:
                        # Raised afresh: it rests on what was counted, not on
                        # what the restored alert rested on.
                        for key in ("restored_unconfirmed", "count", "mos_call_end"):
                            cst.pop(key, None)
                        cst.update(count)
                    elif level == "ok" and not held:
                        ev = health_transition("ok", cst, fresh_evidence=fresh)
                        cst.pop("count", None)
                elif not held:
                    ev = health_transition(level, cst, min_cycles=need, fresh_evidence=fresh)
                if ev:
                    if ev == "stale-clear":
                        cst.pop("mos_call_end", None)
                    print(f"[devhealth] cordless {ev}: {'; '.join(reasons) or ev}", flush=True)
                    _raise("cordless", ev, reasons, cst, kept, save)
            except Exception as e:
                print(f"[devhealth] cordless poll error: {e}", flush=True)
        # --- gateway (derived from rtpmon rollup) ---
        try:
            down = rollup_down_exts(rollup) if rollup is not None else None
            unread = ""
            if down is None:
                for run in runs.values():
                    note_down_run(run, None, 0.0)
            if down is not None:
                sampled = rollup_measured_at(rollup)
                at = sampled or time.time()
                readings = down_run_readings(rollup, cordless_ext, gw_exts)
                for key in ("cordless", "ports", "fleet"):
                    note_down_run(runs[key], readings[key], at)
                try:
                    rollup_interval = float(rollup.get("poll_interval_s") or 300)
                except (TypeError, ValueError):
                    rollup_interval = 300.0
                # The cause is decided when the critical fires, on the second
                # distinct all-down sample: the cordless and every port down
                # by the fleet outage's second sample, with the cordless up
                # before it began, points past the gateway, and one that does
                # stands for the rest of that outage (host_outage). A cause learned
                # later is not re-sent (on a rollup with no stamp, judged
                # cycle by cycle, the cordless dropping one rtpmon sample
                # after the ports, say), because the alert fires again only when
                # the level rises or a port it does not name drops.
                uptime = time.monotonic() - _started
                together = host_outage(gst, readings, runs, rollup_interval)
                level, reasons = classify_gateway(down, gw_exts, uptime,
                                                  cordless_dropped_too=together)
                # ★ A PORT ASTERISK HAS NOT CHECKED YET IS NO READING (v0.130.3,
                # v0.130.4). rtpmon counts it with the reachable ones
                # (pending_exts), so it is in neither down list, and after a
                # restart every port is. After an Asterisk restart a gateway
                # already down read "8 of 8 up" for that sample, sent its
                # recovery, and went critical again; after an add-on restart,
                # inside the grace, it was published "8 of 8 up" with no alert
                # either way. Such a port counts as up only in steady state
                # (gateway_unread); otherwise the sample is a blind one. An
                # alert restored to hold nothing back is no alert out for an
                # unhealthy sample (v0.130.10): blind, it put off the new alert,
                # or kept it silent while a port was unchecked in every second
                # sample.
                settled = (uptime >= GATEWAY_STARTUP_GRACE_S
                           and (gst.get("alerted") not in ALERT_LEVELS
                                or (level != "ok" and bool(gst.get("restored_unconfirmed")))))
                pending_ports = gateway_unread(rollup, gw_exts, down, settled)
                if pending_ports:
                    unread = (f"gateway port(s) {', '.join(pending_ports)} not yet "
                              f"checked by Asterisk — gateway health cannot be derived")
                else:
                    # Published every cycle, the startup grace included; the
                    # alert is fed once per rtpmon sample, and nothing inside
                    # the grace.
                    _publish_gateway(level, reasons, down, gw_exts,
                                     rollup["measured_at"] if sampled else None)
                    ev = gateway_transition(level, gst, sampled, uptime,
                                            [e for e in gw_exts if e in set(down)])
                    if ev:
                        print(f"[devhealth] gateway {ev}: {'; '.join(reasons) or ev}", flush=True)
                        if ev in ALERT_LEVELS:
                            gst["reasons"] = list(reasons)
                        if ev in ("critical", "recovered"):
                            gst["host"] = ev == "critical" and together
                        _raise("gateway", ev, reasons, gst, kept, save)
            if down is None or unread:
                # No usable rollup (link-health poller down, stale, or HA
                # unreadable), or one whose ports are not checked yet. Publish
                # the blindness instead of leaving the last reading standing —
                # and reset the transition state so recovery re-announces
                # cleanly rather than comparing against a level we can no
                # longer vouch for. The last sample fed is forgotten too, so the
                # samples on either side of this cycle are not taken for
                # consecutive ones. An alert already out stays out until a
                # fresh sample clears it.
                _publish_gateway_unknown(
                    unread or "link-health rollup unavailable or stale — gateway "
                    "health cannot be derived", gw_exts)
                gst["level"] = None
                gst["cycles"] = 0
                gst["sample"] = None
                gst["port_runs"] = {}
        except Exception as e:
            print(f"[devhealth] gateway poll error: {e}", flush=True)
        # Whatever this cycle changed in either latch, saved before the sleep.
        save()
        time.sleep(interval)


if __name__ == "__main__":
    run()
