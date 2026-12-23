"""Tests for switchboard-stt's resident-whisper-server dispatch + fallback.

Plain python3, no deps:

    python3 switchboard/tests/test_switchboard_stt_server.py

Monkeypatches http.client so no real server/model is needed. Verifies the
timeout-budget contract that keeps server-timeout + CLI-fallback under the AGI's
~25s hard kill: a connect-phase miss falls back to whisper-cli, but a POST-connect
read hang returns '' (the AGI re-records) instead of stacking a 20s CLI run.
"""
import os
import socket
import tempfile
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
# switchboard-stt imports `match`/`lights_match` from the operator dir.
sys.path.insert(0, str(ROOT / "rootfs" / "usr" / "share" / "switchboard" / "operator"))
STT = ROOT / "rootfs" / "usr" / "bin" / "switchboard-stt"
stt = SourceFileLoader("switchboard_stt", str(STT)).load_module()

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


def _fake_conn(behavior: str, sink: dict):
    """A stand-in http.client.HTTPConnection whose behavior is scripted."""
    class _Resp:
        def __init__(self, status, data):
            self.status = status
            self._data = data

        def read(self):
            return self._data

    class _Conn:
        def __init__(self, host, port, timeout=None):
            self.sock = types.SimpleNamespace(settimeout=lambda t: sink.__setitem__("read_to", t))

        def connect(self):
            if behavior == "refused":
                raise ConnectionRefusedError("connection refused")

        def request(self, method, url, body=None, headers=None):
            sink["url"] = url
            sink["body"] = body
            sink["headers"] = headers

        def getresponse(self):
            if behavior == "hang":
                raise socket.timeout("read timed out")
            if behavior == "reset":
                raise ConnectionResetError("server crashed mid-request")
            if behavior == "http500":
                return _Resp(500, b"upstream error")
            if behavior == "okempty":
                return _Resp(200, b'{"text":""}')
            return _Resp(200, b'{"text":"[BLANK_AUDIO] Cordless."}')

        def close(self):
            pass

    return _Conn


def _run(behavior: str, prompt: str = "kitchen office"):
    """Drive stt.transcribe() with a scripted fake server; return
    (result, cli_calls, sink)."""
    sink = {"cli": 0}
    orig_conn = stt.http.client.HTTPConnection
    orig_cli = stt._transcribe_cli
    stt.http.client.HTTPConnection = _fake_conn(behavior, sink)

    def fake_cli(wav16, p):
        sink["cli"] += 1
        return "CLI-RESULT"

    stt._transcribe_cli = fake_cli
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(b"RIFF....WAVEfmt ")
            wav = tf.name
        result = stt.transcribe(wav, prompt)
    finally:
        stt.http.client.HTTPConnection = orig_conn
        stt._transcribe_cli = orig_cli
    return result, sink["cli"], sink


def test_server_ok_no_cli() -> None:
    r, cli, _ = _run("ok")
    check("server 200 -> normalized text, whisper-cli NOT run", r == "Cordless." and cli == 0)


def test_connect_refused_falls_back_to_cli() -> None:
    r, cli, _ = _run("refused")
    check("connect refused (server down) -> falls back to whisper-cli",
          r == "CLI-RESULT" and cli == 1)


def test_read_hang_returns_empty_without_cli() -> None:
    # THE budget guard: a post-connect hang must NOT stack a 20s CLI run under
    # the AGI's 25s kill — return '' so the AGI's re-record loop handles it.
    r, cli, _ = _run("hang")
    check("server accepted then hung -> '' and NO whisper-cli (budget guard)",
          r == "" and cli == 0)


def test_http_error_returns_empty_without_cli() -> None:
    # A non-200 arrives after connect; falling back to a 20s CLI here could stack
    # over the read budget and blow the 25s AGI kill, so return '' (re-record).
    r, cli, _ = _run("http500")
    check("server HTTP 500 -> '' and NO whisper-cli (budget-safe)", r == "" and cli == 0)


def test_midrequest_reset_returns_empty_without_cli() -> None:
    # The reviewed defect: a mid-request reset (ConnectionResetError — an OSError,
    # NOT a socket.timeout) must NOT fall through to a stacked 20s CLI run.
    r, cli, _ = _run("reset")
    check("server reset mid-request -> '' and NO whisper-cli (the budget fix)",
          r == "" and cli == 0)


def test_empty_transcript_not_double_charged() -> None:
    r, cli, _ = _run("okempty")
    check("server 200 empty text is a VALID '' (silence) -> no CLI re-charge",
          r == "" and cli == 0)


def test_multipart_prompt_only_when_bias_set() -> None:
    _, _, sink = _run("ok", prompt="kitchen office")
    check("multipart carries the prompt field when bias set",
          b'name="prompt"' in sink["body"] and b"kitchen office" in sink["body"])
    _, _, sink2 = _run("ok", prompt="")
    check("multipart omits the prompt field when bias empty",
          b'name="prompt"' not in sink2["body"])
    check("multipart carries the WAV file + json response_format",
          b'filename="a.wav"' in sink["body"] and b"json" in sink["body"])


def test_normalize_identical_on_server_path() -> None:
    # The [BLANK_AUDIO] bracket whisper emits must be stripped on the server path
    # exactly as on the CLI path (shared _normalize).
    r, _, _ = _run("ok")
    check("server transcript passes through _normalize (brackets stripped)",
          "[" not in r and r == "Cordless.")


def test_read_timeout_default_and_override() -> None:
    # REGRESSION (live, 11/68 operator requests — 33% on the worst day): the old
    # 8s read budget expired while whisper-server was still legitimately decoding
    # a full 10s recording under load, forcing the caller into a re-record loop.
    # Default is now 24 (~3x the worst observed decode); env override must win.
    # Reload the module fresh both ways — the constant binds at import time.
    orig = os.environ.pop("SW_WHISPER_READ_TIMEOUT", None)
    try:
        fresh = SourceFileLoader("switchboard_stt_default", str(STT)).load_module()
        check("timeout: default read budget is 24s", fresh.WHISPER_READ_TIMEOUT == 24.0)
        os.environ["SW_WHISPER_READ_TIMEOUT"] = "6"
        fresh2 = SourceFileLoader("switchboard_stt_env", str(STT)).load_module()
        check("timeout: SW_WHISPER_READ_TIMEOUT env override wins",
              fresh2.WHISPER_READ_TIMEOUT == 6.0)
    finally:
        if orig is None:
            os.environ.pop("SW_WHISPER_READ_TIMEOUT", None)
        else:
            os.environ["SW_WHISPER_READ_TIMEOUT"] = orig
        sys.modules.pop("switchboard_stt_default", None)
        sys.modules.pop("switchboard_stt_env", None)


def test_server_disabled_uses_cli() -> None:
    orig = stt.WHISPER_SERVER
    stt.WHISPER_SERVER = False
    try:
        r, cli, _ = _run("ok")  # even with a working fake server, must skip it
    finally:
        stt.WHISPER_SERVER = orig
    check("SW_WHISPER_SERVER off -> whisper-cli only (kill-switch)",
          r == "CLI-RESULT" and cli == 1)


def test_time_prompt_primes_the_cancel_vocabulary() -> None:
    """The wake-up flow OFFERS "cancel" aloud, so the recognizer must expect it.

    sw-wakeup-change says "To set a new time, say it now. To cancel, say
    cancel.", and switchboard-stt's time mode accepts cancel/clear/remove/
    delete/never mind/stop/forget — but
    whisper needs a PRIOR for those words or it returns a sound-alike. Observed
    live 2026-08-21 05:58:35 and 05:58:51: a caller said "cancel" twice at that
    prompt and got 'Campbell.' then 'Campful.'; neither matched, both attempts
    were burned, and the 06:00 wake-up they were cancelling stayed set. The
    lights menu documents the identical failure for "list" ('Left'/'Lift').
    This pins the contract: every word the caller is INVITED to say must appear
    in the prior."""
    prompt = stt._TIME_PROMPT.lower()
    check("time prompt: primes 'cancel' (the word the caller is told to say)",
          "cancel" in prompt)
    # And it must still be a TIME prompt — the cancel priming cannot crowd out
    # the vocabulary the flow exists to recognize.
    for w in ("a.m.", "thirty", "quarter", "noon", "midnight"):
        check(f"time prompt: still primes {w!r}", w in prompt)


def test_cancel_synonyms_and_prior_are_one_contract() -> None:
    # The parser's synonym set and whisper's prior are two halves of one
    # contract: a synonym the prior never mentions is effectively unreachable on
    # an 8 kHz phone line, which is exactly how "cancel" failed live.
    src = open(STT).read()
    check("time mode: parser still accepts the cancel family",
          all(w in src for w in ("cancel", "clear", "remove", "delete",
                                 "never mind", "stop", "forget")))
    check("time mode: and the prior names the word the caller is TOLD to say",
          "cancel" in stt._TIME_PROMPT.lower())


# --------------------------------------------------------------------------- #
# Recognised words in the add-on journal (2026-09-14)
#
# Every AGI forwards this program's stderr, and that lands in the add-on
# journal: served by the Supervisor, kept a few days, kept across a host
# reboot. The live journal held six `heard=` lines in one day, from the wake-up
# flow as well as the assistant, while `assistant_transcripts` gated only the
# assistant's private ledger. These drive main() itself, per mode and branch.
# --------------------------------------------------------------------------- #

# Distinctive, so its absence from stderr means something; not a time of day.
HEARD = "switch the zebra lamp to blue"


def _stt_main(monkeypatch, capsys, mode, *, parse=None, resolved="11"):
    import types as _t
    monkeypatch.setattr(stt, "_recording_to_text", lambda infile, prompt: HEARD)
    monkeypatch.setattr(sys, "argv", ["switchboard-stt", "--in", "rec.wav", "--mode", mode])
    monkeypatch.setattr(sys, "path", list(sys.path))   # time mode inserts a path
    monkeypatch.setitem(sys.modules, "timeparse", _t.SimpleNamespace(parse=lambda t: parse))
    monkeypatch.setattr(stt, "load_operator",
                        lambda: {"rooms": [{"ext": "11", "name": "Kitchen"}],
                                 "synonyms": {}, "threshold": 0.6})
    monkeypatch.setattr(stt, "resolve_rooms_text", lambda *a, **k: resolved)
    capsys.readouterr()
    assert stt.main() == 0
    return capsys.readouterr()


# (mode, stubs, what the line must still say, what stdout must still carry)
_BRANCHES = [
    ("transcribe", {}, "transcribe heard=", HEARD),
    ("time", {"parse": "06:30"}, "-> time=06:30", "06:30"),
    ("time", {"parse": None}, "-> time=None", ""),
    ("rooms", {"resolved": "automation"}, "-> automation", "automation"),
    ("rooms", {"resolved": "11"}, "-> ext=11", "11"),
    ("rooms", {"resolved": "status"}, "-> ext=status", "status"),
]


def test_a_status_request_prints_the_topic_it_names(monkeypatch, capsys) -> None:
    """`status:weather`, so that dial-a-status can answer without asking again.
    What is printed is one of status_match's own words, never the caller's."""
    real = stt._recording_to_text, stt.resolve_rooms_text, stt.load_operator
    try:
        monkeypatch.setattr(sys, "argv", ["switchboard-stt", "--in", "rec.wav", "--mode", "rooms"])
        monkeypatch.setattr(stt, "transcripts_allowed", lambda: False)
        for heard, name, printed, line in (
                ("Weather.", "Kitchen", "status:weather", "-> ext=status topic=weather"),
                ("What's the power doing?", "Kitchen", "status:power", "-> ext=status topic=power"),
                ("How's the house?", "Kitchen", "status:house", "-> ext=status topic=house"),
                ("Status.", "Kitchen", "status", "-> ext=status"),
                ("The temperature?", "Kitchen", "status", "-> ext=status"),
                ("Weather and power.", "Kitchen", "status", "-> ext=status"),
                # A room named for a topic is still connected, and other requests
                # carry none.
                ("Weather.", "Weather", "11", "-> ext=11"),
                ("What time is it?", "Kitchen", "clock", "-> ext=clock"),
                ("Lights at the house", "Kitchen", "automation", "-> automation"),
                ("Banana potato", "Kitchen", "", "-> ext=None")):
            monkeypatch.setattr(stt, "_recording_to_text", lambda *_a, _h=heard: _h)
            monkeypatch.setattr(stt, "load_operator", lambda _n=name: {
                "rooms": [{"ext": "11", "name": _n}], "synonyms": {}, "threshold": 0.6})
            capsys.readouterr()
            assert stt.main() == 0
            got = capsys.readouterr()
            check(f"stt topic: {heard!r} prints {printed!r} ({got.out.strip()!r})",
                  got.out == (printed + "\n" if printed else ""))
            check(f"stt topic: {heard!r} logs {line!r}", got.err.rstrip("\n").endswith(line))
        monkeypatch.setattr(stt, "status_match", None)
        monkeypatch.setattr(stt, "_recording_to_text", lambda *_a: "Weather.")
        capsys.readouterr()
        assert stt.main() == 0
        check("stt topic: without the matcher the caller gets the menu",
              capsys.readouterr().out == "status\n")
    finally:
        stt._recording_to_text, stt.resolve_rooms_text, stt.load_operator = real


def test_the_words_reach_stderr_only_when_the_policy_says_true(tmp_path, monkeypatch, capsys) -> None:
    feats = tmp_path / "features.json"
    monkeypatch.setattr(stt, "FEATURES", str(feats))
    policies = [
        ('{"assistant": {"transcripts": true}}', True),
        ('{"assistant": {"transcripts": false}}', False),
        (None, False),                                   # no file: fails closed
        ("{not json", False),                            # unreadable: fails closed
        ('{"assistant": {"transcripts": "yes"}}', False),  # only a real true
        ('{"wakeup": {}}', False),                       # no policy at all
        ('{"assistant": {}}', False),                    # a section without the key
    ]
    for body, words in policies:
        if body is None:
            if feats.exists():
                feats.unlink()
        else:
            feats.write_text(body)
        for mode, stubs, outcome, stdout in _BRANCHES:
            got = _stt_main(monkeypatch, capsys, mode, **stubs)
            label = f"{mode} {outcome!r} with policy {body!r}"
            check(f"stt journal: the outcome is still logged ({label})", outcome in got.err)
            check(f"stt journal: stdout is unchanged ({label})", got.out.strip() == stdout)
            if words:
                check(f"stt journal: the words are there when allowed ({label})",
                      repr(HEARD) in got.err)
            else:
                check(f"stt journal: no recognised word reaches stderr ({label})",
                      "zebra" not in got.err)
                check(f"stt journal: only the length does ({label})",
                      f"<{len(HEARD)} chars>" in got.err)
    # The cancel branch needs a cancel word in what was heard.
    feats.write_text('{"assistant": {"transcripts": false}}')
    monkeypatch.setattr(stt, "_recording_to_text", lambda i, p: "cancel the zebra one")
    monkeypatch.setattr(sys, "argv", ["switchboard-stt", "--in", "r.wav", "--mode", "time"])
    monkeypatch.setitem(sys.modules, "timeparse", types.SimpleNamespace(parse=lambda t: None))
    monkeypatch.setattr(sys, "path", list(sys.path))
    capsys.readouterr()
    stt.main()
    got = capsys.readouterr()
    check("stt journal: CANCEL is logged without the words",
          "-> CANCEL" in got.err and "zebra" not in got.err and got.out.strip() == "CANCEL")


def test_the_option_reaches_switchboard_stt_through_features_json(tmp_path, monkeypatch, capsys) -> None:
    """The options -> AGI bridge, end to end: the file switchboard-config stages
    is the one this program reads, under the key it writes. An AGI option that
    never arrives is inert however the tests of its reader look."""
    sbc = SourceFileLoader("sbc_stt_bridge", str(ROOT / "rootfs" / "usr" / "bin"
                                                   / "switchboard-config")).load_module()
    check("stt journal: the staged path is the production one",
          stt.FEATURES == "/run/switchboard/features.json")
    check("stt journal: and it is where switchboard-config writes",
          str(sbc.RUN_DIR / "features.json") == stt.FEATURES)
    monkeypatch.setattr(sbc, "RUN_DIR", tmp_path)
    monkeypatch.setattr(stt, "FEATURES", str(tmp_path / "features.json"))
    for option, words in ((False, False), (True, True)):
        sbc.write_features_runtime({"assistant_transcripts": option})
        got = _stt_main(monkeypatch, capsys, "transcribe")
        check(f"stt journal: assistant_transcripts={option} is honoured",
              (repr(HEARD) in got.err) is words and ("zebra" in got.err) is words)


# --------------------------------------------------------------------------- #
# Rooms mode: an extension, a hesitation, or a number with a unit
# --------------------------------------------------------------------------- #
ROOMS = [{"ext": e, "name": n} for e, n in (
    ("71", "Family Room"), ("72", "Kitchen"), ("73", "Living Room"),
    ("74", "Master Bedroom"), ("75", "Garage"), ("76", "Office"), ("77", "Guest Room"),
    ("78", "Gym"), ("79", "Cordless"), ("80", "Computer"))]


def _rooms(form: str, want: str, rooms=ROOMS, synonyms=None) -> None:
    got = stt.resolve_rooms_text(form, rooms, synonyms)
    check(f"rooms: {form!r} -> {want!r} (got {got!r})", got == want)


def test_rooms_a_hesitation_connects() -> None:
    # 0.130.0 asked again for every one of these; after two, the caller is cut off.
    for form, want in [("Seventy... six.", "76"), ("Seventy, uh, seven.", "77"),
                       ("Seventy. Six.", "76"), ("Seventy\u2026 six", "76"),
                       ("Seventy, um, one, please.", "71"), ("Seventy. Um. Two.", "72"),
                       ("Extension seventy... eight.", "78"), ("Seventy, nine.", "79"),
                       ("Uh, seventy... uh... four.", "74"), ("Seventy? Five.", "75"),
                       ("70... 3.", "73"), ("Oh, seven one.", "71"),
                       ("Seventy. Seven one.", "71"), ("Eighty, eight-zero.", "80")]:
        _rooms(form, want)
    # Not a room, and not a feature: ask again.
    for form in ("Seventy.", "Seventy... ten.", "Thirty... one.", "Sixty, uh, one.",
                 "Seventy... one moment.", "Uh, seventy. One second."):
        _rooms(form, "")


def test_rooms_a_plain_extension_still_connects() -> None:
    for form, want in [("Seventy-two.", "72"), ("Extension seventy-two, please.", "72"),
                       ("72", "72"), ("Seven two.", "72"), ("Page seventy-two.", "72"),
                       # A feature word in the same breath takes nothing from it.
                       ("The power is off, seventy-two.", "72"),
                       ("Seventy-two, please. The power is out in the garage.", "72"),
                       ("Get me seventy-two, the power is out.", "72"),
                       ("Seventy-two, if you have the time.", "72")]:
        _rooms(form, want)


def test_rooms_a_number_with_a_unit_is_not_an_extension() -> None:
    for form, want in [("Is it seventy-two degrees?", ""), ("Seventy-eight degrees outside.", ""),
                       ("It's 74\u00b0 in here.", ""), ("Seventy-five percent.", ""),
                       ("Eighty o'clock?", ""), ("Battery at seventy-five percent.", "status"),
                       ("Is the battery at 75%?", "status"),
                       ("Is the temperature seventy-two degrees?", "status")]:
        _rooms(form, want)


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
