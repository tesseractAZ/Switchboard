"""Behavioral tests for the Ingress UI's AMI client (webui/ami.py).

Run with plain Python (no pytest, no FastAPI needed):

    python3 switchboard/tests/test_webui.py

These pin the AMI wire-format handling that has historically broken the
dashboard: field-name casing, the ContactList identity field, DeviceState-based
registration, the stream terminator, and auth-failure surfacing. Each block of
bytes below is a realistic capture of what Asterisk 20 sends.
"""
import re
from importlib.machinery import SourceFileLoader
from pathlib import Path

AMI_PATH = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard" / "webui" / "ami.py"
ami = SourceFileLoader("switchboard_ami", str(AMI_PATH)).load_module()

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


def _seed_ami_creds() -> None:
    """Stand in for the two credentials files switchboard-config writes at boot."""
    ami._creds_cache.update({ami.CALL: ("switchboard-call", "test-secret"),
                             ami.STATUS: ("switchboard-status", "test-secret")})


# A PJSIPShowEndpoints capture: banner, Login ack, action ack, two EndpointList
# events (one online "Not in use", one offline "Unavailable"), the trunk, then
# the terminator. Note the real Asterisk field casing (ObjectName/DeviceState).
ENDPOINTS = (
    "Asterisk Call Manager/9.0.0\r\n\r\n"
    "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
    "Response: Success\r\nEventList: start\r\nMessage: A listing of Endpoints follows\r\n\r\n"
    "Event: EndpointList\r\nObjectType: endpoint\r\nObjectName: 11\r\n"
    "DeviceState: Not in use\r\nActiveChannels: \r\n\r\n"
    "Event: EndpointList\r\nObjectType: endpoint\r\nObjectName: 14\r\n"
    "DeviceState: Unavailable\r\nActiveChannels: \r\n\r\n"
    "Event: EndpointList\r\nObjectType: endpoint\r\nObjectName: trunk\r\n"
    "DeviceState: Unavailable\r\nActiveChannels: \r\n\r\n"
    "Event: EndpointListComplete\r\nEventList: Complete\r\nListItems: 3\r\n\r\n"
).encode()

# A PJSIPShowContacts capture. The identity is in the `Endpoint` field — there is
# NO `Aor` field. Three contacts exercise: (a) Endpoint field present,
# (b) Endpoint missing but ObjectName "<aor>@@<hash>", (c) ObjectName
# "<aor>/sip:..." form. Statuses cover Reachable and NonQualified.
CONTACTS = (
    "Asterisk Call Manager/9.0.0\r\n\r\n"
    "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
    "Response: Success\r\nEventList: start\r\nMessage: A listing of Contacts follows\r\n\r\n"
    "Event: ContactList\r\nObjectType: contact\r\nObjectName: 11@@a88df67525\r\n"
    "Endpoint: 11\r\nUri: sip:11@192.168.1.65:5060\r\nStatus: Reachable\r\nRoundtripUsec: 3706\r\n\r\n"
    "Event: ContactList\r\nObjectType: contact\r\nObjectName: 12@@b1c2d3e4f5\r\n"
    "Uri: sip:12@192.168.1.65:5062\r\nStatus: NonQualified\r\nRoundtripUsec: 0\r\n\r\n"
    "Event: ContactList\r\nObjectType: contact\r\nObjectName: 13/sip:13@192.168.1.65:5064\r\n"
    "Uri: sip:13@192.168.1.65:5064\r\nStatus: Reachable\r\nRoundtripUsec: 4210\r\n\r\n"
    "Event: ContactListComplete\r\nEventList: Complete\r\nListItems: 3\r\n\r\n"
).encode()

# A PJSIPShowRegistrationsOutbound capture. This add-on's outbound registration
# section is [trunk-reg]; Status is Registered/Unregistered/Rejected. The
# terminator (OutboundRegistrationDetailComplete) must NOT be read as a
# registration even though it shares the OutboundRegistration* prefix.
REGISTRATIONS = (
    "Asterisk Call Manager/9.0.0\r\n\r\n"
    "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
    "Response: Success\r\nEventList: start\r\nMessage: Following are Registrations\r\n\r\n"
    "Event: OutboundRegistrationDetail\r\nObjectType: registration\r\nObjectName: trunk-reg\r\n"
    "Status: Registered\r\nServerUri: sip:losangeles.voip.ms\r\nNextReg: 95\r\n\r\n"
    "Event: OutboundRegistrationDetailComplete\r\nEventList: Complete\r\nListItems: 1\r\n\r\n"
).encode()

AUTH_FAIL = (
    "Asterisk Call Manager/9.0.0\r\n\r\n"
    "Response: Error\r\nMessage: Authentication failed\r\n\r\n"
).encode()

# A CoreShowChannels capture (one active leg) — the third read in a status bundle.
CHANNELS = (
    "Response: Success\r\nEventList: start\r\nMessage: A listing of channels follows\r\n\r\n"
    "Event: CoreShowChannel\r\nChannel: PJSIP/11-00000001\r\nChannelStateDesc: Up\r\n"
    "CallerIDNum: 11\r\nLinkedid: c-1\r\n\r\n"
    "Event: CoreShowChannelsComplete\r\nEventList: Complete\r\nListItems: 1\r\n\r\n"
).encode()


def test_endpoints() -> None:
    eps = ami.endpoints_from_blocks(ami.parse_ami_blocks(ENDPOINTS))
    by = {e["name"]: e for e in eps}
    check("endpoints: all three parsed", len(eps) == 3)
    check("endpoints: device_state read with correct casing", by.get("11", {}).get("state") == "Not in use")
    check("endpoints: offline endpoint captured", by.get("14", {}).get("state") == "Unavailable")


def test_contacts() -> None:
    cs = ami.contacts_from_blocks(ami.parse_ami_blocks(CONTACTS))
    # The whole point: contacts key by the room ext, NOT by "" or "<aor>@@hash".
    check("contacts: keyed by Endpoint field -> '11'", "11" in cs)
    check("contacts: ObjectName '@@' fallback -> '12'", "12" in cs)
    check("contacts: ObjectName '/' fallback -> '13'", "13" in cs)
    check("contacts: not keyed by raw ObjectName", "11@@a88df67525" not in cs)
    check("contacts: status populated (real value, not empty)", cs.get("11", {}).get("status") == "Reachable")
    check("contacts: RTT populated", cs.get("11", {}).get("rtt") == "3706")


def test_registrations() -> None:
    regs = ami.registrations_from_blocks(ami.parse_ami_blocks(REGISTRATIONS))
    check("regs: keyed by ObjectName -> 'trunk-reg'", "trunk-reg" in regs)
    check("regs: status read", regs.get("trunk-reg", {}).get("status") == "Registered")
    check("regs: server uri captured", "voip.ms" in regs.get("trunk-reg", {}).get("server_uri", ""))
    # No registrations = a legitimate distinct empty state (trunk off / register=no),
    # not a crash.
    check("regs: empty capture -> {}", ami.registrations_from_blocks([]) == {})
    # The ...Complete terminator shares the OutboundRegistration* prefix but has no
    # ObjectName, so it must NOT be counted as a registration.
    only_complete = ami.parse_ami_blocks(
        b"Event: OutboundRegistrationDetailComplete\r\nEventList: Complete\r\nListItems: 1\r\n\r\n")
    check("regs: Complete event is not a registration",
          ami.registrations_from_blocks(only_complete) == {})


def test_registered() -> None:
    # DeviceState drives it: "Not in use" is registered; "Unavailable" is not.
    check("registered: Not in use -> True", ami.is_registered("Not in use") is True)
    check("registered: In use -> True", ami.is_registered("In use") is True)
    check("registered: Ringing -> True", ami.is_registered("Ringing") is True)
    check("registered: Unavailable -> False", ami.is_registered("Unavailable") is False)
    check("registered: Invalid -> False", ami.is_registered("Invalid") is False)
    check("registered: Unknown -> False", ami.is_registered("Unknown") is False)
    check("registered: empty -> False", ami.is_registered("") is False)
    # Secondary contact signal rescues a qualify-disabled (NonQualified) contact
    # even if device state were unknown.
    check("registered: NonQualified contact -> True", ami.is_registered("Unknown", "NonQualified") is True)
    check("registered: Reachable contact -> True", ami.is_registered("", "Reachable") is True)


def test_lowercasing() -> None:
    blocks = ami.parse_ami_blocks(
        b"Event: EndpointList\r\nObjectName: 11\r\nDeviceState: Not in use\r\n\r\n"
    )
    # Keys lower-cased, values preserved verbatim.
    check("parse: keys lower-cased", "objectname" in blocks[0] and "devicestate" in blocks[0])
    check("parse: values preserved", blocks[0]["devicestate"] == "Not in use")


def test_login_failure() -> None:
    check("auth: failure detected", ami.login_failed(ami.parse_ami_blocks(AUTH_FAIL)) is True)
    check("auth: success not flagged", ami.login_failed(ami.parse_ami_blocks(ENDPOINTS)) is False)


def test_an_unrelated_complete_cannot_end_a_read() -> None:
    # Every list read is ActionID-tagged now (stream_complete is retired). An
    # untagged Complete — an unsolicited AgentComplete, say, which the account's
    # `agent` read class could deliver — or a field VALUE saying "Complete" must
    # never finish an action.
    ids = {"A"}
    untagged = b"Event: AgentComplete\r\nQueue: q\r\n\r\n"
    check("term: an untagged Complete event does not finish A",
          ami.actions_complete(untagged, ids) is False)
    spoof = (b"Event: CoreShowChannel\r\nActionID: A\r\nChannel: PJSIP/11-0001\r\n"
             b"CallerIDName: Complete\r\nChannelStateDesc: Up\r\n\r\n")
    check("term: a spoofed CallerIDName 'Complete' does not finish A",
          ami.actions_complete(spoof, ids) is False)


ROOMS_BY_EXT = {"11": "Kitchen", "16": "Office", "17": "Garage"}


def _coreshow(*legs: str) -> bytes:
    head = (
        "Asterisk Call Manager/9.0.0\r\n\r\n"
        "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
        "Response: Success\r\nEventList: start\r\nMessage: Channels will follow\r\n\r\n"
    )
    tail = "Event: CoreShowChannelsComplete\r\nEventList: Complete\r\nListItems: 0\r\n\r\n"
    return (head + "".join(legs) + tail).encode()


def test_channel_ext() -> None:
    check("channel_ext: PJSIP/11-0000000a -> 11", ami.channel_ext("PJSIP/11-0000000a") == "11")
    check("channel_ext: trunk", ami.channel_ext("PJSIP/trunk-00000001") == "trunk")
    check("channel_ext: drops ;1 half-channel marker", ami.channel_ext("PJSIP/11-0000000a;1") == "11")
    check("channel_ext: junk -> ''", ami.channel_ext("") == "")


def test_calls_internal() -> None:
    blocks = ami.parse_ami_blocks(_coreshow(
        "Event: CoreShowChannel\r\nChannel: PJSIP/11-00000001\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 11\r\nConnectedLineNum: 16\r\nContext: rooms\r\nExten: 16\r\n"
        "Linkedid: call-A\r\nDuration: 00:00:42\r\n\r\n",
        "Event: CoreShowChannel\r\nChannel: PJSIP/16-00000002\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 16\r\nConnectedLineNum: 11\r\nContext: rooms\r\nExten: s\r\n"
        "Linkedid: call-A\r\nDuration: 00:00:42\r\n\r\n",
    ))
    summary = ami.summarize_calls(ami.channels_from_blocks(blocks), ROOMS_BY_EXT)
    calls = summary["calls"]
    check("calls: one internal call", len(calls) == 1)
    check("calls: detail Kitchen <-> Office", calls[0]["detail"] == "Kitchen ↔ Office")
    check("calls: state Talking", calls[0]["state"] == "Talking")
    check("calls: kind internal", calls[0]["kind"] == "internal")
    check("calls: by_ext peer for Kitchen is Office", summary["by_ext"].get("11", {}).get("peer") == "Office")
    check("calls: by_ext peer for Office is Kitchen", summary["by_ext"].get("16", {}).get("peer") == "Kitchen")


def test_calls_outside() -> None:
    blocks = ami.parse_ami_blocks(_coreshow(
        "Event: CoreShowChannel\r\nChannel: PJSIP/17-00000003\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 17\r\nConnectedLineNum: 14805551234\r\nContext: rooms\r\n"
        "Linkedid: call-B\r\nDuration: 00:01:05\r\n\r\n",
        "Event: CoreShowChannel\r\nChannel: PJSIP/trunk-00000004\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 14805551234\r\nConnectedLineNum: 17\r\nContext: from-trunk\r\n"
        "Linkedid: call-B\r\nDuration: 00:01:05\r\n\r\n",
    ))
    summary = ami.summarize_calls(ami.channels_from_blocks(blocks), ROOMS_BY_EXT)
    call = summary["calls"][0]
    check("calls: outside kind", call["kind"] == "outside")
    check("calls: outside detail names Garage + Outside",
          call["detail"].startswith("Garage ↔ Outside") and "14805551234" in call["detail"])
    check("calls: Garage peer is the external number",
          "14805551234" in (summary["by_ext"].get("17", {}).get("peer") or ""))


def test_calls_operator() -> None:
    blocks = ami.parse_ami_blocks(_coreshow(
        "Event: CoreShowChannel\r\nChannel: PJSIP/11-00000005\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 11\r\nContext: operator\r\nExten: s\r\nLinkedid: call-C\r\nDuration: 00:00:08\r\n\r\n",
    ))
    summary = ami.summarize_calls(ami.channels_from_blocks(blocks), ROOMS_BY_EXT)
    call = summary["calls"][0]
    check("calls: operator kind", call["kind"] == "operator")
    check("calls: operator detail Kitchen -> Operator", call["detail"] == "Kitchen → Operator")
    check("calls: Kitchen peer Operator", summary["by_ext"].get("11", {}).get("peer") == "Operator")


def test_calls_ringing() -> None:
    # Caller (Kitchen) up, callee (Office) ringing — two legs, one call.
    blocks = ami.parse_ami_blocks(_coreshow(
        "Event: CoreShowChannel\r\nChannel: PJSIP/11-00000006\r\nChannelStateDesc: Up\r\n"
        "CallerIDNum: 11\r\nConnectedLineNum: 16\r\nContext: rooms\r\nExten: 16\r\nLinkedid: call-D\r\nDuration: 00:00:03\r\n\r\n",
        "Event: CoreShowChannel\r\nChannel: PJSIP/16-00000007\r\nChannelStateDesc: Ringing\r\n"
        "CallerIDNum: 11\r\nConnectedLineNum: 11\r\nContext: rooms\r\nLinkedid: call-D\r\nDuration: 00:00:03\r\n\r\n",
    ))
    summary = ami.summarize_calls(ami.channels_from_blocks(blocks), ROOMS_BY_EXT)
    check("calls: ringing state", summary["calls"][0]["state"] == "Ringing")
    check("calls: ringing by_ext (callee)", summary["by_ext"].get("16", {}).get("state") == "Ringing")


def test_lone_leg_excluded() -> None:
    # A single test-ring (Playback) leg shows on the room card (by_ext) but is
    # NOT listed as an active call.
    blocks = ami.parse_ami_blocks(_coreshow(
        "Event: CoreShowChannel\r\nChannel: PJSIP/11-00000009\r\nChannelStateDesc: Ringing\r\n"
        "CallerIDNum: 11\r\nContext: \r\nLinkedid: ring-1\r\nDuration: 00:00:02\r\n\r\n",
    ))
    summary = ami.summarize_calls(ami.channels_from_blocks(blocks), ROOMS_BY_EXT)
    check("lone leg: not listed as an active call", summary["calls"] == [])
    check("lone leg: still shown on the room card", summary["by_ext"].get("11", {}).get("state") == "Ringing")


def test_ring_ext_guard() -> None:
    # The regex guard rejects a non-numeric ext before any AMI socket is opened.
    check("ring: rejects injection-y ext", ami.ring_extension("9;evil") is False)
    check("ring: rejects empty ext", ami.ring_extension("") is False)


def test_connect_hangup_guards() -> None:
    allowed = {"11", "12"}
    # connect_extensions only patches exts in the configured room set — a value
    # like "9911" must NOT be accepted (it could reach the trunk's _9. pattern).
    check("connect: rejects target not in room set", ami.connect_extensions("11", "9911", allowed) is False)
    check("connect: rejects source not in room set", ami.connect_extensions("99", "11", allowed) is False)
    check("connect: rejects injection-y ext", ami.connect_extensions("9;evil", "11", allowed) is False)
    check("connect: rejects empty to", ami.connect_extensions("11", "", allowed) is False)
    # hangup_channel rejects empty + CRLF (AMI-injection) channel strings.
    check("hangup: rejects empty channel", ami.hangup_channel("") is False)
    check("hangup: rejects CRLF channel", ami.hangup_channel("PJSIP/11\r\nAction: Command") is False)
    # originate_wakeup digit-guards the room ext before any socket.
    check("wakeup: originate rejects injection-y ext", ami.originate_wakeup("9;evil") is False)
    check("wakeup: originate rejects empty ext", ami.originate_wakeup("") is False)


def test_page_all_guard() -> None:
    # These all short-circuit on the _EXT_RE guard BEFORE any AMI socket: an
    # empty list has nothing to originate, and an injection-y / all-invalid list
    # is skipped entirely. No I/O happens, so the return is a pure False.
    check("page_all: empty list -> False (no I/O)", ami.page_all([]) is False)
    check("page_all: injection-y ext skipped -> False", ami.page_all(["9;evil"]) is False)
    check("page_all: CRLF ext skipped -> False", ami.page_all(["11\r\nAction: x"]) is False)
    check("page_all: all-invalid list -> False", ami.page_all(["", "abc", "1234567"]) is False)


def test_set_mwi_guard() -> None:
    # set_mwi validates the ext with _EXT_RE.fullmatch before any AMI socket, so
    # an empty or CRLF-bearing ext is rejected without touching the network.
    check("set_mwi: empty ext -> False", ami.set_mwi("", True) is False)
    check("set_mwi: CRLF ext -> False", ami.set_mwi("1\r\n2", True) is False)
    check("set_mwi: non-digit ext -> False", ami.set_mwi("9;evil", False) is False)
    check("set_mwi: over-long ext -> False", ami.set_mwi("1234567", True) is False)


def test_no_calls() -> None:
    summary = ami.summarize_calls([], ROOMS_BY_EXT)
    check("calls: empty -> no calls", summary["calls"] == [] and summary["by_ext"] == {})


def test_actions_complete() -> None:
    # The status bundle reads three list actions over one connection; the read may
    # only end once ALL three have emitted their own "...Complete" (matched by
    # ActionID), never on a spoofed field value or some other action's Complete.
    ids = {"A", "B", "C"}
    partial = (
        "Event: EndpointListComplete\r\nActionID: A\r\n\r\n"
        "Event: ContactListComplete\r\nActionID: B\r\n\r\n"
    ).encode()
    check("multi-term: not done until all three Complete", ami.actions_complete(partial, ids) is False)
    full = partial + b"Event: CoreShowChannelsComplete\r\nActionID: C\r\n\r\n"
    check("multi-term: done when all three Complete present", ami.actions_complete(full, ids) is True)
    # A field value ending in "Complete" (not an Event name) must not satisfy C.
    spoof = (
        "Event: CoreShowChannel\r\nActionID: C\r\nCallerIDName: Job Complete\r\n\r\n"
        "Event: EndpointListComplete\r\nActionID: A\r\n\r\n"
        "Event: ContactListComplete\r\nActionID: B\r\n\r\n"
    ).encode()
    check("multi-term: spoofed field 'Complete' does not satisfy C", ami.actions_complete(spoof, ids) is False)
    # A Complete for an ActionID we didn't ask for can't satisfy a wanted one.
    foreign = (
        "Event: EndpointListComplete\r\nActionID: A\r\n\r\n"
        "Event: ContactListComplete\r\nActionID: B\r\n\r\n"
        "Event: CoreShowChannelsComplete\r\nActionID: Z\r\n\r\n"
    ).encode()
    check("multi-term: foreign ActionID Complete is ignored", ami.actions_complete(foreign, ids) is False)
    # C's Complete event has begun to arrive but is not terminated yet.
    torn = partial + b"Event: CoreShowChannelsComplete\r\nActionID: C\r\n"
    check("multi-term: an unterminated Complete does not end the read",
          ami.actions_complete(torn, ids) is False)

    # ★ An ERROR as an action's first reply finishes it: that is how Asterisk
    # answers an empty contact or endpoint list, and nothing follows it. The live
    # bytes carry a bare LF inside the Message (the C string's own "\n").
    err_c = b"Response: Error\r\nActionID: C\r\nMessage: No Contacts found\n\r\n\r\n"
    check("multi-term: an error as C's first reply finishes C",
          ami.actions_complete(partial + err_c, ids) is True)
    check("multi-term: ...but not before its terminator arrives",
          ami.actions_complete(partial + err_c[:-4], ids) is False)
    # A mid-list error AFTER a Success listack does not: the Complete still follows
    # (ast_sip_create_ami_event's out-of-memory path).
    listack = b"Response: Success\r\nActionID: C\r\nEventList: start\r\nMessage: follows\r\n\r\n"
    oom = b"Response: Error\r\nActionID: C\r\nMessage: Unable create event for ContactList\r\n\r\n"
    check("multi-term: a mid-list error after the listack does not finish C",
          ami.actions_complete(partial + listack + oom, ids) is False)
    check("multi-term: ...its Complete still does",
          ami.actions_complete(partial + listack + oom
                               + b"Event: ContactListComplete\r\nActionID: C\r\n\r\n", ids) is True)
    # An untagged error (the login reply's shape) and a foreign one never count.
    check("multi-term: an untagged error does not finish C",
          ami.actions_complete(partial + b"Response: Error\r\nMessage: x\r\n\r\n", ids) is False)
    check("multi-term: a foreign ActionID's error does not finish C",
          ami.actions_complete(partial + b"Response: Error\r\nActionID: Z\r\nMessage: x\r\n\r\n",
                               ids) is False)


def test_status_bundle_parse() -> None:
    # get_status_bundle reads endpoints + contacts + channels over ONE socket.
    # The concatenated stream (each action keeps its own ack + events) must still
    # parse cleanly per event type — the parsers filter by Event, so merging them
    # is safe. (The socket wiring of _ami_actions mirrors the tested _ami_command.)
    combined = ENDPOINTS + CONTACTS + CHANNELS
    blocks = ami.parse_ami_blocks(combined)
    eps = ami.endpoints_from_blocks(blocks)
    cs = ami.contacts_from_blocks(blocks)
    chans = ami.channels_from_blocks(blocks)
    check("bundle: endpoints parsed from combined stream", [e["name"] for e in eps] == ["11", "14", "trunk"])
    check("bundle: contacts parsed from combined stream", set(cs) == {"11", "12", "13"})
    check("bundle: channels parsed from combined stream", [c["ext"] for c in chans] == ["11"])


class _FakeAMISocket:
    """A canned AMI peer for driving the _ami_actions socket loop without a real
    Asterisk: banner, then a response built from the ActionIDs the caller actually
    sent, then a read timeout. ``echo`` toggles whether the terminating events
    carry the ActionID (the load-bearing assumption); ``auth_ok`` the login."""

    def __init__(self, echo: bool = True, auth_ok: bool = True) -> None:
        self.echo, self.auth_ok, self.sent, self._n = echo, auth_ok, b"", 0

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        self._n += 1
        if self._n == 1:
            return b"Asterisk Call Manager/9.0.0\r\n\r\n"
        if self._n == 2:
            return self._response()
        import socket as _s
        raise _s.timeout()  # a real read would block here, then time out

    def _response(self) -> bytes:
        if not self.auth_ok:
            return b"Response: Error\r\nMessage: Authentication failed\r\n\r\n"
        import re
        ep, ct, ch = (re.findall(r"ActionID: (\S+)", self.sent.decode()) + ["", "", ""])[:3]
        def tag(a: str) -> str:
            return f"ActionID: {a}\r\n" if (self.echo and a) else ""
        return (
            "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
            f"Event: EndpointList\r\n{tag(ep)}ObjectName: 11\r\nDeviceState: Not in use\r\n\r\n"
            f"Event: EndpointListComplete\r\n{tag(ep)}ListItems: 1\r\n\r\n"
            f"Event: ContactList\r\n{tag(ct)}Endpoint: 11\r\nStatus: Reachable\r\nUri: sip:11@x\r\n\r\n"
            f"Event: ContactListComplete\r\n{tag(ct)}ListItems: 1\r\n\r\n"
            f"Event: CoreShowChannel\r\n{tag(ch)}Channel: PJSIP/11-1\r\nChannelStateDesc: Up\r\nLinkedid: c1\r\n\r\n"
            f"Event: CoreShowChannelsComplete\r\n{tag(ch)}ListItems: 1\r\n\r\n"
        ).encode()


def test_status_bundle_socket_loop() -> None:
    # Drive get_status_bundle()/_ami_actions end-to-end over a fake socket — the
    # one genuinely new branch (send ActionIDs, read until each action's tagged
    # Complete). Covers: happy path; the spec-says-impossible "ActionID not echoed"
    # case (must still parse correct data via the timeout, not hang/corrupt); and
    # an auth failure (must raise). Guards a future Asterisk that drops ActionID
    # echo from silently slowing the live board with no test signal.
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()

    def run(fake):
        ami.socket.create_connection = lambda *a, **k: fake
        try:
            return ami.get_status_bundle()
        finally:
            ami.socket.create_connection = orig_conn

    try:
        fake = _FakeAMISocket(echo=True)
        eps, cs, chans = run(fake)
        check("bundle e2e: endpoints parsed over the socket", [e["name"] for e in eps] == ["11"])
        check("bundle e2e: contacts parsed over the socket", set(cs) == {"11"})
        check("bundle e2e: channels parsed over the socket", [c["ext"] for c in chans] == ["11"])
        check("bundle e2e: three ActionIDs were actually sent", fake.sent.count(b"ActionID:") == 3)

        eps2, cs2, chans2 = run(_FakeAMISocket(echo=False))
        check("bundle e2e: no-echo still yields correct data (fail-safe latency, not bad data)",
              [e["name"] for e in eps2] == ["11"] and set(cs2) == {"11"} and [c["ext"] for c in chans2] == ["11"])

        raised = False
        try:
            run(_FakeAMISocket(auth_ok=False))
        except ami.AMIError:
            raised = True
        check("bundle e2e: auth failure raises AMIError", raised)
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_call_codec_summary() -> None:
    # summarize_calls surfaces a per-call codec from the legs' "codec" field: one
    # value across both legs = no transcode; two different values = a transcode
    # made visible (the whole point — proving a call is u-law end-to-end).
    rooms = {"11": "Kitchen"}
    clean = [
        {"channel": "PJSIP/11-1", "ext": "11", "state": "Up", "linkedid": "c1", "codec": "ulaw"},
        {"channel": "PJSIP/trunk-2", "ext": "trunk", "state": "Up", "linkedid": "c1",
         "codec": "ulaw", "connected": "6025551212"},
    ]
    out = ami.summarize_calls(clean, rooms)
    check("codec: clean u-law call shows a single codec", out["calls"][0]["codec"] == "ulaw")
    check("codec: by_ext carries the leg codec", out["by_ext"]["11"]["codec"] == "ulaw")
    transcode = [
        {"channel": "PJSIP/11-3", "ext": "11", "state": "Up", "linkedid": "c2", "codec": "g722"},
        {"channel": "PJSIP/trunk-4", "ext": "trunk", "state": "Up", "linkedid": "c2",
         "codec": "ulaw", "connected": "6025551212"},
    ]
    out2 = ami.summarize_calls(transcode, rooms)
    check("codec: a transcode shows both legs' codecs", out2["calls"][0]["codec"] == "g722/ulaw")


def test_codecs_for_channels_no_io() -> None:
    # No active channels -> empty map and NO AMI call (idle polls stay quiet).
    check("codec: no channels -> no AMI work", ami.codecs_for_channels([]) == {})


def test_get_channel_codec_guards() -> None:
    # Empty / CRLF-bearing channel rejected before any socket use (injection guard).
    check("codec: empty channel -> ''", ami.get_channel_codec("") == "")
    check("codec: CRLF channel -> ''", ami.get_channel_codec("PJSIP/11\r\nAction: Command") == "")


class _FakeGetvarSocket:
    """Canned AMI peer for the get_channel_codec / Getvar single-response path."""

    def __init__(self, value: str = "ulaw", auth_ok: bool = True) -> None:
        self.value, self.auth_ok, self.sent, self._n = value, auth_ok, b"", 0

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        self._n += 1
        if self._n == 1:
            return b"Asterisk Call Manager/9.0.0\r\n\r\n"
        if self._n == 2:
            if not self.auth_ok:
                return b"Response: Error\r\nMessage: Authentication failed\r\n\r\n"
            import re
            aid = (re.findall(r"ActionID: (\S+)", self.sent.decode()) or [""])[0]
            return (
                "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
                f"Response: Success\r\nActionID: {aid}\r\n"
                f"Variable: CHANNEL(audioreadformat)\r\nValue: {self.value}\r\n\r\n"
            ).encode()
        import socket as _s
        raise _s.timeout()


def test_get_channel_codec_reads_value() -> None:
    # The Getvar response's Value (the codec) is read back over the socket, and an
    # auth failure degrades to "" rather than raising into the status path.
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    try:
        ami.socket.create_connection = lambda *a, **k: _FakeGetvarSocket(value="ulaw")
        check("codec: Getvar Value parsed as the codec", ami.get_channel_codec("PJSIP/11-1") == "ulaw")
        ami.socket.create_connection = lambda *a, **k: _FakeGetvarSocket(auth_ok=False)
        check("codec: auth failure degrades to '' (no raise into status)", ami.get_channel_codec("PJSIP/11-1") == "")
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_device_state_guards() -> None:
    # A non-digit / CRLF-bearing ext is rejected before any socket use, so a bad
    # value can neither inject AMI lines nor open a connection.
    check("devstate: empty ext -> ''", ami.get_device_state("") == "")
    check("devstate: CRLF ext -> ''", ami.get_device_state("19\r\nAction: Logoff") == "")
    check("devstate: alpha ext -> ''", ami.get_device_state("trunk") == "")


def test_device_state_reads_value() -> None:
    # The channel-less Getvar of DEVICE_STATE(PJSIP/<ext>) round-trips the Value,
    # and an auth failure degrades to "" (fail open) instead of raising.
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    try:
        fake = _FakeGetvarSocket(value="INUSE")
        ami.socket.create_connection = lambda *a, **k: fake
        check("devstate: Getvar Value parsed as the state", ami.get_device_state("19") == "INUSE")
        check("devstate: queries DEVICE_STATE(PJSIP/<ext>)",
              b"Variable: DEVICE_STATE(PJSIP/19)" in fake.sent)
        check("devstate: Getvar is channel-less", b"Channel:" not in fake.sent)
        ami.socket.create_connection = lambda *a, **k: _FakeGetvarSocket(auth_ok=False)
        check("devstate: auth failure degrades to '' (fail open)", ami.get_device_state("19") == "")
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_device_busy() -> None:
    # The busy set is exactly "on (or being offered) a call" — where an announce
    # INVITE can't auto-answer and would ring the handset. Both the DEVICE_STATE()
    # spelling and the PJSIPShowEndpoints pretty spelling must count.
    for s in ("INUSE", "In use", "RINGING", "Ringing", "RINGINUSE", "Ring+Inuse",
              "BUSY", "ONHOLD", "On Hold"):
        check(f"busy: {s!r} is busy", ami.device_busy(s))
    # Idle, offline and unreadable states are NOT busy: an idle phone should
    # announce, and the guard must fail OPEN on unknown/unreachable/error ("").
    for s in ("NOT_INUSE", "Not in use", "UNAVAILABLE", "Unavailable",
              "UNKNOWN", "INVALID", ""):
        check(f"busy: {s!r} is not busy", not ami.device_busy(s))


def test_actions_responded() -> None:
    # The Getvar batch terminates when every action has a RESPONSE (Getvar emits
    # no ...Complete event), unlike the list-action ...Complete terminator.
    ids = {"A", "B"}
    part = b"Response: Success\r\nActionID: A\r\nValue: ulaw\r\n\r\n"
    check("responded: not done until all respond", ami.actions_responded(part, ids) is False)
    full = part + b"Response: Success\r\nActionID: B\r\nValue: g722\r\n\r\n"
    check("responded: done when every action responded", ami.actions_responded(full, ids) is True)
    # B's header has arrived and its Value has not: Asterisk writes them apart.
    header_only = part + b"Response: Success\r\nActionID: B\r\n"
    check("responded: a header without its terminator is not a response",
          ami.actions_responded(header_only, ids) is False)


# The live framing of a channel-less Getvar reply, captured 2026-09-22 on the
# production PBX: the ack header and the Variable/Value arrive in separate recv
# calls ~10 µs apart, because astman_start_ack() writes the header unterminated.
_LIVE_GETVAR_WRITES = (
    b"Response: Success\r\nActionID: {aid}\r\n",
    b"Variable: {var}\r\nValue: {val}\r\n\r\n",
)


def test_terminated_blocks() -> None:
    # Only blocks whose blank-line terminator has arrived count. The unterminated
    # tail is exactly the Getvar header that used to end the read early.
    head = b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
    partial = head + b"Response: Success\r\nActionID: X\r\n"
    blocks = ami.terminated_blocks(partial)
    check("terminated: the complete login ack counts", len(blocks) == 1)
    check("terminated: the unterminated header does not",
          all(b.get("actionid") != "X" for b in blocks))
    check("terminated: parse_ami_blocks DOES see the tail (why this exists)",
          any(b.get("actionid") == "X" for b in ami.parse_ami_blocks(partial)))
    whole = partial + b"Variable: DEVICE_STATE(PJSIP/19)\r\nValue: NOT_INUSE\r\n\r\n"
    got = [b for b in ami.terminated_blocks(whole) if b.get("actionid") == "X"]
    check("terminated: header and Value form ONE block once terminated",
          len(got) == 1 and got[0].get("value") == "NOT_INUSE")
    check("terminated: nothing terminated -> []",
          ami.terminated_blocks(b"Response: Success\r\nActionID: X\r\n") == [])
    check("terminated: empty -> []", ami.terminated_blocks(b"") == [])


class _FakeSplitGetvarSocket:
    """An AMI peer that writes a Getvar reply the way Asterisk does: the header
    in one recv, the Variable/Value in the NEXT one, then silence."""

    def __init__(self, var: str, value: str) -> None:
        self.var, self.value, self.sent, self._n, self._q = var, value, b"", 0, []

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        self._n += 1
        if self._n == 1:
            return b"Asterisk Call Manager/9.0.0\r\n"
        if self._n == 2:
            import re
            aid = (re.findall(r"ActionID: (\S+)", self.sent.decode()) or [""])[0]
            fields = {"aid": aid, "var": self.var, "val": self.value}
            self._q = [w.decode().format(**fields).encode() for w in _LIVE_GETVAR_WRITES]
            return (b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
                    + self._q.pop(0))
        if self._q:
            return self._q.pop(0)
        import socket as _s
        raise _s.timeout()


def test_a_getvar_reply_written_in_two_parts_is_read_whole() -> None:
    # ★ The 2026-09-22 defect: the read stopped on the header and DEVICE_STATE
    # came back "" on 28 of 29 announcements, so the pre-send guard never judged.
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    try:
        ami.socket.create_connection = lambda *a, **k: _FakeSplitGetvarSocket(
            "DEVICE_STATE(PJSIP/19)", "NOT_INUSE")
        check("split: DEVICE_STATE Value survives the two-write reply",
              ami.get_device_state("19") == "NOT_INUSE")
        ami.socket.create_connection = lambda *a, **k: _FakeSplitGetvarSocket(
            "DEVICE_STATE(PJSIP/20)", "UNAVAILABLE")
        check("split: an offline handset reads UNAVAILABLE, not ''",
              ami.get_device_state("20") == "UNAVAILABLE")
        ami.socket.create_connection = lambda *a, **k: _FakeSplitGetvarSocket(
            "CHANNEL(audioreadformat)", "ulaw")
        check("split: the channel codec Getvar survives it too",
              ami.get_channel_codec("PJSIP/11-1") == "ulaw")
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


class _FakeCodecBatchSocket:
    """Canned AMI peer for codecs_for_channels: banner, then ONE response per
    Getvar (mapping ActionID->codec by reading the channels actually sent)."""

    def __init__(self, codec_for: dict) -> None:
        self.codec_for, self.sent, self._n = codec_for, b"", 0

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        self._n += 1
        if self._n == 1:
            return b"Asterisk Call Manager/9.0.0\r\n\r\n"
        if self._n == 2:
            import re
            out = ["Response: Success\r\nMessage: Authentication accepted\r\n\r\n"]
            for m in re.finditer(
                r"Action: Getvar\r\nChannel: (\S+)\r\nVariable:[^\r]*\r\nActionID: (\S+)",
                self.sent.decode()):
                chan, aid = m.group(1), m.group(2)
                out.append(f"Response: Success\r\nActionID: {aid}\r\n"
                           f"Variable: CHANNEL(audioreadformat)\r\nValue: {self.codec_for.get(chan, 'ulaw')}\r\n\r\n")
            return "".join(out).encode()
        import socket as _s
        raise _s.timeout()


def test_codecs_for_channels_batched() -> None:
    # All active channels' codecs read over ONE login (one Getvar each, ActionID-
    # multiplexed) — not one connect/login/logoff per channel (the v0.9.4 churn).
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    try:
        chans = [{"channel": "PJSIP/11-1"}, {"channel": "PJSIP/16-2"}]
        fake = _FakeCodecBatchSocket({"PJSIP/11-1": "ulaw", "PJSIP/16-2": "g722"})
        ami.socket.create_connection = lambda *a, **k: fake
        out = ami.codecs_for_channels(chans)
        check("codec batch: each channel maps to its own codec",
              out == {"PJSIP/11-1": "ulaw", "PJSIP/16-2": "g722"})
        check("codec batch: ONE login for all channels (no per-channel churn)",
              fake.sent.count(b"Action: Login") == 1)
        check("codec batch: one Getvar per channel", fake.sent.count(b"Action: Getvar") == 2)
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_transfer_channel_guard() -> None:
    # transfer_channel mirrors connect_extensions' allow-list: the target MUST be a
    # configured room ext (else a Redirect could land on the trunk's _9. pattern),
    # and the channel is CRLF-rejected before any socket — all pure False, no I/O.
    allowed = {"11", "12", "13"}
    check("transfer: rejects target not in room set",
          ami.transfer_channel("PJSIP/11-1", "9911", allowed) is False)
    check("transfer: rejects injection-y target",
          ami.transfer_channel("PJSIP/11-1", "9;evil", allowed) is False)
    check("transfer: rejects empty target",
          ami.transfer_channel("PJSIP/11-1", "", allowed) is False)
    check("transfer: rejects empty channel",
          ami.transfer_channel("", "12", allowed) is False)
    check("transfer: rejects CRLF channel",
          ami.transfer_channel("PJSIP/11\r\nAction: Command", "12", allowed) is False)


class _FakeRedirectSocket:
    """Canned AMI peer for transfer_channel's single-response Redirect path."""

    def __init__(self, ok: bool = True) -> None:
        self.ok, self.sent, self._n = ok, b"", 0

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        self._n += 1
        if self._n == 1:
            return b"Asterisk Call Manager/9.0.0\r\n\r\n"
        if self._n == 2:
            import re
            aid = (re.findall(r"ActionID: (\S+)", self.sent.decode()) or [""])[0]
            status = "Success" if self.ok else "Error"
            return (
                "Response: Success\r\nMessage: Authentication accepted\r\n\r\n"
                f"Response: {status}\r\nActionID: {aid}\r\n\r\n"
            ).encode()
        import socket as _s
        raise _s.timeout()


def test_transfer_channel_redirect() -> None:
    # A valid transfer issues exactly one Redirect into [rooms] at the target ext
    # and returns True on Success; an Error response returns False (no exception).
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    allowed = {"11", "12"}
    try:
        fake = _FakeRedirectSocket(ok=True)
        ami.socket.create_connection = lambda *a, **k: fake
        ok = ami.transfer_channel("PJSIP/trunk-1", "12", allowed)
        check("transfer: Redirect Success -> True", ok is True)
        check("transfer: targets the [rooms] context", b"Context: rooms" in fake.sent)
        check("transfer: sends the chosen target ext", b"Exten: 12" in fake.sent)
        check("transfer: one Redirect action", fake.sent.count(b"Action: Redirect") == 1)
        ami.socket.create_connection = lambda *a, **k: _FakeRedirectSocket(ok=False)
        check("transfer: Redirect Error -> False",
              ami.transfer_channel("PJSIP/trunk-1", "12", allowed) is False)
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_peer_channels_by_ext() -> None:
    # peer_channels_by_ext maps each room ext to the OTHER leg's channel, grouped by
    # Linkedid — so the operator transfers the far party, not the room's own leg.
    two = [
        {"ext": "19", "channel": "PJSIP/19-1", "linkedid": "c1"},
        {"ext": "trunk", "channel": "PJSIP/trunk-2", "linkedid": "c1"},
    ]
    peers = ami.peer_channels_by_ext(two)
    check("peer: room ext maps to the far (trunk) leg", peers.get("19") == "PJSIP/trunk-2")
    check("peer: trunk leg maps back to the room leg", peers.get("trunk") == "PJSIP/19-1")
    # A lone leg (no peer in its call) yields no mapping — nothing to transfer.
    lone = [{"ext": "11", "channel": "PJSIP/11-1", "linkedid": "c9"}]
    check("peer: lone leg has no peer", ami.peer_channels_by_ext(lone) == {})
    # Two independent calls don't cross-link (grouping is per Linkedid).
    twocalls = [
        {"ext": "11", "channel": "PJSIP/11-1", "linkedid": "cA"},
        {"ext": "12", "channel": "PJSIP/12-1", "linkedid": "cA"},
        {"ext": "13", "channel": "PJSIP/13-1", "linkedid": "cB"},
        {"ext": "14", "channel": "PJSIP/14-1", "linkedid": "cB"},
    ]
    p2 = ami.peer_channels_by_ext(twocalls)
    check("peer: separate calls stay separate",
          p2.get("11") == "PJSIP/12-1" and p2.get("13") == "PJSIP/14-1")


def test_peer_channels_prefers_outside_and_answered() -> None:
    rooms = {"19": "Cordless", "20": "iPhone", "11": "Kitchen", "12": "Office", "13": "Den"}
    # Ring-group inbound: one trunk leg + a ringing leg per room, all one Linkedid.
    # Every room must transfer the OUTSIDE caller, regardless of channel-list order
    # (the bug took peers[0], which could be a sibling ringing handset).
    ring_group = [
        {"ext": "19", "channel": "PJSIP/19-a", "linkedid": "g1", "state": "Ringing"},
        {"ext": "20", "channel": "PJSIP/20-b", "linkedid": "g1", "state": "Ringing"},
        {"ext": "trunk", "channel": "PJSIP/trunk-c", "linkedid": "g1", "state": "Up"},
    ]
    rg = ami.peer_channels_by_ext(ring_group, rooms)
    check("peer: ring-group room 19 -> the outside (trunk) leg", rg.get("19") == "PJSIP/trunk-c")
    check("peer: ring-group room 20 -> the outside (trunk) leg", rg.get("20") == "PJSIP/trunk-c")
    # A same-ext duplicate sibling (transient mid-transfer) is never the peer.
    sibling = [
        {"ext": "19", "channel": "PJSIP/19-a", "linkedid": "s1", "state": "Up"},
        {"ext": "19", "channel": "PJSIP/19-b", "linkedid": "s1", "state": "Ringing"},
        {"ext": "trunk", "channel": "PJSIP/trunk-c", "linkedid": "s1", "state": "Up"},
    ]
    sb = ami.peer_channels_by_ext(sibling, rooms)
    check("peer: room never maps to its own sibling leg", sb.get("19") == "PJSIP/trunk-c")
    # No outside leg: prefer the ANSWERED (Up) peer over a still-ringing one.
    answered = [
        {"ext": "11", "channel": "PJSIP/11-a", "linkedid": "u1", "state": "Up"},
        {"ext": "12", "channel": "PJSIP/12-b", "linkedid": "u1", "state": "Up"},
        {"ext": "13", "channel": "PJSIP/13-c", "linkedid": "u1", "state": "Ringing"},
    ]
    an = ami.peer_channels_by_ext(answered, rooms)
    check("peer: prefers the answered leg over a ringing one", an.get("11") == "PJSIP/12-b")


def test_send_register_uses_an_action_the_ami_account_is_allowed_to_run() -> None:
    """The trunk auto-re-register must use an action our OWN manager.conf permits.

    v0.48.0 shipped `Action: Command` ("pjsip send register"). That could never
    have worked: switchboard-config grants the AMI account `command` in READ but
    deliberately withholds it from WRITE, and Command is authorised against the
    WRITE class — so every recovery kick would have been rejected "Permission
    denied", silently, on the ONLY path that recovers a dead outside line. The
    bug survived because nothing tied the chosen action to the granted classes.
    This test ties them together: capture the action we send, then check the
    class it needs against the write list the generator actually emits."""
    sent = {}

    def _fake(action_lines, timeout=4.0, single_response=False, action_id=""):
        sent["lines"] = list(action_lines)
        return [{"response": "success"}, {"response": "success", "actionid": action_id}]

    def _refused(action_lines, timeout=4.0, single_response=False, action_id=""):
        # The login's own untagged Success, then OUR reply: an error.
        return [{"response": "success", "message": "Authentication accepted"},
                {"response": "error", "actionid": action_id,
                 "message": "Unable to retrieve registration entry"}]

    real = ami._ami_command
    ami._ami_command = _fake
    try:
        ok = ami.send_register("trunk-reg")
        ami._ami_command = _refused
        refused = ami.send_register("trunk-reg")
    finally:
        ami._ami_command = real

    check("send_register: reports success", ok is True)
    check("send_register: a refused kick is NOT reported sent (the login's "
          "untagged Success does not count)", refused is False)
    action = next((l.split(":", 1)[1].strip() for l in sent["lines"]
                   if l.lower().startswith("action:")), "")
    check("send_register: uses the native PJSIPRegister action",
          action == "PJSIPRegister")
    check("send_register: does NOT use the Command CLI bridge", action != "Command")
    check("send_register: names the registration section",
          any(l.strip() == "Registration: trunk-reg" for l in sent["lines"]))

    # Now the coupling: what the action needs vs what the account it logs in
    # with is granted. PJSIPRegister is registered by
    # res_pjsip_outbound_registration with EVENT_FLAG_SYSTEM; Command needs the
    # `command` class.
    check("send_register: logs in with the status account",
          ami._ACTION_ACCOUNT["pjsipregister"] == ami.STATUS)
    granted = _granted_write_classes()
    check("manager.conf grants the status account `system` (what PJSIPRegister needs)",
          "system" in granted[ami.STATUS])
    check("no account holds `command`, so Command is unusable and send_register "
          "must not depend on it",
          all("command" not in classes for classes in granted.values()))


def _granted_write_classes() -> dict:
    """{account key: write classes} from the generated manager.conf, split the
    way Asterisk splits it: on "," with nothing trimmed (ast_instring)."""
    sbc_path = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "bin" / "switchboard-config"
    sbc = SourceFileLoader("sbc_for_ami_test", str(sbc_path)).load_module()
    mgr = sbc.render_manager({"call": "a", "status": "b"})
    by_user = {}
    user = None
    for line in mgr.splitlines():
        if line.startswith("[") and line.endswith("]"):
            user = line[1:-1]
        elif line.startswith("write =") and user:
            by_user[user] = set(line.split("=", 1)[1].strip().split(","))
    return {key: by_user[user] for key, (user, _) in sbc.AMI_ACCOUNTS.items()}


# The class each action is registered with in Asterisk 20.11.1; an account may
# run an action when its write mask shares any class with it (manager.c:7012).
_ACTION_CLASSES = {
    "originate": {"originate"},
    "getvar": {"call", "reporting"},
    "hangup": {"system", "call"},
    "redirect": {"call"},
    "pjsipshowendpoints": {"system"},
    "pjsipshowendpoint": {"system"},
    "pjsipshowcontacts": {"system"},
    "pjsipnotify": {"system"},
    "coreshowchannels": {"system", "reporting"},
    "pjsipshowregistrationsoutbound": {"system", "reporting"},
    "pjsipregister": {"system"},
    "reload": {"config", "system"},
}


def test_every_action_logs_in_with_an_account_that_may_run_it() -> None:
    granted = _granted_write_classes()
    check("ami: the action table and the class table name the same actions",
          set(ami._ACTION_ACCOUNT) == set(_ACTION_CLASSES))
    for action, account in ami._ACTION_ACCOUNT.items():
        check(f"ami: {action} runs as an account that holds its class",
              bool(granted[account] & _ACTION_CLASSES[action]))
    sent = {m.group(1).lower()
            for m in re.finditer(r'"Action: (\w+)"', AMI_PATH.read_text())}
    sent -= {"login", "logoff"}
    check("ami: every action the module sends is in the account table",
          sent <= set(ami._ACTION_ACCOUNT))


def test_no_account_is_a_shell() -> None:
    # With `system`, Originate may run System/Exec/AGI and Getvar may read
    # SHELL(); with `call` or `reporting` an account may Getvar at all.
    for account, classes in _granted_write_classes().items():
        check(f"ami: {account} does not hold both originate and system",
              not {"originate", "system"} <= classes)
        check(f"ami: {account} cannot both Getvar and reach SHELL()",
              not ("system" in classes and classes & {"call", "reporting"}))


def test_one_session_is_one_account() -> None:
    for actions in ([["Action: Originate"], ["Action: PJSIPShowContacts"]],
                    [["Action: Command"]],
                    [["Channel: x"]]):
        raised = False
        try:
            ami._account_for(actions)
        except ValueError:
            raised = True
        check(f"ami: refuses {actions!r}", raised)
    check("ami: the status bundle is one status session",
          ami._account_for([["Action: PJSIPShowEndpoints"], ["Action: PJSIPShowContacts"],
                            ["Action: CoreShowChannels"]]) == ami.STATUS)


def test_credentials_come_from_the_account_file() -> None:
    import os
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "call.env").write_text("AMI_CALL_USER=switchboard-call\nAMI_CALL_SECRET=c1\n")
    old = {k: os.environ.get(k) for k in ("AMI_CALL_ENV", "AMI_STATUS_ENV")}
    os.environ["AMI_CALL_ENV"] = str(d / "call.env")
    os.environ["AMI_STATUS_ENV"] = str(d / "missing.env")
    ami._creds_cache.clear()
    try:
        check("ami: call creds read from the call file",
              ami._creds(ami.CALL) == ("switchboard-call", "c1"))
        (d / "call.env").unlink()
        check("ami: a complete pair is cached (one read per process, not per poll)",
              ami._creds(ami.CALL) == ("switchboard-call", "c1"))
        raised = False
        try:
            ami._creds(ami.STATUS)
        except ami.AMIError:
            raised = True
        check("ami: a missing status file is 'not configured', not a crash", raised)
        check("ami: a miss is not cached", ami.STATUS not in ami._creds_cache)
        (d / "missing.env").write_text("AMI_STATUS_USER=switchboard-status\nAMI_STATUS_SECRET=s1\n")
        check("ami: and is retried on the next call",
              ami._creds(ami.STATUS) == ("switchboard-status", "s1"))
    finally:
        ami._creds_cache.clear()
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_send_register_rejects_a_bogus_section_name() -> None:
    calls = []

    def _fake(action_lines, timeout=4.0, single_response=False, action_id=""):
        calls.append(action_lines)
        return [{"response": "success"}]

    real = ami._ami_command
    ami._ami_command = _fake
    try:
        for bad in ("", "trunk reg", "trunk;reg", "a" * 65, "trunk\nAction: Command"):
            check(f"send_register: refuses {bad!r}", ami.send_register(bad) is False)
    finally:
        ami._ami_command = real
    check("send_register: never sent anything for a bogus name", calls == [])


def test_announce_originates_into_the_dialplan_not_bare_playback() -> None:
    """An announcement must enter the dialplan so it produces a QoS record.

    Originating to Application: Playback never enters the dialplan, so there is
    no `h` extension and switchboard-rtpqos is unreachable BY CONSTRUCTION. Two
    audit windows found 23 then 18 announce playbacks and zero QoS records --
    a clipped or undelivered announcement was indistinguishable from one that
    played in full, which is precisely the failure the cordless is prone to
    because its WiFi radio parks between calls."""
    sent = {}

    def _fake(action_lines, timeout=4.0, single_response=False, action_id=""):
        sent["lines"] = list(action_lines)
        return [{"response": "success", "actionid": action_id}]

    real = ami._ami_command
    ami._ami_command = _fake
    try:
        ok = ami.announce_to_ext("19", "/run/switchboard/announce/ann-19-abc123")
    finally:
        ami._ami_command = real

    check("announce: originate reported success", ok is True)
    lines = sent["lines"]
    joined = "\n".join(lines)
    check("announce: no longer uses a bare Application originate",
          not any(l.lower().startswith("application:") for l in lines))
    check("announce: targets the dialplan context",
          "Context: switchboard-announce-play" in lines)
    check("announce: enters at s,1", "Exten: s" in lines and "Priority: 1" in lines)
    check("announce: passes the clip as SW_ANN_FILE",
          "Variable: SW_ANN_FILE=/run/switchboard/announce/ann-19-abc123" in lines)
    # The auto-answer header is what makes it hands-free; losing it would turn
    # every announcement into a ringing call.
    check("announce: keeps the auto-answer Call-Info header",
          "answer-after=0" in joined)


def test_announce_clip_path_is_charset_guarded() -> None:
    """The clip path now travels as a dialplan variable, so it must not be able
    to carry an expansion, an extra Playback argument, or an AMI header break."""
    called = {"n": 0}

    def _fake(action_lines, timeout=4.0, single_response=False, action_id=""):
        called["n"] += 1
        return [{"response": "success", "actionid": action_id}]

    real = ami._ami_command
    ami._ami_command = _fake
    try:
        for bad, why in (
            ("/run/x/${SHELL(id)}", "dialplan expansion"),
            ("/run/x/a,Hangup", "extra Playback argument"),
            ("/run/x/a\r\nAction: Command", "AMI header injection"),
            ("/run/x/a}b{c", "brace"),
            ("", "empty"),
        ):
            check(f"announce: rejects {why}",
                  ami.announce_to_ext("19", bad) is False)
        check("announce: rejected inputs never reached AMI", called["n"] == 0)
        # ...and the legitimate generated shape still passes.
        check("announce: accepts the real ann-<ext>-<hex> shape",
              ami.announce_to_ext("19", "/run/switchboard/announce/ann-19-"
                                        + "0123456789abcdef" * 2) is True)
    finally:
        ami._ami_command = real


def test_device_unreachable_classifies_a_contactless_endpoint() -> None:
    """An endpoint with no contact must be recognised BEFORE an Originate.

    An Originate to such an endpoint cannot create a channel -- Asterisk logs
    `ast_sip_create_dialog_uac: Endpoint 'N': Could not create dialog to invalid
    URI 'N'` and stops. No channel means no dialplan, so no SW_STAGE, no rtpqos
    and no ledger row: three such attempts in one audit window left an ERROR
    line as their only trace."""
    for s in ("UNAVAILABLE", "Unavailable", "unavailable", "INVALID", "UNKNOWN"):
        check(f"unreachable: {s!r} has no contact", ami.device_unreachable(s) is True)
    for s in ("NOT_INUSE", "Not in use", "INUSE", "RINGINUSE", "Ringing"):
        check(f"unreachable: {s!r} is a live endpoint",
              ami.device_unreachable(s) is False)
    # Fails OPEN, exactly like the busy guard: a failed state read must never
    # silence an alarm.
    check("unreachable: an empty state is NOT treated as unreachable",
          ami.device_unreachable("") is False)
    check("unreachable: None is NOT treated as unreachable",
          ami.device_unreachable(None) is False)
    # The two guards must not overlap -- a busy phone is reachable.
    check("unreachable: busy and unreachable are disjoint",
          not (ami.device_busy("INUSE") and ami.device_unreachable("INUSE")))


def test_device_state_unjudged_separates_no_from_dont_know() -> None:
    """★ 2026-09-15. Both guards above fail open on purpose, and that made "the
    guard said no" and "the guard could not tell" look identical from outside:
    both simply proceed. Live at 01:42:12Z, 8.4 s after an add-on restart,
    get_device_state() returned "" because AMI was not answering yet, the
    unreachable guard written for that very window passed, and the Originate
    went to an endpoint that had not re-registered.

    This predicate does not change what happens. It gives the caller something
    true to record before it proceeds."""
    check("unjudged: an unread state is not an answer",
          ami.device_state_unjudged("") is True)
    check("unjudged: None is not an answer either",
          ami.device_state_unjudged(None) is True)
    # A spelling nothing classifies is exactly as much of an answer as none.
    check("unjudged: an unrecognised state is not an answer",
          ami.device_state_unjudged("SOMETHING_NEW") is True)
    # ...and every state Asterisk actually uses IS one, in both spellings.
    for s in ("NOT_INUSE", "Not in use", "INUSE", "In use", "RINGING",
              "RINGINUSE", "Ring+Inuse", "BUSY", "ONHOLD", "UNAVAILABLE",
              "Unavailable", "INVALID", "UNKNOWN"):
        check(f"unjudged: {s!r} is a state the guard can judge",
              ami.device_state_unjudged(s) is False)
    # The three predicates classify the SAME string, so exactly one of
    # busy/unreachable/idle must own each judgeable state.
    for s in ("NOT_INUSE", "INUSE", "UNAVAILABLE"):
        answers = [ami.device_busy(s), ami.device_unreachable(s),
                   not ami.device_state_unjudged(s)]
        check(f"unjudged: {s!r} is classified exactly once",
              sum(1 for a in answers[:2] if a) <= 1 and answers[2])


def test_device_idle_is_the_only_positive_green_light() -> None:
    """★ v0.105.0 — THE PREDICATE THE RETRY GATES ON, and the one that fails CLOSED.

    device_busy() and device_unreachable() fail open, deliberately: refusing to
    announce because the state could not be read would silence an alarm. A REPLAY
    asks the opposite question, where "we could not ask" must mean no — a duplicate
    announcement in a quiet house is worse than one more silent minute, and the
    fail-open read is exactly what sent an announcement into a void on 2026-09-15.

    It lives here, beside _IDLE_DEVICE_STATES, rather than being hand-rolled in the
    scheduler: three predicates already classify the same string through
    _norm_device_state, and a fourth private copy is how one of them starts
    disagreeing with the others about what "Ring+Inuse" is."""
    for s in ("NOT_INUSE", "Not in use", "not in use", "not_inuse"):
        check(f"idle: {s!r} is the green light", ami.device_idle(s) is True)
    for s in ("", None, "INUSE", "In use", "RINGING", "Ringing", "RINGINUSE",
              "Ring+Inuse", "BUSY", "ONHOLD", "On hold", "UNAVAILABLE",
              "Unavailable", "INVALID", "UNKNOWN", "SOMETHING_NEW"):
        check(f"idle: {s!r} is NOT a green light", ami.device_idle(s) is False)
    # ...and the unjudged predicate reads through it rather than keeping its own
    # copy of the idle set, so the two can never disagree about a spelling.
    for s in ("NOT_INUSE", "Not in use"):
        check(f"idle: {s!r} is a state the announce guard can also judge",
              ami.device_state_unjudged(s) is False)
    src = AMI_PATH.read_text()
    body = src[src.index("def device_state_unjudged("):src.index("def get_device_state(")]
    check("idle: device_state_unjudged asks device_idle rather than the set",
          "device_idle(state)" in body and "_IDLE_DEVICE_STATES" not in body)


def test_no_ha_client_path_double_prefixes_api() -> None:
    """Every _request() path must start at "/services" or "/states", never "/api".

    _request prepends a base that ALREADY ends in "/api"
    (http://supervisor/core/api), so a path of "/api/services/..." becomes
    ".../core/api/api/services/..." -> 404. This shipped once: converse() was
    written against the raw REST convention (http://<ha>:8123/api/services/...),
    which is what a host-side test or a curl from a laptop uses. Both passed. The
    call 404'd on EVERY request from inside the add-on container -- the only place
    that actually matters -- so the phone assistant answered nothing at all.

    A per-call assertion could not catch this, because the assertion just repeats
    whichever string the author chose. The invariant is CONSISTENCY ACROSS CALLS,
    so this test reads them all out of the source and checks them as a set."""
    src = (AMI_PATH.parent / "ha_client.py").read_text()
    # Every literal first argument to a _request(...) call.
    paths = re.findall(r'_request\(\s*"[A-Z]+",\s*(?:\n\s*)?f?"([^"]*)"', src)
    check("ha_client: found the _request call sites", len(paths) >= 10)
    offenders = [p for p in paths if p.startswith("/api")]
    check(f"ha_client: no path double-prefixes /api (found {offenders})", not offenders)
    # And the positive form: they all start at a real HA API collection.
    known = ("/", "/template", "/states", "/services", "/config", "/calendars", "/history")
    bad = [p for p in paths if not p.startswith(known)]
    check(f"ha_client: every path starts at a known collection (bad={bad})", not bad)


def test_converse_is_local_and_parses_the_spoken_reply() -> None:
    """The phone->assistant path must reach HA's LOCAL agent and return speech.

    The whole reason this exists is that the line has to work when the internet
    does not, so the default agent must be Home Assistant's built-in intent
    matcher -- never a cloud agent, however much better it phrases things.

    It is deliberately not routed through call_service(), which guards a domain
    allow-list and returns only a bool; widening that allow-list to get at the
    service response would weaken a safety guard for an unrelated reason."""
    import json as _json
    from importlib.machinery import SourceFileLoader as _SFL
    hc = _SFL("sb_ha_client",
              str(AMI_PATH.parent / "ha_client.py")).load_module()
    calls = []

    def _fake_request(method, path, body=None):
        calls.append((method, path, body))
        return 200, _json.dumps({"service_response": {"response": {
            "response_type": "action_done",
            "speech": {"plain": {"speech": "Turned on the kitchen light."}}}}})

    real = hc._request
    hc._request = _fake_request
    try:
        speech, kind = hc.converse("turn on the kitchen light")
    finally:
        hc._request = real

    check("converse: returns the sentence to speak",
          speech == "Turned on the kitchen light.")
    check("converse: returns the response type", kind == "action_done")
    method, path, body = calls[0]
    check("converse: asks for the service RESPONSE, not just an ack",
          "return_response=true" in path)
    check("converse: defaults to the LOCAL built-in agent, not a cloud one",
          body["agent_id"] == "conversation.home_assistant"
          and "cloud" not in body["agent_id"])
    check("converse: sends the caller's words", body["text"] == "turn on the kitchen light")

    # HA unreachable -> (None, None) so the caller can apologise out loud
    # rather than leave the line silent.
    hc._request = lambda *a, **k: (None, None)
    try:
        check("converse: HA unreachable degrades to (None, None)",
              hc.converse("anything") == (None, None))
    finally:
        hc._request = real

    # A non-JSON body must not raise into the AGI.
    hc._request = lambda *a, **k: (200, "<html>not json</html>")
    try:
        check("converse: an unparseable reply degrades, it does not raise",
              hc.converse("anything") == (None, None))
    finally:
        hc._request = real

    # Empty input never reaches HA at all.
    hc._request = _fake_request
    calls.clear()
    try:
        check("converse: blank input is not sent to HA",
              hc.converse("   ") == (None, None) and calls == [])
    finally:
        hc._request = real



# --------------------------------------------------------------------------- #
# ★ A LIST THAT ASTERISK ANSWERS WITH AN ERROR (2026-09-22). The live bytes, write
# by write, from Asterisk 20.11.1; `timeouts` counts how often the read loop had to
# fall through to its socket timeout — a read that stopped on the right block
# never reaches one.
# --------------------------------------------------------------------------- #
class _ScriptedAMISocket:
    """An AMI peer that answers with a SCRIPT of writes, one per recv(), built
    from what the caller actually sent (so ActionIDs are echoed faithfully), then
    raises socket.timeout — and counts every one it raises."""

    def __init__(self, script) -> None:
        self.script, self.sent, self._q, self.timeouts = script, b"", None, 0

    def settimeout(self, _t) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> bool:
        return False

    def close(self) -> None:
        pass

    def ids(self) -> list:
        return re.findall(r"ActionID: (\S+)", self.sent.decode())

    def recv(self, _n: int) -> bytes:
        if self._q is None:
            self._q = [b"Asterisk Call Manager/9.0.0\r\n"]      # manager.c: ONE CRLF
            return self._q.pop(0)
        if not self._q and self.script is not None:
            self._q, self.script = [b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n"] + [
                w.encode() for w in self.script(self.ids())], None
        if self._q:
            return self._q.pop(0)
        self.timeouts += 1
        import socket as _s
        raise _s.timeout()


def _with_socket(fake, fn):
    orig_conn = ami.socket.create_connection
    _seed_ami_creds()
    ami.socket.create_connection = lambda *a, **k: fake
    try:
        return fn()
    finally:
        ami.socket.create_connection = orig_conn
        ami._creds_cache.clear()


def test_a_status_poll_with_no_phone_registered_does_not_stall() -> None:
    def script(ids):
        ep, ct, ch = ids[:3]
        return [
            f"Response: Success\r\nActionID: {ep}\r\nEventList: start\r\nMessage: A listing of Endpoints follows\r\n\r\n",
            f"Event: EndpointList\r\nActionID: {ep}\r\nObjectName: 11\r\nDeviceState: Unavailable\r\n\r\n",
            f"Event: EndpointListComplete\r\nActionID: {ep}\r\nEventList: Complete\r\nListItems: 1\r\n",
            "\r\n",
            f"Response: Error\r\nActionID: {ct}\r\nMessage: No Contacts found\n\r\n\r\n",
            f"Response: Success\r\nActionID: {ch}\r\nEventList: start\r\nMessage: Channels will follow\r\n\r\n"
            f"Event: CoreShowChannelsComplete\r\nActionID: {ch}\r\nEventList: Complete\r\nListItems: 0\r\n\r\n",
        ]
    fake = _ScriptedAMISocket(script)
    eps, cs, chans = _with_socket(fake, ami.get_status_bundle)
    check("no contacts: the poll ends without waiting out its timeout", fake.timeouts == 0)
    check("no contacts: endpoints still parsed", [e["name"] for e in eps] == ["11"])
    check("no contacts: no contacts, no channels", cs == {} and chans == [])


def test_an_empty_endpoint_list_does_not_stall() -> None:
    fake = _ScriptedAMISocket(lambda ids: [
        f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: No endpoints found\n\r\n\r\n"])
    eps = _with_socket(fake, ami.get_endpoints)
    check("no endpoints: [] without waiting out the timeout", eps == [] and fake.timeouts == 0)
    check("no endpoints: the list read is ActionID-tagged", len(fake.ids()) == 1)


def test_the_trunk_registration_read_waits_for_its_whole_complete() -> None:
    # The Complete is written in two pieces (list_complete_start, then the
    # Registered/NotRegistered tail); the read must end on the terminated block.
    def script(ids):
        r = ids[0]
        return [
            f"Response: Success\r\nActionID: {r}\r\nEventList: start\r\nMessage: Following are Events for each Outbound registration\r\n\r\n",
            f"Event: OutboundRegistrationDetail\r\nActionID: {r}\r\nObjectName: trunk-reg\r\nStatus: Registered\r\nNextReg: 60\r\n\r\n",
            f"Event: AuthDetail\r\nActionID: {r}\r\nObjectName: trunk-auth\r\nAuthType: userpass\r\n\r\n",
            f"Event: OutboundRegistrationDetailComplete\r\nActionID: {r}\r\nEventList: Complete\r\nListItems: 1\r\n",
            "Registered: 1\r\nNotRegistered: 0\r\n\r\n",
        ]
    fake = _ScriptedAMISocket(script)
    regs = _with_socket(fake, ami.get_registrations_or_none)
    check("registrations: parsed", regs == {"trunk-reg": {"status": "Registered", "server_uri": "",
                                                          "next_reg": "60"}})
    check("registrations: no timeout", fake.timeouts == 0)
    check("registrations: the auth object is never carried", "trunk-auth" not in (regs or {}))
    # The read must not end on the torn Complete: every scripted write is consumed.
    check("registrations: waited for the Complete's own terminator", fake._q == [])


def test_an_ami_that_cannot_answer_about_the_trunk_is_not_no_trunk() -> None:
    """★ {} means "AMI answered: there is no outbound registration". An ERROR is
    Asterisk saying it cannot answer — the action is not registered yet in the
    seconds after a restart, the module is not running, it is shutting down. The
    trunk watchdog publishes 'unknown' for {}, so reading a refusal as {} blanked
    the outside line on every restart."""
    for msg in ("Invalid/unknown command: PJSIPShowRegistrationsOutbound",
                "Asterisk is shutting down", "Permission denied"):
        fake = _ScriptedAMISocket(lambda ids, m=msg: [
            f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: {m}\r\n\r\n"])
        check(f"trunk: {msg[:24]!r} -> None (could not answer)",
              _with_socket(fake, ami.get_registrations_or_none) is None
              and fake.timeouts == 0)
    # ...while a genuine empty list stays {}: listack, no events, Complete.
    fake = _ScriptedAMISocket(lambda ids: [
        f"Response: Success\r\nActionID: {ids[0]}\r\nEventList: start\r\nMessage: follows\r\n\r\n",
        f"Event: OutboundRegistrationDetailComplete\r\nActionID: {ids[0]}\r\n"
        f"EventList: Complete\r\nListItems: 0\r\nRegistered: 0\r\nNotRegistered: 0\r\n\r\n"])
    check("trunk: a real empty list is {} (no trunk configured)",
          _with_socket(fake, ami.get_registrations_or_none) == {})


def _endpoint_detail(*events, end=True):
    """The script of a PJSIPShowEndpoint answer: `events` as (name, fields) after
    the EndpointDetail, and the Complete unless `end` is false."""
    def script(ids):
        tag = f"ActionID: {ids[0]}\r\n"
        return [f"Response: Success\r\n{tag}EventList: start\r\nMessage: Following are Events "
                "for each object associated with the Endpoint\r\n\r\n",
                f"Event: EndpointDetail\r\n{tag}ObjectType: endpoint\r\nObjectName: trunk\r\n\r\n",
                *(f"Event: {name}\r\n{tag}{fields}\r\n\r\n" for name, fields in events),
                *([f"Event: EndpointDetailComplete\r\n{tag}EventList: Complete\r\n"
                   f"ListItems: {len(events) + 1}\r\n\r\n"] if end else [])]
    return script


def test_a_call_is_matched_only_while_its_identify_is_loaded() -> None:
    """Asterisk drops an identify whose host name it cannot look up, and lists the
    endpoint without it: a whole answer with none is "no", and anything less than
    a whole answer is not."""
    auth = ("AuthDetail", "ObjectType: auth\r\nObjectName: trunk-auth")
    aor = ("AorDetail", "ObjectType: aor\r\nObjectName: trunk-aor")
    ident = ("IdentifyDetail", "ObjectType: identify\r\nObjectName: trunk-identify\r\n"
                               "Match: 198.51.100.7/255.255.255.255\r\nEndpoint: trunk\r\n"
                               "EndpointName: trunk")
    for name, script, want in (
            ("loaded", _endpoint_detail(auth, aor, ident), True),
            ("dropped", _endpoint_detail(auth, aor), False),
            ("cut short", _endpoint_detail(auth, aor, end=False), None),
            ("cut short after it", _endpoint_detail(auth, ident, end=False), True),
            ("no answer at all", lambda ids: [], None),
            ("no such endpoint", lambda ids: [
                f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: Unable to retrieve "
                "endpoint trunk\r\n\r\n"], None),
            # Sent after the list has begun, and the list is ended all the same.
            ("an error within a whole list", lambda ids: [
                *_endpoint_detail(auth, end=False)(ids),
                f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: Unable to format "
                "endpoint trunk\r\n\r\n", _endpoint_detail()(ids)[-1]], None),
            ("refused", lambda ids: [
                f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: Permission denied\r\n\r\n"],
             None)):
        fake = _ScriptedAMISocket(script)
        got = _with_socket(fake, ami.calls_matched)
        check(f"calls matched, {name}: {want} ({got})", got is want)
        check(f"calls matched, {name}: asks for the outside line's endpoint, as status",
              b"Action: PJSIPShowEndpoint\r\nEndpoint: trunk\r\n" in fake.sent)
    def _down():
        raise ConnectionRefusedError
    real = ami._ami_actions
    try:
        ami._ami_actions = lambda *a, **k: _down()
        check("calls matched, AMI down: not read", ami.calls_matched() is None)
        asked = []
        ami._ami_actions = lambda actions, timeout=2.5: asked.append(timeout) or []
        for bad in ("trunk\r\nAction: Originate", "a b", "", None):
            check(f"calls matched: {bad!r} is not asked", ami.calls_matched(bad) is None)
        check("calls matched: nothing was sent for those", asked == [])
        ami.calls_matched()
        check("calls matched: the watchdog's 4 s, not the status poll's", asked == [4.0])
    finally:
        ami._ami_actions = real


def test_the_reload_is_of_the_one_module_and_true_only_when_done() -> None:
    for name, answer, want in (
            ("done", "Response: Success\r\n{}Message: Module Reloaded\r\n\r\n", True),
            ("another one is running", "Response: Error\r\n{}Message: A reload is in progress"
             "\r\n\r\n", False),
            ("no such module", "Response: Error\r\n{}Message: No such module\r\n\r\n", False),
            ("another action's success", "Response: Success\r\nActionID: x\r\n\r\n", False),
            ("no answer in time", "", False)):
        fake = _ScriptedAMISocket(
            lambda ids, a=answer: [a.format(f"ActionID: {ids[0]}\r\n")] if a else [])
        got = _with_socket(fake, ami.reload_identifies)
        sent = fake.sent
        check(f"reload, {name}: {want} ({got})", got is want)
        check(f"reload, {name}: the one module, never all of them",
              sent.count(b"Action: Reload\r\n") == 1
              and b"Action: Reload\r\nModule: res_pjsip_endpoint_identifier_ip.so\r\n" in sent)
    real = ami._ami_command
    def _refused(*a, **k):
        raise ami.AMIError("authentication failed")
    ami._ami_command = _refused
    try:
        check("reload, AMI down: not done", ami.reload_identifies() is False)
    finally:
        ami._ami_command = real


def test_the_single_list_reads_keep_their_own_timeout() -> None:
    """Both go through the batch reader now; the 4 s budget is the scheduler's and
    the watchdog's, not the 2.5 s status-poll one."""
    seen = []
    real = ami._ami_actions
    ami._ami_actions = lambda actions, timeout=2.5: seen.append((actions, timeout)) or []
    try:
        ami.get_endpoints()
        ami.get_registrations_or_none()
    finally:
        ami._ami_actions = real
    check("timeouts: one action each, both at 4.0 s",
          [t for _a, t in seen] == [4.0, 4.0] and all(len(a) == 1 for a, _t in seen))
    check("timeouts: the endpoints and registrations actions",
          [a[0][0] for a, _t in seen]
          == ["Action: PJSIPShowEndpoints", "Action: PJSIPShowRegistrationsOutbound"])


def test_every_login_turns_unsolicited_events_off() -> None:
    fake = _ScriptedAMISocket(lambda ids: [
        f"Response: Success\r\nActionID: {ids[0]}\r\nVariable: DEVICE_STATE(PJSIP/19)\r\nValue: NOT_INUSE\r\n\r\n"])
    _with_socket(fake, lambda: ami.get_device_state("19"))
    check("events off: single-response login", b"Events: off" in fake.sent)
    fake = _ScriptedAMISocket(lambda ids: [
        f"Response: Error\r\nActionID: {ids[0]}\r\nMessage: No endpoints found\n\r\n\r\n"])
    _with_socket(fake, ami.get_endpoints)
    check("events off: list-batch login", b"Events: off" in fake.sent)
    fake = _ScriptedAMISocket(lambda ids: [
        f"Response: Success\r\nActionID: {ids[0]}\r\nVariable: CHANNEL(audioreadformat)\r\nValue: ulaw\r\n\r\n"])
    out = _with_socket(fake, lambda: ami.codecs_for_channels([{"channel": "PJSIP/11-1"}]))
    check("events off: codec-batch login", b"Events: off" in fake.sent and out == {"PJSIP/11-1": "ulaw"})


def test_a_list_action_cannot_go_through_the_single_response_reader() -> None:
    calls = []
    orig = ami.socket.create_connection
    ami.socket.create_connection = lambda *a, **k: calls.append(a)
    try:
        raised = False
        try:
            ami._ami_command(["Action: PJSIPShowContacts"])
        except ValueError:
            raised = True
    finally:
        ami.socket.create_connection = orig
    check("single-response only: list mode is refused", raised)
    check("single-response only: before any connection", calls == [])


class _DeniedAMISocket(_FakeAMISocket):
    """Logs in, then refuses every tagged action for want of a class, the way
    Asterisk answers an action the account's write mask does not cover."""

    def _response(self) -> bytes:
        ids = re.findall(r"ActionID: (\S+)", self.sent.decode())
        return ("Response: Success\r\nMessage: Authentication accepted\r\n\r\n" + "".join(
            f"Response: Error\r\nActionID: {a}\r\nMessage: Permission denied\r\n\r\n"
            for a in ids)).encode()


def test_each_session_logs_in_as_its_own_account() -> None:
    fake = _FakeAMISocket()
    _with_socket(fake, ami.get_status_bundle)
    check("login: the status poll logs in as the status account",
          b"Username: switchboard-status\r\n" in fake.sent
          and b"switchboard-call" not in fake.sent)
    fake = _FakeAMISocket()
    _with_socket(fake, lambda: ami.ring_extension("11"))
    check("login: a test ring logs in as the call account",
          b"Username: switchboard-call\r\n" in fake.sent
          and b"switchboard-status" not in fake.sent)


def test_a_refused_action_is_an_error_not_an_empty_answer() -> None:
    # Before the split a refusal could not happen; after it, an action sent with
    # the wrong account would read as "no phones, no calls" on the board.
    for name, fn in (("status bundle", ami.get_status_bundle),
                     ("originate", lambda: ami.ring_extension("11"))):
        raised = False
        try:
            _with_socket(_DeniedAMISocket(), fn)
        except ami.AMIError as exc:
            raised = "permission denied" in str(exc)
        check(f"denied: {name} raises AMIError('permission denied ...')", raised)


def test_hangup_and_redirect_take_only_real_channel_names() -> None:
    # Asterisk skips leading blanks in a header value, then reads "/.../" as a
    # pattern: " /./" or "\t/./" would hang up every call in the house.
    calls = []
    real = ami._ami_command
    ami._ami_command = lambda *a, **k: calls.append(a) or []
    try:
        for bad in (" /./", "\t/./", "\x0b/x/", "/PJSIP/.*/", "", "PJSIP/11\r\nAction: Command",
                    "11-0001", " PJSIP/11-1", "PJSIP/", "PJSIP/" + "x" * 201):
            check(f"channel guard: hangup refuses {bad!r}", ami.hangup_channel(bad) is False)
            check(f"channel guard: redirect refuses {bad!r}",
                  ami.transfer_channel(bad, "11", ["11"]) is False)
        check("channel guard: nothing reached AMI", calls == [])
        for good in ("PJSIP/19-0000001a", "Local/41@rooms-00000002;1", "PJSIP/trunk-00000003"):
            ami.hangup_channel(good)
        check("channel guard: real channel names still go through", len(calls) == 3)
    finally:
        ami._ami_command = real


def test_the_codec_read_logs_in_as_the_call_account() -> None:
    # Getvar is a call-class action; with the status account every read would be
    # refused and the codec column would go blank without an error.
    fake = _FakeAMISocket()
    _with_socket(fake, lambda: ami.codecs_for_channels([{"channel": "PJSIP/11-1"}]))
    check("codecs: logs in as switchboard-call",
          b"Username: switchboard-call\r\n" in fake.sent and b"switchboard-status" not in fake.sent)


# --------------------------------------------------------------------------- #
# v0.130.0 — the dashboard names the CONFIGURED wake-up dial code.
#
# The empty "Wake-up calls" list said "dial 42" whatever the options said. It
# now names the code the dialplan answers (app.wakeup_dial_code, served as
# /api/status `wakeup_code`), and no code when the dialplan answers none.
# --------------------------------------------------------------------------- #
_ROOT = Path(__file__).resolve().parents[1]
_SHARE = _ROOT / "rootfs" / "usr" / "share" / "switchboard"
_SBC_PATH = _ROOT / "rootfs" / "usr" / "bin" / "switchboard-config"
_loaded: dict = {}


def _load_private(name: str, path: Path, dirs=()):
    """Load a shipped script by path under a private module name, once, and
    leave sys.path and the bare-name module cache as they were before."""
    import sys
    if name in _loaded:
        return _loaded[name]
    saved_path, saved_mods = list(sys.path), set(sys.modules)
    try:
        for d in dirs:
            sys.path.insert(0, str(d))
        mod = SourceFileLoader(name, str(path)).load_module()
    finally:
        sys.path[:] = saved_path
        for k in set(sys.modules) - saved_mods - {name}:
            del sys.modules[k]
    _loaded[name] = mod
    return mod


def _app():
    return _load_private("switchboard_app_webui_tests", _SHARE / "webui" / "app.py",
                         (_SHARE / "webui", _SHARE / "wakeup"))


def _sbc():
    return _load_private("switchboard_config_webui_tests", _SBC_PATH)


def _dialplan_wakeup_code(opts: dict) -> str:
    """The wake-up code switchboard-config emits for these options, the way its
    main() feeds render_extensions (rooms through valid_rooms first), or ""."""
    sbc = _sbc()
    real_log = sbc.log
    sbc.log = lambda *_a, **_k: None
    try:
        rendered = dict(opts, rooms=sbc.valid_rooms(opts.get("rooms") or [],
                                                     sbc.emergency_exts(opts)))
        conf = sbc.render_extensions(rendered)
    finally:
        sbc.log = real_log
    found = re.findall(r"^exten = (\S+),1,NoOp\(Wake-up call\)$", conf, re.M)
    assert len(found) <= 1, found
    return found[0] if found else ""


_ROOMS = [{"ext": "71", "name": "Family Room", "secret": "s1"},
          {"ext": "72", "name": "Kitchen", "secret": "s2"}]
_TRUNK_ON = {"enabled": True, "provider_host": "sip.example.com", "username": "u",
             "secret": "x", "dial_prefix": "9"}


def test_the_wakeup_code_is_the_one_the_dialplan_answers() -> None:
    """Every case is held to switchboard-config's own output for the same
    options, so the restated rule cannot drift from the dialplan unseen."""
    app = _app()
    cases = (
        # (label, options, the code the dialplan answers; None = whatever the
        #  generator's fallback is, checked non-empty)
        ("defaults (no wake-up keys)", {"rooms": _ROOMS}, None),
        ("an empty wakeup_ext falls back", {"rooms": _ROOMS, "wakeup_ext": ""}, None),
        ("the reference plan's code", {"rooms": _ROOMS, "wakeup_ext": "32"}, "32"),
        ("a code other than the default", {"rooms": _ROOMS, "wakeup_ext": "52"}, "52"),
        ("the configured code, padded", {"rooms": _ROOMS, "wakeup_ext": " 52 "}, "52"),
        ("an integer code", {"rooms": _ROOMS, "wakeup_ext": 52}, "52"),
        ("wake-up calls off", {"rooms": _ROOMS, "wakeup_enabled": False,
                               "wakeup_ext": "32"}, ""),
        ("no rooms", {"rooms": [], "wakeup_ext": "32"}, ""),
        ("no valid room (no secret)", {"rooms": [{"ext": "71", "name": "x"}],
                                       "wakeup_ext": "32"}, ""),
        ("a room's extension", {"rooms": _ROOMS, "wakeup_ext": "71"}, ""),
        ("a padded room ext still collides",
         {"rooms": [{"ext": " 73 ", "name": "x", "secret": "s3"}], "wakeup_ext": "73"}, ""),
        ("an INVALID room's ext does not collide (the room is dropped)",
         {"rooms": _ROOMS + [{"ext": "73", "name": "x", "secret": "a;b"}],
          "wakeup_ext": "73"}, "73"),
        ("the enabled clock's code",
         {"rooms": _ROOMS, "clock_ext": "51", "wakeup_ext": "51"}, ""),
        ("the clock's code with the clock off",
         {"rooms": _ROOMS, "clock_enabled": False, "clock_ext": "51",
          "wakeup_ext": "51"}, "51"),
        ("the clock's fallback code",
         {"rooms": _ROOMS, "wakeup_ext": _app()._CLOCK_EXT_FALLBACK}, ""),
        ("not digits", {"rooms": _ROOMS, "wakeup_ext": "3x"}, ""),
        ("too long", {"rooms": _ROOMS, "wakeup_ext": "3333333"}, ""),
        ("too short", {"rooms": _ROOMS, "wakeup_ext": "3"}, ""),
        ("an emergency number", {"rooms": _ROOMS, "wakeup_ext": "911"}, ""),
        ("9911, trunk off", {"rooms": _ROOMS, "wakeup_ext": "9911"}, "9911"),
        ("9911, trunk on in prefix mode",
         {"rooms": _ROOMS, "wakeup_ext": "9911", "trunk": _TRUNK_ON}, ""),
        ("9933, trunk on with an invalid prefix (reads as 9)",
         {"rooms": _ROOMS, "wakeup_ext": "9933",
          "trunk": dict(_TRUNK_ON, dial_prefix="x")}, ""),
        ("9911, trunk on in direct mode",
         {"rooms": _ROOMS, "wakeup_ext": "9911",
          "trunk": dict(_TRUNK_ON, direct_dial=True)}, "9911"),
    )
    for label, opts, want in cases:
        got = app.wakeup_dial_code(opts)
        emitted = _dialplan_wakeup_code(opts)
        check(f"wake-up code ({label}): the web UI names what the dialplan answers "
              f"(web {got!r}, dialplan {emitted!r})", got == emitted)
        if want is None:
            check(f"wake-up code ({label}): the fallback code is answered", got != "")
        else:
            check(f"wake-up code ({label}): {want!r}", got == want)


def test_the_status_api_serves_the_configured_wakeup_code() -> None:
    app = _app()

    class _JSON:
        def __init__(self, payload, status_code=200):
            self.payload, self.status_code = payload, status_code

    def served(opts: dict) -> dict:
        saved = {k: getattr(app, k) for k in
                 ("load_options", "cached_status_bundle", "cached_registrations",
                  "cached_stt_status", "wakeups_list", "mwi_store", "JSONResponse")}
        try:
            app.JSONResponse = _JSON
            app.load_options = lambda: opts
            app.cached_status_bundle = lambda: ([], {}, [])
            app.cached_registrations = lambda: {}
            app.cached_stt_status = lambda o: "up"
            app.wakeups_list = lambda rooms_by_ext: []
            app.mwi_store = None
            return app.api_status().payload
        finally:
            for k, v in saved.items():
                setattr(app, k, v)

    check("status api: the configured code is served",
          served({"rooms": _ROOMS, "wakeup_ext": "52"})["wakeup_code"] == "52")
    check("status api: wake-up calls off serve no code",
          served({"rooms": _ROOMS, "wakeup_enabled": False,
                  "wakeup_ext": "32"})["wakeup_code"] == "")
    check("status api: a code the dialplan refuses is not served",
          served({"rooms": _ROOMS, "wakeup_ext": "71"})["wakeup_code"] == "")
    check("status api: with no wake-up keys, the generator's fallback is served",
          served({"rooms": _ROOMS})["wakeup_code"] == _dialplan_wakeup_code({"rooms": _ROOMS})
          != "")
    check("status api: no options file serves no code",
          served({})["wakeup_code"] == "")


def _render_wakeup_list(status: dict):
    """Run the served page's script under node against a stub DOM and this
    status, and return what refresh() wrote into the wake-up list. None when
    node is not on PATH."""
    import json as _json
    import shutil
    import subprocess
    import tempfile
    node = shutil.which("node")
    if not node:
        return None
    html = _app().INDEX_HTML
    start = html.index("<script>") + len("<script>")
    page_js = html[start:html.index("</script>", start)]
    harness = (
        "const STATUS = " + _json.dumps(status) + ";\n"
        "const els = {};\n"
        "function el(id) {\n"
        "  if (!els[id]) els[id] = {innerHTML: '', textContent: '',\n"
        "                           addEventListener() {}, contains() { return false; }};\n"
        "  return els[id];\n"
        "}\n"
        "globalThis.document = {getElementById: el, activeElement: null};\n"
        "globalThis.fetch = async (u) => ({json: async () =>\n"
        "  (String(u).indexOf('api/status') !== -1 ? STATUS : {lights_ok: false})});\n"
        "globalThis.setInterval = () => 0;\n"
        + page_js +
        "\nsetTimeout(() => process.stdout.write(JSON.stringify(\n"
        "  {sub: el('sub').textContent, wakeups: el('wakeups').innerHTML})), 50);\n")
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/dashboard.js"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(harness)
        proc = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = _json.loads(proc.stdout)
    # refresh() catches its own errors and says so in the header; a thrown
    # script would otherwise read here as an empty list with no hint.
    assert out["sub"] != "Status unavailable", "refresh() threw"
    return out["wakeups"]


def test_the_empty_wakeup_list_names_only_the_served_code() -> None:
    page = _app().INDEX_HTML
    check("wake-up page: no hardcoded dial code is left in the page", "dial 42" not in page)
    check("wake-up page: the hint reads the served code", "data.wakeup_code" in page)
    base = {"ami_ok": True, "rooms": [{"ext": "71", "label": "Family Room",
                                       "registered": True, "device_state": "Not in use"}],
            "calls": [], "wakeups": [], "trunk": {"enabled": False, "registration": ""},
            "stt": "up"}
    plain = ('<div class="muted">No wake-ups set. Use the Wake time box on a line '
             'above.</div>')
    for label, extra, want in (
            ("the configured code", {"wakeup_code": "32"},
             '<div class="muted">No wake-ups set. Use the Wake time box on a line above, '
             'or dial 32 from a phone and say a time.</div>'),
            ("wake-up calls off (no code served)", {"wakeup_code": ""}, plain),
            ("a payload without the field", {}, plain),
            ("a value that is not a code is escaped",
             {"wakeup_code": "<b>3</b>"},
             '<div class="muted">No wake-ups set. Use the Wake time box on a line above, '
             'or dial &lt;b&gt;3&lt;/b&gt; from a phone and say a time.</div>')):
        out = _render_wakeup_list({**base, **extra})
        if out is None:
            print("SKIP wake-up page: the rendered list (node not on PATH)")
            break
        check(f"wake-up page ({label}): {out!r}", out == want)
    # A pending wake-up still lists, with no hint.
    out = _render_wakeup_list({**base, "wakeup_code": "32", "wakeups": [
        {"ext": "71", "label": "Family Room", "hhmm": "06:30", "target_epoch": 9999999999}]})
    if out is not None:
        check("wake-up page: a pending wake-up is listed, with no hint",
              'class="wkname">Family Room<' in out and "dial" not in out)


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
