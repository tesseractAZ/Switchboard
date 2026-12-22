"""A Home Assistant request that was sent and not answered in time (v0.130.5).

    python3 -m pytest switchboard/tests/test_ha_no_reply.py

The 04:00 wake-up scene on 2026-12-15 ran (every light came on within 5.7 s),
and the log said "scene ... NOT fired ... could not be reached": the 5 s limit
counted a slow answer as an unreachable Home Assistant. These tests pin:
  * a service call waits SERVICE_TIMEOUT, a read TIMEOUT;
  * a request that was sent and not answered reads (None, NO_REPLY), is logged
    as such, and is never sent on to the second Supervisor address;
  * one that was never sent still moves on to the next address;
  * the broker passes the outcome through and counts it as `noreply`;
  * call_service() and set_light() return None for it, and the callers say so.
Real sockets with short limits, so urllib's own exceptions are what is tested.
"""
import json
import os
import re
import struct
import socket
import sys
import threading
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import _tempdirs

ADDON = Path(__file__).resolve().parents[1]
WEBUI = ADDON / "rootfs" / "usr" / "share" / "switchboard" / "webui"
sys.path.insert(0, str(WEBUI))
if "ha_client" not in sys.modules:
    sys.modules["ha_client"] = SourceFileLoader("ha_client", str(WEBUI / "ha_client.py")).load_module()
broker = SourceFileLoader("ha_broker_noreply", str(WEBUI / "ha_broker.py")).load_module()
hc = broker.ha_client


def check(name: str, cond: bool) -> None:
    assert cond, name


def _read_request(conn) -> None:
    """Read one whole request: http.client sends the headers and the body in two
    send() calls, and a server that misbehaves after reading only the headers
    makes the client's body send fail, which is a request that never fully left
    (URLError, moved on to the next address). Seen under load on 'reset'."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    m = re.search(rb"(?i)\r\ncontent-length:\s*(\d+)", head)
    need = int(m.group(1)) if m else 0
    while len(body) < need:
        chunk = conn.recv(65536)
        if not chunk:
            return
        body += chunk


class _Server:
    """A TCP server on 127.0.0.1 that counts requests and answers each one as
    `mode` says: 'silent' (never), 'close' (hangs up after reading), 'ok' (200),
    'garbled' (a status line that is not HTTP), 'short' (a 200 whose body stops
    short) or 'reset' (a TCP reset after reading)."""

    def __init__(self, mode: str):
        self.mode, self.hits = mode, 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            _read_request(conn)
            self.hits += 1
            if self.mode == "ok":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")
            elif self.mode == "garbled":
                conn.sendall(b"NOT HTTP AT ALL\r\n\r\n")
            elif self.mode == "short":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\nConnection: close\r\n\r\n[]")
            elif self.mode == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            elif self.mode == "silent":
                time.sleep(1.0)
            conn.close()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}/api"


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Patch:
    """Two candidate addresses, short limits, captured log lines; all restored."""

    def __init__(self, bases, log_no_reply=True):
        self.bases, self.log_no_reply, self.lines = bases, log_no_reply, []

    def __enter__(self):
        self.saved = (hc._candidates, hc._log, hc.TIMEOUT, hc.SERVICE_TIMEOUT,
                      hc.LOG_NO_REPLY, hc._cached, hc._dead_until)
        hc._candidates = lambda: iter([(b, "t") for b in self.bases])
        hc._log = self.lines.append
        hc.TIMEOUT, hc.SERVICE_TIMEOUT = 0.2, 0.3
        hc.LOG_NO_REPLY = self.log_no_reply
        hc._cached, hc._dead_until = None, 0.0
        return self

    def __exit__(self, *exc):
        (hc._candidates, hc._log, hc.TIMEOUT, hc.SERVICE_TIMEOUT,
         hc.LOG_NO_REPLY, hc._cached, hc._dead_until) = self.saved


def test_a_service_call_waits_longer_than_a_read() -> None:
    for domain in ("scene", "light", "media_player", "tts", "climate"):
        check(f"{domain}: service limit", hc.timeout_for("POST", f"/services/{domain}/x") == hc.SERVICE_TIMEOUT)
    check("converse: service limit, query ignored",
          hc.timeout_for("POST", "/services/conversation/process?return_response=true") == hc.SERVICE_TIMEOUT)
    # ★ The wake-up scheduler posts its cards between one pass of ringing due
    # wake-ups and the next: a card or a push waits on no device, and keeps the
    # short limit.
    check("persistent notification: read limit",
          hc.timeout_for("POST", "/services/persistent_notification/create") == hc.TIMEOUT)
    check("push: read limit", hc.timeout_for("POST", "/services/notify/mobile_app_x") == hc.TIMEOUT)
    check("a bare /services/scene: read limit", hc.timeout_for("POST", "/services/scene") == hc.TIMEOUT)
    check("set_state: read limit", hc.timeout_for("POST", "/states/sensor.x") == hc.TIMEOUT)
    check("template: read limit", hc.timeout_for("POST", "/template") == hc.TIMEOUT)
    check("GET of a services path: read limit", hc.timeout_for("GET", "/services") == hc.TIMEOUT)
    check("the defaults", (hc.TIMEOUT, hc.SERVICE_TIMEOUT) == (5.0, 15.0)
          or "HA_TIMEOUT" in os.environ or "HA_SERVICE_TIMEOUT" in os.environ)


def test_a_request_with_no_answer_is_no_reply_and_is_never_sent_again() -> None:
    """★ The second address is the same Home Assistant: a scene that was sent
    and is still running must not be sent there too."""
    first, second = _Server("silent"), _Server("ok")
    with _Patch([first.base, second.base]) as p:
        t0 = time.monotonic()
        status, text = hc._request("POST", "/services/scene/turn_on", {"entity_id": "scene.x"})
        took = time.monotonic() - t0
        check("no answer: (None, NO_REPLY)", status is None and text is hc.NO_REPLY)
        check("no answer: sent once, never to the second address", first.hits == 1 and second.hits == 0)
        check("no answer: waited the service limit, not the read one", 0.28 <= took < 0.9)
        check("no answer: the address that took it is kept", hc._cached == (first.base, "t"))
        check("no answer: no back-off, Home Assistant is there", hc._dead_until == 0.0)
        check("no answer: one line, saying it may have been carried out",
              p.lines == ["Home Assistant did not answer POST /services/scene/turn_on within 0.3 s;"
                          " it may still have carried it out"])


def test_a_hang_up_with_no_answer_is_no_reply_too() -> None:
    """A connection that closes with no answer is no reply too, and the line
    gives how long it took rather than a wait that did not happen."""
    first, second = _Server("close"), _Server("ok")
    with _Patch([first.base, second.base]) as p:
        status, text = hc._request("POST", "/services/scene/turn_on", {"entity_id": "scene.x"})
        check("hang-up: (None, NO_REPLY)", status is None and text is hc.NO_REPLY)
        check("hang-up: not sent again", second.hits == 0)
        check("hang-up: the line says the connection ended, not 'within'",
              len(p.lines) == 1 and "within" not in p.lines[0]
              and p.lines[0].startswith("Home Assistant did not answer POST /services/scene/turn_on: "
                                        "the connection ended after 0.")
              and p.lines[0].endswith(" s; it may still have carried it out"))


def test_every_kind_of_hang_up_is_no_reply_and_logs_the_time_it_took() -> None:
    """urllib raises a different class for each way an answer can fail to come
    after sending: RemoteDisconnected (both a ConnectionError and an
    HTTPException), BadStatusLine and IncompleteRead (HTTPException only), and
    ConnectionResetError (ConnectionError only). Each one is no reply, is never
    sent to the second address, and logs how long it took, not the limit."""
    for mode in ("close", "garbled", "short", "reset"):
        first, second = _Server(mode), _Server("ok")
        with _Patch([first.base, second.base]) as p:
            status, text = hc._request("POST", "/services/scene/turn_on", {"entity_id": "scene.x"})
            check(f"{mode}: (None, NO_REPLY), got {status!r}", status is None and text is hc.NO_REPLY)
            check(f"{mode}: sent once, never to the second address",
                  first.hits == 1 and second.hits == 0)
            m = re.search(r": the connection ended after ([0-9.]+) s;", p.lines[0] if p.lines else "")
            check(f"{mode}: one 'ended' line ({p.lines})", len(p.lines) == 1 and m is not None)
            check(f"{mode}: the time it took, well under the 0.3 s limit ({m.group(1)} s)",
                  float(m.group(1)) < 0.2)


def test_a_request_never_sent_moves_on_to_the_next_address() -> None:
    second = _Server("ok")
    with _Patch([f"http://127.0.0.1:{_closed_port()}/api", second.base]) as p:
        check("refused, then answered: the answer",
              hc._request("POST", "/services/light/turn_on", {"entity_id": "light.a"}) == (200, "[]"))
        check("refused: the second address was asked once", second.hits == 1)
        check("refused: no no-reply line", not [m for m in p.lines if "did not answer" in m])
    with _Patch([f"http://127.0.0.1:{_closed_port()}/api"]):
        check("nothing reachable: (None, None), as before", hc._request("GET", "/") == (None, None))
        check("nothing reachable: backs off", hc._dead_until > 0)


def test_the_log_line_leaves_out_the_query_and_can_be_silenced() -> None:
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        hc._request("GET", "/calendars/calendar.x?start=2026-12-15T00:00&end=2026-12-16T00:00")
        check("query left out", p.lines and "?" not in p.lines[0] and "/calendars/calendar.x " in p.lines[0])
    srv = _Server("silent")
    with _Patch([srv.base], log_no_reply=False) as p:
        status, text = hc._request("GET", "/")
        check("silenced (the broker): still NO_REPLY, no line", text is hc.NO_REPLY and p.lines == [])


def test_call_service_and_set_light_return_none_for_no_reply() -> None:
    saved, logs = (hc._request, hc._log), []
    hc._log = logs.append
    try:
        for reply, want in (((200, "[]"), True), ((None, hc.NO_REPLY), None),
                            ((None, None), False), ((500, "boom"), False)):
            hc._request = lambda m, p, b=None, r=reply: r
            check(f"call_service {reply!r}", hc.call_service("scene", "turn_on", {"entity_id": "scene.x"}) is want)
            check(f"set_light {reply!r}", hc.set_light("light.a", True) is want)
        logs.clear()
        hc._request = lambda m, p, b=None: (None, hc.NO_REPLY)
        hc.call_service("scene", "turn_on", {"entity_id": "scene.x"})
        check("no reply: call_service writes no 'rejected' line", not [m for m in logs if "rejected" in m])
        check("NO_REPLY is falsy, so a bool() caller reads not done", not hc.NO_REPLY)
    finally:
        hc._request, hc._log = saved


def test_the_broker_passes_no_reply_through_and_counts_it() -> None:
    broker.TRAFFIC.summary()
    reply = broker.handle_line(json.dumps({"method": "POST", "path": "/services/scene/turn_on",
                                           "body": {"entity_id": "scene.wakeup"}}).encode(),
                               forward=lambda m, p, b: (None, hc.NO_REPLY))
    check("broker: the no-reply reply", reply == {"status": None, "text": "", "no_reply": True})
    broker.handle_line(json.dumps({"method": "GET", "path": "/states/sensor.x"}).encode(),
                       forward=lambda m, p, b: (None, None))
    broker.handle_line(json.dumps({"method": "GET", "path": "/states/sensor.y"}).encode(),
                       forward=lambda m, p, b: (None, hc.NO_REPLY))
    line = broker.TRAFFIC.summary()
    check("broker: counted as noreply, apart from unreachable",
          "scene.turn_on noreply=1" in line and "state noreply=1 unreachable=1" in line)
    check("broker: does not log a line per forward", broker.ha_client.LOG_NO_REPLY is False)


def _unix_server(tmp: Path, reply, delay: float = 0.0):
    """A stand-in broker socket: reads one line, then after `delay` sends `reply` (or nothing)."""
    path = str(tmp / "b.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        conn.recv(65536)
        if reply is not None:
            time.sleep(delay)
            conn.sendall(json.dumps(reply).encode() + b"\n")
            conn.close()
        else:
            time.sleep(5)
    threading.Thread(target=run, daemon=True).start()
    return path


def _through_broker(path, call):
    saved = (hc.BROKER_SOCKET, hc._candidates, hc._log, hc.SERVICE_TIMEOUT, hc.LOG_NO_REPLY,
             hc._cached, hc._dead_until)
    lines = []
    hc.BROKER_SOCKET, hc._candidates = path, lambda: iter([(hc._BROKER, "")])
    hc._log, hc.SERVICE_TIMEOUT, hc.LOG_NO_REPLY = lines.append, 0.05, True
    hc._cached, hc._dead_until = None, 0.0
    try:
        return call(), lines
    finally:
        (hc.BROKER_SOCKET, hc._candidates, hc._log, hc.SERVICE_TIMEOUT, hc.LOG_NO_REPLY,
         hc._cached, hc._dead_until) = saved


def test_a_process_without_the_token_hears_no_reply_from_the_broker() -> None:
    """The broker's forward timed out (its reply comes after the limit)."""
    tmp = Path(_tempdirs.socket_dir("sbnr-"))
    path = _unix_server(tmp, {"status": None, "text": "", "no_reply": True}, delay=0.08)
    result, lines = _through_broker(path, lambda: hc.call_service("scene", "turn_on", {"entity_id": "scene.x"}))
    check("through the broker: call_service is None", result is None)
    check("through the broker: the line says so, not 'unreachable'",
          lines == ["Home Assistant did not answer POST /services/scene/turn_on within 0.05 s"
                    " (through the broker); it may still have carried it out"])


def test_a_broker_forward_that_ended_early_says_so() -> None:
    """The broker's connection to Home Assistant closed with no answer, well
    before the limit: the line gives the time, not the limit."""
    tmp = Path(_tempdirs.socket_dir("sbnr-"))
    path = _unix_server(tmp, {"status": None, "text": "", "no_reply": True})
    result, lines = _through_broker(path, lambda: hc.call_service("scene", "turn_on", {"entity_id": "scene.x"}))
    check("ended early: call_service is None", result is None)
    check("ended early: the connection ended, through the broker",
          len(lines) == 1 and "within" not in lines[0]
          and ": the connection ended after 0.0 s (through the broker); it may still have carried it out" in lines[0])


def test_a_broker_that_does_not_answer_in_time_is_no_reply() -> None:
    """The broker took the request; it may have forwarded it. Waits 2 x limit + 3 s."""
    tmp = Path(_tempdirs.socket_dir("sbnr-"))
    path = _unix_server(tmp, None)
    t0 = time.monotonic()
    result, lines = _through_broker(path, lambda: hc._request("POST", "/services/scene/turn_on", {}))
    check("silent broker: (None, NO_REPLY)", result == (None, hc.NO_REPLY) and result[1] is hc.NO_REPLY)
    check("silent broker: waited 2 x 0.05 + 3 s", 3.0 <= time.monotonic() - t0 < 4.5)
    check("silent broker: the line names the broker",
          lines and lines[0].startswith("Home Assistant did not answer POST /services/scene/turn_on within 3.1 s from the broker"))


def test_converse_hands_no_reply_through_and_logs_once() -> None:
    saved, logs = (hc._request, hc._log), []
    hc._log = logs.append
    try:
        hc._request = lambda m, p, b=None: (None, hc.NO_REPLY)
        speech, kind = hc.converse("turn on the porch light")
        check("converse no reply: (None, NO_REPLY)", speech is None and kind is hc.NO_REPLY)
        check("converse no reply: no 'converse failed' line", not [m for m in logs if "converse failed" in m])
        hc._request = lambda m, p, b=None: (None, None)
        check("converse unreachable: (None, None), as before", hc.converse("x") == (None, None))
    finally:
        hc._request, hc._log = saved


def test_a_read_with_no_answer_backs_off_like_an_unreachable_one() -> None:
    """★ A read that gets no answer means Home Assistant itself is not
    answering. A phone feature makes several reads (the status menu's power
    report makes four): the first waits, the rest return at once, as when
    nothing could be reached. Only a device action keeps the address (review
    of v0.130.5: four reads were four waits)."""
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        t0 = time.monotonic()
        first = hc._request("GET", "/states/sensor.grid")
        second = hc._request("GET", "/states/sensor.battery")
        took = time.monotonic() - t0
        check("read, no answer: NO_REPLY", first[0] is None and first[1] is hc.NO_REPLY)
        check("read, no answer: the next read is not sent", second == (None, None) and srv.hits == 1)
        check("read, no answer: one wait in all", took < 0.45)
        check("read, no answer: backs off", hc._dead_until > time.time())
        check("read, no answer: no address cached", hc._cached is None)
        check("read, no answer: the line does not say it may have been carried out",
              p.lines == ["Home Assistant did not answer GET /states/sensor.grid within 0.2 s"])
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        hc._request("POST", "/states/sensor.x", {"state": "1"})
        check("pushed state, no answer: may have been carried out, and backs off",
              p.lines[0].endswith("; it may still have carried it out") and hc._dead_until > time.time())


def test_notify_and_push_with_no_answer_log_one_line_and_hide_the_target() -> None:
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        check("notify, no answer: None (sent; it may have landed)", hc.notify("m", notification_id="x") is None)
        check("notify, no answer: no 'failed' line after the no-answer one",
              len(p.lines) == 1 and "failed" not in p.lines[0]
              and "/services/persistent_notification/create within 0.2 s;" in p.lines[0])
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        check("push, no answer: None (sent; it may have reached the phone)",
              hc.push("m", target="notify.mobile_app_pixel") is None)
        check("push, no answer: one line, and it does not name the phone",
              len(p.lines) == 1 and "mobile_app" not in p.lines[0] and "/services/notify/… within" in p.lines[0])
    srv = _Server("silent")
    with _Patch([srv.base]) as p:
        check("set_state, no answer: None (sent; it may have landed)", hc.set_state("sensor.x", 1) is None)
        check("set_state, no answer: one line", len(p.lines) == 1 and "failed" not in p.lines[0])


def _counting_broker(tmp: Path, reply):
    """A stand-in broker socket answering every connection with `reply`; returns (path, hits)."""
    path, hits = str(tmp / "c.sock"), []
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(8)

    def run():
        while True:
            conn, _ = srv.accept()
            hits.append(conn.recv(65536))
            conn.sendall(json.dumps(reply).encode() + b"\n")
            conn.close()
    threading.Thread(target=run, daemon=True).start()
    return path, hits


def test_through_the_broker_four_unanswered_reads_are_one_forward() -> None:
    """The status menu's power report: four get_state() reads from a phone
    process with no token, Home Assistant not answering. One goes out."""
    tmp = Path(_tempdirs.socket_dir("sbnr-"))
    path, hits = _counting_broker(tmp, {"status": None, "text": "", "no_reply": True})
    results, lines = _through_broker(path, lambda: [hc.get_state(f"sensor.s{i}") for i in range(4)])
    check("four reads, no answer: one forward", len(hits) == 1)
    check("four reads, no answer: each is no data", all(r is None for r in results))
    check("four reads, no answer: one line", len(lines) == 1 and "(through the broker)" in lines[0])
    path, hits = _counting_broker(Path(_tempdirs.socket_dir("sbnr-")), {"status": None, "text": "", "no_reply": True})
    _, lines = _through_broker(path, lambda: [hc.call_service("scene", "turn_on", {"entity_id": "scene.x"}),
                                              hc.get_state("sensor.s")])
    check("a slow scene keeps the broker for the next request", len(hits) == 2)
