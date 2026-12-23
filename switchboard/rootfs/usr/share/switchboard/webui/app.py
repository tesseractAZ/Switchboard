"""Switchboard — Ingress management UI.

A deliberately small FastAPI app that shows live PBX state inside Home
Assistant's sidebar:

* which room phones are registered (PJSIP contacts / qualify status),
* active calls right now,
* the configured rooms and trunk, straight from the add-on options.

It talks to Asterisk over the Manager Interface (AMI) on 127.0.0.1:5038 using a
tiny stdlib client (no extra dependencies). All links are relative so the app
works unmodified behind Home Assistant Ingress, whatever path it is mounted on.
"""

from __future__ import annotations

import asyncio
import atexit
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

# The AMI client lives in a framework-free sibling module so its wire-format
# parsing can be unit-tested without FastAPI. Ensure this directory is importable
# regardless of how uvicorn is launched.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/usr/share/switchboard/wakeup")

# FastAPI is optional at *import* time so the pure validation/shaping helpers
# below (valid_ext, channel_has_crlf, build_lights_payload, parse_wakeup_hhmm,
# is_light_entity passthrough) can be unit-tested with plain ``python3`` on a box
# where FastAPI/httpx aren't installed — exactly the constraint the test suite
# runs under. When FastAPI IS present (the add-on container) the real app and
# routes are wired up at the bottom of this module; when it's absent, importing
# this file still succeeds and ``app`` is None.
try:
    from fastapi import FastAPI, Request, WebSocket  # noqa: E402
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response  # noqa: E402
    from starlette.websockets import WebSocketDisconnect  # noqa: E402
    _HAVE_FASTAPI = True
except ImportError:  # pragma: no cover - exercised only on the test box
    FastAPI = Request = FileResponse = HTMLResponse = JSONResponse = Response = None  # type: ignore
    WebSocket = None  # type: ignore
    # A REAL class, not None. `except None:` is a TypeError at runtime, so a
    # None here would turn every disconnect into a crash on the one box where
    # nobody would see it until deploy.
    class WebSocketDisconnect(Exception):  # type: ignore
        pass
    _HAVE_FASTAPI = False

# 8 kHz Playback audio for the announce-to-handset endpoint; absent on the dev box.
try:
    import announce_asterisk  # noqa: E402
except ImportError:  # pragma: no cover
    announce_asterisk = None  # type: ignore

# The browser<->operator-console bridge. Framework-free by design (see its
# docstring): everything that can be got wrong lives there and is unit-tested,
# and this module contributes only the route wiring.
import console_bridge  # noqa: E402

# Where announcement clips live and what a legal clip name is. A sibling module
# because the wake-up scheduler now reads this directory too (it replays an
# announcement whose audio never played), and a second copy of the path literal
# is how one of the two ends up playing out of a directory the other does not
# write to.
import announce_clip  # noqa: E402

from ami import (  # noqa: E402
    AMIError,
    announce_to_ext,
    codecs_for_channels,
    connect_extensions,
    device_busy,
    device_state_unjudged,
    device_unreachable,
    get_device_state,
    get_endpoints,
    get_registrations,
    get_status_bundle,
    hangup_channel,
    is_registered,
    page_all,
    peer_channels_by_ext,
    ring_extension,
    set_mwi,
    summarize_calls,
    transfer_channel,
)
import stthealth  # noqa: E402  (whisper-server resident-STT health probe)
import trunk_reason  # noqa: E402  (why the outside line's registration fails)

# Short-TTL cache over the AMI status bundle. An open dashboard refreshes every
# 4s and the transfer offline-pre-check reads the same data, so without this each
# of those (and every extra browser tab) opens its OWN AMI session — more manager
# login/logoff churn. A fresh value within the TTL is served from cache; the two
# real callers (the ~4s /api/status poll and the occasional transfer pre-check)
# are sequential, so they coalesce onto one AMI session per TTL window.
#
# The lock is held ONLY for the microsecond cache read/write, never across the
# blocking AMI socket read. api_transfer is an async handler, so holding the lock
# across a slow/timing-out fetch could stall the whole event loop waiting on a
# lock a threadpool status poll holds — so we fetch OUTSIDE the lock. A rare
# concurrent cache-miss just does a redundant fetch (exactly the pre-cache
# behaviour), which is harmless. Only successful reads are cached; AMIError/
# OSError propagate uncached so callers keep their fail-open/`ami_ok=False`
# handling and never see a stale "ok".
_STATUS_TTL = 2.0
_status_lock = threading.Lock()
_status_cache: dict = {"ts": 0.0, "value": None}


def cached_status_bundle():
    with _status_lock:
        cache = _status_cache
        if cache["value"] is not None and (time.monotonic() - cache["ts"]) < _STATUS_TTL:
            return cache["value"]
    value = get_status_bundle()  # blocking I/O OUTSIDE the lock; may raise (not cached)
    with _status_lock:
        _status_cache["ts"] = time.monotonic()
        _status_cache["value"] = value
    return value


# Trunk outbound-registration status changes slowly (re-REGISTER ~every 120s), so
# it rides its OWN longer-TTL cache instead of widening get_status_bundle()'s
# 3-tuple (which has three unpack sites). Same fetch-outside-the-lock discipline.
# get_registrations() returns {} on AMI failure/no-registration (never raises).
_REG_TTL = 20.0
_reg_lock = threading.Lock()
_reg_cache: dict = {"ts": 0.0, "value": None}


def cached_registrations() -> dict:
    with _reg_lock:
        c = _reg_cache
        if c["value"] is not None and (time.monotonic() - c["ts"]) < _REG_TTL:
            return c["value"]
    value = get_registrations()  # blocking AMI OUTSIDE the lock
    with _reg_lock:
        _reg_cache["ts"] = time.monotonic()
        _reg_cache["value"] = value
    return value


# Whisper-server health probe: cheap, but don't run it on every 4s poll × tab.
_STT_TTL = 8.0
_stt_lock = threading.Lock()
_stt_cache: dict = {"ts": 0.0, "value": None}


def cached_stt_status(opts: dict) -> str:
    with _stt_lock:
        c = _stt_cache
        if c["value"] is not None and (time.monotonic() - c["ts"]) < _STT_TTL:
            return c["value"]
    value = stthealth.status(opts)  # loopback probe OUTSIDE the lock
    with _stt_lock:
        _stt_cache["ts"] = time.monotonic()
        _stt_cache["value"] = value
    return value


try:
    import store as wakeup_store  # noqa: E402  (wake-up store; absent in dev)
except ImportError:  # pragma: no cover
    wakeup_store = None
try:
    import timeparse as wakeup_timeparse  # noqa: E402  (spoken-time parser; absent in dev)
except ImportError:  # pragma: no cover
    wakeup_timeparse = None
try:
    import mwi_store  # noqa: E402  (persistent MWI flags)
except ImportError:  # pragma: no cover
    mwi_store = None
try:
    import ha_client  # noqa: E402  (Home Assistant lights)
except ImportError:  # pragma: no cover
    ha_client = None

# Post-overlay snapshot (written by init-switchboard) first, then the raw
# options as a fallback — one effective view of the config for every consumer.
OPTIONS_PATH = Path(os.environ.get("SWITCHBOARD_OPTIONS",
                                   "/run/switchboard/options-effective.json"))
OPTIONS_FALLBACK = Path("/data/options.json")

# A room extension is 2-6 digits. Every endpoint that interpolates an ext into an
# AMI call validates it against BOTH the configured room set AND this regex, so a
# CRLF-bearing / dial-string value can never reach Asterisk even via a path that
# skipped the room-set check.
_EXT_RE = re.compile(r"^[0-9]{2,6}$")

# Home Assistant Ingress proxies every request from the Supervisor's fixed
# internal IP (172.30.32.2). Because the add-on uses host_network, the port is
# also reachable directly on the LAN — which would bypass Ingress auth. Per the
# add-on docs ("Only connections from 172.30.32.2 must be allowed"), reject any
# client that isn't the Supervisor (loopback kept for local health checks). This
# closes the bypass without changing the bind, so Ingress keeps working.
INGRESS_CLIENT = "172.30.32.2"
# ★ EXACTLY ONE ADDRESS. Not a subnet, and no loopback.
#
# 127.0.0.1 and ::1 used to be here "for local health checks". Under
# host_network that loopback is the HOST's, shared with every other
# host-network add-on and every process on the Pi — including the SSH add-on's
# root shell. It is a location, not an identity, and this port now carries a
# terminal onto the operator console. Verified before removal that nothing
# dials 127.0.0.1:8099 (`ss -tnp`, and the only in-repo references to 8099 are
# the listener itself and the ingress declaration).
#
# It must also never become a CIDR. The sibling Z-Wave add-on shipped exactly
# that: its ingress check matched the whole 172.30.32.0/23 hassio bridge, which
# is where every sibling add-on container lives — so the address term was
# always true and the expression collapsed to "did the client send a header it
# chose to send". test_ingress_guard.py pins this.
_ALLOWED_CLIENTS = frozenset({INGRESS_CLIENT})


def _client_allowed(host: str) -> bool:
    return host in _ALLOWED_CLIENTS


class _NoApp:
    """Stand-in for the FastAPI app when FastAPI isn't installed (the test box).

    Its ``get``/``post``/``middleware`` return an identity decorator so the route
    *functions* below still define cleanly (and stay importable/testable), but no
    framework machinery is required. On the real add-on container ``app`` is a
    genuine FastAPI instance instead."""

    def _decorator(self, *_a, **_k):
        def wrap(fn):
            return fn
        return wrap

    def add_middleware(self, *_a, **_k):
        """No-op. Registration is a framework act; the DECISION is
        ``_scope_allowed`` below, which is pure and tested off-box."""

    # NOTE: every name used as `@app.<name>` anywhere in this file must appear
    # here, or importing this module on a box without FastAPI raises
    # AttributeError — which aborts pytest COLLECTION for every test file that
    # imports app.py, i.e. the whole suite, not one test.
    # test_noapp_surface.py derives the required list from the source.
    get = post = middleware = websocket = _decorator


app = FastAPI(title="Switchboard", docs_url=None, redoc_url=None) if _HAVE_FASTAPI else _NoApp()


# --------------------------------------------------------------------------- #
# Pure validation / shaping helpers (no FastAPI, no I/O) — unit-tested directly.
# Every new POST endpoint funnels its untrusted path/body through one of these
# before anything reaches an AMI / HA call.
# --------------------------------------------------------------------------- #
def valid_ext(ext: str) -> bool:
    """A 2-6 digit room extension. Rejects empty, non-digit, CRLF-bearing, and
    over-long values so an ext can never smuggle a dial string or extra AMI line
    into an Originate/MWI Channel/Mailbox.

    Uses ``fullmatch`` (not ``match``): ``$`` matches *before* a trailing newline,
    so ``re.match(r"...$", "11\\n")`` would WRONGLY accept ``"11\\n"``. ``fullmatch``
    anchors at end-of-string and rejects any trailing CR/LF."""
    return bool(_EXT_RE.fullmatch(ext or ""))


def channel_has_crlf(channel: str) -> bool:
    """True if a channel name carries a CR/LF (AMI-injection) — used to reject a
    /api/hangup body before it reaches ami.hangup_channel."""
    return "\r" in (channel or "") or "\n" in (channel or "")


def is_light_entity(entity_id: str) -> bool:
    """Defence-in-depth ``light.*`` guard. Delegates to ha_client's validator
    when available (single source of truth) and falls back to an identical regex
    when ha_client can't be imported (the test box), so the guard is testable in
    isolation."""
    if ha_client is not None:
        return bool(ha_client.is_light_entity(entity_id))
    return bool(re.match(r"^light\.[a-z0-9_]+$", entity_id or ""))


def parse_wakeup_hhmm(raw: str):
    """Normalize a wake-up time from the GUI into canonical "HH:MM" (24h), or
    None if it can't be understood.

    Accepts both an already-formatted ``HH:MM`` (what the <input type=time> sends)
    and a free-form spoken-style string ("7:30 am", "quarter past six") by
    delegating to the shared wakeup timeparse. Always validates the final value
    so a hand-crafted body like "99:99" or "1:2\r\nevil" is rejected."""
    s = (raw or "").strip()
    if not s:
        return None
    # Reject control characters (CR/LF/etc.) up front: the shared timeparse is
    # deliberately lenient and would happily extract "07:30" out of a noisy body
    # like "07:30\r\nevil" — we never want a hand-crafted body with embedded
    # control bytes to be accepted as a clean time.
    if any(ord(c) < 0x20 for c in s):
        return None
    m = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", s)
    if m:
        h, mn = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            return f"{h:02d}:{mn:02d}"
        return None
    if wakeup_timeparse is not None:
        return wakeup_timeparse.parse(s)
    return None


def configured_room_exts(opts: dict) -> set:
    """The set of configured room extensions (strings) from the add-on options."""
    return {str(r.get("ext")) for r in (opts.get("rooms") or []) if r.get("ext") is not None}


# --------------------------------------------------------------------------- #
# The wake-up dial code the dashboard names (v0.130.0).
#
# The empty "Wake-up calls" list used to say "dial 42" whatever the options
# said, so a house that had renumbered its feature codes, or switched wake-up
# calls off, was told to dial a number that answers something else or nothing.
# It now names the code the dialplan answers, and no code when there is none.
#
# The rule below is switchboard-config's wake-up dial-code rule restated. That
# script is the boot oneshot, not an importable module, and the codes it emits
# are written only into extensions.conf, so the web UI derives the answer from
# the same input: options-effective.json, written by the boot that wrote the
# dialplan. The two fallbacks are switchboard-config's defaults for these keys
# (config.yaml's); the Supervisor writes every config.yaml default into
# options.json, so they apply only to an options file without the key.
# tests/test_webui.py renders the dialplan for the same options and holds the
# two answers equal.
# --------------------------------------------------------------------------- #
_WAKEUP_EXT_FALLBACK = "32"
_CLOCK_EXT_FALLBACK = "31"
_EMERGENCY_NUMBERS = ("911", "933")
_DIAL_CODE_RE = re.compile(r"[0-9]{2,6}")
_SECRET_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _dialplan_room_exts(opts: dict) -> set:
    """The room extensions switchboard-config's valid_rooms() keeps: 2-6 digits,
    not all zeros, with a secret pjsip.conf can carry whole (not blank, no
    control character, no ';', no leading or trailing whitespace). Pure."""
    out = set()
    for room in opts.get("rooms") or []:
        if not isinstance(room, dict):
            continue
        ext = str(room.get("ext", "")).strip()
        sec = str(room.get("secret", ""))
        if (_DIAL_CODE_RE.fullmatch(ext) and set(ext) != {"0"}
                and sec.strip() and sec == sec.strip() and ";" not in sec
                and not _SECRET_CONTROL_RE.search(sec)):
            out.add(ext)
    return out


def _emergency_dial_codes(opts: dict) -> set:
    """switchboard-config's emergency_exts(): 911 and 933, plus their
    dial-prefixed forms when the trunk is on in prefix mode (an invalid
    dial_prefix reads as "9", as it does there). Pure."""
    trunk = opts.get("trunk") or {}
    nums = set(_EMERGENCY_NUMBERS)
    if trunk.get("enabled") and not bool(trunk.get("direct_dial", False)):
        raw = str(trunk.get("dial_prefix", "9") or "9").strip()
        prefix = raw if re.fullmatch(r"[0-9*#]+", raw) else "9"
        nums |= {prefix + n for n in _EMERGENCY_NUMBERS}
    return nums


def wakeup_dial_code(opts: dict) -> str:
    """The extension a phone dials to set a wake-up by voice, or "" when the
    dialplan answers none: wake-up calls switched off, no valid room, or a code
    switchboard-config refuses (not 2-6 digits, an emergency number, a room's
    extension, or the code of the enabled talking clock). Pure."""
    if not bool(opts.get("wakeup_enabled", True)):
        return ""
    exts = _dialplan_room_exts(opts)
    if not exts:
        return ""
    code = str(opts.get("wakeup_ext", _WAKEUP_EXT_FALLBACK) or _WAKEUP_EXT_FALLBACK).strip()
    if (not _DIAL_CODE_RE.fullmatch(code) or code in _emergency_dial_codes(opts)
            or code in exts):
        return ""
    clock_ext = str(opts.get("clock_ext", _CLOCK_EXT_FALLBACK) or _CLOCK_EXT_FALLBACK).strip()
    if bool(opts.get("clock_enabled", True)) and code == clock_ext:
        return ""
    return code


def channels_by_ext(channels: list) -> dict:
    """Map each room ext to its active channel name (the longest-running leg, so a
    room in a real call wins over a momentary ring leg). Powers the per-room
    "Hang up" button, which needs the Asterisk channel name. Pure."""
    out: dict[str, str] = {}
    best: dict[str, int] = {}
    for ch in channels or []:
        ext = ch.get("ext", "")
        name = ch.get("channel", "")
        if not ext or not name:
            continue
        dur = 0
        try:
            for p in str(ch.get("duration", "0")).split(":"):
                dur = dur * 60 + int(p)
        except (ValueError, TypeError):
            dur = 0
        if ext not in best or dur >= best[ext]:
            best[ext] = dur
            out[ext] = name
    return out


def build_lights_payload(by_area: dict, available: bool) -> dict:
    """Shape ha_client.lights_by_area() into the /api/lights response.

    {"areas": {area_label: [{entity_id,name,state}, ...], ...}, "lights_ok": bool}
    — the empty-string "no area" bucket is surfaced under a friendly label, and
    only the three UI-facing fields are echoed (never raw HA internals). Pure, so
    the grouping shape is unit-tested without touching HA."""
    areas: dict[str, list] = {}
    for area, lights in (by_area or {}).items():
        label = area if area else "Other"
        areas[label] = [
            {
                "entity_id": lt.get("entity_id", ""),
                "name": lt.get("name") or lt.get("entity_id", ""),
                "state": lt.get("state") or "unknown",
            }
            for lt in lights
            if is_light_entity(str(lt.get("entity_id", "")))
        ]
    return {"areas": areas, "lights_ok": bool(available)}


def load_options() -> dict:
    for path in (OPTIONS_PATH, OPTIONS_FALLBACK):
        try:
            with path.open() as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data:
                return data
        except (OSError, ValueError):
            continue
    return {}


def wakeups_list(rooms_by_ext: dict) -> list[dict]:
    """Pending wake-ups (room + time), soonest first."""
    if wakeup_store is None:
        return []
    try:
        data = wakeup_store.all_wakeups()
    except Exception:  # never let a store hiccup break /api/status
        return []
    out = [
        {
            "ext": ext,
            "label": rooms_by_ext.get(ext, ext),
            "hhmm": e.get("hhmm", ""),
            "target_epoch": e.get("target_epoch", 0),
        }
        for ext, e in data.items()
    ]
    out.sort(key=lambda w: w["target_epoch"])
    return out


ANNOUNCE_DIR = announce_clip.ANNOUNCE_DIR
_ANNOUNCE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.wav$")
ANNOUNCE_MAX_TEXT = 500  # cap the espeak render length (defence against a huge run)


def _announce_token() -> str:
    """The shared secret that lets the HA media_player custom-component (which runs
    in the Core container, OFF the Supervisor/loopback path) trigger POST
    /api/announce over the LAN. Empty => LAN announce disabled (Supervisor/loopback
    only). Read per-request (like every other option) so a token edit takes effect
    without waiting on a process restart; only consulted on the announce path, so it
    costs nothing on other routes."""
    return str((load_options() or {}).get("announce_token") or "").strip()


def safe_announce_path(name: str) -> str:
    """Resolve an announcement name to its on-disk path, or '' if it's invalid.

    Two independent layers: the strict name regex (no separators, *.wav only) AND
    a realpath containment check that the resolved path stays inside ANNOUNCE_DIR —
    so no crafted name (traversal, absolute path, symlink) can escape the announce
    directory. Pure given the filesystem; unit-tested."""
    if not _ANNOUNCE_NAME.match(name or ""):
        return ""
    base = os.path.realpath(ANNOUNCE_DIR)
    path = os.path.realpath(os.path.join(base, name))
    if not path.startswith(base + os.sep):
        return ""
    return path


def _scope_allowed(scope) -> bool:
    """★ May this connection reach the app? Pure, so it is testable off-box.

    THE DEFECT THIS SHAPE EXISTS FOR. Until 0.93.0 this logic was
    ``@app.middleware("http")``, i.e. Starlette's BaseHTTPMiddleware — which
    returns early for any scope whose type is not ``"http"``. That was correct
    while every route was HTTP. The moment a WebSocket route is added it stops
    being correct in the worst possible way: the new route inherits NO guard,
    and because this add-on runs host_network with ``--host 0.0.0.0``, the
    terminal would have been reachable, unauthenticated, from the LAN — on the
    one port that cannot be switched off, because it is the Ingress panel.

    So the guard is now structural: it sits at the ASGI layer, dispatches on the
    scope type, and a future WebSocket route cannot forget to call it.

    The decision itself is _refusal_reason(), which also says WHY, for the log
    line; this is that decision as a yes or no.
    """
    return not _refusal_reason(scope)


# Why a connection was refused. For the server-side log line ONLY: the client
# is answered the same generic `forbidden` whatever the cause, so a prober learns
# nothing from the response about which of these it tripped.
REFUSED_NOT_INGRESS = "not from ingress"
REFUSED_HEADER_MISSING = "missing token"
REFUSED_HEADER_WRONG = "bad token"
REFUSED_LAN_ANNOUNCE_OFF = "LAN announce is off (no announce_token set)"


def _token_matches(sent: str, expected: str) -> bool:
    """Constant-time comparison of the presented announce token.

    `==` on two strings returns at the first differing character, so its timing
    says how much of a guess was right. compare_digest is given bytes so that a
    non-ASCII token compares instead of raising TypeError; UTF-8 is one-to-one,
    so the answer is the one `==` gave."""
    return hmac.compare_digest(sent.encode("utf-8", "surrogatepass"),
                               expected.encode("utf-8", "surrogatepass"))


def _refusal_reason(scope) -> str:
    """"" when this connection may reach the app, otherwise why it may not."""
    stype = scope.get("type")
    if stype not in ("http", "websocket"):
        return ""                         # lifespan MUST pass through

    client = scope.get("client")
    host = client[0] if client else ""    # None (a test client, or a UNIX
    if host.startswith("::ffff:"):        # socket) -> "" -> denied
        host = host[7:]

    # Set only on the announce POST, whose refusal from the LAN has a more
    # useful name than "not from ingress".
    announce_refusal = ""
    # The exemptions are HTTP-only, and that ordering is load-bearing: a
    # websocket scope carries no "method" key, so a `.get("method", "GET")`
    # workaround plus the /announce/ prefix test would exempt WebSockets
    # outright — reintroducing the hole this function exists to close.
    if stype == "http":
        path = scope.get("path") or ""
        method = scope.get("method", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        # Two read-only GETs are fetched over the LAN by dumb devices (not the
        # Supervisor ingress client):
        #   * /announce/<name>.wav — a media player fetching an ephemeral,
        #     name-validated announcement WAV (see serve_announcement).
        #   * /phonebook.xml — the WP826 cordless fetching its Remote Phonebook
        #     (it can't ride Ingress); read-only, low-sensitivity.
        #
        # v0.106.0: only the SPEAKER clips (`a<digits>.wav`, written by the
        # switchboard-announce AGI for HA media players). The handset clips
        # (`ann-<ext>-<32hex>.wav`) are played by Asterisk straight from disk and
        # never fetched over the LAN — and their names are written into the
        # shared-folder ledger, so exempting them let anything that could read
        # /share download what was said. A speaker clip's name is 64 random
        # bits, and the clip is deleted five to six minutes after it is written
        # (announce_clip.speaker_clip_name, CLIP_MAX_AGE_S).
        if method == "GET" and (_LAN_ANNOUNCE_PATH.fullmatch(path) or path == "/phonebook.xml"):
            return ""
        # The HA media_player custom-component triggers announcements over the
        # LAN from the Core container — allow POST /api/announce ONLY when it
        # carries the shared announce token. Disabled unless a token is
        # configured; the endpoint can still only play a local clip to a known
        # ext (never an outside call).
        if method == "POST" and path.startswith("/api/announce/"):
            tok = _announce_token()
            sent = headers.get("x-announce-token") or ""
            if tok and sent and _token_matches(sent, tok):
                return ""
            announce_refusal = (REFUSED_LAN_ANNOUNCE_OFF if not tok
                                else REFUSED_HEADER_MISSING if not sent
                                else REFUSED_HEADER_WRONG)

    if _client_allowed(host):
        return ""
    return announce_refusal or REFUSED_NOT_INGRESS


_LAN_ANNOUNCE_PATH = re.compile(r"/announce/a[0-9]{1,24}\.wav")

# --------------------------------------------------------------------------- #
# ★ THE REFUSAL LOG LINE, AND WHY IT IS RATE-LIMITED (2026-10-14 review).
#
# A refused HTTP request used to leave nothing behind: the guard wrote its 403
# straight to the socket, and uvicorn runs with --no-access-log (which keeps the
# 4 s status poll out of the journal). A LAN probe of this port, or a wrong
# announce token tried a thousand times, was indistinguishable from silence, and
# a review reading zero refusals could not tell "nobody tried" from "nobody
# could see".
#
# One line per refusal would be the obvious fix and is the wrong one. journald
# rate-limits docker.service AS A WHOLE, so one host on the LAN looping on this
# port could push every other container's lines past the limit — including the
# lines that would explain what it was doing. So the first refusal from an
# address is logged in full, the rest from that address for the next ten
# minutes are only counted, and the count comes out as one summary line when
# the window closes (at the next refusal from anyone, or at the housekeeping
# tick). The table is bounded, and addresses past the bound share one counter,
# so even a scan from many addresses costs a fixed number of lines per window.
#
# Never the token, the query string or a header: the line names the address,
# the method, the path (control characters replaced, truncated) and the reason.
# Nor a speaker clip's name: only a GET is exempt, so a HEAD for a live clip is
# refused, and its name is the one credential a LAN fetch needs — every
# clip-shaped name in a logged path is written as `a<digits>.wav`.
#
# HTTP only. A refused WebSocket handshake is already logged, once per
# handshake, by uvicorn itself ('<client> - "WebSocket <path>" 403'), and a
# second line here would double it. That line is uvicorn's, so none of the
# above bounds it: a host looping on handshakes still costs a line apiece.
# --------------------------------------------------------------------------- #
_REFUSAL_LOG_WINDOW_S = 600.0
_REFUSAL_LOG_HOSTS = 256
_REFUSAL_LOG_PATH_MAX = 96
_refusal_lock = threading.Lock()
# (address, reason) -> [window start (monotonic), refusals counted but not
# logged]. Keyed on the reason too, so a new reason from the same address (a
# missing token, then a mistyped one) gets a line of its own.
_refusals: dict = {}
# [window start, count] for refusals from addresses that found the table full.
_refusals_overflow = [0.0, 0]
# Printable ASCII less the space, so a logged value is one token: neither a
# newline nor a requester's own " from <address>" can forge a line or a field.
_UNPRINTABLE = re.compile(r"[^\x21-\x7e]")
# Searched, not matched, and before truncation: a clip name in a longer path
# (`/announce/a<digits>.wav/`, `//announce/...`) is hidden too, and never cut
# into a prefix that survives.
_CLIP_NAME_IN_PATH = re.compile(r"a[0-9]{1,24}\.wav")


def _log_safe(value, limit: int) -> str:
    """`value` fit for one journal line: truncated, then every character outside
    printable ASCII replaced. scope["path"] is percent-DECODED, so a request for
    /%0a... arrives with a real newline in it, and printed raw that would forge
    a second line saying whatever the requester liked."""
    s = str(value or "")
    cut = len(s) > limit
    return _UNPRINTABLE.sub("?", s[:limit]) + ("..." if cut else "")


def _log_path(path) -> str:
    """A refused request's path for its log line: any speaker-clip name hidden,
    then made _log_safe."""
    return _log_safe(_CLIP_NAME_IN_PATH.sub("a<digits>.wav", str(path or "")),
                     _REFUSAL_LOG_PATH_MAX)


def _refusal_summaries(now: float, force: bool = False) -> list:
    """Close every window that has run its course (every window, with `force`)
    and return the summary lines of those that counted anything. The caller
    holds _refusal_lock."""
    minutes = int(_REFUSAL_LOG_WINDOW_S // 60)
    out = []
    for (host, reason), (start, count) in list(_refusals.items()):
        if not force and now - start < _REFUSAL_LOG_WINDOW_S:
            continue
        del _refusals[(host, reason)]
        if count:
            span = (f"in the {minutes} min after the one logged"
                    if now - start >= _REFUSAL_LOG_WINDOW_S else
                    f"in the {int(now - start)} s since the one logged (stopping)")
            out.append(f"[switchboard-webui] refused {count} more request(s) from "
                       f"{host} ({reason}) {span}")
    start, count = _refusals_overflow
    if count and (force or now - start >= _REFUSAL_LOG_WINDOW_S):
        out.append(f"[switchboard-webui] refused {count} request(s) from addresses "
                   f"past the first {_REFUSAL_LOG_HOSTS} in {minutes} min, not "
                   "logged one by one")
        _refusals_overflow[:] = [0.0, 0]
    return out


def _log_refusal(host: str, method: str, path: str, reason: str,
                 now: float | None = None) -> bool:
    """Log this refusal, or count it against its address's window. True when it
    was written out as a line of its own."""
    now = time.monotonic() if now is None else now
    if host.startswith("::ffff:"):
        host = host[7:]
    host = _log_safe(host, 64) or "unknown"
    minutes = int(_REFUSAL_LOG_WINDOW_S // 60)
    with _refusal_lock:
        lines = _refusal_summaries(now)
        entry = _refusals.get((host, reason))
        if entry is not None:
            entry[1] += 1
            logged = False
        elif len(_refusals) >= _REFUSAL_LOG_HOSTS:
            if not _refusals_overflow[1]:
                _refusals_overflow[0] = now
            _refusals_overflow[1] += 1
            logged = False
        else:
            _refusals[(host, reason)] = [now, 0]
            lines.append(f"[switchboard-webui] refused {_log_safe(method, 16)} "
                         f"{_log_path(path)} from {host}: "
                         f"{reason} (further refusals from this address for this "
                         f"reason are counted for {minutes} min)")
            logged = True
    for line in lines:
        print(line, flush=True)
    return logged


def _flush_refusal_summaries(now: float | None = None, force: bool = False) -> None:
    """Write the summary of every window that has closed. The housekeeping tick
    calls this, so a burst that simply stops is still summarised; at exit it runs
    with `force`, so a window still open when the web UI stops is not lost."""
    now = time.monotonic() if now is None else now
    with _refusal_lock:
        lines = _refusal_summaries(now, force)
    for line in lines:
        print(line, flush=True)


class RestrictToIngress:
    """Pure-ASGI guard covering http AND websocket scopes.

    Rejecting a WebSocket means closing it BEFORE any accept: uvicorn renders a
    pre-handshake close as a 403 on the handshake itself. Accept-then-close
    would complete the upgrade first, which is a working socket for however long
    it takes to close it.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        reason = _refusal_reason(scope)
        if not reason:
            await self.app(scope, receive, send)
            return
        if scope.get("type") == "websocket":
            await receive()               # drain the initial websocket.connect
            await send({"type": "websocket.close", "code": 1008})
            return
        client = scope.get("client")
        _log_refusal(client[0] if client else "", scope.get("method", ""),
                     scope.get("path") or "", reason)
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"error":"forbidden"}'})


app.add_middleware(RestrictToIngress)

if _HAVE_FASTAPI:
    # Starlette's automatic slash-redirect builds an ABSOLUTE url from the
    # scheme plus the forwarded Host, so its Location drops the Ingress prefix
    # entirely (and over Nabu Casa is also an https->http downgrade the browser
    # blocks). Already latent today on `GET /api/status/`. Every fetch the page
    # makes is relative, and /phonebook.xml + /announce/{name} are exact paths,
    # so nothing depends on the synthesiser.
    app.router.redirect_slashes = False


@app.get("/announce/{name}")
def serve_announcement(name: str):
    """Serve a generated announcement WAV to a LAN media player (play_media). The
    name is validated AND realpath-contained to ANNOUNCE_DIR (safe_announce_path),
    so no user-supplied value can reach a path outside the announce directory."""
    path = safe_announce_path(name)
    if not path:
        return JSONResponse({"error": "bad name"}, status_code=400)
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="audio/wav")


# Delivery-attempt records live in the shared `delivery` module so the wake-up
# scheduler writes to the same file with the same shape -- the announce path and
# the alarm clock fail in the same ways and should be readable together.
try:
    import delivery as _delivery
except Exception:  # noqa: BLE001 - the webui must import without it
    _delivery = None


# 8 kHz mono 16-bit PCM = 16000 bytes/s. 90 s is generous for a spoken alert and
# still well under the 72 s that was observed repeating on the cordless. Taken
# from announce_clip for the same reason the cap is taken from `delivery`: the
# retry re-measures a clip's duration before replaying it, and two copies of the
# arithmetic would let the two admit different clips.
ANNOUNCE_BYTES_PER_SECOND = announce_clip.ANNOUNCE_BYTES_PER_SECOND
# ★ THE CAP IS READ FROM `delivery`, NOT DEFINED HERE. v0.98.0 gave the announce
# path a reconciler, and that reconciler's horizon — how long it waits before
# calling an announcement undelivered — is derived from this number. Two copies
# would let this one grow while the horizon stayed put, and the result would be
# a "never arrived" record filed against an announcement still playing: a false
# alarm aimed squarely at the LONGEST announcements, the ones most worth getting
# right. The literal below is the dev-box fallback for when the module is absent.
ANNOUNCE_MAX_SECONDS = float(getattr(_delivery, "ANNOUNCE_MAX_SECONDS", 90.0))
# ...and the two outcome names this file writes that another program has to be
# able to spell: taken from `delivery` for the same reason the cap is. The
# fallbacks are INERT — with the module absent _record_delivery() writes nothing
# at all, so no ledger can ever receive them; they exist only so this module
# still imports on a dev box without it.
ANNOUNCE_ORIGINATE_FAILED = getattr(_delivery, "ANNOUNCE_ORIGINATE_FAILED",
                                    "announce-originate-failed")
ANNOUNCE_GUARD_UNJUDGED = getattr(_delivery, "ANNOUNCE_GUARD_UNJUDGED",
                                  "announce-guard-unjudged")
ANNOUNCE_SKIPPED_BUSY = getattr(_delivery, "ANNOUNCE_SKIPPED_BUSY", "skipped-busy")
ANNOUNCE_UNREACHABLE = getattr(_delivery, "ANNOUNCE_UNREACHABLE", "unreachable")
ANNOUNCE_DUPLICATE_SUPPRESSED = getattr(_delivery, "ANNOUNCE_DUPLICATE_SUPPRESSED",
                                        "duplicate-suppressed")
ANNOUNCE_DUPLICATE_PENDING = getattr(_delivery, "ANNOUNCE_DUPLICATE_PENDING",
                                     "duplicate-pending")
# One window for both halves of the duplicate check (see delivery.content_verdict):
# taken from `delivery` so the scheduler's replay rule and this handler can never
# disagree about it. The literal is the dev-box fallback.
ANNOUNCE_DEDUP_WINDOW_S = float(
    getattr(_delivery, "ANNOUNCE_DEDUP_WINDOW_S", None)
    if _delivery is not None and hasattr(_delivery, "ANNOUNCE_DEDUP_WINDOW_S")
    else (os.environ.get("ANNOUNCE_DEDUP_WINDOW_S", "300") or 300))
# ext -> (digest, monotonic seconds). Process-local by design: a restart should
# not inherit a suppression decision made before it. The ledger half is what
# survives one.
_ANNOUNCE_LAST: dict = {}

# ★ THE CONTENT TAG (v0.106.0). Rows in the shared-folder ledger name WHAT was
# said by an HMAC of the rendered audio's sha256, keyed with a secret kept in the
# add-on's own /data — never /share, which other add-ons can read. espeak-ng is
# deterministic, so a plain hash on a shared row would let any reader of /share
# confirm a guessed sentence ("front door unlocked"); the keyed tag only lets this
# add-on recognise its own repeats. Only this process computes tags; the scheduler
# only compares them.
ANNOUNCE_TAG_KEY_PATH = os.environ.get("SWITCHBOARD_ANNOUNCE_TAG_KEY",
                                       "/data/announce-tag.key")
_TAG_KEY_LEN = 32
_TAG_KEY_LOCK = threading.Lock()
_TAG_KEY: list = [b""]          # cached on success only; a failure is retried


def _read_tag_key(path: str) -> bytes:
    """The key at `path`, or b"" when there is none of the right shape. Raises
    OSError when the path is there but must not be trusted (a link, a FIFO)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return b""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path}: not a regular file")
        if st.st_size != _TAG_KEY_LEN:
            return b""
        key = os.read(fd, _TAG_KEY_LEN)
        return key if len(key) == _TAG_KEY_LEN else b""
    finally:
        os.close(fd)


def _announce_tag_key() -> bytes:
    """The content-tag key, created on first use (32 random bytes, 0600, written
    to a temp name and renamed into place). b"" when it cannot be had — then no
    row carries a tag and identical announcements are matched in memory only,
    exactly as before v0.106.0."""
    with _TAG_KEY_LOCK:
        if _TAG_KEY[0]:
            return _TAG_KEY[0]
        path = ANNOUNCE_TAG_KEY_PATH
        try:
            key = _read_tag_key(path)
            if not key:
                key = secrets.token_bytes(_TAG_KEY_LEN)
                tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                renamed = False
                try:
                    try:
                        if os.write(fd, key) != _TAG_KEY_LEN:
                            raise OSError(f"{tmp}: short write")
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    os.replace(tmp, path)
                    renamed = True
                finally:
                    if not renamed:     # never leave a half-made key behind in /data
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
        except OSError as exc:
            print(f"[switchboard-webui] announce content key unavailable ({exc}); "
                  "identical announcements are matched in memory only", flush=True)
            return b""
        _TAG_KEY[0] = key
        return key


def _content_tag(digest: str) -> str:
    """The 12-hex content tag for a rendered clip's sha256, or "" without one."""
    if not digest:
        return ""
    key = _announce_tag_key()
    if not key:
        return ""
    return hmac.new(key, b"switchboard-announce-content-v1\0" + digest.encode("ascii"),
                    hashlib.sha256).hexdigest()[:12]


def _content_verdict(ext: str, tag: str):
    """The ledger half of the duplicate check: (answered, verdict).

    `answered` is False when the ledger could not be asked — no tag, no module,
    the window turned off, an unreadable file, a failure — and then the in-memory
    window decides, exactly as it did before v0.106.0. Otherwise `verdict` is
    delivery.content_verdict's: ("heard", row), ("pending", row) or None."""
    if _delivery is None or not tag or ANNOUNCE_DEDUP_WINDOW_S <= 0:
        return False, None
    try:
        now = time.time()
        since = now - ANNOUNCE_DEDUP_WINDOW_S
        recs = _delivery.read_content_tail(since - _delivery.CONTENT_ASK_REACH)
        if recs is None:
            print(f"[switchboard-webui] announce {ext}: the delivery ledger could not "
                  "be read for the duplicate check; deciding in memory", flush=True)
            return False, None
        # ★ NO ROWS IS NO EVIDENCE. An absent, emptied or unwritable ledger reads
        # exactly like a room that has never been announced to — and answering
        # "not a duplicate" from that would silently switch the in-memory window
        # off as well, which is the only half left when the ledger is not being
        # written. Unless this room's own history is in there, the memory half
        # decides.
        if not any(r.get("kind") == "announce" and str(r.get("ext") or "") == ext
                   for r in recs):
            return False, None
        return True, _delivery.content_verdict(ext, tag, since, recs, now=now)
    except Exception as exc:  # noqa: BLE001 — a check that fails must not refuse
        print(f"[switchboard-webui] announce {ext}: duplicate check failed ({exc}); "
              "deciding in memory", flush=True)
        return False, None


def _announce_seconds(path: str) -> float | None:
    """Approximate clip duration from the rendered WAV's size.

    A byte count is enough to catch a runaway announcement and needs no audio
    library. Returns None when the file cannot be measured -- an unmeasurable
    clip must not be refused, since failing closed here would silence alerts.

    Delegates to announce_clip so the retry, which re-measures a clip it is about
    to replay, cannot measure it differently from the handler that admitted it."""
    return announce_clip.clip_seconds(path)


def _announce_digest(path: str) -> str:
    """Content hash of the rendered audio, so an identical payload is RECOGNISABLE.

    Each render currently gets a fresh uuid, so three byte-identical
    announcements look like three different ones -- which is precisely why a
    repeating payload went unnoticed until a duration histogram exposed it."""
    import hashlib
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _is_duplicate_announce(ext: str, digest: str, now: float | None = None) -> bool:
    """True when this exact payload ALREADY PLAYED to this ext very recently.

    ★ PURE. It reads the window and does not touch it. Marking is
    `_mark_announce_played()`, called only where an announcement is actually
    dispatched.

    v0.85.0 — this used to record the attempt itself, before any of the guards
    below it had run, and its docstring called that deliberate: "a repeat pushes
    the window forward rather than letting a producer retry past it every N
    seconds." That reasoning holds for an announcement that PLAYED. Applied to
    one that was refused it produces a lockout with no exit:

        t=0    payload D arrives -> window set to t=0 -> handset unreachable, 503
        t=30   caller retries D  -> window pushed to t=30 -> "duplicate", suppressed
        t=60   caller retries D  -> window pushed to t=60 -> suppressed
        ...

    Every retry renewed the very window it was trying to outlast, so an
    announcement refused once could never be delivered again while the caller
    kept trying. The callers that retry are the alerting ones.

    Anchoring the window to a real playback also turns it back into a rate limit
    rather than a lockout: a producer repeating identical content gets one
    playback per window, instead of one and then silence forever.
    """
    now = now if now is not None else time.monotonic()
    prev = _ANNOUNCE_LAST.get(ext)
    if not prev:
        return False
    prev_digest, prev_ts = prev
    return prev_digest == digest and (now - prev_ts) < ANNOUNCE_DEDUP_WINDOW_S


def _mark_announce_played(ext: str, digest: str, now: float | None = None) -> None:
    """Start the suppression window. Called ONLY once an announcement has been
    dispatched to the handset — never on a refusal, because a refusal did not
    play anything and must not silence the retry."""
    if digest:
        _ANNOUNCE_LAST[ext] = (digest, now if now is not None else time.monotonic())


def _announce_name(ext: str) -> str:
    """A safe, UNIQUE *.wav filename for a per-ext announcement clip. A uuid4 hex
    (not pid+second, which collide on two announces to the same ext within one
    wall-clock second — the second render would overwrite the WAV the first is about
    to Play). ann-<ext>-<32hex>.wav is ~45 chars of [a-z0-9-], so it satisfies
    _ANNOUNCE_NAME and round-trips through safe_announce_path."""
    return f"ann-{ext}-{uuid.uuid4().hex}.wav"


def _cleanup_announce_dir(max_age: int = 300) -> None:
    """Prune announcement WAVs older than max_age seconds. Best-effort; never raises
    into a request, so the ephemeral clips under /run don't accumulate.

    Runs at the top of every announce POST and once a minute from the
    housekeeping thread below. The default is announce_clip.CLIP_MAX_AGE_S,
    kept as a literal here because the retry's age cap is pinned against THIS
    signature (tests/test_announce_retry.py); test_app.py pins the two equal."""
    try:
        os.makedirs(ANNOUNCE_DIR, exist_ok=True)
    except OSError:
        return
    announce_clip.sweep(ANNOUNCE_DIR, max_age)


# ★ SPOKEN REPLIES A HANGUP LEFT IN /tmp (v0.123.0). Every reply spoken on a call
# is rendered by switchboard-tts to /tmp/<prefix>-<pid>-<n>.wav (agi_speech.say,
# and the say() of switchboard-assistant.agi and switchboard-automation.agi), and
# the AGI unlinks it in a `finally`. Asterisk ends a hung-up AGI with SIGHUP to its
# own pid, no AGI handles SIGHUP, and the default action kills Python without
# running a `finally`. So a hangup during Playback leaves the WAV, and a hangup
# during synthesis leaves an orphaned switchboard-tts that publishes it
# afterwards. Both reproduced in the 0.121.0 container. Nothing else removes
# them until the Supervisor recreates the container, and an assistant reply can
# quote the caller.
#
# The name rule is exactly what the three producers mint, plus the ".part"
# switchboard-tts writes before its os.replace (left behind when synthesis is
# killed mid-write). Any other name in /tmp, a switchboard-tts.* one included,
# falls outside it and is never touched. tests/test_app.py derives the
# producers' names from their source and fails if one falls outside this.
REPLY_WAV_DIR = "/tmp"
_REPLY_WAV_NAME = re.compile(r"sw-(?:voice|asst|auto)-[0-9]+-[0-9]+\.wav(?:\.part)?")
# Asterisk opens the file when Playback starts and reads that open file, and an
# unlink never reaches an open inode, so the age only has to outlast the gap
# between the file appearing and Playback opening it: milliseconds. Ten minutes
# also outlasts a whole synthesis (the callers' limits are 20 and 25 s), so even
# a still-growing .part is never taken.
REPLY_WAV_MAX_AGE_S = 600


def _sweep_reply_wavs(directory: str | None = None, max_age: float = REPLY_WAV_MAX_AGE_S,
                      now: float | None = None) -> int:
    """Remove the spoken-reply WAVs a hung-up call left in `directory` (default
    REPLY_WAV_DIR) more than `max_age` seconds after they were last written;
    return how many went. Only names matching _REPLY_WAV_NAME, only regular
    files: /tmp is shared by every process in the container, so a link or a
    directory with such a name is left alone (and unlink, which removes a name
    and never follows it, could not reach anything else in any case).
    Best-effort: it never raises, like announce_clip.sweep."""
    directory = directory or REPLY_WAV_DIR
    # Wall clock, because mtime is (as in announce_clip.sweep).
    now = time.time() if now is None else now
    removed = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not _REPLY_WAV_NAME.fullmatch(entry.name):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode) and now - st.st_mtime > max_age:
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


# ★ ONE CLOCK FOR THE CHORES THAT MUST NOT WAIT FOR TRAFFIC (2026-10-14 review).
# Both of these used to happen only when something else did: a clip was pruned
# when the NEXT announcement arrived, so the last speaker clip stayed fetchable
# from the LAN until then, however many days that was; and a refusal window's
# summary would come out only at the next refusal. This process is the one
# long-lived owner of both, so the tick lives here. Started only under the real
# app — the test box imports this module without FastAPI and must not grow a
# thread per import.
_HOUSEKEEPING_INTERVAL_S = 60.0


def _housekeeping_once() -> None:
    # Sweep only a directory that exists. _cleanup_announce_dir creates it,
    # which is right before a POST writes a clip and wrong on a timer: a
    # directory this root process made would not be the asterisk-owned one
    # switchboard-config prepares, and the speaker AGI could not write into it.
    if os.path.isdir(ANNOUNCE_DIR):
        _cleanup_announce_dir()
    _sweep_reply_wavs()
    _flush_refusal_summaries()


def _housekeeping_loop(interval: float = _HOUSEKEEPING_INTERVAL_S) -> None:
    """Run the chores now (a web-UI restart inside a running container finds
    whatever the last process left) and then every `interval` seconds."""
    while True:
        try:
            _housekeeping_once()
        except Exception as exc:  # noqa: BLE001 — a failed chore must not end the clock
            print(f"[switchboard-webui] housekeeping failed: {exc}", flush=True)
        time.sleep(interval)


if _HAVE_FASTAPI:
    threading.Thread(target=_housekeeping_loop, name="switchboard-housekeeping",
                     daemon=True).start()
    # uvicorn exits normally on SIGTERM, so this runs on every stop and restart.
    atexit.register(_flush_refusal_summaries, None, True)


def _record_delivery(ext: str, kind: str, outcome: str, **extra) -> None:
    if _delivery is not None:
        _delivery.record(ext, kind, outcome, **extra)


def _record_wakeup_change(ext: str, entry: dict | None = None,
                          removed: bool | None = None) -> None:
    """A dashboard wake-up set (`entry`) or cancel (`removed`), in the ledger.

    ★ 2026-09-14. Recorded as `web` so the wake-up reconciler can tell it from
    the same change dialled on the room's own phone: only the phone proves the
    sleeper is awake, and a dashboard set during a ring may be somebody setting
    it FOR them. It also answers a question nothing could that morning — ext
    14's 05:50 wake-up escalated, and no ledger said who had set it or how.

    Best-effort: the request has already succeeded, and its telemetry must not
    turn it into an error.
    """
    if _delivery is None:
        return
    try:
        _delivery.record_wakeup_change(ext, _delivery.SOURCE_WEB,
                                       entry=entry, removed=removed)
    except Exception as exc:  # noqa: BLE001
        print(f"[switchboard-webui] could not record the wake-up change for "
              f"{ext}: {exc}", flush=True)


@app.post("/api/announce/{ext}")
async def api_announce(ext: str, request: Request) -> JSONResponse:
    """Speak an announcement OUT one room handset — the SIP "media player" that lets
    HA / the ecoflow-panel announce to the cordless like an ecobee.

    Body: {"text": "<message>"} OR {"url": "<http(s) audio>"}. text is rendered offline
    with espeak-ng; url fetches a WAV (decoded in pure Python) or a non-WAV clip (e.g.
    an MP3 from tts.piper via HA's tts_proxy, decoded with ffmpeg if it is present).
    Either way the speech is shaped for the phone band (announce_asterisk; unmastered
    if ffmpeg cannot do it) and we produce an 8 kHz mono 16-bit PCM WAV (what Asterisk
    Playback reads) under ANNOUNCE_DIR, then Originate a Playback to the ext via
    ami.announce_to_ext — paired with the phone auto-answering calls from CID 8000.
    The ext is validated against the configured rooms (which include the cordless)
    AND the digit regex, so this can only play a local clip to a known endpoint,
    never place an outside call. Reachable from Supervisor/loopback, or over the LAN
    with the X-Announce-Token header (see the middleware).

    When the target phone is already on (or being offered) a call, the originate is
    SKIPPED and the response is {"ok": true, "skipped": "busy", "device_state": ...}
    — see the busy-guard comment below."""
    opts = load_options()
    if ext not in configured_room_exts(opts) or not valid_ext(ext):
        return JSONResponse({"ok": False, "error": "unknown extension"}, status_code=404)
    if announce_asterisk is None:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    body = await _json_body(request)
    text = str(body.get("text") or "").strip()
    url = str(body.get("url") or "").strip()
    if not text and not url:
        return JSONResponse({"ok": False, "error": "text or url required"}, status_code=400)
    if text and len(text) > ANNOUNCE_MAX_TEXT:
        return JSONResponse({"ok": False, "error": "text too long"}, status_code=400)

    # This is an async handler on a single-worker uvicorn loop, so every blocking
    # step — espeak (up to 20s), the URL fetch (up to 15s), the mastering (one ffmpeg
    # process, up to 10s) or the pure-Python resample, the AMI originate, and the dir
    # cleanup — is offloaded with asyncio.to_thread;
    # otherwise a single render would freeze the whole webui (the 4s /api/status
    # poll, hangup, transfer) for its full duration.
    await asyncio.to_thread(_cleanup_announce_dir)
    path = safe_announce_path(_announce_name(ext))
    if not path:
        return JSONResponse({"ok": False, "error": "internal"}, status_code=500)
    try:
        if text:
            built = await asyncio.to_thread(announce_asterisk.build_announcement_8k, text, path)
        elif url.startswith("http://") or url.startswith("https://"):
            built = await asyncio.to_thread(announce_asterisk.render_url_to_8k, url, path)
        else:
            return JSONResponse({"ok": False, "error": "bad url"}, status_code=400)
    except Exception as exc:  # a render hiccup must not 500 the handler
        print(f"[switchboard-webui] announce build {ext} failed: {exc}", flush=True)
        built = False
    if not built:
        return JSONResponse({"ok": False, "error": "render failed"}, status_code=502)

    # Duration guard. Four live announcements ran 66-72 s each, and three of them
    # were bit-identical (billsec 72, rxcount 3626) from three DIFFERENT files --
    # either the producer re-renders the same payload with no dedup, or something
    # upstream truncates at ~72.5 s. Both possibilities live in HA/TTS rather than
    # here, but the handset is what pays for them: a 72-second unsolicited
    # announcement holds the cordless off-hook, and an inbound call arriving
    # during one lands as call-waiting instead of a normal ring.
    #
    # REJECT rather than truncate. Silently clipping an announcement is exactly
    # the failure the audit could not rule out; a refusal that names itself is
    # always better than audio that stops mid-sentence with no record.
    secs = _announce_seconds(path)
    if secs is not None and secs > ANNOUNCE_MAX_SECONDS:
        print(f"[switchboard-webui] announce {ext} refused: {secs:.1f}s exceeds "
              f"{ANNOUNCE_MAX_SECONDS}s", flush=True)
        _record_delivery(ext, "announce", "too-long", seconds=round(secs, 1))
        return JSONResponse({"ok": False, "skipped": "too-long",
                             "seconds": round(secs, 1)}, status_code=413)

    # Duplicate suppression. An identical payload repeating every ~15 minutes is
    # noise, not information -- and the repeat is invisible today because each
    # render gets a fresh uuid, so three identical announcements look like three
    # different ones.
    digest = _announce_digest(path)
    tag = await asyncio.to_thread(_content_tag, digest)

    # Playback wants the path WITHOUT the extension (it resolves "<path>.wav").
    sound = path[:-4] if path.endswith(".wav") else path

    # Busy-guard: if the phone is already on (or being offered) a call — e.g. an
    # earlier announcement still playing — a second INVITE cannot auto-answer and
    # would RING the handset as call waiting. An announcement queued behind an
    # in-progress one adds nothing, so skip the originate and report the clip as
    # handled ("ok" with a "skipped" marker, so callers don't retry-replay it once
    # the line frees up). An unreadable state ("") is NOT busy — the guard fails
    # open rather than ever silencing an alarm. Announce-path only: normal
    # inbound/outbound calls to the ext are unaffected.
    #
    # Both refusals below carry the clip (v0.105.2): no audio played, so the
    # scheduler's retry replays it once the handset reads idle. See
    # delivery.ANNOUNCE_GUARD_REFUSED. The responses are unchanged — busy
    # answers "handled", unreachable answers 503 — and the Home Assistant media
    # player that carries almost every announcement logs a non-200 and never
    # raises it, so its producers do not re-send on either; the replay is the
    # second attempt.
    state = await asyncio.to_thread(get_device_state, ext)
    # ★ THE DUPLICATE CHECK, FROM THE LEDGER (v0.106.0). Until this release the
    # only check was the in-memory window, armed by an Originate from THIS
    # process whose pre-flight judged. Past it the same words reached a room
    # twice — the first copy was the scheduler's replay, went out while the state
    # read could not judge, or played before a web-UI restart — and inside it the
    # window said "duplicate" even when the room had since been asked for
    # something DIFFERENT, or when the first copy never played at all.
    #
    # So whenever the ledger can answer, the LEDGER decides: the same content
    # reached this room inside the window with nothing different said since
    # ("heard"), or the same content is still on its way ("pending" — in flight,
    # or waiting for the retry). Both are answered "duplicate" and recorded with
    # the clip for the join, and NEITHER row is an ask: the copy the room is
    # already owed keeps its place in the retry, its age and its observations,
    # and a repeat never retires anything of its own accord. See
    # delivery.ANNOUNCE_DUPLICATE_PENDING. The in-memory window decides only
    # when the ledger cannot be asked.
    #
    # Placed AFTER the state read, so a delivery that lands while AMI is being
    # asked can only appear; BEFORE the guards, so a duplicate is answered
    # "duplicate" whatever the handset is doing. See delivery.content_verdict.
    answered, verdict = await asyncio.to_thread(_content_verdict, ext, tag)
    if answered and verdict is not None:
        kind, row = verdict
        heard = kind == "heard"
        print(f"[switchboard-webui] announce {ext} suppressed: identical audio "
              f"{'reached this room at' if heard else 'is already on its way,'} "
              f"{row.get('ts')} ({row.get('sound')})", flush=True)
        _record_delivery(ext, "announce",
                         ANNOUNCE_DUPLICATE_SUPPRESSED if heard else ANNOUNCE_DUPLICATE_PENDING,
                         sound=os.path.basename(sound), digest=tag,
                         seconds=round(secs or 0, 1),
                         basis="delivered" if heard else "pending",
                         matched=row.get("sound"),
                         **({"delivered_at": row.get("ts")} if heard
                            else {"asked_at": row.get("ts")}))
        return JSONResponse({"ok": True, "skipped": "duplicate"})
    if not answered and digest and _is_duplicate_announce(ext, digest):
        print(f"[switchboard-webui] announce {ext} suppressed: identical payload "
              f"within {ANNOUNCE_DEDUP_WINDOW_S}s", flush=True)
        _record_delivery(ext, "announce", ANNOUNCE_DUPLICATE_SUPPRESSED, basis="memory",
                         digest=tag or None, seconds=round(secs or 0, 1))
        return JSONResponse({"ok": True, "skipped": "duplicate"})
    if device_busy(state):
        print(f"[switchboard-webui] announce {ext} skipped: device {state}", flush=True)
        _record_delivery(ext, "announce", ANNOUNCE_SKIPPED_BUSY,
                         sound=os.path.basename(sound), device_state=state,
                         digest=tag or None)
        return JSONResponse({"ok": True, "skipped": "busy", "device_state": state})
    # Pre-flight the contact. An Originate to an endpoint with no contact cannot
    # create a channel — Asterisk logs `Could not create dialog to invalid URI`
    # and stops — and because there is no channel there is no dialplan, so no
    # SW_STAGE, no rtpqos and NO LEDGER ROW. Three such attempts in one audit
    # window left an ERROR line as their only trace. Checking first turns an
    # invisible failure into a recorded one, and skips a doomed Originate.
    if device_unreachable(state):
        print(f"[switchboard-webui] announce {ext} skipped: device {state} "
              "(no contact — the handset is not registered)", flush=True)
        _record_delivery(ext, "announce", ANNOUNCE_UNREACHABLE,
                         sound=os.path.basename(sound), device_state=state,
                         digest=tag or None)
        return JSONResponse({"ok": False, "skipped": "unreachable",
                             "device_state": state}, status_code=503)
    # ★ AND WHEN THE PRE-FLIGHT COULD NOT ANSWER AT ALL (2026-09-15).
    #
    # Both guards above fail open by design: get_device_state() returns "" on any
    # failure to read, and refusing to announce because we could not ask would
    # silence an alarm. That direction is kept. What is NOT kept is doing it in
    # silence — live at 01:42:12Z, 8.4 s after an add-on restart, AMI was not
    # answering yet, the unreachable guard written for exactly that window saw ""
    # and passed, and the Originate went to an endpoint that had not
    # re-registered. Asterisk logged `Could not create dialog to invalid URI
    # '19'` and that ERROR line was the whole trace: the ledger showed a queued
    # announcement and, three minutes later, `announce-unsettled`, with nothing
    # to say the check had been SKIPPED rather than passed. Third occurrence of
    # that shape (see delivery.py's ANNOUNCE_SETTLE_SECONDS for the 09-11 one).
    #
    # Carries the clip, so this row sits in the same join as every other row
    # about this announcement. No return: the announcement goes out exactly as
    # it did before.
    guard_unjudged = device_state_unjudged(state)
    if guard_unjudged:
        print(f"[switchboard-webui] announce {ext}: device state unreadable "
              f"({state!r}) — the reachability guard could not judge; "
              "announcing anyway", flush=True)
        _record_delivery(ext, "announce", ANNOUNCE_GUARD_UNJUDGED,
                         sound=os.path.basename(sound),
                         device_state=state or None, reason="state-unreadable")
    try:
        ok = await asyncio.to_thread(announce_to_ext, ext, sound)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] announce originate {ext} failed: {exc}", flush=True)
        _record_delivery(ext, "announce", ANNOUNCE_ORIGINATE_FAILED,
                         sound=os.path.basename(sound), reason="ami-error",
                         detail=str(exc)[:120])
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    if not ok:
        # AMI accepted the connection but refused the Originate. One row per
        # attempt and the cause on the row — see ANNOUNCE_ORIGINATE_FAILED.
        _record_delivery(ext, "announce", ANNOUNCE_ORIGINATE_FAILED,
                         sound=os.path.basename(sound), reason="refused")
    else:
        # v0.77.0 — the announce path recorded SIX failure outcomes and no
        # success one, so an announcement that rang out left nothing in any
        # ledger at all. Live, 2026-09-01 19:05:15: `Called 19` -> `is ringing`
        # -> AMI hung the channel up four seconds later, never answered. No
        # [switchboard-announce-play] ran, so no h-extension, so no callqos row
        # either. The announcement is absent from BOTH ledgers, and absence in a
        # delivery ledger reads as "we never tried".
        #
        # `ok` here means AMI ACCEPTED the Originate — what `ring-queued` means
        # on the wake-up side. The names differ (this one is pinned as
        # delivery.ANNOUNCE_QUEUED); delivery.py's announce reconciler joins it,
        # by the sound filename, to the `audio-delivered` row switchboard-callqos
        # writes to the delivery ledger from the hangup extension.
        _record_delivery(ext, "announce", "originate-queued",
                         sound=os.path.basename(sound), digest=tag or None)
        # ...and only NOW does the suppression window start. Every path above
        # this one — too-long, busy, unreachable and either flavour of
        # announce-originate-failed — leaves it untouched, so a caller that
        # retries a refusal is not answered with a duplicate verdict for
        # something that never played.
        #
        # ★ ...AND NOT WHEN THE PRE-FLIGHT COULD NOT JUDGE (v0.105.0). This is
        # the v0.85.0 lockout in a new dress, and the 2026-09-15 incident armed
        # it: the reachability guard read "" because AMI was not answering yet,
        # the Originate was ACCEPTED, `originate-queued` was written — and this
        # line then declared the payload played. Nothing played. An identical
        # re-send from Home Assistant inside ANNOUNCE_DEDUP_WINDOW_S would have
        # been answered {"ok": true, "skipped": "duplicate"}, and the only
        # producer that re-sends an identical payload is an alerting one.
        #
        # `ok` means AMI ACCEPTED the Originate, which on an endpoint with no
        # contact is exactly as much as it meant that night. When the guard could
        # not judge, acceptance is not evidence of audio, so the window stays
        # shut and the producer's retry is answered on its merits. The scheduler's
        # own retry covers the same clip from the other side.
        if not guard_unjudged:
            _mark_announce_played(ext, digest)
    return JSONResponse({"ok": ok, "sound": os.path.basename(sound)})


def build_phonebook_xml(rooms: list) -> str:
    """Render the configured rooms as a Grandstream GS Phonebook XML document: one
    <Contact> per room (name -> <FirstName>, ext -> <phonenumber>). Every ext is
    re-validated with valid_ext and every value XML-escaped, so a room name with
    & < > can't break the document or inject markup. Pure — unit-testable."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<AddressBook>"]
    for r in rooms or []:
        ext = str((r or {}).get("ext") or "").strip()
        if not valid_ext(ext):
            continue
        name = str((r or {}).get("name") or ext)
        out.append("  <Contact>")
        out.append(f"    <FirstName>{_xml_escape(name)}</FirstName>")
        out.append("    <LastName></LastName>")
        out.append('    <Phone type="Work">')
        out.append(f"      <phonenumber>{_xml_escape(ext)}</phonenumber>")
        out.append("      <accountindex>0</accountindex>")
        out.append("    </Phone>")
        out.append("  </Contact>")
    out.append("</AddressBook>")
    return "\n".join(out) + "\n"


@app.get("/phonebook.xml")
def phonebook_xml() -> Response:
    """Grandstream GS Phonebook XML of all configured rooms — the WP826 cordless's
    Remote Phonebook source, so it shows room NAMES on caller-ID and dials by name.
    Exempted from the ingress guard (see middleware) so the phone can fetch it on the
    LAN; read-only, exposing only the internal ext directory already on each handset."""
    xml = build_phonebook_xml(load_options().get("rooms") or [])
    return Response(content=xml, media_type="text/xml; charset=utf-8")


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/api/status")
def api_status() -> JSONResponse:
    opts = load_options()
    rooms_cfg = {str(r.get("ext")): r for r in (opts.get("rooms") or [])}
    trunk = opts.get("trunk") or {}

    ami_ok = True
    error = None
    try:
        # One AMI session for all three reads (endpoints + contacts + channels),
        # coalesced across concurrent refreshes/tabs by a short-TTL cache.
        endpoints, contacts, channels = cached_status_bundle()
    except (AMIError, OSError) as exc:
        ami_ok = False
        # Return a generic marker to the client; log the detail server-side only.
        error = "unreachable"
        print(f"[switchboard-webui] AMI unavailable: {exc}", flush=True)
        endpoints, contacts, channels = [], {}, []

    # Turn raw channel legs into readable calls ("Kitchen ↔ Office") and a
    # per-room "what is this phone doing right now" map. Tag each live leg with the
    # codec it negotiated (only runs while a call is up — no channels, no reads),
    # so the UI can show "↔ Outside · µ-law" and a transcode is visible at a glance.
    rooms_by_ext = {ext: (cfg.get("name") or ext) for ext, cfg in rooms_cfg.items()}
    codecs = codecs_for_channels(channels)
    for ch in channels:
        ch["codec"] = codecs.get(ch.get("channel", ""), "")
    summary = summarize_calls(channels, rooms_by_ext)
    by_ext = summary["by_ext"]
    # ext -> active channel name, so the "Hang up" button can target it; and
    # ext -> the FAR leg's channel, so "Transfer" can redirect the other party.
    chan_by_ext = channels_by_ext(channels)
    peer_by_ext = peer_channels_by_ext(channels, rooms_by_ext)

    # Which rooms have a "you have a message / call the operator" stutter-tone
    # flag set (persistent UI source of truth; the badge mirrors it).
    mwi_set = set()
    if mwi_store is not None:
        try:
            mwi_set = set(mwi_store.exts())
        except Exception:  # never let a store hiccup break /api/status
            mwi_set = set()

    # Registration is derived from DeviceState (the signal Asterisk already
    # aggregates from contact reachability); the contact row is enrichment
    # (status text + RTT) only. See ami.is_registered.
    rooms = []
    seen = set()
    for ep in endpoints:
        name = ep["name"]
        if name == "trunk":
            continue
        seen.add(name)
        cfg = rooms_cfg.get(name, {})
        contact = contacts.get(name, {})
        device_state = ep["state"]
        c_status = contact.get("status", "")
        registered = is_registered(device_state, c_status)
        call = by_ext.get(name, {})
        rooms.append(
            {
                "ext": name,
                "label": cfg.get("name", name),
                "device_state": device_state,
                "registered": registered,
                "contact_status": c_status or ("Reachable" if registered else "Unregistered"),
                "rtt": contact.get("rtt", ""),
                # What this phone is doing now (empty when idle): "Ringing" /
                # "Talking" and the other party ("Office", "Outside", "Operator").
                "call_state": call.get("state", ""),
                "call_peer": call.get("peer", ""),
                "call_codec": call.get("codec", ""),
                "channel": chan_by_ext.get(name, ""),
                "peer_channel": peer_by_ext.get(name, ""),
                "mwi": name in mwi_set,
            }
        )
    for ext, cfg in rooms_cfg.items():
        if ext not in seen:
            rooms.append(
                {
                    "ext": ext,
                    "label": cfg.get("name", ext),
                    "device_state": "Unavailable",
                    "registered": False,
                    "contact_status": "Unregistered",
                    "rtt": "",
                    "call_state": "",
                    "call_peer": "",
                    "channel": "",
                    "mwi": ext in mwi_set,
                }
            )
    rooms.sort(key=lambda r: r["ext"])

    # Trunk outbound registration (slow-changing → its own 20s cache) and resident
    # -STT health (own 8s cache) — neither touches the hot get_status_bundle path.
    trunk_reg = trunk_detail = ""
    if trunk.get("enabled"):
        reg = cached_registrations().get("trunk-reg")
        trunk_reg = (reg or {}).get("status") or "Unknown"
        reason = trunk_reason.explain(trunk_reg)
        trunk_detail = reason.detail if reason else ""
    return JSONResponse(
        {
            "ami_ok": ami_ok,
            "error": error,
            "rooms": rooms,
            "calls": summary["calls"],
            "wakeups": wakeups_list(rooms_by_ext),
            # The code the empty wake-up list tells a phone to dial; "" when the
            # dialplan answers none, and the page then names no code.
            "wakeup_code": wakeup_dial_code(opts),
            # ★ No host (v0.119.4). This carried trunk.provider_host to every
            # browser that opened the panel, readable in its developer tools
            # whatever the page drew. A provider's host is usually a regional
            # point of presence, so it can say roughly where the house is. Name
            # each field: the registration record's server URI holds the host
            # too (tests/test_app.py, test_the_status_api_carries_no_trunk_host).
            "trunk": {
                "enabled": bool(trunk.get("enabled")),
                "registration": trunk_reg,
                # The words the page shows in place of "Rejected", which AMI
                # also says of a provider that did not answer; "" when unknown.
                "detail": trunk_detail,
            },
            "stt": cached_stt_status(opts),
        }
    )


@app.post("/api/ring/{ext}")
def api_ring(ext: str) -> JSONResponse:
    """Place a one-cycle test ring to a room phone.

    The ext is validated against the configured rooms before anything is sent to
    Asterisk, so this can only ring a known endpoint (never originate an outside
    call). Reached only via Ingress (the Supervisor-only middleware applies).
    """
    opts = load_options()
    known = {str(r.get("ext")) for r in (opts.get("rooms") or [])}
    if ext not in known:
        return JSONResponse({"ok": False, "error": "unknown extension"}, status_code=404)
    try:
        ok = ring_extension(ext)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] web: test ring to {ext} failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    # ★ A LINE FOR THE ONE THAT WORKED TOO (2026-10-14 review). The test ring is
    # an Application originate: it never enters the dialplan, so it leaves no
    # callqos row, no ledger row and, answered or not, nothing in the journal but
    # Asterisk's own `Called <ext>`. Four test rings in one review window could
    # be attributed to this page only by elimination. `web:` says which surface,
    # on the failure line above as well, so one grep finds every outcome.
    print(f"[switchboard-webui] web: test ring to {ext} "
          f"{'queued' if ok else 'not accepted by Asterisk'}", flush=True)
    return JSONResponse({"ok": ok})


@app.post("/api/wakeup/{ext}/cancel")
def api_wakeup_cancel(ext: str) -> JSONResponse:
    """Cancel a room's pending wake-up. Ingress-only (middleware applies)."""
    if wakeup_store is None:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    try:
        ok = wakeup_store.cancel(ext)
    except Exception as exc:
        print(f"[switchboard-webui] wakeup cancel {ext} failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "error"}, status_code=500)
    # Only a well-formed extension reaches the ledger. This endpoint does not
    # check the room list, and the ledger is readable from outside the add-on.
    if valid_ext(ext):
        _record_wakeup_change(ext, removed=bool(ok))
    return JSONResponse({"ok": ok})


@app.post("/api/connect/{a}/{b}")
def api_connect(a: str, b: str) -> JSONResponse:
    """Patch a call between two CONFIGURED room phones (operator "connect").

    Both exts must be in the configured room set; ami.connect_extensions enforces
    that again (with the digit guard) so the originate can only match the room
    ``_X.`` pattern, never the trunk's outbound pattern. Ingress-only."""
    opts = load_options()
    known = configured_room_exts(opts)
    if a not in known or b not in known:
        return JSONResponse({"ok": False, "error": "unknown extension"}, status_code=404)
    if a == b:
        return JSONResponse({"ok": False, "error": "same extension"}, status_code=400)
    try:
        ok = connect_extensions(a, b, known)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] connect {a}->{b} failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    return JSONResponse({"ok": ok})


@app.post("/api/hangup")
async def api_hangup(request: Request) -> JSONResponse:
    """Hang up one active channel by its Asterisk channel name.

    The channel string is supplied by /api/status (Asterisk-derived), but we
    reject a CRLF-bearing value defensively before it reaches the AMI Hangup so
    it can't inject extra manager lines. Ingress-only."""
    body = await _json_body(request)
    channel = str(body.get("channel") or "")
    if not channel or channel_has_crlf(channel):
        return JSONResponse({"ok": False, "error": "bad channel"}, status_code=400)
    try:
        ok = hangup_channel(channel)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] hangup failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    return JSONResponse({"ok": ok})


@app.post("/api/transfer")
async def api_transfer(request: Request) -> JSONResponse:
    """Blind-transfer one active call to a room extension.

    Body: {"channel": <far-leg channel>, "target": <room ext>}. The channel is
    the OTHER party's leg (peer_channel from /api/status) so redirecting it sends
    that caller to the chosen room while the operator drops out. Both the channel
    (CRLF-rejected) and the target (must be a currently-configured room ext) are
    validated before they reach the AMI Redirect — transfer_channel re-checks the
    target against the same allow-list as defence in depth. Ingress-only."""
    body = await _json_body(request)
    channel = str(body.get("channel") or "")
    target = str(body.get("target") or "")
    if not channel or channel_has_crlf(channel):
        return JSONResponse({"ok": False, "error": "bad channel"}, status_code=400)
    allowed = configured_room_exts(load_options())
    if target not in allowed:
        return JSONResponse({"ok": False, "error": "bad target"}, status_code=400)
    # Refuse a transfer to a room that's offline — a redirect there would just drop
    # the caller. This keeps the accepted set aligned with the UI's registered-only
    # target list. Fail-open: if the status read itself errors we proceed, so a
    # transient AMI hiccup can't block a transfer to a room that's actually up.
    try:
        endpoints, contacts, _channels = cached_status_bundle()
        target_reg = {
            ep["name"]: is_registered(ep["state"], contacts.get(ep["name"], {}).get("status", ""))
            for ep in endpoints
        }
        if target_reg.get(target) is False:
            return JSONResponse({"ok": False, "error": "target offline"}, status_code=409)
    except (AMIError, OSError):
        pass
    try:
        ok = transfer_channel(channel, target, allowed)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] transfer failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    return JSONResponse({"ok": ok})


@app.post("/api/wakeup/{ext}/set")
async def api_wakeup_set(ext: str, request: Request) -> JSONResponse:
    """Schedule (or replace) a room's wake-up. Body: {"hhmm": ...} or {"time": ...}.

    The ext is validated against the configured room set; the time is parsed and
    re-validated via the shared timeparse/store so a hand-crafted "99:99" or a
    CRLF-bearing value is rejected. Ingress-only."""
    if wakeup_store is None:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    opts = load_options()
    if ext not in configured_room_exts(opts):
        return JSONResponse({"ok": False, "error": "unknown extension"}, status_code=404)
    body = await _json_body(request)
    raw = body.get("hhmm")
    if raw is None:
        raw = body.get("time")
    hhmm = parse_wakeup_hhmm(str(raw or ""))
    if not hhmm:
        return JSONResponse({"ok": False, "error": "bad time"}, status_code=400)
    try:
        entry = wakeup_store.set_wakeup(ext, hhmm)
    except Exception as exc:
        print(f"[switchboard-webui] wakeup set {ext} failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "error"}, status_code=500)
    _record_wakeup_change(ext, entry=entry)
    return JSONResponse({"ok": True, "hhmm": entry.get("hhmm", hhmm)})


@app.post("/api/page")
def api_page() -> JSONResponse:
    """Page every REGISTERED room phone at once (intercom). Ingress-only.

    Only registered rooms are paged (an unreachable handset would just ring out),
    and ami.page_all digit-guards each ext before it reaches an Originate."""
    opts = load_options()
    known = configured_room_exts(opts)
    targets = sorted(ext for ext in _registered_exts() if ext in known) or sorted(known)
    if not targets:
        return JSONResponse({"ok": False, "error": "no rooms"}, status_code=404)
    try:
        ok = page_all(targets)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] page failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    return JSONResponse({"ok": ok, "count": len(targets)})


@app.post("/api/mwi/{ext}/{state}")
def api_mwi(ext: str, state: str) -> JSONResponse:
    """Set or clear a room's message-waiting indicator (stutter dial tone).

    Validates the ext against BOTH the configured room set and the digit regex,
    and the state against on|off, before touching Asterisk. Updates the AMI MWI
    and the persistent UI flag with an "optimistic CLEAR, honest SET" rule:
    persist the flag when the AMI call succeeded OR when clearing, but when a SET
    is rejected by Asterisk leave the badge OFF and report the failure — so the ✉
    badge never claims a stutter tone is playing when the tone was never set.
    Ingress-only."""
    opts = load_options()
    if ext not in configured_room_exts(opts) or not valid_ext(ext):
        return JSONResponse({"ok": False, "error": "unknown extension"}, status_code=404)
    if state not in ("on", "off"):
        return JSONResponse({"ok": False, "error": "bad state"}, status_code=400)
    on = state == "on"
    try:
        ok = set_mwi(ext, on)
    except (AMIError, OSError) as exc:
        print(f"[switchboard-webui] web: {'set' if on else 'clear'} MWI for {ext} "
              f"failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    # Optimistic CLEAR, honest SET: persist the flag when AMI accepted it, or
    # always when clearing (on=False — a failed clear should still drop the
    # badge). When a SET is REFUSED (ok is False), do NOT set the badge: the
    # stutter tone never started, so claiming it did would be a lie the init
    # replay would then re-push to Asterisk on the next restart.
    stored = changed = False
    if ok or not on:
        if mwi_store is not None:
            try:
                # Read before the write: set_flag writes only on a change and
                # returns the new state, not whether it moved, so this is the
                # only way the line below can tell a clear from a no-op. The two
                # take the lock separately, so a dial-0 clear landing between
                # them can skew only this wording, never the flag.
                changed = mwi_store.is_set(ext) != on
                mwi_store.set_flag(ext, on)
                stored = True
            except Exception as exc:
                print(f"[switchboard-webui] web: mwi flag {ext} failed: {exc}", flush=True)
    elif not ok:  # a SET that Asterisk rejected — leave the badge off, report it
        print(f"[switchboard-webui] web: set MWI for {ext} refused by Asterisk; "
              "badge left off", flush=True)
        return JSONResponse({"ok": False, "error": "ami_rejected"}, status_code=502)
    # One line per action, in the switchboard-mwi CLI's wording — no-op form
    # included — so a review can tell a dashboard clear from the dial-0 one: the
    # store writes nothing when a flag is already in the state asked for, so the
    # file's mtime cannot. Asterisk is told either way (its MWI is in-memory and
    # may have drifted from the store).
    if not stored and not ok:
        head = f"could not {'set' if on else 'clear'} MWI for {ext}"
        tail = ": neither the store nor Asterisk was updated"
    elif stored and not changed:
        head = f"MWI for {ext} already {'set' if on else 'clear'}"
        tail = (" (store unchanged; Asterisk re-asserted)" if ok
                else " in store; Asterisk MWI update failed")
    else:
        head = f"{'set' if on else 'cleared'} MWI for {ext}"
        tail = (" (store + Asterisk)" if stored and ok
                else " in store; Asterisk MWI update failed" if stored
                else " in Asterisk; store not updated")
    print(f"[switchboard-webui] web: {head}{tail}", flush=True)
    return JSONResponse({"ok": True, "mwi": on})


@app.get("/api/lights")
def api_lights() -> JSONResponse:
    """All light entities grouped by HA area, plus a lights_ok reachability flag.

    {"areas": {area: [{entity_id,name,state}]}, "lights_ok": bool}. lights_ok is
    False (and areas empty) when HA is unreachable, so the UI can say
    "HA unavailable" rather than render a misleading empty list. Ingress-only."""
    if ha_client is None:
        return JSONResponse(build_lights_payload({}, False))
    try:
        ok = ha_client.available()
        by_area = ha_client.lights_by_area() if ok else {}
    except Exception as exc:
        print(f"[switchboard-webui] lights fetch failed: {exc}", flush=True)
        return JSONResponse(build_lights_payload({}, False))
    return JSONResponse(build_lights_payload(by_area, ok))


@app.post("/api/lights/{entity_id}/{state}")
def api_light_set(entity_id: str, state: str) -> JSONResponse:
    """Turn one light on/off. The entity must be a real ``light.*`` entity (guard)
    and the state must be on|off. Ingress-only."""
    if ha_client is None:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=503)
    if not is_light_entity(entity_id):
        return JSONResponse({"ok": False, "error": "not a light"}, status_code=400)
    if state not in ("on", "off"):
        return JSONResponse({"ok": False, "error": "bad state"}, status_code=400)
    try:
        ok = ha_client.set_light(entity_id, state == "on")
    except Exception as exc:
        print(f"[switchboard-webui] light {entity_id} {state} failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "error": "unreachable"}, status_code=502)
    if ok is None:      # sent, not answered in time: it may have switched (v0.130.5)
        return JSONResponse({"ok": False, "error": "not confirmed"})
    return JSONResponse({"ok": bool(ok)})


async def _json_body(request: Request) -> dict:
    """Best-effort JSON body as a dict ({} on empty / malformed)."""
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _registered_exts() -> list[str]:
    """The room exts Asterisk currently reports as registered (DeviceState online).
    Empty if AMI is unreachable — page falls back to all configured rooms."""
    try:
        eps = get_endpoints()
    except (AMIError, OSError):
        return []
    out = []
    for ep in eps:
        name = ep.get("name", "")
        if name and name != "trunk" and is_registered(ep.get("state", "")):
            out.append(name)
    return out


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML


# The dashboard's two typefaces, self-hosted. The page runs under Ingress, has to
# render with the WAN down, and must not tell a font CDN which household opened
# it, so the files ship in the image and are served from here, by the page's
# RELATIVE `fonts/<name>` (a page under /console/ would say `../fonts/<name>`).
# Same shape as _CONSOLE_ASSETS, for the same CodeQL reason: an exact-name table
# whose values are literal paths, so the request parameter never reaches a file
# operation. No exemption in _refusal_reason: these are ingress-only, like the
# page that asks for them.
FONTS_DIR = "/usr/share/switchboard/fonts"
_FONT_ASSETS = {
    "Federo-Regular.ttf": f"{FONTS_DIR}/Federo-Regular.ttf",
    "CutiveMono-Regular.ttf": f"{FONTS_DIR}/CutiveMono-Regular.ttf",
}


@app.get("/fonts/{name}")
def font_asset(name: str):
    """One of the two dashboard fonts, or a 404. A listed file that is missing
    (the test box, a slimmed image) is a 404 too, not FileResponse's 500 at send
    time: the page declares fallbacks, so the cost is the typeface, not the page."""
    path = _FONT_ASSETS.get(name)
    if path is None or not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="font/ttf")


# --------------------------------------------------------------------------- #
# The operator console, in the browser, through Ingress.
#
# WHY IT LIVES ON THIS PORT. The standalone server on :8100 had to invent its
# own login gate because it answered directly on the LAN. Here Home Assistant
# has already authenticated the caller before anything reaches us, and
# RestrictToIngress pins the socket peer to the Supervisor, so there is no
# second password to invent, forget, or leave disabled.
#
# THE COST, STATED PLAINLY: the terminal now runs inside the Home Assistant
# frontend's ORIGIN. A cross-site-scripting bug in the console page is no longer
# confined to a terminal on port 8100 — it is an XSS against the HA session.
# That is a real trade, not a footnote (see DOCS §Ingress operator console).
# --------------------------------------------------------------------------- #
CONSOLE_STATIC = "/usr/share/switchboard/console-web/static"

# An exact-match map, never a directory served and never os.path.join on a path
# parameter. index.html is deliberately ABSENT: the standalone server removed
# exactly that door in v0.44.0, and reinstating it here would serve the page at
# a second URL whose relative asset hrefs resolve one level wrong.
# name -> (ABSOLUTE PATH, content type). The path is a literal in this table,
# never built from the request. An allowlist that still interpolates the
# parameter — `FileResponse(f"{DIR}/{name}")` after a dict membership test — is
# safe by reasoning and flagged as py/path-injection by CodeQL, correctly: the
# dict lookup is not a sanitizer any analyser can see, and the safety then rests
# on the next person keeping the lookup and the interpolation in sync. Storing
# the resolved path removes the request parameter from the file operation
# entirely, so there is nothing left to keep in sync.
_CONSOLE_ASSETS = {
    "xterm.js": (f"{CONSOLE_STATIC}/xterm.js",
                 "application/javascript; charset=utf-8"),
    "xterm.css": (f"{CONSOLE_STATIC}/xterm.css",
                  "text/css; charset=utf-8"),
}


def _ingress_user(headers) -> str:
    """Who Home Assistant says this is, for the log line only.

    Supervisor injects X-Remote-User-Id / -Name and strips client-supplied
    copies, so these cannot be forged THROUGH ingress — but they are only
    populated when the ingress session carries user data, which this deployment
    has not yet been observed to do. Recorded for attribution; deliberately NOT
    an authorization gate, because failing closed on an unverified Supervisor
    header would trade a working console for no security benefit on an install
    whose peer pin already bounds the caller to the Supervisor.
    """
    return (headers.get("x-remote-user-name")
            or headers.get("x-remote-user-id") or "unknown")


@app.get("/console")
def console_redirect():
    """RELATIVE redirect. An absolute Location drops the Ingress prefix.

    The canonical URL is /console/ WITH the slash, because the vendored page
    references ./static/xterm.css. At /console those resolve one directory up,
    404, and the page renders as a permanent spinner with no error — strictly
    worse than a clean failure.
    """
    return Response(status_code=307, headers={"Location": "console/"})


@app.get("/console/")
def console_page():
    return FileResponse(f"{CONSOLE_STATIC}/index.html", media_type="text/html")


@app.get("/console/static/{name}")
def console_asset(name: str):
    entry = _CONSOLE_ASSETS.get(name)
    if entry is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    path, ctype = entry                  # both literals from the table above
    return FileResponse(path, media_type=ctype)


@app.websocket("/console/ws")
async def console_ws(websocket: WebSocket) -> None:
    """One browser terminal. All of the hard parts live in console_bridge."""
    who = _ingress_user({k.lower(): v for k, v in websocket.headers.items()})
    print(f"[switchboard-webui] console session opened by {who}", flush=True)
    try:
        await console_bridge.run_bridge(websocket)
    finally:
        print(f"[switchboard-webui] console session closed for {who}", flush=True)


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Switchboard</title>
<style>
  /* ★ Self-hosted faces, by RELATIVE url (font_asset serves them). The page runs
     under Ingress, must render with the WAN down, and must not tell a font CDN
     which household opened it. Either file may be absent (the test box): every
     stack ends in a generic family, and swap keeps text visible meanwhile. */
  @font-face { font-family: "Federo"; src: url("fonts/Federo-Regular.ttf") format("truetype");
               font-display: swap; }
  @font-face { font-family: "Cutive Mono"; src: url("fonts/CutiveMono-Regular.ttf") format("truetype");
               font-display: swap; }
  /* The cord board after hours: ONE theme, walnut and brass, whatever HA's own
     theme is. State is shown by LAMPS (unlit unknown, white ok, amber in use /
     ringing / attention, red fault), and every lamp has its state in words on
     its designation strip, so nothing is told by colour alone. Contrast: enamel,
     brass, lamp and muted text all clear 4.5:1 on every walnut; fault red does
     not, so it is only ever a lamp or a rule, never text. */
  :root {
    color-scheme: dark;
    --walnut-0: #120c08; --walnut-1: #1d140e; --walnut-2: #2a1d14;
    --brass: #c8a24a; --brass-dim: #7a6230;
    --enamel: #efe6cf; --ink: #241a12;
    --lamp: #ffb547; --lamp-idle: #5b4a36; --ok: #e9dfc4; --fault: #c0392b;
    --muted: #9b8a72;
    --rule: rgba(122, 98, 48, .55);
    --bezel: inset 0 -2px 3px rgba(0, 0, 0, .45), 0 0 0 2px var(--walnut-0), 0 0 0 3px var(--brass-dim);
    --display: "Federo", "Didot", serif;
    --mono: "Cutive Mono", "Courier Prime", ui-monospace, monospace;
  }
  /* Walnut grain from layered stripes, and under it a faint field of brass jack
     holes. No images. The side padding keeps a 16px gutter on a phone and
     centres a 1240px board on anything wider. */
  body { margin: 0; padding: 1.5rem max(1rem, calc((100% - 1240px) / 2)) 2.5rem;
         font-family: var(--mono); line-height: 1.4; color: var(--enamel);
         background-color: var(--walnut-0);
         background-image:
           radial-gradient(circle, rgba(200, 162, 74, .035) 0 2px, transparent 2.5px),
           repeating-linear-gradient(91deg, rgba(42, 29, 20, .55) 0 1px, transparent 1px 9px,
             rgba(29, 20, 14, .6) 9px 11px, transparent 11px 29px),
           repeating-linear-gradient(89.3deg, rgba(0, 0, 0, .2) 0 2px, transparent 2px 17px,
             rgba(42, 29, 20, .4) 17px 18px, transparent 18px 47px),
           linear-gradient(180deg, var(--walnut-1), var(--walnut-0) 24rem);
         background-size: 24px 24px, auto, auto, auto;
         background-repeat: repeat, repeat, repeat, no-repeat; }
  /* The board's images are sized against the root box: at least a viewport
     tall, or a short page tiles the grain again below its content (a seam). */
  html { min-height: 100%; }
  :focus-visible { outline: 2px solid var(--lamp); outline-offset: 2px; }

  /* The masthead: an engraved brass nameplate, two slotted screws. The one bold
     element on the page. */
  .masthead { text-align: center; margin-bottom: 1.25rem; }
  .nameplate { position: relative; display: inline-block; margin: 0;
         padding: .5rem 2.2rem .42rem calc(2.2rem + .18em);
         font-family: var(--display); font-weight: normal; font-size: clamp(1.3rem, 5vw, 1.8rem);
         letter-spacing: .18em; text-transform: uppercase; color: var(--walnut-0);
         background: var(--brass);
         background: linear-gradient(180deg, color-mix(in srgb, var(--brass), white 28%) 0%,
                     var(--brass) 48%, color-mix(in srgb, var(--brass), black 18%) 100%);
         border: 1px solid var(--brass-dim); border-radius: 3px;
         text-shadow: 0 1px 0 rgba(255, 244, 214, .45);
         box-shadow: inset 0 1px 0 rgba(255, 255, 255, .35), inset 0 -2px 4px rgba(36, 26, 18, .3),
                     0 1px 0 rgba(0, 0, 0, .6), 0 8px 22px rgba(0, 0, 0, .5); }
  .nameplate::before, .nameplate::after { content: ""; position: absolute; top: 50%;
         width: .5rem; height: .5rem; margin-top: -.25rem; border-radius: 50%;
         background: linear-gradient(45deg, transparent 42%, rgba(36, 26, 18, .75) 42% 58%, transparent 58%),
                     radial-gradient(circle at 35% 35%, var(--enamel), var(--brass-dim) 75%);
         box-shadow: 0 0 0 1px rgba(36, 26, 18, .35); }
  .nameplate::before { left: .75rem; }
  .nameplate::after { right: .75rem; }
  .sub { color: var(--muted); font-size: .85rem; margin-top: .8rem; }
  /* Status words in the summary line carry a small lamp of their own. */
  .st::before { content: ""; display: inline-block; width: .55em; height: .55em; margin-right: .35em;
         border-radius: 50%; background: var(--lamp-idle); vertical-align: .06em; }
  .st-ok { color: var(--ok); }
  .st-ok::before { background: var(--ok); box-shadow: 0 0 6px rgba(233, 223, 196, .5); }
  .st-unk { color: var(--muted); }
  .st-bad { color: var(--enamel); }
  .st-bad::before { background: var(--fault); box-shadow: 0 0 6px rgba(192, 57, 43, .7); }
  .st-warn { color: var(--lamp); }
  .st-warn::before { background: var(--lamp); box-shadow: 0 0 6px rgba(255, 181, 71, .6); }

  .banner { display: flex; align-items: center; gap: .65rem; margin-bottom: 1.25rem;
            padding: .65rem .85rem; font-size: .85rem; color: var(--enamel);
            border: 1px solid var(--fault); border-left-width: 4px; border-radius: 2px;
            background: rgba(192, 57, 43, .14); }
  .banner::before { content: ""; flex: 0 0 auto; width: .8rem; height: .8rem; border-radius: 50%;
            background: var(--fault); box-shadow: 0 0 10px 2px rgba(192, 57, 43, .5); }

  /* Keys. Typewritten labels on bakelite; amber means armed. */
  .ringbtn { margin-top: .6rem; width: 100%; font-family: var(--mono); font-size: .74rem;
             line-height: 1.2; letter-spacing: .06em; text-transform: uppercase;
             padding: .42rem .5rem; border-radius: 2px; border: 1px solid var(--brass-dim);
             background: var(--walnut-2); color: var(--enamel); cursor: pointer;
             box-shadow: inset 0 1px 0 rgba(239, 230, 207, .07), 0 1px 0 rgba(0, 0, 0, .45); }
  a.ringbtn { display: inline-block; text-align: center; text-decoration: none; }
  .ringbtn:hover:not(:disabled) { border-color: var(--brass); color: var(--brass); }
  .ringbtn:disabled { opacity: .45; cursor: default; }
  .ringbtn.armed, .ringbtn.armed:hover:not(:disabled) { background: var(--lamp);
             border-color: var(--lamp); color: var(--ink); }
  .toolbar { display: flex; gap: .5rem; align-items: center; flex-wrap: wrap;
             margin-bottom: 1.5rem; padding: .7rem 0; border-top: 1px solid var(--rule);
             border-bottom: 1px solid var(--rule); }
  .toolbar .ringbtn { width: auto; margin-top: 0; padding: .5rem .9rem; font-size: .8rem; }
  .hint { color: var(--lamp); font-size: .85rem; }

  /* Section nameplates: Federo in brass, with a rule run out to the edge. */
  section { margin-top: 2rem; }
  h2 { display: flex; align-items: center; gap: .8rem; margin: 0 0 .85rem;
       font-family: var(--display); font-weight: normal; font-size: .95rem;
       letter-spacing: .18em; text-transform: uppercase; color: var(--brass); }
  h2::after { content: ""; flex: 1 1 auto; border-top: 1px solid var(--brass-dim); }
  .muted { color: var(--muted); font-size: .85rem; }

  /* The jack field. Each line is a POSITION: a lamp cap over a brass jack ring,
     beside a cream designation strip typed with its number, name and state. */
  .grid { display: grid; gap: .9rem;
          grid-template-columns: repeat(auto-fill, minmax(215px, 1fr)); }
  .pos { display: flex; flex-direction: column; min-width: 0; padding: .75rem .7rem .8rem;
         border: 1px solid var(--rule); border-radius: 2px;
         background: linear-gradient(180deg, var(--walnut-2), var(--walnut-1));
         box-shadow: inset 0 1px 0 rgba(200, 162, 74, .08), 0 2px 6px rgba(0, 0, 0, .35); }
  .pos.trunk { grid-column: 1 / -1; }
  .pos-head { display: flex; align-items: center; gap: .65rem; }
  .jack { flex: 0 0 auto; display: flex; flex-direction: column; align-items: center; gap: .5rem;
          padding: 0 .1rem; }
  .lamp { display: block; width: 1.05rem; height: 1.05rem; border-radius: 50%;
          background-color: var(--lamp-idle);
          background-image: radial-gradient(circle at 34% 30%, rgba(255, 255, 255, .38), rgba(255, 255, 255, 0) 55%);
          box-shadow: var(--bezel); }
  .lamp.lit-ok { background-color: var(--ok);
          box-shadow: var(--bezel), 0 0 12px 2px rgba(233, 223, 196, .28); }
  .lamp.lit-busy, .lamp.lit-ring { background-color: var(--lamp);
          box-shadow: var(--bezel), 0 0 14px 3px rgba(255, 181, 71, .45); }
  .lamp.lit-fault { background-color: var(--fault);
          box-shadow: var(--bezel), 0 0 12px 2px rgba(192, 57, 43, .45); }
  .jackring { display: block; width: 1.25rem; height: 1.25rem; border-radius: 50%;
          background: radial-gradient(circle, var(--walnut-0) 0 32%, var(--brass-dim) 36% 44%,
                      var(--brass) 48% 62%, var(--brass-dim) 68% 100%);
          box-shadow: 0 1px 0 rgba(0, 0, 0, .6), inset 0 1px 1px rgba(255, 240, 200, .25); }
  .strip { flex: 1 1 auto; min-width: 0; padding: .35rem .55rem .32rem; border-radius: 1px;
           background: var(--enamel); color: var(--ink);
           box-shadow: inset 0 0 0 1px rgba(36, 26, 18, .18), 0 1px 0 rgba(0, 0, 0, .5); }
  .strip .ext { display: flex; align-items: center; gap: .45rem; font-size: .78rem; letter-spacing: .08em; }
  .strip .name { font-size: 1.05rem; letter-spacing: .05em; text-transform: uppercase;
                 white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .strip .state { margin-top: .22rem; padding-top: .18rem; border-top: 1px dashed rgba(36, 26, 18, .35);
                  font-size: .72rem; letter-spacing: .14em; text-transform: uppercase; }
  .trunk .strip .ext { letter-spacing: .18em; text-transform: uppercase; }
  .trunk .strip .name { font-size: .95rem; text-transform: none; }
  /* Wide enough, the trunk's strip types on one line; on a phone it stacks like
     the others. */
  @media (min-width: 560px) {
    .trunk .strip { display: grid; grid-template-columns: auto minmax(0, 1fr) auto;
                    align-items: baseline; column-gap: 1rem; }
    .trunk .strip .state { margin: 0; padding: 0; border: 0; }
  }
  .mwibadge { padding: .05rem .3rem; border-radius: 2px; background: var(--lamp); color: var(--ink);
              font-size: .62rem; line-height: 1.3; letter-spacing: .1em; text-transform: uppercase; }
  .conn { margin-top: .55rem; font-size: .78rem; color: var(--lamp); overflow-wrap: anywhere; }
  .conn .codec { color: var(--muted); }
  .conn.linkinfo { color: var(--muted); margin-top: .45rem; }  /* idle link health (RTT), not a call */
  /* Per-position action row: a tidy 2-up grid so every key is the same width and
     the row never wraps unevenly. Each key is fully labelled (no bare icons); an
     over-long label ellipsises rather than blowing out the column. */
  .actions { display: grid; grid-template-columns: 1fr 1fr; gap: .35rem; margin-top: .65rem; }
  .actions .ringbtn { margin-top: 0; width: auto; padding: .42rem .35rem;
             overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .wakerow { display: flex; flex-wrap: wrap; gap: .3rem; margin-top: .45rem; align-items: center; }
  .wakerow .wklab { flex: 0 0 auto; color: var(--muted); font-size: .68rem; letter-spacing: .1em;
             text-transform: uppercase; }
  /* ★ The time field must not be shrunk below the width of a time.
     It had `flex: 1 1 auto; min-width: 0` while the Set button beside it
     inherited `.ringbtn { width: 100% }` with no override — so the button
     claimed the whole row and flexbox was free to squeeze the input past its
     own content. The native control does not scroll or ellipsise; it simply
     clips, rendering "12:3" with the AM/PM indicator cut off entirely, which
     looks like a truncated VALUE rather than a too-small BOX.
     So: the input takes its natural size and never shrinks, and the button
     takes whatever is left. min-width fits "12:30 PM" plus the stepper Safari
     draws inside the field. */
  .wakerow input[type=time] { flex: 0 0 auto; min-width: 7rem; font-family: var(--mono);
             font-size: .8rem; padding: .3rem .4rem; border-radius: 2px;
             border: 1px solid var(--brass-dim); background: var(--walnut-0); color: var(--enamel); }
  .wakerow .ringbtn { flex: 1 1 auto; width: auto; margin-top: 0; min-width: 2.75rem; }
  /* ★ Cancel takes a line of its own. The label, a time field that must not
     shrink (above) and Set already fill a position at the grid's narrowest; a
     fourth control on that line ran past the edge and read "Ca". The row wraps
     as a fallback at any width, and Cancel always starts the next line at full
     width, so a position with a pending wake-up looks the same at every size
     instead of depending on which browser draws the wider field. */
  .wakerow .wkcancel { flex: 1 0 100%; }

  /* Lamps warm up ONCE, on the first paint of the field: each fades from an
     unlit cap to its state, staggered by position (the delay is set inline).
     A ringing line flickers. Reduced motion: final state, no animation. */
  @keyframes warm { from { background-color: var(--lamp-idle); box-shadow: var(--bezel); } }
  @keyframes flicker { 50% { opacity: .55; } }
  .lamp.warm { animation: warm 600ms ease-out both; }
  .lamp.lit-ring { animation: flicker 900ms steps(1, end) infinite; }
  .lamp.warm.lit-ring { animation: warm 600ms ease-out both, flicker 900ms steps(1, end) infinite; }
  @media (prefers-reduced-motion: reduce) {
    .lamp, .lamp.warm, .lamp.lit-ring, .lamp.warm.lit-ring { animation: none; }
  }

  /* Cords up: the active-call list. */
  .calllist { list-style: none; padding: 0; margin: 0; border-top: 1px solid var(--rule); }
  .calllist li { display: flex; flex-wrap: wrap; justify-content: space-between; gap: .3rem .8rem;
                 align-items: baseline; padding: .55rem .15rem; border-bottom: 1px solid var(--rule);
                 font-size: .95rem; }
  .calllist .detail { color: var(--enamel); }
  .calllist .detail::before { display: inline-block; margin-right: .6rem; padding: .05rem .35rem;
                 border: 1px solid var(--brass-dim); border-radius: 2px; color: var(--brass);
                 font-size: .64rem; letter-spacing: .12em; text-transform: uppercase; vertical-align: .12em; }
  .calllist .meta { color: var(--muted); font-size: .8rem; white-space: nowrap; }
  .kind-outside .detail::before { content: "Trunk"; }
  .kind-operator .detail::before { content: "Operator"; }
  .kind-internal .detail::before { content: "House"; }

  /* Wake-up list: one clean "Room — time · when [Cancel]" row per pending call. */
  .wakelist { list-style: none; padding: 0; margin: 0; display: grid; gap: .4rem; }
  .wakeitem { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem .7rem; padding: .55rem .7rem;
              border: 1px solid var(--rule); border-radius: 2px; background: var(--walnut-1); }
  .wakeitem .wkname { min-width: 0; letter-spacing: .05em; text-transform: uppercase; overflow-wrap: anywhere; }
  .wakeitem .wkwhen { margin-left: auto; color: var(--brass); font-variant-numeric: tabular-nums; }
  .wakeitem .wkday { margin-left: .3rem; color: var(--muted); font-size: .8em; letter-spacing: .08em;
              text-transform: uppercase; }
  .wakeitem .wkcancel { width: auto; margin: 0; padding: .25rem .6rem; flex: 0 0 auto; }

  /* Lights: a panel per area; each toggle carries a small lamp, lit when on. */
  .lightgrid { display: grid; gap: .9rem;
          grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); }
  .areacard { padding: .7rem .8rem; border: 1px solid var(--rule); border-radius: 2px;
          background: linear-gradient(180deg, var(--walnut-2), var(--walnut-1)); }
  .areacard h3 { margin: 0 0 .45rem; padding-bottom: .35rem; border-bottom: 1px solid var(--rule);
          font-family: var(--mono); font-weight: normal; font-size: .72rem; color: var(--brass);
          letter-spacing: .14em; text-transform: uppercase; }
  .lightrow { display: flex; justify-content: space-between; align-items: center;
          gap: .5rem; padding: .28rem 0; }
  .lightrow .lname { font-size: .88rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .toggle { display: inline-flex; align-items: center; gap: .4rem; flex: 0 0 auto;
          padding: .25rem .55rem; border-radius: 2px; border: 1px solid var(--brass-dim);
          background: var(--walnut-0); color: var(--muted); cursor: pointer;
          font-family: var(--mono); font-size: .7rem; letter-spacing: .08em; text-transform: uppercase; }
  .toggle::before { content: ""; width: .55rem; height: .55rem; border-radius: 50%;
          background: var(--lamp-idle); box-shadow: 0 0 0 1px var(--walnut-0), 0 0 0 2px var(--brass-dim); }
  .toggle.on { color: var(--ok); border-color: var(--brass); }
  .toggle.on::before { background: var(--ok);
          box-shadow: 0 0 0 1px var(--walnut-0), 0 0 0 2px var(--brass-dim), 0 0 8px 1px rgba(233, 223, 196, .4); }
  .toggle:hover:not(:disabled) { border-color: var(--brass); }
  .toggle:disabled { opacity: .5; cursor: default; }
</style>
</head>
<body>
  <header class="masthead">
    <h1 class="nameplate">Switchboard</h1>
    <div class="sub" id="sub">Loading…</div>
  </header>
  <div id="banner"></div>

  <div class="toolbar">
    <a class="ringbtn" href="console/">Console</a>
    <button class="ringbtn" id="pageall">Page all</button>
    <span class="hint" id="connecthint" aria-live="polite"></span>
  </div>

  <section>
    <h2>Lines</h2>
    <div class="grid" id="rooms"></div>
  </section>

  <section>
    <h2>Active calls</h2>
    <div id="calls"><div class="muted">—</div></div>
  </section>

  <section>
    <h2>Wake-up calls</h2>
    <div id="wakeups"><div class="muted">—</div></div>
  </section>

  <section>
    <h2>Lights</h2>
    <div id="lights"><div class="muted">—</div></div>
  </section>

<script>
// Escape any server-supplied value before it touches innerHTML. Room labels and
// AMI caller-ID (attacker-controlled on inbound trunk calls) are untrusted.
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtDur(d) { return String(d || '').replace(/^00:/, ''); }
function codecName(c) {
  const m = {ulaw:'µ-law', alaw:'A-law', g722:'G.722', g729:'G.729', g723:'G.723', g726:'G.726', opus:'Opus', ilbc:'iLBC', slin16:'L16'};
  // "g722/ulaw" (two legs, i.e. a transcode) renders as "G.722/µ-law".
  return String(c || '').split('/').map(x => m[x.toLowerCase()] || x).join('/');
}
function fmt12(hhmm) {
  const m = /^(\\d{1,2}):(\\d{2})$/.exec(hhmm || '');
  if (!m) return hhmm || '';
  let h = +m[1]; const ap = h < 12 ? 'AM' : 'PM';
  h = h % 12 || 12;
  return h + ':' + m[2] + ' ' + ap;
}
// "today" / "tomorrow" / a weekday for a wake-up's next-occurrence epoch, so the
// list says WHEN it will actually ring, not just a bare clock time.
function wakeDay(epoch) {
  if (!epoch) return '';
  const d = new Date(epoch * 1000), now = new Date();
  const day = new Date(now); day.setHours(0,0,0,0);
  const diff = Math.round((new Date(d).setHours(0,0,0,0) - day.getTime()) / 86400000);
  if (diff <= 0) return 'today';
  if (diff === 1) return 'tomorrow';
  return d.toLocaleDateString([], {weekday: 'short'});
}
// The HH:MM of a room's pending wake-up (for prefilling its <input type=time>),
// or '' when none is set.
function pendingHHMM(wakeups, ext) {
  const w = (wakeups || []).find(x => x.ext === ext);
  return (w && /^\\d{1,2}:\\d{2}$/.test(w.hhmm || '')) ? w.hhmm : '';
}

// Keep a "Ringing…" button disabled across the 4s auto-refreshes for ~one ring
// cycle, so clicking Test ring gives durable feedback.
const ringingUntil = {};
// A wake-up time the user has finished entering but not yet Set, per line.
// refresh() rebuilds every line each 4 s; the focus guard below only holds while
// the time box has focus, and Safari moves focus off it when Set is clicked (a
// button there takes no focus), so a completed time was wiped back to the
// server's value and Set answered "pick a time". A completed value IS readable,
// so it is kept here until Set or Cancel succeeds.
const wakeDrafts = {};

// Operator "connect" is a two-click gesture: click Connect on room A (arms it),
// then click Connect on room B to patch them together. connectArm holds A's ext
// while we wait for the second pick; clicking the armed room again cancels.
let connectArm = null;

// ext -> active Asterisk channel name (for the Hang up button), refreshed from
// /api/status each cycle.
const roomChannels = {};
// ext -> the FAR leg's channel (for the Transfer button): redirecting it sends
// the OTHER party to a chosen room. Refreshed alongside roomChannels.
const roomPeers = {};
// [{ext,label,registered}] snapshot of all rooms, used to offer transfer targets.
let roomDirectory = [];

// The lamps warm up once, on the first paint of the field — not on every 4 s
// rebuild, or the board would flash on each poll.
let lampsWarmed = false;

// One position's head: a lamp cap over a brass jack ring, beside the cream
// designation strip. ext/name/state are ALREADY-ESCAPED HTML. The lamp is
// decoration (aria-hidden): the state is in words on the strip. `i` staggers
// the first-paint warm-up, 60 ms a position, capped at 1 s.
function positionHead(lamp, i, ext, name, state) {
  const warm = lampsWarmed ? '' : ' warm';
  const delay = lampsWarmed ? '' : ' style="animation-delay:' + Math.min(i * 60, 1000) + 'ms"';
  return '<div class="pos-head"><div class="jack" aria-hidden="true">' +
         '<span class="lamp' + (lamp ? ' ' + lamp : '') + warm + '"' + delay + '></span>' +
         '<span class="jackring"></span></div>' +
         '<div class="strip"><div class="ext">' + ext + '</div>' +
         '<div class="name">' + name + '</div>' +
         '<div class="state">' + state + '</div></div></div>';
}

function updateConnectHint() {
  const el = document.getElementById('connecthint');
  if (!el) return;
  el.textContent = connectArm ? ('Connecting ext ' + connectArm + ' — pick another room…') : '';
}

async function refresh() {
  try {
    const res = await fetch('./api/status', {cache: 'no-store'});
    const data = await res.json();

    const banner = document.getElementById('banner');
    banner.innerHTML = data.ami_ok ? '' :
      '<div class="banner">Cannot reach Asterisk Manager: ' +
      esc(data.error || 'unknown') + '. The PBX may still be starting.</div>';

    const reg = data.rooms.filter(r => r.registered).length;
    let subHtml = reg + ' of ' + data.rooms.length + ' phones registered';
    if (data.trunk.enabled) {
      subHtml += ' · trunk: on';
      const tr = data.trunk.registration || '';
      if (tr) {  // white lamp Registered, unlit Unknown, red anything else (Rejected/Unregistered)
        const st = (tr === 'Registered') ? 'st-ok' : (tr === 'Unknown' ? 'st-unk' : 'st-bad');
        subHtml += ' <span class="st ' + st + '">(' + esc(data.trunk.detail || tr) + ')</span>';
      }
    } else {
      subHtml += ' · no trunk';
    }
    // Resident STT: quiet when up/disabled, amber when it fell back to slow per-call CLI.
    if (data.stt === 'up') subHtml += ' · STT resident';
    else if (data.stt === 'down') subHtml += ' · <span class="st st-warn">STT: CLI fallback</span>';
    document.getElementById('sub').innerHTML = subHtml;

    const now = Date.now();
    // Refresh the ext->channel maps (Hang up uses the room's own leg; Transfer
    // uses the far leg) and the room directory used to pick a transfer target.
    for (const k in roomChannels) delete roomChannels[k];
    for (const k in roomPeers) delete roomPeers[k];
    data.rooms.forEach(r => {
      if (r.channel) roomChannels[r.ext] = r.channel;
      if (r.peer_channel) roomPeers[r.ext] = r.peer_channel;
    });
    roomDirectory = data.rooms.map(r => ({ext: r.ext, label: r.label, registered: r.registered}));
    const grid = document.getElementById('rooms');

    // ★ Do NOT rebuild the grid while someone is typing in it.
    //
    // refresh() runs every 4 s and replaces every room card wholesale. Each card
    // carries a wake-up <input type="time">, so setting a wake-up meant racing
    // the poll: type the hour, and four seconds later the node you were typing
    // into no longer existed and the box had snapped back to the server's value.
    //
    // Saving and restoring the value does NOT work here. A partially-entered
    // <input type="time"> reports value === "" until every segment is filled, so
    // mid-entry there is literally nothing to preserve. The only fix is to leave
    // the node alone.
    //
    // Only the GRID assignment is skipped — not the rest of refresh(). The
    // header, the banner, the active-call list and the wake-up list are rendered
    // outside this block and keep updating on schedule, so the page does not go
    // stale while one field is focused.
    const active = document.activeElement;
    const typingInGrid = !!(active && grid.contains(active) &&
                            /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName));

    // The trunk is its own, wider position at the head of the field. Its lamp is
    // its registration: white Registered, unlit Unknown or no trunk, red else.
    const tk = data.trunk || {};
    const tkReg = tk.registration || 'Unknown';
    const tkLamp = !tk.enabled ? '' :
                   (tkReg === 'Registered' ? 'lit-ok' : (tkReg === 'Unknown' ? '' : 'lit-fault'));
    const trunkHtml = '<div class="pos trunk" role="group" aria-label="Trunk">' +
      positionHead(tkLamp, 0, 'Trunk', tk.enabled ? 'on' : '—',
                   tk.enabled ? esc(tk.detail || tkReg) : 'No trunk') + '</div>';

    const gridHtml = trunkHtml + data.rooms.map((r, i) => {
      // "Not in use" means registered-and-idle (white lamp) — only an active call
      // state ("In use", "Ringing", "Busy", "On Hold") lights amber; ringing flickers.
      const ds = (r.device_state||'').toLowerCase();
      const active = (ds.includes('use') && ds !== 'not in use') ||
                     ds.includes('ring') || ds === 'busy' || ds === 'on hold';
      let cls, txt;
      if (active) { cls = ds.includes('ring') ? 'lit-ring' : 'lit-busy'; txt = r.call_state || r.device_state; }
      else if (r.registered) { cls = 'lit-ok'; txt = 'Registered'; }
      else { cls = 'lit-fault'; txt = 'Offline'; }
      // Who this phone is talking to / ringing, when known — plus the live codec.
      const conn = r.call_peer
        ? '<div class="conn">↔ ' + esc(r.call_peer) +
            (r.call_codec ? ' <span class="codec">· ' + esc(codecName(r.call_codec)) + '</span>' : '') +
          '</div>'
        : '';
      // Idle link health: SIP contact status + round-trip time (AMI RoundtripUsec,
      // in microseconds), shown when the phone is registered and NOT on a call.
      const _us = parseFloat(r.rtt);
      const rttTxt = (isFinite(_us) && _us >= 0) ? (Math.round(_us / 100) / 10) + ' ms' : '';
      const linkInfo = (r.registered && !active && (rttTxt || r.contact_status))
        ? '<div class="conn linkinfo">' + esc(r.contact_status || '') +
            (rttTxt ? ' · ' + rttTxt : '') + '</div>'
        : '';
      const ex = esc(r.ext);
      const ringing = (ringingUntil[r.ext] || 0) > now;
      const ringDis = (!r.registered || ringing) ? ' disabled' : '';
      const ringLbl = ringing ? 'Ringing…' : 'Test ring';
      const ringBtn = '<button class="ringbtn" data-ring="' + ex + '"' + ringDis + '>' + ringLbl + '</button>';

      // Connect: arm this room, then pick another to patch them. The armed key
      // lights amber; offline rooms can't start/receive a patch.
      const armed = connectArm === r.ext;
      const connDis = (!r.registered) ? ' disabled' : '';
      const connLbl = armed ? 'Cancel' : 'Connect';
      const connBtn = '<button class="ringbtn' + (armed ? ' armed' : '') +
                      '" data-connect="' + ex + '"' + connDis + '>' + connLbl + '</button>';

      // Hang up: only meaningful when this room has an active call leg.
      const hangBtn = active
        ? '<button class="ringbtn" data-hangup="' + ex + '" title="Hang up">Hang up</button>' : '';

      // Transfer: only when there's a far party to hand off (peer_channel set).
      // Sends the OTHER party to a room you pick, dropping this leg out.
      const xferBtn = (active && r.peer_channel)
        ? '<button class="ringbtn" data-transfer="' + ex + '" title="Transfer call">Transfer</button>' : '';

      // Message-waiting (stutter dial tone): toggle on/off, badge when set. Labelled
      // so it doesn't read as a stray icon — "Message" sets it, "Clear" removes it.
      const mwiState = r.mwi ? 'off' : 'on';
      const mwiTitle = r.mwi ? 'Clear message-waiting' : 'Set message-waiting (stutter tone)';
      const mwiBtn = '<button class="ringbtn" data-mwi="' + ex +
                     '" data-state="' + mwiState + '" title="' + mwiTitle + '">' +
                     (r.mwi ? 'Clear' : 'Message') + '</button>';
      const mwiBadge = r.mwi ? '<span class="mwibadge" title="message waiting">Msg</span>' : '';

      // Per-room wake-up setter: a small time input + Set. fill the input with
      // any pending time so it round-trips.
      const wkPending = pendingHHMM(data.wakeups, r.ext);
      const wkVal = esc(wakeDrafts[r.ext] || wkPending);
      // A typed "Wake" label so the time box reads as "set a wake-up", not a stray field.
      const wakeRow = '<div class="wakerow">' +
        '<span class="wklab" title="Set a wake-up for this room">Wake</span>' +
        '<input type="time" data-waketime="' + ex + '" value="' + wkVal + '" title="Wake-up time">' +
        '<button class="ringbtn" data-wakeset="' + ex + '" title="Set wake-up">Set</button>' +
        // ★ 2026-09-21: cancel where you set it. The only Cancel used to live in
        // the "Wake-up calls" list further down the page, so from the card — the
        // place the wake-up was made — there was no visible way to undo it.
        (wkPending ? '<button class="ringbtn wkcancel" data-wakecancel="' + ex +
                     '" title="Cancel this wake-up">Cancel</button>' : '') + '</div>';

      return '<div class="pos" role="group" aria-label="ext ' + ex + ' ' + esc(r.label) + '">' +
             positionHead(cls, i + 1, ex + mwiBadge, esc(r.label), esc(txt)) +
             conn + linkInfo +
             '<div class="actions">' + ringBtn + connBtn + hangBtn + xferBtn + mwiBtn + '</div>' +
             wakeRow + '</div>';
    }).join('');
    if (!typingInGrid) grid.innerHTML = gridHtml;
    if (!typingInGrid) lampsWarmed = true;
    updateConnectHint();

    const callsEl = document.getElementById('calls');
    if (!data.calls || !data.calls.length) {
      callsEl.innerHTML = '<div class="muted">No active calls</div>';
    } else {
      callsEl.innerHTML = '<ul class="calllist">' + data.calls.map(c =>
        '<li class="kind-' + esc(c.kind || 'internal') + '">' +
        '<span class="detail">' + esc(c.detail) + '</span>' +
        '<span class="meta">' + esc(c.state || '') +
        (c.duration ? ' · ' + esc(fmtDur(c.duration)) : '') +
        (c.codec ? ' · ' + esc(codecName(c.codec)) : '') + '</span></li>'
      ).join('') + '</ul>';
    }

    const wakeEl = document.getElementById('wakeups');
    const wk = data.wakeups || [];
    if (!wk.length) {
      // The dial code is the one the dialplan answers (wakeup_code from the
      // options); with none (wake-up calls off, or the code refused at boot)
      // the line names no number.
      const wkCode = String(data.wakeup_code || '');
      wakeEl.innerHTML = '<div class="muted">No wake-ups set. Use the Wake time box on a line above' +
        (wkCode ? ', or dial ' + esc(wkCode) + ' from a phone and say a time.' : '.') + '</div>';
    } else {
      wakeEl.innerHTML = '<ul class="wakelist">' + wk.map(w => {
        const day = wakeDay(w.target_epoch);
        return '<li class="wakeitem">' +
          '<span class="wkname">' + esc(w.label) + '</span>' +
          '<span class="wkwhen">' + esc(fmt12(w.hhmm)) +
          (day ? ' <span class="wkday">' + esc(day) + '</span>' : '') + '</span>' +
          '<button class="ringbtn wkcancel" data-cancel="' + esc(w.ext) + '">Cancel</button>' +
        '</li>';
      }).join('') + '</ul>';
    }
  } catch (e) {
    document.getElementById('sub').textContent = 'Status unavailable';
  }
}

async function post(url) {
  const res = await fetch(url, {method: 'POST'});
  let j = {}; try { j = await res.json(); } catch (e) {}
  if (!res.ok || !j.ok) throw new Error((j && j.error) || ('HTTP ' + res.status));
  return j;
}
async function postJSON(url, body) {
  const res = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify(body)});
  let j = {}; try { j = await res.json(); } catch (e) {}
  if (!res.ok || !j.ok) throw new Error((j && j.error) || ('HTTP ' + res.status));
  return j;
}
function flash(btn, msg) {
  // Only the latest flash on a button restores it: an earlier one's timer used
  // to find its own text again (the same 'Sent' twice) and put back what the
  // button said before the FIRST flash (v0.130.5). A flash on top of another
  // restores what the button said before the first.
  const f = btn._flash;
  const prev = (f && btn.textContent === f.msg) ? f.prev : btn.textContent;
  const mine = {msg, prev};
  btn._flash = mine;
  btn.textContent = msg;
  setTimeout(() => {
    if (btn._flash !== mine) return;
    btn._flash = null;
    if (btn.textContent === msg) btn.textContent = prev;
  }, 1600);
}

// ★ Own the button's busy state; never rely on the grid being rebuilt to undo it.
//
// Every action here used to do `btn.disabled = true`, restore it only in the
// catch, and let the 4-second refresh replace the whole card on success. That
// worked by accident. Once the grid stopped being rebuilt while a field inside
// it holds focus — so typing a wake-up time is not destroyed mid-entry — the
// success path had nothing left to re-enable the button. And because this
// delegated handler opens with `if (!btn || btn.disabled) return;`, a stranded
// button silently swallows every later click, which is exactly what "clicking
// Set doesn't set anything" looks like from the outside.
//
// It bites where you would least expect: macOS Safari and Firefox do not move
// focus to a <button> when it is clicked, so after typing a time the focus is
// STILL in the time input when refresh() runs.
function busy(btn, label) {
  const prev = btn.textContent;
  btn.disabled = true;
  if (label) btn.textContent = label;
  return function done(msg) {
    btn.disabled = false;
    btn.textContent = prev;
    if (msg) flash(btn, msg);
  };
}

// All per-room actions are delegated off the grid, which is rebuilt on most
// refreshes but deliberately NOT while a field inside it holds focus — so no
// handler here may depend on that rebuild to undo its own button state.
// Keep a completed wake-up time across rebuilds (see wakeDrafts).
['input', 'change'].forEach((type) => document.getElementById('rooms').addEventListener(type, (e) => {
  const t = e.target;
  if (!t || !t.matches || !t.matches('input[data-waketime]')) return;
  const x = t.getAttribute('data-waketime');
  if (t.value) wakeDrafts[x] = t.value; else delete wakeDrafts[x];
}));

document.getElementById('rooms').addEventListener('click', async (e) => {
  const btn = e.target.closest('button');
  if (!btn || btn.disabled) return;

  // Test ring.
  let ext = btn.getAttribute('data-ring');
  if (ext) {
    const done = busy(btn, 'Ringing…');
    ringingUntil[ext] = Date.now() + 9000;
    try { await post('./api/ring/' + encodeURIComponent(ext)); done(); }
    catch (err) { ringingUntil[ext] = 0; done('Failed'); }
    return;
  }

  // Connect (two-click patch): first click arms, second click on a different
  // room patches them; clicking the armed room again cancels.
  ext = btn.getAttribute('data-connect');
  if (ext) {
    if (connectArm === null) { connectArm = ext; updateConnectHint(); refresh(); return; }
    if (connectArm === ext) { connectArm = null; updateConnectHint(); refresh(); return; }
    const a = connectArm, b = ext; connectArm = null; updateConnectHint();
    const done = busy(btn, 'Connecting…');
    try { await post('./api/connect/' + encodeURIComponent(a) + '/' + encodeURIComponent(b)); done(); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }

  // Hang up an active call leg on this room.
  ext = btn.getAttribute('data-hangup');
  if (ext) {
    const ch = (roomChannels[ext] || '');
    if (!ch) { flash(btn, '—'); return; }
    const done = busy(btn);
    try { await postJSON('./api/hangup', {channel: ch}); done(); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }

  // Transfer the far party of this room's call to another room. We redirect the
  // PEER leg (roomPeers), so the chosen room rings while this leg drops out.
  ext = btn.getAttribute('data-transfer');
  if (ext) {
    const ch = (roomPeers[ext] || '');
    if (!ch) { flash(btn, '—'); return; }
    const opts = roomDirectory
      .filter(d => d.ext !== ext && d.registered)
      .map(d => d.ext + ' — ' + d.label);
    // Accept "12" or a pasted "12 — Office" line: take the LEADING digit run only,
    // so a free-typed label like "Room 11" yields "" (a no-op) rather than a stray
    // digit that could misdial to a valid-but-wrong room.
    const raw = (prompt('Transfer call to which room?\\n' + opts.join('\\n'), '') || '');
    const target = (raw.match(/^\\s*([0-9]+)/) || ['', ''])[1];
    if (!target) return;
    const done = busy(btn);
    // postJSON throws on a non-ok response (bad target / Redirect failed).
    try { await postJSON('./api/transfer', {channel: ch, target: target}); done(); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }

  // Message-waiting toggle (data-state is the target on/off).
  ext = btn.getAttribute('data-mwi');
  if (ext) {
    const state = btn.getAttribute('data-state');
    const done = busy(btn);
    try { await post('./api/mwi/' + encodeURIComponent(ext) + '/' + state); done(); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }

  // Cancel this card's pending wake-up. Confirmed out loud like Set, so a
  // refused or failed cancel cannot look like one that worked.
  ext = btn.getAttribute('data-wakecancel');
  if (ext) {
    const done = busy(btn);
    try { await postJSON('./api/wakeup/' + encodeURIComponent(ext) + '/cancel', {});
          delete wakeDrafts[ext]; done('Cancelled ✓'); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }

  // Set a wake-up from this card's time input.
  ext = btn.getAttribute('data-wakeset');
  if (ext) {
    const inp = document.querySelector('input[data-waketime="' + ext + '"]');
    const hhmm = inp ? inp.value : '';
    if (!hhmm) { flash(btn, 'pick a time'); return; }
    const done = busy(btn);
    // Confirm out loud. A silent success is why a dead button and a working one
    // were indistinguishable here.
    try { await postJSON('./api/wakeup/' + encodeURIComponent(ext) + '/set', {hhmm: hhmm});
          delete wakeDrafts[ext]; done('Set ✓'); refresh(); }
    catch (err) { done('Failed'); }
    return;
  }
});

// Page all: one click intercoms every registered room.
document.getElementById('pageall').addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true; const prev = btn.textContent; btn.textContent = 'Paging…';
  try { await post('./api/page'); btn.textContent = 'Paging ✓'; }
  catch (err) { flash(btn, 'Failed'); }
  finally { setTimeout(() => { btn.disabled = false; btn.textContent = prev; }, 2500); }
});

// Cancel a wake-up (delegated; the section is rebuilt each refresh).
document.getElementById('wakeups').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-cancel]');
  if (!btn || btn.disabled) return;
  const ext = btn.getAttribute('data-cancel');
  btn.disabled = true; btn.textContent = '…';
  // postJSON, not a bare fetch: fetch resolves on a 403/500 too, so a refused
  // cancel used to refresh silently as if it had worked.
  try {
    await postJSON('./api/wakeup/' + encodeURIComponent(ext) + '/cancel', {});
    refresh();
  } catch (err) { btn.disabled = false; flash(btn, 'Failed'); }
});

// ---- Lights (separate endpoint + cadence; a slow HA call must not stall the
// fast PBX status refresh). Optimistic toggle on click, reconciled on refresh.
// ★ A toggle can wait as long as the grid's refresh interval (a light switch
// waits up to 15 s for Home Assistant), so a refresh rebuilds the grid under it.
// lightBusy (entity id -> the state asked for) keeps such a button drawn busy
// and in its asked-for state, and the answer is shown on the button in the grid
// as it is then, not on the one that was clicked. lightNote keeps that answer
// ('Sent', 'Failed') on the button through any rebuild for as long as flash()
// shows it, and a toggle in flight keeps the grid drawn when a refresh finds
// Home Assistant unavailable.
const lightBusy = new Map();
const lightNote = new Map();
function lightButton(id) {
  return Array.from(document.getElementById('lights').querySelectorAll('[data-light]'))
    .find(b => b.getAttribute('data-light') === id) || null;
}
async function refreshLights() {
  const el = document.getElementById('lights');
  let data;
  try {
    const res = await fetch('./api/lights', {cache: 'no-store'});
    data = await res.json();
  } catch (e) {
    if (!lightBusy.size) el.innerHTML = '<div class="muted">Lights unavailable.</div>';
    return;
  }
  if (!data.lights_ok) {
    if (!lightBusy.size) el.innerHTML = '<div class="muted">Home Assistant unavailable.</div>';
    return;
  }
  const areas = data.areas || {};
  const names = Object.keys(areas).sort();
  if (!names.length) { el.innerHTML = '<div class="muted">No light entities found.</div>'; return; }
  el.innerHTML = '<div class="lightgrid">' + names.map(area =>
    '<div class="areacard"><h3>' + esc(area) + '</h3>' +
    (areas[area] || []).map(lt => {
      const busy = lightBusy.has(lt.entity_id);
      const on = busy ? lightBusy.get(lt.entity_id) : (lt.state || '').toLowerCase() === 'on';
      const target = on ? 'off' : 'on';
      const mark = lightNote.get(lt.entity_id);
      return '<div class="lightrow"><span class="lname" title="' + esc(lt.entity_id) + '">' +
             esc(lt.name) + '</span>' +
             '<button class="toggle' + (on ? ' on' : '') + '" data-light="' + esc(lt.entity_id) +
             '" data-target="' + target + '"' + (busy ? ' disabled' : '') + '>' +
             (mark ? esc(mark.text) : (on ? 'On' : 'Off')) + '</button></div>';
    }).join('') + '</div>'
  ).join('') + '</div>';
}

document.getElementById('lights').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-light]');
  if (!btn || btn.disabled) return;
  const id = btn.getAttribute('data-light');
  const target = btn.getAttribute('data-target');
  // Optimistic flip so the UI feels instant; reconcile from HA on next refresh.
  const wantOn = target === 'on';
  btn.disabled = true;
  btn.classList.toggle('on', wantOn);
  btn.textContent = wantOn ? 'On' : 'Off';
  btn.setAttribute('data-target', wantOn ? 'off' : 'on');
  lightBusy.set(id, wantOn);
  lightNote.delete(id);       // the last answer's note does not belong to this one
  let note = '';
  try { await post('./api/lights/' + encodeURIComponent(id) + '/' + target); }
  catch (err) { note = err.message === 'not confirmed' ? 'Sent' : 'Failed'; }
  finally {
    lightBusy.delete(id);
    const live = lightButton(id) || btn;
    live.disabled = false;
    if (note === 'Failed') {
      // Not carried out: undo the optimistic flip, so the button (and a retry
      // click on it) asks for the same thing again, not the opposite.
      live.classList.toggle('on', !wantOn);
      live.textContent = wantOn ? 'Off' : 'On';
      live.setAttribute('data-target', target);
    }
    if (note) {
      const mark = {text: note};
      lightNote.set(id, mark);
      setTimeout(() => { if (lightNote.get(id) === mark) lightNote.delete(id); }, 1600);
      flash(live, note);
    }
    // Reconcile once the note has been read (flash() shows it for 1.6 s).
    setTimeout(refreshLights, note ? 1700 : 600);
  }
});

refresh();
refreshLights();
setInterval(refresh, 4000);
setInterval(refreshLights, 15000);
</script>
</body>
</html>
"""
