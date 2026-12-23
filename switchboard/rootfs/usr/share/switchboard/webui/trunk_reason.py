"""Why the outside line is not registered, from Asterisk's own log.

AMI cannot say. In Asterisk 20.11.1 (res_pjsip_outbound_registration.c) the
status "Rejected" stands for two states: the last attempt failed and another is
scheduled, or Asterisk has given up. It reads the same whether the provider
refused the registration or never answered it. NextReg does not help: Asterisk
registers with pjproject's automatic refresh off, and pjproject then reports 0
at all times. On 2026-12-20 a provider that did not answer for about three
minutes was published as "Rejected".

Asterisk does log a line at every failed attempt, with the response code if
there was one and the seconds to the next attempt if there is one. The newest
such line belongs to the state AMI reports as "Rejected", since each way into
that state logs one (all but a 494, which only a security-negotiation trunk
gets). A registration that succeeds logs nothing, so a line is no proof of the
state now: explain() reads the log only for a status of "Rejected", and a line
announcing a retry counts only until that retry should have been answered.

Shared by rtpmon, the web panel and the operator console. The line names the
SIP account and the provider's host: neither leaves this module, only the code,
the interval and the words below.
"""

from __future__ import annotations

import datetime
import os
import re
import time
from typing import NamedTuple

# The private log: rtpmon's endpoint reader opens the same file.
LOG_PATH = os.environ.get("SWITCHBOARD_ASTERISK_LOG", "/data/state/asterisk.log")
# A failing registration logs a line every one to five minutes; the busiest
# minutes of this log are far smaller than this.
TAIL_BYTES = 256 * 1024
# A retry that gets no answer is logged when the SIP transaction times out, 32 s
# after it is sent. A provider host with several addresses gets one such
# transaction each, with nothing logged in between: this allows for nine after a
# 60 s wait. Past it the cause reads as unknown.
RETRY_SLACK_S = 300
# The clock may step back a little between Asterisk's stamp and this read.
CLOCK_STEP_S = 5

NO_ANSWER = "no answer"
REFUSED = "refused"
PROVIDER_ERROR = "provider error"


class Reason(NamedTuple):
    what: str             # NO_ANSWER, REFUSED, PROVIDER_ERROR, or "" when not logged
    code: int | None      # the provider's SIP response code
    retry_s: int | None   # Asterisk's wait before the next attempt; None: it has stopped
    left_s: float | None = None   # what was left of that wait at the time of reading

    @property
    def retrying(self) -> bool:
        return self.retry_s is not None

    @property
    def detail(self) -> str:
        """The words for a sensor attribute, the panel and the console."""
        what = f"{self.what} ({self.code})" if self.code else self.what
        if self.retrying:
            return what
        return f"{what}, stopped trying" if what else "stopped trying"


# `[2026-12-20 16:08:06.528 -0700] WARNING[13223] res_pjsip_outbound_registration.c: ...`
# Anchored at the start of the line: the dialplan trace in the same file quotes
# text an outside caller chooses.
_LINE_RE = re.compile(
    r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)? ([+-]\d{4})\] "
    r"WARNING\[\d+\](?:\[C-[0-9a-f]+\])? res_pjsip_outbound_registration\.c: (.*)")

# Every message that ends an attempt in "Rejected", in the source's own words.
_FAILURES = tuple((re.compile(pattern), what) for pattern, what in (
    (r"No response received from '.*', retrying in '(?P<retry>\d+)'", NO_ANSWER),
    (r"Temporal response '(?P<code>\d+)' received from '.*', retrying in '(?P<retry>\d+)'", ""),
    (r"(?P<code>403) Forbidden fatal response received from '.*', "
     r"retrying in '(?P<retry>\d+)' seconds", ""),
    (r"'(?P<code>\d+)' fatal response received from '.*', "
     r"retrying in '(?P<retry>\d+)' seconds", ""),
    (r"Maximum retries reached when attempting outbound registration to '.*', "
     r"stopping registration attempt", ""),
    (r"Fatal response '(?P<code>\d+)' received from '.*', stopping outbound registration", ""),
    (r"Fatal registration attempt to '.*', stopping outbound registration", NO_ANSWER),
))


def _kind(code: int) -> str:
    """REFUSED for a 4xx or a 6xx, the provider's no; PROVIDER_ERROR for the
    rest (a 5xx, a redirect Asterisk does not follow, and 408, its time-out)."""
    return REFUSED if (400 <= code < 500 and code != 408) or code >= 600 else PROVIDER_ERROR


def _failure(message: str) -> Reason | None:
    """The failed attempt `message` reports, or None for any other message."""
    for pattern, what in _FAILURES:
        m = pattern.fullmatch(message)
        if m:
            groups = m.groupdict()
            code = int(groups["code"]) if groups.get("code") else None
            retry = int(groups["retry"]) if groups.get("retry") else None
            return Reason(_kind(code) if code is not None else what, code, retry)
    return None


def _tail(path: str) -> str:
    """The last TAIL_BYTES of the file at `path`, or "". Never through a link,
    and never blocking on a FIFO (pread() refuses one, and a directory): the
    log's directory is writable by the asterisk user and the readers run as root
    (see rtpmon's _open_no_follow)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        start = max(0, os.fstat(fd).st_size - TAIL_BYTES)
        return os.pread(fd, TAIL_BYTES, start).decode("utf-8", errors="replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def last_failure(now: float | None = None, path: str | None = None) -> Reason | None:
    """The newest failed attempt in the log, or None when there is none or its
    announced retry should have been answered by now."""
    now = time.time() if now is None else now
    # Split on the newline only: splitlines() also breaks at characters a
    # caller's name can hold, which would put its text at the start of a line.
    for line in reversed(_tail(path or LOG_PATH).split("\n")):
        m = _LINE_RE.fullmatch(line)
        reason = _failure(m.group(3)) if m else None
        if reason is None:
            continue
        if reason.retry_s is None:
            return reason
        try:
            at = datetime.datetime.strptime(f"{m.group(1)} {m.group(2)}",
                                            "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            return None
        if not -CLOCK_STEP_S <= now - at <= reason.retry_s + RETRY_SLACK_S:
            return None
        return reason._replace(left_s=reason.retry_s - max(0.0, now - at))
    return None


def explain(status: str | None, now: float | None = None,
            path: str | None = None) -> Reason | None:
    """Why a registration AMI reports as `status` is failing. None for any
    status but "Rejected", and when the log does not say."""
    if (status or "").strip().lower() != "rejected":
        return None
    return last_failure(now, path)
