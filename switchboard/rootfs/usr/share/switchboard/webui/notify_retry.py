"""Keep the Home Assistant notifications that Home Assistant did not accept, and
post them once it does.

WHY. The device-health poller (devhealth) and the link-health poller (rtpmon)
raise an alert ONCE, on a state change: the cordless goes critical, the phones
become unreachable, the outside line drops. `ha_client.notify()` returns False
when Home Assistant does not accept the notification, and both pollers ignored
it. A host reboot on 2026-11-07 showed the cost: Home Assistant Core was not
answering from 19:00 to 19:12 MST, the add-on was already up, and three alerts
(cordless critical, all phones dropped, cordless recovered) got a 502 and were
gone. The phones recovered inside the outage, so nothing was missed that time;
but a phone that went down during a reboot and STAYED down would never have
raised an alert at all, because its transition had already happened. The
wake-up scheduler hit the same gap after the 2026-10-04 power cut and keeps its
own retry for MISSED wake-ups (wakeup/scheduler.py, `_pending_missed`); its
undelivered-wake-up card, the pollers' alerts and anything later use this one.

HOW. `send()` posts at once and, if Home Assistant refuses, keeps the
notification keyed by its `notification_id`. `flush()`, called once a cycle,
posts what is kept, oldest first (the pollers call it first; the wake-up
scheduler after it has placed its calls).

- Keying by id copies Home Assistant's own rule that a notification REPLACES an
  earlier one with the same id, so a "recovered" sent while a "critical" is
  still undelivered replaces it and a stale "critical" can never land after its
  recovery. The replaced alert is not dropped silently: the message that
  replaces it names it, and when it was raised.
- An alert is dropped only when a retry OF THAT ALERT is refused and it is
  more than RETRY_FOR seconds past its OWN raise. Not the first refusal of its
  id: the newest alert for an id is the current state, and it must get its full
  window even if the id was refused an hour earlier. Not before its own retry:
  a poller that cycles once an hour must still get one, and an alert queued
  behind a refused one waits its turn rather than being swept out with it.
- A dropped alert still leaves a note for its id (for LOST_KEEP seconds), so the
  next alert for that id, typically the recovery, names it.
- When MAX_PENDING alerts are kept, a one-off ("episodic") alert such as the
  mass-drop card goes first, so a run of them cannot push out the current state
  of a device or line.
- Ages are measured on the monotonic clock, which an NTP step after boot does
  not move; the wall clock is used only for the "written at" time in the text.
- The queue lives in memory: an add-on restart starts it empty, as the
  scheduler's does.
- A card that closes an alert card which may be in the drawer is kept for a
  window of its own (`keep_for`, v0.130.7): retried each cycle for RETRY_FOR,
  then once every RETRY_FOR until its window ends, and dropped, unposted, at
  the first flush past it (it has had its retries; the window is a promise
  the pollers' docs make). Dropped after an hour, the alert card it closes
  stayed in the drawer for good; sent again by the poller each hour instead,
  each copy would list the one before it as a separate alert never
  delivered. Between its hourly retries it does not hold back the cards
  behind it.
- `at` (v0.130.7): when the event a card reports happened, if not when it
  was written. A later card for the id names a card it replaced, or one
  dropped, by that time: a close posted days after its alert cleared, named
  "alert cleared at" its write time, gave a false time for the clear.

- A post that was sent and got no answer (notify() returned None, v0.130.5)
  may have landed. It is kept and posted again like a refusal (the second post
  replaces the first, by id), but the log and the text say "not confirmed",
  never "not accepted" or "not delivered". Whether an alert may have been shown
  AT THE TIME depends on its FIRST post alone: a later refusal does not take
  down a card the first post created, so `unconfirmed` is set once, there.
  Whether a card for the id may be in the drawer NOW is another question:
  any post of it, or of an earlier alert of its id that it replaced, that got
  no answer may have put one there (`unanswered`, see unanswered()). The
  pollers save that with their alert latches, so a restart can close it.

The client is passed in rather than imported, so the module works with
anything that has `notify(message, title=, notification_id=) -> bool | None`.
"""
from __future__ import annotations

import os
import time


def _env_int(name: str, default: int) -> int:
    try:
        return max(60, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


# Same default window as the scheduler's missed-wake-up retry.
RETRY_FOR = _env_int("SWITCHBOARD_NOTIFY_RETRY_SECONDS", 3600)
# Bound on kept notifications. Most ids are fixed (one per device or line), but
# the mass-drop alert uses a fresh id per event, so a long outage could add one
# per cycle; the oldest is dropped first.
MAX_PENDING = 20
# ha_client.notify() cuts a message at 500 characters, and a note at the end
# would be the first thing lost, so the main text is shortened instead.
MESSAGE_LIMIT = 500
# Replaced alerts kept per id: the first (where the episode began) and the
# newest few, with a count of the ones between.
MISSED_KEEP = 4
# How long a dropped alert is remembered for the next alert of its id: an alert
# dropped longer ago than this before the next one is old news. (An episode can
# still span days while every gap is shorter, so a time from an earlier day
# carries its date; see _when.)
LOST_KEEP = 12 * 3600
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_pending: dict[str, dict] = {}
_lost: dict[str, dict] = {}


def _log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", flush=True)


def _clocks(now: float | None) -> tuple[float, float]:
    """(wall time for the text, monotonic time for ages). A test passes `now`
    and gets it for both."""
    if now is not None:
        return now, now
    return time.time(), time.monotonic()


def _hhmm(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def _short_title(title: str) -> str:
    t = (title or "").strip()
    return t[len("Switchboard: "):] if t.startswith("Switchboard: ") else t


def _when(ts: float, now: float | None) -> str:
    """'19:05', or '19:05 on Mon 14 Dec' for a time on an earlier (or later)
    calendar day than `now`, the time of the post: the first alert of an episode
    is kept for as long as the episode runs, and a bare '19:05' from yesterday
    reads as today. Names from fixed lists, so the locale cannot change them."""
    hhmm = _hhmm(ts)
    if now is None:
        return hhmm
    t, n = time.localtime(ts), time.localtime(now)
    if (t.tm_year, t.tm_yday) == (n.tm_year, n.tm_yday):
        return hhmm
    return f"{hhmm} on {_DAYS[t.tm_wday]} {t.tm_mday} {_MONTHS[t.tm_mon - 1]}"


def compose(item: dict, late: bool, now: float | None = None) -> str:
    """The text to post: the message itself, then a note saying it is late and
    naming any alert it replaced that was never delivered. `now` is the wall
    time of the post, against which a time from another day gets its date."""
    notes = []
    if late and item.get("unconfirmed"):
        # Every post so far went unanswered: the first may well have landed.
        notes.append(f"Posted again: written at {_when(item['raised'], now)}; Home "
                     "Assistant did not confirm the first post.")
    elif late:
        # "written at", not "raised at": the message may say "the phones are up
        # now", and that was true when it was written, not when it lands.
        notes.append(f"Sent late: written at {_when(item['raised'], now)}, while Home "
                     "Assistant was not accepting notifications.")
    # A missed entry is (title, ts) or, for an alert whose first post went
    # unanswered, (title, ts, True): that one may have been shown at the time.
    # The omitted entries are one run between missed[0] and the kept tail, of
    # either kind: each kind's count goes after missed[0] in the list that
    # holds it ("N more"), else at the front of its own list, where nothing
    # named comes before it, so it gives the span it fell in ("N between 19:00
    # and 19:10"). The cut only happens past MISSED_KEEP, so missed[1] exists.
    missed = item["missed"]
    unsure_omitted = item.get("omitted_unsure", 0)
    lost_omitted = item["omitted"] - unsure_omitted
    lost = [f"{_short_title(m[0])} at {_when(m[1], now)}" for m in missed if not m[2:]]
    unsure = [f"{_short_title(m[0])} at {_when(m[1], now)}" for m in missed if m[2:]]
    first_unsure = bool(missed and missed[0][2:])
    span = (f"between {_when(missed[0][1], now)} and {_when(missed[1][1], now)}"
            if len(missed) > 1 else "")
    for names, n, holds_first in ((lost, lost_omitted, not first_unsure),
                                  (unsure, unsure_omitted, first_unsure)):
        if n > 0 and holds_first:
            names.insert(1, f"{n} more")
        elif n > 0:
            names.insert(0, f"{n} {span}")
    if lost:
        notes.append(f"Not delivered at the time: {', '.join(lost)}.")
    if unsure:
        notes.append(f"Not confirmed at the time: {', '.join(unsure)}.")
    text = str(item["message"])
    if not notes:
        return text[:MESSAGE_LIMIT]
    tail = "\n\n" + " ".join(notes)
    room = MESSAGE_LIMIT - len(tail)
    if len(text) > room:
        text = text[:max(0, room - 1)].rstrip() + "…"
    return (text + tail)[:MESSAGE_LIMIT]


def _remember_lost(key: str, item: dict, mono: float) -> None:
    """Keep what a dropped alert would have told, for the next alert of its id."""
    if not item["nid"]:
        return
    if len(_lost) >= MAX_PENDING and key not in _lost:
        del _lost[min(_lost, key=lambda k: _lost[k]["until"])]
    _lost[key] = {"title": item["title"], "raised": item["raised"],
                  **({"at": item["at"]} if "at" in item else {}), "missed": item["missed"],
                  "omitted": item["omitted"], "omitted_unsure": item.get("omitted_unsure", 0),
                  "unconfirmed": item.get("unconfirmed", False),
                  "unanswered": item.get("unanswered", False),
                  "until": mono + LOST_KEEP}


def _take_prior(key: str, mono: float):
    """(prior, unanswered): the earlier undelivered alert for this id, still
    kept or recently dropped (None for neither), and whether it, or one
    dropped longer ago than LOST_KEEP, had a post go unanswered. LOST_KEEP
    bounds how long a note names a dropped alert, not whether its card may
    still be in the drawer: nothing accepted has been posted under the id
    since, or the drop would have been taken then."""
    prior = _pending.pop(key, None)
    lost = _lost.pop(key, None)
    if prior is None and lost is not None and lost["until"] >= mono:
        prior = lost
    unanswered = bool((prior or lost or {}).get("unanswered"))
    return prior, unanswered


def _post(ha, item: dict, late: bool, wall: float | None = None) -> bool | None:
    """True: accepted. None: sent and not answered (it may have landed).
    False: refused, not sent, or the client raised."""
    try:
        result = ha.notify(compose(item, late, wall), title=item["title"],
                           notification_id=item["nid"])
    except Exception:  # noqa: BLE001 — a client error is a refusal, never a crash
        return False
    return None if result is None else bool(result)


def send(ha, message: str, title: str = "Switchboard", notification_id: str = "",
         *, tag: str = "notify", now: float | None = None,
         episodic: bool = False, keep_for: float = 0,
         at: float | None = None) -> bool | None:
    """Post a notification now; keep it for `flush()` if Home Assistant refuses.

    `episodic`: a one-off report under a fresh id each time (the mass-drop
    card), evicted first when the queue is full. `keep_for`: seconds after
    now to keep it, in place of RETRY_FOR (see the module doc); past RETRY_FOR
    it is retried once every RETRY_FOR. `at`: the wall time of the event the
    card reports, by which a later card names it (see the module doc).
    Returns True only if Home
    Assistant accepted it on this call; None when the post was sent and not
    answered, so the card may exist (falsy, and kept as for a refusal: a caller
    that saves whether an alert was shown records it as unconfirmed, v0.130.6);
    False otherwise."""
    wall, mono = _clocks(now)
    key = notification_id or f"(no id) {title} {wall}"
    prior, prior_unanswered = _take_prior(key, mono)
    missed, omitted, omitted_unsure = [], 0, 0
    if prior is not None:
        when = prior.get("at", prior["raised"])
        entry = ((prior["title"], when, True) if prior.get("unconfirmed")
                 else (prior["title"], when))
        missed = prior["missed"] + [entry]
        omitted = prior["omitted"]
        omitted_unsure = prior.get("omitted_unsure", 0)
        if len(missed) > MISSED_KEEP:
            cut = missed[1:len(missed) - (MISSED_KEEP - 1)]
            omitted += len(cut)
            omitted_unsure += sum(1 for m in cut if m[2:])
            missed = missed[:1] + missed[-(MISSED_KEEP - 1):]
    item = {"nid": notification_id, "message": message, "title": title,
            "raised": wall, "age_from": mono, "missed": missed, "omitted": omitted,
            "omitted_unsure": omitted_unsure, "episodic": episodic}
    if keep_for > 0:
        item["window"] = float(keep_for)
    if at is not None:
        item["at"] = float(at)
    result = _post(ha, item, late=False, wall=wall)
    if result:
        return True
    item["unconfirmed"] = result is None        # the first post decides; see the module doc
    item["unanswered"] = result is None or prior_unanswered
    item["last"] = "confirmed" if result is None else "accepted"
    if len(_pending) >= MAX_PENDING:
        pool = [k for k in _pending if _pending[k]["episodic"]] or list(_pending)
        oldest = min(pool, key=lambda k: _pending[k]["age_from"])
        kind = "unconfirmed" if _pending[oldest].get("unconfirmed") else "undelivered"
        _log(tag, f"notification queue full; dropping the oldest {kind} "
                  f"'{_pending[oldest]['title']}'")
        _remember_lost(oldest, _pending[oldest], mono)
        del _pending[oldest]
    _pending[key] = item
    window = item.get("window")
    # A window shorter than the hour may end before the next cycle: "at each
    # cycle before" stays true when no cycle falls in it.
    if window is None:
        cadence, until = "each cycle", f" until {RETRY_FOR // 60} min after it was raised"
    elif window <= RETRY_FOR:
        cadence, until = f"at each cycle before {_when(wall + window, wall)}", ""
    else:
        cadence, until = "each cycle", (f" for {RETRY_FOR // 60} min after it was raised, "
                                        f"then every {RETRY_FOR // 60} min until "
                                        f"{_when(wall + window, wall)}")
    if item["unconfirmed"]:
        _log(tag, f"Home Assistant did not confirm '{title}'; kept and posted again "
                  f"{cadence} (a second post replaces the first){until}")
    else:
        _log(tag, f"Home Assistant did not accept '{title}'; kept and retried {cadence}{until}")
    return None if item["unconfirmed"] else False


def flush(ha, *, tag: str = "notify", now: float | None = None) -> int:
    """Post the kept notifications, oldest first, and return how many landed.

    Stops at the first refusal: if Home Assistant is still not accepting, every
    other attempt would fail the same way. Only the alert whose retry was just
    refused can be dropped there (if it is past its window), so nothing is
    dropped in a cycle where Home Assistant answers, and nothing is dropped
    before a retry of its own; the alerts behind it wait for later cycles. A
    card kept for a window of its own (`keep_for` in send) is skipped between
    its hourly retries, so it holds nothing back then, and is dropped,
    unposted, once its window has ended."""
    wall, mono = _clocks(now)
    posted = 0
    for key in sorted(_pending, key=lambda k: _pending[k]["age_from"]):
        item = _pending[key]
        if "window" in item and mono - item["age_from"] > item["window"]:
            _log(tag, f"'{item['title']}' still not {item.get('last', 'accepted')} by "
                      f"{_when(item['raised'] + item['window'], wall)}; giving up")
            _remember_lost(key, item, mono)
            del _pending[key]
            continue
        if mono < item.get("next_try", mono):
            continue
        result = _post(ha, item, late=True, wall=wall)
        if result is None:
            item["unanswered"] = True
        if result:
            del _pending[key]
            posted += 1
            _log(tag, f"posted '{item['title']}' {int(mono - item['age_from'])} s late")
            continue
        word = "confirmed" if result is None else "accepted"     # this retry's own outcome
        item["last"] = word
        age, window = mono - item["age_from"], item.get("window", RETRY_FOR)
        if age > window:        # no window of its own: one past it went above
            _log(tag, f"'{item['title']}' still not {word} {RETRY_FOR // 60} min after it "
                      "was raised; giving up")
            _remember_lost(key, item, mono)
            del _pending[key]
        elif age > RETRY_FOR:
            if "next_try" not in item:
                _log(tag, f"'{item['title']}' still not {word} {RETRY_FOR // 60} min after "
                          f"it was raised; retried every {RETRY_FOR // 60} min until "
                          f"{_when(item['raised'] + window, wall)}")
            item["next_try"] = mono + RETRY_FOR
        break
    return posted


def pending() -> list[dict]:
    """A copy of what is kept, for tests and diagnostics."""
    return [dict(v) for v in _pending.values()]


def status(notification_id: str) -> str:
    """What is kept for an id: "pending" while it waits for a retry, "dropped"
    once a retry past its window gave up on it, or "" for neither. For an alert
    the caller knows was kept, "" means a retry posted it (or a newer alert for
    the id replaced it). rtpmon asks this after each flush, so its outage latch
    can record a refused 'down' card as shown once it is posted."""
    if notification_id in _pending:
        return "pending"
    if notification_id in _lost:
        return "dropped"
    return ""


def unanswered(notification_id: str) -> bool:
    """Whether the alert kept or dropped for an id has had a post sent and not
    answered: its card, or an earlier one of its id that it replaced, may be
    in the drawer. False for an id with nothing kept or dropped. A poller asks
    this while its alert card is kept, so its latch can say the card may have
    been shown though no post of it was accepted (v0.130.6)."""
    rec = _pending.get(notification_id) or _lost.get(notification_id)
    return bool(rec and rec.get("unanswered"))


def clear() -> None:
    _pending.clear()
    _lost.clear()
