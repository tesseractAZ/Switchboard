"""Why the outside line is not registered (webui/trunk_reason.py).

    python3 -m pytest switchboard/tests/test_trunk_reason.py

AMI reports "Rejected" for a registration that failed and will be retried, for
one Asterisk has given up on, for a provider that refused it and for one that
never answered (2026-12-20, about three minutes of silence). The log line tells
them apart. These pin the reader to the messages Asterisk writes, copied from
the source of the version the add-on ships, and to when it must say nothing.
"""
import datetime
import os
import shutil
import tempfile
from importlib.machinery import SourceFileLoader
from pathlib import Path

_PATH = (Path(__file__).resolve().parents[1] / "rootfs" / "usr" / "share" / "switchboard"
         / "webui" / "trunk_reason.py")
tr = SourceFileLoader("trunk_reason_under_test", str(_PATH)).load_module()

_failures = 0


def check(name: str, cond: bool) -> None:
    global _failures
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        _failures += 1
    assert cond, name


# The provider and the account a line names: neither may leave the module.
_SERVER, _CLIENT = "sip:pop7.example.net:5060", "sip:100077_house@example.org"

# The format strings of res_pjsip_outbound_registration.c, Asterisk 20.11.1
# (schedule_retry and handle_registration_response), in the source's own words.
_NO_RESPONSE = "No response received from '%s' on registration attempt to '%s', retrying in '%u'"
_TEMPORAL = "Temporal response '%d' received from '%s' on registration attempt to '%s', retrying in '%u'"
_FORBIDDEN = ("403 Forbidden fatal response received from '%s' on registration attempt to '%s', "
              "retrying in '%u' seconds")
_FATAL = ("'%d' fatal response received from '%s' on registration attempt to '%s', "
          "retrying in '%u' seconds")
_MAXIMUM = ("Maximum retries reached when attempting outbound registration to '%s' with client "
            "'%s', stopping registration attempt")
_FATAL_STOP = ("Fatal response '%d' received from '%s' on registration attempt to '%s', "
               "stopping outbound registration")
_FATAL_SILENT = "Fatal registration attempt to '%s', stopping outbound registration"

_AT = datetime.datetime(2026, 12, 20, 16, 8, 6, tzinfo=datetime.timezone(datetime.timedelta(hours=-7)))
_T0 = _AT.timestamp()


def _line(message: str, after: float = 0, level: str = "WARNING[13223]",
          source: str = "res_pjsip_outbound_registration.c") -> str:
    at = _AT + datetime.timedelta(seconds=after)
    return f"[{at:%Y-%m-%d %H:%M:%S}.528 -0700] {level} {source}: {message}"


def _no_response(retry: int = 60) -> str:
    return _NO_RESPONSE.replace("%u", "%d") % (_SERVER, _CLIENT, retry)


class _Log:
    """A log file holding `lines`, removed at the end."""

    def __init__(self, *lines: str, end: str = "\n"):
        self.dir = tempfile.mkdtemp(prefix="sb-trunk-reason-")
        self.path = os.path.join(self.dir, "asterisk.log")
        with open(self.path, "w", encoding="utf-8", newline="") as fh:
            fh.write("\n".join(lines) + end)

    def __enter__(self):
        return self.path

    def __exit__(self, *_exc):
        shutil.rmtree(self.dir, ignore_errors=True)


def _read(*lines: str, after: float = 0, status: str = "Rejected"):
    with _Log(*lines) as path:
        return tr.explain(status, _T0 + after, path)


def test_each_message_asterisk_writes_is_read() -> None:
    ints = lambda fmt: fmt.replace("%u", "%d")  # noqa: E731
    for fmt, args, want, detail in (
            (_NO_RESPONSE, (_SERVER, _CLIENT, 60), ("no answer", None, 60), "no answer"),
            (_TEMPORAL, (503, _SERVER, _CLIENT, 60),
             ("provider error", 503, 60), "provider error (503)"),
            (_TEMPORAL, (401, _SERVER, _CLIENT, 61), ("refused", 401, 61), "refused (401)"),
            (_FORBIDDEN, (_SERVER, _CLIENT, 300), ("refused", 403, 300), "refused (403)"),
            (_FATAL, (404, _SERVER, _CLIENT, 120), ("refused", 404, 120), "refused (404)"),
            (_MAXIMUM, (_SERVER, _CLIENT), ("", None, None), "stopped trying"),
            (_FATAL_STOP, (403, _SERVER, _CLIENT), ("refused", 403, None),
             "refused (403), stopped trying"),
            (_FATAL_SILENT, (_CLIENT,), ("no answer", None, None), "no answer, stopped trying")):
        got = _read(_line(ints(fmt) % args))
        check(f"{fmt[:34]!r} {args[0]!r:.8}: {got}", got is not None and got[:3] == want)
        check(f"{fmt[:34]!r}: the whole wait is left", got.left_s == want[2])
        check(f"{fmt[:34]!r}: retrying is {want[2] is not None}",
              got.retrying is (want[2] is not None))
        check(f"{fmt[:34]!r}: the words ({got.detail!r})", got.detail == detail)
        check(f"{fmt[:34]!r}: no host and no account in it",
              not any(s in repr(got) + got.detail for s in ("pop7", "example.org", "100077", "sip:")))


def test_the_kind_of_answer_follows_the_code() -> None:
    for code, want in ((302, "provider error"), (399, "provider error"), (400, "refused"),
                       (407, "refused"), (408, "provider error"), (409, "refused"),
                       (499, "refused"), (500, "provider error"), (599, "provider error"),
                       (600, "refused"), (603, "refused")):
        got = _read(_line(_FATAL.replace("%u", "%d") % (code, _SERVER, _CLIENT, 120)))
        check(f"SIP {code}: {want} ({got})", got is not None and got.what == want)


def test_only_rejected_is_explained() -> None:
    """A success logs nothing, so a line outlives the failure it reports: under
    any other status it says nothing of the state now."""
    for status in ("Registered", "Unregistered", "Unknown", "Stopped", "", None):
        check(f"status {status!r}: nothing", _read(_line(_no_response()), status=status) is None)
    for status in ("Rejected", " rejected "):
        check(f"status {status!r}: read", _read(_line(_no_response()), status=status) is not None)


def test_a_retry_announced_counts_until_it_must_have_been_answered() -> None:
    check("the constants are the ones the module explains",
          (tr.RETRY_SLACK_S, tr.CLOCK_STEP_S, tr.TAIL_BYTES) == (300, 5, 256 * 1024))
    for retry in (60, 300):
        for after, current in ((0, True), (retry, True), (retry + 300, True), (retry + 301, False),
                               (86400, False), (-5, True), (-6, False)):
            got = _read(_line(_no_response(retry)), after=after)
            check(f"retry {retry} s, read {after} s after: {'current' if current else 'unknown'}",
                  (got is not None) is current)
    # A host with eight silent addresses: 60 s, then 32 s for each, then the line.
    check("still retrying while eight addresses are tried in turn",
          _read(_line(_no_response()), after=60 + 8 * 32).retrying is True)
    for after, left in ((0, 300), (240, 60), (300, 0), (310, -10), (-5, 300)):
        check(f"read {after} s after, {left} s of the wait are left",
              _read(_line(_no_response(300)), after=after).left_s == left)
    stopped = _line(_MAXIMUM % (_SERVER, _CLIENT))
    check("one that says Asterisk stopped has no such end",
          _read(stopped, after=30 * 86400) == ("", None, None, None))


def test_the_newest_failure_wins_and_other_lines_are_passed_over() -> None:
    stop, retry = _MAXIMUM % (_SERVER, _CLIENT), _no_response()
    check("stopped after retrying: stopped",
          _read(_line(retry), _line(stop, 60), after=70).retrying is False)
    check("retrying after stopped (a re-register was sent): retrying",
          _read(_line(stop), _line(retry, 60), after=70).retrying is True)
    check("an expired newest line is not replaced by an older one that has no end",
          _read(_line(stop), _line(retry, 60), after=3600) is None)
    check("lines of other modules, and others of this one, are passed over",
          _read(_line(retry), _line("Endpoint 16 is now Unreachable", 5, "VERBOSE[1]",
                                    "res_pjsip/pjsip_configuration.c"),
                _line("Failed to create authenticated REGISTER request to server '%s' from "
                      "client '%s'" % (_SERVER, _CLIENT), 6), after=7).what == "no answer")
    check("a line with a call id is read",
          _read(_line(retry, level="WARNING[13223][C-0000001f]")) is not None)
    check("a log without one says nothing", _read(_line("hello", source="pbx.c")) is None)


def test_a_stamp_that_is_no_date_says_nothing() -> None:
    bad = _line(_no_response()).replace("2026-12-20", "2026-13-40")
    check("an impossible date: nothing", _read(bad) is None)
    check("and it does not fall back to an older line that has no end",
          _read(_line(_MAXIMUM % (_SERVER, _CLIENT)), bad) is None)
    old = "[Dec 20 16:08:06] WARNING[1] res_pjsip_outbound_registration.c: " + _no_response()
    check("a stamp from before v0.107.0, with no year: nothing", _read(old) is None)


def test_text_a_caller_chooses_is_never_read_as_a_line() -> None:
    """The same file holds the dialplan trace, which quotes an outside caller's
    name. Quoted inside a line it is not at the start of one, and a character
    that str.splitlines() breaks at does not make it so."""
    forged = _line(_FATAL_SILENT % _CLIENT)
    for sep in ("", " ", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029", "\r"):
        trace = _line(f'Executing [s@from-trunk:1] NoOp("PJSIP/trunk-1", "{sep}{forged}', 1,
                      "VERBOSE[1][C-00000001]", "pbx.c")
        check(f"forged after {sep!r}: not read", _read(trace) is None)
        check(f"forged after {sep!r}: the real line still is",
              _read(_line(_no_response()), trace).what == "no answer")
    check("another module quoting the message is not read",
          _read(_line(_no_response(), source="app_verbose.c")) is None)
    check("nor is one at another level",
          _read(_line(_no_response(), level="VERBOSE[1]")) is None)


def test_the_read_is_bounded_and_never_through_a_link() -> None:
    pad = _line("x" * 200, source="pbx.c")
    far = [_line(_no_response())] + [pad] * (tr.TAIL_BYTES // (len(pad) + 1) + 1)
    check("a line further back than the tail is not read", _read(*far) is None)
    check("one inside it is", _read(*far[1:], far[0]) is not None)
    with _Log(_line(_no_response())) as path:
        check("precondition: the file itself is read",
              tr.explain("Rejected", _T0, path) is not None)
        link, fifo = path + ".link", path + ".fifo"
        os.symlink(path, link)
        os.mkfifo(fifo)
        for name, target in (("a link to it", link), ("a FIFO", fifo),
                             ("a directory", os.path.dirname(path)),
                             ("no file", path + ".absent")):
            check(f"{name}: nothing", tr.explain("Rejected", _T0, target) is None)


def test_the_default_is_the_private_log_and_the_clock() -> None:
    import re
    paths = {name: re.findall(r'(?m)^(?:ENDPOINT_)?LOG_PATH = os\.environ\.get\(\s*"(\w*LOG)",\s*"([^"]+)"\)',
                              path.read_text(encoding="utf-8"))
             for name, path in (("here", _PATH),
                                ("rtpmon", _PATH.parents[1] / "rtpmon" / "poller.py"))}
    check(f"the setting and the default path are rtpmon's endpoint reader's ({paths})",
          paths["here"] == paths["rtpmon"]
          == [("SWITCHBOARD_ASTERISK_LOG", "/data/state/asterisk.log")])
    real_path, real_time = tr.LOG_PATH, tr.time.time
    with _Log(_line(_no_response())) as path:
        try:
            tr.LOG_PATH, tr.time.time = path, lambda: _T0 + 10
            check("read with no arguments", tr.explain("Rejected") is not None)
            tr.time.time = lambda: _T0 + 86400
            check("and judged by the clock", tr.explain("Rejected") is None)
        finally:
            tr.LOG_PATH, tr.time.time = real_path, real_time


def test_a_file_that_cannot_be_read_closes_what_it_opened() -> None:
    closed, real = [], (tr.os.pread, tr.os.close)

    def _fail(*_a):
        raise OSError("I/O error")
    with _Log(_line(_no_response())) as path:
        try:
            tr.os.pread = _fail
            tr.os.close = lambda fd: (closed.append(fd), real[1](fd))[1]
            check("a read error: nothing", tr.explain("Rejected", _T0, path) is None)
            check("a read error: the file is closed", len(closed) == 1)
            check("a directory is closed too",
                  tr.explain("Rejected", _T0, os.path.dirname(path)) is None and len(closed) == 2)
        finally:
            tr.os.pread, tr.os.close = real


if __name__ == "__main__":
    import _runner
    raise SystemExit(_runner.run(globals()))
