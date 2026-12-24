# Health monitoring & Home Assistant sensors

Three monitors watch different things and publish Home Assistant
sensors. Within each monitor the **alert** toggles only control the pop-up
notifications (and, for link health, the outage push to the phone) — the
sensors keep publishing either way.

> **They are not independent.** The link-health poller is the only one of these
> three monitors with AMI access, so three things it publishes are inputs to the
> others:
> `sensor.switchboard_gateway_health` is *derived* from the link-health rollup,
> the cordless's IP auto-follow reads `contact_ip` off the per-phone sensors,
> and the trunk watchdog runs inside the same poller. Setting
> **`link_health_enabled: false` therefore also silences gateway health, the
> trunk sensor and its auto-recovery, and the cordless's registration check and
> IP auto-follow** (its battery and Wi-Fi checks keep the address link health
> last published until Home Assistant restarts, then use `cordless_ip`, and with
> `cordless_ip` blank, the default, stop) — with no alert to tell you so. Leave it on unless you mean to
> turn all of that off.
>
> One thing it does **not** stop: the same service keeps the readable log copy,
> `/share/switchboard/asterisk.log`, free of SIP accounts, the trunk provider's
> host and LAN addresses (see SECURITY.md). With link health off it runs that
> scrub alone, every 300 s, rather than idling.

## When Home Assistant is not answering

Each alert below is raised once, when a state changes. The add-on starts before
Home Assistant Core, and Core can be away for minutes after a host reboot or an
update, so an alert raised in that window used to be refused and lost. On
2026-11-07 a reboot left Core unanswered from 19:00 to 19:12; three alerts were
refused, and a phone that had stayed down would never have been reported.

A refused link-health or device-health alert is now kept and posted at the start
of each later cycle of its monitor (by default device health every 2 minutes,
link health every 5). Unless the queue is full or the add-on restarts (see
below), it is dropped only if Home Assistant refuses a retry of it more than an
hour after it was raised, so it gets at least one retry of its own, whatever the
poll interval. The late post says it is late and gives the time it was
written; anything it says about the present (for example "the phones are up
now") describes that time. A device-health or phone-outage recovery that
closes an alert card which may still be in the drawer is kept longer (since
0.130.7; an outside-line one since 0.130.9): retried each cycle for the hour,
then hourly, until 7 days after the alert cleared, when it is given up on. It
stays one card, so when it lands it says once that it is late.

An alert whose first post was sent and got no answer within 5 seconds may have
been created, so it is kept and posted again the same way, and the second post
replaces the first. Since 0.130.5 its log line says Home Assistant `did not
confirm` it (not `did not accept`), its second post says `Posted again` (not
`Sent late`), and an alert that replaces it names it under `Not confirmed at
the time`, not as never shown. The first post alone decides this: a later
refusal does not take down a card the first post created. A give-up line says
`still not confirmed` or `still not accepted` after its last post's outcome.

Kept alerts follow Home Assistant's own rule for a shared `notification_id`: a
newer one replaces an older one, so a "recovered" sent while the "critical" is
still undelivered is what lands, never the stale "critical" after it. The
replacing message names the alerts that were never shown: the first, how many
came between, and the latest three, each with its time (for a close posted
after an add-on restart, see below, the time its alert cleared). An alert that was
dropped is still named by the next alert for the same device or line, for 12
hours. A time from an earlier day than the post carries its date (`at 19:00 on
Mon 14 Dec`), since an episode can run for longer than a day. At most 20 alerts are kept;
past that, one-off "phones dropped" cards are dropped first, so they
cannot push out the current state of a device or line. The queue is held in
memory; an add-on restart starts it empty.

The "wake-up not delivered" card is retried the same way; the critical push in
front of it is not, because a failed-alarm alert should not sound an hour late.
The phone-system outage push (see [Link health](#link-health-link_health_)) is
not retried either, for the same reason; its card is.
Call-quality cards are not retried (each call's recorder runs once and exits);
their `notify_status` records `failed` instead. Missed wake-ups have had their
own retry since 2026-10-04.

## Link health (`link_health_*`)

Polls every phone's PJSIP registration and qualify round-trip latency **between
calls**, so a degrading link (especially the WiFi cordless) shows on a graph before
a call ever drops. Publishes:

- `sensor.switchboard_link_<ext>` — per phone; state is the RTT in ms, or
  `offline` / `unavailable`, or `unknown` for a phone whose registration Asterisk
  has not checked yet (it reports it `NonQualified`).
- `sensor.switchboard_link_health` — a rollup (worst RTT; counts of reachable /
  unreachable / offline; the down extensions). `unavailable` when no phone that
  has ever registered is reachable (v0.119.0).

A **second detector**, added in v0.79.0, covers the outage no sample can see.
Asterisk logs every reachability change as it happens, and those lines are read
each cycle; if half the fleet went unreachable *between* two polls and was back
before the next one, that is reported too. The outage that motivated it, on
2026-09-01, took down all eight gateway ports (119 seconds from the first drop to
the last recovery) and fell entirely inside a single five-minute gap, so both
surrounding samples read healthy. Only **phone** extensions count
toward that half: the outside line logs its own reachability changes in the same
place, and it is not one of the phones the threshold is measured against. Its
changes still appear in `heartbeat.jsonl`.

**After a restart** the poller checks every 15 s instead of every
`link_health_interval` until every gateway port, and every other phone that has
ever registered (in practice the cordless), is back — or eight checks (about two minutes)
have passed, whichever is first. An extension that has never registered (a
configured softphone that is never used) does not hold it open. Before this, the
fast checks stopped as soon as the wired ports were back. Three restarts in a row
ended warm-up with the cordless still missing, so the next check came five minutes
later. After one of them the cordless showed `offline` for more than four and a
half minutes after it had re-registered, and the rollup's `worst_rtt_is_partial`
read `false` with the cordless missing. A phone whose registration Asterisk has
not checked yet also holds the fast checks open (v0.130.3). Asterisk reports it
`NonQualified`, as it does every phone right after a restart, when the
registrations are the ones saved before it. Until v0.130.3 that counted as
unreachable, and every link sensor and both rollups read `unavailable` for about
16 seconds after each restart. Such a phone now reads `unknown`: it is counted
with the reachable phones so it is not reported down, the rollup lists it in
`pending_exts`, and a sample that holds one says nothing about what came before
an outage, so an outage that follows it gets the gateway wording. The
device-health poller reads such a phone as no reading too: for the down runs it
times, and for the gateway's level, where an unchecked port counts as up only in
steady state (past the poller's 360 s startup grace, with no gateway alert out,
and beside a port that answers; an alert restored to hold nothing back does not
count as out for an unhealthy sample, since 0.130.10). Any other sample with one reads `unknown`,
usually the poller's first reading after an add-on restart. The published
`poll_interval_s` stays at the steady interval throughout. The last fast check
is always followed by a full-length sleep, and a 15 s figure would make every
staleness check call the sensors stale after every restart.

It raises **one** notification on a mass outage — at least half the fleet *and* at
least 3 phones unreachable for 2 consecutive cycles — so a shared-gateway failure
(e.g. the GXW loses power) can't go unnoticed. Recovery posts a second
notification ("phones recovered") under the **same** `notification_id`, which
replaces the outage entry rather than dismissing it; the same replace-on-recovery
pattern is used by the trunk watchdog ([Registration resilience](sip-trunk.md#registration-resilience))
and by device health below.

Since v0.119.0:

- **Only phones that have ever registered count**, on both sides of the
  fraction. A configured extension that never has (a softphone that is never
  used) is neither down nor part of the fleet, so the card reads "9 of 9 phones
  are unreachable (exts 71, …, 79)" rather than "10 of 10" with the softphone
  listed. Counted, it let four real phones down out of nine trip the alert. The
  between-samples detector below uses the same denominator.
- **The alert clears below where it fires.** On a fleet of nine, five down
  raises it; it clears only once at most three are down (two fewer than the
  threshold) on 2 consecutive settled samples, the same two the alert needs.
  In between, an alert that is out stays out and none is raised, whichever way
  the count moves. It used to clear on the first sample under the threshold,
  so four gateway ports dead and a fifth alternating down and back every 15
  minutes raised and cleared it once every half hour (four of each in 100
  minutes), each recovery counting five phones reachable while four could not
  ring. A recovery with phones still down names them ("8
  of 9 phones are reachable again; still down: ext 74"); with none down it
  says all are back.
- **The outage reaches the phone.** With `wakeup_push_target` set, the outage
  is also pushed there ("Switchboard: phones down"), and so is its recovery
  ("Switchboard: phones back"), beside the cards. For an outage raised since
  0.130.7, the recovery push goes only when the "phones down" push was
  delivered or got no answer (or, since 0.130.9, the add-on stopped before what
  became of it was saved), so a refused "phones down" is not followed by a
  "phones back". An outage alert saved as shown by an earlier version and still
  out at the update counts as pushed. The pushes are not critical,
  so they do not sound through Do Not Disturb, and they are not retried.
  `link_health_alerts: false` silences them with the cards. A push that fails is
  logged once in the add-on log.
- **The cause follows what dropped together.** When every gateway port that
  has ever registered is down, and a phone off the gateway (the Wi-Fi cordless)
  that was up in the last sample before the outage went down with them, the
  text names the Switchboard host or the network (a router or switch restart,
  an address change) instead of the gateway. Otherwise it names the gateway as
  before: a port still answering reaches Switchboard through the same host and
  network, a cordless that was already down did not drop with the ports, and an
  outage already in progress when the monitor started (or after a cycle in
  which it could not reach Asterisk) gives no sample to tell. On 2026-11-12 the
  host moved to a new address and every phone, the cordless included, was
  unregistered from 18:31:04 MST. Every alert named the gateway, and every one
  was a silent card.
- **The alert survives an add-on restart.** Its latch is kept in
  `/data/state/link-outage.json`, with whether the alert was shown (the card
  accepted by Home Assistant, or the push delivered) and the host boot it was
  raised on (the kernel's boot id, since v0.119.1). An add-on restart during an
  outage no longer raises a shown "phones unreachable" (and its push) a second
  time, and the recovery still comes. A card Home Assistant refused counts as
  shown once its retry posts it. Since 0.130.6, one that was not shown may
  still have reached the reader on a channel: a post on it got no answer (the
  card, a retry of the card, or the push), or, for the card, an earlier outage
  card that was shown or may have been is still in the drawer. Since 0.130.7 a
  latch saved as shown also lists the channels the alert may be out on when
  that is fewer than both (one without the list counts as both), so a card
  that never landed is not taken for one in the drawer after a restart, and
  the recovery push follows the rule above. The latch lists those channels as unconfirmed, and keeps listing them when
  the alert raised again after a restart is not shown (refused, unanswered, or
  not sent because alerts are off). The restarted monitor raises the alert
  again, card and push, if the outage is still on. If the phones are back, it
  closes the alert with a recovery on those channels alone, and the card adds
  that the latest outage alert is not recorded as shown. One that was not
  shown on any channel that could hold it (raised while `link_health_alerts`
  was off, or refused on every post and lost with the restart before its retry,
  with no earlier card out) is raised once the restarted monitor has two
  settled outage samples. A latch restored at start-up is cleared by two
  settled clear samples of the restarted monitor, never by warm-up ones, and
  the first of those comes one interval after its warm-up. A restart between
  the two clear samples therefore delays the recovery by one to two sample
  intervals plus the warm-up; it neither loses nor repeats it. An alert more
  than 7 days old at a restart holds nothing back: an outage still on is raised
  again, card and push, even if the alert was shown. Since 0.130.10, one whose
  outage is over is closed like any other, by the same two samples; an alert
  that was shown gets its recovery card, and a "phones back" push under the
  rule above. It was ignored before. Correcting an add-on option that kept the
  phones off (a room's secret, for example) takes a restart, so the start that
  found them back could be the one that forgot the alert, and its card stayed
  up. Where the boot id cannot be
  read, or was not saved, an alert that old is still ignored. Not restored: an
  outage alert raised before a host reboot. Home Assistant keeps notifications
  in memory, so the reboot cleared the card. An outage still on is raised again, card and push, once the
  restarted monitor has two settled outage samples (705 s after its start with
  every phone down, at the default cadence: eight warm-up checks 15 s apart,
  then two samples 300 s apart), and one already over posts no recovery. Where
  the boot id cannot be read, at the restart or when the latch was saved (a
  latch saved before v0.119.1 has none), a host reboot cannot be told from an
  add-on restart, and a shown alert up to 7 days old is restored.
- **The recovery card is kept until it lands** (since 0.130.7). While an
  outage card may be in the drawer and no recovery card has been accepted,
  the close is owed. Before, the latch was cleared when the recovery fired,
  so a recovery card refused or unanswered and lost with a restart, given up
  on after an hour, or not sent while `link_health_alerts` was off left
  "phones unreachable" in the drawer for good. The recovery card is now kept
  as in [When Home Assistant is not answering](#when-home-assistant-is-not-answering),
  and the cleared latch carries the close owed. A
  restarted monitor with alerts on posts it at once as "Switchboard: phone
  outage cleared": card only, in the past tense, with the date and time the
  alert cleared, naming any phones the recovery found still down (a list
  longer than 190 characters is not kept, and the card then says only that
  enough phones came back to end it), and with the note above when the outage
  alert itself is not recorded as shown. It says nothing about the phones now;
  an outage still on is raised again as usual, and its card replaces this one. With
  alerts still off, the log says nothing is posted until they are on. A new
  outage alert ends the close owed. One from before a host reboot is not
  posted, and one never accepted is given up on 7 days after the clear (or at
  the first start after that), with a log line saying the outage card may
  still be in Home Assistant's notifications; at a first start more than a
  year after the clear, it is ignored as malformed instead.
- **The latch is written before the post** (since 0.130.9), and again with what
  became of it. It was written once the card and the push had been answered,
  which takes up to 10 seconds when Home Assistant does not answer. An add-on
  stopped in between restarted with a latch that did not know of the post: a
  "phones unreachable" card that had landed stayed up if the phones were back
  by then, and after a recovery that had landed, an outage that began before
  the restarted monitor had seen the phones clear raised nothing, taken for one
  already announced. The latch now lists a "phones unreachable" that is about
  to be posted as unconfirmed on each channel it goes to. Before a retry of its
  card, the card is added to the channels the alert may be out on. An outage
  alert that was shown is saved as cleared, with its close owed, before its
  recovery is posted. After a stop during that recovery, the restarted monitor
  posts "phone outage cleared" over it, and a "phones back" push that had not
  gone out is not sent late. The recovery of an alert not recorded as shown is
  not saved first: after a stop it is sent again, on the channels the latch
  lists as unconfirmed. A stop while "phones unreachable" is being posted counts
  for the push too, so its "phones back" can follow a push that had not gone out.
- **A save that fails is tried again each cycle** (since 0.130.9), with one log
  line until it succeeds. It was tried once, so a disk that was full or
  read-only for a moment could leave no latch for an alert that was shown, or
  one still saying "out" for an outage that had ended, which after a restart
  held back an outage that began before the monitor had seen the phones clear.

**The outside line's alert is kept the same way** (since 0.130.9), in a file of
its own, `/data/state/trunk-alert.json`. It was in memory only, and its recovery
card was kept for an hour: a line that registered again while the add-on
restarted, or whose recovery card was refused for longer than that, left
"outside line down" in the drawer for good. The rules are the phone outage's,
for one channel, the card (this alert is never pushed): an alert that was
shown is not raised a second time after an add-on restart, one not recorded as
shown is raised again if the line is still down, and either is closed by the
first check that finds the line well, if its card may be up. A close owed
from before the restart is posted as "outside line alert cleared". An alert from
before a host reboot is not restored, and one more than 7 days old is raised
again if the line is still down and closed if it is well (both as above,
where the boot is known). One rule
differs: the recovery of an alert not recorded as shown is saved first too, its
close owed if its card may be up. An alert raised by 0.130.8 or earlier is in no latch: if the line
registers before the updated monitor raises it again, its card stays until it is
dismissed. With the trunk switched off there is nothing to check, so its latch
waits.

Since 0.131.1 a line is well when it is registered **and** Asterisk recognises the
provider's calls; for one set not to register (`registns: false`) only the second is
checked. There is one alert for both, and its card names what was wrong when it was
raised: the registration, or that Asterisk has no address for the provider
([Registered, and incoming calls still fail](sip-trunk.md#registered-and-incoming-calls-still-fail)).
The sensor's state and `inbound_matched` say what is wrong now.

A fleet that drops **between** two samples is caught from Asterisk's own log
(the same half-the-fleet threshold, applied to the phones that went Unreachable
since the last sample; the log is read just before each sample). The card is
judged per phone against that sample:

- every phone that dropped is reachable again: "phones dropped briefly" (or
  "all phones dropped briefly" when every registered phone dropped), saying
  they are up now;
- some are still unreachable: "phones dropped", posted at once and naming them.
  A later check replaces it under the same `notification_id`, saying who was
  back and who, if anyone, still was not; "not a current outage" only once all
  are back (that update gives how many the first check found down, not their
  list). If the phones stay down, the outage alert above can take over, and
  the card says so when the outage threshold is met. A second drop while a card
  is open gets its own card and its own update.

The healed and update cards end by calling the drop a warning about the gateway
or its uplink. They name the Switchboard host or the network instead when every
gateway port dropped, and a phone off the gateway dropped with them and was
still down at the card's first check. A drop healed by its check ("dropped
briefly") keeps the gateway wording: the cordless logs an Unreachable and a
Reachable line when it swaps its contact, so its log line alone does not show it
went away. The card posted while phones are still down names no cause. These
cards are never pushed to the phone.

Until v0.118.0 the card claimed "the phones are up now" whenever enough phones
had dropped, even when its own sample showed them down: on 2026-11-02 01:01 MST
(the gateway's weekly reboot, caught mid-reboot) and on 2026-11-07 19:06 MST (a
router reboot).

## Per-call quality (`call_quality_alerts`)

Every context that can carry audio writes a record to the ledger
(`/data/state/callqos.jsonl`): room-to-room calls, the operator, directory
assistance and outside calls, **and** — since v0.55.0 — wake-up set and
delivery, paging, announcements and the voice menus — and, since v0.77.0,
**transfers**, which were one of three contexts without the hook. Before v0.55.0
only the first four reported, so the ledger under-reported activity roughly
fivefold.

**Recorded is not the same as alerted.** The legs the PBX originates to play
something *at* a phone — wake-up delivery, paging, announcements — never move
`sensor.switchboard_last_call`. A three-second chime is not "the last call", and
those legs are one-directional by design, so the one-way-audio detector (which
exists to catch a broken *conversation*) would fire on their perfectly normal
shape. Both of those exemptions are about the shape of the leg.

**A bad line under one of them now speaks up.** Until 2026-09-15 those same tags
also silenced the ordinary poor-quality alert, and that turned out to be the
wrong thing to silence. The rule had been written for a clip that got *cut
short*, which is a fair thing to stay quiet about — but a cut-short clip is
handled earlier and never reached the rule. All the rule could actually suppress
was a **bad connection to the handset**, and that is the same connection the next
real conversation on that phone will use. Over fifty days it hid five of them.
The worst was an announcement at 00:26 that played all the way through with
round trips peaking near nine tenths of a second. Asterisk scored the stream it
received from the cordless at MOS 3.4, and the clip the cordless heard at about
3.8. Nothing else noticed, because the phone was reachable the whole time. Those legs now raise a card like any other. On the same fifty
days of real calls that is a change from about **1.8 to 4.8 cards a month**.

**A clip that was cut short still stays quiet, with one exception, added in
v0.78.0.** A wake-up delivery that was answered and then failed to deliver is
recorded `undelivered` and *does* alert. A page cut short is not worth waking
anyone over; an alarm clock that did not go off is the one thing on this list
with a deadline.

Where that line falls was corrected in v0.97.0. A wake-up counts as delivered
once the script has reached the **greeting** *and* at least a second of audio has
left the box — so somebody woken by the greeting who hangs up on it is a success,
not an alarm. It is `undelivered` when the call stopped before the greeting, or
when it was answered and less than a second of audio (under 50 packets) left the
box, none at all included. That second case is the one
this whole mechanism exists for: an alarm clock picked up in silence.
Conversations and the interactive menus alert exactly as before.

**Whether the card was actually posted** is recorded on the leg itself, as
`notify_status`: `posted` (Home Assistant accepted it), `failed` (the post was
refused or could not be made, or got no answer within 5 seconds, in which case
the card may still have been created), `disabled` (an alert was called for and
`call_quality_alerts` is off) or `skipped` (the leg called for none). The
recorder runs detached from the call with nowhere to write an error, so until
2026-09-14 a card that failed to post left no trace at all. The field is in the
`/share` mirror too; records carrying it are schema version `4` or later.

**Whether the sensor was updated** is recorded the same way, as `sensor_status`:
`posted` (Home Assistant accepted the state), `failed` (the update was refused or
could not be made, or got no answer within 5 seconds and may still have landed)
or `skipped` (the leg does not drive the sensor: not the dial
plan's record, a playback leg, or no credible score). Before v0.111.0 a failed
update left no trace. The field is in the `/share` mirror too; records carrying it
are schema version `6` or later. Records from v0.116.0 also carry
`dialstatus` (see the jitter paragraph below) and are schema version `7`.

**Two spellings of the time, on purpose.** Each record's `ts` is plain epoch
seconds, and has to stay that way because the cordless health monitor reads it as
a number on every line. But every *other* ledger in `/share/switchboard` writes
its timestamp as an ordinary `2026-09-15T00:26:35+00:00` date string, so anyone
filtering the folder by date quietly matched nothing here and read the file as
empty — one review reported "no calls" for a stretch that held eighteen. Records
from 2026-09-15 carry `ts_iso` as well: the same instant, in the same spelling as
its neighbours. Those records are schema version `5` or later.


After each call, scores the worse of the two audio directions from the RTP/RTCP
stats and publishes `sensor.switchboard_last_call` (an MES score, with loss,
jitter, RTT, codec, and duration as attributes). Notifies on a genuinely rough call
— low score (MES under 70), loss of **1.5 % or more** in either direction (it was
3 % through v0.115.0), high latency (a round-trip **mean over 250 ms** or a
**peak over 500 ms**, scored across the whole call rather than from the last
RTCP round), **one-way audio**, or a receive-jitter **peak over 60 ms** on a
conversation. An answered leg (billsec above 0) that carried no RTP media at all
notifies too, recorded `no-media` ("answered but carried no RTP media"). A
wake-up delivery or announcement is the exception: it is judged by delivery
instead and recorded `undelivered`, which alerts only for a wake-up (see above).

**The jitter alert covers only legs a person hears, and does not set the
grade.** The figure used is `jitter_rx_peak_local_ms`, the highest value
Asterisk's own receive-jitter estimate reached during the call. It measures the
stream the PBX receives, which reaches a listener on room-to-room, outside
(`outbound`), inbound (`from-trunk`) and transferred calls, on calls the operator
or directory connects, and on pages, which are full duplex, so a paged handset
that picks up is heard. The operator and directory answer the caller themselves,
so their legs count only when Asterisk's `DIALSTATUS` for the connecting Dial()
is `ANSWER`: one that connected nothing spoke only to the speech recogniser.
Each leg records the value as `dialstatus`. No other kind is gated. An
unanswered room, outside or inbound call carries no audio and takes the
unscored no-media record (its `quality` reads `not-answered`, `abandoned`,
`unreachable` or `no-media` by hangup cause), and a transferred call was
already answered; its `dialstatus`
describes the Dial() after the transfer. On a wake-up, announcement or voice menu the
figure is the handset's microphone. The WiFi cordless peaked at 40–58 ms on 55 of
its 282 legs, nearly all of them of that kind, 50 with under 0.5 % loss either
way. A jitter alert names the peak and leaves the excellent/good/fair/poor label
where MES and loss put it, as an RTT alert does. Asterisk 20.11.1's MES gives
jitter almost no weight, because it multiplies the jitter in seconds. The peak's
one effect on the grade is through the credibility filter below: above 60 ms it
keeps a collapsed score from being discarded as a glitch. The two other jitter
fields, `jitter_rx_last_ms` and `jitter_tx_last_ms`, are recorded and drive
nothing.

**Not every call updates the sensor.** Each leg is appended to the durable JSONL
ledger, but the sensor is only pushed when the leg produced a *credible* MES, and
only from the authoritative hangup record written by the dialplan
(`source=dialplan`). A reading is discarded as not credible when Asterisk reports
`0.0` for a direction it could not score — a short call, or RTCP that never
converged, never a genuine 0 MOS — or when a collapsed MES (< 40) arrives
alongside ~0 % loss in the stream it scores (`mes_rx` with `loss_tx_pct`,
`mes_tx` with `loss_rx_pct`; through v0.115.0 each was checked against the
other stream's loss), a receive-jitter peak no higher than 60 ms and a low RTT,
which is the
signature of a re-INVITE/transfer glitch rather than of bad audio — or, since
v0.77.0, when it reports its *other* nothing-to-report constant, the literal
`88.087887`, on a leg whose RTT rests on fewer than two RTCP rounds
(`rtt_samples` `none` or `single`). That one reads as a flawless
call rather than an absent one: three such legs were scored `excellent` while a
fourth, identical but carrying the `0.0` constant, was scored `unknown`. The
verdict was decided by which of two placeholders Asterisk happened to leave
behind. If neither
direction is credible there is no score to publish and the sensor simply keeps
its previous value; the raw per-direction numbers are still in the ledger. The
alerting is independent of this: a call with no credible MES can still notify on
loss, latency, or one-way audio, since one-way is detected from packet counts.

## Device health (`device_health_*`)

Covers the two blind spots the above can't see:

- The **WP826 cordless**'s own battery %, WiFi signal, and most-recent-call MOS
  (needs `cordless_password`), and its SIP registration →
  `sensor.switchboard_cordless_health`. Flags CRITICAL when unreachable, not
  registered, or the battery is dying, degraded on low battery / weak WiFi / a
  recent poor call.
- The **GXW gateway**'s port health, derived from the link-health rollup →
  `sensor.switchboard_gateway_health`. All wired ports down = the gateway likely
  lost power or its uplink. All wired ports down **with the cordless having
  dropped with them** = more likely the Switchboard host or the network, since
  the cordless is on Wi-Fi, not on the gateway, and the alert says so. "With
  them" is the outage alert's rule above, read off the same rollup samples: in
  the last sample before the mass outage began, the cordless was up and a
  port still answered, and the cordless and every port were down by the
  outage's second sample. A cordless that was already down when the outage
  began, even one sample before, or one whose drop the monitor did not see (it
  was down at the monitor's first reading), keeps the gateway wording, as does
  a port still answering on the outage's second sample. The cause is decided
  when the alert fires. Once it has named the host or the network, it goes on
  doing so for the rest of that outage while the cordless is down too, also
  across an add-on restart if its card was shown (v0.131.2). A port that answers
  for a sample and drops again does not change the cause to the gateway. With
  the cordless back, ports that are all still down read as the gateway. The
  wording says "ports down", not "unregistered",
  because the rollup's down list also holds ports that are still registered
  but fail their qualify.

**The gateway alert counts samples** (v0.119.1), as the cordless's
registration does. A `degraded` or `critical` reading alerts once two
consecutive link-health samples show it, told apart by their `measured_at`,
and the alert goes out on the first read of the second. This monitor runs
every 120 s against a rollup published every 300 s, so two of its cycles
usually read one sample twice: a GXW reboot caught by one sample (a firmware
auto-install at 01:00, the weekly reboot) raised "all 8 gateway ports down" and
its recovery a few minutes later. Such a reboot now raises no gateway alert. A
recovery comes on the first new sample that reads `ok`. A rollup with no
`measured_at`, from an older link-health poller, is judged cycle by cycle, as
before. A cycle with no usable rollup restarts the count, so the samples on
either side of it are not consecutive, and an alert already out stays out until
a fresh sample clears it. The sensor is published every cycle either way.

**Another port down while an alert is out** (v0.131.2) alerts again, once two
consecutive samples show that port down. The new card replaces the first and
names every port down then. One port down and seven down are both `degraded`,
and through v0.131.1 only a rise to `critical` alerted again: with one port's
alert out, the next was not announced until all eight were down, or until half
of the phones were (the fleet-outage alert above). The sensor's `down_exts`
listed it all along. The samples are counted for each port, so one that takes
the place of the port alerted, with the number down unchanged, is announced as
well. A port that comes back while others stay down sends nothing, and is
announced again if it goes down again. A single sample with every port down
raises nothing, as before: the sample after it decides what the card says.

No reading inside the 360 s startup grace counts toward the alert. An all-down
reading there is published as `degraded` ("normal while the GXW
re-registers"), and is no longer raised as a card; one with any port not yet
checked by Asterisk is published as `unknown` (v0.130.4). A gateway already down,
wholly or partly, when the monitor starts therefore alerts on two samples read
after the grace: at the default cadences, 480 to 720 s after the start, where
the CRITICAL came at 480 s. The fleet-outage alert above, and its push, do not
depend on this monitor.

The cause is now decided on the second all-down sample. In 3,000 simulated
outages (every port, and the cordless or not, dropping at random samples and
staying down, read at a random phase against the rollup), the gateway alert
and the outage alert named the same cause in all 3,000. Before, they differed in 198: each time the outage began
with the ports and the cordless dropped one sample later, and this alert,
firing on the first all-down sample, named the gateway.

**Registration** (v0.119.0) is read off the link-health rollup for
`cordless_ext`, under the same freshness rules as gateway health. The cordless
is not registered when it is in the rollup's `offline_exts`. That reads
CRITICAL ("not registered with Switchboard — it cannot ring") once two
consecutive link-health samples show it, told apart by their `measured_at`, and
both read after the monitor has been running 360 s, the gateway's startup grace,
since the handset takes up to a minute to re-register after a restart. Samples
are counted, not this monitor's cycles: by default it runs every 120 s against
a rollup published every 300 s, so two of its cycles usually read one sample
twice, and a WP826 firmware auto-upgrade reboot takes about two to four minutes,
which one sample can catch and two cannot. The LAN probe keeps its own gate of
two cycles, so a handset with an IP to probe can still read unreachable through
such a reboot. The alert goes out on the first read of the second sample, and
the registration reason clears on the first sample that shows the handset
registered. No cordless alert, whatever its reason,
clears while the newest sample shows the handset unregistered: one that answers
on the LAN again a sample before it re-registers keeps its alert until a sample
shows it registered. With nothing to probe, such a cycle publishes the reasons
the alert still rests on, and the level they make, rather than an `ok` it did
not measure, beside its own readings: `sip_registered` `false` and `reachable`
`null`. If a probed cycle since the last unhealthy one found none of them, it
publishes `ok`.
`sip_registered` reads `false` from the first unregistered sample, while the
state can still be `ok`. No usable rollup, a blank `cordless_ext`, or an
extension that has never registered is *unknown*,
which raises nothing; it restarts the count when no alert is out, and an
outstanding registration alert is not cleared while it is unknown. Before
v0.119.0 nothing read registration: on 2026-11-12 the cordless was unregistered
with every other phone and read `ok` throughout, because its network and admin
API still answered. It is judged even with nothing to probe (`cordless_ip`
blank and no live `contact_ip`, the case for an unregistered handset);
`reachable` then reads `null`, not `false`.

The cordless uses a 2-cycle hysteresis so a transient blip doesn't alert, apart
from its registration; the gateway alert and the cordless's registration count
two link-health samples instead. On both devices a worsening from degraded to
critical alerts again, and on the gateway so does another port going down. Both
post a recovery notice when they return
to normal, again under that device's shared `notification_id`, so the recovery
replaces the alert rather than removing it. For the cordless, a clear is
"recovered" unless the alert rested on a poor call alone. That is the only
reason that clears with nothing new measured: the call ages out of the 15-minute
window. Such a clear, with no newer scored call, is titled "alert lapsed"
instead, and says the state is unknown until the next call. Every other reason
(registration, reachability, battery, Wi-Fi, the admin API) clears only on a new
measurement, so its clearing is a recovery; before v0.119.0 those read as lapses
too whenever no newer call had been scored. What counts is the last unhealthy
cycle, except that one on which the handset answered but the login failed does
not stand in for a poor call, a battery or a Wi-Fi reason, unless a battery or
Wi-Fi reason was among them and all have been read well since: through v0.130.0
a failed login just before the call aged out turned a lapse into "recovered".

**A reading that could not be taken is not a good one** (v0.130.2). The battery
and the Wi-Fi are each read by a request of their own after the login, and either
can fail. While the last unhealthy cycle rests on one that this cycle could not
read, and this cycle found nothing else wrong, the sensor keeps that reason and
its level, an alert out is not cleared, and the count toward one is not
restarted. Through v0.130.1 such a cycle read `ok`, so a dying battery could be
answered with "Cordless recovered — back to normal" and alerted again two polls
later. Since 0.130.10 that covers a reading taken while a "not registered" alert
is held on an unknown registration: it was not kept, so the first sample that
showed the cordless registered could close the alert with the battery not read
again.

A good reading counts even when it can close nothing. No alert clears while the
newest sample shows the handset unregistered, and through v0.130.10 a battery
or Wi-Fi reason read well on such a cycle was not noted as cleared: on the next
cycle that could not read it, or had nothing to probe, the sensor showed it
again, and an unread one also held the recovery back. Since 0.130.11 the sensor
stays `ok` (for an unreachable or login reason found cleared too), and the
first sample that shows the handset registered closes the alert, unless a
problem is read before that. A cycle with no usable sample closes it only if
nothing the alert still rests on is missing from its own reading; the sensor
stays `ok` either way. A problem read after the good reading replaces the
reasons it covered, as on any unhealthy cycle. The good reading is not saved:
after an add-on restart, a reason the alert still rests on is back until it is
read again.

**Why a login failed** (v0.130.2). When the handset answers but the login fails,
the reason says which: no usable reply to the login (it may be asleep or busy),
the login refused (check `cordless_password`), or a certificate that does not
match `cordless_cert_sha256`. The log gets one line when logins start failing,
and one if the cause changes. Through v0.130.1 every failure was reported as a
wrong password or certificate.

**The alerts survive an add-on restart** (v0.119.1). Each device's alert is
kept in `/data/state/devhealth-alerts.json`: its level and reasons, the gateway
ports it names and whether its outage was put down to the host or the network
(v0.131.2), when it was raised, the host boot it was raised on (the kernel's boot id), and whether its
card was shown (accepted by Home Assistant, or posted later by its retry). It
used to be kept in memory only, so a device that recovered while the add-on
restarted got no recovery notice, and its card stayed. A restored alert is
cleared by the first reading that would have cleared it before the restart,
and the recovery replaces the card. For an alert whose card was shown, the
same condition, or a milder one, raises no second card; a worsening, or a gateway
port the alert does not name, alerts as before. A gateway alert saved by v0.131.1
or earlier names no ports, so it is raised once more if it is still out after the
update. The cordless's holds above work
from the restored reasons, and a restored poor-call alert whose call ages out
is still titled "alert lapsed". The startup grace is unchanged. With the device
already back at the restart, at the default cadences, a restored gateway alert
clears 360 s after the start, on the first sample read after the grace, and a
restored cordless registration alert on the first read of the first
link-health sample taken after the start: 0 to 360 s after the start, by that
sample's phase (both measured over 300 phases). Not restored: an alert raised
before a host reboot (Home Assistant keeps notifications in memory, so the
reboot cleared its card), one of which no card can be in the drawer (raised
while `device_health_alerts` was off, or refused on every post and lost with
the restart before its retry or given up on by it, with no earlier alert card
of the device out), or, where the boot id cannot be read or was not saved, one
raised more than 7 days earlier. The restarted
monitor raises such a condition again if it persists, as for a device down at
the start, and posts no recovery for a card that is not there. Since 0.130.6,
an alert whose card was not shown, but which may have a card in the drawer, is
restored as unconfirmed: a post of it got no answer, or an earlier alert card
of the device that was shown or may have been is still there (a worsening
refused over a card that landed, or an alert restored unconfirmed and raised
again, refused or with alerts off). Its condition, or a milder one, is raised
again, because its own card may never have landed, and a recovery closes it,
adding that the latest alert is not recorded as shown.
Since 0.130.7 a recovery is kept until its card lands. While an alert card
may be in the drawer and no recovery card has been accepted, the close is
owed. Before, the latch was cleared when the recovery fired, so a recovery card
refused or unanswered and lost with a restart, given up on after an hour, or
not sent while `device_health_alerts` was off left the alert card in the drawer
for good. The recovery card is now kept as in
[When Home Assistant is not answering](#when-home-assistant-is-not-answering), and the
cleared latch carries the close owed. A restarted monitor with
alerts on posts it at once, in the past tense, titled "alert cleared" ("alert
lapsed" for an alert whose evidence aged out), with the date and time the
alert cleared, and with the note above when the alert itself is not
recorded as shown. It says nothing about the device now; an unhealthy
device raises a new alert as usual, and its card replaces this one. With
alerts still off, the log says nothing is posted until they are on. A new
alert ends the close owed. One from before a host reboot is not posted, and
one never accepted is given up on 7 days after the clear (or at the first
start after that), with a log line saying the alert card may still be in Home
Assistant's notifications; at a first start more than a year after the clear,
it is ignored as malformed instead.
Since 0.130.9 the latch is saved before each card is posted, and again with
what became of it. It was saved once at the end of the check, after the cards
and the devices' status pages, so an add-on stopped in between restarted
without it: an alert card that had landed stayed up if the device was well
again by then, and after a recovery that had landed, an alert of the same level
or a milder one that began before the restarted monitor had seen the device
well was held as already announced. An alert about to be posted, or posted
again by its retry, is saved as unconfirmed, and a recovery as cleared, its
close owed if an alert card may be up.
Since 0.130.10 any other alert more than 7 days old is restored too. It was
ignored before. Correcting a wrong `cordless_password` or `cordless_ip` takes a
restart, so the start that found the device well could be the one that forgot
the alert, and its card stayed up. A recovery now closes it, and it holds
nothing back: its condition, or a milder one, is raised again even if the alert
was shown. An alert raised over a restored one of either kind, not recorded as
shown or more than 7 days old, rests on the reasons read then, not on the
restored ones. Nor does such a restored alert hold an unhealthy reading back.
Where the registration stays unknown (link health off, for example), a restored
"not registered" alert kept every later cordless alert silent; a healthy reading
still does not clear it there. A restored gateway alert made a sample with an
unchecked port read `unknown`, which put the new alert off.
Where the boot id cannot be read, a host reboot cannot be told from an add-on
restart, and a shown alert up to 7 days old is restored. No count is kept, so an
alert raised after a restart needs its two cycles or two samples afresh. A Home Assistant
restart on its own clears the cards too, and the monitor does not see it: an
alert already out then is not raised again.

**When a poor call counts.** The handset scores every call itself. Each score is
matched to a call-quality ledger leg that hung up within 90 s of it: the
**nearest** one, except that the cordless's own leg (`cordless_ext`) is preferred
unless another phone's leg hung up more than 5 s nearer. On the three occasions
measured, the handset's clock and the phone system's put the same hangup within
2 s of each other. The score is skipped when there is no such leg,
or when the nearest leg, or the cordless's own leg preferred over it, is a wake-up
delivery, page or announcement: the handset has been seen to score those playback
legs between 2.2 and 2.9.

Calls that never happened are left out of that search, as of 2026-09-15. A
misdialled room number still leaves a row in the ledger — dialled, rejected, zero
seconds long, no audio either way — and one of those landing a few seconds nearer
than the real call used to win the match. When it did, there was nothing in it to
agree or disagree with, so a genuinely poor score was quietly written off as
unmeasured. The nearest leg that actually carried audio is now preferred. A real
call the phone system simply could not score is *not* in this category: that is a
measurement that came back empty, and it still matches and still reads
`unmeasured`.

A score below `mos_min` (a fixed 3.4, not an add-on option) from a call that ended
within the last 15 minutes degrades the sensor only when the same leg agrees in
the ledger, in the direction the handset hears. That means at least 1 % loss on
the way to the handset (`loss_tx_pct`), or an MES below 78 for that same stream
(`mes_rx`). Both come from the handset's own receiver reports. The two names
point opposite ways because Asterisk names its loss counters after the direction
of travel and its scores after the report they were built from. `mes_tx` is the
PBX's score for the handset's microphone, and through v0.115.0 it was the MES
this check read. A call made **to** the cordless is logged under the caller's
extension, so its figures describe the caller's phone; with `cordless_ext` set
they never count either way.

Otherwise the score is still published (`last_mos`, with `last_mos_age_s` and
`last_mos_uncorroborated: true`), but the state stays `ok`. On 2026-09-14 the
handset scored 2.2 on three calls the ledger measured at 0 % loss and MES 88, and
raised three false `degraded` alerts. Why it does that is not yet known.

To find out, every score below `mos_min` is captured, whether it counted or not,
once per verdict it receives (a score first `unmatched` and later matched gets a
second row), to `/data/state/cordless-mos.jsonl`. That file is private to the
add-on, readable by root only, capped at 512 KB, and never copied to `/share`.
Each row carries the handset's whole RTP record, the ledger leg it matched,
`match_rule` (`own-ext` for the cordless's own leg; `nearest` for another
phone's leg, or when `cordless_ext` is not set), the gap between the two clocks,
and a `verdict`:

| `verdict` | Meaning |
|-----------|---------|
| `corroborated` | The ledger leg was impaired too; the score counts toward `degraded`. |
| `playback` | The nearest leg, or the cordless's own leg preferred over it, was a wake-up delivery, page or announcement; skipped. |
| `uncorroborated` | The ledger measured that direction clean; published, does not degrade. |
| `unmatched` | No ledger leg within 90 s; skipped. |
| `unmeasured` | No usable transmit figure for the cordless: Asterisk could not score that direction, or the leg belongs to another phone (such as a call made to the cordless). Published, does not degrade. |

```
sudo docker exec app_<slug> tail -n 5 /data/state/cordless-mos.jsonl
```

Older Supervisor releases name the container `addon_<slug>`.

| Sensor | What it tells you |
|--------|-------------------|
| `sensor.switchboard_cordless_health` | Cordless health **level** (`ok`/`degraded`/`critical`) as the state — battery %, Wi-Fi signal, and the reason live in the attributes. `last_mos` is the handset's own score for its most recent matched call, `last_mos_age_s` how many seconds ago that call ended, and `last_mos_uncorroborated` is `true` when that score is below `mos_min` but the call-quality ledger did not measure the same problem (see *When a poor call counts* above). `sip_registered` is its SIP registration per the latest link-health rollup (`true`/`false`, or `null` when unknown; the state turns `critical` only on two `false` samples in a row); `reachable` is the handset answering on the network (HTTPS or its admin API), `null` when there was nothing to probe. `dial_plan` is `matches`, `differs` or `unknown`: the handset's Account 1 dial plan against the plan for the add-on's numbering ([Dial plan](wp826-cordless.md#dial-plan)); it never changes the level. (Before v0.48.0 the state was the raw battery number, which made a battery-driven `critical` invisible without opening the attributes.) |
| `sensor.switchboard_gateway_health` | GXW gateway port health |
| `sensor.switchboard_last_call` | Last **conversation's** audio quality (MES) + details. Machine-initiated legs (wake-up delivery, paging, announcements) are recorded in the ledger but never drive this sensor. They are also exempt from the one-way-audio check, because their one-directional shape would trip it by design. Since v0.104.0 a poor line under one of them (low MES, loss or latency) raises an ordinary call-quality card like any other leg, while a clip that was merely cut short stays quiet. The exception to that silence is a wake-up delivery that was answered but never got a second of audio out, or that stopped before the greeting: that is scored `undelivered` and does alert, because an alarm clock that did not go off is the one thing on this list with a deadline. |
| `sensor.switchboard_link_<ext>` | Per-phone reachability + latency (ms) |
| `sensor.switchboard_link_health` | Fleet rollup (worst RTT, who's down). The state is `unavailable` when phones have registered and none of them is reachable (v0.119.0), and `unknown` when phones are reachable but none has a measured RTT yet, or when no configured phone has ever registered (a fresh install). `expected` is the number of phones that have ever registered and `never_registered_exts` the configured extensions that never have; those still appear in `unreachable_exts`, unchanged. `pending_exts` (v0.130.3) are phones counted in `reachable` whose registration Asterisk has not checked yet. **Its state is a max over *reachable* phones only, so it is not monotonic in fleet health:** when the slowest phone drops off entirely it leaves the sample and the number *improves*. The `worst_rtt_is_partial` attribute is `true` whenever a phone that has ever registered is missing from the sample — including straight after a restart, before that phone has answered again — don't threshold on the state alone. Use `wired_link_health` for latency and `unreachable_exts` for availability. |
| `sensor.switchboard_trunk_health` | Outside-line SIP registration status (`Registered`/`Rejected`/`Unregistered`/…). Published only when the trunk is enabled **and** registers (`registns: true`); a trunk that authenticates per-INVITE has no registration to show, and since 0.131.1 whether its calls are recognised is checked and alerted on without it. `unknown` means Asterisk answered but reported no registration object, which counts as down. A cycle in which Asterisk could not answer at all (for example in the seconds after a restart) publishes nothing, and the sensor keeps its last value. `auto_reregister_attempts` counts the re-registers Asterisk accepted (a refused one is not counted). `Rejected` is Asterisk's word for any failed attempt, a provider that never answered included; since 0.131.0 `detail` says which (`no answer`, `refused (403)`, `provider error (503)`, with `, stopped trying` once Asterisk has given up) and `retrying` says whether Asterisk is still trying by itself. Both come from Asterisk's own log line, and are empty while the line is registered or when the log does not say. The re-register is sent for a `Rejected` line when `retrying` is not true, or when the next attempt is more than 5 minutes away (a provider can ask Asterisk to wait longer). Otherwise it is not sent, because it would cancel the retry already scheduled. Since 0.131.1 it is also sent for a line that reads `Unregistered` at two settled checks in a row, and at each check after that: a line can be left so with no attempt scheduled, and one reading can be the seconds before a scheduled one. Since 0.131.1 `inbound_matched` says whether Asterisk has an address to recognise the provider's calls by, not that the address is current: `false` means it refuses them all although the state reads `Registered`, which is repaired automatically and counts as down for the alert; it is empty on a cycle that could not read it ([details](sip-trunk.md#registered-and-incoming-calls-still-fail)). `next_reg_s` is always empty with Asterisk 20, which reports no refresh countdown. A ~24 h silent inbound outage motivated this sensor — see [Registration resilience](sip-trunk.md#registration-resilience). The watchdog lives inside the link-health poller: `link_health_enabled: false` disables this sensor, the automatic re-register and repair, **and** its notification; the notification also honors `link_health_alerts`. |
| `sensor.switchboard_wired_link_health` | Median round-trip latency of the **wired GXW ports only** (`gateway_ports`), with `max_rtt_ms` and `ports_measured` attributes. Reported apart from the rollup above because that one is a fleet **worst case**, which the Wi-Fi cordless pins with its far larger latency variance — so the wired ports could degrade from 2 ms to 40 ms without moving it. (When the split was introduced the cordless idled near 250 ms under Wi-Fi power save; on its charger it now idles near 9 ms. The gap narrowed, the masking did not.) This is the number to graph and alert on for the analog phones. The state is `unavailable` when no gateway port that has ever registered is reachable (v0.119.0; it read `unknown` before), and `unknown` when ports are up with no RTT measured yet, when no gateway port has ever registered, or when `gateway_ports` is empty. The unit and `state_class` never change, and Home Assistant leaves both `unavailable` and `unknown` out of its statistics. |

> Pushed sensors are recreated after each poll and clear on a Home Assistant
> restart until the next push — that's expected. A pushed sensor never expires,
> though: if the add-on stops while Home Assistant keeps running, every value
> freezes at its last reading. `link_health`, `wired_link_health`,
> `trunk_health`, `cordless_health` and `gateway_health` therefore carry
> `measured_at` (when the value was measured) and `poll_interval_s` (the poller's
> steady interval). Compare the two against the current time before trusting the
> state. Gateway health is derived from the last link-health sample, so its
> `measured_at` is when it was published; `sampled_at` (since 0.131.0) is when
> that sample was taken: usually up to one link-health interval earlier, longer
> when a sample was missed, and empty on `unknown`. It also checks the sample's
> age itself: it publishes `unknown` when the
> link-health rollup is missing, more than 2.5 poll intervals old (at least
> 60 s), or measured before the device-health monitor last started. That last case
> covers the rollup a previous run left behind across an add-on restart; it reads
> `unknown` until the link-health poller publishes again, and `unknown` never
> raises an alert. The cordless's registration is read off the same rollup under
> the same rules, and a registration it cannot read is unknown too.
>
> `unavailable` on `link_health` and `wired_link_health` is a measurement: the
> poller reached Asterisk and found no phone (or no gateway port) up. It is keyed
> on the reachable count, never on a missing RTT. A cycle in which the poller
> cannot reach Asterisk at all still publishes nothing, so both keep their last
> value, and only `measured_at` shows the age.

---

**Where to read them.** The call-quality ledger, unmasked, is
`/data/state/callqos.jsonl`: the newest 300 legs, rewritten whole on every
write, inside the add-on and not readable from outside.
Three ledgers in the host-mounted `/share/switchboard/` can be read without a
shell. `callqos-outcomes.jsonl` mirrors the call-quality ledger record for
record, except that an `ext` longer than an extension (a telephone number on a
trunk leg) is masked to its last four digits and flagged `ext_redacted: true`.
v0.99.0 made that rule length-only; before then a number arriving as `+1…` went
through unmasked. `delivery-outcomes.jsonl` is not a mirror but the delivery
ledger itself: every wake-up and announcement outcome, the only copy, and the
record that the wake-up and announcement reconcilers, the announcement retry
and the duplicate check read. `heartbeat.jsonl` holds one row per health cycle.
The same folder also holds `asterisk.log` (the scrubbed readable log) and
`backup-window.jsonl` (when the Supervisor began and finished copying this add-on's own image and `/data` in each backup; when a backup includes `/share`, the Supervisor archives it after every add-on in that backup, with its writers still appending; trimmed to its newest half past 256 KiB). Each heartbeat row's `interval_s`, `settled` and `phase` describe the
cycle the row ran in, and `since_prev_s` how long it actually waited. `next_sleep_s`
is the wait that follows the row. The row that ends warm-up therefore reads
`phase: warmup` beside `next_sleep_s: 300`. `transitions` lists every reachability
change Asterisk logged since the previous row written by the same poller process,
the outside line included. The first row after a restart starts fresh, so a change
logged between the old process's last row and the new one's first cycle does not
appear there (the durable Asterisk log still holds it). With `remove_existing`, a
phone re-registering from a new contact logs Unreachable and then Reachable a few
milliseconds apart; an entry carries no time, so that pair reads like a real drop.
On a row with `ami: unreachable` nothing was measured, so `reachable`, `down` and
`wired_down` are `null`; an empty list on any other row means the cycle measured
and found nothing down.
The assistant's own ledger is deliberately **not** mirrored — see
[Local voice assistant](voice-operator.md#local-voice-assistant--dial-37).
