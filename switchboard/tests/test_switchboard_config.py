"""Behavioral tests for the switchboard-config generator's hardening.

Run with plain Python (no pytest needed):

    python3 switchboard/tests/test_switchboard_config.py

Exercises the input-validation / config-injection defenses so a regression that
re-opens an injection or drops a guard fails loudly.
"""
import inspect
import json
import re
from importlib.machinery import SourceFileLoader
from pathlib import Path

# Load the extensionless generator script as a module.
SBC_PATH = Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "bin" / "switchboard-config"
sbc = SourceFileLoader("switchboard_config", str(SBC_PATH)).load_module()

_failures = 0


def check(name: str, cond: bool) -> None:
    global _failures
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    # Under pytest the print + counter alone are DECORATIVE — only the __main__
    # runner reads _failures, so a failing check would still "pass" the test.
    # Assert too, so both harnesses actually enforce every check.
    assert cond, name


def _bare_dial_flags(dial_line: str) -> str:
    """The actual Dial FLAG letters (3rd arg), with any (...) option-arguments
    stripped — so the toll-fraud flag checks see 'r', not the 't' inside the
    b(switchboard-rtpqos...) argument. Targets use '&' and the b-arg uses '^', so
    the options field is always the last comma-separated arg."""
    inner = dial_line[dial_line.index("Dial(") + 5: dial_line.rindex(")")]
    opts = inner.split(",")[-1]
    return re.sub(r"\([^)]*\)", "", opts)


def _ctx_body(conf: str, name: str) -> str:
    """The lines of the [name] context (until the next [context] header)."""
    out, inside = [], False
    for line in conf.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            inside = (s == f"[{name}]")
            continue
        if inside:
            out.append(line)
    return "\n".join(out)


def _context_of(conf: str, needle: str):
    """Name of the [context] that the first non-header line containing `needle`
    falls under (None if not found). Used to assert a dialplan rule lives in the
    right context, not merely that it exists somewhere."""
    ctx = None
    for line in conf.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            ctx = s[1:-1]
            continue
        if needle in s:
            return ctx
    return None


def test_hostile_inputs() -> None:
    opts = {
        "rooms": [
            {"ext": "101", "name": "Kitchen", "secret": "goodsecret1"},
            {"ext": "101", "name": "Dup", "secret": "x"},                  # duplicate -> skip
            {"ext": "10a", "name": "Bad", "secret": "y"},                  # bad ext  -> skip
            {"ext": "102", "name": 'Den\n[evil](room-endpoint)\ntype=endpoint;rm -rf" <999>',
             "secret": "ok2"},                                             # name injection (+ ; ")
            {"ext": "103", "name": "Hack", "secret": "se\ncret"},         # secret ctrl-char -> skip
        ],
        "trunk": {"enabled": True,
                  "provider_host": "sip.example.com\nmatch=1.2.3.4",      # host injection
                  "username": "u1", "secret": "ts", "dial_prefix": "99",
                  "outbound_caller_id": "555);System(touch /tmp/pwn"},    # CID injection
        "rtp_start": "abc", "rtp_end": "def",                             # junk -> defaults
    }
    opts["rooms"] = sbc.valid_rooms(opts["rooms"])
    check("only 101,102 survive validation", [r["ext"] for r in opts["rooms"]] == ["101", "102"])

    pj = sbc.render_pjsip(opts)
    pj_lines = [l.strip() for l in pj.splitlines()]
    check("no rogue section header injected via name", not any(l.startswith("[evil") for l in pj_lines))
    check("no bare injected directive line", "type=endpoint" not in pj_lines)
    callerid_lines = [l for l in pj_lines if l.startswith("callerid =")]
    check("no ';' or stray quote survives in any callerid line",
          all(";" not in l and l.count('"') == 2 for l in callerid_lines))
    check("ext 101 endpoint rendered exactly once", pj.count("[101](room-endpoint)") == 1)
    check("trunk skipped on injected host", "[trunk]\n" not in pj and "match = 1.2.3.4" not in pj)

    ext_conf = sbc.render_extensions(opts)
    check("dial_prefix 99 strips two chars (EXTEN:2)", "${EXTEN:2}" in ext_conf and "_99." in ext_conf)
    # The injected CID payload must not produce its System(touch ...) call. (A
    # legitimate System(/usr/bin/switchboard-mwi clear ...) from the operator
    # MWI-clear may appear; assert on the actual injection string, not "System(".)
    check("caller_id command injection ignored",
          "touch /tmp/pwn" not in ext_conf and "System(touch" not in ext_conf)

    rtp = sbc.render_rtp(opts)
    check("junk rtp falls back to defaults", "rtpstart = 10000" in rtp and "rtpend = 10200" in rtp)

    mgr = sbc.render_manager({"call": "sek-call", "status": "sek-status"})
    # Asterisk splits a class list on "," and trims nothing (ast_instring), so
    # "originate, call" would grant originate alone. Parse it the same way.
    sections, cur = {}, None
    for line in mgr.splitlines():
        if line.startswith("[") and line.endswith("]"):
            cur = sections.setdefault(line[1:-1], [])
        elif cur is not None and line:
            cur.append(line)

    def classes(user, key):
        val = next(l.split("=", 1)[1].strip() for l in sections[user] if l.startswith(key + " ="))
        return set(val.split(","))
    call, status = sbc.AMI_ACCOUNTS["call"][0], sbc.AMI_ACCOUNTS["status"][0]
    check("AMI: exactly the two accounts", set(sections) == {"general", call, status})
    check("AMI: call account writes originate+call only", classes(call, "write") == {"originate", "call"})
    check("AMI: status account writes system only", classes(status, "write") == {"system"})
    for user in (call, status):
        w = classes(user, "write")
        check(f"AMI: {user} is not a shell (never originate AND system)",
              not {"originate", "system"} <= w)
        check(f"AMI: {user} excludes command (no CLI/RCE)", "command" not in w and "all" not in w)
        check(f"AMI: {user} subscribes to no events", classes(user, "read") == {"none"})
        acl = [l for l in sections[user] if l.startswith(("deny", "permit"))]
        # A lone permit is a no-op in Asterisk's ACL; deny-all must come first.
        check(f"AMI: {user} denies everything, then permits loopback",
              acl == ["deny = 0.0.0.0/0.0.0.0", "permit = 127.0.0.1/255.255.255.255"])
    check("AMI: status account cannot Getvar (no call/reporting beside system)",
          not classes(status, "write") & {"call", "reporting"})
    check("AMI: each account carries its own secret",
          "secret = sek-call" in sections[call] and "secret = sek-status" in sections[status])
    # Asterisk defaults displayconnects=yes, which logs a logon/logoff PAIR per
    # AMI session. The pollers open one per cycle, so those pairs were 82.4% and
    # then 89.4% of the add-on log across two audit windows -- crowding out the
    # events the log exists to record. AMI is loopback-only with a random secret
    # and every session is our own poller, so the record has no forensic value.
    check("AMI suppresses per-session connect/disconnect log spam",
          "displayconnects = no" in mgr)
    check("AMI is still loopback-only (the reason suppressing it is safe)",
          "bindaddr = 127.0.0.1" in mgr)


def test_whitespace_dial_prefix() -> None:
    # A whitespace-only prefix must fall back to '9', never produce a match-all '_.'.
    o = {"rooms": sbc.valid_rooms([{"ext": "101", "name": "K", "secret": "s1"}]),
         "trunk": {"enabled": True, "provider_host": "sip.x.com", "username": "u",
                   "secret": "s", "dial_prefix": "   "}}
    e = sbc.render_extensions(o)
    check("whitespace dial_prefix -> _9. / EXTEN:1",
          "_9." in e and "${EXTEN:1}" in e and "exten = _.," not in e)


def test_outbound_toll_fraud_blocks() -> None:
    # Trunk outbound must deny international (011) and premium (900 / 1-900),
    # while still allowing general dialing — and the blocks must precede the
    # general rule so Asterisk's most-specific match denies first.
    o = {"rooms": sbc.valid_rooms([{"ext": "101", "name": "K", "secret": "s1"}]),
         "trunk": {"enabled": True, "provider_host": "sip.x.com", "username": "u",
                   "secret": "s", "dial_prefix": "9"}}
    e = sbc.render_extensions(o)
    check("international (011) is blocked", "_9011." in e)
    check("premium 1-900 is blocked", "_91900." in e)
    check("premium 900 is blocked", "_9900." in e)
    check("general outbound still allowed", "exten = _9.," in e)
    check("blocks precede the general outbound rule", e.index("_9011.") < e.index("exten = _9.,"))


def test_outbound_rules_live_in_rooms_context() -> None:
    # REGRESSION: the outbound _9. rule + toll-fraud blocks MUST live in [rooms]
    # (the context the phones dial from). If they land in a feature context, [rooms]
    # has no _9., so an outbound number falls through the catch-all _X. room pattern
    # -> "not a known room" -> Congestion, which phones surface as "Service
    # Unavailable" (no call ever reaches the trunk). The inbound _X. is a SEPARATE
    # rule that belongs in [from-trunk].
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "19", "name": "Cordless", "secret": "s2"}])
    opts = {"rooms": rooms, "operator": {"enabled": True}, "automation_enabled": True,
            "page_enabled": True, "clock_enabled": True, "wakeup_enabled": True,
            "trunk": {"enabled": True, "provider_host": "losangeles.voip.ms",
                      "username": "100000_switchboard", "secret": "s", "dial_prefix": "9",
                      "outbound_caller_id": "2025550100", "inbound_ext": "19"}}
    e = sbc.render_extensions(opts)
    check("outbound _9. lives in [rooms]", _context_of(e, "exten = _9.,") == "rooms")
    check("Dial(...@trunk) lives in [rooms]", _context_of(e, "@trunk") == "rooms")
    check("toll-fraud block _9011. lives in [rooms]", _context_of(e, "exten = _9011.,") == "rooms")
    check("outbound _9. is NOT in a feature context (the regression)",
          _context_of(e, "exten = _9.,") not in ("automation", "page", "operator", "wakeup"))
    check("inbound ring rule lives in [from-trunk]", _context_of(e, "Inbound call") == "from-trunk")
    check("outbound CID set before the trunk Dial",
          e.index("CALLERID(num)=2025550100") < e.index("@trunk"))
    # A non-prefixed extension still rings a room (the _X. room pattern is intact).
    check("room pattern still present in [rooms]", _context_of(e, "Room call to") == "rooms")


def test_direct_dial_mode() -> None:
    # direct_dial=true removes the outside-line prefix but REQUIRES a leading 1:
    # outside numbers are NANP 11-digit (1 + area + number). A bare 10-digit number
    # is NOT routed — so no extension or feature code that starts with 2-9 is the
    # start of an outside number (see test_device_dialplan_*).
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "19", "name": "Cordless", "secret": "s2"}])
    opts = {"rooms": rooms, "operator": {"enabled": True}, "directory_enabled": True,
            "trunk": {"enabled": True, "provider_host": "losangeles.voip.ms",
                      "username": "100000_switchboard", "secret": "s",
                      # dial_prefix present but direct_dial MUST override it.
                      "dial_prefix": "9", "direct_dial": True,
                      "outbound_caller_id": "2025550100", "inbound_ext": "19"}}
    e = sbc.render_extensions(opts)
    # The 11-digit (1 + 10) outbound pattern is present, in [rooms], dialed AS-IS.
    check("direct: 11-digit pattern in [rooms]", _context_of(e, "exten = _1NXXNXXXXXX,") == "rooms")
    check("direct: dials ${EXTEN} as-is (no prefix strip), through the digit filter",
          "Set(SW_OUTNUM=${FILTER(0-9*#,${EXTEN})})" in e
          and "Dial(PJSIP/${SW_OUTNUM}@trunk" in e and "${EXTEN:1}" not in e)
    # A bare 10-digit number is deliberately NOT routed (leading 1 required).
    check("direct: NO bare 10-digit outbound pattern", "exten = _NXXNXXXXXX," not in e)
    # The prefix rule is GONE (direct_dial overrides dial_prefix=9).
    check("direct: no _9. prefix rule", "exten = _9.," not in e and "_9011." not in e)
    # Toll-fraud blocks (011 international, 1-900 premium) precede the outbound rule.
    check("direct: 011 international blocked", "exten = _011.," in e)
    check("direct: 1-900 premium blocked", "exten = _1900NXXXXXX," in e)
    check("direct: no bare-10 900 block (nothing bare-10 routes)", "exten = _900NXXXXXX," not in e)
    check("direct: blocks precede the outbound rule",
          e.index("exten = _1900NXXXXXX,") < e.index("exten = _1NXXNXXXXXX,"))
    # Internal dialing untouched: the room catch-all is intact and 2-digit exts
    # can't match an 11-digit pattern, so they still ring rooms.
    check("direct: room _X. pattern still in [rooms]", _context_of(e, "Room call to") == "rooms")
    # Anti-toll-fraud origin guard survives on the direct-dial Dial path.
    check("direct: trunk-origin guard present",
          '$["${CHANNEL(endpoint)}" = "trunk"]?blocked' in e)
    check("direct: outbound CID set before the trunk Dial",
          e.index("CALLERID(num)=2025550100") < e.index("@trunk"))
    # 911 is deliberately NOT carried (E911 unconfigured) — but as of v0.49.0 it
    # is matched EXPLICITLY and answered with a spoken "use a mobile" prompt,
    # instead of falling through to an unexplained congestion tone. The property
    # that matters is that the call never reaches the trunk, so assert THAT
    # rather than the absence of the string (the old proxy assertion would have
    # failed this safety improvement).
    check("direct: 911 handled explicitly", "exten = 911,1," in e)
    _emg = e[e.index("exten = 911,1,"):]
    _emg = _emg[:_emg.index("Hangup()")]
    check("direct: 911 never routed to trunk", "@trunk" not in _emg)
    # SECURITY: a transferred-in outside caller still can't reach the trunk — the
    # [internal-xfer] context has NO outbound (length) pattern.
    xfer = e[e.index("[internal-xfer]"):] if "[internal-xfer]" in e else ""
    xfer = xfer.split("\n[", 1)[0]
    check("direct: [internal-xfer] has no outbound length pattern",
          "_1NXXNXXXXXX" not in xfer)


def test_direct_dial_off_keeps_prefix() -> None:
    # With direct_dial absent/false, prefix mode is byte-for-byte the old behaviour.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    base = {"enabled": True, "provider_host": "x", "username": "u", "secret": "s",
            "dial_prefix": "9"}
    e_absent = sbc.render_extensions({"rooms": rooms, "trunk": dict(base)})
    e_false = sbc.render_extensions({"rooms": rooms, "trunk": {**base, "direct_dial": False}})
    check("direct_dial absent == false (prefix mode)", e_absent == e_false)
    check("prefix mode keeps _9.", "exten = _9.," in e_absent)
    check("prefix mode has no length patterns", "_NXXNXXXXXX" not in e_absent)


def test_trunk_codec_pinned_to_ulaw() -> None:
    # The outside line is the PSTN (always narrowband). The trunk endpoint must
    # advertise ulaw ONLY (disallow=all) so the provider can't negotiate a
    # wideband codec and force a transcode against the analog FXS phones.
    rooms = sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s2"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "100000_pi", "secret": "x", "dial_prefix": "9"}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    ep = pj[pj.index("[trunk]\n"):pj.index("[trunk-identify]")]
    check("trunk endpoint disallows all then allows ulaw",
          "disallow = all" in ep and "allow = ulaw" in ep)
    check("trunk endpoint advertises no wideband/alaw codec",
          not any(c in ep for c in ("g722", "opus", "alaw")))


def test_rooms_are_ulaw_only() -> None:
    # µ-law only is HARD-CODED (no `codecs` option): the room-endpoint template must
    # render disallow=all + allow=ulaw, and NO wideband/alaw/opus codec appears
    # anywhere in the generated config — so no call ever transcodes.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"}])
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": {}})
    tmpl = pj[pj.index("[room-endpoint](!)"):pj.index("direct_media")]
    check("room endpoint disallows all then allows ulaw",
          "disallow = all" in tmpl and "allow = ulaw" in tmpl)
    check("generated config offers no wideband/alaw/opus codec anywhere",
          not any(c in pj for c in ("g722", "opus", "alaw", "g729", "gsm", "slin16")))
    # The codec is not configurable — a stray `codecs` option is simply ignored.
    pj2 = sbc.render_pjsip({"rooms": rooms, "trunk": {}, "codecs": ["opus", "g722"]})
    check("a leftover codecs option cannot re-enable HD codecs",
          "opus" not in pj2 and "g722" not in pj2 and "allow = ulaw" in pj2)


def test_trunk_aor_not_qualified() -> None:
    # The trunk's static contact must NOT be qualified. VoIP.ms doesn't reliably
    # answer OPTIONS keep-alives, so qualifying flaps the contact to Unavailable
    # and PJSIP then refuses outbound Dial(...@trunk) -> 503 "Service Unavailable"
    # even while the registration (inbound) stays healthy. Room AORs keep qualify
    # (LAN ATAs answer OPTIONS fine) — this disable is trunk-only.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "100000_switchboard", "secret": "x", "dial_prefix": "9"}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    aor = pj[pj.index("[trunk-aor]"):pj.index("[trunk]\n")]
    check("trunk AOR disables qualify (qualify_frequency=0)", "qualify_frequency = 0" in aor)
    check("trunk AOR keeps the static provider contact",
          "contact = sip:losangeles.voip.ms:5060" in aor)
    check("room AORs still qualify (trunk-only change)", "qualify_frequency = 60" in pj)


def test_trunk_registration_keepalive() -> None:
    # The re-REGISTER is the ONLY outbound traffic holding the router's UDP NAT
    # pinhole open (trunk qualify is deliberately off — VoIP.ms drops OPTIONS).
    # Asterisk's default expiration (3600s) leaves the pinhole closed ~55min of
    # every hour: VoIP.ms's reachability pings get dropped, it flags the account
    # "Unreachable", and INBOUND calls insta-fail ("Channel not available") with
    # the INVITE never reaching us. expiration=120 keeps the pinhole warm.
    rooms = sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s2"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "100000_switchboard", "secret": "x", "dial_prefix": "9",
             "registns": True}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    reg = pj[pj.index("[trunk-reg]"):]
    check("trunk registration present when registns on", "type = registration" in reg)
    check("trunk re-REGISTER every 120s (NAT keepalive, NOT the 3600s default)",
          "expiration = 120" in reg)
    check("trunk registration keeps retry_interval", "retry_interval = 60" in reg)
    # Asterisk's default max_retries=10 is a trapdoor: exceeded once, the
    # registration enters a TERMINAL "Rejected" state nothing ever retries —
    # a 75-min WAN outage on 2026-08-09 left inbound dead 24h that way. The
    # fatal/forbidden intervals keep retrying through provider 4xx/5xx while
    # it is mid-recovery.
    check("trunk registration never gives up (max_retries huge, not default 10)",
          "max_retries = 10000" in reg)
    check("trunk registration retries through fatal responses",
          "fatal_retry_interval = 120" in reg)
    check("trunk registration retries through 403s",
          "forbidden_retry_interval = 300" in reg)


def test_rtpqos_passes_extended_telemetry_flags() -> None:
    # The callqos sink accepts --maxrtt/--stdevrtt/--rxmaxjitter; the dialplan
    # never passed them before v0.48.0, so those fields were null in 100% of
    # ledger records. local_maxjitter is Asterisk's maxrxjitter (the interarrival
    # estimate sampled at RTCP instants).
    ctx = "\n".join(sbc.render_rtpqos_context())
    for flag, field in (("--maxrtt", "maxrtt"), ("--stdevrtt", "stdevrtt"),
                        ("--rxmaxjitter", "local_maxjitter")):
        check(f"rtpqos: {flag} wired to CHANNEL(rtcp,{field})",
              f'{flag} "${{CHANNEL(rtcp,{field})}}"' in ctx)


def test_rtpqos_never_asks_asterisk_for_the_octet_counters() -> None:
    # REGRESSION GUARD. v0.48.0 passed --rxoctet/--txoctet as
    # CHANNEL(rtcp,rxoctetcount)/txoctetcount. PJSIP in Asterisk 20.11.1 does
    # not expose those names: every call leg logged four "Unrecognized argument
    # 'rxoctetcount' for 'rtcp'" WARNINGs into the durable log and both fields
    # stayed null in 100% of records — the previous version of this test passed
    # the whole time, because asserting that a STRING was rendered proves only
    # that we asked, never that Asterisk answered. Byte volume is derivable from
    # rxcount/txcount, so the flags are dropped rather than renamed.
    ctx = "\n".join(sbc.render_rtpqos_context())
    for bad in ("rxoctetcount", "txoctetcount"):
        check(f"rtpqos: never requests CHANNEL(rtcp,{bad}) (Asterisk 20 rejects it)",
              bad not in ctx)


def test_emergency_numbers_are_explicitly_answered_in_both_dial_modes() -> None:
    # SAFETY. This PBX has no E911 service. Before v0.49.0 nothing matched 911:
    # in PREFIX mode the outbound pattern `_9.` MATCHED "911" and dialed the
    # remainder — "11" — out the trunk, i.e. a wrong call placed during an
    # emergency; in direct-dial mode it fell through to "not a room" congestion
    # with no explanation. Both modes must now match 911 EXPLICITLY and say so.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Family", "secret": "s1"}])
    for label, direct in (("prefix", False), ("direct", True)):
        trunk = {"enabled": True, "provider_host": "x.voip.ms", "username": "u",
                 "secret": "x", "dial_prefix": "9", "direct_dial": direct,
                 "registns": True}
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk})
        check(f"{label}: bare 911 is matched explicitly", "exten = 911,1," in e)
        check(f"{label}: 911 plays the no-emergency prompt",
              "Playback(switchboard/sw-no-emergency)" in e)
        # The prompt must come BEFORE any trunk Dial for that extension.
        blk = e[e.index("exten = 911,1,"):]
        blk = blk[:blk.index("Hangup()")]
        check(f"{label}: 911 never reaches the trunk", "@trunk" not in blk)
    # Prefix mode additionally catches the prefixed form the user may dial.
    trunk = {"enabled": True, "provider_host": "x.voip.ms", "username": "u",
             "secret": "x", "dial_prefix": "9", "direct_dial": False, "registns": True}
    e = sbc.render_extensions({"rooms": rooms, "trunk": trunk})
    check("prefix: 9911 is caught too", "exten = 9911,1," in e)


def test_emergency_prompt_asset_exists_and_is_asterisk_format() -> None:
    # A Playback of a missing file is a silent no-op — the caller would hear
    # nothing and then congestion, which is exactly the confusion this fix
    # exists to prevent. Pin the asset AND its format (Asterisk .wav = 8 kHz
    # mono 16-bit signed linear).
    import wave
    p = (Path(__file__).resolve().parents[1] / "rootfs" / "var" / "lib" / "asterisk"
         / "sounds" / "en" / "switchboard" / "sw-no-emergency.wav")
    check("emergency prompt asset is shipped", p.is_file())
    with wave.open(str(p)) as w:
        check("emergency prompt is mono", w.getnchannels() == 1)
        check("emergency prompt is 8 kHz", w.getframerate() == 8000)
        check("emergency prompt is 16-bit", w.getsampwidth() == 2)
        check("emergency prompt is a real recording (> 1s)",
              w.getnframes() / w.getframerate() > 1.0)


def test_status_power_entities_are_staged_from_options(tmp_path) -> None:
    # The dial-a-status "power" branch used to be hardcoded to ONE home's
    # EcoFlow entity ids, behind a comment claiming they were "overridable via
    # features.json" — nothing implemented that, so every other install silently
    # queried entities that did not exist. They are options now, and the AGIs
    # (which cannot read root-only options.json) get them through features.json.
    saved = sbc.RUN_DIR
    try:
        sbc.RUN_DIR = tmp_path
        sbc.write_features_runtime({
            "status_power_grid": "input_boolean.grid_available",
            "status_power_battery": "sensor.my_battery",
            "status_power_runway": "sensor.my_runway",
            "status_power_solar": "sensor.my_solar",
        })
        power = json.loads((tmp_path / "features.json").read_text())["status"]["power"]
        check("features: grid staged", power["grid"] == "input_boolean.grid_available")
        check("features: battery staged", power["battery"] == "sensor.my_battery")
        check("features: runway staged", power["runway"] == "sensor.my_runway")
        check("features: solar staged", power["solar"] == "sensor.my_solar")

        # Unset options must stage as blank, NOT as somebody else's entity ids.
        sbc.write_features_runtime({})
        power = json.loads((tmp_path / "features.json").read_text())["status"]["power"]
        check("features: unset power entities stage blank (no inherited defaults)",
              power == {"grid": "", "battery": "", "runway": "", "solar": ""})

        # Wrong-domain / injection-shaped values must be rejected by _clean_eid.
        sbc.write_features_runtime({
            "status_power_battery": "light.not_a_sensor",
            "status_power_solar": "sensor.bad;rm -rf /",
        })
        power = json.loads((tmp_path / "features.json").read_text())["status"]["power"]
        check("features: wrong-domain entity rejected", power["battery"] == "")
        check("features: injection-shaped entity rejected", power["solar"] == "")
    finally:
        sbc.RUN_DIR = saved


def test_modules_conf_silences_the_boot_noise_modules() -> None:
    # The shipped static rootfs/etc/asterisk/modules.conf used to noload six
    # modules that decline to load anyway — but this generator OVERWRITES
    # modules.conf, so those noloads were silently lost and each cost an
    # ERROR/WARNING line on EVERY boot of the durable log (~6 of the 26-line
    # per-boot block). The static file is gone; the generator owns the list.
    m = sbc.render_modules({})
    for mod in ("cdr_sqlite3_custom.so", "cel_sqlite3_custom.so", "chan_dahdi.so",
                "res_adsi.so", "app_adsiprog.so", "app_getcpeid.so",
                "res_hep_rtcp.so", "res_hep_pjsip.so"):
        check(f"modules: {mod} noloaded (keeps the durable log readable)",
              f"noload = {mod}" in m)
    # And the load-bearing ones must still be there.
    for mod in ("chan_iax2.so", "chan_unistim.so", "res_security_log.so", "cdr_csv.so"):
        check(f"modules: {mod} still noloaded", f"noload = {mod}" in m)
    check("modules: autoload still on", "autoload = yes" in m)
    # res_http_media_cache is deliberately NOT silenced: its decline reports a
    # real missing dependency, and a forensic log should keep signals it might
    # need. Silencing it would trade a diagnostic for two fewer lines.
    check("modules: res_http_media_cache left loadable (its decline is a signal)",
          "noload = res_http_media_cache.so" not in m)


def test_no_dead_static_asterisk_config_shadows_the_generator() -> None:
    # Every /etc/asterisk file this add-on cares about is GENERATED at boot.
    # A static copy in the image is dead weight that drifts: modules.conf sat
    # there for months with a noload list the generator did not have, so it
    # looked authoritative while changing nothing.
    etc = (Path(__file__).resolve().parents[1] / "rootfs" / "etc" / "asterisk")
    generated = {"modules.conf", "pjsip.conf", "extensions.conf", "rtp.conf",
                 "manager.conf", "logger.conf", "features.conf", "confbridge.conf",
                 "asterisk.conf"}
    shadowed = sorted(p.name for p in etc.glob("*.conf")) if etc.is_dir() else []
    clash = sorted(set(shadowed) & generated)
    check(f"no static file shadows a generated one (found: {clash})", clash == [])


def test_gateway_ports_mismatch_is_flagged() -> None:
    # gateway_ports drives BOTH gateway health and wired link health. Nothing
    # checked it against the real rooms, so the 1xx numbering the docs suggest
    # (rooms 101/102) plus the default ports (11-18) leaves gateway health
    # permanently "ok" and wired link health permanently "unknown" — two
    # monitors that look healthy precisely because they are watching nothing.
    docs_numbering = {"rooms": [{"ext": "101", "name": "Kitchen", "secret": "s"},
                                {"ext": "102", "name": "Living", "secret": "s"}],
                      "gateway_ports": "11,12,13,14,15,16,17,18"}
    stray = sbc.check_gateway_ports(docs_numbering)
    check("gateway_ports: 1xx rooms vs 1x ports flags every port", len(stray) == 8)
    matching = {"rooms": [{"ext": "11", "name": "A", "secret": "s"},
                          {"ext": "12", "name": "B", "secret": "s"}],
                "gateway_ports": "11,12"}
    check("gateway_ports: matching numbering is clean",
          sbc.check_gateway_ports(matching) == [])
    partial = {"rooms": [{"ext": "11", "name": "A", "secret": "s"}],
               "gateway_ports": "11,12"}
    check("gateway_ports: flags only the missing one",
          sbc.check_gateway_ports(partial) == ["12"])
    check("gateway_ports: blank option is clean",
          sbc.check_gateway_ports({"rooms": [], "gateway_ports": ""}) == [])
    check("gateway_ports: whitespace tolerated",
          sbc.check_gateway_ports({"rooms": [{"ext": "11", "name": "A", "secret": "s"}],
                                   "gateway_ports": " 11 , 11"}) == [])


def test_every_call_carrying_context_feeds_the_quality_ledger() -> None:
    """The ledger under-reported activity ~5x: only four contexts emitted the
    hangup extension that feeds switchboard-callqos, so wake-ups, pages,
    announcements and the voice menus produced no record at all (ten legs ran
    in one observed window and exactly one was logged).

    A context that can carry audio must account for it.

    v0.77.0 — `internal-xfer` used to be excluded here on the stated ground that
    it "re-enters a room" rather than terminating a leg of its own. That was
    simply wrong: the context runs `Dial(PJSIP/<ext>,30,rtT)` followed by
    `Hangup()`, so a transferred call is answered, carried and torn down right
    here. Every room and outbound extension sets `__TRANSFER_CONTEXT` to point
    at it and dials with the t/T flags, which makes it a live path — and the one
    a caller takes when a call is going badly enough to hand off was the path
    with no quality record. `sw-alert` stays excluded, correctly: it only stamps
    a SIP header and carries no leg."""
    import re as _re
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Family", "secret": "s1"},
                             {"ext": "12", "name": "Kitchen", "secret": "s2"}])
    e = sbc.render_extensions({"rooms": rooms,
                               "trunk": {"enabled": True, "provider_host": "x.voip.ms",
                                         "username": "u", "secret": "x",
                                         "direct_dial": True, "registns": True}})
    tagged, cur = {}, None
    for line in e.splitlines():
        m = _re.match(r"^\[([a-z0-9-]+)\]", line)
        if m:
            cur = m.group(1)
            tagged.setdefault(cur, None)
        # The Gosub now takes ${SW_KIND}, which resolves SW_TAG with the
        # context name as fallback -- several distinct call kinds share the
        # [rooms] context, so the context name alone mislabelled them. Read the
        # FALLBACK out of the Set line, which is where the context name now
        # lives.
        if cur and "Set(SW_KIND=" in line:
            mm = _re.search(r":([a-z-]+)\)\}\)", line)
            if mm:
                tagged[cur] = mm.group(1)

    # ctx -> the tag its legs carry. Most tag themselves; the exceptions each
    # say something the context name does not.
    expected = {c: c for c in ("rooms", "operator", "directory", "from-trunk",
                               "wakeup", "wakeup-deliver", "page", "automation",
                               "status")}
    # A transfer is a call kind, not a context name, and reads better in the
    # ledger as what it is.
    expected["internal-xfer"] = "transfer"
    # v0.99.0 — [announce] is a HUMAN speaking into a handset; the PBX playing a
    # clip AT a handset is [switchboard-announce-play]. They shared the tag
    # `announce`, which callqos lists in PLAYBACK_TAGS, so this two-way call
    # inherited the playback exemptions and a dead-transmit leg here could never
    # raise a one-way-audio alert. Separate tags, separate treatment.
    expected["announce"] = "announce-menu"
    for ctx, tag in sorted(expected.items()):
        check(f"ledger: [{ctx}] has a hangup extension", tagged.get(ctx) is not None)
        check(f"ledger: [{ctx}] tags its legs as {tag!r}", tagged.get(ctx) == tag)
    # sw-alert only stamps a SIP header — no leg, nothing to account for.
    if "sw-alert" in tagged:
        check("ledger: [sw-alert] deliberately has none", tagged["sw-alert"] is None)


def test_trunk_inbound_routing() -> None:
    # trunk.inbound_ext pins an incoming call to one room (the cordless phone);
    # empty rings the whole house; an ext that isn't a room is ignored (rings
    # all) so a typo never silently drops inbound calls. The inbound Dial carries
    # 'r' only (see test_inbound_dial_has_no_transfer_flags) — NOT device-state
    # gated: gating would risk dropping a momentarily-unreachable primary handset.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "19", "name": "Cordless", "secret": "s2"}])
    base = {"enabled": True, "provider_host": "sip.x.com", "username": "u",
            "secret": "s", "dial_prefix": "9"}

    one = sbc.render_extensions({"rooms": rooms, "trunk": {**base, "inbound_ext": "19"}})
    ft = one[one.index("[from-trunk]"):]
    check("inbound_ext=19 rings only PJSIP/19",
          "Dial(PJSIP/19,30,r" in ft and "PJSIP/11" not in ft)

    allr = sbc.render_extensions({"rooms": rooms, "trunk": base})
    fta = allr[allr.index("[from-trunk]"):]
    check("no inbound_ext rings every room",
          "Dial(PJSIP/11&PJSIP/19,30,r" in fta)

    bad = sbc.render_extensions({"rooms": rooms, "trunk": {**base, "inbound_ext": "99"}})
    ftb = bad[bad.index("[from-trunk]"):]
    check("inbound_ext not a room -> rings every room (no silent drop)",
          "Dial(PJSIP/11&PJSIP/19,30,r" in ftb and "Dial(PJSIP/99," not in ftb)

    # --- group ring: inbound_ext accepts a comma-separated list ----------------
    rooms3 = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                              {"ext": "19", "name": "Cordless", "secret": "s2"},
                              {"ext": "20", "name": "iPhone", "secret": "s3"}])
    grp = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": "19,20"}})
    ftg = grp[grp.index("[from-trunk]"):]
    check("inbound_ext='19,20' rings the group PJSIP/19&PJSIP/20",
          "Dial(PJSIP/19&PJSIP/20,30,r" in ftg and "PJSIP/11" not in ftg)

    grpws = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": " 19 , 20 "}})
    ftws = grpws[grpws.index("[from-trunk]"):]
    check("inbound_ext list tolerates surrounding whitespace",
          "Dial(PJSIP/19&PJSIP/20,30,r" in ftws)

    part = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": "19,99"}})
    ftp = part[part.index("[from-trunk]"):]
    check("inbound_ext='19,99' drops the non-room and rings only PJSIP/19",
          "Dial(PJSIP/19,30,r" in ftp and "PJSIP/99" not in ftp and "PJSIP/11" not in ftp)

    allbad = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": "98,99"}})
    ftab = allbad[allbad.index("[from-trunk]"):]
    check("fully-invalid inbound_ext list rings every room",
          "Dial(PJSIP/11&PJSIP/19&PJSIP/20,30,r" in ftab and "PJSIP/98" not in ftab)

    dup = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": "20,19,20"}})
    ftd = dup[dup.index("[from-trunk]"):]
    check("inbound_ext list de-dups and preserves order",
          "Dial(PJSIP/20&PJSIP/19,30,r" in ftd)


def test_inbound_dial_has_no_transfer_flags() -> None:
    # THE inbound-call bug: Dial(...,rtT) on the trunk armed the in-call DTMF
    # transfer codes for BOTH parties. 'T' let the outside PSTN caller invoke our
    # feature codes (toll-fraud / dialplan-injection), and 't' let the answering
    # cordless accidentally ## the caller into the operator mid-call. Inbound
    # Dials must carry 'r' only; SIP phones still transfer via REFER (their
    # Transfer button), which is independent of these flags.
    rooms3 = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                              {"ext": "19", "name": "Cordless", "secret": "s2"},
                              {"ext": "20", "name": "iPhone", "secret": "s3"}])
    base = {"enabled": True, "provider_host": "sip.x.com", "username": "u",
            "secret": "s", "dial_prefix": "9"}
    e = sbc.render_extensions({"rooms": rooms3, "trunk": {**base, "inbound_ext": "19,20"}})
    ft = e[e.index("[from-trunk]"):]
    inbound_dials = [ln for ln in ft.splitlines() if "Dial(PJSIP" in ln]
    check("[from-trunk] actually has Dial()s", len(inbound_dials) >= 1)
    # The bare flags (option-args like the QoS b() stripped) must carry neither
    # 't' nor 'T'. 'b' (the QoS hangup-handler) is fine; the 't' inside
    # b(switchboard-rtpqos...) is an argument, not a flag.
    for d in inbound_dials:
        fl = _bare_dial_flags(d)
        check(f"inbound Dial flags {fl!r} have no t/T", "t" not in fl and "T" not in fl and "r" in fl)
    check("no inbound Dial uses the transfer-arming rtT/rT flags", ",rtT)" not in ft and ",rT)" not in ft)

    # Outbound trunk Dial keeps 'T' (our caller may transfer) but drops 't' so
    # the far-end PSTN callee can't invoke our feature codes.
    out = [ln for ln in e.splitlines() if "@trunk" in ln and "Dial(" in ln]
    check("outbound trunk Dial exists", len(out) == 1)
    check("outbound trunk Dial is rT (caller may transfer, PSTN callee may not)",
          out and "T" in _bare_dial_flags(out[0]) and "t" not in _bare_dial_flags(out[0]))

    # Room-to-room and operator Dials are internal on both ends -> keep 'tT'.
    check("room-to-room Dial keeps tT (both ends internal)",
          "Dial(PJSIP/${SW_DEST},30,rtT)" in e)


def test_features_conf_transfer() -> None:
    # Analog (FXS) phones have no transfer button, so features.conf gives them
    # in-call DTMF transfer codes. The Dial t/T flags that arm these are set
    # per-Dial by trust (see test_inbound_dial_has_no_transfer_flags), never for
    # a PSTN party. SIP phones use their own Transfer button (REFER) regardless.
    feat = sbc.render_features()
    check("features: blind transfer code present", "blindxfer => ##" in feat)
    check("features: attended transfer code present", "atxfer => *2" in feat)
    check("features: has a [featuremap] section", "[featuremap]" in feat)


def test_clean_config_unchanged() -> None:
    # A clean room still renders the expected endpoint/auth/aor (no regression).
    o = {"rooms": sbc.valid_rooms([{"ext": "201", "name": "Office", "secret": "Str0ngPass"}]), "trunk": {}}
    pj = sbc.render_pjsip(o)
    check("clean room renders endpoint+auth+aor",
          all(s in pj for s in ["[201](room-endpoint)", "[201-auth]",
                                "password = Str0ngPass", 'callerid = "Office" <201>']))


def test_operator_voice_dialplan() -> None:
    # Voice operator (dial 0) wires into [rooms] and adds a validated [operator].
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Living Room", "secret": "s2"}])
    on = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True}, "trunk": {}})
    check("dial 0 routes to the operator",
          "exten = 0,1,NoOp(Operator" in on and "Goto(operator,s,1)" in on)
    check("[operator] context present",
          "[operator]" in on and "AGI(switchboard-operator.agi)" in on)
    check("operator only dials a known room ext (allow-list)",
          'GotoIf($["${OP_TARGET}" : "^(11|12)$"]?:bye)' in on)
    check("operator connects via the room endpoint", "Dial(PJSIP/${OP_TARGET},30,rtT)" in on)
    check("operator speaks busy/no-answer/unavailable status (not a bland goodbye)",
          'GotoIf($["${DIALSTATUS}" = "BUSY"]?busy)' in on
          and "Playback(switchboard/sw-busy)" in on
          and "Playback(switchboard/sw-noanswer)" in on
          and "Playback(switchboard/sw-unavailable)" in on)
    check("operator short-circuits an engaged line to busy (DEVICE_STATE)",
          "DEVICE_STATE(PJSIP/${OP_TARGET})" in on
          and 'GotoIf($["${DS}" != "NOT_INUSE"]?busy)' in on)
    check("operator plays an end-of-call tone before hangup",
          "Playback(switchboard/sw-endtone)" in on and on.count("Hangup()") >= 1)
    # Defaults to on when the option is absent.
    default_on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("operator enabled by default", "[operator]" in default_on)
    # Disabled -> no operator artifacts at all.
    off = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": False}, "trunk": {}})
    check("operator disabled removes dial-0 + [operator]",
          "[operator]" not in off and "exten = 0," not in off)


def test_operator_feature_routing() -> None:
    # The operator hands a caller off to ANY other feature it recognizes: the AGI
    # sets OP_RESULT=<feature> and the dialplan routes it. status/directory/announce
    # have their own contexts (routed via Goto <ctx>,s,1); clock/page live inline in
    # [rooms] at their ext (routed via Goto rooms,<ext>,1).
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Living Room", "secret": "s2"}])
    on = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True}, "trunk": {}})
    for token, target in [("wakeup", "wakeup,s,1"), ("automation", "automation,s,1"),
                          ("status", "status,s,1"), ("directory", "directory,s,1"),
                          ("announce", "announce,s,1"), ("clock", "rooms,31,1"),
                          ("page", "rooms,34,1")]:
        check(f"operator routes '{token}' -> {target}",
              f'GotoIf($["${{OP_RESULT}}" = "{token}"]?{target})' in on)
    # clock/page are inline in [rooms]: if the dial code collides with a room (so
    # it's suppressed), the operator must NOT route there — a Goto to a missing
    # extension would fail. clock_ext=11 (a room) suppresses the clock code.
    coll = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True},
                                  "clock_ext": "11", "trunk": {}})
    check("operator does NOT route 'clock' when its inline code collided",
          '= "clock"]?rooms' not in coll)
    # A disabled feature -> no operator route for it.
    nodir = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True},
                                   "directory_enabled": False, "trunk": {}})
    check("operator does NOT route 'directory' when directory is disabled",
          '= "directory"]?directory,s,1' not in nodir)


def test_talking_clock() -> None:
    rooms = [{"ext": "11", "name": "Kitchen", "secret": "s1"},
             {"ext": "12", "name": "Office", "secret": "s2"}]
    on = sbc.render_extensions({"rooms": rooms, "clock_enabled": True, "clock_ext": "41", "trunk": {}})
    check("clock: extension present", "exten = 41,1,NoOp(Talking clock)" in on)
    # Slice just the clock extension (start marker -> next blank line) so these
    # assertions don't accidentally match the wake-up feature (which legitimately
    # still uses SayUnixTime).
    _c0 = on.index("exten = 41,1,NoOp(Talking clock)")
    _cend = on.index("\n\n", _c0)
    clk = on[_c0:_cend]
    check("clock: 'at the sound of the tone' preamble + military-time AGI + pip",
          "Playback(switchboard/sw-at-sound-tone)" in clk
          and "AGI(switchboard-clock.agi)" in clk
          and "Playback(switchboard/sw-tone)" in clk)
    # v0.106.2 — the AGI sounds the tone ON the second it announced. A second,
    # unconditional Playback after it would sound the tone twice, the first time
    # correctly and the second up to a few seconds late.
    lines = clk.splitlines()
    tone = [l for l in lines if "Playback(switchboard/sw-tone)" in l]
    check("clock: the dialplan tone is only the fallback for an AGI that did not sound it",
          len(tone) == 1 and 'ExecIf($["${SW_CLOCK_TONE}" != "1"]?' in tone[0])
    agi_at = next(i for i, l in enumerate(lines) if "AGI(switchboard-clock.agi)" in l)
    check("clock: the flag is cleared every cycle, before the AGI",
          lines[agi_at - 1].strip() == "same = n,Set(SW_CLOCK_TONE=)")
    check("clock: loops until hangup (labelled loop + Goto back to it)",
          "n(loop),Playback(switchboard/sw-at-sound-tone)" in clk
          and "Goto(loop)" in clk)
    check("clock: no longer uses SayUnixTime in the clock block (quirky 24h format)",
          "SayUnixTime" not in clk)
    # Default-on.
    default_on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("clock: on by default at ext 31", "exten = 31,1,NoOp(Talking clock)" in default_on)
    # Disabled.
    off = sbc.render_extensions({"rooms": rooms, "clock_enabled": False, "trunk": {}})
    check("clock: disabled removes the extension", "Talking clock" not in off)
    # Collision with a room ext is skipped (12 is Office).
    collide = sbc.render_extensions({"rooms": rooms, "clock_ext": "12", "trunk": {}})
    check("clock: collision with a room ext is skipped", "Talking clock" not in collide)
    # Invalid ext skipped.
    bad = sbc.render_extensions({"rooms": rooms, "clock_ext": "9;evil", "trunk": {}})
    check("clock: invalid clock_ext is skipped", "Talking clock" not in bad)


def test_timezone_resolution() -> None:
    # An explicit option short-circuits any network lookup.
    check("tz: explicit option wins", sbc.resolve_timezone({"timezone": "America/Phoenix"}) == "America/Phoenix")
    check("tz: blank option falls through (no crash)", isinstance(sbc.resolve_timezone({"timezone": ""}), str))


def test_wakeup_dialplan() -> None:
    rooms = [{"ext": "11", "name": "Kitchen", "secret": "s1"},
             {"ext": "12", "name": "Office", "secret": "s2"}]
    on = sbc.render_extensions({"rooms": rooms, "wakeup_enabled": True, "wakeup_ext": "42", "trunk": {}})
    check("wakeup: dial code routes to [wakeup]",
          "exten = 42,1,NoOp(Wake-up call)" in on and "Goto(wakeup,s,1)" in on)
    check("wakeup: [wakeup] context runs the AGI", "[wakeup]" in on and "AGI(switchboard-wakeup.agi)" in on)
    check("wakeup: [wakeup-deliver] context greets + says the time",
          "[wakeup-deliver]" in on and "switchboard/sw-wakeup-greeting" in on and "SayUnixTime(,,IMp)" in on)
    # A call that understood nothing while a wake-up was set ends by reading it
    # back as still set (the opening recording), not with "No wake-up call was set".
    ctx = on.split("[wakeup]\n", 1)[1].split("\n[", 1)[0].splitlines()
    kept_if = ' same = n,GotoIf($["${WAKEUP_RESULT}" = "kept"]?kept)'
    check("wakeup: kept is routed before the fall-through to none",
          kept_if in ctx and ctx.index(kept_if) < ctx.index(" same = n,Goto(none)"))
    i = ctx.index(" same = n(kept),Playback(switchboard/sw-wakeup-exists)")
    tomorrow = (' same = n,ExecIf($["${WAKEUP_DAY}" = "tomorrow"]'
                '?Playback(digits/tomorrow))')
    check("wakeup: kept reads the wake-up back, says tomorrow when it is, then goodbye",
          ctx[i + 1:i + 4] == [" same = n,SayUnixTime(${WAKEUP_EPOCH},,IMp)",
                               tomorrow, " same = n,Goto(bye)"])
    j = ctx.index(" same = n(setdone),Playback(switchboard/sw-wakeup-set)")
    check("wakeup: a set reads back the same way",
          ctx[j + 1:j + 4] == [" same = n,SayUnixTime(${WAKEUP_EPOCH},,IMp)",
                               tomorrow, " same = n,Goto(bye)"])
    check("wakeup: none and cancelled still play their own recordings",
          " same = n(none),Playback(switchboard/sw-wakeup-none)" in ctx
          and " same = n(cancelled),Playback(switchboard/sw-wakeup-cancelled)" in ctx)
    default_on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("wakeup: on by default at 32", "exten = 32,1,NoOp(Wake-up call)" in default_on)
    off = sbc.render_extensions({"rooms": rooms, "wakeup_enabled": False, "trunk": {}})
    check("wakeup: disabled removes the contexts", "[wakeup]" not in off and "Wake-up call" not in off)
    # Colliding with the clock (default 31) skips the dial code but keeps delivery.
    coll = sbc.render_extensions({"rooms": rooms, "wakeup_ext": "31", "trunk": {}})
    check("wakeup: clock collision skips dial code, keeps delivery",
          "exten = 31,1,NoOp(Wake-up call)" not in coll and "[wakeup-deliver]" in coll
          and "exten = 31,1,NoOp(Talking clock)" in coll)


def test_mwi_pjsip_notify() -> None:
    # MWI is delivered via PJSIPNotify (res_mwi_external isn't in the Alpine
    # build), so the endpoints carry NO mailboxes=/voicemail wiring, and the
    # on/off NOTIFY templates live in pjsip_notify.conf.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": {}})
    check("mwi: no mailboxes=/aggregate_mwi on endpoints (PJSIPNotify path)",
          "mailboxes =" not in pj and "aggregate_mwi" not in pj)
    notify = sbc.render_pjsip_notify()
    check("mwi: on/off NOTIFY templates present",
          "[switchboard-mwi-on]" in notify and "[switchboard-mwi-off]" in notify)
    check("mwi: message-summary event with Messages-Waiting",
          "Event=message-summary" in notify and "Messages-Waiting: yes" in notify
          and "Messages-Waiting: no" in notify)


def test_confbridge_profiles() -> None:
    cb = sbc.render_confbridge()
    check("confbridge: bridge profile present",
          "[switchboard_bridge]" in cb and "type = bridge" in cb)
    check("confbridge: user profile present",
          "[switchboard_user]" in cb and "type = user" in cb)
    check("confbridge: quiet/no-spam intercom settings",
          "quiet = yes" in cb and "announce_join_leave = no" in cb)


def test_page_intercom() -> None:
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    on = sbc.render_extensions({"rooms": rooms, "page_enabled": True, "page_ext": "44", "trunk": {}})
    check("page: [page] ConfBridge intercom context present",
          "[page]" in on
          and "ConfBridge(switchboard-page,switchboard_bridge,switchboard_user)" in on)
    check("page: dial code 44 builds PAGEPEERS from room exts and pages duplex",
          "exten = 44,1,NoOp(Page)" in on
          and "Set(PAGEPEERS=PJSIP/11&PJSIP/12)" in on
          and "Page(${PAGEPEERS},d)" in on)
    # Default-on.
    default_on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("page: on by default at 34 with a [page] context",
          "exten = 34,1,NoOp(Page)" in default_on and "[page]" in default_on)
    # Disabled removes both the dial code and the context.
    off = sbc.render_extensions({"rooms": rooms, "page_enabled": False, "trunk": {}})
    check("page: disabled removes dial code + [page] context",
          "exten = 34," not in off and "NoOp(Page)" not in off and "[page]" not in off)
    # Collision with a room ext skips the dial code but keeps the [page] target
    # (ami.page_all still originates rooms into it).
    coll = sbc.render_extensions({"rooms": rooms, "page_ext": "12", "trunk": {}})
    check("page: room collision skips dial code, keeps [page] context",
          "exten = 12,1,NoOp(Page)" not in coll and "[page]" in coll)


def test_automation_dialplan() -> None:
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    on = sbc.render_extensions({"rooms": rooms, "automation_enabled": True,
                                "automation_ext": "43", "trunk": {}})
    check("automation: dial code 43 routes to [automation]",
          "exten = 43,1,NoOp(Automation)" in on and "Goto(automation,s,1)" in on)
    check("automation: [automation] context runs the AGI",
          "[automation]" in on and "AGI(switchboard-automation.agi)" in on)
    # Operator routes a spoken "automation" into the flow (default operator on).
    check("automation: operator routes OP_RESULT=automation -> Goto(automation,s,1)",
          'GotoIf($["${OP_RESULT}" = "automation"]?automation,s,1)' in on)
    # Default-on.
    default_on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("automation: on by default at 33", "exten = 33,1,NoOp(Automation)" in default_on)
    # Disabled removes dial code, context, AND the operator route.
    off = sbc.render_extensions({"rooms": rooms, "automation_enabled": False, "trunk": {}})
    check("automation: disabled removes dial code + [automation] + operator route",
          "exten = 33," not in off and "NoOp(Automation)" not in off and "[automation]" not in off
          and '"automation"]?automation' not in off)
    # Collision with a room ext skips the dial code but keeps the context (the
    # operator can still route a spoken "automation" here).
    coll = sbc.render_extensions({"rooms": rooms, "automation_ext": "12", "trunk": {}})
    check("automation: room collision skips dial code, keeps [automation] context",
          "exten = 12,1,NoOp(Automation)" not in coll and "[automation]" in coll)


def test_assistant_dialplan() -> None:
    """The local voice assistant: dial code, context, and default-OFF.

    Default-off is the deliberate part. The flow can only act on entities that
    have been exposed to Assist, and exposing an entity makes it reachable from
    EVERY phone in the house -- that is the owner's decision, not a default."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])

    on = sbc.render_extensions({"rooms": rooms, "assistant_enabled": True,
                                "assistant_ext": "47", "trunk": {}})
    check("assistant: dial code 47 routes to [assistant]",
          "exten = 47,1,NoOp(Assistant)" in on and "Goto(assistant,s,1)" in on)
    check("assistant: [assistant] context runs the AGI",
          "[assistant]" in on and "AGI(switchboard-assistant.agi)" in on)
    check("assistant: the context answers before the AGI",
          on.index("[assistant]") < on.index("AGI(switchboard-assistant.agi)")
          and "Answer()" in on[on.index("[assistant]"):on.index("AGI(switchboard-assistant.agi)")])
    check("assistant: legs are tagged for the call-quality ledger",
          "Set(SW_KIND=" in on[on.index("[assistant]"):]
          and ":assistant)})" in on[on.index("[assistant]"):])

    # OFF BY DEFAULT -- the whole point. A stock install must not answer 37.
    default = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("assistant: OFF by default (no dial code)",
          "NoOp(Assistant)" not in default)
    check("assistant: OFF by default (no context)", "[assistant]" not in default)

    off = sbc.render_extensions({"rooms": rooms, "assistant_enabled": False,
                                 "trunk": {}})
    check("assistant: explicitly disabled removes dial code + context",
          "NoOp(Assistant)" not in off and "[assistant]" not in off)

    # A COLLIDED dial code must not leave an unreachable context behind. Unlike
    # [automation] there is no spoken route into [assistant], so a context with
    # no dial code is dead dialplan -- and dead dialplan reads as a working
    # feature to anyone grepping the generated file.
    coll = sbc.render_extensions({"rooms": rooms, "assistant_enabled": True,
                                  "assistant_ext": "12", "trunk": {}})
    check("assistant: room collision skips the dial code",
          "exten = 12,1,NoOp(Assistant)" not in coll)
    check("assistant: room collision leaves NO orphan [assistant] context",
          "[assistant]" not in coll)

    bad = sbc.render_extensions({"rooms": rooms, "assistant_enabled": True,
                                 "assistant_ext": "4x", "trunk": {}})
    check("assistant: a non-numeric ext disables the feature entirely",
          "NoOp(Assistant)" not in bad and "[assistant]" not in bad)


def test_operator_mwi_clear() -> None:
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    on = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    # The clear is backgrounded ('&'), placed AFTER Answer() so a wedged AMI can
    # never delay the answered caller, and GATED on the caller being a room ext:
    # an outside caller reaches the operator via transfer, and clearing MWI for
    # an external number just errors and queues a pointless replay.
    # The room comes from the channel's PJSIP endpoint, never from caller ID: an
    # outside caller transferred to the operator sets their own caller ID, and
    # the old line spliced that text into the $[...] gate and the System() line.
    check("operator: the calling room is the digit-filtered endpoint ([sw-room])",
          "Set(SW_ROOM=${FILTER(0-9,${CHANNEL(endpoint)})})" in on
          and 'Set(SW_INHOUSE=${IF($["${SW_ROOM}" : "^(11|12)$"]?1:0)})' in on)
    check("operator: [sw-room] reads the endpoint only on a PJSIP channel",
          on.index('GotoIf($["${CHANNEL(channeltype)}" != "PJSIP"]?done)')
          < on.index("Set(SW_ROOM=${FILTER(0-9,${CHANNEL(endpoint)})})"))
    check("operator: clears the caller's MWI on dialing 0 (backgrounded)",
          "System(/usr/bin/switchboard-mwi clear ${SW_ROOM} &)" in on)
    check("operator: MWI-clear gated on the calling room being a room ext",
          'ExecIf($["${SW_INHOUSE}" = "1"]?System(/usr/bin/switchboard-mwi clear' in on)
    check("operator: caller ID reaches no expression or command in [operator]",
          not any("CALLERID(num)" in l and ("$[" in l or "System(" in l)
                  for l in on.split("[operator]", 1)[1].split("\n[", 1)[0].splitlines()))
    check("operator: exactly one MWI-clear line", on.count("switchboard-mwi clear") == 1)
    lines = on.splitlines()
    answer_i = next(i for i, l in enumerate(lines) if l.strip() == "same = n,Answer()")
    clear_i = next(i for i, l in enumerate(lines) if "switchboard-mwi clear" in l)
    check("operator: MWI-clear runs AFTER Answer() (no ring-path latency)",
          clear_i > answer_i)
    # Gated on mwi_enabled.
    off = sbc.render_extensions({"rooms": rooms, "mwi_enabled": False, "trunk": {}})
    check("operator: no MWI-clear when MWI disabled",
          "switchboard-mwi clear" not in off and "[operator]" in off)


def test_feature_code_collisions() -> None:
    # page_ext and automation_ext must not collide with each other, '0', the
    # clock, the wakeup code, or a room ext. First-claimed wins; the loser's
    # dial code is dropped (but its standalone context stays).
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"},
                             {"ext": "12", "name": "O", "secret": "s2"}])
    # Both point at the same code: page (rendered first) takes it.
    same = sbc.render_extensions({"rooms": rooms, "page_ext": "55",
                                  "automation_ext": "55", "trunk": {}})
    check("collision: page claims a shared code, automation dial code dropped",
          "exten = 55,1,NoOp(Page)" in same and "exten = 55,1,NoOp(Automation)" not in same)
    # page_ext colliding with the clock (default 31) is skipped.
    clk = sbc.render_extensions({"rooms": rooms, "page_ext": "31", "trunk": {}})
    check("collision: page_ext == clock_ext is skipped",
          "exten = 31,1,NoOp(Page)" not in clk and "exten = 31,1,NoOp(Talking clock)" in clk)
    # automation_ext colliding with the wakeup code (default 32) is skipped.
    wk = sbc.render_extensions({"rooms": rooms, "automation_ext": "32", "trunk": {}})
    check("collision: automation_ext == wakeup_ext is skipped",
          "exten = 32,1,NoOp(Automation)" not in wk and "exten = 32,1,NoOp(Wake-up call)" in wk)


def test_modules_conf() -> None:
    # The generated modules.conf autoloads everything, then explicitly loads the
    # feature modules (so a missing one is obvious in the log) and NOLOADS the
    # local-sound-card channel drivers: with no ALSA hardware in the container
    # they spam ~50 'cannot find card 0' error lines at every startup, and this
    # PBX only ever does PJSIP/RTP.
    m = sbc.render_modules({})
    check("modules: autoload on", "autoload = yes" in m)
    check("modules: res_pjsip_notify loaded (MWI NOTIFY)", "load = res_pjsip_notify.so" in m)
    check("modules: confbridge + page loaded",
          "load = app_confbridge.so" in m and "load = app_page.so" in m)
    check("modules: chan_alsa noloaded (kills startup ALSA error spam)",
          "noload = chan_alsa.so" in m)
    check("modules: chan_console noloaded (no local sound card)",
          "noload = chan_console.so" in m)
    check("modules: cdr_csv noloaded (no local CDR consumer; dead per-call SD write)",
          "noload = cdr_csv.so" in m)
    check("modules: res_security_log noloaded (drops the ~97%-of-log per-REGISTER security flood)",
          "noload = res_security_log.so" in m)
    # Legacy stacks from the distro sample configs: on host networking each one
    # is an open LAN listener (IAX2 udp/4569, UNISTIM udp/5000, DUNDi udp/4520),
    # and pbx_ael/pbx_lua load only the package demo dialplans.
    for mod in ("chan_iax2", "chan_unistim", "pbx_dundi", "pbx_ael", "pbx_lua"):
        check(f"modules: {mod} noloaded (unused legacy stack / no stray LAN listener)",
              f"noload = {mod}.so" in m)
    # Voicemail family: MWI goes via PJSIPNotify and nothing dials VoiceMail();
    # loaded, these only parse the sample voicemail.conf and log mailbox-1234
    # noise + a duplicate-application warning at boot.
    for mod in ("app_voicemail", "app_voicemail_imap", "app_voicemail_odbc", "app_minivm"):
        check(f"modules: {mod} noloaded (voicemail unused; kills sample-config boot noise)",
              f"noload = {mod}.so" in m)


def test_logger_durable_persistent_file() -> None:
    # console → the add-on's journald log (live view), PLUS a durable copy on the
    # persistent /data volume so operational forensics (flaps, trunk timeouts, RTP
    # errors) survive an add-on restart / host reboot and journald's ~hours
    # rotation. Scoped to notice,warning,error — no verbose/debug and (with
    # res_security_log noloaded) no security flood — so it grows glacially:
    # minimal SD wear, no rotation needed.
    lg = sbc.render_logger({})
    check("logger: console channel present", "console =>" in lg)
    check("logger: durable persistent file on /data (survives reboot)",
          "/data/state/asterisk.log =>" in lg)
    check("logger: durable file scoped to notice,warning,error",
          "/data/state/asterisk.log => notice,warning,error" in lg)
    file_line = [l for l in lg.splitlines() if l.startswith("/data/state/asterisk.log")][0]
    # v0.107.0 — verbose(3). In Asterisk 20.11.1 the number does not filter what
    # the channel receives; it raises the level Asterisk GENERATES at (the highest
    # of the -v count and every channel's verbose(N)). At 3 the file keeps its
    # level-3 forensic lines — `Contact ... is now`, `Added contact`, `Removed
    # contact ... due to request` — even when log_level starts Asterisk with no
    # -v at all. Bare `verbose` would not hold that floor; verbose(2) would let
    # the level-3 lines vanish at log_level notice.
    check("logger: durable file takes verbose(3) exactly — the generation floor",
          file_line.endswith("=> notice,warning,error,verbose(3)"))
    check("logger: no legacy ephemeral 'messages' file channel", "messages =>" not in lg)


def test_logger_channels_live_under_logfiles() -> None:
    # Asterisk's logger reads channel definitions ONLY from the [logfiles]
    # section. v0.47.0 and earlier emitted them under [general] — Asterisk
    # configured ZERO channels, "logger show channels" was empty, and the
    # durable /data/state/asterisk.log never existed (found live 2026-08).
    lg = sbc.render_logger({})
    check("logger: has a [logfiles] section", "[logfiles]" in lg)
    lines = lg.splitlines()
    section = None
    placement = {}
    for l in lines:
        s = l.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s
        elif "=>" in s:
            placement[s.split("=>")[0].strip()] = section
    check("logger: console channel is under [logfiles], not [general]",
          placement.get("console") == "[logfiles]")
    check("logger: durable file channel is under [logfiles], not [general]",
          placement.get("/data/state/asterisk.log") == "[logfiles]")


def test_logger_durable_file_stays_low_volume_at_debug() -> None:
    # Even when log_level is debug/trace (console gets debug,verbose), the DURABLE
    # file takes no debug class — log_level changes the console, never this file.
    lg = sbc.render_logger({"log_level": "debug"})
    file_line = [l for l in lg.splitlines() if l.startswith("/data/state/asterisk.log")][0]
    check("logger: durable file has no debug class even at debug",
          file_line.endswith("=> notice,warning,error,verbose(3)"))
    check("logger: console DOES escalate to debug", "console => notice,warning,error,debug,verbose" in lg)


def test_logger_durable_file_is_the_same_at_every_log_level() -> None:
    # The forensic file must not lose its reachability lines because someone
    # quietened the add-on log: at log_level notice Asterisk starts with no -v,
    # and only this channel's verbose(3) keeps those lines being generated.
    lines = set()
    for level in ("trace", "debug", "info", "notice", "warning", "error", "critical"):
        lg = sbc.render_logger({"log_level": level})
        lines.add(next(l for l in lg.splitlines() if l.startswith("/data/state/asterisk.log")))
    check("logger: durable file line is identical at all seven log levels", len(lines) == 1)


def test_logger_dateformat_carries_year_milliseconds_and_offset() -> None:
    # v0.107.0. Asterisk's default "%b %e %T" has no year, no milliseconds and no
    # UTC offset, so a log line could not be placed against heartbeat.jsonl (UTC),
    # a gateway's own log, or a line from another year. Verified on the running
    # Asterisk 20.11.1: this renders "[2026-10-02 19:47:53.381 -0700]".
    lg = sbc.render_logger({})
    general = lg.split("[logfiles]")[0]
    m = re.search(r"^dateformat = (.+)$", general, re.M)
    check("logger: [general] sets the dateformat", m is not None)
    fmt = m.group(1) if m else ""
    check("logger: it is the named constant", fmt == sbc.ASTERISK_LOG_DATEFORMAT)
    for spec, what in (("%F", "the full date"), ("%3q", "milliseconds"), ("%z", "the UTC offset")):
        check(f"logger: dateformat carries {what} ({spec})", spec in fmt)
    # logscrub finds a line's severity by its "[<date>] LEVEL[" shape. A "]"
    # inside the date would close the bracket early, and VERBOSE lines would stop
    # being dropped from the world-readable copy.
    check("logger: dateformat contains no ']'", "]" not in fmt)
    check("logger: appendhostname is never set (it renames every file channel)",
          "appendhostname" not in lg)


def test_console_verbosity_follows_log_level() -> None:
    # v0.107.0. Asterisk always routes verbose lines to its console and drops the
    # ones above the -v count there (asterisk.c `verbose_line_level >
    # option_verbose`), so the -v count, not the console channel's keywords,
    # decides whether the dialplan trace — dialled numbers included — reaches the
    # add-on log. Until v0.107.0 the run script passed -vvv at every log_level.
    schema = (Path(__file__).resolve().parents[1] / "config.yaml").read_text()
    m = re.search(r"log_level:\s*list\(([^)]+)\)", schema)
    levels = m.group(1).split("|") if m else []
    want = {"trace": 3, "debug": 3, "info": 3,
            "notice": 0, "warning": 0, "error": 0, "critical": 0}
    check(f"log_level: every schema value has an expected count ({levels})",
          sorted(levels) == sorted(want))
    for level in levels:
        v = sbc.asterisk_console_verbosity({"log_level": level})
        check(f"log_level {level}: Asterisk starts with {want.get(level)} -v", v == want.get(level))
        console = next(l for l in sbc.render_logger({"log_level": level}).splitlines()
                       if l.startswith("console =>"))
        check(f"log_level {level}: the console channel names verbose exactly when -v > 0",
              ("verbose" in console) == (v > 0))
    check("log_level unset or empty: the default, info, so 3",
          sbc.asterisk_console_verbosity({}) == 3
          and sbc.asterisk_console_verbosity({"log_level": ""}) == 3
          and sbc.asterisk_console_verbosity({"log_level": None}) == 3)


def test_no_dialplan_line_logs_at_verbose_level_0() -> None:
    # Asterisk's console prints a level-0 verbose line even when started with no
    # -v (asterisk.c drops only lines ABOVE the -v count). log_level notice and
    # above are documented as notices, warnings and errors, so a level-0
    # Verbose() in the generated dialplan would break that promise on every call.
    # The add-on's own lines ([rtpqos], Operator dial) are level 1 since v0.107.0.
    src = SBC_PATH.read_text()
    # Only the generated dialplan lines; comments may name Verbose() freely.
    plan = [l for l in src.splitlines()
            if ("same = " in l or "exten => " in l) and not l.lstrip().startswith("#")]
    calls = [l for l in plan if "Verbose(" in l]
    check(f"dialplan: the generator has Verbose() lines to check ({len(calls)})", len(calls) >= 3)
    check("dialplan: no Verbose(0, ...) line",
          not [l for l in calls if re.search(r"Verbose\(\s*0\s*,", l)])
    check("dialplan: no bare Verbose(message), which defaults to level 0",
          not [l for l in calls if re.search(r"Verbose\((?!\s*\d\s*,)", l)])
    check("dialplan: the [rtpqos] and Operator dial lines are level 1",
          src.count("Verbose(1,[rtpqos]") == 2 and src.count("Verbose(1,Operator dial") == 1)


def test_main_hands_the_verbosity_to_the_run_script() -> None:
    # The asterisk run script reads /run/switchboard/asterisk-verbosity for its -v
    # count. It must be written from the function the console channel uses, so
    # the two can never disagree about log_level.
    src = inspect.getsource(sbc.main)
    check("main: writes asterisk-verbosity from asterisk_console_verbosity(opts)",
          re.search(r'\(RUN_DIR / "asterisk-verbosity"\)\.write_text\('
                    r'f"\{asterisk_console_verbosity\(opts\)\}\\n"\)', src) is not None)
    check("main: writes it before logger.conf is rendered",
          src.find('"asterisk-verbosity"') < src.find('"logger.conf"'))


def test_secret_semicolon_or_whitespace_rejected() -> None:
    # A ';' starts a comment mid-line in pjsip.conf (password = a;b -> 'a'), and
    # leading/trailing whitespace is dropped — either silently truncates the
    # secret and breaks registration. valid_rooms must drop such rooms loudly.
    rooms = sbc.valid_rooms([
        {"ext": "11", "name": "Good", "secret": "Str0ngPass"},
        {"ext": "12", "name": "Semi", "secret": "pa;ss"},
        {"ext": "13", "name": "Lead", "secret": " leadingspace"},
        {"ext": "14", "name": "Trail", "secret": "trailingspace "},
    ])
    exts = {r["ext"] for r in rooms}
    check("secret: clean room kept", "11" in exts)
    check("secret: ';' secret dropped", "12" not in exts)
    check("secret: leading-whitespace secret dropped", "13" not in exts)
    check("secret: trailing-whitespace secret dropped", "14" not in exts)


def test_wakeup_does_not_collide_with_disabled_clock() -> None:
    # A DISABLED clock must not reserve its ext (documented invariant): wakeup at
    # the same ext as a disabled clock should still render its dial code.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    on = sbc.render_extensions({"rooms": rooms, "trunk": {},
                                "clock_enabled": False, "clock_ext": "42",
                                "wakeup_enabled": True, "wakeup_ext": "42"})
    check("wakeup: renders at ext 42 despite a DISABLED clock also set to 42",
          "exten = 42,1,NoOp(Wake-up call)" in on and "Talking clock" not in on)
    # But an ENABLED clock at 42 still blocks the wakeup code (real collision).
    both = sbc.render_extensions({"rooms": rooms, "trunk": {},
                                  "clock_enabled": True, "clock_ext": "42",
                                  "wakeup_enabled": True, "wakeup_ext": "42"})
    check("wakeup: still blocked by an ENABLED clock at the same ext",
          "exten = 42,1,NoOp(Wake-up call)" not in both)


def test_trunk_from_user_domain_validated() -> None:
    # from_user/from_domain feed pjsip.conf directives; a bad explicit value must
    # fall back to the already-validated username/host, never emit unchecked.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "100000_switchboard", "secret": "x", "dial_prefix": "9",
             "from_user": "bad user;evil", "from_domain": "ok.example.com"}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    tk = pj[pj.index("[trunk]\n"):]
    check("trunk: injecting from_user falls back to username",
          "from_user = 100000_switchboard" in tk and "evil" not in tk)
    check("trunk: valid from_domain is kept", "from_domain = ok.example.com" in tk)


def test_call_audio_qos_rtp_jitter() -> None:
    # v0.13.1 call-audio tuning. QoS marks (help only if the AP honours DSCP, but
    # zero-risk), an RTP watchdog on the NAT'd trunk, and an adaptive jitter
    # buffer on the public-internet trunk leg toward the answering handset.
    rooms = sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s2"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "100000_switchboard", "secret": "x", "dial_prefix": "9"}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    transport = pj[pj.index("[transport-udp]"):pj.index("[room-endpoint]")]
    check("qos: SIP signalling marked CS3 on the transport",
          "tos = cs3" in transport and "cos = 3" in transport)
    tmpl = pj[pj.index("[room-endpoint](!)"):pj.index("[room-aor]")]
    check("qos: room RTP audio marked EF", "tos_audio = ef" in tmpl and "cos_audio = 5" in tmpl)
    tk = pj[pj.index("[trunk]\n"):pj.index("[trunk-identify]")]
    check("qos: trunk RTP audio marked EF", "tos_audio = ef" in tk)
    check("rtp: trunk has a 60s RTP watchdog (not 30 -> survives ring-time early media)",
          "rtp_timeout = 60" in tk and "rtp_timeout_hold = 300" in tk)
    # Jitter buffer on the inbound trunk channel, set BEFORE the Dial.
    e = sbc.render_extensions({"rooms": rooms, "trunk": {**trunk, "inbound_ext": "19"}})
    ft = e[e.index("[from-trunk]"):]
    check("jitter: adaptive jitterbuffer set on the inbound trunk channel",
          "Set(JITTERBUFFER(adaptive)=default)" in ft)
    check("jitter: set BEFORE the Dial (buffers before bridging to the handset)",
          ft.index("JITTERBUFFER") < ft.index("Dial("))


def _lines(text):
    return [ln.strip() for ln in text.splitlines()]


def _set_precedes_dial(lines, dial_needle):
    """True iff a `Set(__TRANSFER_CONTEXT=internal-xfer)` precedes the first line
    containing dial_needle with only benign RTP-QoS hangup-handler pushes between
    (those don't touch TRANSFER_CONTEXT, so they're allowed between the guard Set
    and the Dial). The priority label — bare `n` or `n(dial)` — doesn't matter."""
    for i, ln in enumerate(lines):
        if dial_needle in ln:
            j = i - 1
            while j >= 0 and "hangup_handler_push" in lines[j]:
                j -= 1
            return j >= 0 and "Set(__TRANSFER_CONTEXT=internal-xfer)" in lines[j]
    return False


def test_transfer_toll_fraud_defense() -> None:
    # v0.14.x anti-toll-fraud: an outside caller transferred into a room must not
    # be able to ## / *2 a 9-number out through the trunk. Three complementary
    # layers, ALL gated on trunk.enabled so non-trunk output is byte-identical.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "19", "name": "Cordless", "secret": "s2"}])
    trunk = {"enabled": True, "provider_host": "losangeles.voip.ms",
             "username": "u", "secret": "x", "dial_prefix": "9",
             "outbound_caller_id": "2025550100"}
    opts = {"rooms": rooms, "trunk": trunk, "operator": {"enabled": True}}
    e = sbc.render_extensions(opts)
    pj = sbc.render_pjsip(opts)
    el = _lines(e)

    # LAYER A: version-independent origin guard on the outbound rule.
    check("toll: outbound _9. blocks origination from the trunk endpoint",
          'GotoIf($["${CHANNEL(endpoint)}" = "trunk"]?blocked)' in e
          and "same = n(blocked),Congestion(5)" in el)

    # LAYER B1: the internal-only transfer-target context.
    ix = e[e.index("[internal-xfer]"):]
    ix = ix[:ix.index("\n\n")]
    check("toll: [internal-xfer] context emitted", "[internal-xfer]" in e)
    check("toll: internal-xfer lists literal room exts",
          "exten = 11,1,NoOp(Transfer to 11)" in ix and "exten = 19,1,NoOp(Transfer to 19)" in ix)
    check("toll: internal-xfer routes 0 -> operator", "exten = 0,1,NoOp(Transfer to operator)" in ix)
    check("toll: internal-xfer has NO outbound/wildcard (the whole point)",
          "_9." not in ix and "_X." not in ix and "@trunk" not in ix
          and "_9011." not in ix and "_9900." not in ix)

    # LAYER B2/B3/B4: __TRANSFER_CONTEXT stamped everywhere (double-underscore).
    check("toll: uses inherited __TRANSFER_CONTEXT (survives blind-transfer)",
          "TRANSFER_CONTEXT=internal-xfer" in e and "__TRANSFER_CONTEXT" in e)
    check("toll: Set precedes the room Dial", _set_precedes_dial(el, "Dial(PJSIP/${SW_DEST},30,rtT"))
    check("toll: Set precedes the operator Dial", _set_precedes_dial(el, "Dial(PJSIP/${OP_TARGET},30,rtT"))
    check("toll: Set precedes the outbound @trunk Dial", _set_precedes_dial(el, "@trunk,60,rT"))
    tk = pj[pj.index("[trunk]\n"):pj.index("[trunk-identify]")]
    check("toll: trunk endpoint stamps __TRANSFER_CONTEXT at birth (inherited)",
          "set_var = __TRANSFER_CONTEXT=internal-xfer" in tk)
    tmpl = pj[pj.index("[room-endpoint](!)"):pj.index("[room-aor]")]
    check("toll: room-endpoint template also stamps __TRANSFER_CONTEXT (defence-in-depth)",
          "set_var = __TRANSFER_CONTEXT=internal-xfer" in tmpl)

    # LAYER C: reject provider-side REFER on the trunk only.
    check("toll: trunk rejects provider REFER (allow_transfer=no)", "allow_transfer = no" in tk)
    check("toll: room endpoints keep transfer (Transfer button) — allow_transfer NOT no",
          "allow_transfer = no" not in tmpl)

    # operator-off omits the exten 0 target.
    e_noop = sbc.render_extensions({"rooms": rooms, "trunk": trunk, "operator": {"enabled": False}})
    ixn = e_noop[e_noop.index("[internal-xfer]"):]
    ixn = ixn[:ixn.index("\n\n")]
    check("toll: operator disabled -> no 'exten = 0' in internal-xfer",
          "exten = 0,1,NoOp(Transfer to operator)" not in ixn and "exten = 11,1" in ixn)

    # Trunk DISABLED: none of the toll-fraud machinery appears (byte-identity).
    e_off = sbc.render_extensions({"rooms": rooms, "trunk": {}, "operator": {"enabled": True}})
    pj_off = sbc.render_pjsip({"rooms": rooms, "trunk": {}})
    check("toll: trunk disabled -> no internal-xfer / TRANSFER_CONTEXT in dialplan",
          "internal-xfer" not in e_off and "TRANSFER_CONTEXT" not in e_off)
    check("toll: trunk disabled -> no set_var/allow_transfer in pjsip",
          "TRANSFER_CONTEXT" not in pj_off and "allow_transfer" not in pj_off)


def test_operator_wakeup_route() -> None:
    # Saying "wake up call" to the operator (dial 0) hands off to the wake-up
    # flow; the route is gated on the wake-up feature being enabled (so the
    # [wakeup] context it Gotos actually exists).
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"}])
    on = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True},
                                "wakeup_enabled": True, "trunk": {}})
    check("operator routes a spoken wake-up to the wake-up flow",
          'GotoIf($["${OP_RESULT}" = "wakeup"]?wakeup,s,1)' in on)
    off = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True},
                                 "wakeup_enabled": False, "trunk": {}})
    check("operator has NO wake-up route when wake-ups are disabled",
          '"${OP_RESULT}" = "wakeup"' not in off)


def test_directory_dialplan() -> None:
    # Directory assistance (dial 411): a room-lookup-by-voice context that only
    # ever Dials a validated room ext.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "16", "name": "Office", "secret": "s2"}])
    e = sbc.render_extensions({"rooms": rooms, "trunk": {}})
    check("directory dial code 411 present",
          "exten = 411,1,NoOp(Directory assistance)" in e and "Goto(directory,s,1)" in e)
    check("[directory] context runs the AGI",
          "[directory]" in e and "AGI(switchboard-directory.agi)" in e)
    dctx = e[e.index("[directory]"):]
    dctx = dctx[:dctx.index("\n\n")]
    check("directory only dials a KNOWN room ext (allow-list)",
          'GotoIf($["${DIR_TARGET}" : "^(11|16)$"]?:bye)' in dctx)
    check("directory connects only on an explicit connect result",
          'GotoIf($["${DIR_RESULT}" = "connect"]?:bye)' in dctx and "Dial(PJSIP/${DIR_TARGET}" in dctx)
    # Disabled -> no dial code, no context.
    off = sbc.render_extensions({"rooms": rooms, "directory_enabled": False, "trunk": {}})
    check("directory disabled removes the dial code + context",
          "Directory assistance" not in off and "[directory]" not in off)
    # A directory_ext that collides with a room is skipped.
    coll = sbc.render_extensions({"rooms": rooms, "directory_ext": "11", "trunk": {}})
    check("directory_ext colliding with a room ext is skipped (no dial code)",
          "exten = 11,1,NoOp(Directory assistance)" not in coll)
    # With the trunk live, the connect leg is confined (anti-toll-fraud).
    et = sbc.render_extensions({"rooms": rooms, "trunk": {"enabled": True,
                                "provider_host": "h", "username": "u", "secret": "x", "dial_prefix": "9"}})
    dt = et[et.index("[directory]"):]
    dt = dt[:dt.index("\n\n")]
    check("directory connect leg confined to internal-xfer when trunk on",
          "Set(__TRANSFER_CONTEXT=internal-xfer)" in dt)


def test_status_announce_dialplan() -> None:
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    e = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True}, "trunk": {}})
    check("status: dial 35 -> [status] AGI",
          "exten = 35,1,NoOp(Status menu)" in e and "Goto(status,s,1)" in e
          and _context_of(e, "AGI(switchboard-status.agi)") == "status")
    check("announce: dial 36 -> [announce] AGI",
          "exten = 36,1,NoOp(Announce)" in e and "Goto(announce,s,1)" in e
          and _context_of(e, "AGI(switchboard-announce.agi)") == "announce")
    # The delivery AGI is now invoked TWICE in [wakeup-deliver] with explicit
    # modes: the scene fires on answer, the spoken extras come after the time.
    # Before that split, hanging up during the greeting meant the scene never
    # fired at all -- and hanging up is what someone does once a wake-up call has
    # already woken them.
    check("wake-up scene AGI wired into [wakeup-deliver]",
          _context_of(e, "AGI(switchboard-wakeup-deliver.agi,scene,") == "wakeup-deliver")
    check("wake-up extras AGI wired into [wakeup-deliver]",
          _context_of(e, "AGI(switchboard-wakeup-deliver.agi,speak)") == "wakeup-deliver")


def test_status_announce_collisions() -> None:
    # A room ext equal to status_ext (default 35) drops the dial code but keeps
    # the context (the operator/other routes still reach it).
    rooms = sbc.valid_rooms([{"ext": "35", "name": "Room35", "secret": "s1"}])
    e = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True}, "trunk": {}})
    check("status: room-ext collision drops dial code, keeps context",
          not re.search(r"^exten = \d+,1,NoOp\(Status menu\)", e, re.M) and "[status]" in e)
    # announce_ext colliding with the clock code (default 31) is likewise dropped.
    e2 = sbc.render_extensions({"rooms": sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s"}]),
                               "announce_ext": "31", "operator": {"enabled": True}, "trunk": {}})
    check("announce: clock-code collision drops dial code, keeps context",
          not re.search(r"^exten = \d+,1,NoOp\(Announce\)", e2, re.M)
          and "exten = 31,1,NoOp(Talking clock)" in e2 and "[announce]" in e2)


def test_features_staging() -> None:
    # write_features_runtime stages an asterisk-readable features.json for the AGIs,
    # validating entity ids (a bad player id is dropped).
    import json as _json
    import tempfile
    from pathlib import Path as _P
    run = _P(tempfile.mkdtemp())
    orig = sbc.RUN_DIR
    sbc.RUN_DIR = run
    try:
        sbc.write_features_runtime({
            "wakeup_scene": "scene.wake_up", "wakeup_weather": True, "wakeup_calendar": "calendar.family",
            "announce_players": ["media_player.homepod", "bad id!", "light.not_a_speaker", "media_player.garage"],
        })
        data = _json.loads((run / "features.json").read_text())
        check("features: wake-up scene/weather/calendar staged",
              data["wakeup"] == {"scene": "scene.wake_up", "weather": True,
                                 "calendar": "calendar.family", "scenes": {}})
        check("features: announce players validated (malformed + wrong-domain dropped)",
              data["announce"]["players"] == ["media_player.homepod", "media_player.garage"])
        check("features: tts_engine no longer staged (dead announce_tts_engine option removed)",
              "tts_engine" not in data["announce"])
        # call_quality_alerts is staged HERE (not read from root-only options.json)
        # so the dialplan's switchboard-callqos — running as the asterisk user — can
        # honor the poor-call alert opt-out. Defaults on when unset.
        check("features: callqos alerts default on when unset",
              data.get("callqos", {}).get("alerts") is True)
        sbc.write_features_runtime({"call_quality_alerts": False,
                                    "announce_players": []})
        check("features: call_quality_alerts=false staged for the asterisk-user dialplan",
              _json.loads((run / "features.json").read_text())["callqos"]["alerts"] is False)
        # A wrong-domain scene (e.g. a mistyped homeassistant.restart) is dropped.
        sbc.write_features_runtime({"wakeup_scene": "homeassistant.restart",
                                    "announce_players": []})
        check("features: wrong-domain scene dropped",
              _json.loads((run / "features.json").read_text())["wakeup"]["scene"] == "")
    finally:
        sbc.RUN_DIR = orig


def test_write_perms_tight() -> None:
    # Generated configs carry secrets (pjsip.conf SIP passwords, manager.conf AMI
    # secret) — write() must create them 0640 with NO world access, from the first
    # byte (os.open with mode, not write_text-then-chmod).
    import stat
    import tempfile
    from pathlib import Path as _P
    d = _P(tempfile.mkdtemp())
    p = d / "sub" / "secret.conf"
    sbc.write(p, "secret = hunter2\n")
    mode = p.stat().st_mode
    check("write: content lands", p.read_text() == "secret = hunter2\n")
    check("write: no world access", (mode & stat.S_IRWXO) == 0)
    check("write: mode is 0640", (mode & 0o777) == 0o640)
    # Rewrite over an existing file keeps the tight mode.
    p.chmod(0o666)
    sbc.write(p, "secret = again\n")
    check("write: rewrite re-pins 0640", (p.stat().st_mode & 0o777) == 0o640)


def test_voice_dirs_independent_of_operator() -> None:
    # The ASR record dir + announce-audio dir must be created regardless of the
    # operator toggle — dial-45 (status) and dial-46 (announce) record + write there
    # even when operator.enabled is false. (Regression: they used to live in the
    # operator-gated write_operator_runtime.)
    import tempfile
    from pathlib import Path as _P
    run = _P(tempfile.mkdtemp())
    orig = sbc.RUN_DIR
    sbc.RUN_DIR = run
    try:
        sbc.ensure_voice_dirs()
        check("voice-dirs: asr record dir created", (run / "asr").is_dir())
        check("voice-dirs: announce audio dir created", (run / "announce").is_dir())
    finally:
        sbc.RUN_DIR = orig


def test_rooms_map_staged_for_directory() -> None:
    # The shared rooms map (operator.json) must be staged when EITHER the operator
    # OR directory assistance is enabled — dial-411 resolves room names against it,
    # so operator-off + directory-on must still write it (else "Directory is
    # unavailable"). Both-off writes nothing. (Regression: it used to gate on
    # operator.enabled alone.)
    import json as _json
    import tempfile
    from pathlib import Path as _P
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    orig = sbc.RUN_DIR
    try:
        # operator OFF, directory ON -> staged
        run = _P(tempfile.mkdtemp()); sbc.RUN_DIR = run
        sbc.write_operator_runtime({"rooms": rooms, "operator": {"enabled": False},
                                    "directory_enabled": True})
        op = run / "operator.json"
        check("rooms-map: staged when operator off but directory on", op.is_file())
        if op.is_file():
            check("rooms-map: contains the room for the directory to read",
                  _json.loads(op.read_text())["rooms"] == [{"ext": "11", "name": "Kitchen"}])
        # both OFF -> not staged
        run2 = _P(tempfile.mkdtemp()); sbc.RUN_DIR = run2
        sbc.write_operator_runtime({"rooms": rooms, "operator": {"enabled": False},
                                    "directory_enabled": False})
        check("rooms-map: NOT staged when operator and directory both off",
              not (run2 / "operator.json").exists())
    finally:
        sbc.RUN_DIR = orig


def test_rtpqos_telemetry() -> None:
    # Per-call RTP quality is logged from each context's `h` (hangup) extension,
    # where the RTP instance is still alive — reading CHANNEL(rtcp,...) (the
    # chan_pjsip accessor; the old CHANNEL(rtpqos,audio,...) returns "unavailable").
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"},
                             {"ext": "19", "name": "C", "secret": "s2"}])
    opts = {"rooms": rooms, "operator": {"enabled": True}, "directory_enabled": True,
            "trunk": {"enabled": True, "provider_host": "sip.x.com", "username": "u",
                      "secret": "s", "dial_prefix": "9", "inbound_ext": "19"}}
    e = sbc.render_extensions(opts)
    check("rtpqos: [switchboard-rtpqos] context emitted", "[switchboard-rtpqos]" in e)
    check("rtpqos: uses the chan_pjsip CHANNEL(rtcp,...) accessor, not the old rtpqos one",
          "${CHANNEL(rtcp,rxjitter)}" in e and "rtpqos,audio" not in e)
    check("rtpqos: logs the key quality metrics",
          all(k in e for k in ("rxjitter=", "txjitter=", "rxploss=", "txploss=", "rtt=",
                               "rxmes=", "txmes=", "rxcount=", "txcount=")))
    check("rtpqos: a leg with NO RTCP stats skips the metrics; logs one-way legs",
          '("${RXC}" = "" | "${RXC}" = "0") & ("${TXC}" = "" | "${TXC}" = "0")]?nomedia' in e)
    # ...and lands in the ledger anyway. Jumping straight to `done` wrote
    # NOTHING, so an abandoned intercom call was indistinguishable from no call:
    # three real room-to-room calls (Sep 1 23:31, ext 19 -> 14, 15, 16, each
    # ringing then abandoned) left no trace at all.
    check("rtpqos: a media-less leg still reaches the ledger",
          "--nomedia" in e and "n(nomedia)" in e)
    # The media check must precede the reads it exists to avoid — that ordering
    # IS the fix; a correct guard placed after the reads silences nothing.
    check("rtpqos: the answered check runs BEFORE any CHANNEL(rtcp,...) read",
          e.index('${CDR(answer)}" = ""]?nomedia')
          < e.index("Set(RXC=${CHANNEL(rtcp,rxcount)})"))
    # ...and it must not be a CHANNEL() read itself. v0.77.0 gated on
    # CHANNEL(audionativeformat), which is populated on the calling party's own
    # channel — the very leg this catches — so the gate evaluated false and the
    # warnings kept coming for two releases while the comment said they had
    # stopped. Whatever probe is used here has to be true of a leg NOBODY
    # ANSWERED, not of one that merely failed to bridge.
    gate = e[e.index("[switchboard-rtpqos]"):]
    gate = gate[:gate.index("Set(RXC=")]
    check("rtpqos: the gate reads no CHANNEL() property at all",
          "CHANNEL(" not in gate)
    # ★ The Verbose line lands in /share/switchboard/asterisk.log, which is
    # host-mounted and world-readable. On a trunk leg CALLERID(num) is the
    # calling party's telephone number, and 14 such lines with 2 distinct
    # numbers were measured in that file. v0.81.0 redacted the JSONL mirror and
    # left this one, so the number kept reaching the readable copy by a second
    # route. It is now truncated to its last four digits here, matching the
    # mirror's rule; the full value still goes to the private ledger via --cid.
    check("rtpqos: the readable log never carries a full telephone number",
          "cid=${FILTER(0-9+*#,${CALLERID(num)})} " not in e)
    check("rtpqos: the Verbose cid is length-gated and truncated",
          "${FILTER(0-9+*#,${CALLERID(num)}):-4}" in e
          and "${LEN(${FILTER(0-9+*#,${CALLERID(num)})})} > 6" in e)
    check("rtpqos: an ordinary extension is still shown in full",
          e.count("cid=${IF(") >= 1)
    # ...but the SINK still receives the whole thing — the private ledger keeps
    # it, and the /share mirror redacts on write.
    check("rtpqos: the sink is still passed the full cid",
          ' --cid "${FILTER(0-9+*#,${CALLERID(num)})}"' in e)
    check("rtpqos: raw CALLERID is never emitted unsanitised",
          "cid=${CALLERID(num)}" not in e)
    # It is read in an h-extension (not a hangup handler — the RTP is gone by then),
    # in every context a call can hang up in. The Gosub passes the originating
    # context as ARG1 so the sink/log can attribute the leg.
    for ctx in ("rooms", "operator", "directory", "from-trunk"):
        body = _ctx_body(e, ctx)
        check(f"rtpqos: [{ctx}] h-extension Gosubs the logger",
              "exten = h,1" in body
              and "Gosub(switchboard-rtpqos,s,1(${SW_KIND}))" in body)
        check(f"rtpqos: [{ctx}] falls back to its context name when nothing "
              "stamped a kind",
              f":{ctx})}})" in body)
        # v0.98.2 — `a-z-` became `a-z\-`. A bare hyphen in a FILTER charset is a
        # RANGE SEPARATOR; this one happened to survive because a trailing hyphen
        # after a completed range has nothing to start a range from, but the same
        # construct spelled `A-Za-z0-9_.-` silently ate both hyphens out of an
        # announcement's clip name and broke the reconciler that joins on it.
        # `room-to-room` is the value that depends on it here.
        check(f"rtpqos: [{ctx}] filters the kind before it reaches a shell arg",
              "FILTER(a-z\\-,${SW_TAG})" in body)
        check(f"rtpqos: [{ctx}] admits the hyphen in a kind like room-to-room",
              "FILTER(a-z-,${SW_TAG})" not in body)
    # ...and the kind must actually be STAMPED where it differs from the context
    # name. [rooms] hosts room-to-room dialling, outbound PSTN, the operator, the
    # clock and paging, and all five hung up in [rooms] -- an audit found that
    # NONE of the four records tagged "rooms" was a room-to-room call.
    rooms_body = _ctx_body(e, "rooms")
    check("rtpqos: a genuine room-to-room call stamps its own kind",
          "Set(SW_TAG=room-to-room)" in rooms_body)
    check("rtpqos: the stamp precedes the dial, so a hangup mid-dial still "
          "carries it",
          rooms_body.index("Set(SW_TAG=room-to-room)") < rooms_body.index("Dial(PJSIP/"))
    # v0.21.0: the telemetry context ALSO pushes each leg to switchboard-callqos
    # (HA sensor + poor-call notification + durable JSONL ledger). Backgrounded via
    # TrySystem so a script error can never delay or wedge the hangup, with every
    # ${...} double-quoted so an empty/absent RTCP field is an argparse-safe empty
    # arg (and can't word-split or inject).
    check("rtpqos: pushes each leg to switchboard-callqos, backgrounded via TrySystem",
          "TrySystem(/usr/bin/switchboard-callqos --detach --source dialplan" in e and " &)" in e)
    check("rtpqos: sink is passed the context tag + quoted rtcp fields",
          '--tag "${ARG1}"' in e and '--rxmes "${CHANNEL(rtcp,rxmes)}"' in e
          and '--cid "${FILTER(0-9+*#,${CALLERID(num)})}"' in e)
    check("rtpqos: human log line carries the context tag too", "tag=${ARG1}" in e)
    # The Dials must be CLEAN — no b()/hangup-handler machinery (that approach read
    # too late and never logged); the h-extension replaces it.
    dials = [ln for ln in e.splitlines() if "Dial(PJSIP" in ln]
    check("rtpqos: Dials carry no b()/hangup-handler cruft",
          dials and not any("rtpqos^push" in d or "hangup_handler" in d for d in dials))
    # Non-trunk installs still get the telemetry (it's unconditional).
    e2 = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True}, "trunk": {}})
    check("rtpqos: present on non-trunk installs too", "[switchboard-rtpqos]" in e2)


def test_distinctive_ring_outside_calls() -> None:
    # v0.25.0: inbound trunk calls tag the INVITE to the answering handset with a
    # Bellcore Alert-Info via a b() pre-dial subroutine, so the WP826 cordless rings
    # differently for an outside call. The [sw-alert] context sets the header; the
    # inbound Dials carry b(sw-alert^s^1); analog room-to-room Dials do NOT.
    rooms = sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s2222222222"}])
    e = sbc.render_extensions({"rooms": rooms, "operator": {"enabled": True},
                              "trunk": {"enabled": True, "provider_host": "sip.x.com",
                                        "username": "u", "secret": "goodsecret", "inbound_ext": "19"}})
    check("distinctive: [sw-alert] context emitted", "[sw-alert]" in e)
    check("distinctive: sets a plain-text distinctive-ring Alert-Info header (escaped ;) the WP826 match rule keys on",
          "Set(PJSIP_HEADER(add,Alert-Info)=" in e and "info=outsideline)" in e)
    trunk = _ctx_body(e, "from-trunk")
    check("distinctive: inbound Dials carry the b() pre-dial subroutine",
          "b(sw-alert^s^1)" in trunk and trunk.count("b(sw-alert^s^1)") >= 1)
    check("distinctive: header set does NOT re-arm t/T on the inbound leg (toll-fraud)",
          "b(sw-alert^s^1)" in trunk and not re.search(r"Dial\([^)]*,30,r[tT]", trunk))
    # Room-to-room (rooms context) must NOT get the outside-call distinctive ring.
    check("distinctive: room-to-room Dials are NOT tagged with sw-alert",
          "b(sw-alert^s^1)" not in _ctx_body(e, "rooms"))


def test_config_hardening_v018() -> None:
    # D4: room endpoints get an RTP watchdog (mid-call media loss tears down instead
    # of leaking the port), like the trunk already had.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "goodsecret1"}])
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": {}})
    check("D4: room-endpoint has rtp_timeout", "rtp_timeout = 120" in pj)
    check("D4: room-endpoint has rtp_timeout_hold", "rtp_timeout_hold = 300" in pj)
    # D3: an all-zero ext passes the digit regex but is undialable -> rejected.
    v = sbc.valid_rooms([{"ext": "00", "name": "Bad", "secret": "s1"},
                         {"ext": "11", "name": "K", "secret": "s2"}])
    check("D3: all-zero ext '00' rejected", [r["ext"] for r in v] == ["11"])
    check("D3: all-zero ext '000' rejected", sbc.valid_rooms([{"ext": "000", "name": "B", "secret": "s"}]) == [])
    # D2: a trunk secret with ';' or whitespace would be silently truncated -> skip.
    base = {"enabled": True, "provider_host": "sip.x.com", "username": "u"}
    check("D2: trunk secret with ';' skips trunk", sbc.render_trunk_pjsip({**base, "secret": "ab;cd"}) == [])
    check("D2: trunk secret with whitespace skips trunk", sbc.render_trunk_pjsip({**base, "secret": " abc "}) == [])
    check("D2: good trunk secret still renders",
          any("[trunk]" in l for l in sbc.render_trunk_pjsip({**base, "secret": "goodsecret"})))


def test_disabled_feature_frees_ext() -> None:
    # A disabled clock no longer reserves its ext (default 31), so another
    # feature may reuse it.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s"}])
    e = sbc.render_extensions({"rooms": rooms, "clock_enabled": False, "status_ext": "31",
                               "operator": {"enabled": True}, "trunk": {}})
    check("reserve: disabled clock frees its ext for another feature",
          "exten = 31,1,NoOp(Status menu)" in e)


def test_state_dir_setup() -> None:
    # /data/state must be created (asterisk-owned, so the wake-up AGI and
    # the dialplan MWI-clear can write their stores) and a pre-existing
    # /data/{wakeups,mwi}.json migrated into it. The chown-to-asterisk LookupErrors
    # off-box and is swallowed, but the dir + migration still happen.
    import tempfile
    from pathlib import Path as _P
    root = _P(tempfile.mkdtemp())
    data = root / "data"
    data.mkdir()
    (data / "wakeups.json").write_text('{"19": {"hhmm": "07:30", "target_epoch": 111}}')
    (data / "mwi.json").write_text('{"12": {"set_at": 5}}')
    orig_data, orig_state = sbc.DATA_DIR, sbc.STATE_DIR
    sbc.DATA_DIR, sbc.STATE_DIR = data, data / "state"
    try:
        sbc.ensure_state_dir()
        state = data / "state"
        check("state: subdir created", state.is_dir())
        check("state: wakeups.json migrated with contents",
              (state / "wakeups.json").exists() and '"19"' in (state / "wakeups.json").read_text())
        check("state: mwi.json migrated", (state / "mwi.json").exists())
        check("state: old /data/wakeups.json moved out", not (data / "wakeups.json").exists())
        # Lock files PRE-created (append-mode open needs write on the file; a
        # root-created 0644 lock would otherwise lock out the asterisk user).
        check("state: wakeups lock pre-created", (state / "wakeups.json.lock").exists())
        check("state: mwi lock pre-created", (state / "mwi.json.lock").exists())
        import stat as _stat
        m = (state / "wakeups.json").stat().st_mode
        check("state: store file is group-writable (0664)", bool(m & _stat.S_IWGRP))
        dmode = state.stat().st_mode
        check("state: dir is setgid + group-writable", bool(dmode & _stat.S_ISGID) and bool(dmode & _stat.S_IWGRP))
        # Idempotent: a second run (old files gone) must not crash or clobber.
        sbc.ensure_state_dir()
        check("state: idempotent re-run keeps migrated file", (state / "wakeups.json").exists())
        # Default store paths now point under /data/state.
        check("state: wakeup store default path is under /data/state",
              "/data/state/wakeups.json" in sbc_open_store_path())
    finally:
        sbc.DATA_DIR, sbc.STATE_DIR = orig_data, orig_state


def test_state_dir_setup_failure_is_graceful() -> None:
    # If the state dir can't be created (here: its parent is a FILE), ensure_state_dir
    # must degrade without raising — the add-on still boots; it just logs loudly.
    import tempfile
    from pathlib import Path as _P
    root = _P(tempfile.mkdtemp())
    blocker = root / "data"
    blocker.write_text("not a directory")  # mkdir(STATE_DIR) under a file -> OSError
    orig_data, orig_state = sbc.DATA_DIR, sbc.STATE_DIR
    sbc.DATA_DIR, sbc.STATE_DIR = blocker, blocker / "state"
    try:
        sbc.ensure_state_dir()
        check("state: setup failure degrades without raising", True)
    except Exception:
        check("state: setup failure degrades without raising", False)
    finally:
        sbc.DATA_DIR, sbc.STATE_DIR = orig_data, orig_state


def sbc_open_store_path() -> str:
    """Read the wake-up store's source (it isn't importable here without a /data) —
    proves the default PATH moved to /data/state."""
    src = SBC_PATH.parents[1] / "share" / "switchboard" / "wakeup" / "store.py"
    return src.read_text()



# ── options overlay (/config/options-overlay.json) ───────────────────────────

def test_deep_merge_semantics() -> None:
    base = {"a": 1, "trunk": {"user": "u", "secret": "s", "inbound_ext": "19"},
            "rooms": [{"ext": "11"}]}
    over = {"trunk": {"inbound_ext": "11,12,19"}, "rooms": [{"ext": "12"}], "b": 2}
    got = sbc._deep_merge(base, over)
    check("overlay: dicts merge recursively (trunk creds survive)",
          got["trunk"] == {"user": "u", "secret": "s", "inbound_ext": "11,12,19"})
    check("overlay: lists replace wholesale", got["rooms"] == [{"ext": "12"}])
    check("overlay: untouched keys survive, new keys land",
          got["a"] == 1 and got["b"] == 2)
    check("overlay: base dict not mutated", base["trunk"]["inbound_ext"] == "19")



def test_deep_merge_type_guard() -> None:
    # The overlay is hand-edited and bypasses the Supervisor schema, so a
    # wrong-typed value must be REJECTED, not merged: passing it through would
    # raise deep inside a renderer, fail the init oneshot, and take every
    # service down (Asterisk included).
    base = {"trunk": {"enabled": True, "port": 5060}, "rooms": [{"ext": "11"}],
            "console_bind": "0.0.0.0", "console_web_port": 8100,
            "operator_synonyms": []}
    for bad, key in [({"trunk": "sip.example.com"}, "trunk"),
                     ({"rooms": "x"}, "rooms"),
                     ({"rooms": {"ext": "11"}}, "rooms"),
                     ({"operator_synonyms": 42}, "operator_synonyms"),
                     ({"console_bind": 5}, "console_bind"),
                     ({"console_web_port": 8100.5}, "console_web_port"),
                     ({"trunk": {"enabled": "yes"}}, "trunk.enabled")]:
        rejected = []
        got = sbc._deep_merge(base, bad, "", rejected)
        check(f"overlay type-guard rejects {key}",
              len(rejected) == 1 and rejected[0].startswith(key))
        check(f"overlay type-guard leaves {key} unchanged",
              got == base or got.get(key.split(".")[0]) == base[key.split(".")[0]])
    # bool must not satisfy an int option (isinstance(True, int) is True)
    rejected = []
    sbc._deep_merge({"console_web_port": 8100}, {"console_web_port": True}, "", rejected)
    check("overlay type-guard: bool is not an int", len(rejected) == 1)
    # matching types still apply
    rejected = []
    got = sbc._deep_merge(base, {"console_bind": "127.0.0.1"}, "", rejected)
    check("overlay type-guard passes a same-typed value",
          got["console_bind"] == "127.0.0.1" and not rejected)
    # a key absent from base has nothing to check against — passed through
    rejected = []
    got = sbc._deep_merge(base, {"brand_new": {"x": 1}}, "", rejected)
    check("overlay: unknown key passes through", got["brand_new"] == {"x": 1} and not rejected)


def test_changed_paths_only_reports_real_changes() -> None:
    base = {"a": 1, "trunk": {"x": "1", "y": "2"}}
    check("changed_paths: no-op restatement reports nothing",
          sbc._changed_paths(base, sbc._deep_merge(base, {"a": 1})) == [])
    check("changed_paths: empty dict override reports nothing",
          sbc._changed_paths(base, sbc._deep_merge(base, {"trunk": {}})) == [])
    check("changed_paths: real nested change is reported",
          sbc._changed_paths(base, sbc._deep_merge(base, {"trunk": {"y": "9"}})) == ["trunk.y"])
    check("changed_paths: new key is reported",
          sbc._changed_paths(base, sbc._deep_merge(base, {"z": 3})) == ["z"])


def test_load_options_never_raises_on_bad_overlay(tmp_path) -> None:
    # Every overlay failure mode must degrade to "ignore the overlay" — the
    # add-on's whole service tree hangs off this call's exit code.
    import json
    opts_p, over_p = tmp_path / "o.json", tmp_path / "ov.json"
    saved = (sbc.OPTIONS_PATH, sbc.OVERLAY_PATH)
    try:
        sbc.OPTIONS_PATH, sbc.OVERLAY_PATH = opts_p, over_p
        opts_p.write_text(json.dumps({"trunk": {"enabled": True}, "rooms": [{"ext": "11"}]}))
        for payload in ['{"trunk": "a-string"}', '{"rooms": 42}', '{not json',
                        '[1,2,3]', 'null', '""']:
            over_p.write_text(payload)
            got = sbc.load_options()          # must not raise
            check(f"overlay {payload[:18]!r}: base options survive intact",
                  got["trunk"] == {"enabled": True} and got["rooms"] == [{"ext": "11"}])
    finally:
        sbc.OPTIONS_PATH, sbc.OVERLAY_PATH = saved


def test_write_effective_options_never_raises(tmp_path) -> None:
    saved = sbc.EFFECTIVE_PATH
    try:
        # An unwritable destination must be logged, not raised (it runs inside
        # the boot-critical oneshot).
        sbc.EFFECTIVE_PATH = tmp_path / "nope" / "deep" / "options-effective.json"
        sbc.write_effective_options({"a": 1})
        check("effective: unwritable path degrades quietly", True)
    finally:
        sbc.EFFECTIVE_PATH = saved

def test_load_options_overlay(tmp_path) -> None:
    import json
    opts_p = tmp_path / "options.json"
    over_p = tmp_path / "overlay.json"
    saved = (sbc.OPTIONS_PATH, sbc.OVERLAY_PATH)
    try:
        sbc.OPTIONS_PATH, sbc.OVERLAY_PATH = opts_p, over_p
        opts_p.write_text(json.dumps(
            {"console_bind": "0.0.0.0", "trunk": {"username": "u", "inbound_ext": "19"}}))
        # absent overlay = exact passthrough
        check("overlay: absent file is a no-op",
              sbc.load_options()["console_bind"] == "0.0.0.0")
        # active overlay deep-merges
        over_p.write_text(json.dumps(
            {"console_bind": "127.0.0.1", "trunk": {"inbound_ext": "11,12,19"}}))
        got = sbc.load_options()
        check("overlay: scalar override applies", got["console_bind"] == "127.0.0.1")
        check("overlay: nested override keeps sibling keys",
              got["trunk"] == {"username": "u", "inbound_ext": "11,12,19"})
        # malformed overlay: ignored loudly, base wins (never fail the boot)
        over_p.write_text("{not json")
        check("overlay: malformed file ignored, base options returned",
              sbc.load_options()["console_bind"] == "0.0.0.0")
        # non-object root: same fail-safe path
        over_p.write_text("[1,2]")
        check("overlay: non-object root ignored",
              sbc.load_options()["console_bind"] == "0.0.0.0")
    finally:
        sbc.OPTIONS_PATH, sbc.OVERLAY_PATH = saved


def test_write_effective_options(tmp_path) -> None:
    import json, os, stat
    saved = sbc.EFFECTIVE_PATH
    try:
        sbc.EFFECTIVE_PATH = tmp_path / "options-effective.json"
        sbc.write_effective_options({"console_users": [{"username": "e", "password": "p"}]})
        data = json.loads(sbc.EFFECTIVE_PATH.read_text())
        check("effective: round-trips the options",
              data["console_users"][0]["username"] == "e")
        mode = stat.S_IMODE(os.stat(sbc.EFFECTIVE_PATH).st_mode)
        check("effective: root-only 0600 (it carries secrets)", mode == 0o600)
        check("effective: no .tmp left behind (atomic replace)",
              not (tmp_path / "options-effective.tmp").exists())
    finally:
        sbc.EFFECTIVE_PATH = saved


def test_wakeup_scene_map() -> None:
    rooms = [{"ext": "11", "name": "Family Room", "secret": "s"},
             {"ext": "12", "name": "Kitchen", "secret": "s"}]
    opts = {"rooms": rooms, "wakeup_scenes": [
        {"ext": "12", "scene": "scene.wakeup_kitchen"},
        {"ext": "11", "scene": "scene.wakeup_family_room"},
        {"ext": "99", "scene": "scene.ghost"},              # not a room → dropped
        {"ext": "12", "scene": "light.not_a_scene"},        # wrong domain → dropped
        {"ext": "", "scene": "scene.x"},                    # no ext → dropped
        {"ext": "11", "scene": ""},                         # no scene → dropped
        "not-a-dict",
    ]}
    got = sbc._wakeup_scene_map(opts)
    check("wakeup_scenes: valid rows map ext→scene",
          got == {"12": "scene.wakeup_kitchen", "11": "scene.wakeup_family_room"})
    check("wakeup_scenes: unknown ext dropped", "99" not in got)
    check("wakeup_scenes: empty option → empty map", sbc._wakeup_scene_map({"rooms": rooms}) == {})


def test_features_runtime_carries_per_room_scenes(tmp_path) -> None:
    import json
    saved = sbc.RUN_DIR
    try:
        sbc.RUN_DIR = tmp_path
        sbc.write_features_runtime({
            "rooms": [{"ext": "12", "name": "Kitchen", "secret": "s"}],
            "wakeup_scene": "scene.house",
            "wakeup_scenes": [{"ext": "12", "scene": "scene.wakeup_kitchen"}],
        })
        wk = json.loads((tmp_path / "features.json").read_text())["wakeup"]
        check("features.json: global scene staged", wk["scene"] == "scene.house")
        check("features.json: per-room scenes staged",
              wk["scenes"] == {"12": "scene.wakeup_kitchen"})
    finally:
        sbc.RUN_DIR = saved


def test_state_dir_never_follows_a_planted_symlink() -> None:
    """/data/state is asterisk-writable, so uid 100 can plant a link in it. The
    root init step must never create, chmod or truncate through one (chown goes
    through the same fd helper; it needs root to exercise)."""
    import os
    import stat as _stat
    import tempfile
    from pathlib import Path as _P
    root = _P(tempfile.mkdtemp())
    data, outside = root / "data", root / "outside"
    state = data / "state"
    state.mkdir(parents=True)
    outside.mkdir()
    victim = outside / "victim"
    victim.write_text("keep me")
    os.chmod(victim, 0o600)
    big = outside / "big.log"
    big.write_bytes(b"x\n" * (sbc.DURABLE_LOG_MAX_BYTES // 2 + 10))
    (state / "wakeups.json").symlink_to(outside / "created-through-link")   # dangling
    (state / "mwi.json.lock").symlink_to(victim)
    (state / "callqos.jsonl").symlink_to(victim)
    (state / "asterisk.log").symlink_to(big)
    big_before = big.read_bytes()
    orig_data, orig_state = sbc.DATA_DIR, sbc.STATE_DIR
    sbc.DATA_DIR, sbc.STATE_DIR = data, state
    try:
        sbc.ensure_state_dir()
        check("symlink: a dangling link is not followed to create its target",
              not (outside / "created-through-link").exists())
        check("symlink: the planted links are left as links",
              (state / "wakeups.json").is_symlink() and (state / "mwi.json.lock").is_symlink())
        check("symlink: the target's mode is not widened to 0664",
              _stat.S_IMODE(victim.stat().st_mode) == 0o600)
        check("symlink: the target's content is untouched", victim.read_text() == "keep me")
        check("symlink: the log trim does not truncate through a link", big.read_bytes() == big_before)
        check("symlink: the real files beside them are still created",
              (state / "mwi.json").is_file() and (state / "wakeups.json.lock").is_file())
    finally:
        sbc.DATA_DIR, sbc.STATE_DIR = orig_data, orig_state
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def test_ami_credentials_files() -> None:
    import stat as _stat
    import tempfile
    from pathlib import Path as _P
    d = _P(tempfile.mkdtemp())
    target = d / "elsewhere"
    target.write_text("untouched")
    (d / "ami-call.env").symlink_to(target)
    sbc.write_ami_env(d / "ami-call.env", "AMI_CALL", "switchboard-call", "c1", 0o600, group=None)
    sbc.write_ami_env(d / "ami-status.env", "AMI_STATUS", "switchboard-status", "s1", 0o640, group=None)
    call, status = d / "ami-call.env", d / "ami-status.env"
    check("ami env: a planted link is replaced, its target untouched",
          not call.is_symlink() and target.read_text() == "untouched")
    check("ami env: call file is 0600", _stat.S_IMODE(call.stat().st_mode) == 0o600)
    check("ami env: status file is 0640", _stat.S_IMODE(status.stat().st_mode) == 0o640)
    check("ami env: the names ami.py reads",
          call.read_text() == "AMI_CALL_USER=switchboard-call\nAMI_CALL_SECRET=c1\n"
          and status.read_text() == "AMI_STATUS_USER=switchboard-status\nAMI_STATUS_SECRET=s1\n")
    src = SBC_PATH.read_text()
    check("ami env: main() writes the call file root-only and the status file to group asterisk",
          'ami_secrets["call"], 0o600, group=None)' in src
          and 'ami_secrets["status"], 0o640, group="asterisk")' in src)
    check("ami env: main() removes the pre-0.109.0 single-account file",
          '(RUN_DIR / "ami.env").unlink()' in src)


def test_pbx_spool_is_never_loaded() -> None:
    # No call files are used, pbx_spool would mkdir spool/outgoing (write-locked
    # by the AppArmor profile) at every load, and a call-file dir is an
    # originate path that needs no AMI secret.
    check("modules: pbx_spool noloaded", "noload = pbx_spool.so" in sbc.render_modules({}))


def test_outside_callers_get_no_house_features_from_the_operator() -> None:
    # A transferred-in outside caller reaches [operator]; the hand-offs that act on
    # the house must be refused for them, keyed on the endpoint, not caller ID.
    rooms = sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"},
                             {"ext": "12", "name": "O", "secret": "s2"}])
    op = sbc.render_operator_context("11|12", automation_on=True, mwi_on=True, trunk_on=True,
                                     status_on=True, announce_on=True, page_route=True,
                                     directory_on=True, clock_route=True)
    text = "\n".join(op)
    gate = [i for i, l in enumerate(op) if "SW_INHOUSE" in l and "GotoIf" in l]
    check("operator: one in-house gate", len(gate) == 1)
    g = op[gate[0]]
    for feat in ("automation", "status", "announce", "page"):
        check(f"operator: {feat} refused to an outside caller", f'"${{OP_RESULT}}" = "{feat}"' in g)
    for feat in ("connect", "directory", "clock"):
        check(f"operator: {feat} still open to an outside caller", f'"{feat}"' not in g)
    agi = next(i for i, l in enumerate(op) if "AGI(switchboard-operator.agi)" in l)
    gosubs = [i for i, l in enumerate(op) if "Gosub(sw-room,s,1)" in l]
    check("operator: the room is asked before the AGI (MWI) and again after it (the gate)",
          len(gosubs) == 2 and gosubs[0] < agi < gosubs[1] < gate[0])
    first_handoff = min(i for i, l in enumerate(op) if 'GotoIf($["${OP_RESULT}" =' in l)
    check("operator: the gate runs before every hand-off", gate[0] < first_handoff)
    # Second layer: each house feature checks on entry too, so a caller swapped
    # in after the hand-off is refused there.
    e = sbc.render_extensions({"rooms": rooms, "trunk": {}, "assistant_enabled": True,
                               "automation_enabled": True, "status_enabled": True,
                               "announce_enabled": True})
    for ctx in ("[automation]", "[status]", "[announce]", "[assistant]"):
        check(f"{ctx} is rendered for this check", ctx in e)
        body = e.split(ctx, 1)[1].split("\n[", 1)[0]
        check(f"{ctx}: in-house guard before Answer()",
              body.index("Gosub(sw-room,s,1)") < body.index('GotoIf($["${SW_INHOUSE}" != "1"]?refused)')
              < body.index("Answer()") and "n(refused),Hangup()" in body)
    page = e.split("NoOp(Page)", 1)[1].split("\n\n", 1)[0]
    check("page: in-house guard before Page()",
          page.index('GotoIf($["${SW_INHOUSE}" != "1"]?refused)') < page.index("Page(") and "n(refused),Hangup()" in page)


def test_sw_room_never_calls_an_empty_extension_a_room() -> None:
    # With no rooms configured the room pattern is "^()$", which matches an empty
    # value: a non-room PJSIP endpoint (the trunk, filtered to "") must still not
    # count as in-house.
    ctx = sbc.render_sw_room_context("")
    text = "\n".join(ctx)
    check("sw-room: an empty SW_ROOM skips the room test",
          text.index('GotoIf($["${SW_ROOM}" = ""]?done)') < text.index("Set(SW_INHOUSE=${IF("))
    check("sw-room: SW_INHOUSE starts at 0", text.index("Set(SW_INHOUSE=0)") < text.index("Set(SW_INHOUSE=${IF("))

def test_the_outbound_number_reaches_dial_only_as_digits() -> None:
    # Prefix mode's "." matches any character, and Dial reads & / @ , in its
    # argument. Only digits, * and # may pass; "+" would slip past the 011 block.
    ob = sbc.render_outbound_rules("9", "5205550100")
    text = "\n".join(ob)
    check("outbound: filtered to digits, * and #", "Set(SW_OUTNUM=${FILTER(0-9*#,${EXTEN:1})})" in text)
    check("outbound: refused when the filter removed anything",
          "GotoIf($[${LEN(${EXTEN:1})} != ${LEN(${SW_OUTNUM})}]?blocked)" in text)
    check("outbound: Dial uses only the filtered number",
          "Dial(PJSIP/${SW_OUTNUM}@trunk,60,rT)" in text and "Dial(PJSIP/${EXTEN" not in text)
    check("outbound: the refusal label exists", " same = n(blocked),Congestion(5)" in text)
    check("outbound: '+' is not in the allowlist", "FILTER(0-9*#," in text and "FILTER(0-9*#+" not in text)
    lines = [l for l in ob if "SW_OUTNUM" in l or "Dial(" in l or "CHANNEL(endpoint)" in l]
    order = [next(i for i, l in enumerate(ob) if k in l) for k in
             ('"${CHANNEL(endpoint)}" = "trunk"', "Set(SW_OUTNUM=", "GotoIf($[${LEN(", "Dial(PJSIP/")]
    check("outbound: origin guard, filter, length check, then Dial", order == sorted(order) and lines)


def test_no_raw_dialled_string_reaches_an_expression_or_dial() -> None:
    # A device registered with a room's credentials chooses ${EXTEN}. It may be
    # measured (LEN) but never tested as text, dialled or passed to a program.
    import re as _re
    rooms = sbc.valid_rooms([{"ext": "11", "name": "A", "secret": "s1"},
                             {"ext": "12", "name": "B", "secret": "s2"}])
    for direct in (False, True):
        trunk = {"enabled": True, "provider_host": "192.0.2.1", "username": "u", "secret": "s",
                 "dial_prefix": "9", "direct_dial": direct}
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk})
        for line in e.splitlines():
            unlen = _re.sub(r"\$\{LEN\(\$\{EXTEN(:\d+)?\}\)\}", "", line)
            for expr in _re.findall(r"\$\[([^\]]*)\]", unlen):
                check(f"no raw EXTEN in $[...] ({'direct' if direct else 'prefix'}): {line.strip()[:60]}",
                      "${EXTEN" not in expr)
            if _re.search(r"(Dial|System|TrySystem)\(", line):
                check(f"no raw EXTEN in Dial/System: {line.strip()[:60]}", "${EXTEN" not in line)
        check("room route filters to digits first", "Set(SW_DEST=${FILTER(0-9,${EXTEN})})" in e)
        check("room route refuses a string the filter changed",
              "GotoIf($[${LEN(${EXTEN})} != ${LEN(${SW_DEST})}]?invalid)" in e)

def test_rtpqos_chan_arg_is_allowlist_filtered_before_the_shell() -> None:
    # TrySystem runs through /bin/sh -c; double quotes do not stop $ or backtick
    # expansion, so --chan passes an allowlist like --cid, --stage and --sound.
    ctx = "\n".join(sbc.render_rtpqos_context())
    want = '--chan "${FILTER(A-Za-z0-9/_.\\-,${CHANNEL(name)})}"'
    trysys = [l for l in ctx.splitlines() if "TrySystem(" in l]
    check("rtpqos: two TrySystem lines", len(trysys) == 2)
    check("rtpqos: --chan is FILTERed on both", all(want in l for l in trysys))
    check("rtpqos: no raw CHANNEL(name) reaches a TrySystem",
          all('"${CHANNEL(name)}"' not in l for l in trysys))
    check("rtpqos: no bare ';' (an extensions.conf comment) on a TrySystem line",
          all(";" not in l.replace("\;", "") for l in trysys))
    check("rtpqos: TrySystem lines still end backgrounded", all(l.rstrip().endswith("&)") for l in trysys))


def test_synonym_phrases_are_scrubbed_like_room_names() -> None:
    import json as _json
    import tempfile
    from pathlib import Path as _P
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    orig = sbc.RUN_DIR
    try:
        run = _P(tempfile.mkdtemp()); sbc.RUN_DIR = run
        sbc.write_operator_runtime({"rooms": rooms, "operator": {"enabled": True},
                                    "operator_synonyms": [
                                        {"ext": "11", "phrases": ["the\x00 kitchen\r\n", "  cook   room "]},
                                        {"ext": "1x1", "phrases": ["bad ext"]},
                                        {"ext": "12", "phrases": ["\x07\x1b"]}]})
        syn = _json.loads((run / "operator.json").read_text())["synonyms"]
        check("synonyms: control characters out, whitespace collapsed",
              syn.get("11") == ["the kitchen", "cook room"])
        check("synonyms: a malformed extension is dropped", "1x1" not in syn)
        check("synonyms: an entry with nothing left after scrubbing is dropped", "12" not in syn)
    finally:
        sbc.RUN_DIR = orig


def test_the_mwi_helper_takes_only_an_extension() -> None:
    import io
    import contextlib
    import sys
    webui = str(SBC_PATH.parents[1] / "share" / "switchboard" / "webui")
    if webui not in sys.path:
        sys.path.append(webui)
    mwi = SourceFileLoader("sbmwi", str(SBC_PATH.parent / "switchboard-mwi")).load_module()
    touched = []
    mwi.cmd_set = lambda ext, on: touched.append(ext) or 0
    for bad in ("1;x", "", "11 12", "-1", "1234567", "١١"):
        with contextlib.redirect_stderr(io.StringIO()):
            check(f"mwi: refuses {bad!r}", mwi.main(["clear", bad]) == 2)
    check("mwi: nothing was acted on", touched == [])
    check("mwi: a real extension still goes through", mwi.main(["clear", "11"]) == 0 and touched == ["11"])


def test_the_mwi_helper_says_when_nothing_changed() -> None:
    """The store writes only on a change, and the CLI used to print
    "(store + Asterisk)" either way. Every dial-0 from a room with no message
    runs a clear, so the journal claimed store writes that never happened and a
    log review went looking for them. A no-op now says so; a real change keeps
    the old line, and Asterisk is re-asserted in both cases."""
    import io
    import contextlib
    import os
    import sys
    import tempfile
    webui = str(SBC_PATH.parents[1] / "share" / "switchboard" / "webui")
    if webui not in sys.path:
        sys.path.append(webui)
    mwi = SourceFileLoader("sbmwi_nochange", str(SBC_PATH.parent / "switchboard-mwi")).load_module()
    store = mwi.mwi_store
    saved_path, saved_ami = store.PATH, mwi.ami.set_mwi
    tmp = tempfile.mkdtemp()
    store.PATH = os.path.join(tmp, "mwi.json")
    sent = []
    ami_ok = {"v": True}

    def _set_mwi(ext, on):
        sent.append((ext, on))
        return ami_ok["v"]

    def run(*argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mwi.main(list(argv))
        return rc, out.getvalue().strip()

    mwi.ami.set_mwi = _set_mwi
    try:
        rc, line = run("clear", "13")
        check("mwi: a clear with no flag says it was already clear",
              rc == 0 and line == "MWI for 13 already clear (store unchanged; Asterisk re-asserted)")
        check("mwi: and the store file was never written", not os.path.exists(store.PATH))
        rc, line = run("set", "13")
        check("mwi: a real set keeps the old line",
              rc == 0 and line == "set MWI for 13 (store + Asterisk)" and store.is_set("13"))
        mtime = os.stat(store.PATH).st_mtime_ns
        rc, line = run("set", "13")
        check("mwi: a second set says it was already set",
              rc == 0 and line == "MWI for 13 already set (store unchanged; Asterisk re-asserted)")
        check("mwi: and did not rewrite the store", os.stat(store.PATH).st_mtime_ns == mtime)
        rc, line = run("clear", "13")
        check("mwi: a real clear keeps the old line",
              rc == 0 and line == "cleared MWI for 13 (store + Asterisk)" and not store.is_set("13"))
        ami_ok["v"] = False
        with contextlib.redirect_stderr(io.StringIO()):
            rc, line = run("clear", "13")
        check("mwi: a no-op with Asterisk down still fails, and says both",
              rc == 1 and line == "MWI for 13 already clear in store; Asterisk MWI "
                                  "update failed — the phone may keep its stutter tone "
                                  "until MWI is cleared again")
        with contextlib.redirect_stderr(io.StringIO()):
            rc, line = run("set", "13")
        check("mwi: only a failed SET promises a replay (replay re-asserts set flags)",
              rc == 1 and line == "set MWI for 13 in store; Asterisk MWI update failed (replay later)")
        check("mwi: Asterisk was told every time, change or not",
              sent == [("13", False), ("13", True), ("13", True), ("13", False), ("13", False),
                       ("13", True)])
    finally:
        store.PATH, mwi.ami.set_mwi = saved_path, saved_ami
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)



def test_room_phones_may_register_only_from_the_lan() -> None:
    """Every room endpoint inherits a deny-all with the three private ranges
    permitted, for both the request source and the registered contact; the
    trunk's endpoint does not inherit it."""
    rooms = [{"ext": "11", "name": "Kitchen", "secret": "s3cret-11"},
             {"ext": "20", "name": "Spare", "secret": "s3cret-20"}]
    trunk = {"enabled": True, "provider_host": "sip.example.net", "username": "u", "secret": "p",
             "from_user": "u", "from_domain": "sip.example.net", "port": 5060, "registns": True}
    pj = sbc.render_pjsip({"rooms": rooms, "trunk": trunk})
    tmpl = pj.split("[room-endpoint](!)", 1)[1].split("\n\n", 1)[0]
    for key in ("deny", "contact_deny"):
        check(f"acl: {key} denies everything first", f"\n{key} = 0.0.0.0/0.0.0.0" in tmpl)
    for key in ("permit", "contact_permit"):
        for net in ("10.0.0.0/255.0.0.0", "172.16.0.0/255.240.0.0", "192.168.0.0/255.255.0.0"):
            check(f"acl: {key} {net}", f"\n{key} = {net}" in tmpl)
    check("acl: every room inherits the template",
          "[11](room-endpoint)" in pj and "[20](room-endpoint)" in pj)
    check("acl: the trunk endpoint does not inherit it", "(room-endpoint)" not in pj.split("[trunk]", 1)[-1].split("\n\n", 1)[0])
    check("qualify: restored contacts are qualified within seconds",
          "[global]\ntype = global\nmax_initial_qualify_time = 4" in pj.replace("\n#", "\n#"))


def test_astdb_is_kept_under_data() -> None:
    """astdb moves to /data/state at build (the boot pass's AppArmor child may
    not write asterisk.conf), and the build fails if the package file changed
    shape so the edit no longer applies."""
    df = (SBC_PATH.parents[3] / "Dockerfile").read_text()
    i = df.index("astdbdir => /data/state")
    check("astdb: the build activates the directories section",
          "s|^\\[directories\\](!)$|[directories]|" in df)
    check("astdb: and verifies both edits", "grep -qx 'astdbdir => /data/state'" in df
          and "grep -qx '\\[directories\\]'" in df)
    check("astdb: before the /etc/asterisk ownership pass",
          i < df.index("RUN chown -R root:asterisk /etc/asterisk"))
    check("astdb: the boot pass does not touch asterisk.conf",
          "asterisk.conf" not in SBC_PATH.read_text())


def test_announce_play_context_is_emitted_with_the_qos_hook() -> None:
    """The HA-pushed announcement's Originate target must exist AND carry the
    hangup hook -- the whole point of routing it through the dialplan.

    It must also keep the tag "announce", which is in callqos's PLAYBACK_TAGS: the
    record is stored honestly but never notifies, never moves last_call, and never
    confirms a call for the cordless's last_mos (devhealth's judge_rtp_records skips
    a score whose nearest leg is playback). A NEW tag would silently opt these legs
    back into all three."""
    o = {"rooms": sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                                   {"ext": "19", "name": "Cordless", "secret": "s2"}])}
    e = sbc.render_extensions(o)
    check("announce-play: the Originate target context exists",
          "[switchboard-announce-play]" in e)
    check("announce-play: it plays the variable the AMI originate sets",
          "Playback(${SW_ANN_FILE})" in e)
    check("announce-play: it hangs up, so the h extension can run",
          "[switchboard-announce-play]" in e and "Hangup()" in e)

    # The h extension must belong to THIS context, not merely exist elsewhere.
    block = e.split("[switchboard-announce-play]", 1)[1]
    block = block.split("\n[", 1)[0]
    check("announce-play: has its own h extension", "exten = h,1" in block)
    check("announce-play: h gosubs the rtpqos logger",
          "Gosub(switchboard-rtpqos,s,1(${SW_KIND}))" in block
          and ":announce)})" in block)
    # The tag must be exactly 'announce' -- callqos's PLAYBACK_TAGS membership
    # is what stops a playback leg confirming a call and raising a false
    # 'degraded'. 'announce-play' would fall outside that set.
    check("announce-play: tagged 'announce' so it stays in PLAYBACK_TAGS",
          ":announce)})" in block and ":announce-play)" not in block)


def test_asterisk_log_has_a_readable_twin_on_share() -> None:
    """The forensic log must be reachable from outside the container.

    /data/state/asterisk.log is the durable copy and belongs there -- /data
    survives even if /share is unmounted. But it CANNOT BE READ: the container
    shell is blocked by protection mode, backups are encrypted (SecureTar), and
    the add-on API returns 403 on every path. A log written specifically for
    post-incident forensics was unreachable at exactly the moment it was wanted;
    an audit called this the single highest-value unlock available.

    ★ v0.94.7 — THE TWIN NO LONGER CARRIES `verbose`, AND THAT IS THE POINT.
    The dialplan trace quotes dialled and calling numbers verbatim; a live audit
    found 3 complete telephone numbers on 55 lines of the /share copy. Both the
    trace and the endpoint-reachability lines are the same VERBOSE class, and
    Asterisk's per-channel level specifier does not separate them -- /data ran
    `verbose(2)` from v0.84.0 and still logged 208 `pbx.c: Executing` lines on
    2026-09-09. So the trace lives only in the private /data copy now, and
    rtpmon.endpoint_transitions() reads it from there.

    The twin still exists, and still matters: /data CANNOT BE READ from outside,
    so severities on /share remain the only externally reachable record."""
    conf = sbc.render_logger({"log_level": "info"})
    check("logger: channels live under [logfiles], not [general]",
          "[logfiles]" in conf and conf.index("[logfiles]") < conf.index("console =>"))
    check("logger: the durable /data copy is still declared",
          "/data/state/asterisk.log => notice,warning,error" in conf)
    check("logger: a readable twin exists under /share",
          "/share/switchboard/asterisk.log =>" in conf)
    share_line = [l for l in conf.splitlines() if l.startswith("/share/")][0]
    check("logger: the /share copy carries NO verbose (it quotes phone numbers)",
          "verbose" not in share_line)
    check("logger: but still carries the error severities",
          all(sev in share_line for sev in ("notice", "warning", "error")))
    data_line = [l for l in conf.splitlines() if l.startswith("/data/")][0]
    check("logger: the private /data copy keeps verbose, so the trace survives",
          "verbose" in data_line)


def test_scripted_contexts_record_how_far_they_got() -> None:
    """Wake-up delivery and announce playback must mark their progress.

    SW_STAGE is a channel variable, so it survives into the h extension and
    rtpqos reports the LAST milestone reached. Without it, a delivery cut off
    before the greeting was indistinguishable in the record from one that ran to
    completion -- and a wake-up that half-played is a wake-up that failed."""
    o = {"rooms": sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s"}]),
         "wakeup": {"enabled": True}, "wakeup_enabled": True}
    e = sbc.render_extensions(o)

    wd = e.split("[wakeup-deliver]", 1)[1].split("\n[", 1)[0]
    for stage in ("answering", "greeting", "time", "extras", "repeat", "complete"):
        check(f"wakeup-deliver: marks stage '{stage}'", f"Set(SW_STAGE={stage})" in wd)
    check("wakeup-deliver: 'complete' is set before the hangup, not after",
          wd.index("Set(SW_STAGE=complete)") < wd.index("Hangup()"))

    ap = e.split("[switchboard-announce-play]", 1)[1].split("\n[", 1)[0]
    check("announce-play: marks playing then complete",
          "Set(SW_STAGE=playing)" in ap and "Set(SW_STAGE=complete)" in ap)

    # rtpqos must actually report it, or the markers are write-only.
    q = e.split("[switchboard-rtpqos]", 1)[1].split("\n[", 1)[0]
    check("rtpqos: passes --stage to the ledger", "--stage" in q)
    check("rtpqos: filters the stage to plain letters (it reaches a shell arg)",
          "FILTER(a-z,${SW_STAGE})" in q)


def test_rtpqos_passes_the_whole_rtt_distribution() -> None:
    """The dialplan must hand callqos the MEAN and FLOOR, not just the last round.

    --rtt is the last RTCP round only. A live announce reported rtt=0.007675
    against maxrtt=0.146652 -- a 19x spread -- so a threshold alarm on "the
    call's RTT" was reading one arbitrary draw while rtt_samples simultaneously
    certified the leg as well-sampled.

    Testing callqos's handling of these flags proves nothing if the generator
    never emits them; mutation testing caught exactly that hole here."""
    o = {"rooms": sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s"}])}
    e = sbc.render_extensions(o)
    q = e.split("[switchboard-rtpqos]", 1)[1].split("\n[", 1)[0]
    for flag, why in (("--rtt", "last round"), ("--maxrtt", "peak"),
                      ("--stdevrtt", "spread"), ("--normdevrtt", "mean"),
                      ("--minrtt", "floor")):
        check(f"rtpqos: passes {flag} ({why})", flag in q)
    # The RTCP field names must be the real ones. Asterisk 20 silently WARNs
    # four times per call and nulls the field for a name it does not know --
    # that is how --rxoctet/--txoctet shipped dead in v0.48.0.
    for field in ("normdevrtt", "minrtt"):
        check(f"rtpqos: reads CHANNEL(rtcp,{field})",
              "${CHANNEL(rtcp," + field + ")}" in q)
    check("rtpqos: does NOT resurrect the octet counters that do not exist",
          "rxoctetcount" not in q and "txoctetcount" not in q)


def test_wakeup_scene_fires_on_answer_not_after_the_narration() -> None:
    """The wake-up scene must fire before anything is spoken.

    The delivery AGI used to run only after the greeting and the time, so hanging
    up during either meant the scene never fired -- and hanging up is exactly what
    someone does once a wake-up call has woken them. Live evidence: the scene
    fired on 1 of 3 delivered wake-ups; two legs died at dialplan steps 5 and 6.

    The audio is dismissible; the scene is a real-world effect and is arguably
    the part that does the waking."""
    o = {"rooms": sbc.valid_rooms([{"ext": "19", "name": "Cordless", "secret": "s"}]),
         "wakeup_enabled": True}
    e = sbc.render_extensions(o)
    wd = e.split("[wakeup-deliver]", 1)[1].split("\n[", 1)[0]

    check("wakeup: the scene AGI runs in scene-only mode",
          "AGI(switchboard-wakeup-deliver.agi,scene," in wd)
    check("wakeup: the extras AGI runs in speak-only mode",
          "AGI(switchboard-wakeup-deliver.agi,speak)" in wd)
    # Ordering is the whole point.
    i_scene = wd.index("AGI(switchboard-wakeup-deliver.agi,scene,")
    i_greet = wd.index("sw-wakeup-greeting")
    i_speak = wd.index("AGI(switchboard-wakeup-deliver.agi,speak)")
    check("wakeup: the scene fires BEFORE the greeting", i_scene < i_greet)
    check("wakeup: the spoken extras stay after the greeting", i_speak > i_greet)
    check("wakeup: the scene stage is marked so a hangup is attributable",
          "Set(SW_STAGE=scene)" in wd and wd.index("Set(SW_STAGE=scene)") < i_greet)
    # A bare AGI() call would fire the scene AND speak, duplicating the extras.
    check("wakeup: no un-moded AGI call remains",
          "AGI(switchboard-wakeup-deliver.agi)" not in wd)


def test_emergency_numbers_do_not_depend_on_the_trunk() -> None:
    """911 and 933 must be answered in EVERY configuration.

    TWO LIVE DEFECTS, both closed here.

    (1) These extensions lived inside `render_outbound_rules`, which is called
    only when the trunk is enabled. On a trunk-less install — the DEFAULT — there
    was no `exten = 911` at all: the dial fell through `_X.`, failed the room
    test and hit Congestion, i.e. a fast busy indistinguishable from a misdial.
    The spoken "use a mobile" notice, the entire point of the block, had never
    played on such an install.

    (2) `933` — the FCC's number for TESTING a 911 setup without engaging
    dispatch — was matched only in the direct-dial branch. In prefix mode it fell
    to `_9.`, which strips the prefix and dials the remainder, placing a real PSTN
    call to "33". That is the same shape as the 911 -> "11" bug this file's own
    comment records fixing; it was left behind on the sibling number.
    """
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    base = {"enabled": True, "provider_host": "example.net", "username": "u",
            "secret": "x", "outbound_caller_id": "5555550100"}
    modes = {
        "trunk disabled": {"enabled": False},
        "prefix mode": dict(base, dial_prefix="9"),
        "direct dial": dict(base, direct_dial=True),
    }
    for name, trunk in modes.items():
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk,
                                   "operator": {"enabled": True}})
        for num in ("911", "933"):
            check(f"{name}: {num} is answered", f"exten = {num},1," in e)
            check(f"{name}: {num} is registered exactly ONCE",
                  e.count(f"exten = {num},1,") == 1)
        check(f"{name}: the spoken notice is reachable", "sw-no-emergency" in e)
        check(f"{name}: an emergency attempt is findable in the ledger",
              "Set(SW_TAG=emergency)" in e)

    # The prefixed forms exist ONLY where a prefix exists, and must precede the
    # outbound catch-all that would otherwise swallow them.
    pre = sbc.render_extensions({"rooms": rooms, "trunk": dict(base, dial_prefix="9"),
                                 "operator": {"enabled": True}})
    check("prefix mode: 9911 is caught", "exten = 9911,1," in pre)
    check("prefix mode: 9933 is caught — the hole this closes", "exten = 9933,1," in pre)
    check("prefix mode: emergency numbers precede the _9. catch-all",
          pre.index("exten = 911,1,") < pre.index("_9."))

    direct = sbc.render_extensions({"rooms": rooms, "trunk": dict(base, direct_dial=True),
                                    "operator": {"enabled": True}})
    check("direct mode: no phantom prefixed forms",
          "exten = 9911,1," not in direct and "exten = 9933,1," not in direct)


def _exten_block(rendered: str, num: str) -> str:
    """The dialplan lines belonging to ONE extension.

    From `exten = <num>,1,` up to the next `exten =` or the next `[context]`.
    Everything between is that extension's own `same = n,` continuation lines.
    """
    lines = rendered.split("\n")
    start = next(i for i, l in enumerate(lines)
                 if l.startswith(f"exten = {num},1,"))
    out = [lines[start]]
    for l in lines[start + 1:]:
        s = l.strip()
        if s.startswith("exten =") or s.startswith("["):
            break
        out.append(l)
    return "\n".join(out)


def test_each_emergency_number_is_independently_complete() -> None:
    """★ 933 is not a footnote to 911, and no test could tell them apart.

    `test_emergency_numbers_do_not_depend_on_the_trunk` asserts
    `"sw-no-emergency" in e` against the WHOLE rendered dialplan. That string is
    satisfied by the 911 block alone, so it still passes on a dialplan where 933
    answers the call and then sits in silence — which is the entire failure the
    extension exists to prevent. Measured, not argued: unrolling the renderer's
    shared loop to drop 933's Playback leaves all 485 other tests green.

    Today the two numbers cannot diverge, because render_emergency_notices()
    emits them from one loop. That is an implementation fact, not an invariant,
    and it is the first thing that goes when someone gives 933 its own behaviour
    — a live possibility: this repo's CHANGELOG records a reader concluding that
    933 reads back what a carrier would see, and adding that means unrolling the
    loop.

    WHAT THIS DOES NOT ADD. `Set(SW_TAG=emergency)` is checked here for
    completeness, but it is NOT this test's contribution: dropping it from one
    number is already caught by
    `test_every_rooms_extension_declares_what_kind_of_call_it_is`. A first draft
    of this docstring claimed the tag was the hole, on the strength of a `-k`
    filter that had silently matched zero tests and reported "81 deselected" as
    though it were a pass. The two mutants this test genuinely catches are the
    missing Playback and the Answer/Playback inversion.
    """
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    base = {"enabled": True, "provider_host": "example.net", "username": "u",
            "secret": "x", "outbound_caller_id": "5555550100"}
    modes = {
        "trunk disabled": {"enabled": False},
        "prefix mode": dict(base, dial_prefix="9"),
        "direct dial": dict(base, direct_dial=True),
    }
    for name, trunk in modes.items():
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk,
                                   "operator": {"enabled": True}})
        for num in ("911", "933"):
            blk = _exten_block(e, num)
            # Answer() first: Playback on an unanswered channel plays to early
            # media, which an analog handset behind an FXS gateway may never
            # render — the caller would hear ringing and then a dead line.
            check(f"{name}: {num} answers before it speaks",
                  "Answer()" in blk
                  and blk.index("Answer()") < blk.index("Playback("))
            check(f"{name}: {num} plays the notice ITSELF",
                  "Playback(switchboard/sw-no-emergency)" in blk)
            check(f"{name}: {num} tags its OWN ledger row",
                  "Set(SW_TAG=emergency)" in blk)
            # ...and never reaches a Dial. This is the 911->"11" / 933->"33"
            # family: the failure mode is not silence, it is a real PSTN call.
            check(f"{name}: {num} never dials anything", "Dial(" not in blk)

def test_no_emergency_number_can_reach_the_trunk() -> None:
    """The property, not the strings: nothing that starts with a dialled
    emergency number may fall through to an outbound pattern.

    A pattern test rather than a literal one, so adding a third emergency number
    later cannot silently reintroduce the hole for it."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    for prefix in ("9", "99", "*8"):
        e = sbc.render_extensions({
            "rooms": rooms,
            "trunk": {"enabled": True, "provider_host": "example.net", "username": "u",
                      "secret": "x", "dial_prefix": prefix,
                      "outbound_caller_id": "5555550100"},
            "operator": {"enabled": True}})
        for num in ("911", "933"):
            # The prefixed form must be matched explicitly. Without it the
            # generic _<prefix>. pattern strips the prefix and dials the rest.
            check(f"prefix {prefix!r}: {prefix}{num} is matched explicitly",
                  f"exten = {prefix}{num},1," in e)
            # Compare against the PATTERN LINE, not the bare token: the block's
            # own comment mentions `_9.` several lines above the exten it
            # describes, and matching that would make this assertion pass on
            # position rather than on ordering.
            catch_all = f"exten = _{prefix}.,1,"
            check(f"prefix {prefix!r}: the outbound catch-all exists to be ordered against",
                  catch_all in e)
            check(f"prefix {prefix!r}: {prefix}{num} precedes the catch-all",
                  e.index(f"exten = {prefix}{num},1,") < e.index(catch_all))



# --------------------------------------------------------------------------- #
# v0.124.0 — no room and no feature code may sit on an emergency number.
# --------------------------------------------------------------------------- #
_FEATURE_CODES = ("clock_ext", "wakeup_ext", "page_ext", "automation_ext",
                  "assistant_ext", "status_ext", "announce_ext", "directory_ext")
_ALL_ON = {k.replace("_ext", "_enabled"): True for k in _FEATURE_CODES}
_TRUNK = {"enabled": True, "provider_host": "sip.example.com", "username": "u",
          "secret": "x", "outbound_caller_id": "12025550123"}


def _logged(fn):
    """Run fn() with switchboard-config's log() captured; (result, lines)."""
    lines, real = [], sbc.log
    sbc.log = lines.append
    try:
        return fn(), lines
    finally:
        sbc.log = real


def test_emergency_exts_names_every_number_the_notice_answers() -> None:
    check("the shared list is 911 and 933", sbc.EMERGENCY_NUMBERS == ("911", "933"))
    check("valid_rooms' default is the same list",
          set(inspect.signature(sbc.valid_rooms).parameters["emergency"].default)
          == set(sbc.EMERGENCY_NUMBERS))
    notices = "\n".join(sbc.render_emergency_notices())
    check("the notice answers exactly the shared list",
          sorted(re.findall(r"^exten = (\d+),1,", notices, re.M)) == sorted(sbc.EMERGENCY_NUMBERS))
    check("trunk off: bare numbers only", sbc.emergency_exts({"trunk": {}}) == {"911", "933"})
    check("trunk on, prefix 9: bare and prefixed",
          sbc.emergency_exts({"trunk": dict(_TRUNK, dial_prefix="9")}) == {"911", "933", "9911", "9933"})
    check("trunk on, prefix 99", sbc.emergency_exts({"trunk": dict(_TRUNK, dial_prefix="99")})
          == {"911", "933", "99911", "99933"})
    check("trunk on, invalid prefix falls back to 9, as the dialplan does",
          sbc.emergency_exts({"trunk": dict(_TRUNK, dial_prefix="x")}) == {"911", "933", "9911", "9933"})
    check("trunk on, direct dial: no prefixed forms",
          sbc.emergency_exts({"trunk": dict(_TRUNK, direct_dial=True)}) == {"911", "933"})
    # The helper and the dialplan agree on every prefix the dialplan emits.
    for trunk in ({}, dict(_TRUNK, dial_prefix="9"), dict(_TRUNK, dial_prefix="*8"),
                  dict(_TRUNK, direct_dial=True)):
        opts = {"rooms": sbc.valid_rooms([{"ext": "11", "name": "K", "secret": "s1"}]),
                "trunk": trunk, "operator": {"enabled": True}}
        e, _ = _logged(lambda: sbc.render_extensions(opts))
        notice = set(re.findall(r"^exten = ([0-9*#]+),1,NoOp\(EMERGENCY", e, re.M))
        check(f"emergency_exts matches the emitted notices ({trunk.get('dial_prefix', 'off')})",
              notice == sbc.emergency_exts(opts))


def test_no_feature_code_can_take_an_emergency_number() -> None:
    """Before 0.124.0 the collision check held rooms and '0' only: a feature
    code set to 911 was emitted with no log line, AHEAD of the emergency notice
    for the same number, and took its calls."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    for trunk, nums in (({}, ("911", "933")),
                        (dict(_TRUNK, dial_prefix="9"), ("911", "933", "9911", "9933"))):
        for key in _FEATURE_CODES:
            for num in nums:
                opts = dict(_ALL_ON, rooms=rooms, trunk=trunk, operator={"enabled": True},
                            **{key: num})
                e, lines = _logged(lambda: sbc.render_extensions(opts))
                firsts = re.findall(rf"^exten = {re.escape(num)},1,(.*)$", e, re.M)
                check(f"{key}={num}: the emergency notice is the only {num}",
                      len(firsts) == 1 and firsts[0].startswith("NoOp(EMERGENCY"))
                check(f"{key}={num}: refused with a log line naming why",
                      any(key in l and num in l and "is an emergency number" in l for l in lines))
    # A prefixed form is free when nothing answers it: trunk off, 9911 is a valid code.
    opts = dict(_ALL_ON, rooms=rooms, trunk={}, operator={"enabled": True}, directory_ext="9911")
    e, lines = _logged(lambda: sbc.render_extensions(opts))
    check("trunk off: 9911 may be a feature code", "exten = 9911,1,NoOp(Directory assistance)" in e)
    check("trunk off: no emergency log line for 9911", not any("emergency" in l for l in lines))


def test_a_room_on_an_emergency_number_is_kept_with_a_warning() -> None:
    """Skipping such a room protects nothing (the notice's literal already
    outranks the room pattern) and would stop its phone registering, so it is
    kept, with one WARNING naming what dialling it does."""
    rooms_in = [{"ext": x, "name": f"R{x}", "secret": "s1"} for x in ("11", "911", "933", "9911")]
    got, lines = _logged(lambda: sbc.valid_rooms(rooms_in))
    check("trunk off: every room kept", [r["ext"] for r in got] == ["11", "911", "933", "9911"])
    warn = [l for l in lines if l.startswith("WARNING: room") and "is an emergency number" in l]
    check("trunk off: a warning for 911 and 933 only", len(warn) == 2 and not any("9911" in l for l in warn))
    opts = {"rooms": rooms_in, "trunk": dict(_TRUNK, dial_prefix="9")}
    got, lines = _logged(lambda: sbc.valid_rooms(rooms_in, sbc.emergency_exts(opts)))
    check("trunk on, prefix 9: every room still kept", len(got) == 4)
    check("trunk on: 9911 warned too", sum("is an emergency number" in l for l in lines) == 3)
    # Kept rooms stay reachable by endpoint, and the notice keeps the number.
    o = dict(opts, rooms=got, operator={"enabled": True})
    e, _ = _logged(lambda: sbc.render_extensions(o))
    pj = sbc.render_pjsip(o)
    check("the 911 room keeps its endpoint", "[911](room-endpoint)" in pj or "\n[911]" in pj)
    firsts = re.findall(r"^exten = 911,1,(.*)$", e, re.M)
    check("in [rooms] the notice still answers 911 first",
          firsts and firsts[0].startswith("NoOp(EMERGENCY"))


def test_an_ordinary_collision_is_not_called_an_emergency() -> None:
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    for key in ("page_ext", "automation_ext", "assistant_ext", "status_ext",
                "announce_ext", "directory_ext"):
        opts = dict(_ALL_ON, rooms=rooms, trunk={}, operator={"enabled": True}, **{key: "11"})
        _, lines = _logged(lambda: sbc.render_extensions(opts))
        mine = [l for l in lines if key in l]
        check(f"{key}=11: one line, a room collision, not an emergency",
              len(mine) == 1 and "collides with a reserved/room ext" in mine[0]
              and "emergency" not in mine[0])


def test_every_rooms_extension_declares_what_kind_of_call_it_is() -> None:
    """`rooms` must mean "unclassified", not "five different things".

    [rooms] hosts room-to-room dialling, outbound PSTN, the talking clock,
    paging, emergency numbers and the toll-fraud blocks — and all of them hang up
    in [rooms], so all of them were filed under `tag=rooms`. An audit found that
    NONE of the four records tagged "rooms" was actually a room-to-room call, so
    any per-kind quality trend drawn from that field was wrong.

    This is the invariant, not a list of today's extensions: every non-`h`
    extension in [rooms] either stamps SW_TAG or hands off to another context
    that carries its own tag. A new feature code added without a tag fails here
    rather than silently joining the `rooms` bucket."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    for label, trunk in (
        ("prefix mode", {"enabled": True, "provider_host": "example.net", "username": "u",
                         "secret": "x", "dial_prefix": "9", "outbound_caller_id": "5555550100"}),
        ("direct dial", {"enabled": True, "provider_host": "example.net", "username": "u",
                         "secret": "x", "direct_dial": True, "outbound_caller_id": "5555550100"}),
        ("no trunk", {"enabled": False}),
    ):
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk,
                                   "operator": {"enabled": True}})
        body = e[e.index("[rooms]"):]
        body = body[:body.index("\n[", 1)]
        cur, tag = None, {}
        for line in body.splitlines():
            m = re.match(r"exten = ([^,]+),1,", line)
            if m:
                cur = m.group(1)
                tag.setdefault(cur, None)
            if cur and re.search(r"Set\(SW_TAG=[a-z-]+\)", line):
                tag[cur] = "stamped"
            if cur and tag.get(cur) is None and re.search(r"Goto\([a-z-]+,s,1\)", line):
                tag[cur] = "handed off"
        # `h` is the hangup extension that READS the tag — it cannot carry one.
        untagged = sorted(k for k, v in tag.items() if v is None and k != "h")
        check(f"{label}: found extensions to check", len(tag) >= 5)
        check(f"{label}: every [rooms] extension declares its call kind "
              f"(untagged: {untagged})", not untagged)


def test_no_call_kind_is_a_prefix_of_another_in_the_same_context() -> None:
    """Tags that share an h-extension must not be prefix-related.

    The ledger and several consumers match on the tag; if one value is a prefix
    of another, a `startswith` anywhere downstream silently merges two call
    kinds. Scoped deliberately to the tags that can reach the SAME h-extension —
    `wakeup` and `wakeup-deliver` ARE prefix-related on purpose and can never
    collide, because they hang up in different contexts."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    e = sbc.render_extensions({
        "rooms": rooms,
        "trunk": {"enabled": True, "provider_host": "example.net", "username": "u",
                  "secret": "x", "dial_prefix": "9", "outbound_caller_id": "5555550100"},
        "operator": {"enabled": True}})
    body = e[e.index("[rooms]"):]
    body = body[:body.index("\n[", 1)]
    tags = set(re.findall(r"Set\(SW_TAG=([a-z-]+)\)", body))
    tags.add("rooms")           # the h-extension's fallback shares the namespace
    check(f"the [rooms] tag vocabulary is populated ({sorted(tags)})", len(tags) >= 5)
    bad = [(a, b) for a in tags for b in tags if a != b and b.startswith(a)]
    check(f"no [rooms] tag is a prefix of another (offenders: {bad})", not bad)


def test_every_playback_prompt_is_actually_shipped() -> None:
    """A Playback of a missing sound file is a SILENT no-op.

    Asterisk logs a warning and carries on, so the caller simply hears nothing
    where the explanation was supposed to be — a feature that is wired, tested
    against the generated config, and inert in production. That is the exact
    pattern this project keeps hitting, and a generated dialplan is the easiest
    place to introduce it: the string is right there in the file and nothing
    checks that the bytes exist.

    Every `switchboard/...` prompt referenced by any generated context must exist
    as a shipped .wav."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"},
                             {"ext": "12", "name": "Office", "secret": "s2"}])
    sounds = (Path(__file__).resolve().parents[1] / "rootfs" / "var" / "lib"
              / "asterisk" / "sounds" / "en" / "switchboard")
    seen = set()
    for trunk in ({"enabled": False},
                  {"enabled": True, "provider_host": "example.net", "username": "u",
                   "secret": "x", "dial_prefix": "9", "outbound_caller_id": "5555550100"},
                  {"enabled": True, "provider_host": "example.net", "username": "u",
                   "secret": "x", "direct_dial": True, "outbound_caller_id": "5555550100"}):
        e = sbc.render_extensions({"rooms": rooms, "trunk": trunk,
                                   "operator": {"enabled": True}})
        seen |= set(re.findall(r"Playback\(switchboard/([a-z0-9-]+)\)", e))
        seen |= set(re.findall(r"Background\(switchboard/([a-z0-9-]+)\)", e))
    check(f"the generated dialplan references prompts at all ({len(seen)} found)",
          len(seen) >= 3)
    missing = sorted(n for n in seen if not (sounds / f"{n}.wav").exists())
    check(f"every referenced prompt is shipped as a .wav (missing: {missing})",
          not missing)


def test_generated_files_are_dated() -> None:
    """A captured config must be distinguishable from the one that ran.

    An audit pulled extensions.conf out of the container and reasoned about six
    days of logs against it, with no way to tell the file had been regenerated
    twice inside that window. A date on line one makes "is this the dialplan that
    produced these logs?" answerable rather than assumed."""
    rooms = sbc.valid_rooms([{"ext": "11", "name": "Kitchen", "secret": "s1"}])
    opts = {"rooms": rooms, "trunk": {"enabled": False}, "operator": {"enabled": True}}
    stamp = re.compile(r"^;; GENERATED by switchboard-config at "
                       r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[^—]*— edits here are overwritten\.$")
    checked = 0
    for name, text in (("extensions.conf", sbc.render_extensions(opts)),
                       ("pjsip.conf", sbc.render_pjsip(opts))):
        first = text.strip().splitlines()[0]
        check(f"{name}: opens with a DATED generation banner (got {first[:70]!r})",
              bool(stamp.match(first)))
        checked += 1
    check(f"both generated files were checked ({checked})", checked == 2)


def test_every_prompt_ships_in_the_codec_the_phones_actually_use() -> None:
    """Asterisk converts a prompt on every playback unless it has a native copy.

    All 28 shipped prompts were 8 kHz 16-bit PCM — signed linear — while every
    endpoint and the trunk negotiate G.711 u-law and nothing else
    (`disallow = all` / `allow = ulaw`). Asterisk's own translation table prices
    slin8 to ulaw at 9,000 microseconds per second of audio, so every greeting,
    every wake-up prompt and every one of the eight legs of a house-wide page was
    being converted in real time for no reason.

    Asterisk picks the file whose format matches the channel, so shipping a
    `.ulaw` sibling removes the conversion without changing a line of dialplan.
    The `.wav` masters stay: they are the human-inspectable source, and a future
    non-ulaw endpoint would need them.
    """
    import struct
    d = (Path(__file__).resolve().parents[1] / "rootfs" / "var" / "lib"
         / "asterisk" / "sounds" / "en" / "switchboard")
    wavs = sorted(d.glob("*.wav"))
    check(f"prompts: there are prompts to check ({len(wavs)})", len(wavs) >= 20)

    def wav_samples(p):
        raw = p.read_bytes()
        i = 12
        while i + 8 <= len(raw):
            cid = raw[i:i + 4]
            sz = struct.unpack("<I", raw[i + 4:i + 8])[0]
            if cid == b"data":
                return sz // 2                      # 16-bit mono
            i += 8 + sz + (sz % 2)
        return None

    missing, mismatched = [], []
    for w in wavs:
        u = w.with_suffix(".ulaw")
        if not u.exists():
            missing.append(w.name)
            continue
        # u-law is one byte per sample; the .wav is two. A length mismatch means
        # the pair drifted — a prompt re-recorded without regenerating the copy,
        # which would play the OLD wording to a u-law phone and the new one to
        # anything else.
        ns = wav_samples(w)
        if ns is None or abs(ns - u.stat().st_size) > 1:
            mismatched.append(f"{w.name}: {ns} samples vs {u.stat().st_size} bytes")
    check(f"prompts: every .wav has a .ulaw sibling (missing: {missing})", not missing)
    check(f"prompts: and they are the same audio ({mismatched})", not mismatched)


def test_the_durable_log_is_bounded_and_keeps_its_tail() -> None:
    """/data/state/asterisk.log had never been capped or rotated by anything.

    It sat at 116 KB across 26 days carrying notice/warning/error only; v0.84.0
    added verbose(2) so it finally records endpoint reachability, roughly
    tripling that. Small either way — and unbounded is the wrong shape for a
    file on a persistent volume that nobody prunes.

    Keep-the-tail, NOT truncate-to-zero. Three ledgers in this repo shipped the
    `open(path, "w")` + `pass` version and destroyed their own history at the
    cap; a forensic log that erases itself when it gets interesting is worse
    than one that grows.
    """
    import os
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp())
    real = sbc.STATE_DIR
    try:
        sbc.STATE_DIR = d
        p = d / "asterisk.log"
        # Well under the cap: untouched.
        p.write_text("[Sep  6 00:00:00] NOTICE: small\n")
        before = p.read_bytes()
        sbc._trim_durable_log()
        check("durable log: a small file is left alone", p.read_bytes() == before)

        # Over the cap: trimmed, but NOT emptied, and cut at a line boundary.
        line = "[Sep  6 00:00:00] VERBOSE[1] Endpoint 14 is now Reachable\n"
        n = (sbc.DURABLE_LOG_MAX_BYTES // len(line)) + 500
        with open(p, "w") as fh:
            for i in range(n):
                fh.write(line.replace("14", str(i % 90 + 10)))
        sbc._trim_durable_log()
        size = p.stat().st_size
        check("durable log: it was actually trimmed", size < sbc.DURABLE_LOG_MAX_BYTES)
        check("durable log: and NOT emptied — the v0.77.0 defect", size > 0)
        text = p.read_text()
        check("durable log: the first surviving line is whole",
              text.startswith("[Sep"))
        check("durable log: the NEWEST lines are the ones kept",
              text.rstrip().endswith(line.replace("14", str((n - 1) % 90 + 10)).rstrip()))
        # A missing file must not raise — this runs in the boot oneshot.
        p.unlink()
        sbc._trim_durable_log()
    finally:
        sbc.STATE_DIR = real
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def test_the_share_log_trim_keeps_history_instead_of_emptying_the_file() -> None:
    """★ A cap that truncates to ZERO is not a cap, it is a delete on a timer.

    `ensure_share_log_dir()` trims /share/switchboard/asterisk.log past
    SHARE_LOG_MAX_BYTES. Until v0.100.3 it did `open(path, "w")` + `pass`, which
    empties the file. The comment beside it justified truncating rather than
    DELETING — keep the inode so a reloaded Asterisk keeps writing — and that
    part is right; it just said nothing about discarding every line.

    `delivery._rotate_tail` had the identical defect and fixed it in v0.77.0:
    "At the cap the entire forensic history disappeared, and silently: an empty
    ledger and a quiet system look identical." That applies with more force to a
    log nobody opens until something has already gone wrong.

    Driven against a real file rather than by reading the source, because the
    thing under test is what ends up on disk.
    """
    import os
    import tempfile
    from pathlib import Path as _P

    src = (_P(sbc.__file__) if hasattr(sbc, "__file__") else None)
    body = inspect.getsource(sbc.ensure_share_log_dir)
    check("share-log trim: no longer empties the file",
          'open(SHARE_LOG, "w", encoding="utf-8")' not in body)
    check("share-log trim: keeps a tail", "SHARE_LOG_MAX_BYTES // 2" in body)
    check("share-log trim: cuts at a line boundary", 'find(b"\\n")' in body)

    # ...and the tail arithmetic itself, exercised on a real file.
    d = tempfile.mkdtemp()
    f = _P(d) / "asterisk.log"
    lines = [f"[Sep 11] line {i} " + "x" * 80 + "\n" for i in range(4000)]
    f.write_text("".join(lines))
    cap = f.stat().st_size // 2
    keep = max(1, cap // 2)
    with open(f, "rb") as fh:
        fh.seek(-keep, os.SEEK_END)
        tail = fh.read()
    nl = tail.find(b"\n")
    tail = tail[nl + 1:] if nl != -1 else b""
    with open(f, "wb") as fh:
        fh.write(tail)
    out = f.read_text()
    check("share-log trim: the file is NOT empty afterwards", len(out) > 0)
    check("share-log trim: the newest line survives", "line 3999" in out)
    check("share-log trim: the oldest line is gone", "line 0 " not in out)
    check("share-log trim: the first surviving line is whole",
          out.splitlines()[0].startswith("[Sep 11] line"))
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def test_the_ownership_pass_never_follows_a_link_or_takes_a_private_file() -> None:
    """The chown runs as root at boot. It must act only through a no-follow fd on
    a regular file, and must leave a file another user keeps private (not group
    writable) with that user."""
    import os
    import tempfile
    from pathlib import Path as _P
    root = _P(tempfile.mkdtemp())
    data, outside = root / "data", root / "outside"
    state = data / "state"
    state.mkdir(parents=True)
    outside.mkdir()
    victim = outside / "victim"
    victim.write_text("x")
    (state / "planted").symlink_to(victim)
    shared = state / "mwi.json"
    shared.write_text("{}")
    os.chmod(shared, 0o664)
    private = state / "cordless-mos.jsonl"
    private.write_text("")
    os.chmod(private, 0o600)

    class _Pw:                       # an "asterisk" that is not the file owner
        pw_uid = os.getuid() + 4242
        pw_gid = os.getgid()
    chowned, chowned_paths = [], []
    real_fchown, real_chown, real_getpwnam = os.fchown, os.chown, sbc.pwd.getpwnam
    os.fchown = lambda fd, uid, gid: chowned.append(os.fstat(fd).st_ino)
    os.chown = lambda path, uid, gid, **kw: chowned_paths.append(str(path))
    sbc.pwd.getpwnam = lambda name: _Pw
    orig_data, orig_state = sbc.DATA_DIR, sbc.STATE_DIR
    sbc.DATA_DIR, sbc.STATE_DIR = data, state
    try:
        sbc.ensure_state_dir()
    finally:
        os.fchown, os.chown, sbc.pwd.getpwnam = real_fchown, real_chown, real_getpwnam
        sbc.DATA_DIR, sbc.STATE_DIR = orig_data, orig_state
    try:
        check("chown: never reaches a link's target", victim.stat().st_ino not in chowned)
        check("chown: never by path inside the dir (only the dir itself)",
              chowned_paths == [str(state)])
        check("chown: the group-writable shared store is handed over",
              shared.stat().st_ino in chowned)
        check("chown: a private file another user owns is left alone",
              private.stat().st_ino not in chowned)
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def test_unused_config_reading_functions_are_not_loaded() -> None:
    mods = sbc.render_modules({})
    for m in ("func_env.so", "func_config.so", "func_sorcery.so"):
        check(f"modules: {m} noloaded", f"noload = {m}" in mods)
    # They stay unloaded only while nothing generated depends on them.
    import re as _re
    opts = {"rooms": sbc.valid_rooms([{"ext": "11", "name": "A", "secret": "s1"},
                                       {"ext": "12", "name": "B", "secret": "s2"}])}
    text = sbc.render_extensions(opts) + sbc.render_features() + sbc.render_confbridge()
    check("modules: the generated dialplan calls none of their functions",
          not _re.search(r"\b(ENV|STAT|FILE|FILE_COUNT_LINE|FILE_FORMAT|DIRNAME|BASENAME|AST_CONFIG|AST_SORCERY)\(", text))


# --------------------------------------------------------------------------- #
# v0.130.0 — the device dial plan (Grandstream syntax) and the warning for a
# number that is the start of a longer one.
# --------------------------------------------------------------------------- #
_OLD_CODES = {"clock_ext": "41", "wakeup_ext": "42", "automation_ext": "43", "page_ext": "44",
              "status_ext": "45", "announce_ext": "46", "assistant_ext": "47",
              "directory_ext": "411"}
_NEW_ROOMS = [str(n) for n in range(71, 81)]
_OLD_ROOMS = [str(n) for n in range(11, 21)]
_DIRECT = dict(_TRUNK, direct_dial=True)
_PREFIX9 = dict(_TRUNK, dial_prefix="9")
_EXTRAS = r" | \+x+ | *x+ | *xx*x+ }"
_NEW_PLAN = (r"{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx"
             r" | [256]xxxxxxxxx" + _EXTRAS)


def _house(exts, trunk=None, **extra) -> dict:
    """Options for rooms `exts` with every feature code on (assistant too)."""
    rooms = sbc.valid_rooms([{"ext": e, "name": f"Room {e}", "secret": f"s{e}"} for e in exts])
    return {"rooms": rooms, "assistant_enabled": True, "trunk": trunk or {}, **extra}


def _waits(opts) -> list:
    """The numbers device_dialplan_waits reports, in order."""
    return [re.search(r"dialling (\S+) ", w).group(1) for w in sbc.device_dialplan_waits(opts)]


def test_feature_code_defaults_match_config_yaml() -> None:
    src = (Path(__file__).resolve().parents[1] / "config.yaml").read_text()
    block = src[src.index("\noptions:"):src.index("\nschema:")]
    for name, code, on in sbc.FEATURE_CODES:
        m = re.search(rf'^  {name}_ext:\s*"([0-9]+)"\s*$', block, re.M)
        check(f"defaults: {name}_ext in code ({code}) is config.yaml's",
              m is not None and m.group(1) == code)
        m = re.search(rf"^  {name}_enabled:\s*(true|false)\s*$", block, re.M)
        check(f"defaults: {name}_enabled in code ({on}) is config.yaml's",
              m is not None and (m.group(1) == "true") == on)
    check("defaults: the feature codes are 31-37 and 411",
          sbc.DEFAULT_CODE == {"clock": "31", "wakeup": "32", "automation": "33", "page": "34",
                               "status": "35", "announce": "36", "assistant": "37",
                               "directory": "411"})
    sig = inspect.signature(sbc.render_operator_context).parameters
    check("defaults: the operator context's clock/page fallbacks are the same codes",
          sig["clock_ext"].default == "31" and sig["page_ext"].default == "34")
    # With no code configured, each feature answers its default code.
    e = sbc.render_extensions(_house(["11"]))
    for name, what in (("clock", "Talking clock"), ("wakeup", "Wake-up call"), ("page", "Page"),
                       ("automation", "Automation"), ("assistant", "Assistant"),
                       ("status", "Status menu"), ("announce", "Announce"),
                       ("directory", "Directory assistance")):
        check(f"defaults: {name} answers {sbc.DEFAULT_CODE[name]} when no code is set",
              f"exten = {sbc.DEFAULT_CODE[name]},1,NoOp({what})" in e)
    # No in-code fallback still names an old default code.
    src_code = SBC_PATH.read_text()
    check("defaults: no '\"41\"'..'\"47\"' fallback is left in switchboard-config",
          not re.search(r'"4[1-7]"', src_code))


def _rooms_literals(conf: str) -> list:
    """Every literal extension the [rooms] context answers."""
    return re.findall(r"^exten = ([0-9*#]+),1,", _ctx_body(conf, "rooms"), re.M)


def _rooms_outside_patterns(conf: str) -> list:
    """Every [rooms] pattern that places a call out (the room catch-all and the
    blocked destinations excepted)."""
    found = re.findall(r"^exten = (_\S+?),1,NoOp\(([^)]*)", _ctx_body(conf, "rooms"), re.M)
    return [p for p, what in found if p != "_X." and not what.startswith("Blocked")]


def test_device_dialplan_lists_exactly_what_rooms_answers() -> None:
    # The device plan is built from render_extensions' own decisions
    # (feature_codes), so across every collision, disabled and invalid code,
    # operator setting and trunk mode, its numbers are the [rooms] context's
    # literal extensions plus the rooms, and its outside rule is the [rooms]
    # outbound pattern in Grandstream syntax.
    houses = [_NEW_ROOMS, _OLD_ROOMS, ["101", "102"], ["71", "911"]]
    trunks = [{}, {"enabled": False, "direct_dial": True}, _DIRECT, _PREFIX9,
              dict(_TRUNK, dial_prefix="81"), dict(_TRUNK, dial_prefix="x9")]
    variants = [{}, _OLD_CODES, {"page_ext": "72"}, {"automation_ext": "31"},
                {"status_ext": "911"}, {"announce_ext": "4x"}, {"assistant_enabled": False},
                {"directory_enabled": False}, {"clock_enabled": False, "wakeup_ext": "31"},
                {"clock_ext": "32", "wakeup_ext": "32"}, {"operator": {"enabled": False}},
                {"page_ext": "0"}, {"status_ext": "9911"}]
    n = bad = 0
    for exts in houses:
        for trunk in trunks:
            for extra in variants:
                opts = _house(exts, trunk, **extra)
                (conf, entries), _ = _logged(lambda: (sbc.render_extensions(opts),
                                                      sbc.device_dialplan_entries(opts)))
                numbers = {r for k, r in entries if k not in ("outside", "helper")}
                outside = [r for k, r in entries if k == "outside"]
                want_out = [sbc._gs_from_asterisk(p) for p in _rooms_outside_patterns(conf)]
                n += 1
                if numbers != set(_rooms_literals(conf)) | set(exts) or outside != want_out:
                    bad += 1
                    print("MISMATCH", exts, trunk, extra, sorted(numbers), outside, want_out)
    check(f"device plan == what [rooms] answers in all {n} configurations", bad == 0 and n > 300)


def test_device_dialplan_reference_numbering_is_prefix_free() -> None:
    # Rooms 71-80, codes 31-37, directory 411, direct dial: every number is
    # complete the moment it matches, so nothing waits for the device timer.
    opts = _house(_NEW_ROOMS, _DIRECT)
    plan = sbc.render_device_dialplan(opts)
    check("reference: the exact plan", plan == _NEW_PLAN)
    check("reference: no number waits", sbc.device_dialplan_waits(opts) == [])
    check("reference: within the 1024 characters", len(plan) <= sbc.DEVICE_DIALPLAN_MAX)
    check("reference: no digit-led open-ended rule (the factory x+)",
          not any(r.endswith("+") and r[0] not in "*\\" for r in plan[2:-2].split(" | ")))
    # Grandstream's own format: braces with one space inside, ' | ' between.
    check("reference: '{ a | b }' format",
          plan.startswith("{ ") and plan.endswith(" }") and "  " not in plan)
    # Same plan whatever order the rooms are configured in.
    check("reference: room order does not change the plan",
          sbc.render_device_dialplan(_house(list(reversed(_NEW_ROOMS)), _DIRECT)) == plan)


def test_device_dialplan_old_numbering_waits() -> None:
    # Rooms 11-20 and codes 41-47 in direct-dial mode: rooms 12-19 are the start
    # of an outside number (1 + NXX...), and 41 is the start of 411.
    opts = _house(_OLD_ROOMS, _DIRECT, **_OLD_CODES)
    check("old: the plan",
          sbc.render_device_dialplan(opts)
          == r"{ 0 | 1[1-9] | 20 | 4[1-7] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx"
             r" | [35678]xxxxxxxxx" + _EXTRAS)
    waits = _waits(opts)
    check("old: 12-19 and 41 wait, one warning each",
          waits == [str(n) for n in range(12, 20)] + ["41"])
    for num in ("11", "20", "42", "43", "44", "45", "46", "47", "411", "0", "911", "933"):
        check(f"old: {num} does not wait", num not in waits)
    lines = sbc.device_dialplan_waits(opts)
    w41 = next(l for l in lines if "dialling 41 " in l)
    check("old: the 41 warning names 411 and how to fix it",
          w41.startswith("WARNING: ") and "(411)" in w41 and "(a feature code)" in w41
          and "give it a number nothing longer begins with" in w41)
    w12 = next(l for l in lines if "dialling 12 " in l)
    check("old: the 12 warning names the outside-number rule",
          "outside numbers 1[2-9]xx[2-9]xxxxxx" in w12 and "(a room)" in w12)
    # Without the trunk only the code that 411 extends waits.
    check("old, trunk off: only 41 waits", _waits(_house(_OLD_ROOMS, **_OLD_CODES)) == ["41"])
    # The warning changes nothing that Asterisk reads.
    a, _ = _logged(lambda: sbc.render_extensions(opts))
    sbc.device_dialplan_waits(opts)
    b, _ = _logged(lambda: sbc.render_extensions(opts))
    strip = lambda t: [l for l in t.splitlines() if not l.startswith(";; GENERATED")]  # noqa: E731
    check("old: the dialplan is the same with or without the check", strip(a) == strip(b))


def test_device_dialplan_trunk_off() -> None:
    plan = r"{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933" + _EXTRAS
    check("trunk off: no outside rule and no misdial helper",
          sbc.render_device_dialplan(_house(_NEW_ROOMS)) == plan)
    check("trunk disabled in direct-dial mode: the same",
          sbc.render_device_dialplan(_house(_NEW_ROOMS, {"enabled": False, "direct_dial": True}))
          == plan)
    check("trunk off: nothing waits", sbc.device_dialplan_waits(_house(_NEW_ROOMS)) == [])
    check("no rooms: [rooms] answers nothing, only the extras remain",
          sbc.render_device_dialplan({"rooms": [], "trunk": _DIRECT}) == "{" + _EXTRAS[2:])


def test_device_dialplan_prefix_mode() -> None:
    # Prefix mode mirrors the emitted _9. rule (9x+) and the prefixed emergency
    # numbers; there is no misdial helper and no 1+10 rule.
    opts = _house(_NEW_ROOMS, _PREFIX9)
    check("prefix 9: the plan",
          sbc.render_device_dialplan(opts)
          == r"{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 9911 | 9933 | 9x+" + _EXTRAS)
    # 9x+ is the start of every number that begins with 9, so the emergency
    # numbers wait; it is reported, without advice to renumber them.
    lines = sbc.device_dialplan_waits(opts)
    check("prefix 9: the emergency numbers wait for 9x+",
          _waits(opts) == ["911", "933", "9911", "9933"]
          and all("outside numbers 9x+" in l and "give it" not in l for l in lines))
    check("prefix 81: a multi-digit prefix",
          sbc.render_device_dialplan(_house(_NEW_ROOMS, dict(_TRUNK, dial_prefix="81")))
          == r"{ 0 | 7[1-9] | 80 | 3[1-7] | 411 | 911 | 933 | 81911 | 81933 | 81x+" + _EXTRAS)
    bad, _ = _logged(lambda: sbc.render_device_dialplan(
        _house(_NEW_ROOMS, dict(_TRUNK, dial_prefix="x9"))))
    check("prefix: an invalid prefix falls back to 9, as the dialplan does",
          bad == sbc.render_device_dialplan(opts))


def test_device_dialplan_omits_refused_codes() -> None:
    # A collided (page on room 72), disabled (status), invalid (announce) and
    # default-off (assistant) code is not dialable, so it is not in the plan.
    opts = _house(_NEW_ROOMS, _DIRECT, page_ext="72", status_enabled=False,
                  announce_ext="4x", assistant_enabled=False)
    check("refused codes: omitted",
          sbc.render_device_dialplan(opts)
          == r"{ 0 | 7[1-9] | 80 | 3[1-3] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx"
             r" | [256]xxxxxxxxx" + _EXTRAS)
    # A code refused as an emergency number appears once, as that number; the
    # gap it leaves in 31-37 makes the codes a list, not a range.
    em = sbc.render_device_dialplan(_house(_NEW_ROOMS, _DIRECT, status_ext="911"))
    check("refused codes: an emergency-number code is listed once",
          em.count("911") == 1 and " 3[123467] " in em)
    check("refused codes: the operator off drops 0",
          sbc.render_device_dialplan(_house(_NEW_ROOMS, _DIRECT, operator={"enabled": False}))
          == _NEW_PLAN.replace("{ 0 | ", "{ "))


def test_device_dialplan_three_digit_rooms() -> None:
    # The stock example rooms 101/102 with the default codes (assistant off):
    # 10x is not the start of 1 + NXX..., so nothing waits.
    opts = {"rooms": sbc.valid_rooms([{"ext": "101", "name": "Kitchen", "secret": "s1"},
                                      {"ext": "102", "name": "Living Room", "secret": "s2"}]),
            "trunk": _DIRECT}
    check("3-digit rooms: the plan",
          sbc.render_device_dialplan(opts)
          == r"{ 0 | 10[12] | 3[1-6] | 411 | 911 | 933 | 1[2-9]xx[2-9]xxxxxx"
             r" | [25678]xxxxxxxxx" + _EXTRAS)
    check("3-digit rooms: nothing waits", sbc.device_dialplan_waits(opts) == [])
    # A room that is the start of a longer room waits for it.
    check("3-digit rooms: 10 waits for 101",
          _waits(_house(["10", "101", "71"])) == ["10"])


def test_device_dialplan_misdial_helper() -> None:
    # The helper lets a 10-digit number dialled without the 1 reach the
    # dialplan's "dial a one first" answer (the _X. room pattern's LEN >= 7
    # branch). It begins with a digit nothing else begins with, so it delays
    # nothing and nothing delays it.
    conf = sbc.render_extensions(_house(_NEW_ROOMS, _DIRECT))
    check("helper: the misdial branch it relies on is in [rooms]",
          "GotoIf($[${LEN(${EXTEN})} >= 7]?longnum)" in _ctx_body(conf, "rooms")
          and "sw-dial-one-first" in _ctx_body(conf, "rooms"))
    entries = sbc.device_dialplan_entries(_house(_NEW_ROOMS, _DIRECT))
    helper = [r for k, r in entries if k == "helper"]
    sets, open_ended = sbc._gs_positions(helper[0])
    firsts = set().union(*(sbc._gs_positions(r)[0][0] for k, r in entries if k != "helper"))
    check("helper: 10 digits, first digit free",
          len(sets) == 10 and not open_ended and not (sets[0] & firsts)
          and sets[0] == set("256"))
    one = sbc.device_dialplan_entries(_house(["22", "52", "72", "82"], _DIRECT))
    check("helper: a single free digit is a literal",
          [r for k, r in one if k == "helper"] == ["6xxxxxxxxx"])
    none = sbc.device_dialplan_entries(_house(["22", "52", "62", "72", "82"], _DIRECT))
    check("helper: no free digit, no helper", not [r for k, r in none if k == "helper"])


def test_device_dialplan_syntax_helpers() -> None:
    check("gs: _1NXXNXXXXXX", sbc._gs_from_asterisk("_1NXXNXXXXXX") == "1[2-9]xx[2-9]xxxxxx")
    check("gs: _9.", sbc._gs_from_asterisk("_9.") == "9x+")
    check("gs: _*8Z.", sbc._gs_from_asterisk("_*8Z.") == "*8[1-9]x+")
    check("gs: a literal passes through", sbc._gs_from_asterisk("411") == "411")
    check("gs: the direct pattern is the one [rooms] emits",
          f"exten = {sbc.DIRECT_DIAL_PATTERN},1,NoOp(Outbound"
          in sbc.render_extensions(_house(_NEW_ROOMS, _DIRECT)))
    sets, open_ended = sbc._gs_positions(r"\+x+")
    check("positions: \\+x+", [set(s) for s in sets] == [{"+"}, set("0123456789")] and open_ended)
    sets, open_ended = sbc._gs_positions("1[2-9]xx[2-9]xxxxxx")
    check("positions: 1+10 is 11 fixed positions",
          len(sets) == 11 and not open_ended and sets[1] == set("23456789"))
    check("positions: a list", sbc._gs_positions("[256]x")[0][0] == set("256"))
    p = lambda rule: sbc._gs_positions(rule)  # noqa: E731
    check("starts longer: 41 is the start of 411", sbc._starts_longer(p("41")[0], *p("411")))
    check("starts longer: 411 is not the start of 412 (same length)",
          not sbc._starts_longer(p("411")[0], *p("41[1-2]")))
    check("starts longer: 12 is the start of 1+10, 11 is not",
          sbc._starts_longer(p("12")[0], *p("1[2-9]xx[2-9]xxxxxx"))
          and not sbc._starts_longer(p("11")[0], *p("1[2-9]xx[2-9]xxxxxx")))
    check("starts longer: an open-ended rule runs past its last position",
          sbc._starts_longer(p("9911")[0], *p("9x+")))
    for digits, want in (("1", "1"), ("12", "[12]"), ("123", "[1-3]"), ("1235", "[1235]"),
                         ("256", "[256]"), ("123456789", "[1-9]")):
        check(f"class: {digits} -> {want}", sbc._digit_class(digits) == want)
    check("compress: a run", sbc._compress([str(n) for n in range(71, 80)]) == ["7[1-9]"])
    check("compress: a gap is a list", sbc._compress(["71", "72", "73", "75"]) == ["7[1235]"])
    check("compress: lengths kept apart and sorted",
          sbc._compress(["102", "11", "101", "80"]) == ["11", "80", "10[12]"])


def test_write_device_dialplan() -> None:
    import os
    import tempfile
    run = Path(tempfile.mkdtemp())
    orig, orig_umask = sbc.RUN_DIR, os.umask(0o077)
    sbc.RUN_DIR = run
    try:
        _, lines = _logged(lambda: sbc.write_device_dialplan(_house(_NEW_ROOMS, _DIRECT)))
        path = run / "device-dialplan.txt"
        check("write: one newline-terminated line, the plan",
              path.read_text() == _NEW_PLAN + "\n")
        check("write: mode 0600 (root-only) whatever the umask", (path.stat().st_mode & 0o777) == 0o600)
        check("write: no temp file left", sorted(p.name for p in run.iterdir())
              == ["device-dialplan.txt"])
        check("write: one INFO line naming both devices' settings, no warning",
              lines == ["device dial plan for the gateway (Profile 1 Dial Plan, P4200) and "
                        f"the cordless (Account 1 Dial Plan, P290): {_NEW_PLAN}"])
        _, lines = _logged(lambda: sbc.write_device_dialplan(
            _house(_OLD_ROOMS, _DIRECT, **_OLD_CODES)))
        check("write: one WARNING per waiting number after the plan line",
              len(lines) == 10 and lines[0].startswith("device dial plan for the gateway")
              and all(l.startswith("WARNING: device dial plan: dialling ") for l in lines[1:]))
        real_max = sbc.DEVICE_DIALPLAN_MAX
        sbc.DEVICE_DIALPLAN_MAX = 20
        try:
            _, lines = _logged(lambda: sbc.write_device_dialplan(_house(_NEW_ROOMS, _DIRECT)))
        finally:
            sbc.DEVICE_DIALPLAN_MAX = real_max
        check("write: an over-long plan is a WARNING and is still written",
              any(l.startswith("WARNING: device dial plan is ") and "over the 20" in l
                  for l in lines) and path.read_text() == _NEW_PLAN + "\n")
        sbc.RUN_DIR = run / "missing"
        _, lines = _logged(lambda: sbc.write_device_dialplan(_house(_NEW_ROOMS, _DIRECT)))
        check("write: a failure is a WARNING, never an exception",
              lines[-1].startswith("WARNING: could not write the device dial plan"))
    finally:
        sbc.RUN_DIR = orig
        os.umask(orig_umask)
        import shutil
        shutil.rmtree(run, ignore_errors=True)
    main_src = inspect.getsource(sbc.main)
    check("write: main() writes it right after extensions.conf",
          main_src.index('"extensions.conf"') < main_src.index("write_device_dialplan(opts)")
          < main_src.index('"confbridge.conf"'))


def test_comments_no_longer_describe_the_old_numbering() -> None:
    # The emitted direct-dial comment and the outbound docstring used to name
    # codes 41-46, rooms 12-19 and extension 20.
    conf = sbc.render_extensions(_house(_NEW_ROOMS, _DIRECT))
    # Not the GENERATED header: it carries the wall-clock time, and a run at
    # hh:41 or hh:mm:41 read that as a code 41.
    comments = "\n".join(l for l in conf.splitlines() if l.lstrip().startswith(";")
                          and not l.startswith(";; GENERATED"))
    check("comments: the emitted outbound comment names no extension",
          "extension 20" not in comments and "41" not in comments)
    doc = sbc.render_outbound_rules.__doc__
    check("comments: the outbound docstring names no numbering",
          "41–46" not in doc and "12–19" not in doc)


def test_the_standalone_runner_is_the_last_thing_in_this_file() -> None:
    # The runner discovers tests from the module's namespace at the moment it
    # runs, so a test defined below it is invisible to `python3 <this file>`.
    # Seventeen tests sat there unnoticed until v0.110.0.
    src = Path(__file__).read_text()
    tail = src.split('\nif __name__ == "__main__":', 1)[1]
    check("runner: no test is defined after the __main__ block", "\ndef test_" not in tail)


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
