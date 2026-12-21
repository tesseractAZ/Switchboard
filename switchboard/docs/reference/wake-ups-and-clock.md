# Wake-up calls & the talking clock

## Wake-up calls — dial `32`

Dial the code (or say "wake me up" to the operator) and, after the beep, say a
time — "seven thirty", "quarter past six", "six a.m.", "nineteen thirty", "noon".
The spoken-time parser is intentionally forgiving; the flow sets the parsed time
and reads it back before it hangs up. If it is wrong, dial the code again: it
reads out the time that is set and asks for a new one or "cancel". Say
"cancel" (or "clear", "never mind") to remove a pending wake-up.

**"Tomorrow"** (v0.130.3). A time that has already passed today is set for
tomorrow, and every read-back now says so: "6:00 a.m. tomorrow". Through v0.130.2
the read-back named the time alone, so a time spoken a minute behind the clock
became a wake-up nearly a day away without a word.

**Said twice, or corrected in the same breath** (v0.130.2). A time said twice
("six thirty, six thirty a.m.") is that time; through v0.130.1 it set 6:36. After
"no", "sorry", "wait", "I mean", "actually", "make it" or "make that", the time
that follows counts: "seven thirty, no, six thirty a.m." is 6:30.

The call asks again, and sets nothing, when a reply does not settle on one time:

- two different times, each said in full: "six thirty a.m., seven thirty a.m.",
  or "change it from six to seven";
- a correction that could be the minutes ("six fifteen, no, thirty") or that says
  anything besides a time ("six thirty, wait, one thing");
- "not" before the time that is meant ("not six thirty, seven"), or with both
  halves of the day ("six a.m., not p.m."). After it, "not" is no trouble: "seven
  thirty, not six thirty" is 7:30.

A bare hour after a time is still read as its minutes ("six thirty, seven a.m." is
6:37): a spoken 6:37 can be transcribed that way.

**"Cancel" on a phone line.** Telephone audio loses most of an "s", and the
recogniser fills the gap with a word it knows: "cancel" has come back as
"Campbell", "Campful", "Pencil" and "Okay, I'm full". So when a wake-up is set,
a reply shaped like "cancel" cancels it as the word does. It must be the whole
reply, at most two words besides fillers such as "okay" or "please". With no
wake-up set, the same reply counts as not understood.
A spoken time is always read as a time first. Two kinds of reply are not
read as a time at all: a zero with no other number after it ("oh", "oh, oh,
oh"), which used to be midnight, and a length of time ("ten more minutes",
"one second"), which used to be that hour. A "don't", "not", "keep" or "leave"
anywhere in a reply cancels nothing, and a recording in which nothing rose
above the silence threshold is not sent to the recogniser. When a wake-up was
set and nothing was understood, the call ends by reading out the time it is
still set for.

- **One wake-up per room.** Setting a new one replaces the old.
- At the set time the room rings for `wakeup_ring_seconds` (default 60). Once
  answered, the call fires the wake-up scene (if one is set), speaks a greeting
  and the time, then the weather and calendar extras, then repeats the greeting
  and time.
- If the room is busy or offline through a **10-minute grace window**, the wake-up
  is dropped and surfaced as a Home Assistant persistent notification.
- **Every set and cancel is recorded**, in
  `/share/switchboard/delivery-outcomes.jsonl`, with where it was made: `phone`
  (dialled on the room's own phone, or asked of the voice operator from it), `web`
  (the dashboard) or `console` (the operator console). A set carries the time it
  will ring; a cancel says whether there was anything to remove. Until 2026-09-14
  a wake-up's record began at its first ring, so nothing could say who had set it.

**If nobody answers** (v0.70.0, corrected in v0.78.0). Ringing a phone is not
the same as waking somebody, and until v0.70.0 the system could not tell the
difference: an originate reports "queued" the moment the PBX accepts it, so a
wake-up that rang out and one that woke you were recorded identically.

v0.70.0 had the delivery leg record that it was answered, and joined on that.
That turned out to be the wrong fact. The record was written the instant the
handset was picked up, before a word had played — so a wake-up that was answered
in **silence** counted as delivered. It happened: on 2026-09-02 at 06:15:21 a
handset answered and the far end dropped a second later, before the greeting,
with zero audio packets transmitted. Somebody reached for a ringing phone at six
in the morning, heard nothing, and every ledger read healthy.

The delivery leg records a `spoken` milestone written immediately **after the
greeting has played** — Asterisk abandons the script the moment the channel
drops, so reaching that point proves audio reached a live line. Since v0.97.0
the hangup handler also records `audio-delivered` when it measures at least a
second of audio actually transmitted at or after the greeting. Both are read and
either is enough: `spoken` cannot be written by a sleeper who is woken **by** the
greeting and hangs up during it, because the line that writes it never runs, and
that was a real source of six-in-the-morning false alarms. The scheduler joins on
those two, not on the pickup:

1. The phone rings for `wakeup_ring_seconds` (default 60).
2. `wakeup_retry_seconds` after the ring started (default 90), if the greeting
   has not been delivered (nobody answered, or it was picked up in silence), the
   scheduler re-checks the room and — if the handset is registered
   and idle — **rings it a second time**. The second attempt gets the same check
   the first one does, because an origination reports "queued" the moment
   Asterisk accepts it and says nothing about whether a channel was ever
   created. If the handset is not there, the re-ring is **skipped** and recorded
   as `re-ring-skipped` with the state that caused it.
3. If the wake-up still has not been delivered, it is recorded `undelivered` and
   pushed to `wakeup_push_target` (default `mobile_app_iphone`) as a **critical**
   alert, so it sounds through Do Not Disturb. The alert says only what is known
   — picked up but silent, rung twice, or rung once with the second attempt
   skipped — rather than asserting a second ring it cannot confirm.

**Every way an attempted wake-up can fail now raises that alert** (v0.100.0). There are four, and
until then only the last one did; the other three wrote a line to the ledger and
stopped, which is not what wakes anyone at six in the morning:

| what happened | recorded | the alert says |
| --- | --- | --- |
| Asterisk refused to place the call | `originate-refused` | the phone never rang |
| the handset was gone, so no second ring | `re-ring-skipped` | the second attempt was not made, and why |
| the second ring was attempted and failed | `re-ring-failed` | whether it was refused or unreachable |
| rang twice, or was picked up in silence | `no-answer` / `answered-silent` | which of the two |

A network blip while placing the call is deliberately **not** one of these: it is
recorded `originate-error`, the wake-up stays due, and the next tick tries again.
Treating an unreachable PBX as a failed alarm would cry wolf and then ring the
phone anyway.

A wake-up that is never placed within its 10-minute grace window falls outside
this table. The room may read busy, offline or unknown on every pass
(`deferred`; an Asterisk that cannot be reached at all is recorded this way, with
`device_state: unknown`), or the originate itself may raise on every pass
(`originate-error`). Either way, the
wake-up is dropped as missed with a Home Assistant persistent notification (see
above), not the critical push. Since 0.108.2 its ledger history closes with a
`missed` row (`reason: grace-expired`) after the last `deferred` or
`originate-error` row, and the notification is retried on every scheduler pass
until Home Assistant accepts it, for up to an hour. When several are waiting, a
pass stops at the first one Home Assistant does not accept, and the next pass
starts with the one after it (0.130.8).

**Rings go before notifications** (v0.130.8). On each pass the scheduler places
every call that is due, second rings included, and only then posts to Home
Assistant: the undelivered-wake-up alerts, the missed-wake-up notifications and
the cards it kept from earlier passes. Through v0.130.7 most of those went out
first. A Home Assistant that takes a request and does not answer can hold each
one for 5 seconds, so a due wake-up rang up to 5 seconds late for each post ahead
of it. That wait also came out of `wakeup_retry_seconds`, so with enough of them the
ring was judged while the phone was still ringing: no second ring, and an alert
that the handset was not available. The time is now counted from when the phone
system accepts each ring.

The second ring comes first on purpose: the phone is the loudest thing in the
room and it is the device that was supposed to wake you. The push is the fallback
for when the handset itself is the problem. Set `wakeup_push_target` to empty and
the escalation falls back to a Home Assistant notification card instead — the
signal is not lost, it just stops sounding through Do Not Disturb.

The same target also receives the phone-system outage push (v0.119.0): when the
link-health monitor raises "phones unreachable" it pushes "phones down" there,
and "phones back" when they recover (for an outage raised since 0.130.7, only
after a "phones down" that was delivered or got no answer). Those are ordinary
pushes, not critical ones, so they do not sound through Do Not Disturb. See
[Link health](health-monitoring.md#link-health-link_health_).

If `wakeup_retry_seconds` is shorter than `wakeup_ring_seconds` plus one 20 s poll,
the scheduler judges rings at ring + 20 s instead and logs a WARNING at start-up
naming both values, so a call still ringing is never judged unanswered.

**Dialling `32` while the wake-up rings** (v0.130.3). A call to `32` from the
room whose wake-up is ringing, or waiting for the scheduler to decide whether to
ring it again, becomes the wake-up. The ringing stops, and the call plays what an
answered ring plays (the scene, the greeting, the time and the weather) without
the repeat, then asks "What time would you like your wake-up call?" A time said
there is a new wake-up, read back like any other. Silence just says goodbye. The
greeting writes `spoken`, so the ring counts as delivered: no second ring and no
alert. The question writes `audio-delivered` as it starts, before anything can be
set. The ledger records `dialled-in` (with `stopped`, the rings it hung up).
Through v0.130.2 such a call found nothing set, because a ringing wake-up's entry
is already used up, and asked for a time. On 2026-12-12 a handset dialled `32`
69 seconds into its 07:15 ring, said nothing and hung up, and the room was rung
again a minute later.

A caller who hangs up before the greeting has heard nothing: the ring is judged
as usual, and dialling `32` again plays the wake-up again. If the alert then
goes out, it says the room's phone dialled `32` but the greeting was never
heard, also when that was on the first ring and the second went unanswered.

**Snoozing from the ringing phone.** Since v0.130.3 a call to `32` from the
ringing room takes the path above, so the rule below applies only when that call
could not read the ledger. If the room's own phone sets a new wake-up or
cancels one while its wake-up is ringing — or in the short gap before the
scheduler decides whether to ring it again — that is taken as proof somebody is
up. The phone is not rung again and no alert is sent. The ring is recorded
`snoozed`, with `change` (`set` or `cancelled`) and, when a new time was set,
`new_hhmm`. The new time then rings, re-rings and escalates like any other
wake-up. A cancel counts even when it removed nothing: by the time a wake-up
rings, its entry has already been used up. A time set for **tomorrow** is not a
snooze (v0.130.3): it is the same rule the read-back's "tomorrow" follows. A
cancel or a same-day time earlier in the same ring still is; with neither, the
ring is judged as usual, and the Log tab says why.

Only the room's **own phone** counts:

| during the ring, the wake-up was changed from | the ring is |
| --- | --- |
| the ringing room's phone (dial `32`, or the voice operator) | `snoozed` — no second ring, no alert |
| the dashboard or the operator console | judged as usual — whoever changed it may be setting it for somebody still asleep |
| another room's phone | judged as usual |

A change made before the ring began does not count either, and a wake-up that
was heard stays delivered whatever the room does next. If the ledger cannot be
read, the ring is judged as if this rule did not exist: an unneeded alert to
somebody awake is the safer mistake than silence for somebody asleep.

A snooze is recorded as soon as the new time is stored, just before it is read
back, about ten seconds after dialling `32`. So if the scheduler comes to judge
a ring while the room's own phone is **on a call** — usually somebody part-way
through that call — it waits up to **90 seconds** before judging, looking again
on each scheduler pass for the change to land. A room still on a call after 90
seconds is judged as usual, so a handset that is genuinely busy delays the alert
by at most that long. A call to `32` that takes the ring over during the wait
starts the 90 seconds again from that call (v0.130.3), so its greeting can land
first. A room the phone system cannot report on never waits, and
a phone that is merely ringing does not count as on a call.

This is a fix for a real morning. On 2026-09-14 one handset snoozed three of its
own wake-ups this way, and was rung a second time twice and sent three critical
alerts saying nobody had picked up.

Every step above is recorded in `/share/switchboard/delivery-outcomes.jsonl`:
`ring-queued`, `deferred` (the room was busy or offline at the appointed time),
`originate-refused` or `originate-error` when the call could not be placed at
all, `answered`, `spoken` and `audio-delivered`, `no-answer` or
`answered-silent`, `ring-requeued`, `re-ring-skipped` or `re-ring-failed`, and
finally `undelivered` — or `snoozed`, when the room's own phone changed the
wake-up during the ring. Each set and cancel is a row of its own, `set` or
`cancelled`, with its `source`. Since v0.130.3 a ring nobody answered is closed
by `ring-ended`, with Asterisk's `code` and a `reason`: `no-answer` (rang out),
`busy`, `congestion`, `hung-up` or `failed` (`other` for a code Switchboard does
not know). `failed` includes a ring a call to `32` stopped, and that call's
`dialled-in` is written before it stops the ring. Each ring row also carries
`window_s`, how long the ring may stay open for that call to `32`. A wake-up
whose time passed without it ringing is `missed` (since 0.108.2), with a
`reason`: `grace-expired` when the room stayed busy or offline through its grace
window, `not-running` when Switchboard itself was down at that time (after a
power cut, for example).

A room holds **one** pending wake-up, so setting a second one replaces the
first. Since v0.104.0 the `set` row for a replacement also names the time it
displaced, as `replaced_hhmm` and `replaced_target_epoch` — one row, not two,
and a first-ever set is unchanged. Before that a replacement left no trace at
all: on 2026-09-15 a 06:20 wake-up set at 13:10:35Z was replaced at 13:15:09Z by
a 04:00 one, and the ledger showed the 06:20 being set, then no ring and no
cancel — which is also exactly what a wake-up the system had lost would look
like. One more is worth knowing:
`unjudgeable` means the scheduler found the ledger unwritable when it came to
judge a ring, so it refused to guess whether anyone answered rather than escalate
on a broken instrument. The row goes to that same ledger, so it usually cannot
land there; look for the scheduler's Log tab line "the delivery ledger is NOT
WRITABLE" instead. Since 0.108.2 that includes a missed wake-up: reading that file end to end tells you
what happened to a wake-up without needing the call log.

**Smart extras** (during the wake-up call):

- **Scene** (`wakeup_scene`) — activates a Home Assistant scene (e.g. gently raise
  the lights). It is fired the moment the call is answered, in the background, and
  the greeting follows within about a second rather than waiting for Home
  Assistant to reply; it still fires if the call is hung up a moment after
  answering (a hangup in the first fraction of a second, before the scene has
  been handed off, can still stop it). Until 2026-09-14 the greeting waited for
  the scene — 1.7 to 3.8 seconds of silence after picking up, longer when Home
  Assistant was slow — and one pickup hung up two seconds into that silence.
  Home Assistant answers a scene only once every light in it has answered, so the
  log says `scene <scene> fired`, `scene <scene> NOT fired … rejected the call or
  could not be reached`, or, when no answer came within 15 seconds, `scene
  <scene> sent … so whether it ran is not known`; for that one, Home Assistant's
  own history of the scene and its lights shows what happened. Since 0.130.5 a call that was sent is
  never sent a second time, and a slow answer is no longer reported as
  `NOT fired`: until then the limit was 5 seconds, and a scene that took 5.7 seconds
  with every light coming on was logged as not fired.
- **Weather** (`wakeup_weather`, on by default) — speaks a short local forecast.
- **Calendar** (`wakeup_calendar`) — reads your next event in the coming 18 hours.
  With none that has a title, the log says `calendar <entity>: no event to read
  out, skipping`. When the calendar could not be read (Home Assistant did not
  answer, refused the request, or has no calendar of that name), it says `calendar
  <entity> SKIPPED: its events could not be read from Home Assistant`. Through
  v0.130.7 both were logged as `nothing due`. A value that is not a `calendar.`
  entity id is ignored: the start log shows `calendar=none`, and the call logs
  nothing about it.

You can also set wake-ups from the **dashboard** with the **Wake** time box and
**Set** on each room card. A room with a pending wake-up shows a **Cancel**
button on its own line on the card, and another in the Wake-up calls list; a
cancel that fails says so. The operator console also sets and cancels them
(**W** to set, **X** to cancel — see [The operator console](operator-console.md)).

## Talking clock — dial `31`

An old-style speaking clock: "At the sound of the tone, the time will be …", then
the time as a 24-hour ("military") H-M-S readout, then a tone — looping until you
hang up. The time is spoken in your configured timezone (`timezone`, or the Home
Assistant timezone if blank).

The tone sounds **on** the second just announced. Like a real speaking clock,
it names a moment a few seconds ahead: the first whole second that the readout
can finish before, worked out from the lengths of the recordings it is about to
play. The tone waits for that second, and always follows "…seconds" by the same
short beat. Any extra wait comes before the numbers instead. Each cycle writes
one line to the add-on log with the second it named and how far from it the tone
started, e.g. `[clock] 16:15:52 tone +2 ms`. Until v0.106.2 the tone followed a
readout of the time the readout **began**, so it sounded 4.5–8.6 seconds late,
by a different amount at each time of day.

---
