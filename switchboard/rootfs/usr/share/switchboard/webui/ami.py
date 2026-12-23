"""Minimal synchronous Asterisk Manager Interface (AMI) client for the
Switchboard Ingress UI.

Deliberately framework-free (no FastAPI import) so the parsing and
state-derivation logic can be unit-tested with plain ``python3`` against
captured AMI byte streams — the wire-format details (event names, field casing,
DeviceState semantics) are exactly where this dashboard has historically broken.

The pure helpers (``parse_ami_blocks``, ``*_from_blocks``, ``is_registered``,
``login_failed``) take/return plain data and do no I/O; ``_ami_command`` and the
``get_*`` wrappers add the single-shot socket conversation on top.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import socket
import sys

# Which recording each prompt plays, built-in or custom (v0.120.0).
sys.path.insert(0, "/usr/share/switchboard/prompts")
try:
    from prompt_ref import prompt  # noqa: E402  (one answer for every prompt played)
except Exception:  # noqa: BLE001  (the built-in prompts, if the resolver cannot load)
    def prompt(name: str) -> str:
        return "switchboard/" + name

AMI_HOST = "127.0.0.1"
AMI_PORT = 5038
# ★ TWO MANAGER ACCOUNTS (v0.109.0), and every action logs in with the one that
# holds its class. switchboard-config's AMI_ACCOUNTS is the other half:
#
#   call    originate,call  Originate, Getvar, Hangup, Redirect
#   status  system          the PJSIP lists, CoreShowChannels, PJSIPRegister,
#                           PJSIPNotify, Reload
#
# A single account used to hold both "originate" and "system", and with "system"
# Asterisk lets an Originate run System/Exec/AGI, which made its secret a shell.
# Neither account can do that now: the call account cannot reach System() or
# SHELL(), and the status account cannot originate.
CALL = "call"
STATUS = "status"
_ACTION_ACCOUNT = {
    "originate": CALL,
    "getvar": CALL,
    "hangup": CALL,
    "redirect": CALL,
    "pjsipshowendpoints": STATUS,
    "pjsipshowendpoint": STATUS,
    "pjsipshowcontacts": STATUS,
    "coreshowchannels": STATUS,
    "pjsipshowregistrationsoutbound": STATUS,
    "pjsipregister": STATUS,
    "pjsipnotify": STATUS,
    "reload": STATUS,
}
# Each account's credentials file, written every boot by switchboard-config. The
# call file is root-only; the status file is also readable by group asterisk,
# because switchboard-mwi runs from the dialplan's System() as the asterisk user.
# The *_ENV variables override the paths in tests.
_ENV_FILES = {
    CALL: ("AMI_CALL_ENV", "/run/switchboard/ami-call.env", "AMI_CALL"),
    STATUS: ("AMI_STATUS_ENV", "/run/switchboard/ami-status.env", "AMI_STATUS"),
}
_creds_cache: dict[str, tuple[str, str]] = {}


def _creds(account: str) -> tuple[str, str]:
    """(username, secret) for one Manager account, read from its file on first use.

    Read lazily rather than at import, so importing this module never needs the
    secret and a process only ever opens the file of an account it actually uses
    (the status-only MWI helper never touches the call file it cannot read). Only
    a complete pair is cached; a missing one is retried on the next call."""
    hit = _creds_cache.get(account)
    if hit:
        return hit
    env_var, default_path, prefix = _ENV_FILES[account]
    try:
        with open(os.environ.get(env_var, default_path)) as fh:
            env = dict(
                ln.strip().split("=", 1)
                for ln in fh
                if "=" in ln and not ln.strip().startswith("#")
            )
    except OSError:
        env = {}
    user, secret = env.get(f"{prefix}_USER", ""), env.get(f"{prefix}_SECRET", "")
    if not (user and secret):
        raise AMIError("AMI secret not configured")
    _creds_cache[account] = (user, secret)
    return user, secret


def _account_for(actions: list[list[str]]) -> str:
    """The one account that carries every action in a session. An action this
    table does not classify is a programming error, and so is a session that would
    need both accounts: one login is one account."""
    accounts = set()
    for act in actions:
        head = act[0] if act else ""
        key, _, name = head.partition(":")
        account = _ACTION_ACCOUNT.get(name.strip().lower()) if key.strip().lower() == "action" else None
        if account is None:
            raise ValueError(f"no AMI account is mapped for {head!r}")
        accounts.add(account)
    if len(accounts) != 1:
        raise ValueError("one AMI session cannot mix the call and status accounts")
    return accounts.pop()


def _login_lines(account: str) -> list[str]:
    user, secret = _creds(account)
    return ["Action: Login", f"Username: {user}", f"Secret: {secret}", "Events: off"]


def _denied(blocks: list[dict], action_ids: set[str]) -> bool:
    """True when Asterisk refused one of OUR actions for want of a class. That is
    a configuration fault (an action used with the wrong account), never "no
    data", so the callers raise it instead of returning an empty answer."""
    return any(
        b.get("actionid") in action_ids
        and (b.get("response") or "").lower() == "error"
        and "permission denied" in (b.get("message") or "").lower()
        for b in blocks
    )


# A PJSIP endpoint's DeviceState is Asterisk's own aggregate of contact
# reachability: with no bound/qualified contact it reads "Unavailable", and the
# moment a contact is reachable it becomes "Not in use" (then "In use",
# "Ringing", etc. on a call). That makes device state the most robust
# "is this phone registered" signal — far more reliable than re-deriving it from
# the per-contact ContactList parse.
OFFLINE_STATES = frozenset({"unavailable", "invalid", "unknown", ""})

# Real ContactList Status wire values (res_pjsip/pjsip_options.c status_map):
# Reachable / Unreachable / NonQualified / Unknown / Removed. A qualify-disabled
# AOR reports "NonQualified" for an otherwise-up contact.
_REGISTERED_CONTACT_STATUSES = frozenset({"reachable", "nonqualified", "created"})

# A room extension is 1-6 digits. Used to guard anything that interpolates an
# ext into an AMI Channel string, so no caller can smuggle in CRLF / a dial
# string even if it skipped its own validation.
_EXT_RE = re.compile(r"[0-9]{1,6}")

_TECH_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _valid_channel(name: str) -> bool:
    """A channel name as Asterisk prints it: a technology that starts with a
    letter, a slash, then 1-200 printable non-space ASCII characters
    ("PJSIP/19-0000001a", "Local/41@rooms-00000002;1").

    It must START with a letter. Asterisk drops leading blanks from a header value
    and then reads "Channel: /regex/" as a pattern that hangs up every channel it
    matches, so " /./" passed a startswith("/") check and still ended every call.
    Written without a regular expression: the value comes from the web UI, and
    plain character checks are linear by construction."""
    tech, slash, rest = (name or "").partition("/")
    return (bool(slash) and 1 <= len(rest) <= 200
            and tech[:1].isascii() and tech[:1].isalpha()
            and all(c in _TECH_CHARS for c in tech)
            and all("!" <= c <= "~" for c in rest))


class AMIError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Pure helpers (no I/O) — unit-tested.
# --------------------------------------------------------------------------- #
def parse_ami_blocks(data: bytes) -> list[dict]:
    """Split a raw AMI byte stream into a list of key/value blocks.

    Keys are lower-cased so callers never depend on Asterisk's inconsistent AMI
    field casing (``ObjectName`` vs ``Aor`` vs ``Uri`` vs ``RoundtripUsec``).
    Reading ``"URI"`` when the wire said ``"Uri"`` is what made every contact key
    on ``""`` and every room read "Unregistered" even while fully registered.
    Values are left intact.
    """
    blocks: list[dict] = []
    for raw in data.decode(errors="replace").split("\r\n\r\n"):
        raw = raw.strip()
        if not raw:
            continue
        block: dict[str, str] = {}
        for line in raw.split("\r\n"):
            if ": " in line:
                k, v = line.split(": ", 1)
                block[k.strip().lower()] = v.strip()
        if block:
            blocks.append(block)
    return blocks


def terminated_blocks(data: bytes) -> list[dict]:
    """Only the blocks whose blank-line terminator has ARRIVED — for stop tests.

    ★ THE REPLY THAT ARRIVES IN TWO WRITES (2026-09-22). Asterisk does not send
    one AMI reply in one write. Getvar's handler calls ``astman_start_ack()``,
    which writes ``Response: Success`` + ``ActionID:`` with NO terminator, then
    appends ``Variable:`` / ``Value:`` and the blank line in a second write; on
    loopback the two land in separate ``recv`` calls about 10 µs apart.
    :func:`parse_ami_blocks` parses the unterminated tail as a block like any
    other, so a read loop that stopped on "our response has arrived" stopped
    between those writes, logged off, and dropped the Value. DEVICE_STATE read
    "" on 28 of 29 announcements, and the pre-send busy/unreachable guard,
    failing open on "", judged nothing.

    A block counts here only once the ``\\r\\n\\r\\n`` that ends it is in the
    buffer. Use this to decide WHEN to stop reading; the final parse of a
    finished read still uses :func:`parse_ami_blocks`, so a read that ends on
    the socket timeout keeps everything it did receive. Pure — unit-tested.
    """
    end = data.rfind(b"\r\n\r\n")
    return parse_ami_blocks(data[:end + 4]) if end >= 0 else []


def actions_complete(data: bytes, action_ids: set[str]) -> bool:
    """True once every action in ``action_ids`` has FINISHED: it has emitted its
    own ``...Complete`` event, or its first reply was an error.

    Used to read several list actions over ONE connection: each action is tagged
    with an ActionID and Asterisk echoes it on that action's events (including the
    terminating ``EndpointListComplete`` / ``ContactListComplete`` /
    ``CoreShowChannelsComplete``). We key the terminator on the ActionID rather
    than the event name so attacker-influenced field values (a ``UserAgent`` or
    ``CallerIDName`` containing "complete") can never end the read early, and an
    unsolicited event for some *other* ActionID can't either.

    ★ AN EMPTY LIST IS AN ERROR, NOT A LIST (2026-09-22). Asterisk 20.11.1 does
    not answer an empty PJSIPShowContacts with a listack and a zero-item
    ContactListComplete; it answers ``Response: Error`` / ``Message: No Contacts
    found`` and writes nothing more for that ActionID (pjsip_options.c
    ami_show_contacts, ``return 0`` straight after astman_send_error).
    PJSIPShowEndpoints does the same with no endpoints (pjsip_configuration.c
    ami_show_endpoints), and so does every dispatcher refusal — permission
    denied, unknown action, shutting down (manager.c process_message). Waiting
    for a Complete that is never coming held every status poll for its full
    timeout whenever no phone was registered — and a registered phone is the
    only kind of contact that counts: the trunk's static contact is never in the
    contact store. So an error that is the action's FIRST response finishes it.

    Only the FIRST ``Response:`` per ActionID decides. Asterisk can also write an
    error MID-list, after the ``Response: Success`` listack (an out-of-memory
    ``Unable create event for ContactList`` from ast_sip_create_ami_event), and
    the ``...Complete`` still follows it, so that one must not end the read.
    Untagged blocks (the login reply) and foreign ActionIDs never count.
    """
    first: dict[str, str] = {}
    done: set[str] = set()
    for b in terminated_blocks(data):
        aid = b.get("actionid", "")
        if aid not in action_ids:
            continue
        if "event" in b:
            if b["event"].lower().endswith("complete"):
                done.add(aid)
        elif "response" in b and aid not in first:
            first[aid] = b["response"].lower()
            if first[aid] == "error":
                done.add(aid)
    return action_ids <= done


def actions_responded(data: bytes, action_ids: set[str]) -> bool:
    """True once every action in ``action_ids`` has produced its response block.

    The sibling of :func:`actions_complete` for SINGLE-response actions (Getvar):
    those return one ``Response:`` block tagged with the ActionID and emit NO
    ``...Complete`` event, so we terminate the multiplexed read on responses
    instead. Used to batch all the per-channel codec Getvars over one login.
    Terminated blocks only: a Getvar's ``Response:`` header arrives a write
    ahead of its ``Value:`` (see :func:`terminated_blocks`).
    """
    seen = {b.get("actionid", "") for b in terminated_blocks(data) if "response" in b}
    return action_ids <= seen


def login_failed(blocks: list[dict]) -> bool:
    """True if the parsed blocks contain an AMI authentication failure.

    A wrong/rotated secret would otherwise look identical to "all phones
    offline" (zero events, no error) — callers raise on this so the UI can show
    a real banner instead of a fleet of false "Offline" pills.
    """
    for b in blocks:
        if b.get("response", "").lower() == "error" and "authentication" in b.get("message", "").lower():
            return True
    return False


def endpoints_from_blocks(blocks: list[dict]) -> list[dict]:
    """Registration state per PJSIP endpoint (room) from EndpointList events."""
    endpoints: list[dict] = []
    for b in blocks:
        if (b.get("event") or "").lower() == "endpointlist":
            endpoints.append(
                {
                    "name": b.get("objectname", "?"),
                    "state": b.get("devicestate", "Unknown"),
                    "channels": b.get("activechannels", ""),
                }
            )
    return endpoints


def contacts_from_blocks(blocks: list[dict]) -> dict[str, dict]:
    """Contact/qualify status keyed by endpoint (aor) id from ContactList events."""
    out: dict[str, dict] = {}
    for b in blocks:
        if (b.get("event") or "").lower() != "contactlist":
            continue
        # Identity: a ContactList event carries the endpoint/AOR name in its
        # `Endpoint` field (== the room ext "11".."18" here) — it has NO `Aor`
        # field. Fall back to the ObjectName prefix, which has appeared as
        # "<aor>/sip:...", "<aor>@@<hash>", and "<aor>;@<hash>" across Asterisk
        # versions, so split on every observed separator.
        aor = b.get("endpoint") or b.get("aor") or ""
        if not aor:
            aor = b.get("objectname", "").split("@@")[0].split("/")[0].split(";")[0]
        if not aor:
            continue
        out[aor] = {
            "status": b.get("status", "Unknown"),
            "uri": b.get("uri", ""),
            "rtt": b.get("roundtripusec", ""),
        }
    return out


def channels_from_blocks(blocks: list[dict]) -> list[dict]:
    """Active channels (calls in progress) from CoreShowChannel events."""
    chans: list[dict] = []
    for b in blocks:
        if (b.get("event") or "").lower() == "coreshowchannel":
            channel = b.get("channel", "")
            chans.append(
                {
                    "channel": channel,
                    "ext": channel_ext(channel),
                    "state": b.get("channelstatedesc", ""),
                    "caller": b.get("calleridnum", ""),
                    "caller_name": b.get("calleridname", ""),
                    "connected": b.get("connectedlinenum", ""),
                    "connected_name": b.get("connectedlinename", ""),
                    "duration": b.get("duration", ""),
                    # Linkedid ties every leg of one call together; context tells us
                    # an operator/IVR leg from a room-to-room leg.
                    "linkedid": b.get("linkedid", ""),
                    "context": b.get("context", ""),
                    "exten": b.get("exten", ""),
                }
            )
    return chans


def channel_ext(channel: str) -> str:
    """Endpoint id from a PJSIP channel name: "PJSIP/11-0000000a" -> "11",
    "PJSIP/trunk-..." -> "trunk". Empty for anything unexpected."""
    if "/" not in channel:
        return ""
    # Drop a ";1"/";2" half-channel marker (Local channels) before the uniqueid.
    tail = channel.split("/", 1)[1].split(";", 1)[0]
    return tail.rsplit("-", 1)[0] if "-" in tail else tail


def _leg_label(ch: dict, rooms_by_ext: dict) -> str:
    """Human label for one call leg: a configured room's name, or "Outside"
    (with the external number when we have it)."""
    ext = ch.get("ext", "")
    if ext in rooms_by_ext:
        return rooms_by_ext[ext]
    # Trunk / unknown leg → an outside party. Show the number that is genuinely
    # external (NOT one of our room exts, which is what connected/caller may echo
    # for the *other* leg of the call).
    for cand in (ch.get("caller", ""), ch.get("connected", "")):
        if cand and cand not in rooms_by_ext:
            return f"Outside ({cand})"
    return "Outside"


def _dur_secs(d: str) -> int:
    """AMI Duration ("HH:MM:SS") -> seconds, for picking a call's longest leg."""
    try:
        secs = 0
        for p in str(d).split(":"):
            secs = secs * 60 + int(p)
        return secs
    except (ValueError, TypeError):
        return 0


def _group_calls(channels: list[dict]) -> list[list[dict]]:
    """Group channel legs into calls by Linkedid (falling back to the channel
    name), preserving first-seen order."""
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for ch in channels:
        key = ch.get("linkedid") or ch.get("channel") or ""
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(ch)
    return [groups[k] for k in order]


def summarize_calls(channels: list[dict], rooms_by_ext: dict) -> dict:
    """Turn raw channel legs into (a) a readable list of calls and (b) a per-ext
    map of what each room is currently doing — so the UI can say "Kitchen ↔
    Office", "Garage ↔ Outside", or "Kitchen → Operator" instead of dumping
    channel names. Returns {"calls": [...], "by_ext": {ext: {state, peer}}}.
    """
    calls: list[dict] = []
    by_ext: dict[str, dict] = {}
    for legs in _group_calls(channels):
        operator = any(
            (ch.get("context") or "").lower() == "operator" or ch.get("exten") == "0"
            for ch in legs
        )
        outside = any(ch.get("ext") == "trunk" for ch in legs)

        labels: list[str] = []
        for ch in legs:
            lab = _leg_label(ch, rooms_by_ext)
            if lab not in labels:
                labels.append(lab)

        joined = " ".join((ch.get("state") or "") for ch in legs).lower()
        if "ring" in joined:
            state = "Ringing"
        elif "up" in joined:
            state = "Talking"
        else:
            state = (legs[0].get("state") or "") if legs else ""

        duration = max((ch.get("duration", "") for ch in legs), key=_dur_secs, default="")

        # Distinct codec(s) in use across the call's legs. One value means every
        # leg shares it — no transcoding (e.g. "ulaw" end-to-end); two different
        # values reveal a transcode (e.g. "g722/ulaw"). Empty until a leg reports.
        codec = "/".join(sorted({(ch.get("codec") or "").lower() for ch in legs if ch.get("codec")}))

        # Only list real connections/sessions as "active calls". A lone leg with
        # a single room party (a test ring's Playback, or the &lt;1s before a
        # callee leg is created) is reflected on the room card via by_ext below,
        # but isn't a call worth listing.
        if operator and len(labels) == 1:
            calls.append({"detail": f"{labels[0]} → Operator", "state": state,
                          "duration": duration, "kind": "operator", "codec": codec})
        elif len(labels) >= 2:
            kind = "outside" if outside else "internal"
            calls.append({"detail": " ↔ ".join(labels[:2]), "state": state,
                          "duration": duration, "kind": kind, "codec": codec})

        # Per-room view: each room leg's peer is the other party (or the operator).
        for ch in legs:
            ext = ch.get("ext", "")
            if ext not in rooms_by_ext:
                continue
            peers = [_leg_label(o, rooms_by_ext) for o in legs if o is not ch]
            peers = [p for p in peers if p != rooms_by_ext[ext]]
            if peers:
                peer = peers[0]
            elif operator:
                peer = "Operator"
            else:
                peer = ""
            leg_state = "Ringing" if "ring" in (ch.get("state") or "").lower() else (
                "Talking" if "up" in (ch.get("state") or "").lower() else (ch.get("state") or "")
            )
            by_ext[ext] = {"state": leg_state, "peer": peer, "codec": (ch.get("codec") or "").lower()}
    return {"calls": calls, "by_ext": by_ext}


def is_registered(device_state: str, contact_status: str = "") -> bool:
    """Whether a room phone is registered/online.

    Primary signal is DeviceState (online unless Unavailable/Invalid/Unknown);
    a reachable contact status is a secondary confirm for the rare qualify-off
    case where the contact row is the only evidence.
    """
    return (
        (device_state or "").strip().lower() not in OFFLINE_STATES
        or (contact_status or "").lower() in _REGISTERED_CONTACT_STATUSES
    )


# --------------------------------------------------------------------------- #
# Socket conversation.
# --------------------------------------------------------------------------- #
_action_seq = itertools.count(1)


def _next_action_id() -> str:
    # next() on an itertools.count is GIL-atomic, so this is safe across the
    # operator console's concurrent session threads without an explicit lock.
    return f"sb-{os.getpid()}-{next(_action_seq)}"


def _ami_command(
    action_lines: list[str],
    timeout: float = 4.0,
    single_response: bool = False,
    action_id: str = "",
) -> list[dict]:
    """Run one SINGLE-RESPONSE AMI action and return the parsed blocks.

    Single-response actions (Originate, Hangup, Getvar, ...) have no Complete
    event, so the action is tagged with an ActionID and the read stops as soon as
    that action's own response block has arrived whole (instead of waiting out
    the full socket timeout). Callers that need to attribute the response pass
    their own ``action_id``.

    LIST actions go through :func:`_ami_actions` — even one on its own. This
    function used to read an untagged list until any ``Event: ...Complete`` line
    appeared, which waited out its full timeout whenever Asterisk answered the
    list with an error instead (see :func:`actions_complete`), and could be ended
    early by an unrelated Complete event. ``single_response=False`` is a
    programming error and raises before any connection is made.
    """
    if not single_response:
        raise ValueError("list actions go through _ami_actions")
    account = _account_for([action_lines])
    login = _login_lines(account)

    if not action_id:
        action_id = _next_action_id()
    action_lines = list(action_lines) + [f"ActionID: {action_id}"]

    with socket.create_connection((AMI_HOST, AMI_PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        buf = b""

        def send(lines: list[str]) -> None:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

        try:
            buf += sock.recv(4096)
        except socket.timeout:
            pass

        send(login)
        send(action_lines)

        data = bytearray(buf)
        while True:
            try:
                chunk = sock.recv(8192)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            # Defense-in-depth: AMI is loopback-only and these result sets are
            # tiny, but never buffer without an upper bound.
            if len(data) > 1_000_000:
                break
            # Stop once our action's own response (matched by ActionID) has
            # landed WHOLE. A Getvar's header is written ahead of its Value, and
            # stopping on the header alone lost the Value (see terminated_blocks).
            if any(
                b.get("actionid") == action_id and "response" in b
                for b in terminated_blocks(bytes(data))
            ):
                break
        try:
            send(["Action: Logoff"])
        except OSError:
            pass

    blocks = parse_ami_blocks(bytes(data))
    if login_failed(blocks):
        # Generic message; the caller logs detail server-side. Drop the cached
        # pair so the next call re-reads the file a restart may have rewritten.
        _creds_cache.pop(account, None)
        raise AMIError("authentication failed")
    if _denied(blocks, {action_id}):
        raise AMIError(f"permission denied for {action_lines[0]}")
    return blocks


def _ami_actions(actions: list[list[str]], timeout: float = 2.5) -> list[dict]:
    """Run several LIST actions over a SINGLE AMI connection and return every
    parsed block.

    One login + one logoff for the whole batch, instead of a fresh
    connect/login/logoff per action. Each action is tagged with its own ActionID
    and we read until *all* of them have signalled their ``...Complete`` event
    (see :func:`actions_complete`). This is what collapses the dashboard/console
    status poll — endpoints + contacts + channels — from three AMI sessions down
    to one, which is the dominant source of the manager logon/logoff churn.

    Read until every action has FINISHED — its Complete event, or an error as
    its first reply — then log off; never before, or Asterisk truncates the
    stream. Raises :class:`AMIError` on a missing secret or an auth failure; lets
    socket errors propagate so callers can fall back to an "AMI down" state.

    The default ``timeout`` is deliberately kept *below* the console's
    ``POLL_SECONDS`` cadence, so a read that does stall falls through to it
    WITHOUT outrunning the poll interval and backing the poller up. Until
    v0.106.0 that was not a rare case: an empty contact list is answered with an
    error and no Complete, so every poll with no phone registered waited the
    whole timeout (see :func:`actions_complete`). The parsed buffer is correct
    either way — the failure mode is latency, never wrong data.
    """
    account = _account_for(actions)
    login = _login_lines(account)

    want: set[str] = set()
    tagged: list[list[str]] = []
    for act in actions:
        aid = _next_action_id()
        want.add(aid)
        tagged.append(list(act) + [f"ActionID: {aid}"])

    with socket.create_connection((AMI_HOST, AMI_PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)

        def send(lines: list[str]) -> None:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

        buf = b""
        try:
            buf += sock.recv(4096)  # banner
        except socket.timeout:
            pass

        send(login)
        for action_lines in tagged:
            send(action_lines)

        data = bytearray(buf)
        while True:
            try:
                chunk = sock.recv(8192)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            # Loopback-only and tiny per action, but three lists stacked — keep a
            # higher-than-single but still bounded cap so we never buffer forever.
            if len(data) > 2_000_000:
                break
            if actions_complete(bytes(data), want):
                break
        try:
            send(["Action: Logoff"])
        except OSError:
            pass

    blocks = parse_ami_blocks(bytes(data))
    if login_failed(blocks):
        _creds_cache.pop(account, None)
        raise AMIError("authentication failed")
    if _denied(blocks, want):
        raise AMIError("permission denied for a list action")
    return blocks


def ring_extension(ext: str, sound: str | None = None, ring_seconds: int = 8) -> bool:
    """Place a short "test ring" to a room phone via AMI Originate.

    The caller MUST have validated ``ext`` against the configured rooms — this
    only ever rings a known endpoint and runs a fixed Playback (never Dial), so
    it cannot place an outside call even though the call account holds the
    originate privilege. Async: the phone rings for ``ring_seconds`` (≈ one ring
    cycle) and, if answered, hears the test prompt. Returns True if Asterisk
    accepted (queued) the originate.
    """
    if not _EXT_RE.fullmatch(ext or ""):
        return False
    if sound is None:
        sound = prompt("sw-test")   # at use time: what this start installed
    action_id = _next_action_id()
    blocks = _ami_command(
        [
            "Action: Originate",
            f"Channel: PJSIP/{ext}",
            "Application: Playback",
            f"Data: {sound}",
            f"CallerID: Switchboard Test <{ext}>",
            f"Timeout: {int(ring_seconds * 1000)}",
            "Async: true",
        ],
        single_response=True,
        action_id=action_id,
    )
    # Success = THIS originate's own response block came back Success (scoped by
    # ActionID, not by matching brittle message wording).
    return any(
        b.get("actionid") == action_id and b.get("response", "").lower() == "success"
        for b in blocks
    )


# Device states that mean the phone is ON (or being offered) a call: on such a
# phone an announce INVITE cannot auto-answer (the intercom Call-Info header only
# works on an idle device), so it would RING the handset as call waiting instead
# of speaking. The announce path skips its originate on these. NOT_INUSE and the
# offline/unknown states are deliberately absent: an idle phone should announce,
# and an unreachable/unreadable one is the originate's own problem — the guard
# fails OPEN so it can never silence an alarm on a state-read hiccup.
_BUSY_DEVICE_STATES = frozenset({"inuse", "ringing", "ringinuse", "busy", "onhold"})


def _norm_device_state(state: str) -> str:
    """One spelling for the two Asterisk uses for the same state.

    The DEVICE_STATE() function form ("INUSE", "NOT_INUSE", "RINGINUSE") and the
    PJSIPShowEndpoints pretty form ("In use", "Not in use", "Ring+Inuse") differ
    only in case, spaces, underscores and the '+'. Written once because three
    predicates below classify the SAME string: three copies of this expression
    would let one of them start disagreeing with the others about what "Ring+
    Inuse" is, and the disagreement would be invisible until a guard let an
    announcement through onto a phone that was already ringing."""
    return (state or "").strip().lower().replace(" ", "").replace("_", "").replace("+", "")


def device_busy(state: str) -> bool:
    """True when a device-state string means the phone is on/being offered a call.

    Accepts both spellings Asterisk uses for the same states (see
    _norm_device_state). Empty/unknown input is NOT busy (the announce busy-guard
    fails open). Pure — unit-tested."""
    return _norm_device_state(state) in _BUSY_DEVICE_STATES


# Device states meaning "this endpoint has no usable contact right now". An
# Originate to one of these cannot create a channel: Asterisk logs
# `ast_sip_create_dialog_uac: Endpoint 'N': Could not create dialog to invalid
# URI 'N'` and gives up. That error is the ONLY trace such an attempt leaves --
# no channel means no dialplan, so no SW_STAGE, no rtpqos and no ledger row.
_UNREACHABLE_DEVICE_STATES = frozenset({"unavailable", "invalid", "unknown"})


def device_unreachable(state: str) -> bool:
    """True when a device-state string means the endpoint has no contact.

    Normalised the same way device_busy() normalises, because Asterisk uses two
    spellings for these ("UNAVAILABLE" / "Unavailable"). An EMPTY state is NOT
    treated as unreachable: the state read itself can fail, and refusing to
    announce because we could not ask would silence an alarm. Fails open, the
    same direction as the busy guard — and device_state_unjudged() below is how
    that open door stops being silent."""
    return _norm_device_state(state) in _UNREACHABLE_DEVICE_STATES


# The one state that positively clears a phone for an announcement: registered,
# idle, nothing in progress. Everything Asterisk can say is either this, busy or
# unreachable — so anything else is not an answer.
_IDLE_DEVICE_STATES = frozenset({"notinuse"})


def device_idle(state: str) -> bool:
    """True ONLY when the device state positively says: registered, idle, nothing
    in progress. Everything else — busy, ringing, unavailable, invalid, unknown,
    empty, or a spelling this module does not classify — is False.

    ★ THE ONE PREDICATE THAT FAILS CLOSED, and the direction is deliberate.
    device_busy() and device_unreachable() fail OPEN because refusing to announce
    because we could not ask would silence an alarm. The automatic retry
    (wakeup/scheduler.py) asks the opposite question — may a clip be REPLAYED? —
    where the safe answer to "we could not ask" is no: a replay nobody needed,
    into a quiet house, is worse than one more silent minute. A fail-OPEN read is
    exactly what put an announcement into a void on 2026-09-15.

    Written here, beside _IDLE_DEVICE_STATES, rather than hand-rolled in the
    scheduler: _norm_device_state() folds two Asterisk spellings into one, and a
    fourth private copy of that classification is how one caller starts
    disagreeing with the others about what "Ring+Inuse" is. Pure — unit-tested."""
    return _norm_device_state(state) in _IDLE_DEVICE_STATES


def device_state_unjudged(state: str) -> bool:
    """True when a device-state read told the announce pre-flight NOTHING.

    ★ WHY A THIRD PREDICATE (2026-09-15). device_busy() and device_unreachable()
    both fail open, on purpose — a guard that refuses to announce because it
    could not ask would silence an alarm. But "the guard said no" and "the guard
    could not tell" then look identical from outside: both simply proceed. Live
    at 01:42:12Z, 8.4 s after an add-on restart, the second one happened —
    get_device_state() returned "" because AMI was not answering yet, the
    unreachable guard written for precisely that restart window passed, and the
    Originate went into a void that logged one ERROR line and nothing else.

    This does not change what the caller DOES. It gives the caller something true
    to record before it proceeds. "" is the live case (get_device_state returns
    it on AMI down, auth failure or a bad ext); an unrecognised non-empty state
    counts too, because a spelling nothing here classifies is exactly as much of
    an answer as no spelling at all. Pure — unit-tested."""
    norm = _norm_device_state(state)
    return not (norm in _BUSY_DEVICE_STATES
                or norm in _UNREACHABLE_DEVICE_STATES
                or device_idle(state))


def get_device_state(ext: str) -> str:
    """Read DEVICE_STATE(PJSIP/<ext>) via a channel-less AMI Getvar: NOT_INUSE,
    INUSE, RINGING, RINGINUSE, BUSY, ONHOLD, UNAVAILABLE, INVALID or UNKNOWN.

    Returns "" on any failure (AMI down, auth, bad ext) so callers treat an
    unreadable state as unknown — for the announce busy-guard that means FAIL
    OPEN and place the call. Getvar evaluates the dialplan function without a
    channel (DEVICE_STATE needs none) using only the ``call`` privilege the call
    account holds, exactly like :func:`get_channel_codec`. ``ext`` is
    digit-guarded before interpolation so a CRLF-bearing value can't inject
    extra AMI lines."""
    if not _EXT_RE.fullmatch(ext or ""):
        return ""
    action_id = _next_action_id()
    try:
        blocks = _ami_command(
            ["Action: Getvar", f"Variable: DEVICE_STATE(PJSIP/{ext})"],
            single_response=True,
            action_id=action_id,
        )
    except (OSError, AMIError):
        return ""
    for b in blocks:
        if b.get("actionid") == action_id and "value" in b:
            return b.get("value", "")
    return ""


# Clip paths are built internally as ann-<ext>-<32hex>.wav under ANNOUNCE_DIR.
# Deliberately excludes $ { } , and whitespace -- see announce_to_ext.
_ANNOUNCE_SOUND_RE = re.compile(r"[A-Za-z0-9._/-]{1,255}")


def announce_to_ext(ext: str, sound: str, caller_num: str = "8000", timeout_s: int = 30) -> bool:
    """Originate an ANNOUNCEMENT to one ext: Asterisk calls the phone and, on
    answer, plays ``sound`` (a rendered TTS clip) straight out the handset.

    Paired with the phone configured to AUTO-ANSWER calls from ``caller_num``
    (Grandstream "Auto Answer Numbers"), so an alert speaks on the speaker with
    nobody lifting the handset — the SIP equivalent of a media_player announcement,
    which is what lets HA / the ecoflow-panel target the cordless like an ecobee.

    Like ring_extension this runs a fixed Playback (never Dial), so it can only
    play a LOCAL file to a KNOWN endpoint — never an outside call — even though the
    call account holds the originate privilege. The caller MUST have validated ext; we
    additionally reject a sound/caller_num that could smuggle extra AMI headers
    (CR/LF) or a non-digit caller number. Returns True if Asterisk queued it."""
    if not _EXT_RE.fullmatch(ext or ""):
        return False
    # The clip path now travels as a DIALPLAN VARIABLE (SW_ANN_FILE) rather than
    # as Playback's Data, so validate it against a strict charset instead of only
    # rejecting CR/LF: this bars '$', '{', '}' and ',' outright, so the value can
    # carry neither an AMI header break nor a dialplan expansion nor an extra
    # Playback argument. Callers build this name themselves as
    # ann-<ext>-<32hex>.wav under ANNOUNCE_DIR (realpath-contained), which is
    # already within this set -- the check is defence in depth, not a new
    # constraint on legitimate input.
    if not _ANNOUNCE_SOUND_RE.fullmatch(sound or ""):
        return False
    cnum = caller_num if (caller_num or "").isdigit() else "8000"
    action_id = _next_action_id()
    try:
        blocks = _ami_command(
            [
                "Action: Originate",
                f"Channel: PJSIP/{ext}",
                # Originate into a thin dialplan context rather than straight
                # to Application: Playback. An Application originate never enters
                # the dialplan, so it has no `h` extension and switchboard-rtpqos
                # is unreachable BY CONSTRUCTION -- two audit windows found 23
                # then 18 announce playbacks and zero QoS records, leaving a
                # clipped or undelivered announcement indistinguishable from one
                # that played in full. One dialplan hop buys a hangup cause, a
                # billsec and a quality record.
                "Context: switchboard-announce-play",
                "Exten: s",
                "Priority: 1",
                f"Variable: SW_ANN_FILE={sound}",
                # ...and the BARE NAME of the clip, which is what identifies this
                # announcement in the delivery ledger. app.py records
                # `originate-queued` with `sound=<basename>`; the hangup extension
                # stamps this onto the record it writes, and the reconciler joins
                # the two on it. Derived here from the same string the Originate
                # plays, so the two halves of one announcement cannot be named
                # differently. Charset already guaranteed by _ANNOUNCE_SOUND_RE.
                f"Variable: SW_ANN_NAME={os.path.basename(sound)}",
                f"CallerID: Switchboard Announce <{cnum}>",
                # Auto-answer onto the SPEAKER via the standard SIP intercom header, so
                # an alert plays HANDS-FREE instead of ringing (the WP826 has "Allow
                # Auto Answer by Call-Info/Alert-Info" on). answer-after=0 = answer at
                # once. PJSIP_HEADER(add,...) as an Originate variable is applied to the
                # outgoing INVITE; the ';' is a literal byte in an AMI header value
                # (unlike the dialplan, no escaping) — and _EXT_RE-guarded ext plus a
                # fixed header string mean nothing here is attacker-controlled.
                "Variable: PJSIP_HEADER(add,Call-Info)=<sip:127.0.0.1>;answer-after=0",
                f"Timeout: {int(timeout_s * 1000)}",
                "Async: true",
            ],
            single_response=True,
            action_id=action_id,
        )
    except (OSError, AMIError) as exc:
        logging.warning("announce_to_ext: originate to %s failed: %s", ext, exc)
        return False
    return any(
        b.get("actionid") == action_id and b.get("response", "").lower() == "success"
        for b in blocks
    )


def connect_extensions(a: str, b: str, allowed_exts, caller_id: str = "Operator <0>") -> bool:
    """Patch a call between two CONFIGURED room phones (operator "connect").

    Originates room ``a`` into the generated ``[rooms]`` dialplan at extension
    ``b``: ``a`` rings, and when it answers the dialplan dials ``b`` — the
    room-to-room path. Both exts MUST be in ``allowed_exts`` (the configured
    room set). This matters: when the SIP trunk is enabled, the ``[rooms]``
    context also holds the outbound ``_<prefix>.`` pattern, so a digits-only
    guard would let a value like "9911" reach the trunk. Restricting ``b`` to
    the actual room set means it can only match the room ``_X.`` pattern, never
    the trunk pattern. Returns True if Asterisk accepted the originate.
    """
    allowed = set(allowed_exts or ())
    if a not in allowed or b not in allowed:
        return False
    if not (_EXT_RE.fullmatch(a) and _EXT_RE.fullmatch(b)):
        return False
    action_id = _next_action_id()
    blocks = _ami_command(
        [
            "Action: Originate",
            f"Channel: PJSIP/{a}",
            "Context: rooms",
            f"Exten: {b}",
            "Priority: 1",
            f"CallerID: {caller_id}",
            "Timeout: 30000",
            "Async: true",
        ],
        single_response=True,
        action_id=action_id,
    )
    return any(
        blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
        for blk in blocks
    )


def originate_wakeup(room_ext: str, ring_seconds: int = 60) -> bool:
    """Ring a room and deliver its wake-up: originate the room into the fixed
    [wakeup-deliver] dialplan context. room_ext is digit-guarded; the context is
    constant (not caller-supplied), so this can only ring a known room.

    The two variables mark the ringing channel as a wake-up ring (2026-12-12).
    SW_WAKEUP_RING is what lets the dial-32 AGI stop THIS ring, and only this
    one, when the same room dials the wake-up code while it rings. SW_WAKEUP_EXT
    survives onto the channel Asterisk runs [wakeup-deliver]'s `failed` handler
    on, which is named OutgoingSpoolFailed and carries no extension of its own."""
    if not _EXT_RE.fullmatch(room_ext or ""):
        return False
    action_id = _next_action_id()
    blocks = _ami_command(
        [
            "Action: Originate",
            f"Channel: PJSIP/{room_ext}",
            "Context: wakeup-deliver",
            "Exten: s",
            "Priority: 1",
            "CallerID: Wake-up <0>",
            f"Timeout: {int(ring_seconds * 1000)}",
            "Async: true",
            "Variable: SW_WAKEUP_RING=1",
            f"Variable: SW_WAKEUP_EXT={room_ext}",
        ],
        single_response=True,
        action_id=action_id,
    )
    return any(
        blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
        for blk in blocks
    )


def page_all(exts: list[str]) -> bool:
    """Page every room phone at once (intercom): originate each valid ext into
    the fixed ``[page]`` dialplan context, which auto-answers the FXS line and
    joins it to the page ConfBridge so the pager is heard on every handset.

    Each ext is digit-guarded with ``_EXT_RE`` before it is interpolated into a
    Channel string, so an invalid/CRLF-bearing ext is silently skipped (never
    smuggles extra AMI lines) — and the context is constant, so this can only
    ring known room endpoints, never place an outside call. Returns True if at
    least one originate was accepted (Success, scoped by its own ActionID);
    per-ext failures are logged but don't abort the rest. Empty / all-invalid
    input → False.
    """
    accepted = 0
    for ext in exts or ():
        if not _EXT_RE.fullmatch(ext or ""):
            continue
        action_id = _next_action_id()
        try:
            blocks = _ami_command(
                [
                    "Action: Originate",
                    f"Channel: PJSIP/{ext}",
                    "Context: page",
                    "Exten: s",
                    "Priority: 1",
                    "CallerID: Page <0>",
                    "Timeout: 30000",
                    "Async: true",
                ],
                single_response=True,
                action_id=action_id,
            )
        except (OSError, AMIError) as exc:
            logging.warning("page_all: originate to %s failed: %s", ext, exc)
            continue
        ok = any(
            blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
            for blk in blocks
        )
        if ok:
            accepted += 1
        else:
            logging.warning("page_all: originate to %s not accepted", ext)
    return accepted > 0


def set_mwi(ext: str, on: bool) -> bool:
    """Set or clear a room's message-waiting indicator in Asterisk.

    Sends an unsolicited ``message-summary`` NOTIFY straight to the room's
    registered contact via ``PJSIPNotify`` (res_pjsip_notify — part of the core
    PJSIP stack), using the ``switchboard-mwi-on`` / ``switchboard-mwi-off``
    templates generated into pjsip_notify.conf. The FXS gateway renders
    "Messages-Waiting: yes" as a stutter dial tone (and "no" clears it). We use
    PJSIPNotify rather than res_mwi_external's MWIUpdate because that module isn't
    built into the Alpine Asterisk package. ``ext`` is digit-guarded with
    ``_EXT_RE`` before it is interpolated into the Endpoint, so a CRLF-bearing
    value can't inject extra AMI lines. Returns True on Success.
    """
    if not _EXT_RE.fullmatch(ext or ""):
        return False
    action_id = _next_action_id()
    blocks = _ami_command(
        [
            "Action: PJSIPNotify",
            f"Endpoint: {ext}",
            f"Option: switchboard-mwi-{'on' if on else 'off'}",
        ],
        single_response=True,
        action_id=action_id,
    )
    ok = any(
        blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
        for blk in blocks
    )
    if not ok:
        # Surface WHY Asterisk rejected it — almost always "unknown command"
        # (res_mwi_external not loaded) or "permission denied" (manager class).
        msg = next(
            (blk.get("message", "") for blk in blocks
             if blk.get("actionid") == action_id and blk.get("response", "").lower() == "error"),
            "no matching response",
        )
        # Strip CR/LF before logging: the text comes off the AMI socket, so a
        # message carrying newlines could otherwise forge extra log lines.
        # (Explicit .replace() rather than a split()/join() — it is the form
        # CodeQL's py/log-injection query recognises as a sanitizer.)
        safe_msg = str(msg).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        logging.warning("set_mwi %s on=%s rejected by AMI: %s", ext, on, safe_msg)
    return ok


def hangup_channel(channel: str) -> bool:
    """Hang up one channel by its Asterisk channel name (operator "hang up").

    The channel string comes from CoreShowChannels (Asterisk-supplied), but we
    still hold it to the shape of a real channel name (``_valid_channel``): no CR/LF
    to inject extra AMI lines, and nothing Asterisk would read as its
    ``/regex/`` form, which hangs up every channel the pattern matches.
    """
    if not _valid_channel(channel):
        return False
    action_id = _next_action_id()
    blocks = _ami_command(
        ["Action: Hangup", f"Channel: {channel}"],
        single_response=True,
        action_id=action_id,
    )
    return any(
        blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
        for blk in blocks
    )


def transfer_channel(channel: str, target_ext: str, allowed_exts) -> bool:
    """Blind-transfer a live channel to a configured room via AMI Redirect.

    Moves ``channel`` into the generated ``[rooms]`` dialplan at ``target_ext`` — it
    leaves its current bridge and rings/dials that room. The operator GUI/TUI picks
    an active call and a destination room and redirects the FAR leg (see
    :func:`peer_channels_by_ext`), so the outside/other party ends up on the chosen
    room while the original handset drops — a one-touch operator blind transfer.

    ``target_ext`` MUST be in ``allowed_exts`` (the configured room set), exactly
    like :func:`connect_extensions` — so a redirect can only ever land on a known
    room's ``_X.`` pattern, never the trunk's outbound ``_<prefix>.`` pattern. The
    ``channel`` comes from CoreShowChannels but must still look like one. Uses
    the AMI ``Redirect`` action (the ``call`` privilege the call account holds) — NOT the
    withheld ``command`` class. Returns True on Success.
    """
    allowed = set(allowed_exts or ())
    if target_ext not in allowed or not _EXT_RE.fullmatch(target_ext or ""):
        return False
    if not _valid_channel(channel):
        return False
    action_id = _next_action_id()
    blocks = _ami_command(
        ["Action: Redirect", f"Channel: {channel}", "Context: rooms",
         f"Exten: {target_ext}", "Priority: 1"],
        single_response=True,
        action_id=action_id,
    )
    return any(
        blk.get("actionid") == action_id and blk.get("response", "").lower() == "success"
        for blk in blocks
    )


def peer_channels_by_ext(channels: list[dict], rooms_by_ext: dict | None = None) -> dict[str, str]:
    """``{room ext -> the OTHER party's channel name}`` for active calls, so the
    operator can blind-transfer the far party of a room's call elsewhere.

    Legs are grouped into a call by ``Linkedid``. Picking the *right* far leg
    matters once a call has more than two legs: an inbound trunk call that rings a
    group (cordless + iPhone) is ONE Linkedid carrying the trunk leg PLUS a ringing
    leg per room, so "the first other leg" (CoreShowChannels order is arbitrary)
    could be a sibling ringing handset instead of the outside caller. Among a
    room's peers we therefore prefer (1) the outside/trunk leg, then (2) an
    answered (``Up``) leg, then (3) the longest-running leg. A leg sharing the
    room's OWN ext (a transient duplicate mid-transfer) is skipped, so a room is
    never mapped to its own sibling. ``rooms_by_ext`` tells a room leg from an
    outside one; without it we still prefer the literal ``trunk`` leg. This mirrors
    :func:`summarize_calls`' peer selection, so the channel we redirect matches the
    "↔ Outside" / "↔ Office" label shown on the card.
    """
    rooms = set(rooms_by_ext or ())

    def _is_outside(o: dict) -> bool:
        oext = o.get("ext", "")
        return oext == "trunk" or (bool(rooms) and bool(oext) and oext not in rooms)

    def _rank(o: dict) -> tuple:
        return (
            0 if _is_outside(o) else 1,                          # outside party first
            0 if "up" in (o.get("state") or "").lower() else 1,  # then an answered leg
            -_dur_secs(o.get("duration", "")),                   # then the longest leg
        )

    by_link: dict[str, list[dict]] = {}
    for ch in channels:
        key = ch.get("linkedid") or ch.get("channel") or ""
        by_link.setdefault(key, []).append(ch)
    out: dict[str, str] = {}
    for ch in channels:
        ext = ch.get("ext", "")
        if not ext:
            continue
        key = ch.get("linkedid") or ch.get("channel") or ""
        peers = [
            o for o in by_link.get(key, [])
            if o.get("channel") and o.get("channel") != ch.get("channel")
            and o.get("ext") != ext  # never the room's own (sibling) leg
        ]
        if peers:
            out[ext] = min(peers, key=_rank)["channel"]
    return out


def get_endpoints() -> list[dict]:
    try:
        blocks = _ami_actions([["Action: PJSIPShowEndpoints"]], timeout=4.0)
    except (OSError, AMIError) as exc:
        raise AMIError(str(exc)) from exc
    return endpoints_from_blocks(blocks)


def registrations_from_blocks(blocks: list[dict]) -> dict[str, dict]:
    """Outbound SIP registration status keyed by registration id (ObjectName),
    from OutboundRegistrationDetail events. For this add-on the only id is
    ``trunk-reg`` (the [trunk-reg] section switchboard-config emits when the trunk
    is enabled + registering). ``status`` is Registered / Unregistered / Rejected;
    the last covers a failed attempt that will be retried as well as one that will
    not, whatever the cause (see trunk_reason). ZERO events is a legitimate distinct state ("no registration
    configured" — trunk off or register=no), not a failure. Matched on the
    ``outboundregistration`` prefix so a minor event-title skew still parses."""
    out: dict[str, dict] = {}
    for b in blocks:
        if not (b.get("event") or "").lower().startswith("outboundregistration"):
            continue
        name = b.get("objectname") or ""
        if name:
            out[name] = {
                "status": b.get("status", "Unknown"),
                "server_uri": b.get("serveruri", ""),
                "next_reg": b.get("nextreg", ""),
            }
    return out


def get_registrations() -> dict[str, dict]:
    """Outbound registration status keyed by section id (e.g. ``trunk-reg``).
    Empty dict on AMI failure OR when no outbound registration is configured —
    the two are INDISTINGUISHABLE here. A caller that must tell them apart (the
    trunk watchdog: "AMI is down" is not the same alarm as "the outside line is
    unregistered") must use :func:`get_registrations_or_none`."""
    return get_registrations_or_none() or {}


def get_registrations_or_none() -> dict[str, dict] | None:
    """Like :func:`get_registrations`, but returns ``None`` when AMI could not be
    reached, versus ``{}`` for "AMI answered; no outbound registration exists".

    The trunk watchdog blanked sensor.switchboard_trunk_health to "unknown" on
    every AMI-down cycle because it could not make that distinction — its skip
    guard was unreachable, since the failure path returned the same empty dict a
    healthy no-trunk system returns.

    An ERROR reply is also "could not answer" (v0.106.0). For this action an
    empty list is always a listack plus a zero-item Complete; Asterisk answers
    with an error only when it cannot answer at all — the action is not
    registered yet in the seconds after a restart, the module is not running,
    Asterisk is shutting down. Reading that as {} published the trunk as
    "unknown" during every add-on restart."""
    try:
        blocks = _ami_actions([["Action: PJSIPShowRegistrationsOutbound"]], timeout=4.0)
    except (OSError, AMIError):
        return None
    if any(b.get("actionid") and (b.get("response") or "").lower() == "error"
           for b in blocks):
        return None
    return registrations_from_blocks(blocks)


def send_register(reg_name: str = "trunk-reg") -> bool:
    """Kick an outbound registration NOW. This is the recovery action for a
    registration Asterisk has given up on after max_retries — nothing inside
    Asterisk ever retries it (a 75-min WAN blip left the trunk dead 24h that way,
    2026-08-09). AMI reports that state as "Rejected", and a failed attempt whose
    retry is already scheduled as "Rejected" too: this action cancels that retry,
    so a caller that knows of one leaves it alone (rtpmon's _trunk_check). It is
    also what gets a line out of "Unregistered" when no attempt is scheduled.
    True = Asterisk accepted the
    action; the REGISTER itself completes asynchronously, so the caller re-reads
    status next cycle rather than trusting this return.

    Uses the NATIVE ``PJSIPRegister`` action, not the ``Command`` CLI bridge.
    v0.48.0 shipped the CLI form and it could never have worked: this add-on
    never grants the ``command`` class (see render_manager + SECURITY.md), and
    ``Action: Command`` is authorised against it, so every kick would have been
    rejected "Permission denied", silently, on the one path that exists to
    recover a dead outside line. PJSIPRegister is authorised against ``system``,
    which the status account holds, so the recovery works with no widening of
    AMI privilege."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", reg_name or ""):
        return False  # our own section ids only
    action_id = _next_action_id()
    try:
        blocks = _ami_command(
            ["Action: PJSIPRegister", f"Registration: {reg_name}"],
            single_response=True,
            action_id=action_id,
        )
    except (OSError, AMIError):
        return False
    # OUR reply, by ActionID. The login's own untagged "Response: Success" is in
    # the same buffer, and counting it reported a refused kick as a sent one.
    return any(b.get("actionid") == action_id
               and (b.get("response") or "").lower() == "success" for b in blocks)


# Asterisk's module that matches a call to an endpoint by the address it comes from.
IDENTIFY_MODULE = "res_pjsip_endpoint_identifier_ip.so"


def calls_matched(endpoint: str = "trunk") -> bool | None:
    """Whether Asterisk can match a call to ``endpoint`` by the address it comes
    from: an ``identify`` section for it is loaded. Asterisk looks up the host
    name in that section when it loads it, and drops the section when the lookup
    fails: every call from the provider is then refused as a stranger's, whatever
    the registration says.

    ``None`` when that could not be read, which is not "no": AMI did not answer,
    it answered with an error (as for an endpoint that is not loaded), or the
    list did not reach its end."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", endpoint or ""):
        return None  # our own section ids only
    try:
        blocks = _ami_actions(
            [["Action: PJSIPShowEndpoint", f"Endpoint: {endpoint}"]], timeout=4.0)
    except (OSError, AMIError):
        return None
    if any(b.get("actionid") and (b.get("response") or "").lower() == "error"
           for b in blocks):
        return None
    events = {(b.get("event") or "").lower() for b in blocks}
    if "identifydetail" in events:
        return True
    return False if "endpointdetailcomplete" in events else None


def reload_identifies() -> bool:
    """Have Asterisk load its ``identify`` sections again, which looks their host
    names up again. No call, phone or registration is touched, and a section
    already loaded is kept when its lookup fails. True = Asterisk has done it;
    the caller reads the result with :func:`calls_matched`. False = refused, or
    no answer in time: while lookups fail, one can outlast the wait here, and
    Asterisk goes on with it.

    ★ NOT WHILE ASTERISK IS STARTING. It then answers True and puts the reload
    off to the end of its start, and it ignores every phone until its start is
    complete: a lookup that hangs would keep the phones out for as long.

    ``Reload`` is authorised against ``config`` or ``system``, and the status
    account holds ``system``, so this widens no AMI privilege."""
    action_id = _next_action_id()
    try:
        blocks = _ami_command(["Action: Reload", f"Module: {IDENTIFY_MODULE}"],
                              single_response=True, action_id=action_id)
    except (OSError, AMIError):
        return False
    return any(b.get("actionid") == action_id
               and (b.get("response") or "").lower() == "success" for b in blocks)


def get_status_bundle() -> tuple[list[dict], dict[str, dict], list[dict]]:
    """The whole dashboard/console status read — endpoints, contacts, channels —
    over ONE AMI connection. Returns ``(endpoints, contacts, channels)``.

    This is the hot path: the operator console polls it every few seconds and the
    web dashboard on every refresh. Doing it as one login/logoff instead of three
    (one per ``get_*``) is what keeps Asterisk's manager log from filling with
    logon/logoff churn. Raises :class:`AMIError` (or lets ``OSError`` propagate)
    on failure, exactly like :func:`get_endpoints`, so callers keep their existing
    ``ami_ok`` fallback — set the trio empty and mark AMI down on either.
    """
    blocks = _ami_actions(
        [
            ["Action: PJSIPShowEndpoints"],
            ["Action: PJSIPShowContacts"],
            ["Action: CoreShowChannels"],
        ]
    )
    return (
        endpoints_from_blocks(blocks),
        contacts_from_blocks(blocks),
        channels_from_blocks(blocks),
    )


def get_channel_codec(channel: str) -> str:
    """The audio codec a live channel is using (e.g. "ulaw", "g722"), read via
    Getvar of ``CHANNEL(audioreadformat)``. "" when unavailable (channel gone /
    AMI down).

    Lets the dashboard show — and lets us *verify* — that a call is G.711 µ-law
    with no transcoding: a leg reading "ulaw" bridged to a trunk leg also reading
    "ulaw" is un-transcoded; a mismatch (e.g. "g722" ↔ "ulaw") reveals a transcode.

    Uses only the ``call`` privilege the call account holds — NOT the
    deliberately-withheld ``command`` (CLI/RCE) class. ``channel`` comes from
    CoreShowChannels (Asterisk-supplied); CRLF is rejected defensively so it can
    never inject extra AMI lines.
    """
    if not channel or "\r" in channel or "\n" in channel:
        return ""
    action_id = _next_action_id()
    try:
        blocks = _ami_command(
            ["Action: Getvar", f"Channel: {channel}", "Variable: CHANNEL(audioreadformat)"],
            single_response=True,
            action_id=action_id,
        )
    except (OSError, AMIError):
        return ""
    for b in blocks:
        if b.get("actionid") == action_id and "value" in b:
            return b.get("value", "")
    return ""


def codecs_for_channels(channels: list[dict]) -> dict[str, str]:
    """{channel name -> codec} for the active channels, read over a SINGLE AMI
    login — one Getvar CHANNEL(audioreadformat) per channel, multiplexed by
    ActionID — instead of a fresh connect/login/logoff per channel.

    Empty input -> empty output, so an idle poll does NO AMI work; and during a
    call this is ONE login total, not one per leg — so the codec read no longer
    multiplies the AMI sessions exactly when the PBX is busy (it kept undoing the
    v0.9.3 single-session churn win). Best-effort: returns what it got (or {}) on
    any error or auth failure — never raises into the status path.
    """
    items: list[tuple[str, str]] = []  # (action_id, channel)
    for ch in channels:
        name = ch.get("channel", "")
        if name and "\r" not in name and "\n" not in name:
            items.append((_next_action_id(), name))
    if not items:
        return {}
    try:
        login = _login_lines(CALL)
    except AMIError:
        return {}
    by_id = {aid: name for aid, name in items}
    want = set(by_id)
    out: dict[str, str] = {}
    try:
        with socket.create_connection((AMI_HOST, AMI_PORT), timeout=2.5) as sock:
            sock.settimeout(2.5)

            def send(lines: list[str]) -> None:
                sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

            buf = b""
            try:
                buf += sock.recv(4096)
            except socket.timeout:
                pass
            send(login)
            for aid, name in items:
                send(["Action: Getvar", f"Channel: {name}",
                      "Variable: CHANNEL(audioreadformat)", f"ActionID: {aid}"])
            data = bytearray(buf)
            while True:
                try:
                    chunk = sock.recv(8192)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
                if len(data) > 1_000_000:
                    break
                if actions_responded(bytes(data), want):
                    break
            try:
                send(["Action: Logoff"])
            except OSError:
                pass
    except (OSError, AMIError):
        return {}
    blocks = parse_ami_blocks(bytes(data))
    if login_failed(blocks):
        _creds_cache.pop(CALL, None)
        return {}
    for b in blocks:
        aid = b.get("actionid", "")
        if aid in by_id and "value" in b:
            out[by_id[aid]] = b.get("value", "")
    return out
