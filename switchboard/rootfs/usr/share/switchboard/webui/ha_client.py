"""Home Assistant Core API client for the Switchboard home-automation feature.

Reaches HA via the Supervisor proxy using the add-on's SUPERVISOR_TOKEN (no
separate credential) — config.yaml grants `homeassistant_api: true`. A
host_network add-on can't resolve the `supervisor` DNS name, so we also try the
Supervisor's fixed IP 172.30.32.2 (the same fallback switchboard-config uses for
timezone auto-detect).

Framework-free (stdlib urllib) so the pure bits — URL building, the lights
template, response parsing, entity validation — are unit-testable; the socket
call is the only I/O. Everything degrades gracefully: if HA is unreachable,
get_lights() returns [] and set_light() returns False rather than raising, so a
voice/TUI/GUI caller can say "unavailable" instead of crashing. A service call
that was sent and not answered in time returns None from set_light() and
call_service(): Home Assistant may have carried it out.

Shared by webui/app.py (GUI), console/console.py (TUI lights view) and the
switchboard-automation.agi voice flow. For local testing against a real HA,
set HA_BASE_URL (e.g. http://192.168.1.152:8123/api) + HA_TOKEN.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def _log(msg: str) -> None:
    """Surface an HA failure to stderr (add-on log). These paths used to swallow
    every error silently, so a mis-configured entity or a rejected service call
    left NO trace anywhere — the caller just no-op'd."""
    sys.stderr.write(f"[ha_client] {msg}\n")

TIMEOUT = float(os.environ.get("HA_TIMEOUT", "5") or "5")
# ★ A SERVICE CALL IS ANSWERED ONLY ONCE IT HAS BEEN CARRIED OUT (v0.130.5).
# POST /services/<domain>/<service> returns when Home Assistant has finished
# the service: for a scene, when every light in it has answered. The 04:00
# wake-up scene on 2026-12-15 took 5.7 s, with one Z-Wave light coming on from
# off, and the 5 s limit reported a scene that ran as one that never fired.
# Only the services that wait on a device get it (DEVICE_DOMAINS); reads,
# notifications and pushed states keep TIMEOUT. The wake-up scheduler posts its
# cards between one pass of ringing due wake-ups and the next, so a longer limit
# there delays the next pass while Home Assistant is hung.
SERVICE_TIMEOUT = float(os.environ.get("HA_SERVICE_TIMEOUT", "15") or "15")
# climate and tts are here because call_service() allows them; no feature calls them yet.
DEVICE_DOMAINS = frozenset({"climate", "conversation", "light", "media_player", "scene", "tts"})


class _NoReply:
    """The text half of _request's reply, with status None, when Home Assistant
    took the request and did not answer it in time: the request may still have
    been carried out. Falsy, so a caller that only checks the text treats it as
    an empty reply, as before."""
    __slots__ = ()

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "NO_REPLY"


NO_REPLY = _NoReply()

# The broker forwards for other processes and leaves the logging to them, so
# it sets this False (see ha_broker.py).
LOG_NO_REPLY = True
# When HA is unreachable, short-circuit further calls for this long instead of
# re-paying the (per-candidate × TIMEOUT) penalty on every call — otherwise a
# flow that makes several reads while HA is down (e.g. the smart wake-up: scene +
# weather + calendar) stacks a ~30s silent tail. Recovers automatically after TTL.
NEG_TTL = float(os.environ.get("HA_NEG_TTL", "20") or "20")

# Only ever toggle a real light entity; never interpolate arbitrary text into a
# service call (defence-in-depth even though we also send it as a JSON body).
_ENTITY_RE = re.compile(r"^light\.[a-z0-9_]+$")

# A Jinja template (rendered by POST /template) that returns every light entity
# WITH its HA area in one round-trip — the REST /states payload carries no area,
# and the area/entity registries are websocket-only. `| tojson` escapes names
# with quotes/unicode safely.
_LIGHTS_TEMPLATE = (
    "[{% for s in states.light %}"
    '{"entity_id": {{ s.entity_id | tojson }}, '
    '"name": {{ s.name | tojson }}, '
    '"state": {{ s.state | tojson }}, '
    '"area": {{ (area_name(s.entity_id) or "") | tojson }}}'
    '{{ "," if not loop.last else "" }}'
    "{% endfor %}]"
)


def is_light_entity(entity_id: str) -> bool:
    return bool(_ENTITY_RE.match(entity_id or ""))


# The asterisk user's programs hold no Supervisor token (v0.110.0); they reach
# Home Assistant through the root broker on this socket (see ha_broker.py).
BROKER_SOCKET = os.environ.get("SWITCHBOARD_HA_BROKER", "/run/switchboard/ha.sock")
_BROKER = "broker"


def _candidates():
    """(base_url, token) pairs to try, most-specific first. An explicit
    HA_BASE_URL/HA_TOKEN (testing) wins; otherwise the Supervisor proxy, or the
    broker for a process without the token."""
    override = os.environ.get("HA_BASE_URL", "").strip().rstrip("/")
    if override:
        yield override, os.environ.get("HA_TOKEN", "").strip()
        return
    token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
    if token:
        yield "http://supervisor/core/api", token
        yield "http://172.30.32.2/core/api", token
    elif os.path.exists(BROKER_SOCKET):
        yield _BROKER, ""


def _waits_on_devices(method: str, path: str) -> bool:
    """A service call Home Assistant answers only once a device has (DEVICE_DOMAINS). Pure."""
    parts = _route(path).split("/")
    return method == "POST" and len(parts) > 3 and parts[1] == "services" and parts[2] in DEVICE_DOMAINS


def _acts(method: str, path: str) -> bool:
    """A request that changes something in Home Assistant: a service call or a pushed state. Pure."""
    return method == "POST" and _route(path).startswith(("/services/", "/states/"))


def timeout_for(method: str, path: str) -> float:
    """How long a request may wait for Home Assistant's answer: SERVICE_TIMEOUT
    for a service call that waits on a device, TIMEOUT for everything else. Pure."""
    return SERVICE_TIMEOUT if _waits_on_devices(method, path) else TIMEOUT


def _route(path) -> str:
    """The path without its query (a calendar read carries dates). Pure."""
    try:
        return urlsplit(str(path)).path
    except ValueError:
        return "?"


def _logged_route(path) -> str:
    """_route() for a log line: a notify service names a phone
    (notify.mobile_app_<device>), so its target is left out, as push() does."""
    route = _route(path)
    return "/services/notify/…" if route.startswith("/services/notify/") else route


def _broker_request(method: str, path: str, body):
    """One request through the broker. Returns (status, text) like the HTTP path;
    a refused request reads as (403, reason), so the callers' "HA said no"
    handling applies, and one the broker sent without an answer reads as
    (None, NO_REPLY). Raises OSError when the broker cannot be reached."""
    line = json.dumps({"method": method, "path": path, "body": body}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # The broker answers only when its forward has finished, and a cold
        # forward may try both Supervisor addresses: wait for that worst case.
        sock.settimeout(2 * timeout_for(method, path) + 3)
        sock.connect(BROKER_SOCKET)
        sock.sendall(line)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    reply = json.loads(buf or b"{}")
    if "refused" in reply:
        _log(f"broker refused {method} {path}: {reply['refused']}")
        return 403, str(reply["refused"])
    if reply.get("no_reply") is True:
        return None, NO_REPLY
    if reply.get("status") is None:
        raise OSError("broker could not reach Home Assistant")
    return int(reply["status"]), str(reply.get("text") or "")


_cached = None  # the first base that answered — skip dead hosts on later calls
_dead_until = 0.0  # if >now and nothing cached, every candidate was just failing


def _no_reply(cand, method: str, path: str, waited: float, via: str = "", ended=None):
    """The request went to `cand` and no answer came in time. Logs it and
    returns (None, NO_REPLY); the caller returns that and tries no other address.
    `ended` is how long it took when the connection closed before the limit
    (the line then gives that, not a wait that did not happen).

    A device that is slow to answer leaves Home Assistant answering everything
    else, so the address is kept. A read, a notification or a pushed state that
    gets no answer means Home Assistant itself is not answering: a process with
    no address yet backs off for NEG_TTL, as it does when nothing could be
    reached, so a flow of several reads waits once, not once per read."""
    global _cached, _dead_until
    if LOG_NO_REPLY:
        tail = "; it may still have carried it out" if _acts(method, path) else ""
        how = f" within {waited:g} s" if ended is None else f": the connection ended after {ended:.1f} s"
        _log(f"Home Assistant did not answer {method} {_logged_route(path)}{how}{via}{tail}")
    if _waits_on_devices(method, path):
        _cached = cand
        _dead_until = 0.0
    else:
        _dead_until = time.time() + NEG_TTL
    return None, NO_REPLY


def _request(method: str, path: str, body=None):
    """One HA Core API call. Returns (status:int, text:str); (None, None) when
    no candidate host could be reached; (None, NO_REPLY) when the request was
    sent and no answer came in time, so it may have been carried out. Caches the
    first base that connects, and negative-caches a total failure for NEG_TTL so
    back-to-back calls during an HA outage don't each re-pay the full
    connect-timeout penalty.

    ★ A REQUEST THAT WAS SENT IS NEVER SENT AGAIN (v0.130.5). Through v0.130.4 a
    read timeout fell into the same `except` as a refused connection: it was
    reported as Home Assistant unreachable, and with no address cached yet the
    same request went on to the second Supervisor address, so a slow scene or
    light could be switched twice. urllib raises URLError for a failure while
    connecting or sending, and the raw error (TimeoutError, RemoteDisconnected)
    for one while waiting for the answer; only the first moves on."""
    global _cached, _dead_until
    wait = timeout_for(method, path)
    if not _cached and time.time() < _dead_until:
        return None, None
    cands = [_cached] if _cached else list(_candidates())
    if not cands and not os.environ.get("HA_BASE_URL"):
        _log(f"no Home Assistant token and no broker at {BROKER_SOCKET or '(none)'}")
    for cand in cands:
        if not cand:
            continue
        base, token = cand
        t0 = time.monotonic()
        if base == _BROKER:
            try:
                status, text = _broker_request(method, path, body)
            except socket.timeout:
                # The broker took the request and is still waiting on it.
                return _no_reply(cand, method, path, 2 * wait + 3, " from the broker")
            except (OSError, ValueError) as exc:
                _log(f"Home Assistant unreachable through the broker at {BROKER_SOCKET}: {exc}")
                continue
            if text is NO_REPLY:
                # A forward that timed out took at least `wait`; one that came
                # back well before it ended with the connection closing.
                took = time.monotonic() - t0
                return _no_reply(cand, method, path, wait, " (through the broker)",
                                 ended=took if took < 0.9 * wait else None)
            _cached = cand
            _dead_until = 0.0
            return status, text
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=wait) as resp:
                _cached = cand
                _dead_until = 0.0
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:  # reached HA, it complained (auth/404/template error)
            _cached = cand
            _dead_until = 0.0
            try:
                return exc.code, exc.read().decode("utf-8", "replace")
            except Exception:
                return exc.code, ""
        except (urllib.error.URLError, http.client.InvalidURL):
            continue  # not sent: connection/DNS error — try the next candidate
        # Sent, and no answer: it may have been carried out. Never resent.
        except TimeoutError:
            return _no_reply(cand, method, path, wait)
        except (ConnectionError, http.client.HTTPException):
            return _no_reply(cand, method, path, wait, ended=time.monotonic() - t0)
        except Exception:
            continue
    _dead_until = time.time() + NEG_TTL  # all candidates unreachable — back off briefly
    return None, None


def available() -> bool:
    """True if the HA Core API answers at all (any of the candidate hosts)."""
    status, _ = _request("GET", "/")
    return status == 200


def parse_lights(text: str) -> list[dict]:
    """Pure: parse the /template JSON array into a sorted, light-only list.
    Tolerates a non-JSON / error body by returning []."""
    try:
        rows = json.loads(text)
    except (ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if isinstance(r, dict) and is_light_entity(str(r.get("entity_id", ""))):
            out.append({
                "entity_id": r.get("entity_id", ""),
                "name": (r.get("name") or r.get("entity_id", "")),
                "state": (r.get("state") or "unknown"),
                "area": (r.get("area") or ""),
            })
    out.sort(key=lambda r: (str(r["area"] or "~"), str(r["name"])))
    return out


def get_lights() -> list[dict]:
    """All light entities as [{entity_id, name, state, area}], or [] if HA is
    unreachable."""
    status, text = _request("POST", "/template", {"template": _LIGHTS_TEMPLATE})
    if status != 200 or not text:
        return []
    return parse_lights(text)


def lights_by_area() -> dict:
    """{area_name: [light, ...]} (area '' = no area), areas in sorted order."""
    out: dict[str, list] = {}
    for light in get_lights():
        out.setdefault(light["area"], []).append(light)
    return out


def get_light_state(entity_id: str):
    """Current state string of one light ('on'/'off'/...), or None if unknown/
    unreachable."""
    if not is_light_entity(entity_id):
        return None
    status, text = _request("GET", f"/states/{entity_id}")
    if status != 200 or not text:
        return None
    try:
        return (json.loads(text) or {}).get("state")
    except (ValueError, TypeError):
        return None


def set_light(entity_id: str, turn_on: bool) -> bool | None:
    """Call light.turn_on / light.turn_off for a single validated entity.
    Returns True only if HA accepted the service call, None when the call was
    sent and not answered in time (the light may have switched), else False."""
    if not is_light_entity(entity_id):
        return False
    service = "turn_on" if turn_on else "turn_off"
    status, text = _request("POST", f"/services/light/{service}", {"entity_id": entity_id})
    if status in (200, 201):
        return True
    return None if text is NO_REPLY else False


# --------------------------------------------------------------------------- #
# Generic reads + service calls (used by the dial-a-status menu, smart wake-up,
# and phone->speaker announce). Kept narrow: only well-formed entity ids, and
# services only on a small allow-list of domains — a voice flow can never reach
# an arbitrary domain (shell_command, notify, homeassistant, ...).
# --------------------------------------------------------------------------- #
_EID_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_ALLOWED_SERVICE_DOMAINS = frozenset({"light", "scene", "media_player", "tts", "climate"})


def is_entity_id(entity_id: str) -> bool:
    return bool(_EID_RE.match(entity_id or ""))


def get_state(entity_id: str):
    """Full state dict {state, attributes, ...} for any entity, or None when the
    id is malformed / the entity is missing / HA is unreachable."""
    if not is_entity_id(entity_id):
        return None
    status, text = _request("GET", f"/states/{entity_id}")
    if status != 200 or not text:
        return None
    try:
        d = json.loads(text)
        return d if isinstance(d, dict) else None
    except (ValueError, TypeError):
        return None


def get_states() -> list:
    """Every entity state [{entity_id, state, attributes}], or [] if unreachable."""
    status, text = _request("GET", "/states")
    if status != 200 or not text:
        return []
    try:
        d = json.loads(text)
        return d if isinstance(d, list) else []
    except (ValueError, TypeError):
        return []


def converse(text: str, agent_id: str = "conversation.home_assistant",
             language: str = "en") -> tuple[str | None, str | None]:
    """Ask Home Assistant's conversation agent and return (speech, response_type).

    Deliberately NOT routed through call_service(): that guards a domain
    allow-list and returns only a bool, and this needs the service RESPONSE --
    the sentence to speak back. Widening the allow-list to get at it would
    weaken a safety guard for an unrelated reason.

    Everything on this path is LOCAL. `conversation.home_assistant` is Home
    Assistant's built-in intent matcher, not a cloud agent, so an internet
    outage cannot break it -- which is the whole point of reaching it from a
    phone that has to work when the line is the only thing still up. Do not
    default this to a cloud agent for better phrasing; the trade is wrong here.

    (None, None) when HA is unreachable or the reply cannot be parsed, so the
    caller can apologise out loud rather than sit in silence; (None, NO_REPLY)
    when it was sent and not answered within SERVICE_TIMEOUT, so the command may
    still have been carried out (v0.130.5)."""
    if not (text or "").strip():
        return None, None
    # NOTE the path convention: _request() prepends a base that ALREADY ends in
    # "/api" (http://supervisor/core/api), so paths here start at "/services",
    # never "/api/services". Getting this wrong yields .../api/api/... -> 404,
    # which only shows up INSIDE the add-on container -- a host-side test hitting
    # http://<ha>:8123/api/... uses the other convention and passes regardless.
    status, body = _request(
        "POST", "/services/conversation/process?return_response=true",
        {"text": text.strip(), "agent_id": agent_id, "language": language})
    if status is None and body is NO_REPLY:
        return None, NO_REPLY       # _request has logged it
    if status is None or status >= 300 or not body:
        _log(f"converse failed (status={status})")
        return None, None
    try:
        resp = ((json.loads(body).get("service_response") or {}).get("response") or {})
        speech = ((resp.get("speech") or {}).get("plain") or {}).get("speech")
        return (speech or None), resp.get("response_type")
    except (ValueError, AttributeError) as exc:
        _log(f"converse: could not parse reply ({exc})")
        return None, None


def call_service(domain: str, service: str, data: dict | None = None) -> bool | None:
    """Call a HA service, restricted to the allow-listed domains. Returns True
    only if HA accepted it; None when the call was sent and not answered within
    its limit, so it may still have been carried out (falsy, so a caller
    that only tests the result treats it as not done); else False. `data` is
    passed through as the service payload.

    NOTE: HA returns 200 even when the target entity does not exist, so a True
    result means "HA accepted the call", NOT "something actually happened". For a
    user-supplied entity list (announce speakers, a wake-up scene) pre-check with
    entity_exists()/filter_existing() to tell a real action from a silent no-op."""
    if domain not in _ALLOWED_SERVICE_DOMAINS:
        _log(f"refused service on non-allow-listed domain {domain!r}")
        return False
    if not re.fullmatch(r"[a-z_]+", service or ""):
        _log(f"refused malformed service name {service!r}")
        return False
    status, text = _request("POST", f"/services/{domain}/{service}", data or {})
    if status in (200, 201):
        return True
    if text is NO_REPLY:
        return None         # _request has logged it
    _log(f"{domain}.{service} rejected (status={status}) target={(data or {}).get('entity_id')}")
    return False


def entity_exists(entity_id: str) -> bool:
    """True if the id resolves to a real HA entity right now (not merely well-formed).
    None on an HA outage is treated as 'not confirmed' -> False."""
    return get_state(entity_id) is not None


def set_state(entity_id: str, state, attributes: dict | None = None) -> bool | None:
    """Push an entity state into HA via the Core API (POST /states/<id>).

    This creates/updates a 'pushed' entity — it appears in the UI and is captured
    by the Recorder (so you can GRAPH it), but it is not backed by an integration,
    so it clears on an HA restart until the next push repopulates it. That is fine
    for call-quality telemetry, where the latest value plus history is all we want.

    Returns True on 200/201, None when it was sent and not answered in time (it
    may have landed), else False. HA rejects a non-finite / oversized state, so
    callers should pass a plain number or short string (state is capped at 255
    chars)."""
    if not is_entity_id(entity_id):
        _log(f"set_state refused malformed entity id {entity_id!r}")
        return False
    body = {"state": str(state)[:255]}
    if attributes:
        body["attributes"] = attributes
    status, text = _request("POST", f"/states/{entity_id}", body)
    if status in (200, 201):
        return True
    if text is NO_REPLY:
        return None         # _request has logged it
    _log(f"set_state {entity_id} failed (status={status})")
    return False


def resolve_entities(entity_ids):
    """(present, missing, ha_up) for a configured entity list, via ONE get_states().

    HA 200s a service call to a nonexistent entity, so a caller acting on a user-
    supplied list (announce speakers) must check existence to tell a real action
    from a silent no-op. But get_state() can't distinguish 'entity missing' from
    'HA unreachable' — both look absent — so a naive existence filter would drop
    every speaker during a transient Core restart. This probes reachability once:
      * HA reachable (states non-empty): existence is meaningful -> real present/missing.
      * HA unreachable (ha_up False): existence is UNKNOWN; present == the input,
        missing == [] — the caller should proceed best-effort (attempt the call and
        let it fail honestly) rather than suppress a valid action on a brief outage.
    Missing ids are logged when HA is reachable."""
    states = get_states()
    if not states:
        return list(entity_ids or []), [], False
    present_ids = {s.get("entity_id") for s in states if isinstance(s, dict)}
    present = [e for e in (entity_ids or []) if e in present_ids]
    missing = [e for e in (entity_ids or []) if e not in present_ids]
    if missing:
        _log(f"configured entities not found in HA (dropped): {missing}")
    return present, missing, True


def push(message: str, title: str = "Switchboard", target: str = "", critical: bool = False) -> bool | None:
    """Send a MOBILE PUSH via `notify.<target>` — a notification that makes a sound.

    Deliberately separate from `notify()` above. That one posts to
    `persistent_notification.create`, which is a badge in Home Assistant's bell
    menu: durable, and completely silent. For a missed alarm clock at 06:18 a
    badge on a web page nobody is looking at is not a notification at all, and an
    audit of six days of logs found the phone system had no audible alert path of
    any kind (`grep -rn mobile_app` over this repo returned nothing).

    Not routed through `call_service()`: that guards a domain allow-list which
    deliberately excludes `notify`, and widening it would let every caller reach
    every notify service. This function reaches exactly one domain and returns a
    bool the caller can act on.

    `critical` attaches the companion app's documented critical payload so the
    push sounds through Do Not Disturb / silent mode — the whole point when the
    thing that failed is an alarm. Reserved for genuine delivery failures.

    Returns False (never raises) when no target is configured, so a caller can
    fall back to the drawer card; None when the push was sent and not answered
    in time, so it may have reached the phone (falsy: the card still follows).
    """
    tgt = (target or "").strip().replace("notify.", "", 1)
    if not tgt or not message.strip():
        return False
    data: dict = {"message": message.strip(), "title": title}
    if critical:
        # iOS companion-app critical alert; Android ignores the extra keys.
        data["data"] = {"push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}}}
    status, text = _request("POST", f"/services/notify/{tgt}", data)
    ok = status is not None and status < 300
    if not ok and text is NO_REPLY:
        return None         # _request has logged it, without the target
    if not ok:
        # The target is an option value that names a phone (notify.mobile_app_<device>):
        # say which kind of call failed, never where it was going.
        _log(f"push to the configured notify target failed (status={status})")
    return ok


def notify(message: str, title: str = "Switchboard", notification_id: str = "") -> bool | None:
    """Create/replace a Home Assistant persistent notification (the bell menu), so
    an event that is otherwise log-only — a missed wake-up — is actually surfaced
    to the user. Deliberately its own path, NOT via call_service's voice-flow
    domain allow-list. Returns True only if HA accepted it; None when it was sent
    and not answered in time (falsy, so a caller keeps it and posts it again:
    the notification id makes the second post replace the first)."""
    data = {"message": str(message)[:500], "title": str(title)[:120]}
    if notification_id:
        data["notification_id"] = re.sub(r"[^a-z0-9_]", "_", str(notification_id).lower())[:64]
    status, text = _request("POST", "/services/persistent_notification/create", data)
    if status in (200, 201):
        return True
    if text is NO_REPLY:
        return None         # _request has logged it
    _log(f"persistent_notification.create failed (status={status})")
    return False


def ha_location():
    """(latitude, longitude, temp_unit) from /config, or (None, None, None) — used
    to fetch weather from NWS for the home's coordinates."""
    status, text = _request("GET", "/config")
    if status != 200 or not text:
        return None, None, None
    try:
        d = json.loads(text) or {}
        return d.get("latitude"), d.get("longitude"), (d.get("unit_system") or {}).get("temperature")
    except (ValueError, TypeError):
        return None, None, None


def get_calendar_events(entity_id: str, start_iso: str, end_iso: str) -> list | None:
    """Events in [start,end) for a calendar.* entity: [] when it has none, None
    when they could not be read, for whatever reason (v0.130.8: it was [] too,
    and a wake-up call logged a calendar it never read as "nothing due").
    Never raises. Used by the wake-up call to read the next event."""
    if not is_entity_id(entity_id):
        _log("a calendar was not read: its name is not an entity id")
        return None
    from urllib.parse import quote
    path = f"/calendars/{entity_id}?start={quote(start_iso)}&end={quote(end_iso)}"
    status, text = _request("GET", path)
    if status != 200:
        if status is not None:      # None: no answer to describe
            _log(f"calendar read failed (status={status})")
        return None
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        d = None
    if not isinstance(d, list):
        _log("calendar read failed: the reply is not a list of events")
        return None
    return d
